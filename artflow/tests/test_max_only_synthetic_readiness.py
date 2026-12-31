"""Cross-surface readiness fixture; not a registration or nullable schema migration."""
from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_canonical_av_probe import silent_wav
from test_canonical_private_media import chunk_headers, photo, sha
from test_internal_identity import SECRET, headers

from api import (
    internal_feed_write,
    internal_generation_read,
    internal_identity,
    internal_media,
    internal_payment,
    internal_photo_edit,
)
from core.canonical_av_probe import BoundedAVProbe
from core.canonical_media_storage import PrivatePhotoStorage
from core.config import settings
from db.canonical_generation_models import CanonicalAdmission, CanonicalSubmissionOutbox
from db.canonical_media import MediaRuntime
from db.canonical_payments import Merchant
from db.canonical_photo_edit import EditStorage
from db.canonical_photo_edit_worker import EditRuntime
from db.models import (
    Base,
    CreditLedgerEntry,
    Generation,
    GenerationStatus,
    GenerationType,
    IdentityLinkChallenge,
    ModelCost,
    PlatformIdentity,
    ProviderRoutingSetting,
    User,
)
from db.session import get_session


@pytest.mark.asyncio
async def test_max_only_signed_and_legacy_conflict_readiness_fixture(monkeypatch, tmp_path):
    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {"/fixture", "/apix_session_migration_test"}:
        pytest.fail("Use only a dedicated local test DB")
    origin = "https://fixture.example"
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0yQAAAAASUVORK5CYII=")
    (tmp_path / "fixture.png").write_bytes(png)
    (tmp_path / "second.png").write_bytes(png)
    monkeypatch.setattr("api.public_files.UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr("api.internal_identity.UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", origin)
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", origin)
    monkeypatch.setattr(settings, "STATIC_UPLOAD_URL_PATH", "/static/upload")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_URL_PATH", "/static/upload")
    url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    schema = "max_readiness_" + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            def install(sync):
                Base.metadata.create_all(sync, tables=[
                    t for t in Base.metadata.sorted_tables if not (
                        t.name.startswith("canonical_generation_") or t.name.startswith("canonical_payment_")
                        or t.name.startswith("canonical_media_")
                        or t.name in {"canonical_feed_revisions", "canonical_account_registration_challenges"})
                ])
                sync.execute(text("ALTER TABLE users ALTER COLUMN tg_id SET NOT NULL"))
                with Operations.context(MigrationContext.configure(sync)):
                    for migration in ("066_canonical_generation", "067_canonical_feed",
                                      "068_canonical_payments", "069_canonical_checkout",
                                      "070_canonical_video_precision", "071_canonical_private_media", "072_max_only_registration", "073_canonical_private_av"):
                        importlib.import_module("db.migrations.versions."+migration).upgrade()
            await conn.run_sync(install)
            # Dedicated 073 schema rehearsal only; no production migration.
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as s:
            # Positive fixture funds are artificial existing test balance, not a
            # welcome/referral grant or evidence of any real MAX registration.
            s.add_all([
                User(id=11, tg_id=None, referral_code="max-empty", credits=0, referral_balance=0),
                User(id=12, tg_id=None, referral_code="max-fixture-funded", credits=0, referral_balance=0),
                User(id=13, tg_id=313, referral_code="legacy-tg", credits=7, referral_balance=5),
                User(id=14, tg_id=-414, referral_code="legacy-web", credits=9, referral_balance=0),
            ])
            await s.flush()
            ids = {i: str(uuid4()) for i in (11,12)}
            s.add_all([PlatformIdentity(id=opaque, platform="max", subject=i+1000, user_id=i) for i,opaque in ids.items()])
            await s.flush()
            # Deliberately funded isolated fixture AFTER zero-initial-account guard.
            # Not a real transfer, not a welcome credit and not provisioning behavior.
            await s.execute(update(User).where(User.id == 12).values(credits=3))
            s.add_all([
                ModelCost(model_key="nano-banana-2", display_name="NB2", gen_type=GenerationType.image, credits=2, is_active=True),
                ProviderRoutingSetting(model_key="nano-banana-2", primary_provider="neironych"),
                Generation(id=101, user_id=11, gen_type=GenerationType.image, model="nano-banana-2", prompt="fixture own",
                           status=GenerationStatus.done, result_url=origin+"/static/upload/fixture.png"),
                Generation(id=102, user_id=12, gen_type=GenerationType.image, model="nano-banana-2", prompt="fixture foreign",
                           status=GenerationStatus.done, result_url=origin+"/static/upload/second.png"),
            ])
        app = FastAPI()
        for router in (internal_identity.router, internal_feed_write.router, internal_generation_read.router, internal_payment.router, internal_media.router, internal_photo_edit.router):
            app.include_router(router)

        async def session():
            async with factory() as s:
                yield s

        app.dependency_overrides[get_session] = session
        monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
        monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
        monkeypatch.setattr(settings, "APIX_CANONICAL_FEED_WRITE_ENABLED", True)
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_ENABLED", True)
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", True)  # route gate only; no lifespan/worker
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [1011,1012])
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", ["nano-banana-2"])
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"nano-banana-2": [1011,1012]})
        monkeypatch.setattr(settings, "APIX_CANONICAL_PAYMENT_ENABLED", True)
        monkeypatch.setattr(settings, "APIX_CANONICAL_PAYMENT_MAX_SUBJECTS", [1011,1012])
        fake_runtime = internal_payment.PaymentRuntime(
            adapter=SimpleNamespace(merchant=Merchant("demo-fixture", "a"*64)),
            quote_key=b"fixture-only-secret-32-bytes-00000",
            checkout_hosts=frozenset({"checkout.example.test"}),
            callback_password="fixture-password", allowed_plan_keys=frozenset({"fixture"}), allow_admission=True,
        )
        app.dependency_overrides[internal_payment.get_payment_runtime] = lambda: fake_runtime
        private_root = tmp_path.parent / ("private-" + uuid4().hex)
        private_root.mkdir(mode=0o700)
        monkeypatch.setattr(internal_media, "UPLOAD_ROOT", tmp_path)
        monkeypatch.setattr(internal_photo_edit, "UPLOAD_ROOT", tmp_path)
        for flag in ("APIX_CANONICAL_MEDIA_ENABLED", "APIX_CANONICAL_MEDIA_AUDIO_ENABLED", "APIX_CANONICAL_PHOTO_EDIT_ENABLED", "APIX_CANONICAL_PHOTO_EDIT_WORKER_ENABLED", "APIX_CANONICAL_PHOTO_EDIT_LIVE_RECEIPT_ENABLED"):
            monkeypatch.setattr(settings, flag, True)
        monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_MAX_SUBJECTS", [1011,1012])
        monkeypatch.setattr(settings, "APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS", [1011,1012])
        media_runtime = MediaRuntime(PrivatePhotoStorage(private_root, max_pixels=1000000, min_free_bytes=0,
            av_probe=BoundedAVProbe(max_duration_ms=10000, max_pixels=1000000, timeout_seconds=5)),
            chunk_bytes=1024, max_object_bytes=32768, max_active_owner=4, max_active_global=8,
            max_reserved_bytes=100000, max_owner_bytes=50000, ttl_seconds=900, chunk_timeout_seconds=30)
        class NoProvider:
            async def submit(self, *args):
                raise AssertionError("No provider call permitted")
            async def observe(self, *args):
                raise AssertionError("No provider call permitted")
        app.dependency_overrides[internal_media.get_media_runtime] = lambda: media_runtime
        app.dependency_overrides[internal_photo_edit.get_edit_runtime] = lambda: EditRuntime(EditStorage(media_runtime, 12000), NoProvider())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://fixture.test") as client:
            async def send(method, path, body=None, actor=1011):
                raw = json.dumps(body).encode() if body is not None else b""
                return await client.request(method, path, content=raw, headers=headers(method, path, actor=actor, body=raw))

            async def me(actor):
                response = await send("GET", "/internal/v1/me", actor=actor)
                assert response.status_code == 200
                return response.json()

            assert await me(1011) == {"linked":True,"account_id":ids[11],"credits":"0.0","referral_balance_rub":"0.0"}
            assert (await me(1012))["account_id"] == ids[12]
            assert await me(1013) == {"linked": False}
            path = "/internal/v1/links/challenges"
            # Already-owned MAX-only identities must never open an automatic merge flow.
            assert (await send("POST", path)).status_code == 409
            assert (await send("POST", path, actor=1012)).status_code == 409
            c = await send("POST", path, actor=1013)
            assert c.status_code == 201
            async with factory() as s:
                assert not await internal_identity.claim_by_tg(s, 11, c.json()["code"])
                assert not await internal_identity.claim_by_tg(s, 14, c.json()["code"])
                assert await internal_identity.claim_by_tg(s, 13, c.json()["code"]) == c.json()["challenge_id"]
                assert await internal_identity.confirm_by_tg(s, 13, c.json()["challenge_id"])
            assert (await send("POST", path+"/"+c.json()["challenge_id"]+"/confirm", actor=1013)).status_code == 200
            assert (await me(1013))["credits"] == "7.0"
            # Stale crafted fixture pointing at a NULL account must not crash or merge.
            bogus_id = str(uuid4())
            async with factory.begin() as s:
                s.add(IdentityLinkChallenge(id=bogus_id, digest=hashlib.sha256(b"fixture-stale").hexdigest(),
                    max_subject=1014, tg_user_id=12, state="pending_max",
                    expires_at=datetime.now(timezone.utc)+timedelta(minutes=5)))
            async with factory() as s:
                assert not await internal_identity.confirm_by_tg(s, 12, bogus_id)
            assert (await send("POST", path+"/"+bogus_id+"/confirm", actor=1014)).status_code == 409

            # Canonical feed ownership and like remain independent of Telegram ID.
            pub = "/internal/v1/feed/101/publication"
            assert (await send("PUT", pub, {"published":True,"expected_revision":0}, actor=1012)).status_code == 404
            assert (await send("PUT", pub, {"published":True,"expected_revision":0})).status_code == 200
            like = await send("PUT","/internal/v1/feed/101/like",{"liked":True},actor=1012)
            assert like.status_code == 200 and like.json()["liked"] is True
            assert (await send("GET",pub,actor=1012)).status_code == 404

            # Actual signed private media under 072/073 on NULL Telegram ID.
            async def transfer(value, kind, mime):
                spec={"request_key":uuid4().hex,"size_bytes":len(value),"sha256":sha(value),"kind":kind,"mime":mime}
                start=await send("POST","/internal/v1/media/uploads",spec)
                assert start.status_code==201,start.text
                root="/internal/v1/media/uploads/"+start.json()["upload_id"]
                for index in range((len(value)+1023)//1024):
                    part=value[index*1024:(index+1)*1024]
                    target=root+"/chunks/"+str(index)
                    chunk=await client.put(target, content=part, headers=chunk_headers(target,part,actor=1011))
                    assert chunk.status_code==200,chunk.text
                response=await send("POST",root+"/commit")
                assert response.status_code==200,response.text
                meta=response.json()["media"]
                target="/internal/v1/media/"+meta["media_id"]+"/download"
                assert (await send("GET",target)).content==value
                assert (await send("GET",target,actor=1012)).status_code==404
                return meta
            image=await transfer(photo(),"image","image/png")
            audio=await transfer(silent_wav(),"audio","audio/wav")
            assert audio["duration_ms"]==1000 and audio["width"] is None
            edit={"model":"nano-banana-2","mode":"image","prompt":"fixture edit","quality":"1K","aspect_ratio":"1:1","count":1,"media_ids":[image["media_id"],image["media_id"]]}
            epath="/internal/v1/generations/photo-edit"
            assert (await send("POST",epath+"/quote",{**edit,"media_ids":[audio["media_id"]]})).status_code==404
            assert (await send("POST",epath+"/quote",edit,actor=1012)).status_code==404
            eq=await send("POST",epath+"/quote",edit)
            assert eq.status_code==201,eq.text
            assert (await send("POST",epath+"/admit",{"quote_id":eq.json()["quote_id"],"request_key":uuid4().hex})).status_code==402
            assert (await me(1011))["credits"]=="0.0"

            qdata = {"model":"nano-banana-2","prompt":"fixture", "quality":"1K","aspect_ratio":"1:1","count":1}
            gen = "/internal/v1/generations"
            empty_quote = await send("POST", gen+"/quote", qdata)
            assert empty_quote.status_code == 201
            assert (await send("POST",gen+"/admit",{"quote_id":empty_quote.json()["quote_id"],
                      "request_key":"fixture-empty-123456"})).status_code == 402
            quote = await send("POST", gen+"/quote", qdata, actor=1012)
            body = {"quote_id":quote.json()["quote_id"],"request_key":"fixture-funded-123456"}
            assert (await send("POST", gen+"/admit",body,actor=1011)).status_code == 404
            accepted = await send("POST",gen+"/admit",body,actor=1012)
            assert accepted.status_code == 202
            job_id=accepted.json()["job_id"]
            assert (await send("GET",gen+"/"+job_id,actor=1011)).status_code == 404
            assert (await send("GET",gen+"/"+job_id,actor=1012)).json()["status"] == "processing"
            assert Decimal((await me(1012))["credits"]) == Decimal("1")
            # Deliberate remaining blocker: payment runtime could exist, but NULL
            # account is not eligible. No invoice or bank adapter call.
            assert (await send("GET","/internal/v1/payments/plans")).status_code == 404
        async with factory() as s:
            assert len((await s.scalars(select(PlatformIdentity))).all()) == 3
            assert (await s.get(User, 11)).credits == 0
            assert (await s.get(User, 14)).tg_id == -414 and (await s.get(User, 14)).credits == 9
            assert len((await s.scalars(select(CanonicalAdmission))).all()) == 1
            out = (await s.scalars(select(CanonicalSubmissionOutbox))).one()
            assert out.state == "held"  # never submitted to any provider
            ledger = (await s.scalars(select(CreditLedgerEntry))).all()
            assert len(ledger) == 1 and ledger[0].user_id == 12 and float(ledger[0].delta) == -2
        assert User.__table__.c.tg_id.nullable is True
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()
