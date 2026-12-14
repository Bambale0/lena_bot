from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Response
from pydantic import ValidationError

from api import miniapp_routes
from api.web import admin


@pytest.mark.asyncio
async def test_public_theme_is_off_by_default_and_not_cached():
    session = SimpleNamespace(get=AsyncMock(return_value=None))
    response = Response()
    assert await miniapp_routes.get_public_winter_theme(response, session) == {"enabled": False}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_public_theme_reads_current_server_state():
    row = SimpleNamespace(enabled=True, revision=4)
    session = SimpleNamespace(get=AsyncMock(return_value=row))
    assert await miniapp_routes.get_public_winter_theme(Response(), session) == {"enabled": True}
    row.enabled = False
    assert await miniapp_routes.get_public_winter_theme(Response(), session) == {"enabled": False}


@pytest.mark.asyncio
async def test_admin_theme_update_checks_permissions_and_strict_types(monkeypatch):
    monkeypatch.setattr(admin.settings, "ADMIN_IDS", [42])
    body = admin.WinterThemeUpdate(enabled=True, expected_revision=0)
    assert (await admin.admin_set_winter_theme(body, session=object(), user=None)).status_code == 401
    assert (await admin.admin_set_winter_theme(body, session=object(), user=SimpleNamespace(tg_id=7))).status_code == 403
    with pytest.raises(ValidationError):
        admin.WinterThemeUpdate(enabled="true", expected_revision=0)


@pytest.mark.asyncio
async def test_theme_change_is_audited_and_revision_checked(monkeypatch):
    monkeypatch.setattr(admin.settings, "ADMIN_IDS", [42])
    row = SimpleNamespace(enabled=False, revision=0, updated_by_admin_tg_id=None)
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one=lambda: row)), add=MagicMock(), commit=AsyncMock())
    result = await admin.admin_set_winter_theme(admin.WinterThemeUpdate(enabled=True, expected_revision=0), session=session, user=SimpleNamespace(tg_id=42))
    assert result["data"] == {"enabled": True, "revision": 1}
    audit = session.add.call_args.args[0]
    assert (audit.previous_enabled, audit.new_enabled, audit.changed_by_admin_tg_id, audit.revision) == (False, True, 42, 1)
    result = await admin.admin_set_winter_theme(admin.WinterThemeUpdate(enabled=False, expected_revision=0), session=session, user=SimpleNamespace(tg_id=42))
    assert result.status_code == 409
    assert row.enabled is True
    assert session.commit.await_count == 1


@pytest.mark.asyncio
async def test_theme_persists_in_database_and_audits_both_directions(monkeypatch):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from core.winter_theme import get_winter_theme, set_winter_theme
    from db.models import WinterThemeAudit, WinterThemePolicy

    monkeypatch.setattr(admin.settings, "ADMIN_IDS", [42])
    engine = create_engine("sqlite://")
    WinterThemePolicy.__table__.create(engine)
    WinterThemeAudit.__table__.create(engine)
    with Session(engine) as seed:
        seed.add(WinterThemePolicy(id=1, enabled=False, revision=0))
        seed.commit()

    class Bridge:
        def __init__(self, session):
            self.session = session
        async def get(self, *args):
            return self.session.get(*args)
        async def execute(self, *args):
            return self.session.execute(*args)
        def add(self, row):
            self.session.add(row)
        async def commit(self):
            self.session.commit()

    with Session(engine) as first:
        assert await set_winter_theme(Bridge(first), True, 0, admin_tg_id=42) == {"enabled": True, "revision": 1}
    with Session(engine) as second:
        assert await get_winter_theme(Bridge(second)) == {"enabled": True, "revision": 1}
        assert await set_winter_theme(Bridge(second), False, 1, admin_tg_id=42) == {"enabled": False, "revision": 2}
    with Session(engine) as third:
        assert await get_winter_theme(Bridge(third)) == {"enabled": False, "revision": 2}
        assert [(a.previous_enabled, a.new_enabled, a.revision) for a in third.scalars(select(WinterThemeAudit).order_by(WinterThemeAudit.revision))] == [(False, True, 1), (True, False, 2)]
    engine.dispose()
