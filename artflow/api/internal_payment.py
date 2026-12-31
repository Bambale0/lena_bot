"""Disabled canonical payment pilot surface; no production adapter is configured."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_identity import _error, _identity, authenticated_actor
from core.config import settings
from db.canonical_payment_models import CanonicalPayment, CanonicalPaymentNotice
from db.canonical_payments import (
    REVIEW_NOTICE,
    DemoAdapter,
    Merchant,
    PaymentConflict,
    _decimal,
    admit,
    receive_notice,
    safe_checkout,
)
from db.models import PricePlan, User
from db.session import get_session

router = APIRouter(include_in_schema=False)


@dataclass(frozen=True)
class PaymentRuntime:
    """Only trusted server wiring; tests provide a fake adapter and fake credentials."""
    adapter: DemoAdapter
    quote_key: bytes
    checkout_hosts: frozenset[str]
    callback_password: str
    allowed_plan_keys: frozenset[str]

    @property
    def merchant(self) -> Merchant:
        return self.adapter.merchant


def get_payment_runtime() -> PaymentRuntime | None:
    # No production constructor, no secret lookup, no scheduler. Flag alone cannot admit.
    return None


def _runtime(runtime: PaymentRuntime | None = Depends(get_payment_runtime)) -> PaymentRuntime:
    if (not settings.APIX_INTERNAL_LINK_ENABLED or not settings.APIX_CANONICAL_PAYMENT_ENABLED
            or not runtime or len(runtime.quote_key) < 32 or not runtime.checkout_hosts or not runtime.callback_password or not runtime.allowed_plan_keys):
        raise _error(503, "canonical_payment_unavailable")
    return runtime


class QuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    plan_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class AdmitInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    quote_token: str = Field(min_length=20, max_length=1024)
    request_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    receipt_email: str = Field(min_length=3, max_length=64)


def _parse(request, model):
    def pairs(items):
        values = dict(items)
        if len(values) != len(items):
            raise ValueError("Duplicate")
        return values
    try:
        return model.model_validate(json.loads(request.state.canonical_body, object_pairs_hook=pairs))
    except (ValueError, AttributeError, RecursionError):
        raise _error(422, "invalid_body") from None


def _binding(runtime: PaymentRuntime) -> str:
    return hmac.new(runtime.quote_key, (runtime.merchant.alias + "\n" + runtime.merchant.terminal_hash).encode(), hashlib.sha256).hexdigest()


def _issue(runtime, *, actor, identity_id, plan_key, price, credits):
    # Only signed token fields visible; stable internal account identity not included.
    user_binding = hmac.new(runtime.quote_key, f"{actor}\n{identity_id}".encode(), hashlib.sha256).hexdigest()
    data = {"v": 1, "b": _binding(runtime), "u": user_binding, "p": plan_key,
            "a": price, "c": str(credits), "e": int(time.time()) + 300}
    encoded = base64.urlsafe_b64encode(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new(runtime.quote_key, ("canonical-payment-quote-v1\n" + encoded).encode(), hashlib.sha256).hexdigest()
    return encoded + "." + mac, data["e"]


def _decode(runtime, token, *, actor, identity_id):
    try:
        encoded, signature = token.split(".")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,950}", encoded) or not re.fullmatch(r"[a-f0-9]{64}", signature):
            raise ValueError
        expected = hmac.new(runtime.quote_key, ("canonical-payment-quote-v1\n" + encoded).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        data = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        user_binding = hmac.new(runtime.quote_key, f"{actor}\n{identity_id}".encode(), hashlib.sha256).hexdigest()
        if (set(data) != {"v", "b", "u", "p", "a", "c", "e"} or data["v"] != 1
                or data["b"] != _binding(runtime) or data["u"] != user_binding
                or type(data["e"]) is not int or data["e"] < int(time.time())):
            raise ValueError
        return data
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise _error(409, "quote_conflict") from None


async def _linked(session, actor, *, for_purchase=False):
    identity = await _identity(session, actor)
    user = await session.get(User, identity.user_id) if identity else None
    if not user or user.is_banned or not user.tg_id or user.tg_id <= 0:
        raise _error(404, "not_found")
    if for_purchase and any((user.referrer_id, user.referrer_l2_id, user.referrer_l3_id)):
        raise _error(503, "canonical_payment_unavailable")
    return identity, user


def _view(row: CanonicalPayment, runtime: PaymentRuntime):
    # Never disclose bank payment ID, merchant credentials, owner identity or receipt email.
    return {"invoice_id": row.id, "state": row.state, "plan_key": row.plan_key,
            "price_rub_minor": row.price_minor, "credits": str(row.credits),
            "refunded_rub_minor": row.refunded_minor,
            "checkout_url": safe_checkout(row.checkout_url, runtime.checkout_hosts) if row.state == "awaiting" else None}


async def _visible_view(session, row, runtime):
    view = _view(row, runtime)
    if row.state != "refunded" and await session.scalar(select(CanonicalPaymentNotice.id).where(
            CanonicalPaymentNotice.invoice_id == row.id,
            CanonicalPaymentNotice.state.in_(REVIEW_NOTICE)).limit(1)):
        view["state"], view["checkout_url"] = "review", None
    return view


async def _owned(session, actor, runtime, *, invoice_id=None, request_key=None):
    identity, user = await _linked(session, actor)
    field = CanonicalPayment.id == invoice_id if invoice_id is not None else CanonicalPayment.request_key == request_key
    row = await session.scalar(select(CanonicalPayment).where(
        field, CanonicalPayment.user_id == user.id, CanonicalPayment.identity_id == identity.id,
        CanonicalPayment.merchant == runtime.merchant.alias,
        CanonicalPayment.terminal_hash == runtime.merchant.terminal_hash,
    ))
    if not row:
        raise _error(404, "not_found")
    return await _visible_view(session, row, runtime)


def _plan_value(plan):
    try:
        minor = Decimal(str(plan.price_rub)) * 100
        credits = _decimal(plan.credits)
        if not minor.is_finite() or minor != minor.to_integral_value() or not 1 <= minor <= 10**12 or credits <= 0:
            raise PaymentConflict("Invalid tariff")
        return {"plan_key": plan.key, "label": plan.label, "price_rub_minor": int(minor), "credits": str(credits)}
    except (ArithmeticError, PaymentConflict):
        raise _error(503, "canonical_payment_unavailable") from None


@router.get("/internal/v1/payments/plans")
async def plans(principal=Depends(authenticated_actor), runtime=Depends(_runtime),
                session: AsyncSession = Depends(get_session)):
    await _linked(session, principal[0], for_purchase=True)
    rows = (await session.scalars(select(PricePlan).where(
        PricePlan.is_active.is_(True), PricePlan.key.in_(runtime.allowed_plan_keys)
    ).order_by(PricePlan.sort_order, PricePlan.key).limit(101))).all()
    if len(rows) > 100:
        raise _error(503, "canonical_payment_unavailable")
    return {"items": [_plan_value(plan) for plan in rows]}


@router.post("/internal/v1/payments/quote")
async def quote(request: Request, principal=Depends(authenticated_actor), runtime=Depends(_runtime),
                session: AsyncSession = Depends(get_session)):
    args = _parse(request, QuoteInput)
    identity, _ = await _linked(session, principal[0], for_purchase=True)
    if args.plan_key not in runtime.allowed_plan_keys:
        raise _error(404, "not_found")
    plan = await session.scalar(select(PricePlan).where(PricePlan.key == args.plan_key, PricePlan.is_active.is_(True)))
    if not plan:
        raise _error(404, "not_found")
    value = _plan_value(plan)
    token, expiry = _issue(runtime, actor=principal[0], identity_id=identity.id, plan_key=plan.key,
                           price=value["price_rub_minor"], credits=value["credits"])
    return {"quote_token": token, "plan_key": plan.key, "price_rub_minor": value["price_rub_minor"],
            "credits": value["credits"], "expires_at_unix": expiry, "receipt_email_required": True}


@router.post("/internal/v1/payments/admit", status_code=202)
async def submit(request: Request, principal=Depends(authenticated_actor), runtime=Depends(_runtime),
                 session: AsyncSession = Depends(get_session)):
    args = _parse(request, AdmitInput)
    try:
        async with session.begin():
            identity, _ = await _linked(session, principal[0], for_purchase=True)
            data = _decode(runtime, args.quote_token, actor=principal[0], identity_id=identity.id)
            if data["p"] not in runtime.allowed_plan_keys:
                raise _error(409, "quote_conflict")
            row = await admit(session, actor=principal[0], merchant=runtime.merchant,
                              plan_key=data["p"], request_key=args.request_key, expected_price_minor=data["a"],
                              expected_credits=_decimal(data["c"]), receipt_email=args.receipt_email)
            result = await _visible_view(session, row, runtime)
        return result
    except PaymentConflict:
        raise _error(409, "payment_conflict") from None


@router.get("/internal/v1/payments/by-request/{request_key}")
async def by_request(request_key: str, principal=Depends(authenticated_actor), runtime=Depends(_runtime),
                     session: AsyncSession = Depends(get_session)):
    return await _owned(session, principal[0], runtime, request_key=request_key)


@router.get("/internal/v1/payments/{invoice_id}")
async def by_id(invoice_id: str, principal=Depends(authenticated_actor), runtime=Depends(_runtime),
                session: AsyncSession = Depends(get_session)):
    return await _owned(session, principal[0], runtime, invoice_id=invoice_id)


@router.post("/webhook/canonical-tbank")
async def bank_callback(request: Request, runtime=Depends(_runtime), session: AsyncSession = Depends(get_session)):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > 32768:
            raise _error(413, "body_too_large")
    try:
        async with session.begin():
            await receive_notice(session, body=body, merchant=runtime.merchant, password=runtime.callback_password)
    except PaymentConflict:
        raise _error(403, "invalid_notification") from None
    return PlainTextResponse("OK")
