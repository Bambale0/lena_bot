"""Capability validation only; not a public route or permission grant."""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from uuid import UUID

FETCH_TTL_SECONDS = 30 * 60


@dataclass(frozen=True, slots=True)
class SupplierAssetScope:
    generation_id: int
    trend_id: int
    revision: int
    asset_id: str
    digest: str

    def bytes(self, expires: int) -> bytes:
        if type(self.trend_id) is not int or any(type(value) is not int or value < 1 for value in (self.generation_id, abs(self.trend_id), self.revision)):
            raise ValueError("Invalid source identity")
        uuid = UUID(self.asset_id)
        if str(uuid) != self.asset_id or uuid.version != 4 or not re.fullmatch(r"[a-f0-9]{64}", self.digest):
            raise ValueError("Invalid source identity")
        fields = ("apix-hw-private-media-v1", self.generation_id, self.trend_id, self.revision,
                  self.asset_id, self.digest, expires)
        return "|".join(map(str, fields)).encode("ascii")


def _signature(key: bytes, scope: SupplierAssetScope, expires: int) -> str:
    if not key:
        raise ValueError("No private media capability key")
    return hmac.new(key, scope.bytes(expires), hashlib.sha256).hexdigest()


def mint_supplier_fetch(key: bytes, scope: SupplierAssetScope, *, now: int | None = None) -> str:
    expires = (int(time.time()) if now is None else now) + FETCH_TTL_SECONDS
    return f"{expires}.{_signature(key, scope, expires)}"


def supplier_fetch_matches(
    key: bytes, scope: SupplierAssetScope, token: str, *, now: int | None = None,
) -> bool:
    match = re.fullmatch(r"([0-9]{1,12})\.([a-f0-9]{64})", token)
    if not match:
        return False
    expires = int(match[1])
    current = int(time.time()) if now is None else now
    if str(expires) != match[1] or not current < expires <= current + FETCH_TTL_SECONDS:
        return False
    try:
        return hmac.compare_digest(_signature(key, scope, expires), match[2])
    except ValueError:
        return False
