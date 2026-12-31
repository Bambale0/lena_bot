"""Reviewed DEMO constructor: fake transport, real app route mounts only, no lifespan."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import certifi
import httpx
import pytest
from pydantic import SecretStr

from api.internal_payment import build_demo_runtime, demo_review_digest
from core.config import Settings


def fixture_config(tmp_path):
    ca = tmp_path / "synthetic-ca.pem"
    ca.write_bytes(Path(certifi.where()).read_bytes())
    cfg = Settings(
        _env_file=None, BOT_TOKEN="123456:fixture", COMET_API_KEY="fixture",
        APIX_INTERNAL_LINK_ENABLED=True, APIX_CANONICAL_PAYMENT_ENABLED=True,
        APIX_CANONICAL_PAYMENT_DEMO_RUNTIME_ENABLED=True,
        APIX_CANONICAL_PAYMENT_MAX_SUBJECTS=[101],
        APIX_INTERNAL_MAX_KEYS={"fixture": SecretStr("service-fixture-" + "x"*32)},
        APIX_CANONICAL_PAYMENT_DEMO_MERCHANT_ALIAS="demo-fixture",
        APIX_CANONICAL_PAYMENT_DEMO_TERMINAL=SecretStr("fixtureDEMO"),
        APIX_CANONICAL_PAYMENT_DEMO_TERMINAL_SHA256=hashlib.sha256(b"fixtureDEMO").hexdigest(),
        APIX_CANONICAL_PAYMENT_DEMO_PASSWORD=SecretStr("fixture-password"),
        APIX_CANONICAL_PAYMENT_DEMO_BEARER=SecretStr("fixture-bearer"),
        APIX_CANONICAL_PAYMENT_DEMO_QUOTE_KEY=SecretStr("quote-fixture-" + "y"*32),
        APIX_CANONICAL_PAYMENT_DEMO_NOTIFICATION_URL="https://fixture.invalid/webhook/canonical-tbank",
        APIX_CANONICAL_PAYMENT_DEMO_CA_BUNDLE=str(ca),
        APIX_CANONICAL_PAYMENT_DEMO_CA_SHA256=hashlib.sha256(ca.read_bytes()).hexdigest(),
        APIX_CANONICAL_PAYMENT_DEMO_TAXATION="usn_income",
        APIX_CANONICAL_PAYMENT_DEMO_TAX="none",
        APIX_CANONICAL_PAYMENT_DEMO_PAYMENT_OBJECT="service",
        APIX_CANONICAL_PAYMENT_DEMO_ITEM_NAME="Fixture credits",
        APIX_CANONICAL_PAYMENT_DEMO_FFD="1.05",
        APIX_CANONICAL_PAYMENT_DEMO_PLAN_KEYS=["fixture"],
    )
    cfg.APIX_CANONICAL_PAYMENT_DEMO_REVIEW_SHA256 = demo_review_digest(cfg)
    return cfg


def never_http(request):
    pytest.fail("No DEMO HTTP on constructor or application startup")


def test_reviewed_deployment_constructor_no_charge_or_admission(tmp_path):
    cfg = fixture_config(tmp_path)
    runtime = build_demo_runtime(cfg, transport=httpx.MockTransport(never_http))
    assert runtime is not None
    assert runtime.merchant.alias == "demo-fixture"
    assert runtime.checkout_hosts == frozenset({"securepayments.tinkoff.ru"})
    assert runtime.allowed_plan_keys == frozenset({"fixture"})
    assert runtime.allow_admission is False
    assert "fixture-password" not in repr(runtime) and "quote-fixture" not in repr(runtime)
    assert "fixtureDEMO" not in repr(runtime.adapter)


@pytest.mark.parametrize("changes", [
    {"APIX_INTERNAL_LINK_ENABLED": False},
    {"APIX_CANONICAL_PAYMENT_ENABLED": False},
    {"APIX_CANONICAL_PAYMENT_DEMO_RUNTIME_ENABLED": False},
    {"APIX_CANONICAL_PAYMENT_DEMO_TERMINAL": SecretStr("fixture")},
    {"APIX_CANONICAL_PAYMENT_DEMO_PASSWORD": SecretStr("")},
    {"APIX_CANONICAL_PAYMENT_DEMO_TERMINAL_SHA256": "0"*64},
    {"APIX_CANONICAL_PAYMENT_DEMO_NOTIFICATION_URL": "http://fixture.invalid/webhook/canonical-tbank"},
    {"APIX_CANONICAL_PAYMENT_DEMO_CA_BUNDLE": ""},
    {"APIX_CANONICAL_PAYMENT_DEMO_CA_SHA256": "0"*64},
    {"APIX_CANONICAL_PAYMENT_DEMO_FFD": "1.2"},
    {"APIX_CANONICAL_PAYMENT_DEMO_TAX": ""},
    {"APIX_CANONICAL_PAYMENT_DEMO_PLAN_KEYS": []},
    {"APIX_CANONICAL_PAYMENT_MAX_SUBJECTS": []},
    {"APIX_CANONICAL_PAYMENT_MAX_SUBJECTS": [101, 101]},
    {"APIX_CANONICAL_PAYMENT_DEMO_QUOTE_KEY": SecretStr("short")},
    {"APIX_CANONICAL_PAYMENT_DEMO_QUOTE_KEY": SecretStr("service-fixture-"+"x"*32)},
    {"APIX_INTERNAL_MAX_KEYS": {}},
])
def test_bad_cfg_fails_closed_even_if_review_hash_regenerated(tmp_path, changes):
    cfg = fixture_config(tmp_path)
    for k, value in changes.items():
        setattr(cfg, k, value)
    cfg.APIX_CANONICAL_PAYMENT_DEMO_REVIEW_SHA256 = demo_review_digest(cfg)
    assert build_demo_runtime(cfg, transport=httpx.MockTransport(never_http)) is None


def test_non_demo_terminal_rejected_even_with_matching_review_and_terminal_hash(tmp_path):
    cfg = fixture_config(tmp_path)
    cfg.APIX_CANONICAL_PAYMENT_DEMO_TERMINAL = SecretStr("fixtureLIVE")
    cfg.APIX_CANONICAL_PAYMENT_DEMO_TERMINAL_SHA256 = hashlib.sha256(b"fixtureLIVE").hexdigest()
    cfg.APIX_CANONICAL_PAYMENT_DEMO_REVIEW_SHA256 = demo_review_digest(cfg)
    assert build_demo_runtime(cfg, transport=httpx.MockTransport(never_http)) is None


def test_changed_terms_require_new_review_pin(tmp_path):
    cfg = fixture_config(tmp_path)
    cfg.APIX_CANONICAL_PAYMENT_DEMO_ITEM_NAME = "Changed terms"
    assert build_demo_runtime(cfg, transport=httpx.MockTransport(never_http)) is None


def test_ca_bytes_pinned_and_non_symlink(tmp_path):
    cfg = fixture_config(tmp_path)
    ca = Path(cfg.APIX_CANONICAL_PAYMENT_DEMO_CA_BUNDLE)
    link = tmp_path / "ca-link.pem"
    link.symlink_to(ca)
    cfg.APIX_CANONICAL_PAYMENT_DEMO_CA_BUNDLE = str(link)
    assert build_demo_runtime(cfg, transport=httpx.MockTransport(never_http)) is None
    cfg.APIX_CANONICAL_PAYMENT_DEMO_CA_BUNDLE = str(ca)
    ca.write_bytes(ca.read_bytes() + b"\n")
    assert build_demo_runtime(cfg, transport=httpx.MockTransport(never_http)) is None


@pytest.mark.parametrize("case", ["default", "missing", "valid"])
def test_real_app_startup_mounts_only_valid_reviewed_demo(tmp_path, case):
    cfg = fixture_config(tmp_path)
    # Pass only synthetic values to child; no real service env or secrets read.
    values = {}
    if case != "default":
        for name in type(cfg).model_fields:
            if name.startswith("APIX_CANONICAL_PAYMENT_") or name in {"APIX_INTERNAL_LINK_ENABLED", "APIX_INTERNAL_MAX_KEYS"}:
                value = getattr(cfg, name)
                if isinstance(value, SecretStr):
                    value = value.get_secret_value()
                elif name == "APIX_INTERNAL_MAX_KEYS":
                    value = {k: v.get_secret_value() for k, v in value.items()}
                values[name] = value
        if case == "missing":
            values["APIX_CANONICAL_PAYMENT_DEMO_REVIEW_SHA256"] = ""
    payload = json.dumps(values)
    code = """
import json, sys
import httpx
from pydantic import SecretStr
from core.config import settings
from api import internal_payment
values = json.loads(sys.argv[1])
for field, value in values.items():
    if isinstance(getattr(settings, field), SecretStr):
        value = SecretStr(value)
    elif field == "APIX_INTERNAL_MAX_KEYS":
        value = {key: SecretStr(secret) for key, secret in value.items()}
    setattr(settings, field, value)
real = internal_payment.build_demo_runtime
def fail_http(request):
    raise AssertionError("Unexpected DEMO network request")
def mock_runtime(config):
    return real(config, transport=httpx.MockTransport(fail_http))
internal_payment.build_demo_runtime = mock_runtime
from main import app
assert "payments.canonical_tbank_synthetic_worker" not in sys.modules
paths = {r.path for r in app.routes}
enabled = sys.argv[2] == "valid"
assert ("/webhook/canonical-tbank" in paths) == enabled
assert ("/internal/v1/payments/admit" in paths) == enabled
runtime = internal_payment.get_payment_runtime()
assert (runtime is not None) == enabled
if runtime:
    assert not runtime.allow_admission
"""
    result = subprocess.run([sys.executable, "-B", "-c", code, payload, case],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=60)
    assert result.returncode == 0, "Application startup gate failed"


@pytest.mark.asyncio
async def test_real_demo_runtime_signed_admission_fails_closed(tmp_path):
    # Override only signer with fixture principal and DB dependency with stub:
    # _runtime succeeds but closed admission must reject before any DB access.
    from fastapi import FastAPI

    from api.internal_identity import authenticated_actor
    from api.internal_payment import get_payment_runtime, router
    from core.config import settings
    from db.session import get_session

    cfg = fixture_config(tmp_path)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[authenticated_actor] = lambda: (101, "fixture")
    app.dependency_overrides[get_payment_runtime] = lambda: build_demo_runtime(
        cfg, transport=httpx.MockTransport(never_http))
    app.dependency_overrides[get_session] = lambda: None
    old_link, old_payment = settings.APIX_INTERNAL_LINK_ENABLED, settings.APIX_CANONICAL_PAYMENT_ENABLED
    try:
        settings.APIX_INTERNAL_LINK_ENABLED = settings.APIX_CANONICAL_PAYMENT_ENABLED = True
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture.invalid") as client:
            for method, path in (("GET", "plans"), ("POST", "quote"), ("POST", "admit")):
                response = await client.request(method, "/internal/v1/payments/" + path)
                assert response.status_code == 503
    finally:
        settings.APIX_INTERNAL_LINK_ENABLED, settings.APIX_CANONICAL_PAYMENT_ENABLED = old_link, old_payment


def test_exact_nginx_callback_limit_and_no_access_log():
    nginx = (Path(__file__).resolve().parents[1] / "nginx.conf").read_text()
    blocks = nginx.split("location = /webhook/canonical-tbank {")[1:]
    assert len(blocks) == 2
    for part in blocks:
        block = part.split("}", 1)[0]
        assert "client_max_body_size 32k;" in block
        assert "access_log off;" in block
