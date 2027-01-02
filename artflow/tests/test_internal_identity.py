import hashlib
import hmac
import time
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import internal_identity as bridge
from db.models import (
    Base,
    Generation,
    GenerationStatus,
    GenerationType,
    IdentityLinkChallenge,
    InternalRateBucket,
    InternalRequestNonce,
    PlatformIdentity,
    User,
)
from db.session import get_session

SECRET = b"synthetic-dedicated-test-credential-123"
TABLES = [User.__table__, PlatformIdentity.__table__, IdentityLinkChallenge.__table__,
          InternalRequestNonce.__table__, InternalRateBucket.__table__, Generation.__table__]


def headers(method, path, actor=101, nonce=None, ts=None, body=b""):
    nonce = nonce or uuid4().hex
    ts = str(ts or int(time.time()))
    canonical = "\n".join(("apix-internal-v1", method, path, "sandbox", str(actor), ts, nonce,
                          hashlib.sha256(body).hexdigest())).encode()
    return {"X-APIX-Key-Id": "sandbox", "X-APIX-Actor": str(actor), "X-APIX-Timestamp": ts,
            "X-APIX-Nonce": nonce, "X-APIX-Signature": hmac.new(SECRET, canonical, hashlib.sha256).hexdigest()}


@pytest.fixture
async def isolated(monkeypatch):
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=TABLES))
    maker = async_sessionmaker(eng, expire_on_commit=False)
    async with maker() as s:
        s.add_all([User(id=11, tg_id=111, referral_code="r11", credits=1.5, referral_balance=5),
                   User(id=12, tg_id=112, referral_code="r12", credits=42),
                   User(id=13, tg_id=-13, referral_code="r13", credits=2)])
        await s.commit()
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_PILOT_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_ALL_MAX_ENABLED", False)
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    app = FastAPI()
    app.include_router(bridge.router)

    async def session():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_session] = session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test.example") as client:
        yield client, maker
    await eng.dispose()


@pytest.mark.asyncio
async def test_two_surface_confirmation_and_idempotency(isolated):
    client, maker = isolated
    base = "/internal/v1"
    path = base + "/links/challenges"
    response = await client.post(path, headers=headers("POST", path))
    assert response.status_code == 201
    d = response.json()
    assert d["state"] == "pending_tg" and len(d["code"]) == 22
    p = path + "/" + d["challenge_id"]
    assert (await client.get(p, headers=headers("GET", p, actor=102))).status_code == 404
    assert (await client.post(p+"/confirm", headers=headers("POST", p+"/confirm"))).status_code == 409
    async with maker() as s:
        row = await s.get(IdentityLinkChallenge, d["challenge_id"])
        assert row.digest != d["code"]
        assert not await bridge.claim_by_tg(s, 13, d["code"])
        assert await bridge.claim_by_tg(s, 11, d["code"]) == d["challenge_id"]
        assert not await bridge.confirm_by_tg(s, 12, d["challenge_id"])
        assert await bridge.confirm_by_tg(s, 11, d["challenge_id"])
    r = await client.get(p, headers=headers("GET", p))
    assert set(r.json()) == {"challenge_id", "state", "expires_at"}
    assert r.json()["state"] == "pending_max"
    for _ in range(2):
        r = await client.post(p+"/confirm", headers=headers("POST", p+"/confirm"))
        assert r.status_code == 200 and r.json()["state"] == "linked"
    me = base + "/me"
    result = (await client.get(me, headers=headers("GET", me))).json()
    assert result["linked"] and result["credits"] == "1.5" and result["referral_balance_rub"] == "5.0"
    assert set(result) == {"linked", "account_id", "credits", "referral_balance_rub"}
    assert (await client.get(me, headers=headers("GET", me, actor=102))).json() == {"linked": False}
    async with maker() as s:
        assert len((await s.scalars(select(PlatformIdentity))).all()) == 1
        assert (await s.get(User, 11)).credits == 1.5
        assert len((await s.scalars(select(User))).all()) == 3


@pytest.mark.asyncio
async def test_replay_bad_signature_scope_and_disabled(isolated, monkeypatch):
    client, _ = isolated
    p = "/internal/v1/me"
    a = headers("GET", p)
    assert (await client.get(p, headers=a)).status_code == 200
    assert (await client.get(p, headers=a)).status_code == 409
    bad = headers("GET", p)
    bad["X-APIX-Actor"] = "102"
    assert (await client.get(p, headers=bad)).status_code == 401
    assert (await client.get(p, headers=headers("GET", p, ts=int(time.time())-100))).status_code == 401
    assert (await client.get("/internal/v1/feed?limit=1", headers=headers("GET", "/internal/v1/feed?limit=2"))).status_code == 401
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_ENABLED", False)
    assert (await client.get(p, headers=headers("GET", p))).status_code == 404


@pytest.mark.asyncio
async def test_cancel_expired_and_conflict(isolated):
    client, maker = isolated
    path = "/internal/v1/links/challenges"
    a = (await client.post(path, headers=headers("POST", path))).json()
    duplicate = await client.post(path, headers=headers("POST", path))
    assert duplicate.status_code == 200 and duplicate.json()["challenge_id"] == a["challenge_id"]
    assert set(duplicate.json()) == {"challenge_id", "state", "expires_at"}
    p = path + "/" + a["challenge_id"] + "/cancel"
    assert (await client.post(p, headers=headers("POST", p))).json()["state"] == "cancelled"
    async with maker() as s:
        assert not await bridge.claim_by_tg(s, 11, a["code"])
    b = (await client.post(path, headers=headers("POST", path))).json()
    async with maker() as s:
        row = await s.get(IdentityLinkChallenge, b["challenge_id"])
        from datetime import timedelta
        row.expires_at = bridge._now() - timedelta(seconds=1)
        await s.commit()
        assert not await bridge.claim_by_tg(s, 11, b["code"])
    p = path + "/" + b["challenge_id"]
    assert (await client.get(p, headers=headers("GET", p))).json()["state"] == "expired"


@pytest.mark.asyncio
async def test_feed_public_only_and_cursor(isolated, monkeypatch, tmp_path):
    client, maker = isolated
    origin = "https://example.test"
    monkeypatch.setattr(bridge.settings, "WEB_PUBLIC_URL", origin)
    monkeypatch.setattr(bridge, "UPLOAD_ROOT", tmp_path)
    for name in ("ok.jpg", "next.jpg", "private.jpg"):
        (tmp_path / name).write_bytes(b"\xff\xd8\xffsynthetic")
    monkeypatch.setattr(bridge, "local_upload_path_from_url", lambda url: tmp_path / url.rsplit("/", 1)[-1])
    monkeypatch.setattr(bridge, "public_upload_url", lambda rel: origin+"/static/upload/"+rel)
    async with maker() as s:
        for i, url, public in [(1, origin+"/static/upload/next.jpg", True),
                                (2, "https://provider.test/out.jpg", True),
                                (3, origin+"/static/upload/private.jpg", False),
                                (4, origin+"/static/upload/ok.jpg", True)]:
            s.add(Generation(id=i, user_id=11, model="nano-banana-pro", gen_type=GenerationType.image,
                             prompt="private prompt", input_params='{"reference_images":["secret"]}',
                             status=GenerationStatus.done, result_url=url, is_public_feed=public,
                             created_at=bridge._now()))
        await s.commit()
    p = "/internal/v1/feed?limit=1"
    r = await client.get(p, headers=headers("GET", p))
    assert r.status_code == 200
    body = r.json()
    assert body["items"][0]["id"] == "4"
    assert "private" not in str(body) and "secret" not in str(body)
    p += "&cursor=" + body["next_cursor"]
    r = await client.get(p, headers=headers("GET", p))
    assert r.json()["items"][0]["id"] == "1"
    media_path = "/internal/v1/feed/4/media/0"
    assert body["items"][0]["media"][0]["url"] == origin + media_path
    assert (await client.get(media_path, headers=headers("GET", media_path))).content.startswith(b"\xff\xd8\xff")
    async with maker() as s:
        gen = await s.get(Generation, 4)
        gen.is_public_feed = False
        await s.commit()
    assert (await client.get(media_path, headers=headers("GET", media_path))).status_code == 404


@pytest.mark.asyncio
async def test_existing_actor_conflict_and_no_user_creation(isolated):
    client, maker = isolated
    path = "/internal/v1/links/challenges"
    a = (await client.post(path, headers=headers("POST", path))).json()
    b = (await client.post(path, headers=headers("POST", path, actor=102))).json()
    async with maker() as s:
        for d in (a, b):
            assert await bridge.claim_by_tg(s, 11, d["code"])
            assert await bridge.confirm_by_tg(s, 11, d["challenge_id"])
    p = path + "/" + a["challenge_id"] + "/confirm"
    assert (await client.post(p, headers=headers("POST", p))).status_code == 200
    p = path + "/" + b["challenge_id"] + "/confirm"
    assert (await client.post(p, headers=headers("POST", p, actor=102))).status_code == 409
    async with maker() as s:
        assert len((await s.scalars(select(PlatformIdentity))).all()) == 1
        assert (await s.get(User, 11)).credits == 1.5


@pytest.mark.asyncio
async def test_tg_private_existing_only_middleware_and_handler(isolated):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from aiogram.types import Update

    from bot.handlers.platform_link import link_command, link_confirm
    from bot.middlewares.auth import AuthMiddleware
    client, maker = isolated
    path = "/internal/v1/links/challenges"
    d = (await client.post(path, headers=headers("POST", path))).json()
    sender = SimpleNamespace(id=111, is_bot=False)
    message = SimpleNamespace(chat=SimpleNamespace(type="private", id=111), from_user=sender, answer=AsyncMock())
    async with maker() as s:
        user = await s.get(User, 11)
        await link_command(message, SimpleNamespace(args=d["code"]), s, user)
        assert message.answer.call_count == 1
        assert message.answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "apix_link:"+d["challenge_id"]
        call = SimpleNamespace(message=message, from_user=sender, data="apix_link:"+d["challenge_id"], answer=AsyncMock())
        await link_confirm(call, s, user)
        assert call.answer.call_count == 1
        assert (await s.get(IdentityLinkChallenge, d["challenge_id"])).state == "pending_max"
        update = Update.model_validate({"update_id": 1, "message": {"message_id": 1, "date": 1760000000,
                                        "from": {"id": 999, "is_bot": False, "first_name": "Synthetic"},
                                        "chat": {"id": 999, "type": "private"}, "text": "/link "+d["code"]}})
        next_handler = AsyncMock()
        with patch("bot.middlewares.auth.repo.create_user", new_callable=AsyncMock) as create:
            await AuthMiddleware()(next_handler, update, {"session": s, "event_from_user": update.message.from_user})
            create.assert_not_awaited()
            assert next_handler.call_args.args[1]["db_user"] is None


def test_signature_shared_vector():
    key = b"test-secret-32-bytes-000000000000"
    signed = bridge.signing_bytes("GET", "/internal/v1/feed?limit=20", "max-test", "123456",
                                "1760000000", "0123456789abcdef0123456789abcdef", b"")
    assert hmac.new(key, signed, hashlib.sha256).hexdigest() == "0e1eb34e5778489e931e8a98ded12aa4148431bf0edaad08fb994c940f0e6949"


def test_additive_migration_keeps_legacy_user():
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text

    module = importlib.import_module("db.migrations.versions.065_platform_identity")
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("create table users (id integer primary key, credits float not null)"))
        conn.execute(text("insert into users values (11, 42.5)"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        assert conn.execute(text("select credits from users where id=11")).scalar_one() == 42.5
        assert {"account_platform_identities", "identity_link_challenges", "internal_request_nonces",
                "internal_rate_buckets"}.issubset(inspect(conn).get_table_names())
    engine.dispose()



@pytest.mark.asyncio
async def test_real_feed_pilot_requires_explicit_actor_and_rechecks_revocation(isolated, monkeypatch):
    client, maker = isolated
    me = "/internal/v1/me"
    feed = "/internal/v1/feed?limit=1"
    path = "/internal/v1/links/challenges"
    media = "/internal/v1/feed/4/media/0"
    for method, target in [("GET", me), ("GET", feed), ("GET", media), ("POST", path)]:
        assert (await client.request(method, target, headers=headers(method, target, actor=103))).status_code == 403
    async with maker() as s:
        assert not (await s.scalars(select(InternalRequestNonce))).all()
        assert not (await s.scalars(select(InternalRateBucket))).all()
        assert not (await s.scalars(select(IdentityLinkChallenge))).all()
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_PILOT_MAX_SUBJECTS", [])
    assert (await client.get(me, headers=headers("GET", me))).status_code == 403
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_PILOT_MAX_SUBJECTS", [101])
    created = (await client.post(path, headers=headers("POST", path))).json()
    async with maker() as s:
        assert await bridge.claim_by_tg(s, 11, created["code"])
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_PILOT_MAX_SUBJECTS", [])
    async with maker() as s:
        assert not await bridge.claim_by_tg(s, 11, created["code"])
        assert not await bridge.confirm_by_tg(s, 11, created["challenge_id"])
        assert not (await s.scalars(select(PlatformIdentity))).all()
    confirm = path + "/" + created["challenge_id"] + "/confirm"
    assert (await client.post(confirm, headers=headers("POST", confirm))).status_code == 403



@pytest.mark.asyncio
async def test_explicit_general_max_read_still_requires_signed_actor(isolated, monkeypatch):
    client, maker = isolated
    p = "/internal/v1/me"
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_PILOT_MAX_SUBJECTS", [])
    assert (await client.get(p, headers=headers("GET", p, actor=103))).status_code == 403
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_ALL_MAX_ENABLED", True)
    assert (await client.get(p, headers=headers("GET", p, actor=103))).json() == {"linked": False}
    bad = headers("GET", p, actor=104)
    bad["X-APIX-Actor"] = "105"
    assert (await client.get(p, headers=bad)).status_code == 401
    assert (await client.post("/internal/v1/payments/quote", headers=headers("POST", "/internal/v1/payments/quote", actor=103))).status_code == 404
    async with maker() as s:
        assert not (await s.scalars(select(PlatformIdentity))).all()
        assert len((await s.scalars(select(User))).all()) == 3
    monkeypatch.setattr(bridge.settings, "APIX_INTERNAL_LINK_ALL_MAX_ENABLED", False)
    assert (await client.get(p, headers=headers("GET", p, actor=103))).status_code == 403
