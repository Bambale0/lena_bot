"""A short-lived owner-bound confirmation for a single curated HappyWan intent."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID, uuid4

QUOTE_TTL_SECONDS = 300
_PREFIX = "apix-hw-trend-v1"


@dataclass(frozen=True, slots=True)
class QuoteSnapshot:
    user_id: int
    trend_id: int
    revision: int
    reader_assets: Mapping[str, str]
    quoted_credits: Decimal

    def bytes(self, expires: int, intent_id: str) -> bytes:
        if not (self.quoted_credits.is_finite() and self.quoted_credits > 0):
            raise ValueError("Invalid HappyWan quote amount")
        return json.dumps({
            "purpose": _PREFIX,
            "uid": self.user_id,
            "trend": self.trend_id,
            "revision": self.revision,
            "reader_assets": sorted(self.reader_assets.items()),
            "credits": format(self.quoted_credits.normalize(), "f"),
            "expires": expires,
            "intent": intent_id,
        }, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")


def _sign(key: bytes, snapshot: QuoteSnapshot, expires: int, intent_id: str) -> str:
    if not key:
        raise ValueError("HappyWan quote signing key missing")
    return hmac.new(key, snapshot.bytes(expires, intent_id), hashlib.sha256).hexdigest()


def issue_quote_token(key: bytes, snapshot: QuoteSnapshot, *, now: int | None = None) -> str:
    intent_id = str(uuid4())
    expires = (int(time.time()) if now is None else now) + QUOTE_TTL_SECONDS
    signature = _sign(key, snapshot, expires, intent_id)
    return f"{_PREFIX}.{expires}.{intent_id}.{signature}"


def quote_token_intent(
    key: bytes, token: str, current_snapshot: QuoteSnapshot, *, now: int | None = None,
) -> str:
    # Validate canonical encodings before interpreting caller-controlled fields.
    parts = token.split(".")
    try:
        if len(parts) != 4 or parts[0] != _PREFIX or not re.fullmatch(r"[0-9]{1,12}", parts[1]):
            raise ValueError
        expires, intent_id, supplied = int(parts[1]), parts[2], parts[3]
        if str(expires) != parts[1] or str(UUID(intent_id)) != intent_id or UUID(intent_id).version != 4:
            raise ValueError
        current = int(time.time()) if now is None else now
        if not current < expires <= current + QUOTE_TTL_SECONDS:
            raise ValueError
        if not re.fullmatch(r"[0-9a-f]{64}", supplied):
            raise ValueError
        if not hmac.compare_digest(supplied, _sign(key, current_snapshot, expires, intent_id)):
            raise ValueError
    except (AttributeError, ValueError) as exc:
        raise ValueError("Проверь актуальные материалы и цену и подтверди запуск заново.") from exc
    return intent_id
