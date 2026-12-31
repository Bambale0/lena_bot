"""Canonical payment pilot; explicitly reviewed DEMO runtime, admission stays closed."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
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
from payments.canonical_tbank_demo import CHECKOUT_HOSTS, DemoTBankAdapter, ReviewedDemoConfig

router = APIRouter(include_in_schema=False)


@dataclass(frozen=True)
class PaymentRuntime:
    """Only trusted server wiring; tests provide a fake adapter and fake credentials."""
    adapter: DemoAdapter
    quote_key: bytes = field(repr=False)
    checkout_hosts: frozenset[str]
    callback_password: str = field(repr=False)
    allowed_plan_keys: frozenset[str]
    allow_admission: bool = False  # no production/demo admission until a reviewed worker exists

    @property
    def merchant(self) -> Merchant:
        return self.adapter.merchant


def demo_review_digest(config) -> str:
    """Hash nonsecret, operator-reviewed immutable merchant/receipt/scope fields."""
    value = {
        "version": 1,
        "endpoint": "https://securepay.tinkoff.ru/v2",
        "checkout_hosts": sorted(CHECKOUT_HOSTS),
        "merchant_alias": config.APIX_CANONICAL_PAYMENT_DEMO_MERCHANT_ALIAS,
        "terminal_sha256": config.APIX_CANONICAL_PAYMENT_DEMO_TERMINAL_SHA256,
        "callback": config.APIX_CANONICAL_PAYMENT_DEMO_NOTIFICATION_URL,
        "ca_sha256": config.APIX_CANONICAL_PAYMENT_DEMO_CA_SHA256,
        "taxation": config.APIX_CANONICAL_PAYMENT_DEMO_TAXATION,
        "tax": config.APIX_CANONICAL_PAYMENT_DEMO_TAX,
        "payment_object": config.APIX_CANONICAL_PAYMENT_DEMO_PAYMENT_OBJECT,
        "payment_method": "full_payment",
        "item_name": config.APIX_CANONICAL_PAYMENT_DEMO_ITEM_NAME,
        "ffd": config.APIX_CANONICAL_PAYMENT_DEMO_FFD,
        "plan_keys": sorted(config.APIX_CANONICAL_PAYMENT_DEMO_PLAN_KEYS),
        "max_subjects": sorted(config.APIX_CANONICAL_PAYMENT_MAX_SUBJECTS),
    }
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def build_demo_runtime(config, *, transport=None) -> PaymentRuntime | None:
    """Construct only from the dedicated reviewed DEMO config. No startup HTTP."""
    if not (config.APIX_INTERNAL_LINK_ENABLED and config.APIX_CANONICAL_PAYMENT_ENABLED
            and config.APIX_CANONICAL_PAYMENT_DEMO_RUNTIME_ENABLED):
        return None
    try:
        subjects = config.APIX_CANONICAL_PAYMENT_MAX_SUBJECTS
        plans = config.APIX_CANONICAL_PAYMENT_DEMO_PLAN_KEYS
        if (not 1 <= len(subjects) <= 100 or any(type(x) is not int or not 1 <= x < 2**63 for x in subjects)
                or len(set(subjects)) != len(subjects)
                or not 1 <= len(plans) <= 100 or any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", x) for x in plans)
                or len(set(plans)) != len(plans)
                or not re.fullmatch(r"[0-9a-f]{64}", config.APIX_CANONICAL_PAYMENT_DEMO_CA_SHA256)
                or not config.APIX_CANONICAL_PAYMENT_DEMO_CA_BUNDLE
                or not re.fullmatch(r"[0-9a-f]{64}", config.APIX_CANONICAL_PAYMENT_DEMO_REVIEW_SHA256)
                or not hmac.compare_digest(config.APIX_CANONICAL_PAYMENT_DEMO_REVIEW_SHA256, demo_review_digest(config))):
            return None
        password = config.APIX_CANONICAL_PAYMENT_DEMO_PASSWORD.get_secret_value()
        terminal = config.APIX_CANONICAL_PAYMENT_DEMO_TERMINAL.get_secret_value()
        bearer = config.APIX_CANONICAL_PAYMENT_DEMO_BEARER.get_secret_value() or None
        quote = config.APIX_CANONICAL_PAYMENT_DEMO_QUOTE_KEY.get_secret_value().encode()
        # Independent quote/merchant credentials; never use the shared service HMAC
        # or legacy TBank env variables. Require valid HMAC transport config too.
        service_keys = config.APIX_INTERNAL_MAX_KEYS
        if (not 1 <= len(service_keys) <= 4 or any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key) or len(v.get_secret_value().encode()) < 32 for key, v in service_keys.items())
                or len(quote) < 32 or quote in (password.encode(), (bearer or "").encode(), terminal.encode())
                or password == terminal or (bearer is not None and bearer in (password, terminal))
                or any(quote == v.get_secret_value().encode() or password == v.get_secret_value()
                       or bearer == v.get_secret_value() or terminal == v.get_secret_value() for v in service_keys.values())):
            return None
        merchant = Merchant(config.APIX_CANONICAL_PAYMENT_DEMO_MERCHANT_ALIAS,
                            config.APIX_CANONICAL_PAYMENT_DEMO_TERMINAL_SHA256)
        reviewed = ReviewedDemoConfig(
            merchant, terminal, password, config.APIX_CANONICAL_PAYMENT_DEMO_NOTIFICATION_URL,
            config.APIX_CANONICAL_PAYMENT_DEMO_TAXATION, config.APIX_CANONICAL_PAYMENT_DEMO_TAX,
            config.APIX_CANONICAL_PAYMENT_DEMO_PAYMENT_OBJECT, config.APIX_CANONICAL_PAYMENT_DEMO_ITEM_NAME,
            ffd=config.APIX_CANONICAL_PAYMENT_DEMO_FFD, operator_reviewed=True,
            ca_bundle=config.APIX_CANONICAL_PAYMENT_DEMO_CA_BUNDLE, bearer=bearer,
            ca_bundle_sha256=config.APIX_CANONICAL_PAYMENT_DEMO_CA_SHA256,
        )
        adapter = DemoTBankAdapter(reviewed, transport=transport)
        return PaymentRuntime(adapter, quote, CHECKOUT_HOSTS, password, frozenset(plans), allow_admission=False)
    except (PaymentConflict, ValueError, TypeError, AttributeError, ArithmeticError, UnicodeError, OSError):
        # Never log config or exception detail: field values may contain credentials.
        return None


def get_payment_runtime() -> PaymentRuntime | None:
    return build_demo_runtime(settings)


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
    if not runtime.allow_admission:
        raise _error(503, "canonical_payment_unavailable")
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
    if not runtime.allow_admission:
        raise _error(503, "canonical_payment_unavailable")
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
    if not runtime.allow_admission:
        raise _error(503, "canonical_payment_unavailable")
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
