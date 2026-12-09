from dataclasses import replace
from decimal import Decimal

import pytest

from api.happywan_trend_quote import (
    QUOTE_TTL_SECONDS,
    QuoteSnapshot,
    issue_quote_token,
    quote_token_intent,
)

SNAPSHOT = QuoteSnapshot(1, 200, 3, {"a": "viewer_asset", "b": "another_asset"}, Decimal("6"))
KEY = b"fixture-signing-key"


def test_quote_confirmations_are_opaque_and_stable_per_token():
    token = issue_quote_token(KEY, SNAPSHOT, now=1000)
    assert "viewer_asset" not in token
    intent = quote_token_intent(KEY, token, SNAPSHOT, now=1001)
    equivalent = replace(SNAPSHOT, quoted_credits=Decimal("6.000"), reader_assets={"b": "another_asset", "a": "viewer_asset"})
    assert quote_token_intent(KEY, token, equivalent, now=1002) == intent
    assert quote_token_intent(KEY, issue_quote_token(KEY, SNAPSHOT, now=1000), SNAPSHOT, now=1001) != intent


@pytest.mark.parametrize("changes", [
    {"user_id": 2}, {"trend_id": 201}, {"revision": 4}, {"quoted_credits": Decimal("6.01")},
    {"reader_assets": {"a": "another_asset", "b": "viewer_asset"}},
])
def test_quote_rejects_all_unconfirmed_changes(changes):
    token = issue_quote_token(KEY, SNAPSHOT, now=1000)
    with pytest.raises(ValueError):
        quote_token_intent(KEY, token, replace(SNAPSHOT, **changes), now=1001)


def test_quote_rejects_expired_or_tampered_tokens():
    token = issue_quote_token(KEY, SNAPSHOT, now=1000)
    with pytest.raises(ValueError):
        quote_token_intent(KEY, token, SNAPSHOT, now=1000 + QUOTE_TTL_SECONDS)
    with pytest.raises(ValueError):
        quote_token_intent(KEY, token + "f", SNAPSHOT, now=1001)
