"""Actual isolated 072 migration & signed registration; no production schema or account."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import inspect, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_internal_identity import SECRET, headers

from api import internal_identity, internal_registration
from core.config import settings
from db import repository as repo
from db.models import (
    Base,
    CreditLedgerEntry,
    IdentityLinkChallenge,
    InternalRateBucket,
    InternalRequestNonce,
    PlatformIdentity,
    User,
)
from db.registration_models import AccountRegistrationChallenge
from db.session import get_session

MIGRATION = "db.migrations.versions.072_max_only_registration"
PREFIX = "/internal/v1/accounts/registration/challenges"
LINK = "/internal/v1/links/challenges"
ACCOUNT = "/internal/v1/accounts/registration/account"


def migrate(sync, direction):
    with Operations.context(MigrationContext.configure(sync)):
        getattr(importlib.import_module(MIGRATION), direction)()


@pytest_asyncio.fixture
async def pg():
    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {"/fixture", "/apix_session_migration_test"}:
        pytest.fail("Use only a dedicated local test DB")
    url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    schema = "max_registration_" + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[
                User.__table__, PlatformIdentity.__table__, IdentityLinkChallenge.__table__,
                InternalRateBucket.__table__, InternalRequestNonce.__table__, CreditLedgerEntry.__table__,
            ]))
            await conn.execute(text("ALTER TABLE users ALTER COLUMN tg_id SET NOT NULL"))
            await conn.execute(User.__table__.insert().values(id=101, tg_id=313, credits=8, referral_balance=2, referral_code="legacy-tg"))
            await conn.execute(User.__table__.insert().values(id=102, tg_id=-414, credits=9, referral_balance=0, referral_code="legacy-web"))
            await conn.run_sync(migrate, "upgrade")
            cols = await conn.run_sync(lambda sync: {c["name"]: c for c in inspect(sync).get_columns("users")})
            assert cols["tg_id"]["nullable"] is True
        yield engine, async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_db_deferred_invariant_and_upgrade_downgrade(pg):
    engine, factory = pg
    async def direct_user(s, uid=201, **kwargs):
        s.add(User(id=uid, tg_id=None, referral_code=f"fixture-{uid}", credits=0, referral_balance=0, **kwargs))
        await s.flush()
    # User without mapping cannot commit; direct initial nonzero / contact / referral fails.
    with pytest.raises(DBAPIError, match="requires one verified identity"):
        async with factory.begin() as s:
            await direct_user(s)
    with pytest.raises(DBAPIError, match="initial account"):
        async with factory.begin() as s:
            s.add(User(id=201, tg_id=None, referral_code="bad-grant", credits=1))
            await s.flush()
    with pytest.raises(DBAPIError, match="initial account"):
        async with factory.begin() as s:
            await direct_user(s, username="bad")
    with pytest.raises(DBAPIError, match="initial account"):
        async with factory.begin() as s:
            await direct_user(s, is_subscribed=True)
    async with factory.begin() as s:
        await direct_user(s)
        identity = PlatformIdentity(id=str(uuid4()), platform="max", subject=2001, user_id=201)
        s.add(identity)
        await s.flush()
        ident = identity.id
    # Guard direct SQL identity conversion, assignment and deletion even with replacement.
    for sql in (
        "UPDATE users SET tg_id=NULL WHERE id=101",
        "UPDATE users SET tg_id=999 WHERE id=201",
        "UPDATE account_platform_identities SET subject=2002 WHERE user_id=201",
        "UPDATE account_platform_identities SET user_id=101 WHERE user_id=201",
        "DELETE FROM account_platform_identities WHERE user_id=201",
    ):
        with pytest.raises(DBAPIError):
            async with factory.begin() as s:
                await s.execute(text(sql))
    with pytest.raises(DBAPIError, match="Retain MAX-only identity"):
        async with factory.begin() as s:
            await s.execute(text("DELETE FROM account_platform_identities WHERE user_id=201"))
            s.add(PlatformIdentity(id=str(uuid4()), platform="max", subject=2002, user_id=201))
    with pytest.raises(DBAPIError, match="matching MAX-only identity"):
        async with factory.begin() as s:
            s.add(AccountRegistrationChallenge(id=str(uuid4()), max_subject=9999, state="confirmed",
                                               identity_id=ident, expires_at=datetime.now(timezone.utc)))
    with pytest.raises(IntegrityError):
        async with factory.begin() as s:
            s.add(User(tg_id=313, credits=0, referral_code="duplicate-tg"))
            await s.flush()
    with pytest.raises(DBAPIError, match="Retain MAX-only identities"):
        async with engine.begin() as conn:
            await conn.run_sync(migrate, "downgrade")
    async with factory() as s:
        assert (await s.get(User, 101)).credits == 8
        assert (await s.get(User, 102)).tg_id == -414
        assert (await s.get(PlatformIdentity, ident)).subject == 2001
        assert await repo.get_user_by_referral_code(s, "fixture-201") is None
        assert (await repo.get_user_by_referral_code(s, "legacy-web")).id == 102
        assert (await repo.bind_user_telegram(s, user_id=102, tg_id=414)).id == 102
        assert (await s.get(User, 102)).tg_id == 414
        assert await repo.bind_user_telegram(s, user_id=201, tg_id=999) is None
    # Deletion of a fixture identity is allowed only if its owner truly removed
    # in the same transaction. No confirmed enrollment evidence exists here.
    async with factory.begin() as s:
        await s.execute(text("DELETE FROM account_platform_identities WHERE user_id=201"))
        await s.execute(text("DELETE FROM users WHERE id=201"))
    async with engine.begin() as conn:
        await conn.run_sync(migrate, "downgrade")
        cols = await conn.run_sync(lambda sync: {c["name"]: c for c in inspect(sync).get_columns("users")})
        assert cols["tg_id"]["nullable"] is False
        assert (await conn.execute(text("SELECT credits FROM users WHERE id=101"))).scalar_one() == 8
        tables = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
        assert "canonical_account_registration_challenges" not in tables


@pytest.mark.asyncio
async def test_signed_registration_concurrent_conflicts_and_zero_grants(pg, monkeypatch):
    _, factory = pg
    app = FastAPI()
    app.include_router(internal_identity.router)
    app.include_router(internal_registration.router)
    async def session():
        async with factory() as s:
            yield s
    app.dependency_overrides[get_session] = session
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_REGISTRATION_ENABLED", False)
    monkeypatch.setattr(settings, "APIX_CANONICAL_REGISTRATION_MAX_SUBJECTS", [1001,1002,1003,1004,1005])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://fixture.test") as client:
        async def send(method, path, body=None, actor=1001, nonce=None):
            raw = json.dumps(body).encode() if body is not None else b""
            return await client.request(method, path, content=raw, headers=headers(method,path,actor=actor,nonce=nonce,body=raw))
        assert (await send("POST",PREFIX)).status_code == 404
        assert (await send("GET",ACCOUNT)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_REGISTRATION_ENABLED",True)
        assert (await send("POST",PREFIX,actor=9999)).status_code == 404
        assert (await send("GET",ACCOUNT,actor=9999)).status_code == 404
        assert (await client.post(PREFIX)).status_code == 401
        assert (await send("POST",PREFIX,{"credits":100})).status_code == 422
        assert (await send("GET",ACCOUNT)).json() == {"mode":"none","payment_eligible":False}

        # Warm independent HMAC rate-bucket rows before concurrent domain
        # operations; initial auth bucket insert race intentionally fails closed.
        for actor in (1001,1002,1003,1004):
            assert (await send("GET","/internal/v1/me",actor=actor)).status_code == 200
        starts = await asyncio.gather(send("POST",PREFIX),send("POST",PREFIX))
        assert sorted(r.status_code for r in starts) == [200,201]
        ident = starts[0].json()["challenge_id"]
        assert {r.json()["challenge_id"] for r in starts} == {ident}
        base = PREFIX+"/"+ident
        assert (await send("GET",base,actor=1002)).status_code == 404
        assert (await send("POST",base+"/confirm",{"confirm":True},actor=1002)).status_code == 404
        for invalid in ({"confirm":False},{"confirm":1},{"confirm":True,"credits":1},None):
            assert (await send("POST",base+"/confirm",invalid)).status_code == 422
        assert (await send("POST",LINK)).status_code == 409
        async with factory() as s:
            assert len((await s.scalars(select(User))).all()) == 2  # no account before confirm
        confirmations = await asyncio.gather(*[send("POST",base+"/confirm",{"confirm":True}) for _ in range(2)])
        assert all(r.status_code == 200 for r in confirmations)
        account = confirmations[0].json()["account_id"]
        assert {r.json()["account_id"] for r in confirmations} == {account}
        assert (await send("POST",PREFIX)).status_code == 409
        assert (await send("POST",LINK)).status_code == 409
        assert (await send("POST",base+"/cancel")).status_code == 409
        nonce = uuid4().hex
        assert (await send("GET",base,nonce=nonce)).status_code == 200
        assert (await send("GET",base,nonce=nonce)).status_code == 409
        assert (await send("GET",ACCOUNT)).json() == {"mode":"max_only","payment_eligible":False}
        assert (await send("GET","/internal/v1/me")).json() == {
            "linked":True,"account_id":account,"credits":"0.0","referral_balance_rub":"0.0",
        }
        async with factory() as s:
            mapping = await s.get(PlatformIdentity, account)
            user = await s.get(User,mapping.user_id)
            assert user.tg_id is None and user.credits == 0 and user.referral_balance == 0
            assert not user.referrer_id and not user.username and not user.email and not user.phone
            assert not user.is_banned and await repo.get_user_by_referral_code(s,user.referral_code) is None
            assert not (await s.scalars(select(CreditLedgerEntry))).all()
            assert len((await s.scalars(select(User))).all()) == 3
        # Competing link-start and registration-start for same actor cannot
        # both admit an active challenge (shared advisory actor lock).
        race = await asyncio.gather(send("POST",LINK,actor=1002),send("POST",PREFIX,actor=1002))
        assert sorted(r.status_code for r in race) == [201,409]
        if race[0].status_code == 201:
            lid = race[0].json()["challenge_id"]
            assert (await send("POST",LINK+"/"+lid+"/cancel",actor=1002)).status_code == 200
            assert (await send("POST",PREFIX,actor=1002)).status_code == 201
        # Cancel and expire flow cannot provision, explicit new request only.
        new = await send("POST",PREFIX,actor=1003)
        p = PREFIX+"/"+new.json()["challenge_id"]
        assert (await send("POST",p+"/cancel",actor=1003)).json()["state"] == "cancelled"
        assert (await send("POST",p+"/confirm",{"confirm":True},actor=1003)).status_code == 409
        old = await send("POST",PREFIX,actor=1004)
        old_id = old.json()["challenge_id"]
        async with factory.begin() as s:
            await s.execute(update(AccountRegistrationChallenge).where(
                AccountRegistrationChallenge.id == old_id).values(expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)))
        assert (await send("GET",PREFIX+"/"+old_id,actor=1004)).json()["state"] == "expired"
        assert (await send("POST",PREFIX+"/"+old_id+"/confirm",{"confirm":True},actor=1004)).status_code == 409
        fresh = await send("POST",PREFIX,actor=1004)
        assert fresh.status_code == 201 and fresh.json()["challenge_id"] != old_id
        tg_link = await send("POST",LINK,actor=1005)
        assert tg_link.status_code == 201
        async with factory() as s:
            lid = await internal_identity.claim_by_tg(s,101,tg_link.json()["code"])
            assert lid == tg_link.json()["challenge_id"]
            assert await internal_identity.confirm_by_tg(s,101,lid)
        assert (await send("POST",LINK+"/"+lid+"/confirm",actor=1005)).status_code == 200
        assert (await send("GET",ACCOUNT,actor=1005)).json() == {"mode":"telegram_linked","payment_eligible":True}
        # Registration freeze must leave an enrolled owner able to read exact mode.
        monkeypatch.setattr(settings, "APIX_CANONICAL_REGISTRATION_ENABLED", False)
        assert (await send("GET",ACCOUNT)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_ACCOUNT_MODE_ENABLED", True)
        monkeypatch.setattr(settings, "APIX_CANONICAL_ACCOUNT_MODE_MAX_SUBJECTS", [1001,1003,1005])
        assert (await send("GET",ACCOUNT)).json() == {"mode":"max_only","payment_eligible":False}
        assert (await send("GET",ACCOUNT,actor=1005)).json() == {"mode":"telegram_linked","payment_eligible":True}
        assert (await send("GET",ACCOUNT,actor=1003)).json() == {"mode":"none","payment_eligible":False}
        assert (await send("GET",ACCOUNT,actor=1002)).status_code == 404
        assert (await client.get(ACCOUNT)).status_code == 401
        assert (await send("POST",PREFIX,actor=1003)).status_code == 404
        assert (await send("POST",base+"/confirm",{"confirm":True})).status_code == 404
        assert (await send("POST",base+"/cancel")).status_code == 404
        assert (await send("GET",base)).status_code == 404
        monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", False)
        assert (await send("GET",ACCOUNT)).status_code == 404
    with pytest.raises(DBAPIError, match="receipt is immutable"):
        async with factory.begin() as s:
            await s.execute(update(AccountRegistrationChallenge).where(
                AccountRegistrationChallenge.id == ident).values(state="cancelled", identity_id=None))
    async with factory() as s:
        assert len((await s.scalars(select(PlatformIdentity))).all()) == 2
        assert (await s.get(User,101)).credits == 8 and (await s.get(User,102)).tg_id == -414
        assert not (await s.scalars(select(CreditLedgerEntry))).all()


@pytest.mark.asyncio
async def test_fresh_actual_app_mode_read_only_signed_routes(pg):
    """Real startup mount + real PG/auth in a fresh process, no app lifespan."""
    import subprocess
    import sys
    from pathlib import Path

    engine, factory = pg
    async with engine.begin() as conn:
        schema = (await conn.execute(text("SELECT current_schema()"))).scalar_one()
    async with factory.begin() as s:
        user = User(id=201,tg_id=None,credits=0,referral_balance=0,referral_code="fixture-mode-startup")
        s.add(user)
        await s.flush()
        s.add(PlatformIdentity(id=str(uuid4()),platform="max",subject=1001,user_id=user.id))
    code = '''
import asyncio, json, os, sys
sys.path.insert(0,"tests")
from pydantic import SecretStr
from test_internal_identity import SECRET, headers
from core.config import settings
settings.APIX_INTERNAL_LINK_ENABLED = True
settings.APIX_CANONICAL_REGISTRATION_ENABLED = False
settings.APIX_CANONICAL_REGISTRATION_MAX_SUBJECTS = [1001]
settings.APIX_CANONICAL_ACCOUNT_MODE_ENABLED = True
settings.APIX_CANONICAL_ACCOUNT_MODE_MAX_SUBJECTS = [1001,1003]
settings.APIX_INTERNAL_MAX_KEYS = {"sandbox":SecretStr(SECRET.decode())}
from main import app
from db.session import get_session
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from uuid import uuid4
async def run():
    dsn=os.environ["TEST_RECONCILIATION_POSTGRES_DSN"].replace("postgresql://","postgresql+asyncpg://",1)
    engine=create_async_engine(dsn,connect_args={"server_settings":{"search_path":os.environ["CANONICAL_STARTUP_SCHEMA"]}})
    factory=async_sessionmaker(engine,expire_on_commit=False)
    async def session():
        async with factory() as s:
            yield s
    app.dependency_overrides[get_session]=session
    try:
        async with AsyncClient(transport=ASGITransport(app=app),base_url="https://fixture.invalid") as client:
            async def send(method,path,actor=1001,data=None):
                body=json.dumps(data).encode() if data is not None else b""
                return await client.request(method,path,content=body,headers=headers(method,path,actor=actor,body=body))
            mode="/internal/v1/accounts/registration/account"
            start="/internal/v1/accounts/registration/challenges"
            r=await send("GET",mode)
            assert r.status_code==200 and r.json()=={"mode":"max_only","payment_eligible":False},r.status_code
            r=await send("GET",mode,actor=1002)
            assert r.status_code==404,r.status_code
            r=await send("GET",mode,actor=1003)
            assert r.status_code==200 and r.json()=={"mode":"none","payment_eligible":False},r.status_code
            assert (await send("POST",start)).status_code==404
            assert (await send("POST",start+"/"+str(uuid4())+"/confirm",data={"confirm":True})).status_code==404
            assert (await send("POST",start+"/"+str(uuid4())+"/cancel")).status_code==404
    finally:
        await engine.dispose()
asyncio.run(run())
'''
    result=await asyncio.to_thread(subprocess.run,[sys.executable,"-B","-c",code],cwd=Path(__file__).resolve().parents[1],env={**os.environ,"CANONICAL_STARTUP_SCHEMA":schema},capture_output=True,timeout=60)
    assert result.returncode==0,"Actual startup signed read-only account-mode regression"
    async with factory() as s:
        assert not (await s.scalars(select(AccountRegistrationChallenge))).all()
        assert not (await s.scalars(select(CreditLedgerEntry))).all()
        assert (await s.get(User,201)).credits==0
