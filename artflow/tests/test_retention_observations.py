import importlib
import os
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import Headers, UploadFile

from api import public_files
from api.retention_owned_upload import write_observed_upload
from api.web import feed as web_feed
from api.web import generations
from bot.handlers import feed as bot_feed
from core.config import settings
from db import repository
from db import retention_observations as observations

MAIN_OWNER = 7


def test_single_current_alembic_head_is_retention_observations():
    config = Config()
    config.set_main_option("script_location", "db/migrations")
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["063_retention_observations"]
    assert scripts.get_revision("063_retention_observations").down_revision == "062_happywan_canary_uses"


def png() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (4, 4), "red").save(stream, "PNG")
    return stream.getvalue()


def setup_local_upload_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://media.example.test")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_URL_PATH", "/uploads")


def test_owned_writes_are_new_inodes_compatible_with_legacy_availability(monkeypatch, tmp_path):
    setup_local_upload_folder(monkeypatch, tmp_path)
    first, a = write_observed_upload(png(), "image/png")
    second, b = write_observed_upload(png(), "image/png")
    assert a.sha256 == b.sha256 and first != second and a.inode != b.inode
    assert (tmp_path / a.path_key).stat().st_nlink == 1
    assert (tmp_path / b.path_key).read_bytes() == png()
    assert generations.inspect_local_photo_reference(first) == "available"


def test_owned_path_does_not_follow_miniapp_symlink(monkeypatch, tmp_path):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (upload_root / "miniapp").symlink_to(external, target_is_directory=True)
    setup_local_upload_folder(monkeypatch, upload_root)
    with pytest.raises(OSError):
        write_observed_upload(png(), "image/png")
    assert not list(external.iterdir())


@pytest.mark.asyncio
async def test_off_or_other_owner_observations_touch_no_db(monkeypatch):
    sess = AsyncMock()
    monkeypatch.setattr(settings, "MEDIA_RETENTION_OBSERVATION_OWNER_ID", MAIN_OWNER)
    monkeypatch.setattr(settings, "MEDIA_RETENTION_OBSERVATION_ENABLED", False)
    await observations.observe_publication(sess, 40, MAIN_OWNER, published=True)
    assert not (await observations.shadow_owner_summary(sess, MAIN_OWNER))["enabled"]
    monkeypatch.setattr(settings, "MEDIA_RETENTION_OBSERVATION_ENABLED", True)
    await observations.observe_publication(sess, 40, 100, published=True)
    assert not (await observations.shadow_owner_summary(sess, 100))["enabled"]
    monkeypatch.setattr(settings, "MEDIA_RETENTION_OBSERVATION_OWNER_ID", 0)
    assert observations.observation_runtime_status() == "invalid_owner_scope"
    await observations.observe_publication(sess, 40, MAIN_OWNER, published=True)
    await repository.observe_orm_feed_publication(sess, 40, MAIN_OWNER)
    sess.execute.assert_not_awaited()
    sess.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_pg_new_transactions_only(monkeypatch, tmp_path):
    dsn = os.getenv("APIX_RETENTION_OBSERVATION_PG_FIXTURE")
    if not dsn:
        pytest.skip("isolated local PostgreSQL fixture not configured")
    locator = urlsplit(dsn)
    if locator.hostname != "127.0.0.1" or locator.path != "/apix_observation_test":
        pytest.fail("fixture only supports the disposable loopback apix_observation_test database")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "MEDIA_RETENTION_OBSERVATION_ENABLED", True)
    monkeypatch.setattr(settings, "MEDIA_RETENTION_OBSERVATION_OWNER_ID", MAIN_OWNER)
    monkeypatch.setattr(repository, "get_generation_by_id", AsyncMock(return_value=None))
    monkeypatch.setattr(generations, "AsyncSessionLocal", sessions)
    setup_local_upload_folder(monkeypatch, tmp_path)
    migration = importlib.import_module("db.migrations.versions.063_retention_observations")

    def upgrade(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

    try:
        async with engine.begin() as conn:
            await conn.execute(sa.text("CREATE TYPE generationstatus AS ENUM ('pending','processing','done','failed')"))
            await conn.execute(sa.text("CREATE TYPE generationtype AS ENUM ('image','video','music')"))
            await conn.execute(sa.text("""
                CREATE TABLE generations(id int PRIMARY KEY,user_id int NOT NULL,
                status generationstatus NOT NULL, gen_type generationtype NOT NULL,
                result_url text, source_feed_gen_id int, is_public_feed boolean NOT NULL,
                credits_spent int NOT NULL)
            """))
            await conn.execute(sa.text("""
                INSERT INTO generations VALUES
                (42,7,'done','video','local-result',NULL,false,90),
                (43,8,'done','video','local-result',NULL,false,90),
                (44,7,'done','video','previously-published',NULL,true,120)
            """))
            await conn.run_sync(upgrade)
        async with sessions() as session:
            assert (await observations.shadow_owner_summary(session, MAIN_OWNER))["events"] == 0
            await repository.share_to_feed(session, 42, MAIN_OWNER)
            await repository.remove_from_feed(session, 42, MAIN_OWNER)
            await repository.share_to_feed(session, 42, MAIN_OWNER)
            await repository.share_to_feed(session, 43, 8)
            await repository.remove_from_feed(session, 44, MAIN_OWNER)
            await repository.remove_from_feed(session, 44, MAIN_OWNER)
        async with sessions() as session:
            report = await observations.shadow_owner_summary(session, MAIN_OWNER)
            assert report["events"] == 4 and not report["lifetime_publication_known"]
            assert report["first_observed_publication"] <= report["latest_observed_publication"]
            own = await observations.shadow_generation_history(session, MAIN_OWNER, 42)
            assert own["first_observed_publication"] < own["latest_observed_withdrawal"] < own["latest_observed_publication"]
            unknown = await observations.shadow_generation_history(session, MAIN_OWNER, 44)
            assert unknown["first_observed_publication"] is None
            assert unknown["latest_observed_withdrawal"] is not None
            assert (await observations.shadow_generation_history(session, MAIN_OWNER, 43))["latest_observed_publication"] is None
            rows = (await session.execute(sa.text("SELECT status,credits_spent FROM generations ORDER BY id"))).all()
            assert rows == [("done", 90), ("done", 90), ("done", 120)]
        with monkeypatch.context() as transactional_failure:
            transactional_failure.setattr(repository, "observe_publication", AsyncMock(side_effect=RuntimeError("fixture")))
            async with sessions() as session:
                with pytest.raises(RuntimeError, match="fixture"):
                    await repository.remove_from_feed(session, 42, MAIN_OWNER)
                await session.rollback()
        async with sessions() as session:
            assert (await session.execute(sa.text("SELECT is_public_feed FROM generations WHERE id = 42"))).scalar_one()
        # Both bypass routes perform their real audit wrapper against native PG
        # without sending Telegram messages or making provider/public requests.
        fixture_generation = SimpleNamespace(
            id=42, user_id=MAIN_OWNER, gen_type="video", status="done",
            result_url="https://media.example.test/fixture.mp4", result_urls=None, source_feed_gen_id=None,
        )
        user = SimpleNamespace(id=MAIN_OWNER)
        with monkeypatch.context() as routes:
            routes.setattr(repository, "get_generation_by_id", AsyncMock(return_value=fixture_generation))
            routes.setattr(web_feed, "mirror_url", AsyncMock(return_value=fixture_generation.result_url))
            routes.setattr(public_files, "mirror_url", AsyncMock(return_value=fixture_generation.result_url))
            routes.setattr(bot_feed, "safe_answer_callback", AsyncMock())
            async with sessions() as session:
                routes.setattr(session, "refresh", AsyncMock())
                await web_feed.publish_own_generation_to_feed(42, session, user)
            async with sessions() as session:
                await bot_feed.cb_publish_generation(SimpleNamespace(data="feed:publish:42", message=None), session, user)
        async with sessions() as session:
            assert (await observations.shadow_owner_summary(session, MAIN_OWNER))["events"] == 6
        file = UploadFile(BytesIO(png()), filename="fixture.png", headers=Headers({"content-type": "image/png"}))
        await generations.upload_media(file, type("FixtureOwner", (), {"id": MAIN_OWNER})())
        async with sessions() as session:
            assert (await observations.shadow_owner_summary(session, MAIN_OWNER))["recorded_uploads"] == 1
            receipt = (await session.execute(sa.select(observations.upload_receipts))).mappings().one()
            assert receipt["owner_id"] == MAIN_OWNER
            assert receipt["inode"] == (tmp_path / receipt["path_key"]).stat().st_ino
    finally:
        await engine.dispose()
