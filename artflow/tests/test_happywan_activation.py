from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts import activate_happywan as op


def costs(*, active=False):
    return [
        SimpleNamespace(id=i, model_key=key, credits=rate,
                        is_active=active or i > 0, gen_type="video")
        for i, (key, rate) in enumerate(zip(op.HAPPYWAN_TARIFF_KEYS, (4, 2, 4, 6), strict=True))
    ]


def db(rows):
    session = AsyncMock()
    session.execute.return_value = MagicMock(**{"scalars.return_value.all.return_value": rows})
    return session


@pytest.mark.asyncio
async def test_preview_has_no_updates_or_locks(monkeypatch):
    rows = costs()
    session = db(rows)
    writer = AsyncMock()
    monkeypatch.setattr(op, "update_model_cost", writer)
    assert await op.change(session, mode="preview") == {
        "previous": False, "active": False, "action": "would_enable",
    }
    assert "FOR UPDATE" not in str(session.execute.await_args.args[0])
    writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_enable_updates_only_base_and_is_idempotent(monkeypatch):
    rows = costs()
    session = db(rows)

    async def write(_session, model_id, values):
        assert model_id == rows[0].id and values == {"is_active": True}
        rows[0].is_active = True

    writer = AsyncMock(side_effect=write)
    monkeypatch.setattr(op, "update_model_cost", writer)
    result = await op.change(session, mode="enable")
    assert result == {"previous": False, "active": True, "action": "enabled"}
    assert "FOR UPDATE" in str(session.execute.await_args.args[0])
    assert (await op.change(session, mode="enable"))["action"] == "already_enabled"
    writer.assert_awaited_once()


@pytest.mark.parametrize("drift", ["rate", "disabled", "missing", "kind"])
@pytest.mark.asyncio
async def test_catalog_drift_is_rejected_even_when_already_enabled(drift, monkeypatch):
    rows = costs(active=True)
    if drift == "rate":
        rows[1].credits = 3
    elif drift == "disabled":
        rows[1].is_active = False
    elif drift == "missing":
        rows.pop()
    else:
        rows[1].gen_type = "image"
    writer = AsyncMock()
    monkeypatch.setattr(op, "update_model_cost", writer)
    with pytest.raises(ValueError):
        await op.change(db(rows), mode="enable")
    writer.assert_not_awaited()


def test_workflow_requires_explicit_dispatch_and_fails_closed_on_revision():
    workflow = (Path(__file__).parents[2] / ".github/workflows/happywan-activation.yml").read_text()
    assert "workflow_dispatch:" in workflow and "default: preview" in workflow
    assert "environment: production" in workflow and "group: apix-production-deploy" in workflow
    assert "expected !== context.sha" in workflow and "main.commit.sha !== expected" in workflow
    assert 's.context === "production/deploy"' in workflow
    assert 'git rev-parse HEAD' in workflow and 'git ls-remote origin refs/heads/main' in workflow
    assert '"$expected" == "$deployed"' in workflow


@pytest.mark.asyncio
async def test_disable_changes_no_other_rows_and_is_idempotent(monkeypatch):
    rows = costs(active=True)
    session = db(rows)

    async def write(_session, model_id, values):
        assert model_id == rows[0].id and values == {"is_active": False}
        rows[0].is_active = False

    writer = AsyncMock(side_effect=write)
    monkeypatch.setattr(op, "update_model_cost", writer)
    assert (await op.change(session, mode="disable"))["action"] == "disabled"
    assert (await op.change(session, mode="disable"))["action"] == "already_disabled"
    assert [row.credits for row in rows] == [4, 2, 4, 6]
    assert all(row.is_active for row in rows[1:])
    writer.assert_awaited_once()


@pytest.mark.asyncio
async def test_enabled_catalog_for_non_admin_and_public_landing_serialize(monkeypatch):
    from api import miniapp_routes as routes

    monkeypatch.setattr(routes.settings, "NEIRONYCH_API_KEY", "fixture-key")
    rows = costs(active=True)
    for row in rows:
        row.display_name = "HappyWan"
    get_costs = AsyncMock(return_value=rows)
    monkeypatch.setattr(routes.repo, "get_all_model_costs", get_costs)
    user = SimpleNamespace(tg_id=-1)
    model = next(m.model_dump(mode="json") for m in await routes.list_video_models(session=None, user=user)
                 if m.key == "happywan")
    assert model["quality_options"] == [{"value": q, "label": q} for q in ["480p", "720p", "1080p"]]
    assert model["has_quality"] and model["counts"] == [] and "adaptive" in model["aspect_ratios"]
    assert [model["price_table"][q]["2"] for q in ["480p", "720p", "1080p"]] == [4, 8, 12]
    assert "HappyWan" in (await routes.public_models_summary(session=None))["video"]
    rows[0].is_active = False
    get_costs.return_value = rows[1:]
    assert not any(m.key == "happywan" for m in await routes.list_video_models(session=None, user=user))
    assert "HappyWan" not in (await routes.public_models_summary(session=None))["video"]
