from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import music_gen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "balance", "atomic_result", "balance_after", "expected", "should_reserve"),
    [
        ("x" * 501, 30, None, None, "максимум 500", False),
        ("x" * 500, 7.5, None, None, "не хватает <b>12.5</b>", False),
        ("x" * 500, 30, False, 7.5, "не хватает <b>12.5</b>", True),
    ],
)
async def test_suno_telegram_preflight(
    monkeypatch, text, balance, atomic_result, balance_after, expected, should_reserve,
):
    user = SimpleNamespace(credits=balance, id=1)
    model = SimpleNamespace(credits=20, model_key="suno/v5.5")
    monkeypatch.setattr(music_gen, "_resolve_active_music_model", AsyncMock(return_value=model))
    reserve = AsyncMock(return_value=atomic_result)
    create_generation = AsyncMock()
    submit = AsyncMock()
    monkeypatch.setattr(music_gen.repo, "spend_credits", reserve)
    monkeypatch.setattr(music_gen.repo, "create_generation", create_generation)
    monkeypatch.setattr(music_gen, "create_music_task", submit)

    async def refresh(target, attribute_names):
        assert attribute_names == ["credits"]
        target.credits = balance_after

    session = SimpleNamespace(refresh=AsyncMock(side_effect=refresh))
    state = SimpleNamespace(get_data=AsyncMock(return_value={}), clear=AsyncMock())
    message = SimpleNamespace(text=text, answer=AsyncMock())
    await music_gen.music_prompt(message, state, session, user)
    assert expected in message.answer.await_args.args[0]
    assert reserve.await_count == int(should_reserve)
    create_generation.assert_not_awaited()
    submit.assert_not_awaited()
    state.clear.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", ["suno/v5.5", "suno/v5.0"])
async def test_suno_telegram_preflight_keeps_tariff_and_model_aligned(monkeypatch, configured):
    user = SimpleNamespace(credits=30, id=1)
    model = SimpleNamespace(credits=20, model_key="suno/v5.5")
    monkeypatch.setattr(music_gen, "_resolve_active_music_model", AsyncMock(return_value=model))
    reserve = AsyncMock(return_value=True)
    create_generation = AsyncMock(return_value=SimpleNamespace(id=12))
    submit = AsyncMock(return_value="mocked-task")
    monkeypatch.setattr(music_gen.repo, "spend_credits", reserve)
    monkeypatch.setattr(music_gen.repo, "create_generation", create_generation)
    monkeypatch.setattr(music_gen.repo, "update_generation_task", AsyncMock())
    monkeypatch.setattr(music_gen, "create_music_task", submit)
    monkeypatch.setattr(music_gen, "register_task", lambda *_: None)
    monkeypatch.setattr(music_gen, "register_miniapp_task", lambda *_: None)
    session = SimpleNamespace()
    state = SimpleNamespace(get_data=AsyncMock(return_value={"music_model_key": configured}), clear=AsyncMock())
    message = SimpleNamespace(text="x" * 500, from_user=SimpleNamespace(id=31), answer=AsyncMock())
    await music_gen.music_prompt(message, state, session, user)
    if configured != model.model_key:
        assert "Модель или цена могли измениться" in message.answer.await_args.args[0]
        reserve.assert_not_awaited()
        submit.assert_not_awaited()
        state.clear.assert_not_awaited()
        return
    reserve.assert_awaited_once_with(session, 1, 20.0)
    submit.assert_awaited_once_with(message.text, False, model_key="suno/v5.5")
    state.clear.assert_awaited_once()
