"""No bank requests: all network calls intercepted by httpx MockTransport."""
import json
import ssl
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest

from db.canonical_payments import Merchant, Order, PaymentConflict, _digest
from payments.canonical_tbank_demo import DemoTBankAdapter, ReviewedDemoConfig, strict_tls
from payments.tbank import make_token

CFG = ReviewedDemoConfig(
    Merchant("demo-fixture", _digest("fixtureDEMO")), "fixtureDEMO", "fixture-password",
    "https://fixture.invalid/webhook/canonical-tbank", "usn_income", "none", "service",
    "Fixture credits", operator_reviewed=True,
)
ORDER = Order(str(uuid4()), CFG.merchant, 1000, None, "buyer@example.invalid")


def proof(order=ORDER, **extra):
    return {"Success": True, "ErrorCode": "0", "TerminalKey": CFG.terminal,
            "OrderId": order.order_id, "PaymentId": "42", "Amount": order.price_minor,
            "Status": "NEW", **extra}


def adapter(responses):
    calls = []

    async def handler(request):
        body = json.loads(request.content)
        assert request.url.host == "securepay.tinkoff.ru"
        assert request.method == "POST"
        assert body["Token"] == make_token(body, CFG.password)
        assert body["TerminalKey"] == CFG.terminal
        calls.append((request.url.path, body))
        value = responses.pop(0)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    return DemoTBankAdapter(CFG, transport=httpx.MockTransport(handler)), calls


def test_rejected_unreviewed_configuration_and_tls():
    assert strict_tls(CFG).verify_mode == ssl.CERT_REQUIRED
    assert strict_tls(CFG).check_hostname
    for changes in ({"operator_reviewed": False}, {"terminal": "fixture"},
                    {"notification_url": "https://fixture.invalid/webhook/tbank"},
                    {"tax": "guess"}, {"ffd": "1.2"}, {"ca_bundle": "/nonexistent-bank-fixture"}):
        with pytest.raises(PaymentConflict):
            DemoTBankAdapter(replace(CFG, **changes))


@pytest.mark.asyncio
async def test_exact_init_and_checkout():
    bank, calls = adapter([proof(PaymentURL="https://securepayments.tinkoff.ru/test")])
    result = await bank.init(ORDER)
    assert result.proof.external_id == "42"
    assert result.checkout_url == "https://securepayments.tinkoff.ru/test"
    assert len(calls) == 1
    method, body = calls[0]
    assert method == "/v2/Init"
    assert body["PayType"] == "O"
    assert body["DATA"] == {"OperationInitiatorType": "0"}
    assert body["Receipt"]["Email"] == ORDER.receipt_email
    assert body["Receipt"]["Items"] == [{
        "Name": CFG.item_name, "Price": 1000, "Quantity": 1, "Amount": 1000,
        "Tax": "none", "PaymentMethod": "full_payment", "PaymentObject": "service",
    }]
    assert body["Receipt"]["Payments"] == {"Electronic": 1000}
    assert "Recurrent" not in body and "Password" not in body
    assert await bank.init(replace(ORDER, external_id="42")) is None
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"TerminalKey": "wrong"}, {"OrderId": "wrong"}, {"Amount": 1001},
    {"Currency": "USD"}, {"PaymentId": True}, {"Status": "CONFIRMED"},
])
async def test_invalid_init_binding(changes):
    bank, calls = adapter([proof(**changes)])
    assert await bank.init(ORDER) is None
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [None, "http://securepayments.tinkoff.ru/test",
                                "https://securepayments.tinkoff.ru.evil.invalid/test",
                                "https://user@securepayments.tinkoff.ru/test"])
async def test_checkout_missing_preserves_identity(url):
    bank, calls = adapter([proof(PaymentURL=url)])
    row = await bank.init(ORDER)
    assert row.external_id == "42"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_unknown_init_recovery_requires_independent_getstate():
    bank, calls = adapter([
        httpx.ReadTimeout("fixture"),
        {"Success": True, "ErrorCode": "0", "TerminalKey": CFG.terminal,
         "OrderId": ORDER.order_id, "Payments": [{"PaymentId": "42", "Amount": 1000, "Status": "CONFIRMED"}]},
        proof(Status="CONFIRMED"),
    ])
    assert await bank.init(ORDER) is None
    assert (await bank.read(ORDER)).status == "CONFIRMED"
    assert [name for name, _ in calls] == ["/v2/Init", "/v2/CheckOrder", "/v2/GetState"]
    assert calls[-1][1]["PaymentId"] == "42"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PARTIAL_REFUNDED", "REFUNDED"])
async def test_authenticated_refund_requires_review(status):
    bank, calls = adapter([proof(Status=status, Amount=200)])
    result = await bank.read(replace(ORDER, external_id="42"))
    assert result.status == ("REFUND_REVIEW" if status == "REFUNDED" else "PARTIAL_REFUND_REVIEW")
    assert [name for name, _ in calls] == ["/v2/GetState"]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "https://evil.invalid"}),
    httpx.Response(200, content=b'{"Success": true, "Success": false}'),
    httpx.Response(200, content=b"x" * (1024*1024+1)),
    {"Success": False, "ErrorCode": "335"},
    {"Success": True, "ErrorCode": "0", "TerminalKey": CFG.terminal,
     "OrderId": ORDER.order_id, "Payments": [{"PaymentId": "42"}, {"PaymentId": "43"}]},
])
async def test_ambiguous_recovery_never_creates(response):
    bank, calls = adapter([response])
    assert await bank.read(ORDER) is None
    assert [name for name, _ in calls] == ["/v2/CheckOrder"]
