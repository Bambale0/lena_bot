from __future__ import annotations

from inspect import isasyncgenfunction
from unittest.mock import AsyncMock, call

import pytest
from aiogram.types import MenuButtonCommands

from main import _run_telegram_startup_step, _set_bot_commands, lifespan


@pytest.mark.asyncio
async def test_set_bot_commands_sets_chat_menu_button_to_commands() -> None:
    bot = AsyncMock()

    await _set_bot_commands(bot)

    bot.set_my_commands.assert_awaited_once()
    bot.set_chat_menu_button.assert_awaited_once()
    menu_button = bot.set_chat_menu_button.await_args.kwargs["menu_button"]
    assert isinstance(menu_button, MenuButtonCommands)


def test_fastapi_lifespan_is_an_async_context_manager() -> None:
    assert isasyncgenfunction(lifespan.__wrapped__)


@pytest.mark.asyncio
async def test_telegram_startup_retries_transient_failure(monkeypatch) -> None:
    operation = AsyncMock(side_effect=[OSError("connection reset"), None])
    sleep = AsyncMock()
    monkeypatch.setattr("main.asyncio.sleep", sleep)

    assert await _run_telegram_startup_step(operation, label="commands")
    assert operation.await_count == 2
    sleep.assert_awaited_once_with(2)


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, True])
async def test_telegram_startup_handles_exhausted_retries(monkeypatch, required) -> None:
    operation = AsyncMock(side_effect=OSError("connection reset"))
    sleep = AsyncMock()
    monkeypatch.setattr("main.asyncio.sleep", sleep)

    if required:
        with pytest.raises(OSError, match="connection reset"):
            await _run_telegram_startup_step(operation, label="webhook")
    else:
        assert not await _run_telegram_startup_step(operation, label="commands", required=False)

    assert operation.await_count == 5
    assert sleep.await_args_list == [call(2), call(4), call(8), call(16)]
