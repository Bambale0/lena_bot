"""Exercise the Telegram video menus rendered by the first matching router."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ChatType

from api import happywan_checkout
from bot.handlers import video_wizard


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("chat_type", [ChatType.PRIVATE, ChatType.SUPERGROUP])
async def test_real_video_wizard_lists_happywan_only_when_open(monkeypatch, enabled, advanced, chat_type):
    session = object()
    call = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(type=chat_type)), from_user=SimpleNamespace(id=1))
    state = AsyncMock()
    guard = AsyncMock(return_value=enabled)
    edit = AsyncMock()
    monkeypatch.setattr(happywan_checkout, "happywan_is_open", guard)
    monkeypatch.setattr(video_wizard, "safe_edit_message", edit)
    monkeypatch.setattr(video_wizard, "safe_answer_callback", AsyncMock())
    if advanced:
        monkeypatch.setattr(video_wizard.repo, "get_all_model_costs", AsyncMock(return_value=[]))
        monkeypatch.setattr(video_wizard, "visible_model_costs", AsyncMock(return_value=[]))
        await video_wizard.open_advanced_video_models(call, state, session)
    else:
        await video_wizard.open_video_wizard(call, state, session)

    rows = edit.await_args.kwargs["reply_markup"].inline_keyboard
    buttons = [button for row in rows for button in row]
    happywan = [button for button in buttons if button.callback_data == "hw:start"]
    private = chat_type == ChatType.PRIVATE
    if private:
        guard.assert_awaited_once_with(session)
    else:
        guard.assert_not_awaited()
    assert bool(happywan) is (enabled and private)
    if enabled and private:
        assert len(happywan) == 1
        assert rows[0][0].text == "HappyWan · Видео"
    assert any(button is not None and button.callback_data for button in buttons)
