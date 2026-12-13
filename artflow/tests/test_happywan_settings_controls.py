from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message

from api.happywan_checkout import HappyWanInput
from bot.handlers import happywan


def keyboard(data):
    return {button.callback_data: button.text for row in happywan._keyboard(data).inline_keyboard for button in row}


def make_draft(**kw):
    return HappyWanInput(**kw).model_dump()


def test_duration_buttons_cover_range_with_a_visible_current_value():
    buttons = keyboard({"draft": make_draft(duration=23), "settings_panel": "seconds"})
    assert buttons["hw:settings:seconds"].endswith("23 с")
    assert buttons["hw:step:-1"] == "−1 с"
    assert buttons["hw:step:1"] == "+1 с"
    assert buttons["hw:seconds:2"] == "2 с" and buttons["hw:seconds:45"] == "45 с"
    assert not any(len(key.encode()) > 64 for key in buttons)


def test_ratio_is_localized_and_edit_inherits_source_properties():
    format_buttons = keyboard({"draft": make_draft(), "settings_panel": "ratio"})
    assert format_buttons["hw:ratio:adaptive"] == "✓ Авто"
    assert format_buttons["hw:ratio:9:16"] == "9:16"
    edit = keyboard({"draft": make_draft(scenario="edit"), "settings_panel": "seconds"})
    assert not any(key.startswith(("hw:settings:", "hw:step:", "hw:seconds:", "hw:ratio:")) for key in edit)


@pytest.mark.asyncio
async def test_panel_caption_has_no_commands_or_none():
    message = SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock())
    await happywan._show(message, {"draft": make_draft(duration=5), "settings_panel": None})
    text = message.answer.await_args.args[0]
    assert "5 с · Авто" in text
    assert "None" not in text and "/hw" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "current", "expected", "ratio", "changes"),
    [("hw:seconds:15", 5, 15, None, True),
     ("hw:step:1", 44, 45, None, True),
     ("hw:step:1", 45, 45, None, False),
     ("hw:step:-1", 2, 2, None, False),
     ("hw:seconds:46", 5, 5, None, False),
     ("hw:ratio:9:16", 5, 5, "9:16", True),
     ("hw:ratio:2:7", 5, 5, None, False)],
)
async def test_settings_update_same_panel_without_admitting_job(monkeypatch, command, current, expected, ratio, changes):
    message = Message(message_id=7, date=datetime.now(timezone.utc), chat={"id": 1, "type": "private"})
    data = {"draft": make_draft(duration=current), "intent": "old-intent", "shown_price": 123, "panel_message_id": 7}

    async def update_data(**updates):
        data.update(updates)

    refresh, admit = AsyncMock(), AsyncMock()
    monkeypatch.setattr(happywan, "_show_compose", refresh)
    monkeypatch.setattr(happywan, "create_happywan_job", admit)
    state = SimpleNamespace(get_data=AsyncMock(return_value=data), update_data=update_data)
    await happywan.action(SimpleNamespace(answer=AsyncMock(), message=message, data=command), object(), object(), state)
    assert (data["draft"]["duration"], data["draft"]["aspect_ratio"]) == (expected, ratio)
    assert (data["intent"] != "old-intent") is changes
    if changes:
        assert data["shown_price"] is None
        assert refresh.await_args.kwargs == {"edit": True}
    else:
        refresh.assert_not_awaited()
    admit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario", "panel_message_id", "pending"), [
    ("text", 6, None), ("edit", 7, None), ("text", 7, "already submitted"),
])
async def test_stale_montage_or_pending_settings_do_not_change_state(monkeypatch, scenario, panel_message_id, pending):
    message = Message(message_id=7, date=datetime.now(timezone.utc), chat={"id": 1, "type": "private"})
    monkeypatch.setattr(Message, "answer", AsyncMock())
    data = {"draft": make_draft(duration=5, scenario=scenario), "intent": "old", "shown_price": 123,
            "panel_message_id": panel_message_id, "pending_prompt": pending}
    state = SimpleNamespace(get_data=AsyncMock(return_value=data), update_data=AsyncMock())
    await happywan.action(SimpleNamespace(answer=AsyncMock(), message=message, data="hw:seconds:20"), object(), object(), state)
    state.update_data.assert_not_awaited()
