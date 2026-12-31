"""Rehearse the combined additive 065–073 chain against synthetic PG only."""
from __future__ import annotations

import importlib
import os
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from db.models import Base, Generation, ImageSession, ModelCost, Transaction, User

REVISIONS = (
    "065_platform_identity",
    "066_canonical_generation",
    "067_canonical_feed",
    "068_canonical_payments",
    "069_canonical_checkout",
    "070_canonical_video_precision",
    "071_canonical_private_media",
    "072_max_only_registration",
    "073_canonical_private_av",
    "074_canonical_video_ref",
)


@pytest.mark.asyncio
async def test_combined_additive_migration_rehearsal():
    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL (backend-quality CI)")
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {"/fixture", "/apix_session_migration_test"}:
        pytest.fail("Canonical migration rehearsal requires a dedicated local test DB")
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_heads() == [REVISIONS[-1]]
    predecessor = "064_winter_theme"
    for revision in REVISIONS:
        assert scripts.get_revision(revision).down_revision == predecessor
        predecessor = revision

    admin = create_async_engine(dsn.replace("postgresql://", "postgresql+asyncpg://", 1))
    schema = "canonical_integrated_" + uuid4().hex
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        dsn.replace("postgresql://", "postgresql+asyncpg://", 1),
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        # Simulate the already established 064 base tables needed by the
        # additive chain; do not reconstruct or mutate real historical data.
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[
                User.__table__, ImageSession.__table__, Generation.__table__,
                ModelCost.__table__, Transaction.__table__,
            ]))
            await conn.execute(text("ALTER TABLE users ALTER COLUMN tg_id SET NOT NULL"))
            await conn.execute(User.__table__.insert().values(id=1, tg_id=10001, credits=17, referral_code="synthetic"))
            await conn.execute(Generation.__table__.insert().values(
                id=10, user_id=1, model="nano-banana-2", gen_type="image", status="done",
                prompt="synthetic", result_url="https://fixture.invalid/result.png", is_public_feed=False,
            ))

        def migration(sync, revision, direction):
            module = importlib.import_module("db.migrations.versions." + revision)
            with Operations.context(MigrationContext.configure(sync)):
                getattr(module, direction)()

        async with engine.begin() as conn:
            for revision in REVISIONS:
                await conn.run_sync(migration, revision, "upgrade")
            assert (await conn.execute(text("SELECT credits FROM users WHERE id=1"))).scalar_one() == 17
            assert (await conn.execute(text("SELECT is_public_feed FROM generations WHERE id=10"))).scalar_one() is False
            # Verify actual visibility trigger on upgraded schema, rolling back
            # this synthetic transition so empty-schema downgrade remains valid.
            nested = await conn.begin_nested()
            await conn.execute(text("UPDATE generations SET is_public_feed=true WHERE id=10"))
            assert (await conn.execute(text("SELECT revision FROM canonical_feed_revisions WHERE generation_id=10"))).scalar_one() == 1
            await nested.rollback()
            columns = await conn.run_sync(lambda sync: {c["name"] for c in inspect(sync).get_columns("canonical_payment_invoices")})
            assert {"checkout_url", "receipt_email"} <= columns
            cols = await conn.run_sync(lambda sync: {c["name"]: c for c in inspect(sync).get_columns("users")})
            assert cols["tg_id"]["nullable"] is True
            for revision in reversed(REVISIONS[1:]):
                await conn.run_sync(migration, revision, "downgrade")
            remaining = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
            assert "account_platform_identities" in remaining
            assert not any(name.startswith("canonical_") for name in remaining)
            cols = await conn.run_sync(lambda sync: {c["name"]: c for c in inspect(sync).get_columns("users")})
            assert cols["tg_id"]["nullable"] is False
            assert (await conn.execute(text("SELECT credits FROM users WHERE id=1"))).scalar_one() == 17
            assert (await conn.execute(text("SELECT is_public_feed FROM generations WHERE id=10"))).scalar_one() is False
            # 065 intentionally refuses destructive downgrade; disable feature.
            with pytest.raises(RuntimeError, match="preserve identity link history"):
                await conn.run_sync(migration, REVISIONS[0], "downgrade")
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def test_integrated_defaults_and_route_inventory():
    from pathlib import Path

    from fastapi import FastAPI

    from api.internal_catalog import router as catalog
    from api.internal_feed_repeat import router as repeat
    from api.internal_feed_write import router as feed_write
    from api.internal_generation_read import router as generation
    from api.internal_identity import SCOPES
    from api.internal_identity import router as identity
    from api.internal_media import get_media_runtime
    from api.internal_media import router as media
    from api.internal_payment import get_payment_runtime
    from api.internal_payment import router as payment
    from api.internal_photo_edit import get_edit_runtime
    from api.internal_photo_edit import router as photo_edit
    from api.internal_registration import router as registration
    from api.internal_trends_read import router as trends
    from api.internal_video_ref import get_video_ref_runtime
    from api.internal_video_ref import router as video_ref
    from api.internal_works import router as works
    from core.config import settings

    app = FastAPI()
    for router in (identity, generation, feed_write, works, catalog, trends, payment, repeat, media, photo_edit, registration, video_ref):
        app.include_router(router)
    routes = [(method, route.path) for route in app.routes for method in getattr(route, "methods", [])]
    assert len(routes) == len(set(routes))
    expected = {
        ("GET", "/internal/v1/me"),
        ("GET", "/internal/v1/feed"),
        ("PUT", "/internal/v1/feed/{generation_id}/publication"),
        ("GET", "/internal/v1/feed/{generation_id}/like"),
        ("GET", "/internal/v1/feed/{source_id}/repeat/availability"),
        ("POST", "/internal/v1/feed/{source_id}/repeat/quote"),
        ("POST", "/internal/v1/feed/{source_id}/repeat/admit"),
        ("POST", "/internal/v1/generations/quote"),
        ("POST", "/internal/v1/generations/admit"),
        ("POST", "/internal/v1/generations/photo-edit/quote"),
        ("POST", "/internal/v1/generations/photo-edit/admit"),
        ("POST", "/internal/v1/generations/video-ref/preparations"),
        ("GET", "/internal/v1/generations/video-ref/preparations/{preparation_id}"),
        ("GET", "/internal/v1/generations/video-ref/preparations/by-request/{request_key}"),
        ("POST", "/internal/v1/generations/video-ref/preparations/{preparation_id}/cancel"),
        ("POST", "/internal/v1/generations/video-ref/quote"),
        ("POST", "/internal/v1/generations/video-ref/admit"),
        ("POST", "/internal/v1/media/uploads"),
        ("PUT", "/internal/v1/media/uploads/{upload_id}/chunks/{index}"),
        ("GET", "/internal/v1/media/{media_id}/download"),
        ("GET", "/internal/v1/works"),
        ("GET", "/internal/v1/catalog"),
        ("GET", "/internal/v1/trends"),
        ("GET", "/internal/v1/trends/{prompt_id}/preview"),
        ("POST", "/internal/v1/payments/quote"),
        ("POST", "/internal/v1/payments/admit"),
        ("POST", "/webhook/canonical-tbank"),
        ("GET", "/internal/v1/accounts/registration/account"),
        ("POST", "/internal/v1/accounts/registration/challenges"),
        ("POST", "/internal/v1/accounts/registration/challenges/{challenge_id}/confirm"),
    }
    assert expected <= set(routes)
    assert set(SCOPES) == {"link", "me:read", "feed:read", "trends:read", "generation:read",
                           "works:read", "catalog:read", "payment:pilot", "media:pilot", "photo-edit:pilot", "registration:pilot", "video-ref:pilot"}
    example = dict(line.split("=", 1) for line in Path(".env.example").read_text().splitlines()
                   if "=" in line and not line.startswith("#"))
    fields = type(settings).model_fields
    flags = {name for name in fields if name.startswith("APIX_CANONICAL_") and name.endswith("_ENABLED")}
    assert flags == {
        "APIX_CANONICAL_FEED_WRITE_ENABLED", "APIX_CANONICAL_TRENDS_READ_ENABLED",
        "APIX_CANONICAL_PAYMENT_ENABLED", "APIX_CANONICAL_PAYMENT_DEMO_RUNTIME_ENABLED", "APIX_CANONICAL_GENERATION_ENABLED",
        "APIX_CANONICAL_GENERATION_WORKER_ENABLED", "APIX_CANONICAL_CATALOG_ENABLED",
        "APIX_CANONICAL_WORKS_ENABLED", "APIX_CANONICAL_REPEAT_ENABLED", "APIX_CANONICAL_MEDIA_ENABLED",
        "APIX_CANONICAL_PHOTO_EDIT_ENABLED", "APIX_CANONICAL_PHOTO_EDIT_WORKER_ENABLED",
        "APIX_CANONICAL_PHOTO_EDIT_LIVE_RECEIPT_ENABLED",
        "APIX_CANONICAL_VIDEO_REF_ENABLED", "APIX_CANONICAL_VIDEO_REF_WORKER_ENABLED",
        "APIX_CANONICAL_VIDEO_REF_REAL_PREP_ENABLED",
        "APIX_CANONICAL_REGISTRATION_ENABLED", "APIX_CANONICAL_ACCOUNT_MODE_ENABLED",
        "APIX_CANONICAL_MEDIA_VIDEO_ENABLED", "APIX_CANONICAL_MEDIA_AUDIO_ENABLED",
    }
    for name in flags | {"APIX_INTERNAL_LINK_ENABLED"}:
        assert fields[name].default is False and example[name] == "false"
    for name in {
        "APIX_CANONICAL_PAYMENT_MAX_SUBJECTS", "APIX_CANONICAL_PAYMENT_DEMO_PLAN_KEYS", "APIX_CANONICAL_GENERATION_MAX_SUBJECTS",
        "APIX_CANONICAL_GENERATION_MODEL_KEYS", "APIX_CANONICAL_CATALOG_MAX_SUBJECTS",
        "APIX_CANONICAL_WORKS_MAX_SUBJECTS", "APIX_CANONICAL_MEDIA_MAX_SUBJECTS", "APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS",
        "APIX_CANONICAL_REGISTRATION_MAX_SUBJECTS", "APIX_CANONICAL_ACCOUNT_MODE_MAX_SUBJECTS",
        "APIX_CANONICAL_VIDEO_REF_MAX_SUBJECTS", "APIX_CANONICAL_VIDEO_REF_REAL_PREP_MAX_SUBJECTS",
        "APIX_CANONICAL_VIDEO_REF_STORAGE_HOSTS",
    }:
        assert fields[name].default == [] and example[name] == "[]"
    assert fields["APIX_CANONICAL_GENERATION_MODEL_SUBJECTS"].default == {}
    assert example["APIX_CANONICAL_GENERATION_MODEL_SUBJECTS"] == "{}"
    assert fields["APIX_INTERNAL_MAX_KEYS"].default == {} and example["APIX_INTERNAL_MAX_KEYS"] == "{}"
    assert fields["APIX_CANONICAL_GPT_CANDIDATE_DIR"].default == ""
    assert example["APIX_CANONICAL_GPT_CANDIDATE_DIR"] == ""
    for key in ("APIX_CANONICAL_MEDIA_PRIVATE_ROOT", "APIX_CANONICAL_MEDIA_LIMITS", "APIX_CANONICAL_PHOTO_EDIT_RECEIPT_VERSION", "APIX_CANONICAL_PHOTO_EDIT_MAX_TOTAL_REF_BYTES"):
        assert fields[key].default == "" and example[key] == ""
    for key in fields:
        if key.startswith("APIX_CANONICAL_PAYMENT_DEMO_") and key not in flags and key != "APIX_CANONICAL_PAYMENT_DEMO_PLAN_KEYS":
            value = fields[key].default
            assert (value.get_secret_value() if hasattr(value, "get_secret_value") else value) == ""
            assert example[key] == ""
    from core.canonical_gpt_storage import available as storage_available
    from db.canonical_photo_registry import CONTRACTS

    assert set(CONTRACTS) == {
        "nano-banana-2", "nano-banana-2.1", "nano-banana-3", "nano-banana-pro", "muse-image-2",
        "seedream/5-pro-text-to-image", "gpt-image-2-text-to-image", "gpt-image-2.5-sunburst",
        "happywan", "bytedance/seedance-2-5",
    }
    assert all(c.item()["variants"][0]["mode"] == "text" for c in CONTRACTS.values())
    assert not storage_available()
    assert get_payment_runtime() is None
    assert get_media_runtime() is None
    assert get_edit_runtime() is None
    assert get_video_ref_runtime() is None
    assert fields["APIX_CANONICAL_VIDEO_REF_TICKET_DIR"].default=="" and example["APIX_CANONICAL_VIDEO_REF_TICKET_DIR"]==""
    from main import app as production_app

    native_routes = [(method, route.path) for route in production_app.routes
                     for method in getattr(route, "methods", [])]
    # The identity router is registered but HMAC-gated; new independently
    # gated routers must not be registered on the default startup.
    assert ("GET", "/internal/v1/me") in native_routes
    assert not (expected - {("GET", "/internal/v1/me"), ("GET", "/internal/v1/feed")}) & set(native_routes)


def test_actual_startup_mounts_account_mode_without_enabling_creation():
    """Fresh actual app import, no lifespan, no DB/provider calls."""
    import subprocess
    import sys
    from pathlib import Path

    code = """
from core.config import settings
settings.APIX_INTERNAL_LINK_ENABLED = True
settings.APIX_CANONICAL_REGISTRATION_ENABLED = False
settings.APIX_CANONICAL_REGISTRATION_MAX_SUBJECTS = [101]
settings.APIX_CANONICAL_ACCOUNT_MODE_ENABLED = True
settings.APIX_CANONICAL_ACCOUNT_MODE_MAX_SUBJECTS = [101]
from main import app
from api.internal_identity import registration_scope_allowed
assert any(r.path == '/internal/v1/accounts/registration/account' and 'GET' in getattr(r, 'methods', []) for r in app.routes)
assert registration_scope_allowed(101, mode_read=True)
assert not registration_scope_allowed(101)
assert not registration_scope_allowed(102, mode_read=True)
"""
    result = subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=60)
    assert result.returncode == 0, "Actual startup account-mode-only route regression"
