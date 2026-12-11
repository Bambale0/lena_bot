from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from tribute_fixtures import with_tribute_offer

from api.miniapp_auth import create_web_auth_token, get_miniapp_user
from api.miniapp_routes import (
    _data_uri_from_url,
    _gen_out,
    _normalize_public_urls,
    _normalize_video_request,
)
from db import repository as repo
from db.models import GenerationStatus, GenerationType, ImageGenerationAction
from db.session import get_session
from main import app


async def fake_session():
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    result.scalar.return_value = 0
    result.scalar_one.return_value = 0
    result.scalars.return_value.all.return_value = []
    session.execute.return_value = result
    yield session


async def fake_user():
    return SimpleNamespace(
        id=1,
        tg_id=111,
        username="tester",
        full_name="Test User",
        photo_url="https://cdn.example.test/tg-avatar.jpg",
        credits=1003,
        referral_code="REF",
        referral_balance=0.0,
        is_banned=False,
    )


def stub_image_quality_prices(monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.resolve_image_model_cost",
        AsyncMock(return_value=None),
    )


@pytest.fixture
async def client(monkeypatch):
    from api import miniapp_routes
    monkeypatch.setattr(miniapp_routes, "get_nano_pro_route", AsyncMock(return_value=SimpleNamespace(primary_provider="nexus")))
    app.dependency_overrides[get_session] = fake_session
    app.dependency_overrides[get_miniapp_user] = fake_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_webapp_health_is_public() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/health")
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_missing_static_upload_returns_placeholder() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/static/upload/definitely-missing-upload.jpg")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("image/png")


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["missing.MP4", "missing.webm", "missing.mp3", "missing.bin"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_missing_non_image_upload_returns_uncacheable_404(method, filename) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, f"/static/upload/{filename}")

    assert response.status_code == 404
    assert "no-store" in response.headers["cache-control"]
    assert response.headers.get("content-type") != "image/png"


@pytest.mark.asyncio
async def test_miniapp_rejects_sensitive_spa_fallback_paths() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        dotfile_response = await client.get("/app/.env")
        traversal_response = await client.get("/app/../.env")

    assert dotfile_response.status_code == 404
    assert traversal_response.status_code == 404


@pytest.mark.asyncio
async def test_miniapp_missing_asset_does_not_fallback_to_index() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/app/assets/missing-build-file.js")

    assert response.status_code == 404, response.text
    assert "immutable" not in response.headers.get("cache-control", "")


@pytest.mark.asyncio
async def test_webapp_me_rejects_missing_init_data_without_override() -> None:
    app.dependency_overrides.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/me")
    assert response.status_code == 401, response.text


@pytest.mark.asyncio
async def test_webapp_me_accepts_standalone_web_auth_token(monkeypatch) -> None:
    app.dependency_overrides.clear()
    monkeypatch.setattr(
        "api.miniapp_auth.repo.get_user_by_tg_id",
        AsyncMock(return_value=SimpleNamespace(
            id=1,
            tg_id=111,
            username="tester",
            full_name="Test User",
            credits=1003,
            referral_code="REF",
            referral_balance=0.0,
            is_banned=False,
            language="ru",
        )),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/me", headers={"X-Web-Auth-Token": create_web_auth_token(111)})

    assert response.status_code == 200, response.text
    assert response.json()["credits"] == 1003


@pytest.mark.asyncio
async def test_upload_requires_auth() -> None:
    app.dependency_overrides.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/upload",
            files={"file": ("ref.png", b"\x89PNG\r\n\x1a\npayload", "image/png")},
        )

    assert response.status_code == 401, response.text


@pytest.mark.asyncio
async def test_upload_rejects_non_image_reference(client, monkeypatch) -> None:
    save_public_file = MagicMock()
    monkeypatch.setattr("main.save_public_file", save_public_file)

    response = await client.post(
        "/upload",
        files={"file": ("ref.txt", b"not an image", "text/plain")},
    )

    assert response.status_code == 422, response.text
    assert "Only JPEG, PNG and WebP" in response.json()["detail"]
    save_public_file.assert_not_called()


@pytest.mark.asyncio
async def test_upload_accepts_authenticated_image_reference(client, monkeypatch) -> None:
    save_public_file = MagicMock(return_value="https://example.test/static/upload/ref.png")
    monkeypatch.setattr("main.save_public_file", save_public_file)

    response = await client.post(
        "/upload",
        files={"file": ("ref.png", b"\x89PNG\r\n\x1a\npayload", "image/png")},
    )

    assert response.status_code == 200, response.text
    assert response.json()["url"] == "https://example.test/static/upload/ref.png"
    save_public_file.assert_called_once()


@pytest.mark.asyncio
async def test_photo_prompt_rejects_disguised_non_image(client, monkeypatch) -> None:
    generate_prompt = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.generate_prompt_from_photo", generate_prompt)

    response = await client.post(
        "/api/v1/photo-prompt",
        files={"file": ("fake.png", b"not an image", "image/png")},
    )

    assert response.status_code == 422, response.text
    assert "Only JPEG, PNG, WebP and GIF" in response.json()["detail"]
    generate_prompt.assert_not_awaited()


@pytest.mark.asyncio
async def test_photo_prompt_accepts_gif(client, monkeypatch) -> None:
    generate_prompt = AsyncMock(return_value="animated prompt")
    monkeypatch.setattr("api.miniapp_routes.generate_prompt_from_photo", generate_prompt)

    response = await client.post(
        "/api/v1/photo-prompt",
        files={"file": ("anim.gif", b"GIF89a" + b"payload", "image/gif")},
    )

    assert response.status_code == 200, response.text
    assert response.json()["prompt"] == "animated prompt"
    generate_prompt.assert_awaited_once()


@pytest.mark.asyncio
async def test_photo_prompt_rejects_large_file_before_provider_call(client, monkeypatch) -> None:
    generate_prompt = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.generate_prompt_from_photo", generate_prompt)
    monkeypatch.setattr("api.miniapp_routes.MAX_PHOTO_PROMPT_BYTES", 8)

    response = await client.post(
        "/api/v1/photo-prompt",
        files={"file": ("large.jpg", b"\xff\xd8\xff" + b"x" * 9, "image/jpeg")},
    )

    assert response.status_code == 413, response.text
    generate_prompt.assert_not_awaited()


@pytest.mark.asyncio
async def test_video_prompt_rejects_disguised_non_video(client, monkeypatch) -> None:
    generate_prompt = AsyncMock()
    spend = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.generate_prompt_from_video_url", generate_prompt)
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend)

    response = await client.post(
        "/api/v1/video-prompt",
        files={"file": ("fake.mp4", b"not a video", "video/mp4")},
    )

    assert response.status_code == 422, response.text
    assert "MP4, MOV and WebM" in response.json()["detail"]
    generate_prompt.assert_not_awaited()
    spend.assert_not_awaited()


@pytest.mark.asyncio
async def test_video_prompt_spends_configured_price_and_returns_prompt(client, monkeypatch) -> None:
    cost = SimpleNamespace(model_key="llm.video-prompt", display_name="Видео → промпт", credits=3.0)
    get_model_cost = AsyncMock(return_value=cost)
    spend = AsyncMock(return_value=True)
    add_credits = AsyncMock()
    save_public = MagicMock(return_value="https://cdn.example.test/video.mp4")
    delete_public = MagicMock(return_value=True)
    generate_prompt = AsyncMock(return_value="точный видеопромпт")
    monkeypatch.setattr("api.miniapp_routes.repo.get_model_cost", get_model_cost)
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend)
    monkeypatch.setattr("api.miniapp_routes.repo.add_credits", add_credits)
    monkeypatch.setattr("api.miniapp_routes.save_public_file", save_public)
    monkeypatch.setattr("api.miniapp_routes.delete_public_file", delete_public)
    monkeypatch.setattr("api.miniapp_routes.generate_prompt_from_video_url", generate_prompt)

    response = await client.post(
        "/api/v1/video-prompt",
        files={"file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42payload", "video/mp4")},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "prompt": "точный видеопромпт",
        "credits_spent": 3.0,
        "model_hint": "Видео → промпт",
    }
    get_model_cost.assert_awaited_once()
    spend.assert_awaited_once()
    assert spend.await_args.args[:3] == (ANY, 1, 3.0)
    assert spend.await_args.kwargs["entry_type"] == "video_prompt_spend"
    assert spend.await_args.kwargs["source_type"] == "llm.video-prompt"
    save_public.assert_called_once()
    assert save_public.call_args.kwargs["unique"] is True
    delete_public.assert_called_once_with("https://cdn.example.test/video.mp4")
    generate_prompt.assert_awaited_once_with("https://cdn.example.test/video.mp4")
    add_credits.assert_not_awaited()


@pytest.mark.asyncio
async def test_video_prompt_refunds_on_provider_error(client, monkeypatch) -> None:
    cost = SimpleNamespace(model_key="llm.video-prompt", display_name="Видео → промпт", credits=3.0)
    monkeypatch.setattr("api.miniapp_routes.repo.get_model_cost", AsyncMock(return_value=cost))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    add_credits = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.repo.add_credits", add_credits)
    monkeypatch.setattr("api.miniapp_routes.save_public_file", MagicMock(return_value="https://cdn.example.test/video.mp4"))
    delete_public = MagicMock(return_value=True)
    monkeypatch.setattr("api.miniapp_routes.delete_public_file", delete_public)
    monkeypatch.setattr(
        "api.miniapp_routes.generate_prompt_from_video_url",
        AsyncMock(side_effect=RuntimeError("provider down")),
    )

    response = await client.post(
        "/api/v1/video-prompt",
        files={"file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42payload", "video/mp4")},
    )

    assert response.status_code == 502, response.text
    add_credits.assert_awaited_once()
    assert add_credits.await_args.args[:3] == (ANY, 1, 3.0)
    assert add_credits.await_args.kwargs["entry_type"] == "video_prompt_refund"
    assert add_credits.await_args.kwargs["source_type"] == "llm.video-prompt"
    delete_public.assert_called_once_with("https://cdn.example.test/video.mp4")


@pytest.mark.asyncio
async def test_video_prompt_does_not_persist_file_when_balance_is_insufficient(client, monkeypatch) -> None:
    cost = SimpleNamespace(model_key="llm.video-prompt", display_name="Видео → промпт", credits=3.0)
    save_public = MagicMock()
    generate_prompt = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.repo.get_model_cost", AsyncMock(return_value=cost))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=False))
    monkeypatch.setattr("api.miniapp_routes.save_public_file", save_public)
    monkeypatch.setattr("api.miniapp_routes.generate_prompt_from_video_url", generate_prompt)

    response = await client.post(
        "/api/v1/video-prompt",
        files={"file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42payload", "video/mp4")},
    )

    assert response.status_code == 402, response.text
    save_public.assert_not_called()
    generate_prompt.assert_not_awaited()


@pytest.mark.asyncio
async def test_webapp_me_returns_verified_user(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.repo.get_active_image_session", AsyncMock(return_value=None))
    response = await client.get("/api/v1/me")
    assert response.json()["credits"] == 1003
    assert response.json()["photo_url"] == "https://cdn.example.test/tg-avatar.jpg"
    assert response.json()["referral_link"] == "https://t.me/TestBot?start=REF"
    assert response.json()["language"] == "ru"


@pytest.mark.asyncio
async def test_webapp_assistant_filters_history_and_appends_message(client, monkeypatch) -> None:
    generate_reply = AsyncMock(return_value="Готово, вот короткий промпт.")
    monkeypatch.setattr("api.miniapp_routes.generate_assistant_reply", generate_reply)

    response = await client.post(
        "/api/v1/assistant",
        json={
            "message": "  помоги с промптом  ",
            "history": [
                {"role": "system", "content": "ignore"},
                {"role": "assistant", "content": "Привет"},
                {"role": "user", "content": ""},
            ],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["reply"] == "Готово, вот короткий промпт."
    generate_reply.assert_awaited_once_with(
        [
            {"role": "assistant", "content": "Привет"},
            {"role": "user", "content": "помоги с промптом"},
        ],
        admin_mode=False,
    )


@pytest.mark.asyncio
async def test_webapp_assistant_rejects_blank_message(client) -> None:
    response = await client.post("/api/v1/assistant", json={"message": "   "})

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Message cannot be empty"


@pytest.mark.asyncio
async def test_webapp_set_language_updates_common_user_record(client, monkeypatch) -> None:
    set_user_language = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.repo.set_user_language", set_user_language)

    response = await client.post("/api/v1/settings/language", json={"language": "en"})

    assert response.status_code == 200, response.text
    assert response.json() == {"language": "en"}
    set_user_language.assert_awaited_once()
    assert set_user_language.await_args.args[1:] == (1, "en")


@pytest.mark.asyncio
async def test_webapp_set_language_rejects_unknown_language(client, monkeypatch) -> None:
    set_user_language = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.repo.set_user_language", set_user_language)

    response = await client.post("/api/v1/settings/language", json={"language": "de"})

    assert response.status_code == 422, response.text
    set_user_language.assert_not_awaited()


@pytest.mark.asyncio
async def test_webapp_set_profile_photo_saves_public_url(client, monkeypatch) -> None:
    set_user_photo_url = AsyncMock(return_value=SimpleNamespace(
        id=1,
        tg_id=111,
        username="tester",
        full_name="Test User",
        photo_url="https://cdn.example.test/avatar.png",
        credits=1003,
        referral_code="REF",
        referral_balance=0.0,
        language="ru",
    ))
    monkeypatch.setattr("api.miniapp_routes.repo.set_user_photo_url", set_user_photo_url)

    response = await client.post(
        "/api/v1/me/photo",
        json={"photo_url": "https://cdn.example.test/avatar.png"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["photo_url"] == "https://cdn.example.test/avatar.png"
    set_user_photo_url.assert_awaited_once()
    assert set_user_photo_url.await_args.args[1:] == (1, "https://cdn.example.test/avatar.png")


@pytest.mark.asyncio
async def test_webapp_set_profile_photo_rejects_blob_url(client, monkeypatch) -> None:
    set_user_photo_url = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.repo.set_user_photo_url", set_user_photo_url)

    response = await client.post("/api/v1/me/photo", json={"photo_url": "blob:local"})

    assert response.status_code == 422, response.text
    set_user_photo_url.assert_not_awaited()


@pytest.mark.asyncio
async def test_webapp_referrals_returns_counts_balance_children_and_withdrawals(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_referrals", AsyncMock(return_value=(2, 1, 0)))
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_user_referral_balance_snapshot",
        AsyncMock(return_value=SimpleNamespace(total_earned=1250.5, pending_withdrawals=300.0, available_to_withdraw=950.5)),
    )
    monkeypatch.setattr("api.miniapp_routes.repo.get_user_feed_remix_reward_rub", AsyncMock(return_value=42.75))
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_referral_commission_ledger",
        AsyncMock(return_value=[
            SimpleNamespace(
                entry=SimpleNamespace(
                    id=71,
                    transaction_id=501,
                    level=1,
                    rate=0.4,
                    payment_amount_rub=500.0,
                    amount_rub=200.0,
                    balance_after_rub=1250.5,
                    event_type="accrual",
                    created_at=datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc),
                ),
                payer=SimpleNamespace(id=15, username="child", full_name="Child User"),
                transaction=SimpleNamespace(provider=SimpleNamespace(value="tbank")),
            ),
        ]),
    )
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_user_withdrawal_requests",
        AsyncMock(return_value=[
            SimpleNamespace(
                id=9,
                amount_rub=300.0,
                payout_details="SBP",
                status=SimpleNamespace(value="pending"),
                created_at=datetime(2026, 5, 15, tzinfo=timezone.utc),
            ),
        ]),
    )

    async def fake_children(_session, _user_id, *, level: int, limit: int):
        if level != 1:
            return []
        return [
            SimpleNamespace(
                user=SimpleNamespace(id=15, username="child", full_name="Child User"),
                generations_count=4,
                paid_rub=199.0,
            ),
        ]

    monkeypatch.setattr("api.miniapp_routes.repo.get_referral_children", fake_children)

    response = await client.get("/api/v1/referrals")

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["counts"] == {"l1": 2, "l2": 1, "l3": 0}
    assert data["balance"]["available_to_withdraw"] == 950.5
    assert data["feed_remix_reward_rub"] == 42.75
    assert data["children"]["l1"][0]["username"] == "child"
    assert data["commission_ledger"][0]["transaction_id"] == 501
    assert data["commission_ledger"][0]["payer_username"] == "child"
    assert data["commission_ledger"][0]["level"] == 1
    assert data["commission_ledger"][0]["payment_amount_rub"] == 500.0
    assert data["commission_ledger"][0]["amount_rub"] == 200.0
    assert data["withdrawals"][0]["status"] == "pending"


@pytest.mark.asyncio
async def test_webapp_referral_withdrawal_creates_request(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.settings.REFERRAL_WITHDRAW_MIN_RUB", 100.0)
    create_withdrawal = AsyncMock(return_value=SimpleNamespace(
        id=10,
        amount_rub=150.0,
        payout_details="SBP +79990000000",
        status=SimpleNamespace(value="pending"),
        created_at=datetime(2026, 5, 15, tzinfo=timezone.utc),
    ))
    monkeypatch.setattr("api.miniapp_routes.repo.create_withdrawal_request", create_withdrawal)

    response = await client.post(
        "/api/v1/referrals/withdrawals",
        json={"amount_rub": 150, "payout_details": "  SBP +79990000000  "},
    )

    assert response.status_code == 201, response.text
    assert response.json()["id"] == 10
    assert create_withdrawal.await_args.kwargs["user_id"] == 1
    assert create_withdrawal.await_args.kwargs["amount_rub"] == 150
    assert create_withdrawal.await_args.kwargs["payout_details"] == "SBP +79990000000"


@pytest.mark.asyncio
async def test_webapp_referral_withdrawal_rejects_amount_below_minimum(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.settings.REFERRAL_WITHDRAW_MIN_RUB", 100.0)
    create_withdrawal = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.repo.create_withdrawal_request", create_withdrawal)

    response = await client.post(
        "/api/v1/referrals/withdrawals",
        json={"amount_rub": 99, "payout_details": "SBP +79990000000"},
    )

    assert response.status_code == 422, response.text
    create_withdrawal.assert_not_awaited()


@pytest.mark.asyncio
async def test_webapp_referral_withdrawal_reports_available_balance(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.settings.REFERRAL_WITHDRAW_MIN_RUB", 100.0)
    monkeypatch.setattr(
        "api.miniapp_routes.repo.create_withdrawal_request",
        AsyncMock(side_effect=repo.InsufficientReferralBalanceError(75.25)),
    )

    response = await client.post(
        "/api/v1/referrals/withdrawals",
        json={"amount_rub": 150, "payout_details": "SBP +79990000000"},
    )

    assert response.status_code == 402, response.text
    assert "75.25" in response.json()["detail"]


@pytest.mark.asyncio
async def test_webapp_referral_exchange_uses_standard_tariff_rate(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.settings.REFERRAL_EXCHANGE_MIN_RUB", 100.0)
    monkeypatch.setattr("api.miniapp_routes.settings.REFERRAL_EXCHANGE_RUB_PER_CREDIT", 10.0)
    exchange = AsyncMock(return_value=SimpleNamespace(
        id=11,
        amount_rub=500.0,
        amount_credits=50.0,
        payout_details="AUTO_CREDITS",
        status=SimpleNamespace(value="approved"),
        created_at=datetime(2026, 5, 15, tzinfo=timezone.utc),
    ))
    monkeypatch.setattr("api.miniapp_routes.repo.convert_referral_balance_to_credits", exchange)

    response = await client.post("/api/v1/referrals/exchange", json={"amount_rub": 500})

    assert response.status_code == 201, response.text
    data = response.json()
    assert data["amount_rub"] == 500.0
    assert data["amount_credits"] == 50.0
    assert exchange.await_args.kwargs["amount_rub"] == 500
    assert exchange.await_args.kwargs["rub_per_credit"] == 10.0


@pytest.mark.asyncio
async def test_webapp_me_normalizes_bot_username_for_referral_link(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.repo.get_active_image_session", AsyncMock(return_value=None))
    monkeypatch.setattr("api.miniapp_routes.settings.BOT_USERNAME", "@TestBot")
    response = await client.get("/api/v1/me")
    assert response.status_code == 200, response.text
    assert response.json()["referral_link"] == "https://t.me/TestBot?start=REF"


@pytest.mark.asyncio
async def test_webapp_feed_returns_items(client, monkeypatch) -> None:
    generation = SimpleNamespace(
        id=5,
        model="nano-banana-pro",
        result_url="https://cdn.example.test/a.jpg",
        result_urls='["https://cdn.example.test/a.jpg", "https://cdn.example.test/b.jpg"]',
        gen_type=GenerationType.image,
        prompt="premium prompt",
        likes_count=2,
        shares_count=1,
        user_id=1,
        created_at=None,
    )
    card = SimpleNamespace(
        generation=generation,
        username="author",
        full_name=None,
        author_photo_url="https://example.test/avatar.jpg",
        remix_count=3,
        aspect_ratio="16:9",
    )
    monkeypatch.setattr("api.miniapp_routes.repo.get_feed_generations", AsyncMock(return_value=[card]))
    response = await client.get("/api/v1/feed")
    item = response.json()[0]
    assert item["remixes"] == 3
    assert item["result_urls"] == []
    assert len(item["preview_urls"]) == 2
    for index, preview in enumerate(item["preview_urls"]):
        assert preview.startswith(f"/api/v1/feed/5/preview.webp?index={index}&output_id=")
    assert item["author_photo_url"] == "https://example.test/avatar.jpg"


@pytest.mark.asyncio
async def test_webapp_my_feed_returns_only_current_user_cards(client, monkeypatch) -> None:
    generation = SimpleNamespace(
        id=6,
        model="nano-banana-pro",
        result_url="https://cdn.example.test/mine.jpg",
        result_urls=None,
        gen_type=GenerationType.image,
        likes_count=4,
        shares_count=2,
        user_id=1,
        created_at=None,
    )
    card = SimpleNamespace(
        generation=generation,
        username="tester",
        full_name="Test User",
        author_photo_url="https://cdn.example.test/tg-avatar.jpg",
        remix_count=0,
        aspect_ratio="9:16",
    )
    get_user_feed_generations = AsyncMock(return_value=[card])
    monkeypatch.setattr("api.miniapp_routes.repo.get_user_feed_generations", get_user_feed_generations)

    response = await client.get("/api/v1/me/feed?limit=500")

    assert response.status_code == 200, response.text
    assert response.json()[0]["is_mine"] is True
    assert response.json()[0]["result_urls"] == []
    assert response.json()[0]["preview_url"].startswith("/api/v1/feed/6/preview.webp?")
    get_user_feed_generations.assert_awaited_once()
    assert get_user_feed_generations.await_args.args[1] == 1
    assert get_user_feed_generations.await_args.kwargs["limit"] == 500


@pytest.mark.asyncio
async def test_webapp_video_models_include_mode_options(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(
                model_key="grok-imagine/text-to-video",
                display_name="Grok T2V",
                credits=35,
            ),
        ]),
    )
    monkeypatch.setattr(
        "api.miniapp_routes.repo.resolve_video_model_cost",
        AsyncMock(return_value=SimpleNamespace(credits=35)),
    )
    response = await client.get("/api/v1/models/video")
    assert response.status_code == 200, response.text
    assert response.json()[0]["mode_options"] == ["fun", "normal", "spicy"]


@pytest.mark.asyncio
async def test_webapp_image_models_allow_fractional_credits(client, monkeypatch) -> None:
    stub_image_quality_prices(monkeypatch)
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(
                model_key="nano-banana-2",
                display_name="Nano Banana 2",
                credits=2.5,
            ),
        ]),
    )

    response = await client.get("/api/v1/models/image")

    assert response.status_code == 200, response.text
    assert response.json()[0]["credits"] == 2.5


@pytest.mark.asyncio
async def test_webapp_image_models_expose_quality_prices(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(
                model_key="nano-banana-pro",
                display_name="Nano Banana Pro",
                credits=4,
            ),
        ]),
    )

    async def fake_resolve(_session, model_key, *, quality=None):
        assert model_key == "nano-banana-pro"
        return SimpleNamespace(credits={"2K": 4, "4K": 5}.get(quality, 4))

    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", fake_resolve)

    response = await client.get("/api/v1/models/image")

    assert response.status_code == 200, response.text
    payload = response.json()[0]
    assert payload["quality_options"] == [
        {"value": "2K", "label": "2K"},
        {"value": "4K", "label": "4K"},
    ]
    assert payload["quality_prices"] == {"2K": 4, "4K": 5}


def test_normalize_video_request_drops_grok_i2v_ratio_for_single_ref() -> None:
    normalized = _normalize_video_request(
        model_key="grok-imagine/image-to-video",
        mode="image",
        duration=6,
        aspect_ratio="16:9",
        resolution="480p",
        image_url="https://example.test/ref-1.jpg",
        reference_urls=[],
        grok_mode="normal",
    )

    assert normalized["aspect_ratio"] is None


def test_normalize_video_request_keeps_grok_i2v_ratio_for_multi_ref() -> None:
    normalized = _normalize_video_request(
        model_key="grok-imagine/image-to-video",
        mode="image",
        duration=6,
        aspect_ratio="16:9",
        resolution="480p",
        image_url="https://example.test/ref-1.jpg",
        reference_urls=["https://example.test/ref-2.jpg"],
        grok_mode="normal",
    )

    assert normalized["aspect_ratio"] == "16:9"


def test_generation_out_includes_all_result_urls() -> None:
    gen = SimpleNamespace(
        id=55,
        model="wan/2-7-image-pro",
        gen_type=GenerationType.image,
        prompt="fashion editorial",
        status=GenerationStatus.done,
        result_url="https://example.test/1.png",
        result_urls='["https://example.test/1.png","https://example.test/2.png"]',
        credits_spent=5,
        created_at=datetime.now(timezone.utc),
        is_public_feed=False,
        is_prompt_library=False,
    )

    payload = _gen_out(gen).model_dump()

    assert payload["result_url"] == "https://example.test/1.png"
    assert payload["result_urls"] == ["https://example.test/1.png", "https://example.test/2.png"]
    assert payload["prompt"] == ""
    assert payload["prompt_hidden"] is True
    assert payload["prompt_actions_allowed"] is False


def test_generation_out_hides_feed_derivative_prompt() -> None:
    gen = SimpleNamespace(
        id=57,
        model="nano-banana-pro",
        gen_type=GenerationType.image,
        prompt="secret feed prompt",
        status=GenerationStatus.done,
        result_url="https://example.test/1.png",
        result_urls=None,
        credits_spent=5,
        created_at=datetime.now(timezone.utc),
        is_public_feed=False,
        is_prompt_library=False,
        source_feed_gen_id=44,
    )

    payload = _gen_out(gen).model_dump()

    assert payload["prompt"] == ""
    assert payload["prompt_hidden"] is True
    assert payload["prompt_actions_allowed"] is False


def test_generation_out_omits_missing_local_uploads(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("api.public_files.UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr("api.public_files.settings.STATIC_UPLOAD_URL_PATH", "/static/upload")
    gen = SimpleNamespace(
        id=56,
        model="wan/2-7-image-pro",
        gen_type=GenerationType.image,
        prompt="fashion editorial",
        status=GenerationStatus.done,
        result_url="https://example.test/static/upload/missing.jpg",
        result_urls='["https://example.test/static/upload/missing.jpg","https://cdn.test/fallback.png"]',
        credits_spent=5,
        created_at=datetime.now(timezone.utc),
        is_public_feed=False,
        is_prompt_library=False,
    )

    payload = _gen_out(gen).model_dump()

    assert payload["result_url"] == "https://cdn.test/fallback.png"
    assert payload["result_urls"] == ["https://cdn.test/fallback.png"]


@pytest.mark.asyncio
async def test_webapp_public_models_is_public(monkeypatch) -> None:
    app.dependency_overrides.clear()
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(model_key="seedream/4.5-text-to-image", display_name="🌸 Seedream 4.5", credits=3),
            SimpleNamespace(model_key="seedream/4.5-text-to-image__quality=high", display_name="🌸 Seedream 4.5 · 4K", credits=4),
            SimpleNamespace(model_key="kling-3.0/video", display_name="⚡ Kling 3.0", credits=40),
            SimpleNamespace(model_key="suno/v4.5", display_name="🎵 Suno v4.5", credits=20, gen_type=GenerationType.music),
        ]),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anonymous_client:
        response = await anonymous_client.get("/api/v1/public/models")
    assert response.status_code == 200, response.text
    assert response.json()["image"] == ["🌸 Seedream 4.5"]
    assert response.json()["video"] == ["⚡ Kling 3.0"]
    assert response.json()["music"] == ["🎵 Suno v4.5"]


@pytest.mark.asyncio
async def test_public_midjourney_catalog_returns_active_models(monkeypatch) -> None:
    app.dependency_overrides.clear()
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(model_key="midjourney-imagine", display_name="MJ Imagine", credits=10, is_active=True),
            SimpleNamespace(model_key="midjourney-video", display_name="MJ Video", credits=15, is_active=True),
            SimpleNamespace(model_key="midjourney-blend", display_name="MJ Blend", credits=12, is_active=False),
            SimpleNamespace(model_key="nano-banana-pro", display_name="Nano Banana Pro", credits=5, is_active=True),
        ]),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anonymous_client:
        response = await anonymous_client.get("/api/v1/public/midjourney")

    assert response.status_code == 200, response.text
    payload = {item["key"]: item for item in response.json()}
    assert set(payload) == {"midjourney-imagine", "midjourney-video"}
    assert payload["midjourney-imagine"]["available_in_studio"] is True
    assert payload["midjourney-video"]["available_in_studio"] is True


@pytest.mark.asyncio
async def test_webapp_models_include_midjourney_for_regular_user(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(model_key="midjourney-imagine", display_name="MJ Imagine", credits=10, is_active=True),
            SimpleNamespace(model_key="midjourney-video", display_name="MJ Video", credits=15, is_active=True),
        ]),
    )

    image_response = await client.get("/api/v1/models/image")
    video_response = await client.get("/api/v1/models/video")

    assert image_response.status_code == 200
    assert video_response.status_code == 200
    assert {item["key"] for item in image_response.json()} == {"midjourney-imagine"}
    assert {item["key"] for item in video_response.json()} == {"midjourney-video"}


@pytest.mark.asyncio
async def test_webapp_plans_use_label_as_title(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_active_price_plans",
        AsyncMock(return_value=[
            with_tribute_offer(SimpleNamespace(key="credits_100", label="100 💋", credits=100, price_rub=199.0)),
        ]),
    )
    response = await client.get("/api/v1/plans")
    assert response.status_code == 200, response.text
    assert response.json()[0]["title"] == "100 💋"
    assert response.json()[0]["label"] == "100 💋"
    assert response.json()[0]["price_rub_display"] == "199₽"
    assert response.json()[0]["price_stars"] == 19
    assert response.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"


@pytest.mark.asyncio
async def test_webapp_plans_expose_tribute_usd_price_for_mapped_pack(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_active_price_plans",
        AsyncMock(return_value=[
            with_tribute_offer(SimpleNamespace(key="credits_15", label="мини", credits=15, price_rub=150.0)),
        ]),
    )

    response = await client.get("/api/v1/plans")

    assert response.status_code == 200, response.text
    assert response.json()[0]["price_rub"] == 150.0
    assert response.json()[0]["price_tribute_usd"] == 2.0


@pytest.mark.asyncio
async def test_topup_stars_is_retired_even_when_legacy_flag_is_enabled(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.settings.TELEGRAM_STARS_ENABLED", True)
    create_transaction = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.repo.create_transaction", create_transaction)

    response = await client.post("/api/v1/topup/stars", json={"plan_key": "credits_15"})

    assert response.status_code == 404, response.text
    assert "not available" in response.json()["detail"]
    create_transaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_webapp_prompt_use_marks_prompt_usage(client, monkeypatch) -> None:
    prompt = SimpleNamespace(
        id=7,
        title="Glossy card",
        description="make it glossy",
        category=SimpleNamespace(value="photo"),
        tags=["photo"],
        uses_count=3,
        likes=2,
        status=None,
        is_public=True,
        prompt_text="make it glossy",
        model=None,
        preview_url=None,
        author_id=2,
        reject_reason=None,
        ai_moderation_decision=None,
        ai_moderation_risk=None,
        ai_moderation_reason=None,
        ai_moderation_recommendation=None,
        ai_moderated_at=None,
        created_at=datetime.now(timezone.utc),
    )
    from db.models import PromptStatus

    prompt.status = PromptStatus.approved
    use_prompt = AsyncMock(return_value=(prompt, {"author": 0, "l2": 0, "l3": 0}))
    monkeypatch.setattr("db.prompt_repository.get_prompt_by_id", AsyncMock(return_value=prompt))
    monkeypatch.setattr("db.prompt_repository.use_prompt", use_prompt)

    response = await client.post("/api/v1/prompts/7/use")

    assert response.status_code == 200, response.text
    assert response.json()["prompt"]["id"] == 7
    use_prompt.assert_awaited_once()
    assert use_prompt.await_args.args[1:] == (7, 1)


@pytest.mark.asyncio
async def test_webapp_prompt_detail_hides_pending_prompt_from_other_user(client, monkeypatch) -> None:
    from db.models import PromptCategory, PromptStatus

    prompt = SimpleNamespace(
        id=8,
        title="Pending",
        description="private",
        category=PromptCategory.photo,
        tags=[],
        uses_count=0,
        likes=0,
        status=PromptStatus.pending,
        is_public=True,
        prompt_text="secret prompt",
        model=None,
        preview_url=None,
        author_id=999,
        reject_reason=None,
        ai_moderation_decision=None,
        ai_moderation_risk=None,
        ai_moderation_reason=None,
        ai_moderation_recommendation=None,
        ai_moderated_at=None,
        created_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr("db.prompt_repository.get_prompt_by_id", AsyncMock(return_value=prompt))

    response = await client.get("/api/v1/prompts/8")

    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_webapp_prompt_like_rejects_non_public_prompt(client, monkeypatch) -> None:
    from db.models import PromptCategory, PromptStatus

    prompt = SimpleNamespace(
        id=9,
        title="Pending",
        description="private",
        category=PromptCategory.photo,
        tags=[],
        uses_count=0,
        likes=0,
        status=PromptStatus.pending,
        is_public=True,
        prompt_text="secret prompt",
        model=None,
        preview_url=None,
        author_id=999,
        reject_reason=None,
        ai_moderation_decision=None,
        ai_moderation_risk=None,
        ai_moderation_reason=None,
        ai_moderation_recommendation=None,
        ai_moderated_at=None,
        created_at=datetime.now(timezone.utc),
    )
    like_prompt = AsyncMock()
    monkeypatch.setattr("db.prompt_repository.get_prompt_by_id", AsyncMock(return_value=prompt))
    monkeypatch.setattr("db.prompt_repository.like_prompt", like_prompt)

    response = await client.post("/api/v1/prompts/9/like")

    assert response.status_code == 404, response.text
    like_prompt.assert_not_awaited()


@pytest.mark.asyncio
async def test_webapp_prompt_share_link_rejects_non_public_prompt(client, monkeypatch) -> None:
    from db.models import PromptCategory, PromptStatus

    prompt = SimpleNamespace(
        id=10,
        title="Pending",
        description="private",
        category=PromptCategory.photo,
        tags=[],
        uses_count=0,
        likes=0,
        status=PromptStatus.pending,
        is_public=True,
        prompt_text="secret prompt",
        model=None,
        preview_url=None,
        author_id=999,
        reject_reason=None,
        ai_moderation_decision=None,
        ai_moderation_risk=None,
        ai_moderation_reason=None,
        ai_moderation_recommendation=None,
        ai_moderated_at=None,
        created_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr("db.prompt_repository.get_prompt_by_id", AsyncMock(return_value=prompt))

    response = await client.get("/api/v1/prompts/10/link")

    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_webapp_remove_generation_from_library(client, monkeypatch) -> None:
    remove_from_library = AsyncMock(return_value=SimpleNamespace(id=77, is_prompt_library=False))
    monkeypatch.setattr("api.miniapp_routes.repo.remove_from_library", remove_from_library)

    response = await client.post("/api/v1/generations/77/remove-library")

    assert response.status_code == 200, response.text
    assert response.json() == {"id": 77, "is_prompt_library": False}
    remove_from_library.assert_awaited_once()
    assert remove_from_library.await_args.args[1:] == (77, 1)


@pytest.mark.asyncio
async def test_webapp_remove_missing_generation_from_library_returns_404(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.repo.remove_from_library", AsyncMock(return_value=None))

    response = await client.post("/api/v1/generations/77/remove-library")

    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_webapp_publish_generation_returns_feed_link(client, monkeypatch) -> None:
    generation = SimpleNamespace(id=77, user_id=1, source_feed_gen_id=None)
    shared = SimpleNamespace(id=77, is_public_feed=True, is_prompt_library=True)
    monkeypatch.setattr("api.miniapp_routes.repo.get_generation_by_id", AsyncMock(return_value=generation))
    monkeypatch.setattr("api.miniapp_routes.repo.share_to_feed", AsyncMock(return_value=shared))
    monkeypatch.setattr("api.miniapp_routes.repo.share_to_library", AsyncMock(return_value=shared))
    monkeypatch.setattr("api.miniapp_routes.settings.BOT_USERNAME", "@TestBot")

    response = await client.post("/api/v1/generations/77/publish")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    from core.config import settings
    assert payload["link"] == settings.WEB_PUBLIC_URL.rstrip("/") + "/app?feed=77"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "blocked_repo_method"),
    [
        ("/api/v1/generations/77/share-library", "share_to_library"),
        ("/api/v1/generations/77/publish", "share_to_feed"),
    ],
)
async def test_webapp_prompt_publish_actions_reject_feed_derivatives(client, monkeypatch, path, blocked_repo_method) -> None:
    generation = SimpleNamespace(id=77, user_id=1, gen_type=GenerationType.image, source_feed_gen_id=12)
    blocked = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.repo.get_generation_by_id", AsyncMock(return_value=generation))
    monkeypatch.setattr(f"api.miniapp_routes.repo.{blocked_repo_method}", blocked)

    response = await client.post(path)

    assert response.status_code == 403, response.text
    blocked.assert_not_awaited()


@pytest.mark.asyncio
async def test_webapp_share_allows_feed_derived_video_without_exposing_prompt(client, monkeypatch) -> None:
    generation = SimpleNamespace(
        id=77,
        user_id=1,
        gen_type=GenerationType.video,
        source_feed_gen_id=12,
    )
    shared = SimpleNamespace(id=77, is_public_feed=True)
    share_to_feed = AsyncMock(return_value=shared)
    monkeypatch.setattr("api.miniapp_routes.repo.get_generation_by_id", AsyncMock(return_value=generation))
    monkeypatch.setattr("api.miniapp_routes.repo.share_to_feed", share_to_feed)
    monkeypatch.setattr("api.miniapp_routes.settings.WEB_PUBLIC_URL", "https://apixbotai.com")

    response = await client.post("/api/v1/generations/77/share")

    assert response.status_code == 200, response.text
    assert response.json()["is_public_feed"] is True
    share_to_feed.assert_awaited_once()
    assert share_to_feed.await_args.args[1:] == (77, 1)


@pytest.mark.asyncio
async def test_webapp_feed_link_uses_viewer_referral_for_public_posts(client, monkeypatch) -> None:
    increment_feed_share = AsyncMock(return_value=SimpleNamespace(id=88, is_public_feed=True))
    monkeypatch.setattr("api.miniapp_routes.repo.increment_feed_share", increment_feed_share)
    monkeypatch.setattr("api.miniapp_routes.settings.WEB_PUBLIC_URL", "https://apixbotai.com")

    response = await client.get("/api/v1/feed/88/link")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["gen_id"] == 88
    assert payload["link"] == "https://apixbotai.com/app?feed=88"
    increment_feed_share.assert_awaited_once()


@pytest.mark.asyncio
async def test_trend_checkout_quote_recommends_smallest_plan_covering_deficit(client, monkeypatch) -> None:
    trend = SimpleNamespace(
        id=101,
        model="nano-banana-pro",
        tags=["trend", "trend-ratio:1:1", "trend-quality:4K"],
    )
    monkeypatch.setattr("api.trends_routes._get_public_trend", AsyncMock(return_value=trend))
    resolve_image_model_cost = AsyncMock(return_value=SimpleNamespace(credits=1200))
    monkeypatch.setattr(
        "api.trends_routes.repo.resolve_image_model_cost",
        resolve_image_model_cost,
    )
    monkeypatch.setattr(
        "api.trends_routes.repo.get_active_price_plans",
        AsyncMock(return_value=[
            with_tribute_offer(SimpleNamespace(key="small", label="300 credits", credits=300, price_rub=300)),
            with_tribute_offer(SimpleNamespace(key="medium", label="500 credits", credits=500, price_rub=500)),
        ]),
    )

    response = await client.get("/api/v1/trends/101/checkout")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert resolve_image_model_cost.await_args.kwargs["quality"] == "2K"
    assert payload["cost_credits"] == 1200
    assert payload["balance_credits"] == 1003
    assert payload["can_run"] is False
    assert payload["deficit_credits"] == 197
    assert payload["recommended_plan"] == {
        "key": "small",
        "label": "300 credits",
        "credits": 300,
        "price_rub": 300,
    }


@pytest.mark.asyncio
async def test_trend_share_link_uses_sharer_referral_and_bot_start(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.trends_routes._get_public_trend",
        AsyncMock(return_value=SimpleNamespace(id=101)),
    )
    monkeypatch.setattr("api.trends_routes.settings.BOT_USERNAME", "@TestBot")

    response = await client.get("/api/v1/trends/101/link")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["link"] == "https://t.me/TestBot?start=ref_REF__trend_101"
    assert payload["start_param"] == "ref_REF__trend_101"


@pytest.mark.asyncio
async def test_webapp_feed_item_returns_public_post_without_auth(monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_feed_generation_card",
        AsyncMock(return_value=SimpleNamespace(
            generation=SimpleNamespace(
                id=88,
                result_url="https://cdn.example.test/feed-88.jpg",
                result_urls=None,
                gen_type=GenerationType.image,
                model="seedream",
                likes_count=7,
                shares_count=2,
                user_id=1,
            ),
            aspect_ratio="1:1",
            username="tester",
            full_name="Test User",
            author_photo_url=None,
            remix_count=3,
            score=0,
        )),
    )
    app.dependency_overrides.clear()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/api/v1/public/feed/88")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["id"] == 88
    assert payload["result_url"] == ""
    assert payload["preview_url"].startswith("/api/v1/feed/88/preview.webp?")


@pytest.mark.asyncio
async def test_generate_image_rejects_invalid_reference_without_spending_credits(client, monkeypatch) -> None:
    spend_credits = AsyncMock(return_value=True)
    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", AsyncMock(return_value=SimpleNamespace(credits=4)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)

    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "nano-banana-pro",
            "prompt": "cat portrait",
            "reference_url": "blob:test-ref",
        },
    )

    assert response.status_code == 422, response.text
    spend_credits.assert_not_awaited()


@pytest.mark.asyncio
async def test_webapp_generation_poll_refunds_stale_unfinished_task(client, monkeypatch) -> None:
    stale_started = datetime.now(timezone.utc) - timedelta(minutes=30)
    pending = SimpleNamespace(
        id=77,
        user_id=1,
        model="nano-banana-pro",
        gen_type=GenerationType.image,
        prompt="cat portrait",
        status=GenerationStatus.processing,
        task_id="stale-task",
        result_url=None,
        result_urls=None,
        credits_spent=4,
        created_at=stale_started,
        image_session_id=None,
        is_public_feed=False,
        is_prompt_library=False,
        source_feed_gen_id=None,
    )
    failed = SimpleNamespace(
        **{
            **pending.__dict__,
            "status": GenerationStatus.failed,
            "error_msg": "Generation timed out before completion",
            "finished_at": datetime.now(timezone.utc),
        }
    )
    get_generation_by_id = AsyncMock(side_effect=[pending, failed])
    fail_generation_and_refund = AsyncMock(return_value=(True, 4.0))
    monkeypatch.setattr("api.miniapp_routes.repo.get_generation_by_id", get_generation_by_id)
    monkeypatch.setattr("api.miniapp_routes.image_service.poll_kieai_result_urls", AsyncMock(return_value=None))
    monkeypatch.setattr("api.miniapp_routes.repo.fail_generation_and_refund", fail_generation_and_refund)

    response = await client.get("/api/v1/generations/77")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed"
    fail_generation_and_refund.assert_awaited_once()
    assert fail_generation_and_refund.await_args.args[1:] == (77, "Generation timed out before completion")
    assert fail_generation_and_refund.await_args.kwargs == {"refund_note": "reconcile:timeout"}


def test_normalize_public_urls_rejects_private_hosts() -> None:
    with pytest.raises(Exception) as exc:
        _normalize_public_urls("http://127.0.0.1/private.png")

    assert getattr(exc.value, "status_code", None) == 422


@pytest.mark.asyncio
async def test_data_uri_from_url_rejects_oversized_reference(monkeypatch) -> None:
    from api import miniapp_routes

    class FakeResponse:
        status_code = 200
        headers = {
            "content-type": "image/png",
            "content-length": str(miniapp_routes.MAX_REFERENCE_IMAGE_BYTES + 1),
        }
        url = "https://cdn.example.test/ref.png"

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            yield b"\x89PNG\r\n\x1a\n"

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def stream(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("api.miniapp_routes.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("api.miniapp_routes._validate_fetchable_public_url", AsyncMock())

    with pytest.raises(Exception) as exc:
        await _data_uri_from_url("https://cdn.example.test/ref.png")

    assert getattr(exc.value, "status_code", None) == 413


@pytest.mark.asyncio
async def test_generate_image_passes_multiple_reference_urls(client, monkeypatch) -> None:
    create_image_session = AsyncMock(return_value=SimpleNamespace(id=77))
    update_generation_task = AsyncMock()
    update_image_session_last_prompt = AsyncMock()
    spend_credits = AsyncMock(return_value=True)
    image_generate = AsyncMock(return_value=SimpleNamespace(task_id="img_task_1"))

    async def fake_create_generation(*args, **kwargs):
        return SimpleNamespace(
            id=501,
            model="nano-banana-pro",
            gen_type=GenerationType.image,
            prompt="cat portrait",
            status=GenerationStatus.processing,
            result_url=None,
            credits_spent=4,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
        )

    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", AsyncMock(return_value=SimpleNamespace(credits=4)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", create_image_session)
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", update_generation_task)
    monkeypatch.setattr("api.miniapp_routes.repo.update_image_session_last_prompt", update_image_session_last_prompt)
    monkeypatch.setattr("api.miniapp_routes.image_service.generate_image", image_generate)

    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "nano-banana-pro",
            "prompt": "cat portrait",
            "reference_urls": [
                "https://example.test/ref-1.jpg",
                "https://example.test/ref-2.jpg",
            ],
        },
    )

    assert response.status_code == 202, response.text
    create_image_session.assert_awaited_once()
    assert create_image_session.await_args.kwargs["mode"] == "image"
    assert create_image_session.await_args.kwargs["reference_url"] == "https://example.test/ref-1.jpg"
    assert image_generate.await_args.kwargs["image_url"] == [
        "https://example.test/ref-1.jpg",
        "https://example.test/ref-2.jpg",
    ]


@pytest.mark.asyncio
async def test_library_prompt_id_uses_server_recipe_and_preserves_rewards(client, monkeypatch) -> None:
    from db.models import PromptCategory, PromptStatus

    prompt = SimpleNamespace(
        id=44,
        title="Library prompt",
        description="",
        category=PromptCategory.photo,
        tags=[],
        uses_count=0,
        likes=0,
        status=PromptStatus.approved,
        is_public=True,
        prompt_text="library prompt text",
        model=None,
        preview_url=None,
        author_id=2,
        reject_reason=None,
        ai_moderation_decision=None,
        ai_moderation_risk=None,
        ai_moderation_reason=None,
        ai_moderation_recommendation=None,
        ai_moderated_at=None,
        created_at=datetime.now(timezone.utc),
    )
    use_prompt = AsyncMock(return_value=(prompt, {"author": 1, "l2": 0, "l3": 0}))
    image_generate = AsyncMock(return_value=SimpleNamespace(task_id="img_task_prompt"))

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt_text, credits_spent, **_kwargs):
        assert prompt_text == "library prompt text"
        return SimpleNamespace(
            id=503,
            model=model,
            gen_type=gen_type,
            prompt=prompt_text,
            status=GenerationStatus.processing,
            result_url=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
        )

    monkeypatch.setattr("db.prompt_repository.get_prompt_by_id", AsyncMock(return_value=prompt))
    monkeypatch.setattr("db.prompt_repository.use_prompt", use_prompt)
    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", AsyncMock(return_value=SimpleNamespace(credits=4)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", AsyncMock(return_value=SimpleNamespace(id=79)))
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", AsyncMock())
    monkeypatch.setattr("api.miniapp_routes.repo.update_image_session_last_prompt", AsyncMock())
    monkeypatch.setattr("api.miniapp_routes.image_service.generate_image", image_generate)

    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "nano-banana-pro",
            "prompt": "user-visible prompt",
            "prompt_id": 44,
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["prompt"] == ""
    assert image_generate.await_args.args[1] == "library prompt text"
    use_prompt.assert_awaited_once()
    assert use_prompt.await_args.args[1:] == (44, 1)
    assert use_prompt.await_args.kwargs["credits_spent"] == 4


@pytest.mark.asyncio
async def test_hidden_trend_category_race_blocks_generic_image_before_charge(client, monkeypatch) -> None:
    from db.models import PromptCategory, PromptStatus

    prompt = SimpleNamespace(
        id=45,
        title="Hidden trend",
        description="",
        category=PromptCategory.photo,
        tags=["trend", "trend-category:portrait"],
        trend_category_id=3,
        trend_user_fields=[],
        uses_count=0,
        likes=0,
        status=PromptStatus.approved,
        is_public=True,
        prompt_text="hidden image recipe",
        model="nano-banana-pro",
        preview_url=None,
        author_id=2,
        created_at=datetime.now(timezone.utc),
    )
    visibility = AsyncMock(side_effect=[SimpleNamespace(id=3), None])
    charge = AsyncMock(return_value=SimpleNamespace(allowed=False, charged_credits=0))
    monkeypatch.setattr("db.prompt_repository.get_prompt_by_id", AsyncMock(return_value=prompt))
    monkeypatch.setattr(
        "api.miniapp_routes.get_visible_trend_category_for_prompt",
        visibility,
        raising=False,
    )
    monkeypatch.setattr(
        "api.miniapp_routes.repo.resolve_image_model_cost",
        AsyncMock(return_value=SimpleNamespace(credits=4)),
    )
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.charge_image_generation", charge)

    response = await client.post(
        "/api/v1/generate/image",
        json={"model": "nano-banana-pro", "prompt": "visible", "prompt_id": prompt.id},
    )

    assert response.status_code == 404, response.text
    assert visibility.await_count == 2
    assert visibility.await_args_list[-1].kwargs["lock"] is True
    charge.assert_not_awaited()


@pytest.mark.asyncio
async def test_hidden_trend_category_race_blocks_generic_video_before_charge(client, monkeypatch) -> None:
    from db.models import PromptCategory, PromptStatus

    prompt = SimpleNamespace(
        id=46,
        title="Hidden video trend",
        description="",
        category=PromptCategory.art,
        tags=["trend", "trend-video", "trend-category:portrait"],
        trend_category_id=3,
        trend_user_fields=[],
        uses_count=0,
        likes=0,
        status=PromptStatus.approved,
        is_public=True,
        prompt_text="hidden video recipe",
        model="midjourney-video",
        preview_url=None,
        author_id=2,
        created_at=datetime.now(timezone.utc),
    )
    visibility = AsyncMock(side_effect=[SimpleNamespace(id=3), None])
    spend = AsyncMock(return_value=False)
    monkeypatch.setattr("db.prompt_repository.get_prompt_by_id", AsyncMock(return_value=prompt))
    monkeypatch.setattr(
        "api.miniapp_routes.get_visible_trend_category_for_prompt",
        visibility,
        raising=False,
    )
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_model_cost",
        AsyncMock(return_value=SimpleNamespace(credits=4, is_active=True)),
    )
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend)

    response = await client.post(
        "/api/v1/generate/video",
        json={
            "model": "midjourney-video",
            "prompt": "visible",
            "prompt_id": prompt.id,
            "mode": "image",
            "image_url": "https://example.test/source.jpg",
        },
    )

    assert response.status_code == 404, response.text
    assert visibility.await_count == 2
    assert visibility.await_args_list[-1].kwargs["lock"] is True
    spend.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_image_normalizes_square_4k_before_pricing(client, monkeypatch) -> None:
    resolve_image_model_cost = AsyncMock(return_value=SimpleNamespace(credits=4))
    create_image_session = AsyncMock(return_value=SimpleNamespace(id=78))
    update_generation_task = AsyncMock()
    update_image_session_last_prompt = AsyncMock()
    image_generate = AsyncMock(return_value=SimpleNamespace(task_id="img_task_square"))

    async def fake_create_generation(*args, **kwargs):
        return SimpleNamespace(
            id=502,
            model="nano-banana-pro",
            gen_type=GenerationType.image,
            prompt="cat portrait",
            status=GenerationStatus.processing,
            result_url=None,
            credits_spent=4,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
        )

    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", resolve_image_model_cost)
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", create_image_session)
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", update_generation_task)
    monkeypatch.setattr("api.miniapp_routes.repo.update_image_session_last_prompt", update_image_session_last_prompt)
    monkeypatch.setattr("api.miniapp_routes.image_service.generate_image", image_generate)

    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "nano-banana-pro",
            "prompt": "cat portrait",
            "aspect_ratio": "1:1",
            "quality": "4K",
        },
    )

    assert response.status_code == 202, response.text
    assert resolve_image_model_cost.await_args.kwargs["quality"] == "2K"
    assert create_image_session.await_args.kwargs["quality"] == "2K"
    assert image_generate.await_args.kwargs["quality"] == "2K"


@pytest.mark.asyncio
async def test_generate_image_spends_selected_quality_price(client, monkeypatch) -> None:
    resolve_image_model_cost = AsyncMock(return_value=SimpleNamespace(credits=5))
    spend_credits = AsyncMock(return_value=True)
    image_generate = AsyncMock(return_value=SimpleNamespace(task_id="img_task_4k"))

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt_text, credits_spent, **_kwargs):
        return SimpleNamespace(
            id=504,
            model=model,
            gen_type=gen_type,
            prompt=prompt_text,
            status=GenerationStatus.processing,
            result_url=None,
            result_urls=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
        )

    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", resolve_image_model_cost)
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", AsyncMock(return_value=SimpleNamespace(id=80)))
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", AsyncMock())
    monkeypatch.setattr("api.miniapp_routes.repo.update_image_session_last_prompt", AsyncMock())
    monkeypatch.setattr("api.miniapp_routes.image_service.generate_image", image_generate)

    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "nano-banana-pro",
            "prompt": "cat portrait",
            "aspect_ratio": "16:9",
            "quality": "4K",
        },
    )

    assert response.status_code == 202, response.text
    assert resolve_image_model_cost.await_args.kwargs["quality"] == "4K"
    spend_credits.assert_awaited_once()
    assert spend_credits.await_args.args[1:] == (1, 5)
    assert response.json()["credits_spent"] == 5
    assert image_generate.await_args.kwargs["quality"] == "4K"


@pytest.mark.asyncio
async def test_generate_image_unlimited_allows_zero_balance_and_records_zero_charge(client, monkeypatch) -> None:
    async def zero_balance_user():
        return SimpleNamespace(
            id=1,
            tg_id=111,
            username="tester",
            full_name="Test User",
            photo_url=None,
            credits=0,
            referral_code="REF",
            referral_balance=0.0,
            is_banned=False,
        )

    app.dependency_overrides[get_miniapp_user] = zero_balance_user
    charge_image_generation = AsyncMock(
        return_value=SimpleNamespace(allowed=True, charged_credits=0.0, unlimited=True)
    )
    spend_credits = AsyncMock(return_value=False)
    captured = {}

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt_text, credits_spent, **_kwargs):
        captured["credits_spent"] = credits_spent
        return SimpleNamespace(
            id=505,
            model=model,
            gen_type=gen_type,
            prompt=prompt_text,
            status=GenerationStatus.processing,
            result_url=None,
            result_urls=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
        )

    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", AsyncMock(return_value=SimpleNamespace(credits=5)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.charge_image_generation", charge_image_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", AsyncMock(return_value=SimpleNamespace(id=81)))
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", AsyncMock())
    monkeypatch.setattr("api.miniapp_routes.repo.update_image_session_last_prompt", AsyncMock())
    monkeypatch.setattr(
        "api.miniapp_routes.image_service.generate_image",
        AsyncMock(return_value=SimpleNamespace(task_id="img_task_unlimited")),
    )

    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "nano-banana-pro",
            "prompt": "free portrait",
            "quality": "2K",
        },
    )

    assert response.status_code == 202, response.text
    charge_image_generation.assert_awaited_once()
    assert charge_image_generation.await_args.kwargs["user_id"] == 1
    assert charge_image_generation.await_args.kwargs["model_key"] == "nano-banana-pro"
    assert charge_image_generation.await_args.kwargs["amount"] == 5
    spend_credits.assert_not_awaited()
    assert captured["credits_spent"] == 0.0
    assert response.json()["credits_spent"] == 0.0

@pytest.mark.asyncio
async def test_generate_image_rejects_too_many_refs_for_single_ref_model(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", AsyncMock(return_value=SimpleNamespace(credits=4)))

    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "qwen/image-edit",
            "prompt": "edit this",
            "reference_urls": [
                "https://example.test/ref-1.jpg",
                "https://example.test/ref-2.jpg",
            ],
        },
    )

    assert response.status_code == 422, response.text
    assert "at most 1 reference" in response.json()["detail"]


@pytest.mark.asyncio
async def test_generate_midjourney_image_available_to_regular_user(client, monkeypatch) -> None:
    update_generation_task = AsyncMock()
    update_image_session_last_prompt = AsyncMock()
    imagine = AsyncMock(return_value="mj_task_1")

    async def fake_create_generation(*args, **kwargs):
        return SimpleNamespace(
            id=504,
            model="midjourney-imagine",
            gen_type=GenerationType.image,
            prompt="cat portrait",
            status=GenerationStatus.processing,
            result_url=None,
            result_urls=None,
            credits_spent=10,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
        )

    monkeypatch.setattr("api.miniapp_routes.repo.get_model_cost", AsyncMock(return_value=SimpleNamespace(credits=10, is_active=True)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", AsyncMock(return_value=SimpleNamespace(id=80)))
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", update_generation_task)
    monkeypatch.setattr("api.miniapp_routes.repo.update_image_session_last_prompt", update_image_session_last_prompt)
    monkeypatch.setattr("api.miniapp_routes.midjourney_service.imagine", imagine)

    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "midjourney-imagine",
            "prompt": "cat portrait",
            "aspect_ratio": "9:16",
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["model"] == "midjourney-imagine"
    imagine.assert_awaited_once_with("cat portrait", reference_url=None)
    update_generation_task.assert_awaited_once()
    update_image_session_last_prompt.assert_awaited_once()


@pytest.mark.asyncio
async def test_generate_image_rejects_missing_reference_for_image_only_model(client, monkeypatch) -> None:
    response = await client.post(
        "/api/v1/generate/image",
        json={
            "model": "qwen/image-edit",
            "prompt": "edit this",
        },
    )

    assert response.status_code == 422, response.text
    assert "requires at least one reference image" in response.json()["detail"]


@pytest.mark.asyncio
async def test_image_models_include_max_refs_and_single_count_for_nano_banana_2(client, monkeypatch) -> None:
    stub_image_quality_prices(monkeypatch)
    model_costs = [SimpleNamespace(model_key="nano-banana-2", display_name="Nano Banana 2", credits=4)]
    monkeypatch.setattr("api.miniapp_routes.repo.get_all_model_costs", AsyncMock(return_value=model_costs))

    response = await client.get("/api/v1/models/image")

    assert response.status_code == 200, response.text
    payload = response.json()[0]
    assert payload["counts"] == [1]
    assert payload["max_refs"] == 4


@pytest.mark.asyncio
async def test_image_models_include_updated_wan_reference_limit(client, monkeypatch) -> None:
    stub_image_quality_prices(monkeypatch)
    model_costs = [SimpleNamespace(model_key="wan/2-7-image-pro", display_name="WAN 2.7 Pro", credits=4)]
    monkeypatch.setattr("api.miniapp_routes.repo.get_all_model_costs", AsyncMock(return_value=model_costs))

    response = await client.get("/api/v1/models/image")

    assert response.status_code == 200, response.text
    payload = response.json()[0]
    assert payload["max_refs"] == 9
    assert payload["aspect_ratio_modes"] == ["text"]


@pytest.mark.asyncio
async def test_image_models_include_standard_wan_reference_limit(client, monkeypatch) -> None:
    stub_image_quality_prices(monkeypatch)
    model_costs = [SimpleNamespace(model_key="wan/2-7-image", display_name="WAN 2.7", credits=4)]
    monkeypatch.setattr("api.miniapp_routes.repo.get_all_model_costs", AsyncMock(return_value=model_costs))

    response = await client.get("/api/v1/models/image")

    assert response.status_code == 200, response.text
    payload = response.json()[0]
    assert payload["max_refs"] == 9
    assert payload["aspect_ratio_modes"] == ["text"]


async def test_generate_video_uses_total_duration_cost(client, monkeypatch) -> None:
    spend_credits = AsyncMock(return_value=True)
    update_generation_task = AsyncMock()
    video_generate = AsyncMock(return_value=SimpleNamespace(task_id="vid_task_1", provider="kieai"))

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt, credits_spent, **_kwargs):
        return SimpleNamespace(
            id=601,
            model=model,
            gen_type=gen_type,
            prompt=prompt,
            status=GenerationStatus.processing,
            result_url=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
        )

    monkeypatch.setattr("api.miniapp_routes.repo.resolve_video_model_cost", AsyncMock(return_value=SimpleNamespace(credits=8)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", update_generation_task)
    monkeypatch.setattr("api.miniapp_routes.video_service.generate_video", video_generate)

    response = await client.post(
        "/api/v1/generate/video",
        json={
            "model": "kling-3.0/video",
            "prompt": "rainy city",
            "mode": "text",
            "duration": 5,
            "resolution": "2K",
        },
    )

    assert response.status_code == 202, response.text
    assert spend_credits.await_count == 1
    assert spend_credits.await_args.args[1:] == (1, 40)
    assert response.json()["credits_spent"] == 40


@pytest.mark.asyncio
async def test_generate_video_grok_uses_per_second_cost(client, monkeypatch) -> None:
    spend_credits = AsyncMock(return_value=True)
    update_generation_task = AsyncMock()
    video_generate = AsyncMock(return_value=SimpleNamespace(task_id="vid_task_grok", provider="kieai"))

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt, credits_spent, **_kwargs):
        return SimpleNamespace(
            id=602,
            model=model,
            gen_type=gen_type,
            prompt=prompt,
            status=GenerationStatus.processing,
            result_url=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
        )

    resolve_video_model_cost = AsyncMock(return_value=SimpleNamespace(credits=45))
    monkeypatch.setattr("api.miniapp_routes.repo.resolve_video_model_cost", resolve_video_model_cost)
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", update_generation_task)
    monkeypatch.setattr("api.miniapp_routes.video_service.generate_video", video_generate)

    response = await client.post(
        "/api/v1/generate/video",
        json={
            "model": "grok-imagine/text-to-video",
            "prompt": "rainy city",
            "mode": "text",
            "duration": 6,
            "resolution": "720p",
        },
    )

    assert response.status_code == 202, response.text
    assert spend_credits.await_count == 1
    assert resolve_video_model_cost.await_args.kwargs["resolution"] == "720p"
    assert spend_credits.await_args.args[1:] == (1, 270)
    assert response.json()["credits_spent"] == 270


@pytest.mark.asyncio
async def test_generate_video_rejects_invalid_image_without_spending_credits(client, monkeypatch) -> None:
    spend_credits = AsyncMock(return_value=True)
    monkeypatch.setattr("api.miniapp_routes.repo.resolve_video_model_cost", AsyncMock(return_value=SimpleNamespace(credits=8)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)

    response = await client.post(
        "/api/v1/generate/video",
        json={
            "model": "kling-3.0/video",
            "prompt": "rainy city",
            "mode": "image",
            "duration": 5,
            "image_url": "blob:test-image",
        },
    )

    assert response.status_code == 422, response.text
    spend_credits.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_video_rejects_unsupported_duration_without_spending_credits(client, monkeypatch) -> None:
    spend_credits = AsyncMock(return_value=True)
    resolve_video_model_cost = AsyncMock(return_value=SimpleNamespace(credits=8))
    monkeypatch.setattr("api.miniapp_routes.repo.resolve_video_model_cost", resolve_video_model_cost)
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)

    response = await client.post(
        "/api/v1/generate/video",
        json={
            "model": "grok-imagine/text-to-video",
            "prompt": "rainy city",
            "mode": "text",
            "duration": 31,
            "resolution": "480p",
        },
    )

    assert response.status_code == 422, response.text
    resolve_video_model_cost.assert_not_awaited()
    spend_credits.assert_not_awaited()


@pytest.mark.asyncio
async def test_feed_remix_image_uses_and_saves_reference(client, monkeypatch) -> None:
    source = SimpleNamespace(
        id=88,
        model="seedream-4.0",
        prompt="hidden prompt",
        result_url="https://example.test/source.jpg",
    )
    create_image_session = AsyncMock(return_value=SimpleNamespace(id=77))
    update_generation_task = AsyncMock()
    increment_feed_share = AsyncMock()
    image_generate = AsyncMock(return_value=SimpleNamespace(task_id="img_task_2"))

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt, credits_spent, **kwargs):
        assert kwargs["image_session_id"] == 77
        assert kwargs["parent_generation_id"] == 88
        assert kwargs["action_type"] == ImageGenerationAction.remix
        assert kwargs["source_feed_gen_id"] == 88
        return SimpleNamespace(
            id=701,
            model=model,
            gen_type=gen_type,
            prompt=prompt,
            status=GenerationStatus.processing,
            result_url=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
            source_feed_gen_id=kwargs.get("source_feed_gen_id"),
        )

    monkeypatch.setattr("api.miniapp_routes.repo.get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", AsyncMock(return_value=SimpleNamespace(credits=4)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", create_image_session)
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", update_generation_task)
    monkeypatch.setattr("api.miniapp_routes.repo.increment_feed_share", increment_feed_share)
    monkeypatch.setattr("api.miniapp_routes.image_service.generate_image", image_generate)

    response = await client.post(
        "/api/v1/feed/88/remix",
        json={
            "model": "nano-banana-pro",
            "mode": "image",
            "aspect_ratio": "1:1",
            "quality": "basic",
            "count": 2,
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["prompt"] == ""
    assert response.json()["prompt_hidden"] is True
    assert response.json()["prompt_actions_allowed"] is False
    create_image_session.assert_awaited_once()
    assert create_image_session.await_args.kwargs["mode"] == "image"
    assert create_image_session.await_args.kwargs["reference_url"] == "https://example.test/source.jpg"
    assert create_image_session.await_args.kwargs["base_prompt"] is None
    assert image_generate.await_args.kwargs["image_url"] == "https://example.test/source.jpg"
    assert image_generate.await_args.kwargs["n"] == 2


@pytest.mark.asyncio
async def test_feed_remix_uses_server_recipe_and_only_reader_reference(client, monkeypatch) -> None:
    source = SimpleNamespace(
        id=188,
        is_public_feed=True,
        user_id=2,
        source_feed_gen_id=None,
        gen_type=GenerationType.image,
        model="seedream-4.0",
        prompt="hidden prompt",
        result_url="https://example.test/source.jpg",
    )
    create_image_session = AsyncMock(return_value=SimpleNamespace(id=177))
    image_generate = AsyncMock(return_value=SimpleNamespace(task_id="img_task_user_ref"))

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt, credits_spent, **kwargs):
        return SimpleNamespace(
            id=801,
            model=model,
            gen_type=gen_type,
            prompt=prompt,
            status=GenerationStatus.processing,
            result_url=None,
            result_urls=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
            source_feed_gen_id=kwargs.get("source_feed_gen_id"),
        )

    monkeypatch.setattr("api.miniapp_routes.repo.get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr("api.miniapp_routes.repo.resolve_image_model_cost", AsyncMock(return_value=SimpleNamespace(credits=4)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", create_image_session)
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", AsyncMock())
    monkeypatch.setattr("api.miniapp_routes.repo.increment_feed_share", AsyncMock())
    monkeypatch.setattr("api.miniapp_routes.image_service.generate_image", image_generate)

    monkeypatch.setattr("api.miniapp_routes.get_feed_recipe_identity_instruction", AsyncMock(return_value="Use the reader first photo as the sole facial identity reference, keeping the creator recipe for the scene."))
    response = await client.post(
        "/api/v1/feed/188/remix",
        json={
            "model": "nano-banana-pro",
            "mode": "image",
            "image_url": "https://example.test/user-ref.jpg",
            "aspect_ratio": "1:1",
            "quality": "basic",
            "count": 1,
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["prompt_hidden"] is True
    assert create_image_session.await_args.kwargs["reference_url"] == "https://example.test/user-ref.jpg"
    assert create_image_session.await_args.kwargs["base_prompt"] is None
    assert image_generate.await_args.kwargs["image_url"] == "https://example.test/user-ref.jpg"
    assert "hidden prompt" in image_generate.await_args.args[1]
    assert "hidden prompt" not in response.text
    assert "Фото 1 — лицо" in image_generate.await_args.args[1]


@pytest.mark.asyncio
async def test_feed_remix_midjourney_imagine_uses_hidden_prompt_and_source_ref(client, monkeypatch) -> None:
    source = SimpleNamespace(
        id=89,
        model="midjourney-imagine",
        prompt="hidden mj prompt",
        result_url="https://example.test/source-mj.jpg",
    )
    create_image_session = AsyncMock(return_value=SimpleNamespace(id=78))
    update_generation_task = AsyncMock()
    increment_feed_share = AsyncMock()
    imagine = AsyncMock(return_value="mj_remix_task")

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt, credits_spent, **kwargs):
        assert kwargs["image_session_id"] == 78
        assert kwargs["parent_generation_id"] == 89
        assert kwargs["action_type"] == ImageGenerationAction.remix
        assert kwargs["source_feed_gen_id"] == 89
        return SimpleNamespace(
            id=702,
            model=model,
            gen_type=gen_type,
            prompt=prompt,
            status=GenerationStatus.processing,
            result_url=None,
            result_urls=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
            source_feed_gen_id=kwargs.get("source_feed_gen_id"),
        )

    monkeypatch.setattr("api.miniapp_routes.repo.get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr("api.miniapp_routes.repo.get_model_cost", AsyncMock(return_value=SimpleNamespace(credits=10, is_active=True)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", create_image_session)
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", update_generation_task)
    monkeypatch.setattr("api.miniapp_routes.repo.increment_feed_share", increment_feed_share)
    monkeypatch.setattr("api.miniapp_routes.midjourney_service.imagine", imagine)

    response = await client.post(
        "/api/v1/feed/89/remix",
        json={
            "model": "midjourney-imagine",
            "mode": "image",
            "aspect_ratio": "9:16",
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["model"] == "midjourney-imagine"
    assert response.json()["prompt"] == ""
    assert response.json()["prompt_hidden"] is True
    assert create_image_session.await_args.kwargs["reference_url"] == "https://example.test/source-mj.jpg"
    assert create_image_session.await_args.kwargs["base_prompt"] is None
    imagine.assert_awaited_once_with(
        "https://example.test/source-mj.jpg hidden mj prompt",
        reference_url="https://example.test/source-mj.jpg",
    )
    assert update_generation_task.await_args.args[1:] == (702, "mj_remix_task")
    increment_feed_share.assert_awaited_once()


@pytest.mark.asyncio
async def test_feed_remix_midjourney_blend_requires_refs_before_spending(client, monkeypatch) -> None:
    source = SimpleNamespace(
        id=90,
        model="midjourney-imagine",
        prompt="hidden blend prompt",
        result_url="https://example.test/source-blend.jpg",
    )
    spend_credits = AsyncMock(return_value=True)

    monkeypatch.setattr("api.miniapp_routes.repo.get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr("api.miniapp_routes.repo.get_model_cost", AsyncMock(return_value=SimpleNamespace(credits=12, is_active=True)))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)

    response = await client.post(
        "/api/v1/feed/90/remix",
        json={
            "model": "midjourney-blend",
            "mode": "text",
        },
    )

    assert response.status_code == 422, response.text
    assert "Blend requires at least 2 reference images" in response.json()["detail"]
    spend_credits.assert_not_awaited()


@pytest.mark.asyncio
async def test_own_midjourney_blend_uses_two_explicit_reader_references(client, monkeypatch) -> None:
    source = SimpleNamespace(
        id=91,
        user_id=1,
        source_feed_gen_id=None,
        input_params=None,
        gen_type=GenerationType.image,
        model="midjourney-imagine",
        prompt="hidden blend prompt",
        result_url="https://example.test/source-blend.jpg",
    )
    create_image_session = AsyncMock(return_value=SimpleNamespace(id=79))
    update_generation_task = AsyncMock()
    increment_feed_share = AsyncMock()
    data_uri_from_url = AsyncMock(side_effect=["data:image/jpeg;base64,source", "data:image/jpeg;base64,extra"])
    blend = AsyncMock(return_value="mj_blend_task")

    async def fake_create_generation(_session, _user_id, model, gen_type, prompt, credits_spent, **kwargs):
        assert kwargs["image_session_id"] == 79
        assert kwargs["parent_generation_id"] == 91
        assert kwargs["action_type"] == ImageGenerationAction.remix
        assert source.user_id == 1
        assert kwargs["source_feed_gen_id"] is None
        return SimpleNamespace(
            id=703,
            model=model,
            gen_type=gen_type,
            prompt=prompt,
            status=GenerationStatus.processing,
            result_url=None,
            result_urls=None,
            credits_spent=credits_spent,
            created_at=datetime.now(timezone.utc),
            is_public_feed=False,
            is_prompt_library=False,
            source_feed_gen_id=kwargs.get("source_feed_gen_id"),
        )

    monkeypatch.setattr("api.miniapp_routes.repo.get_public_feed_generation", AsyncMock(return_value=source))
    monkeypatch.setattr("api.miniapp_routes.repo.get_model_cost", AsyncMock(return_value=SimpleNamespace(credits=12, is_active=True)))
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    monkeypatch.setattr("api.miniapp_routes.repo.create_image_session", create_image_session)
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", fake_create_generation)
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", update_generation_task)
    monkeypatch.setattr("api.miniapp_routes.repo.increment_feed_share", increment_feed_share)
    monkeypatch.setattr("api.miniapp_routes._data_uri_from_url", data_uri_from_url)
    monkeypatch.setattr("api.miniapp_routes.midjourney_service.blend", blend)

    response = await client.post(
        "/api/v1/feed/91/remix",
        json={
            "model": "midjourney-blend",
            "mode": "image",
            "aspect_ratio": "2:3",
            "reference_urls": ["https://example.test/reader-first.jpg", "https://example.test/extra.jpg"],
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["model"] == "midjourney-blend"
    assert response.json()["prompt_hidden"] is True
    assert create_image_session.await_args.kwargs["reference_url"] == "https://example.test/reader-first.jpg"
    assert data_uri_from_url.await_args_list[0].args == ("https://example.test/reader-first.jpg",)
    assert data_uri_from_url.await_args_list[1].args == ("https://example.test/extra.jpg",)
    blend.assert_awaited_once()
    assert blend.await_args.args[0] == ["data:image/jpeg;base64,source", "data:image/jpeg;base64,extra"]
    assert blend.await_args.kwargs["dimensions"].value == "PORTRAIT"
    update_generation_task.assert_awaited_once()
    increment_feed_share.assert_awaited_once()



@pytest.mark.asyncio
async def test_webapp_image_models_expose_single_ref_caps_and_no_false_count(client, monkeypatch) -> None:
    stub_image_quality_prices(monkeypatch)
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(model_key="qwen/image-edit", display_name="Qwen Edit", credits=7),
            SimpleNamespace(model_key="grok-imagine/image-to-image", display_name="Grok I2I", credits=9),
            SimpleNamespace(model_key="gpt-image-2-image-to-image", display_name="GPT Image 2 Edit", credits=8),
            SimpleNamespace(model_key="nano-banana-pro", display_name="Nano Banana Pro", credits=11),
        ]),
    )

    response = await client.get("/api/v1/models/image")

    assert response.status_code == 200, response.text
    payload = {item["key"]: item for item in response.json()}
    assert payload["qwen/image-edit"]["counts"] == [1]
    assert payload["qwen/image-edit"]["aspect_ratios"] == []
    assert payload["grok-imagine/image-to-image"]["counts"] == [1]
    assert payload["grok-imagine/image-to-image"]["max_refs"] == 7
    assert payload["grok-imagine/image-to-image"]["aspect_ratios"] == []
    assert payload["gpt-image-2-image-to-image"]["aspect_ratios"] == ["auto", "1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "2:1", "1:2", "21:9"]
    assert payload["nano-banana-pro"]["counts"] == [1]
    assert payload["nano-banana-pro"]["quality_options"] == [
        {"value": "2K", "label": "2K"},
        {"value": "4K", "label": "4K"},
    ]


@pytest.mark.asyncio
async def test_webapp_video_models_expose_kling_caps_and_per_second_pricing(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(model_key="kling-3.0/video", display_name="Kling 3.0 Video", credits=6),
            SimpleNamespace(model_key="kling-3.0/motion-control", display_name="Kling 3.0 Motion", credits=9),
        ]),
    )

    async def fake_video_cost(_session, model_key, *, duration=None, resolution=None):
        rates = {
            ("kling-3.0/video", "std"): 6,
            ("kling-3.0/video", "pro"): 8,
            ("kling-3.0/video", "4K"): 10,
            ("kling-3.0/motion-control", "720p"): 9,
            ("kling-3.0/motion-control", "1080p"): 11,
        }
        return SimpleNamespace(credits=rates.get((model_key, resolution), 6))

    monkeypatch.setattr("api.miniapp_routes.repo.resolve_video_model_cost", fake_video_cost)

    response = await client.get("/api/v1/models/video")

    assert response.status_code == 200, response.text
    payload = {item["key"]: item for item in response.json()}
    assert payload["kling-3.0/video"]["is_per_second"] is True
    assert payload["kling-3.0/video"]["credits"] == 6
    assert payload["kling-3.0/video"]["credits_per_sec"] == 6
    assert payload["kling-3.0/video"]["durations"] == [3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
    assert payload["kling-3.0/video"]["resolutions"] == ["std", "pro", "4K"]
    assert payload["kling-3.0/video"]["price_table"]["std"]["5"] == 30
    assert payload["kling-3.0/video"]["price_table"]["pro"]["5"] == 40
    assert payload["kling-3.0/video"]["price_table"]["4K"]["5"] == 50
    assert payload["kling-3.0/motion-control"]["modes"] == ["motion"]
    assert payload["kling-3.0/motion-control"]["is_per_second"] is True
    assert payload["kling-3.0/motion-control"]["resolutions"] == ["720p", "1080p"]
    assert payload["kling-3.0/motion-control"]["quality_options"] == [
        {"value": "720p", "label": "720p"},
        {"value": "1080p", "label": "1080p"},
    ]


def test_normalize_video_request_maps_legacy_kling_30_motion_aliases() -> None:
    normalized = _normalize_video_request(
        model_key="kling-3.0/motion-control",
        mode="motion",
        duration=5,
        aspect_ratio=None,
        resolution="pro",
        image_url="https://example.test/ref-1.jpg",
        reference_urls=[],
        video_url="https://example.test/ref-2.mp4",
        grok_mode="normal",
    )

    assert normalized["resolution"] == "1080p"


@pytest.mark.asyncio
async def test_webapp_video_models_expose_grok_as_per_second(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(model_key="grok-imagine/text-to-video", display_name="Grok T2V", credits=35),
        ]),
    )
    async def fake_video_cost(_session, _model_key, *, duration=None, resolution=None):
        return SimpleNamespace(credits=45 if resolution == "720p" else 35)

    monkeypatch.setattr("api.miniapp_routes.repo.resolve_video_model_cost", fake_video_cost)

    response = await client.get("/api/v1/models/video")

    assert response.status_code == 200, response.text
    payload = {item["key"]: item for item in response.json()}
    assert payload["grok-imagine/text-to-video"]["is_per_second"] is True
    assert payload["grok-imagine/text-to-video"]["credits"] == 35
    assert payload["grok-imagine/text-to-video"]["credits_per_sec"] == 35
    assert payload["grok-imagine/text-to-video"]["price_table"]["480p"]["6"] == 210
    assert payload["grok-imagine/text-to-video"]["price_table"]["720p"]["6"] == 270


@pytest.mark.asyncio
async def test_webapp_video_models_expose_grok_i2v_ratio_min_refs(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(model_key="grok-imagine/image-to-video", display_name="Grok I2V", credits=35),
        ]),
    )
    monkeypatch.setattr(
        "api.miniapp_routes.repo.resolve_video_model_cost",
        AsyncMock(return_value=SimpleNamespace(credits=35)),
    )

    response = await client.get("/api/v1/models/video")

    assert response.status_code == 200, response.text
    payload = {item["key"]: item for item in response.json()}
    assert payload["grok-imagine/image-to-video"]["aspect_ratio_min_refs"] == 2


@pytest.mark.asyncio
async def test_music_generation_uses_model_cost_from_db(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_model_cost",
        AsyncMock(return_value=SimpleNamespace(model_key="suno/v4.5", credits=37.0, is_active=True)),
    )
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", AsyncMock(return_value=True))
    gen = SimpleNamespace(
        id=77,
        model="suno/v4.5",
        gen_type=GenerationType.music,
        prompt="lofi",
        status=GenerationStatus.pending,
        result_url=None,
        credits_spent=37.0,
        created_at=datetime.now(timezone.utc),
        is_public_feed=False,
        is_prompt_library=False,
    )
    monkeypatch.setattr("api.miniapp_routes.repo.create_generation", AsyncMock(return_value=gen))
    monkeypatch.setattr("api.miniapp_routes.repo.update_generation_task", AsyncMock(return_value=None))
    monkeypatch.setattr("api.music_service.create_music_task", AsyncMock(return_value="task-1"))
    monkeypatch.setattr("api.music_service.register_miniapp_task", lambda *args, **kwargs: None)

    response = await client.post("/api/v1/generate/music", json={"prompt": "lofi", "instrumental": True})

    assert response.status_code == 202, response.text
    assert response.json()["credits_spent"] == 37


@pytest.mark.asyncio
async def test_music_generation_rejects_insufficient_balance_before_provider_submit(client, monkeypatch) -> None:
    async def zero_balance_user():
        return SimpleNamespace(
            id=1, tg_id=111, username="tester", full_name="Test User",
            photo_url=None, credits=0, referral_code="REF", referral_balance=0.0,
            is_banned=False,
        )

    app.dependency_overrides[get_miniapp_user] = zero_balance_user
    spend_credits = AsyncMock(return_value=False)
    create_music_task = AsyncMock(return_value="must-not-submit")
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_model_cost",
        AsyncMock(return_value=SimpleNamespace(model_key="suno/v5.5", credits=37.0, is_active=True)),
    )
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)
    monkeypatch.setattr("api.music_service.create_music_task", create_music_task)

    response = await client.post("/api/v1/generate/music", json={"prompt": "lofi"})

    assert response.status_code == 402, response.text
    assert "need 37" in response.text
    spend_credits.assert_not_awaited()
    create_music_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_music_generation_rejects_501_simple_prompt_before_spend(client, monkeypatch) -> None:
    spend_credits = AsyncMock(return_value=True)
    create_music_task = AsyncMock(return_value="must-not-submit")
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_model_cost",
        AsyncMock(return_value=SimpleNamespace(model_key="suno/v5.5", credits=37.0, is_active=True)),
    )
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)
    monkeypatch.setattr("api.music_service.create_music_task", create_music_task)

    response = await client.post("/api/v1/generate/music", json={"prompt": "x" * 501})

    assert response.status_code == 422, response.text
    spend_credits.assert_not_awaited()
    create_music_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_music_generation_validates_custom_voice_before_spend(client, monkeypatch) -> None:
    spend_credits = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_model_cost",
        AsyncMock(return_value=SimpleNamespace(model_key="suno/v5.5", credits=37.0, is_active=True)),
    )
    monkeypatch.setattr("api.miniapp_routes.repo.count_user_active_generations", AsyncMock(return_value=0))
    monkeypatch.setattr("api.miniapp_routes.repo.spend_credits", spend_credits)
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_suno_voice",
        AsyncMock(return_value=SimpleNamespace(id=5, status="ready", voice_id=None)),
    )

    response = await client.post(
        "/api/v1/generate/music",
        json={
            "prompt": "lyrics",
            "voice_record_id": 5,
            "title": "Track",
            "style": "pop",
        },
    )

    assert response.status_code == 409, response.text
    spend_credits.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_suno_voice_starts_validation(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "api.miniapp_routes.upload_suno_voice_audio",
        AsyncMock(return_value="https://cdn.example.test/voice.mp3"),
    )
    monkeypatch.setattr(
        "api.miniapp_routes.create_suno_voice_validation_task",
        AsyncMock(return_value="validate-task-1"),
    )
    monkeypatch.setattr(
        "api.miniapp_routes.repo.create_suno_voice",
        AsyncMock(return_value=SimpleNamespace(
            id=9,
            name="Lead vocal",
            description=None,
            style="pop",
            source_audio_url="https://cdn.example.test/voice.mp3",
            validate_task_id="validate-task-1",
            validate_phrase=None,
            voice_id=None,
            status="validating",
            error_msg=None,
            language="en",
            vocal_start_s=0,
            vocal_end_s=10,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )),
    )

    response = await client.post(
        "/api/v1/music/voices",
        data={"name": "Lead vocal", "style": "pop"},
        files={"file": ("voice.mp3", b"ID3payload", "audio/mpeg")},
    )

    assert response.status_code == 202, response.text
    assert response.json()["id"] == 9
    assert response.json()["status"] == "validating"


@pytest.mark.asyncio
async def test_refresh_suno_voice_stores_validation_phrase(client, monkeypatch) -> None:
    voice = SimpleNamespace(
        id=9,
        name="Lead vocal",
        description=None,
        style="pop",
        source_audio_url="https://cdn.example.test/voice.mp3",
        validate_task_id="validate-task-1",
        validate_phrase=None,
        voice_id=None,
        status="validating",
        error_msg=None,
        language="en",
        vocal_start_s=0,
        vocal_end_s=10,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    updated = SimpleNamespace(**{**voice.__dict__, "status": "awaiting_verification", "validate_phrase": "Sing this phrase"})

    monkeypatch.setattr("api.miniapp_routes.repo.get_suno_voice", AsyncMock(return_value=voice))
    monkeypatch.setattr(
        "api.miniapp_routes.get_suno_voice_validation_info",
        AsyncMock(return_value={"code": 200, "data": {"status": "wait_validating", "validateInfo": "Sing this phrase"}}),
    )
    monkeypatch.setattr("api.miniapp_routes.repo.update_suno_voice", AsyncMock(return_value=updated))

    response = await client.post("/api/v1/music/voices/9/refresh")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "awaiting_verification"
    assert response.json()["validate_phrase"] == "Sing this phrase"


@pytest.mark.asyncio
async def test_payment_methods_never_advertise_stars(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.settings.TELEGRAM_STARS_ENABLED", True)
    monkeypatch.setattr("api.miniapp_routes.settings.TBANK_TERMINAL_KEY", "terminal")
    monkeypatch.setattr("api.miniapp_routes.settings.TBANK_PASSWORD", "password")
    monkeypatch.setattr("api.miniapp_routes.settings.CRYPTOBOT_TOKEN", "crypto")
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_active_price_plans",
        AsyncMock(return_value=[with_tribute_offer(SimpleNamespace(key="credits_15", credits=15, price_rub=150))]),
    )

    response = await client.get("/api/v1/payment-methods")

    assert response.status_code == 200, response.text
    assert "stars" not in response.json()


@pytest.mark.asyncio
async def test_prompt_improve_returns_prompt_unchanged(client) -> None:
    response = await client.post("/api/v1/prompt/improve", json={"kind": "music", "prompt": "lofi rain"})

    assert response.status_code == 200, response.text
    assert response.json()["prompt"] == "lofi rain"



@pytest.mark.asyncio
async def test_webapp_image_models_expose_seedream_5_pro_caps(client, monkeypatch) -> None:
    stub_image_quality_prices(monkeypatch)
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_all_model_costs",
        AsyncMock(return_value=[
            SimpleNamespace(model_key="seedream/5-pro-text-to-image", display_name="Seedream 5 Pro", credits=5),
            SimpleNamespace(model_key="seedream/5-pro-image-to-image", display_name="Seedream 5 Pro Edit", credits=5),
        ]),
    )

    response = await client.get("/api/v1/models/image")

    assert response.status_code == 200, response.text
    payload = {item["key"]: item for item in response.json()}
    assert "Seedream 5 Pro" in payload["seedream/5-pro-text-to-image"]["display_name"]
    assert payload["seedream/5-pro-text-to-image"]["modes"] == ["text", "image"]
    assert payload["seedream/5-pro-text-to-image"]["aspect_ratios"] == ["1:1", "4:3", "3:4", "16:9", "9:16", "2:3", "3:2"]
    assert payload["seedream/5-pro-text-to-image"]["quality_options"] == [
        {"value": "basic", "label": "🔷 1K"},
        {"value": "high", "label": "💎 2K"},
    ]
    assert "Seedream 5 Pro" in payload["seedream/5-pro-image-to-image"]["display_name"]
    assert payload["seedream/5-pro-image-to-image"]["modes"] == ["image"]
    assert payload["seedream/5-pro-image-to-image"]["max_refs"] == 10

@pytest.mark.asyncio
async def test_payment_methods_advertise_tribute_when_configured(client, monkeypatch) -> None:
    monkeypatch.setattr("api.miniapp_routes.settings.TRIBUTE_API_KEY", "tribute-key")
    monkeypatch.setattr("api.miniapp_routes.settings.TBANK_TERMINAL_KEY", "")
    monkeypatch.setattr("api.miniapp_routes.settings.TBANK_PASSWORD", "")
    monkeypatch.setattr("api.miniapp_routes.settings.CRYPTOBOT_TOKEN", "")
    monkeypatch.setattr("api.miniapp_routes.settings.LAVA_API_KEY", "")
    monkeypatch.setattr(
        "api.miniapp_routes.repo.get_active_price_plans",
        AsyncMock(return_value=[with_tribute_offer(SimpleNamespace(key="credits_15", credits=15, price_rub=150))]),
    )

    response = await client.get("/api/v1/payment-methods")

    assert response.status_code == 200, response.text
    assert response.json() == ["tribute"]


@pytest.mark.asyncio
async def test_topup_tribute_returns_fixed_digital_product_without_pending_transaction(client, monkeypatch) -> None:
    plan = with_tribute_offer(SimpleNamespace(key="credits_15", label="мини", credits=15.0, price_rub=150.0, is_active=True))
    create_transaction = AsyncMock()
    monkeypatch.setattr("api.miniapp_routes.settings.TRIBUTE_API_KEY", "tribute-key")
    monkeypatch.setattr("api.miniapp_routes.repo.get_price_plan_by_key", AsyncMock(return_value=plan))
    monkeypatch.setattr("api.miniapp_routes.repo.create_transaction", create_transaction)
    monkeypatch.setattr(
        "payments.tribute.get_digital_product_checkout",
        AsyncMock(return_value=SimpleNamespace(payment_url="https://web.tribute.tg/p/DDs", amount_major=2.0)),
    )

    response = await client.post("/api/v1/topup/tribute", json={"plan_key": "credits_15"})

    assert response.status_code == 200, response.text
    assert response.json() == {
        "pay_url": "https://web.tribute.tg/p/DDs",
        "credits": 15.0,
        "amount_rub": 150.0,
        "amount_usd": 2.0,
        "provider": "tribute",
    }
    create_transaction.assert_not_awaited()
