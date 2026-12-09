from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts import activate_nano3 as op


def setup(active=False):
    rows = {
        key: SimpleNamespace(id=i, model_key=key, credits=rate, gen_type="image", is_active=active)
        for i, (key, rate) in enumerate(op.APPROVED.items(), start=1)
    }
    session = AsyncMock()
    session.execute.return_value = MagicMock(**{"scalars.return_value.all.return_value": list(rows.values())})
    return session, rows


@pytest.mark.asyncio
async def test_nano3_preview_and_only_approved_tariffs_enabled_atomically(monkeypatch):
    session, rows = setup()

    async def write(_session, model_id, values):
        assert values == {"is_active": True}
        row = next(item for item in rows.values() if item.id == model_id)
        row.is_active = True

    async def resolve(_session, model_key, *, quality):
        assert model_key == op.MODEL
        return rows[op.TIERS[quality][0]]

    writer = AsyncMock(side_effect=write)
    monkeypatch.setattr(op, "update_model_cost", writer)
    monkeypatch.setattr(op.repo, "resolve_image_model_cost", resolve)
    assert (await op.change(session, mode="preview"))["action"] == "would_enable"
    writer.assert_not_awaited()
    assert "FOR UPDATE" not in str(session.execute.await_args.args[0])
    assert (await op.change(session, mode="enable"))["action"] == "enabled"
    assert "FOR UPDATE" in str(session.execute.await_args.args[0])
    assert (await op.change(session, mode="enable"))["action"] == "already_enabled"
    assert writer.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["unapproved_rate", "partial", "wrong_type", "missing"])
async def test_nano3_fail_closed_on_drift(monkeypatch, drift):
    session, rows = setup()
    base = rows[op.MODEL]
    if drift == "unapproved_rate":
        base.credits = 2
    elif drift == "partial":
        base.is_active = True
    elif drift == "wrong_type":
        base.gen_type = "video"
    else:
        session.execute.return_value.scalars.return_value.all.return_value = list(rows.values())[1:]
    writer = AsyncMock()
    monkeypatch.setattr(op, "update_model_cost", writer)
    with pytest.raises(ValueError):
        await op.change(session, mode="enable")
    writer.assert_not_awaited()


def test_nano3_activation_workflow_is_production_only():
    workflow = (Path(__file__).parents[2] / ".github/workflows/nano3-activation.yml").read_text()
    assert "workflow_dispatch:" in workflow and "default: preview" in workflow
    assert "environment: production" in workflow and "group: apix-production-deploy" in workflow
    assert "expected !== context.sha" in workflow and "main.commit.sha !== expected" in workflow
    assert 's.context === "production/deploy"' in workflow
    assert 'git rev-parse HEAD' in workflow and '"$expected" == "$deployed"' in workflow
    assert "activate_happywan.py" not in workflow
