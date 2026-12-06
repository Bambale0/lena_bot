from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.music_service import build_music_generation_payload
from bot.handlers import music_gen


class FakeState:
    def __init__(self):
        self.cleared = False

    async def get_data(self):
        return {"instrumental": False, "music_model_key": "suno/v5.5"}

    async def clear(self):
        self.cleared = True


class FakeMessage:
    def __init__(self, text):
        self.text = text
        self.from_user = SimpleNamespace(id=123)
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append(str(text))


class FakeSession:
    async def refresh(self, user):
        return None


@pytest.mark.asyncio
async def test_music_bot_rejects_overlong_simple_prompt_before_spending(monkeypatch):
    model = SimpleNamespace(credits=20, model_key="suno/v5.5")
    monkeypatch.setattr(music_gen, "_resolve_active_music_model", AsyncMock(return_value=model))
    spend = AsyncMock(return_value=True)
    create_task = AsyncMock(return_value="provider-task")
    monkeypatch.setattr(music_gen.repo, "spend_credits", spend)
    monkeypatch.setattr(music_gen, "create_music_task", create_task)

    def validate_without_provider_call(prompt, instrumental=False, model_key=None):
        return build_music_generation_payload(
            prompt,
            instrumental,
            callback_url="https://validation.invalid",
            model_key=model_key,
        )

    monkeypatch.setattr(music_gen, "build_music_generation_payload", validate_without_provider_call)

    message = FakeMessage("x" * 501)
    state = FakeState()
    user = SimpleNamespace(id=123, credits=100)

    await music_gen.music_prompt(message, state, FakeSession(), user)

    assert spend.await_count == 0
    assert create_task.await_count == 0
    assert state.cleared is False
    assert any("500" in answer for answer in message.answers)


@pytest.mark.asyncio
async def test_music_bot_reports_exact_missing_balance_and_preserves_prompt(monkeypatch):
    model = SimpleNamespace(credits=20, model_key="suno/v5.5")
    monkeypatch.setattr(music_gen, "_resolve_active_music_model", AsyncMock(return_value=model))
    spend = AsyncMock(return_value=True)
    monkeypatch.setattr(music_gen.repo, "spend_credits", spend)

    def validate_without_provider_call(prompt, instrumental=False, model_key=None):
        return build_music_generation_payload(
            prompt,
            instrumental,
            callback_url="https://validation.invalid",
            model_key=model_key,
        )

    monkeypatch.setattr(music_gen, "build_music_generation_payload", validate_without_provider_call)

    message = FakeMessage("short valid prompt")
    state = FakeState()
    user = SimpleNamespace(id=123, credits=12)

    await music_gen.music_prompt(message, state, FakeSession(), user)

    assert spend.await_count == 0
    assert state.cleared is False
    rendered = "\n".join(message.answers).lower()
    assert "нужно" in rendered
    assert "доступно" in rendered
    assert "не хватает" in rendered
    assert "8" in rendered
