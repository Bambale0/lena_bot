from dataclasses import replace
from uuid import uuid4

import pytest

from api.happywan_trend_fetch import (
    FETCH_TTL_SECONDS,
    SupplierAssetScope,
    mint_supplier_fetch,
    supplier_fetch_matches,
)

SCOPE = SupplierAssetScope(12, 49, 3, str(uuid4()), "a" * 64)
KEY = b"fixture-secret"


def test_supplier_fetch_capability_expires():
    token = mint_supplier_fetch(KEY, SCOPE, now=1000)
    assert supplier_fetch_matches(KEY, SCOPE, token, now=1001)
    assert not supplier_fetch_matches(KEY, SCOPE, token, now=1000 + FETCH_TTL_SECONDS)
    assert not supplier_fetch_matches(KEY, SCOPE, token + ".", now=1001)


@pytest.mark.parametrize("changes", [
    {"generation_id": 13}, {"trend_id": 50}, {"trend_id": -49}, {"revision": 4},
    {"asset_id": str(uuid4())}, {"digest": "b" * 64},
])
def test_one_signed_media_cannot_be_substituted_for_another(changes):
    token = mint_supplier_fetch(KEY, SCOPE, now=1000)
    assert not supplier_fetch_matches(KEY, replace(SCOPE, **changes), token, now=1001)


def test_private_fetch_capability_never_appears_in_uvicorn_access_log():
    import logging

    from api.happywan_fixed_media_routes import HideSupplierFetchAccessLog

    logger_name = "uvicorn.access"
    template = '%s - "%s %s HTTP/%s" %d'

    def record(path):
        return logging.LogRecord(logger_name, logging.INFO, "", 1, template,
                                 ("test", "GET", path, "1.1", 200), None)

    capture = HideSupplierFetchAccessLog()
    assert not capture.filter(record("/api/v1/happywan-fixed-media/123/asset?cap=example"))
    assert capture.filter(record("/api/v1/health"))
