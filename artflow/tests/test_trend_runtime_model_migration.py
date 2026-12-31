from __future__ import annotations

import importlib
import os
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine


def test_trend_runtime_model_repair_precedes_the_single_migration_head() -> None:
    config = Config()
    config.set_main_option("script_location", "db/migrations")
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["074_canonical_video_ref"]
    assert scripts.get_revision("074_canonical_video_ref").down_revision == "073_canonical_private_av"
    assert scripts.get_revision("073_canonical_private_av").down_revision == "072_max_only_registration"
    assert scripts.get_revision("072_max_only_registration").down_revision == "071_canonical_private_media"
    assert scripts.get_revision("071_canonical_private_media").down_revision == "070_canonical_video_precision"
    assert scripts.get_revision("070_canonical_video_precision").down_revision == "069_canonical_checkout"
    assert scripts.get_revision("069_canonical_checkout").down_revision == "068_canonical_payments"
    assert scripts.get_revision("068_canonical_payments").down_revision == "067_canonical_feed"
    assert scripts.get_revision("067_canonical_feed").down_revision == "066_canonical_generation"
    assert scripts.get_revision("066_canonical_generation").down_revision == "065_platform_identity"
    assert scripts.get_revision("065_platform_identity").down_revision == "064_winter_theme"
    assert scripts.get_revision("064_winter_theme").down_revision == "063_happywan_feed_revisions"
    assert scripts.get_revision("063_happywan_feed_revisions").down_revision == "062_happywan_canary_uses"
    assert scripts.get_revision("062_happywan_canary_uses").down_revision == "061_happywan_trend_grants"
    assert scripts.get_revision("061_happywan_trend_grants").down_revision == "060_happywan_intents"
    assert scripts.get_revision("060_happywan_intents").down_revision == "059_trend_single_unlinked_actor"
    assert scripts.get_revision("054_referral_lineage").down_revision == "053_wan_kie_primary_fallback"
    assert scripts.get_revision("053_wan_kie_primary_fallback").down_revision == "052_trend_categories"
    assert scripts.get_revision("052_trend_categories").down_revision == "051_qwen_ops_audit_actor"
    assert (
        scripts.get_revision("051_qwen_ops_audit_actor").down_revision
        == "050_kling4_ops_audit_actor"
    )
    assert (
        scripts.get_revision("050_kling4_ops_audit_actor").down_revision
        == "049_trend_runtime_model_repair"
    )
    assert scripts.get_revision("049_trend_runtime_model_repair").down_revision == "048_wan_routing"


def _exercise(connection) -> None:
    connection.execute(
        text(
            "CREATE TABLE user_prompts (id integer PRIMARY KEY, model varchar(64), tags text[] NOT NULL)"
        )
    )
    connection.execute(
        text(
            "CREATE TABLE trend_run_claims (id integer PRIMARY KEY, trend_id integer NOT NULL, "
            "status varchar(16) NOT NULL, generation_id integer)"
        )
    )
    connection.execute(
        text(
            "INSERT INTO user_prompts VALUES "
            "(70, 'bytedance/seedance-2-5__resolution=720p', "
            "ARRAY['trend','trend-video','trend-duration:10']::text[]), "
            "(71, 'bytedance/seedance-2-5', ARRAY['trend','trend-video']::text[])"
        )
    )
    connection.execute(
        text(
            "INSERT INTO trend_run_claims VALUES "
            "(1, 70, 'running', NULL), (2, 70, 'complete', 100), (3, 71, 'running', NULL)"
        )
    )

    migration = importlib.import_module("db.migrations.versions.049_trend_runtime_model_repair")
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        migration.upgrade()
        migration.upgrade()

    repaired = connection.execute(
        text("SELECT model, tags FROM user_prompts WHERE id = 70")
    ).one()
    assert repaired[0] == "bytedance/seedance-2-5"
    assert repaired[1].count("trend-resolution:720p") == 1
    assert connection.execute(
        text("SELECT id FROM trend_run_claims ORDER BY id")
    ).scalars().all() == [2, 3]


@pytest.mark.asyncio
async def test_trend_runtime_model_repair_on_disposable_postgres() -> None:
    raw_url = os.getenv("APIX_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("Disposable PostgreSQL required; configured in backend CI")
    url = make_url(raw_url)
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.database != "apix_session_migration_test"
        or url.query
    ):
        pytest.fail("APIX_TEST_POSTGRES_URL must target the dedicated loopback test database")
    engine = create_async_engine(url)
    schema = f"trend_runtime_model_{uuid4().hex}"
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                await connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                await connection.run_sync(_exercise)
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
