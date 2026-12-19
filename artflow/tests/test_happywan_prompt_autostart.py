from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.happywan_checkout import HappyWanInput
from bot.handlers import happywan


def _scene(*, price=10.0, scenario="text"):
    storage = {"draft": HappyWanInput(duration=5, scenario=scenario).model_dump(),
               "intent": "c427a5af-4366-41f3-9167-84c427192282", "prompt": "", "shown_price": price}

    async def get_data():
        return dict(storage)

    async def update_data(**updates):
        storage.update(updates)

    state = SimpleNamespace(get_data=get_data, update_data=update_data, clear=AsyncMock(side_effect=storage.clear))
    person = SimpleNamespace(id=1)
    session = SimpleNamespace(rollback=AsyncMock())
    return storage, state, person, session


def _message(text, message_id=1):
    return SimpleNamespace(text=text, message_id=message_id, answer=AsyncMock())


@pytest.fixture
def checkout(monkeypatch):
    quote = AsyncMock(return_value={"cost_credits": 10.0, "can_run": True, "billable_seconds": 5.0})
    admit = AsyncMock(return_value=SimpleNamespace(id=42))
    monkeypatch.setattr(happywan, "happywan_quote_response", quote)
    monkeypatch.setattr(happywan, "create_happywan_job", admit)
    return quote, admit


@pytest.mark.asyncio
async def test_complete_prompt_queues_once_at_displayed_price(checkout):
    _, admit = checkout
    _, state, person, session = _scene()
    await happywan.prompt(_message("Девушка идёт в тумане"), state, session, person)
    admit.assert_awaited_once()
    request = admit.await_args.args[0]
    assert request.prompt == "Девушка идёт в тумане"
    assert request.quoted_credits == 10.0
    state.clear.assert_awaited_once()


@pytest.mark.asyncio
async def test_higher_price_needs_another_intentional_send(checkout):
    quote, admit = checkout
    quote.return_value["cost_credits"] = 12.0
    _, state, person, session = _scene()
    first = _message("Видео", 10)
    await happywan.prompt(first, state, session, person)
    admit.assert_not_awaited()
    assert "12" in first.answer.await_args.args[0]
    await happywan.prompt(first, state, session, person)
    admit.assert_not_awaited()
    await happywan.prompt(_message("Видео", 11), state, session, person)
    admit.assert_awaited_once()
    assert admit.await_args.args[0].quoted_credits == 12.0


@pytest.mark.asyncio
async def test_pasted_telegram_fragments_wait_then_queue_verbatim_once(checkout):
    _, admit = checkout
    _, state, person, session = _scene()
    first = "a" * 4095 + " "
    await happywan.prompt(_message(first, 1), state, session, person)
    await happywan.prompt(_message(first, 1), state, session, person)
    admit.assert_not_awaited()
    await happywan.prompt(_message("последняя часть", 2), state, session, person)
    admit.assert_awaited_once()
    assert admit.await_args.args[0].prompt == first + "последняя часть"


@pytest.mark.asyncio
async def test_no_displayed_price_does_not_spend_on_first_unpriced_prompt(checkout):
    _, admit = checkout
    _, state, person, session = _scene(price=None)
    message = _message("Новый ролик")
    await happywan.prompt(message, state, session, person)
    admit.assert_not_awaited()
    assert "10" in message.answer.await_args.args[0]



@pytest.mark.asyncio
async def test_uncertain_retry_keeps_confirmed_cap_and_same_intent(checkout):
    from fastapi import HTTPException

    quote, admit = checkout
    admit.side_effect = [HTTPException(503, "Unknown"), SimpleNamespace(id=42)]
    _, state, person, session = _scene()
    await happywan.prompt(_message("Видео", 10), state, session, person)
    await happywan.prompt(_message("Другой промпт", 11), state, session, person)
    await happywan.prompt(_message("Видео", 12), state, session, person)
    quote.assert_awaited_once()
    calls = [call.args[0] for call in admit.await_args_list]
    assert len(calls) == 2 and calls[0].intent_id == calls[1].intent_id
    assert {request.quoted_credits for request in calls} == {10.0}


@pytest.mark.asyncio
async def test_compose_refreshes_expired_actor_before_requote(checkout):
    from fastapi import HTTPException

    quote, admit = checkout
    _, state, _, session = _scene()
    from sqlalchemy.exc import MissingGreenlet

    expired = False

    class Actor:
        @property
        def id(self):
            if expired:
                raise MissingGreenlet("attribute expired by rollback")
            return 1

    async def rollback():
        nonlocal expired
        expired = True

    async def refresh(actor):
        nonlocal expired
        assert actor is user and expired
        expired = False

    user = Actor()
    session.rollback = AsyncMock(side_effect=rollback)
    session.refresh = AsyncMock(side_effect=refresh)

    async def read_actor(_body, _prompt, _session, actor):
        assert actor.id == 1
        return {"cost_credits": 10.0, "can_run": True, "billable_seconds": 5.0}

    quote.side_effect = read_actor
    admit.side_effect = HTTPException(409, "Конфликт стоимости")
    message = _message("Тестовый ролик")
    await happywan.prompt(message, state, session, user)
    session.rollback.assert_awaited_once()
    session.refresh.assert_awaited_once_with(user)
    admit.assert_awaited_once()
    assert quote.await_count == 2
    assert "Отправь промпт ещё раз" in message.answer.await_args.args[0]

@pytest.mark.asyncio
async def test_shortfall_shows_active_topup_packages_without_launch(checkout, monkeypatch):
    quote, admit = checkout
    quote.return_value["can_run"] = False
    storage, state, person, session = _scene()
    person.language = "ru"
    plan = SimpleNamespace(key="test", label="Тест", credits=100, price_rub=200)
    get_plans = AsyncMock(return_value=[plan])
    monkeypatch.setattr("db.repository.get_active_price_plans", get_plans)
    monkeypatch.setattr("bot.keyboards.payment.settings.TRIBUTE_API_KEY", "")
    message = _message("Видео")
    await happywan.prompt(message, state, session, person)
    admit.assert_not_awaited()
    state.clear.assert_not_awaited()
    get_plans.assert_awaited_once_with(session)
    markup = message.answer.await_args.kwargs["reply_markup"]
    assert any(button.callback_data == "topup:plan:test" for row in markup.inline_keyboard for button in row)
    assert storage["intent"]
