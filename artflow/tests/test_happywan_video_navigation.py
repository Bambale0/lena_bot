"""Exercise the Telegram video menus rendered by the actual callbacks."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ChatType

from api import happywan_checkout
from bot.handlers import video_gen, video_wizard


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("screen", ["home", "advanced", "legacy"])
@pytest.mark.parametrize("chat_type", [ChatType.PRIVATE, ChatType.SUPERGROUP])
async def test_generic_happywan_entry_appears_only_in_all_video_models(monkeypatch, enabled, screen, chat_type):
    session = object()
    call = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(type=chat_type)), from_user=SimpleNamespace(id=1))
    state = AsyncMock()
    guard = AsyncMock(return_value=enabled)
    edit = AsyncMock()
    module = video_gen if screen == "legacy" else video_wizard
    monkeypatch.setattr(happywan_checkout, "happywan_is_open", guard)
    monkeypatch.setattr(module, "safe_edit_message", edit)
    monkeypatch.setattr(module, "safe_answer_callback", AsyncMock())
    if screen == "advanced":
        monkeypatch.setattr(video_wizard.repo, "get_all_model_costs", AsyncMock(return_value=[]))
        monkeypatch.setattr(video_wizard, "visible_model_costs", AsyncMock(return_value=[]))
        await video_wizard.open_advanced_video_models(call, state, session)
    elif screen == "legacy":
        await video_gen.cb_video_menu(call, session, state)
    else:
        await video_wizard.open_video_wizard(call, state, session)

    rows = edit.await_args.kwargs["reply_markup"].inline_keyboard
    callbacks = [button.callback_data for row in rows for button in row]
    should_read_flag = screen == "advanced" and chat_type == ChatType.PRIVATE
    if should_read_flag:
        guard.assert_awaited_once_with(session)
    else:
        guard.assert_not_awaited()
    assert callbacks.count("hw:start") == int(should_read_flag and enabled)
    assert "hw:photo" not in callbacks
    if screen == "home":
        assert "vid_wizard:advanced" in callbacks
        assert "vid_wizard:scenario:image" in callbacks
    if should_read_flag and enabled:
        assert rows[0][0].text == "HappyWan · Видео"
