"""Reviewed DEMO transport only; never mounted or constructed by runtime.

Bank response amount semantics for refunds still require bank confirmation.
Authenticated refund reports create a review liability, not a balance mutation.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

import certifi
import httpx

from db.canonical_payments import (
    FAILED,
    PENDING,
    REFUND,
    BankRead,
    InitResult,
    Merchant,
    Order,
    PaymentConflict,
    _amount,
    _digest,
    _unique_pairs,
    safe_checkout,
    validate_email,
)
from payments.canonical_tbank_parser import parse_read, parse_recovery
from payments.tbank import make_token

_BASE = "https://securepay.tinkoff.ru/v2/"
CHECKOUT_HOSTS = frozenset({"securepayments.tinkoff.ru"})
MAX_RESPONSE = 1024 * 1024


@dataclass(frozen=True)
class ReviewedDemoConfig:
    merchant: Merchant
    terminal: str = field(repr=False)
    password: str = field(repr=False)
    notification_url: str
    taxation: str
    tax: str
    payment_object: str
    item_name: str
    ffd: str = "1.05"
    operator_reviewed: bool = False
    ca_bundle: str | None = field(default=None, repr=False)
    bearer: str | None = field(default=None, repr=False)
    ca_bundle_sha256: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if (self.operator_reviewed is not True
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}DEMO", self.terminal)
                or _digest(self.terminal) != self.merchant.terminal_hash
                or not self.password or any(ord(c) < 32 or ord(c) > 126 for c in self.password)
                or self.taxation not in {"osn", "usn_income", "usn_income_outcome", "esn", "patent"}
                or self.ffd != "1.05"
                or self.tax not in {"none", "vat0", "vat5", "vat7", "vat10", "vat22", "vat105", "vat107", "vat110", "vat122"}
                or self.payment_object not in {"service", "payment"}
                or not 1 <= len(self.item_name) <= 128 or any(ord(c) < 32 for c in self.item_name)):
            raise PaymentConflict("Unreviewed DEMO configuration")
        if self.bearer is not None and (not self.bearer or any(ord(c) < 33 or ord(c) > 126 for c in self.bearer)):
            raise PaymentConflict("Unreviewed DEMO configuration")
        try:
            url = urlsplit(self.notification_url)
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.port not in (None, 443) or url.path != "/webhook/canonical-tbank"
                    or url.query or url.fragment or not safe_checkout(self.notification_url, frozenset({url.hostname}))):
                raise ValueError
        except ValueError as exc:
            raise PaymentConflict("Unreviewed DEMO callback") from exc


def strict_tls(config: ReviewedDemoConfig) -> ssl.SSLContext:
    """Extend dedicated certifi trust only with explicitly reviewed bank CA."""
    try:
        context = ssl.create_default_context(cafile=certifi.where())
        if config.ca_bundle:
            root = Path(config.ca_bundle)
            if not root.is_absolute() or root.resolve() != root:
                raise ValueError("Invalid reviewed CA path")
            fd = os.open(root, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= MAX_RESPONSE:
                    raise ValueError("Invalid reviewed CA size")
                raw = stream.read(MAX_RESPONSE + 1)
            if len(raw) != info.st_size or (config.ca_bundle_sha256 and
                    _digest(raw.decode("ascii")) != config.ca_bundle_sha256):
                raise ValueError("Invalid reviewed CA digest")
            context.load_verify_locations(cadata=raw.decode("ascii"))
        elif config.ca_bundle_sha256:
            raise ValueError("Reviewed CA missing")
    except (OSError, ssl.SSLError, ValueError, UnicodeError) as exc:
        raise PaymentConflict("Bank trust configuration unavailable") from exc
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise PaymentConflict("Bank trust configuration unavailable")
    return context


class DemoTBankAdapter:
    def __init__(self, config: ReviewedDemoConfig, *, transport: httpx.MockTransport | None = None):
        self._config = config
        self.merchant = config.merchant
        self._tls = strict_tls(config)
        # Test transport only, never injectable arbitrary live hosts/proxies.
        if transport is not None and not isinstance(transport, httpx.MockTransport):
            raise PaymentConflict("Unreviewed bank transport")
        self._transport = transport

    @property
    def synthetic_transport(self) -> bool:
        return isinstance(self._transport, httpx.MockTransport)

    async def _request(self, method: str, values: dict) -> dict | None:
        if method not in {"Init", "CheckOrder", "GetState"}:
            raise PaymentConflict("Unsupported bank operation")
        payload = {"TerminalKey": self._config.terminal, **values}
        payload["Token"] = make_token(payload, self._config.password)
        headers = {"Authorization": f"Bearer {self._config.bearer}"} if self._config.bearer else {}
        try:
            async with asyncio.timeout(15), httpx.AsyncClient(
                verify=self._tls, trust_env=False, follow_redirects=False, transport=self._transport,
                timeout=httpx.Timeout(10, connect=3), headers=headers,
            ) as client, client.stream("POST", _BASE + method, json=payload) as response:
                if response.status_code != 200:
                    return None
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE:
                        return None
                data = json.loads(raw, object_pairs_hook=_unique_pairs)
                return data if isinstance(data, dict) else None
        except (httpx.HTTPError, TimeoutError, ValueError, RecursionError, UnicodeError):
            return None

    def _bind(self, order: Order):
        if order.merchant != self.merchant:
            raise PaymentConflict("Bank merchant mismatch")
        _amount(order.price_minor, positive=True)
        return order.order_id

    async def init(self, order: Order) -> BankRead | InitResult | None:
        order_id = self._bind(order)
        if order.external_id is not None:
            return None
        email = validate_email(order.receipt_email)
        cfg = self._config
        data = await self._request("Init", {
            "OrderId": order_id, "Amount": order.price_minor,
            "Description": cfg.item_name, "PayType": "O", "Language": "ru",
            "NotificationURL": cfg.notification_url,
            "DATA": {"OperationInitiatorType": "0"},
            "Receipt": {
                "Email": email, "Taxation": cfg.taxation,
                "Items": [{"Name": cfg.item_name, "Price": order.price_minor,
                           "Quantity": 1, "Amount": order.price_minor, "Tax": cfg.tax,
                           "PaymentMethod": "full_payment", "PaymentObject": cfg.payment_object}],
                "Payments": {"Electronic": order.price_minor},
            },
        })
        try:
            proof = parse_read(order, data)
            if proof.amount_minor != order.price_minor or proof.status not in ("NEW", "FORM_SHOWED"):
                return None
            url = safe_checkout(data.get("PaymentURL"), CHECKOUT_HOSTS)
            return InitResult(proof, url) if url else proof
        except PaymentConflict:
            return None

    async def read(self, order: Order) -> BankRead | None:
        order_id = self._bind(order)
        try:
            if order.external_id is None:
                discovered = parse_recovery(order, await self._request("CheckOrder", {"OrderId": order_id}))
                # No adoption directly from CheckOrder. Require original amount,
                # except a reported refund whose amount cannot establish capture.
                if discovered.amount_minor != order.price_minor:
                    return None
                order = replace(order, external_id=discovered.external_id)
            proof = parse_read(order, await self._request("GetState", {"PaymentId": order.external_id}))
            if proof.status in REFUND and 0 <= proof.amount_minor <= order.price_minor:
                return replace(proof, status="REFUND_REVIEW" if proof.status == "REFUNDED" else "PARTIAL_REFUND_REVIEW")
            if proof.status in ("CONFIRMED", *PENDING, *FAILED) and proof.amount_minor == order.price_minor:
                return proof
        except PaymentConflict:
            return None
        return None
