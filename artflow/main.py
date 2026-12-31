# main.py
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import tempfile
import time
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from uuid import uuid4

import httpx
import redis.asyncio as aioredis
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    FSInputFile,
    MenuButtonCommands,
    Update,
    URLInputFile,
)
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from api import comet_fallback, nexus_image_adapter
from api.comet_client import close_client, get_client
from api.happywan_fixed_media_routes import HideSupplierFetchAccessLog
from api.happywan_fixed_media_routes import router as happywan_fixed_media_router
from api.happywan_trend_admin import router as happywan_trend_admin_router
from api.happywan_trend_public import router as happywan_trend_router
from api.internal_identity import HideInternalIdentityAccessLog
from api.internal_identity import router as internal_identity_router
from api.kie_webhook import (
    extract_error,
    extract_result_urls,
    extract_status,
    extract_task_id,
    is_processing,
    is_success,
)
from api.midjourney_service import MJButton, MJTaskResult
from api.miniapp_auth import get_miniapp_user
from api.miniapp_routes import WEB_TASK_PREFIX, is_web_task_id
from api.miniapp_routes import router as miniapp_router
from api.music_service import (
    SUNO_VOICE_FAILED_STATUSES,
    SUNO_VOICE_STATUS_AWAITING_VERIFICATION,
    SUNO_VOICE_STATUS_FAILED,
    SUNO_VOICE_STATUS_READY,
    extract_music_urls,
    extract_suno_provider_voice_id,
    extract_suno_validate_phrase,
    extract_suno_voice_error,
    extract_suno_voice_status,
    extract_suno_voice_task_id,
    pop_task,
)
from api.public_files import UPLOAD_ROOT, local_upload_path_from_url, mirror_url, save_public_file
from api.realtime import router as realtime_router
from api.result_video_download import HideVideoDownloadAccessLog, video_download_markup
from api.result_video_download import router as result_video_download_router
from api.trends_routes import router as trends_api_router
from api.web import router as web_router
from bot.handlers import (
    admin,
    assistant,
    balance,
    feed,
    happywan,
    image_gen,
    marketplace,
    midjourney,
    music_gen,
    payment,
    pinterest_flow,
    stale_callbacks,
    stars_payment,
    start,
    trends,
    video_gen,
)
from bot.handlers import settings as settings_handler
from bot.keyboards.main_menu import back_to_menu_kb, main_menu_kb
from bot.keyboards.midjourney import mj_action_buttons_kb
from bot.middlewares.auth import AuthMiddleware
from bot.middlewares.db import DbSessionMiddleware
from bot.middlewares.throttling import ThrottlingMiddleware
from bot.states import MidjourneyFSM
from bot.utils.dispatcher import create_dispatcher
from bot.utils.generation_reference import provider_task_reference
from bot.utils.midjourney_state import owns_midjourney_task
from bot.utils.telegram_images import (
    send_image_group_to_chat,
    send_image_to_chat,
    send_original_document_to_chat,
)
from bot.utils.telegram_ui import is_benign_telegram_error
from core.broadcast_scheduler import run_broadcast_scheduler
from core.config import settings
from core.db_backup_scheduler import run_database_backup_scheduler
from core.feed_remix_prompt import generation_prompt_is_protected, generation_public_error
from core.kie_seedance_callback import verify_generation_signature
from core.logger import setup_logging
from core.music_reconcile_scheduler import run_music_reconcile_scheduler
from core.neironych_image_reconcile_scheduler import run_neironych_image_reconcile_scheduler
from core.neironych_video_poll_gate import require_neironych_video_redis_ready
from core.neironych_video_reconcile_scheduler import run_neironych_video_reconcile_scheduler
from core.provider_errors import known_generation_user_error
from core.provider_logging import callback_anomaly, safe_identifier
from core.telegram_identity import positive_telegram_id, telegram_recipient_id
from db import repository as repo
from db.models import (
    Generation,
    GenerationStatus,
    GenerationType,
    ImageSession,
    PaymentProvider,
    TransactionStatus,
    User,
)
from db.repeat_lookup import parse_input_params
from db.seed import run_seed
from db.session import AsyncSessionLocal
from payments.cryptobot import verify_webhook_signature
from payments.lava import cached_payment_url as lava_cached_payment_url
from payments.lava import exact_rub_minor as lava_exact_rub_minor
from payments.lava import extract_amount_minor as lava_extract_amount_minor
from payments.lava import extract_currency as lava_extract_currency
from payments.lava import extract_invoice_id as lava_extract_invoice_id
from payments.lava import extract_payment_url as lava_extract_payment_url
from payments.lava import get_invoice as lava_get_invoice
from payments.lava import is_paid_invoice as lava_is_paid_invoice
from payments.lava import is_success_webhook as lava_is_success_webhook
from payments.lava import webhook_contract_id as lava_webhook_contract_id
from payments.tbank import verify_notification_token
from payments.tribute import digital_product_for_id as tribute_digital_product_for_id
from payments.tribute import digital_purchase_external_id as tribute_digital_purchase_external_id
from payments.tribute import get_order_status as tribute_get_order_status
from payments.tribute import verify_webhook_signature as tribute_verify_webhook_signature
from payments.tribute import webhook_amount_minor as tribute_webhook_amount_minor
from payments.tribute import webhook_amount_rub as tribute_webhook_amount_rub
from payments.tribute import webhook_currency as tribute_webhook_currency
from payments.tribute import webhook_order_uuid as tribute_webhook_order_uuid
from payments.tribute import webhook_product_id as tribute_webhook_product_id
from payments.tribute import webhook_purchase_id as tribute_webhook_purchase_id
from payments.tribute import webhook_status as tribute_webhook_status
from payments.tribute import webhook_telegram_user_id as tribute_webhook_telegram_user_id
from payments.tribute import webhook_telegram_username as tribute_webhook_telegram_username

logger = logging.getLogger(__name__)

mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")

_MJ_IMAGE_MODELS = {"midjourney-imagine", "midjourney-blend", "midjourney-action"}
_MJ_DESCRIBE_MODEL = "midjourney-describe"
_MJ_VIDEO_MODEL = "midjourney-video"
_PROMPT_MENU_PREVIEW_MAX = 700
_recent_telegram_updates: dict[int, float] = {}
_processing_telegram_updates: dict[int, tuple[str, float]] = {}


def _sha256_file(path: Path | None) -> str | None:
    if path is None or not path.exists() or not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_session_reference_urls(image_session: ImageSession | None) -> list[str]:
    if image_session is None:
        return []
    refs: list[str] = []
    reference_url = getattr(image_session, "reference_url", None)
    if isinstance(reference_url, str) and reference_url.strip():
        refs.append(reference_url.strip())
    raw_many = getattr(image_session, "reference_urls", None)
    if isinstance(raw_many, str) and raw_many.strip():
        try:
            parsed = json.loads(raw_many)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            refs.extend(str(item).strip() for item in parsed if str(item or "").strip())
    return list(dict.fromkeys(refs))


def _is_reference_echo_url(result_url: str, reference_urls: list[str]) -> bool:
    result_url = str(result_url or "").strip()
    if not result_url:
        return False
    result_path = local_upload_path_from_url(result_url)
    result_hash = _sha256_file(result_path)
    for ref_url in reference_urls:
        ref_url = str(ref_url or "").strip()
        if not ref_url:
            continue
        if ref_url == result_url:
            return True
        ref_path = local_upload_path_from_url(ref_url)
        if result_hash and ref_path is not None and _sha256_file(ref_path) == result_hash:
            return True
    return False


def _sanitize_provider_error(raw: str | None, *, fallback: str = "Ошибка на стороне генератора") -> str:
    text = (raw or "").strip()
    if not text:
        return fallback

    replacements = {
        "KIE.AI": "генератор",
        "KIE AI": "генератор",
        "KIE": "генератор",
        "webhook": "сигнал о готовности",
        "callback": "ответ сервиса",
        "createTask": "запуск",
        "taskId": "id задачи",
        "resultUrls": "ссылки на результат",
        "result urls": "ссылки на результат",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)

    normalized = text.strip(" .\n")
    return normalized or fallback


def _midjourney_webhook_secret() -> str:
    return (settings.MIDJOURNEY_WEBHOOK_SECRET or settings.WEBHOOK_SECRET).strip()


def _is_production_env() -> bool:
    return str(settings.ENV or "").strip().lower() in {"prod", "production"}


def _verify_kie_webhook_secret(secret: str | None, header_secret: str | None = None) -> None:
    configured = (settings.KIE_WEBHOOK_SECRET or "").strip()
    if not configured:
        if _is_production_env():
            logger.error("KIE webhook secret is required in production")
            raise HTTPException(status_code=503, detail="KIE webhook secret is not configured")
        return
    provided = [value.strip() for value in (secret, header_secret) if value]
    if not any(hmac.compare_digest(value, configured) for value in provided):
        raise HTTPException(status_code=403, detail="Invalid KIE webhook secret")


def _verify_midjourney_webhook_secret(secret: str | None) -> None:
    expected_secret = _midjourney_webhook_secret()
    if not expected_secret:
        if _is_production_env():
            logger.error("Midjourney webhook secret is required in production")
            raise HTTPException(status_code=503, detail="Midjourney webhook secret is not configured")
        return
    if not secret or not hmac.compare_digest(secret, expected_secret):
        raise HTTPException(status_code=403, detail="Invalid Midjourney webhook secret")


def _verify_telegram_webhook_secret(secret: str | None) -> None:
    expected_secret = (settings.WEBHOOK_SECRET or "").strip()
    if not expected_secret:
        if _is_production_env():
            logger.error("Telegram webhook secret is required in production")
            raise HTTPException(status_code=503, detail="Telegram webhook secret is not configured")
        return
    if not secret or not hmac.compare_digest(secret.strip(), expected_secret):
        raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret")


def _midjourney_button_state(buttons: list[MJButton]) -> list[dict[str, str]]:
    return [
        {"custom_id": button.custom_id, "label": button.label, "emoji": button.emoji}
        for button in buttons
    ]


def _is_feed_prompt_derivative(gen: Generation) -> bool:
    return bool(getattr(gen, "source_feed_gen_id", None))


async def _prompt_actions_allowed_for_generation(session, gen: Generation) -> bool:
    if parse_input_params(getattr(gen, "input_params", None)).get("hidden_prompt"):
        return False
    source_feed_gen_id = getattr(gen, "source_feed_gen_id", None)
    if not source_feed_gen_id:
        return True
    source = await repo.get_generation_by_id(session, source_feed_gen_id)
    return bool(
        source
        and getattr(source, "user_id", None) == getattr(gen, "user_id", None)
        and not generation_prompt_is_protected(source)
    )


def _kie_result_caption(gen: Generation) -> str:
    return "✅ <b>Готово!</b>" + provider_task_reference(getattr(gen, "task_id", None))


def _is_repeat_generation(gen: Generation) -> bool:
    action_type = getattr(gen, "action_type", None)
    action_value = str(getattr(action_type, "value", action_type) or "")
    return action_value == "repeat" or action_value.endswith(".repeat")


def _web_task_lookup_id(task_id: str | None) -> str:
    value = str(task_id or "").strip()
    if not value or value.startswith(WEB_TASK_PREFIX):
        return value
    return f"{WEB_TASK_PREFIX}{value}"


def _should_notify_generation_in_bot(gen: Generation | None) -> bool:
    return bool(gen) and not is_web_task_id(getattr(gen, "task_id", None))


def _refund_notice_line(refunded: float) -> str:
    """Claim a refund only when the refund really happened."""
    return "\nКредиты возвращены." if refunded > 0 else ""


def _prompt_menu_preview_for_generation(gen: Generation, prompt: str | None) -> str | None:
    return None if _is_repeat_generation(gen) else prompt


def _prompt_menu_text(prompt: str | None) -> str:
    return "Что делаем дальше?"


def _looks_like_image_asset(url: str | None) -> bool:
    value = str(url or "").strip().lower().split("?", 1)[0].split("#", 1)[0]
    return value.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"))


def _extract_video_result_urls(payload: dict) -> list[str]:
    data = payload.get("data") if isinstance(payload, dict) else None
    candidates: list[str] = []
    if isinstance(data, dict):
        result_json_str = data.get("resultJson")
        if isinstance(result_json_str, str) and result_json_str.strip():
            try:
                parsed = json.loads(result_json_str)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                for key in ("resultUrls", "result_urls", "videoUrls", "video_urls", "urls"):
                    value = parsed.get(key)
                    if isinstance(value, list):
                        candidates.extend(str(item).strip() for item in value if str(item or "").strip())
                    elif isinstance(value, str) and value.strip():
                        candidates.append(value.strip())
                for key in ("resultUrl", "result_url", "videoUrl", "video_url", "url"):
                    value = parsed.get(key)
                    if isinstance(value, str) and value.strip():
                        candidates.append(value.strip())
        if not candidates:
            for key in ("resultUrls", "result_urls", "videoUrls", "video_urls", "urls"):
                value = data.get(key)
                if isinstance(value, list):
                    candidates.extend(str(item).strip() for item in value if str(item or "").strip())
                elif isinstance(value, str) and value.strip():
                    candidates.append(value.strip())
            for key in ("resultUrl", "result_url", "videoUrl", "video_url", "url"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    candidates.append(value.strip())
    if not candidates:
        candidates = extract_result_urls(payload)
    filtered = [url for url in dict.fromkeys(candidates) if url and not _looks_like_image_asset(url)]
    return filtered or list(dict.fromkeys(candidates))


def _claim_telegram_update_memory(update_id: int) -> tuple[str, str | None]:
    now = time.monotonic()
    if len(_recent_telegram_updates) > 10_000:
        for key, expires_at in list(_recent_telegram_updates.items()):
            if expires_at <= now:
                _recent_telegram_updates.pop(key, None)
    if len(_processing_telegram_updates) > 10_000:
        for key, (_, expires_at) in list(_processing_telegram_updates.items()):
            if expires_at <= now:
                _processing_telegram_updates.pop(key, None)

    done_until = _recent_telegram_updates.get(update_id)
    if done_until is not None:
        if done_until > now:
            return "done", None
        _recent_telegram_updates.pop(update_id, None)

    processing = _processing_telegram_updates.get(update_id)
    if processing is not None:
        if processing[1] > now:
            return "processing", None
        _processing_telegram_updates.pop(update_id, None)

    token = f"memory:{uuid4().hex}"
    _processing_telegram_updates[update_id] = (
        token,
        now + settings.TELEGRAM_WEBHOOK_PROCESSING_LEASE_SECONDS,
    )
    return "claimed", token


async def _claim_telegram_update(update_id: int) -> tuple[str, str | None]:
    if redis_client is not None:
        try:
            key = f"telegram:update:{settings.BOT_USERNAME}:{update_id}"
            token = uuid4().hex
            claimed = await redis_client.set(
                key,
                f"processing:{token}",
                ex=settings.TELEGRAM_WEBHOOK_PROCESSING_LEASE_SECONDS,
                nx=True,
            )
            if claimed:
                return "claimed", token
            current = await redis_client.get(key)
            if isinstance(current, bytes):
                current = current.decode("utf-8", errors="replace")
            if current in {"done", "1"}:
                return "done", None
            return "processing", None
        except Exception as exc:
            logger.warning(
                "Telegram update dedupe Redis fallback update_id=%s error_type=%s",
                update_id,
                type(exc).__name__,
            )
    return _claim_telegram_update_memory(update_id)


async def _telegram_duplicate_completed(update_id: int) -> bool:
    # Let the original handler finish without creating a second claim. One
    # read-only probe, bounded separately from the webhook lease/handler.
    await asyncio.sleep(0.20)
    if _recent_telegram_updates.get(update_id, 0) > time.monotonic():
        return True
    if redis_client is None:
        return False
    try:
        key = f"telegram:update:{settings.BOT_USERNAME}:{update_id}"
        value = await asyncio.wait_for(redis_client.get(key), timeout=0.10)
    except Exception:
        return False
    return value in ("done", b"done", "1", b"1")


def _telegram_receipt_kind(update: Update) -> str:
    if update.pre_checkout_query is not None:
        return "pre_checkout"
    if update.callback_query is not None:
        return "callback"
    message = update.message
    if message is None:
        return "other"
    if message.successful_payment is not None:
        return "payment"
    if message.text and any(e.type == "bot_command" and e.offset == 0 for e in message.entities or ()):
        parts = message.text.split(maxsplit=1)
        if parts and parts[0].partition("@")[0].lower() == "/start":
            return "start_deep_link" if len(parts) == 2 else "start_plain"
    return "message"


async def _complete_telegram_update(update_id: int, token: str) -> bool:
    if token.startswith("memory:"):
        current = _processing_telegram_updates.get(update_id)
        if current is None or current[0] != token:
            return False
        _processing_telegram_updates.pop(update_id, None)
        _recent_telegram_updates[update_id] = (
            time.monotonic() + settings.TELEGRAM_WEBHOOK_DEDUPE_TTL_SECONDS
        )
        return True

    if redis_client is None:
        return False
    key = f"telegram:update:{settings.BOT_USERNAME}:{update_id}"
    script = (
        "if redis.call('GET', KEYS[1]) == ARGV[1] then "
        "redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3]); return 1 "
        "else return 0 end"
    )
    try:
        completed = await redis_client.eval(
            script,
            1,
            key,
            f"processing:{token}",
            "done",
            settings.TELEGRAM_WEBHOOK_DEDUPE_TTL_SECONDS,
        )
        return bool(completed)
    except Exception as exc:
        logger.warning(
            "Telegram update completion Redis error update_id=%s error_type=%s",
            update_id,
            type(exc).__name__,
        )
        return False


async def _release_telegram_update(update_id: int, token: str) -> bool:
    if token.startswith("memory:"):
        current = _processing_telegram_updates.get(update_id)
        if current is None or current[0] != token:
            return False
        _processing_telegram_updates.pop(update_id, None)
        return True

    if redis_client is None:
        return False
    key = f"telegram:update:{settings.BOT_USERNAME}:{update_id}"
    script = (
        "if redis.call('GET', KEYS[1]) == ARGV[1] then "
        "return redis.call('DEL', KEYS[1]) else return 0 end"
    )
    try:
        released = await redis_client.eval(script, 1, key, f"processing:{token}")
        return bool(released)
    except Exception as exc:
        logger.warning(
            "Telegram update release Redis error update_id=%s error_type=%s",
            update_id,
            type(exc).__name__,
        )
        return False


async def _get_midjourney_context(user_tg_id: int | None):
    if positive_telegram_id(user_tg_id) is None or not bot or not dp:
        return None
    return dp.fsm.get_context(bot=bot, chat_id=user_tg_id, user_id=user_tg_id)


async def _delete_midjourney_status_message(user_tg_id: int | None, message_id: int | None) -> None:
    if positive_telegram_id(user_tg_id) is None or not bot or not message_id:
        return
    try:
        await bot.delete_message(chat_id=user_tg_id, message_id=message_id)
    except TelegramBadRequest as exc:
        if is_benign_telegram_error(exc):
            return
        logger.debug("Failed to delete MJ status message chat=%s message=%s: %s", user_tg_id, message_id, exc)
    except Exception as exc:
        logger.debug("Failed to delete MJ status message chat=%s message=%s: %s", user_tg_id, message_id, exc)


async def _mark_midjourney_failed(
    session,
    gen: Generation,
    user_tg_id: int | None,
    error_text: str,
    *,
    state_ctx=None,
) -> tuple[bool, float]:
    failed, refunded = await repo.fail_generation_and_refund(
        session,
        gen.id,
        error_text,
        refund_note="midjourney_webhook",
    )
    if await owns_midjourney_task(state_ctx, gen.task_id):
        data = await state_ctx.get_data()
        await _delete_midjourney_status_message(user_tg_id, data.get("mj_status_message_id"))
        await state_ctx.clear()
    return failed, refunded


async def _finish_midjourney_image_generation(
    gen: Generation,
    user_tg_id: int,
    task_result: MJTaskResult,
    *,
    state_ctx=None,
) -> None:
    if await owns_midjourney_task(state_ctx, task_result.task_id):
        data = await state_ctx.get_data()
        await _delete_midjourney_status_message(user_tg_id, data.get("mj_status_message_id"))
        await state_ctx.update_data(
            task_id=task_result.task_id,
            buttons=_midjourney_button_state(task_result.buttons),
            mj_status_message_id=None,
        )
        await state_ctx.set_state(MidjourneyFSM.viewing_result)

    caption = "✅ Blend готово!" if gen.model == "midjourney-blend" else "✅ Готово!"
    if gen.model != "midjourney-blend" and not generation_prompt_is_protected(gen):
        caption += f"\n\n<i>{gen.prompt[:200]}</i>"
    caption += provider_task_reference(task_result.task_id)
    reply_markup = mj_action_buttons_kb(task_result.buttons, task_id=task_result.task_id) if task_result.buttons else main_menu_kb()
    await bot.send_photo(  # type: ignore[union-attr]
        chat_id=user_tg_id,
        photo=URLInputFile(task_result.image_url, filename="image.jpg"),
        caption=caption,
        reply_markup=reply_markup,
    )
    await bot.send_document(  # type: ignore[union-attr]
        chat_id=user_tg_id,
        document=URLInputFile(task_result.image_url, filename="image.jpg"),
        caption="📎 Оригинал" + provider_task_reference(task_result.task_id),
    )


async def _finish_midjourney_describe_generation(
    gen: Generation,
    user_tg_id: int,
    task_result: MJTaskResult,
    *,
    state_ctx=None,
) -> None:
    if await owns_midjourney_task(state_ctx, task_result.task_id):
        data = await state_ctx.get_data()
        await _delete_midjourney_status_message(user_tg_id, data.get("mj_status_message_id"))
        await state_ctx.clear()

    prompts_text = task_result.prompt or "Промпт не получен"
    await bot.send_message(  # type: ignore[union-attr]
        chat_id=user_tg_id,
        text=f"🔍 <b>Описание изображения:</b>\n\n{prompts_text}" + provider_task_reference(task_result.task_id),
        reply_markup=main_menu_kb(),
    )


async def _finish_midjourney_video_generation(
    gen: Generation,
    user_tg_id: int,
    task_result: MJTaskResult,
    *,
    state_ctx=None,
) -> None:
    if await owns_midjourney_task(state_ctx, task_result.task_id):
        data = await state_ctx.get_data()
        await _delete_midjourney_status_message(user_tg_id, data.get("mj_status_message_id"))
        await state_ctx.clear()

    await bot.send_video(  # type: ignore[union-attr]
        chat_id=user_tg_id,
        video=URLInputFile(
            task_result.video_url or (task_result.video_urls[0] if task_result.video_urls else "") or task_result.image_url,
            filename="video.mp4",
        ),
        caption="✅ MJ Видео готово!" + provider_task_reference(task_result.task_id),
        reply_markup=main_menu_kb(),
    )


async def _download_url_to_tempfile(url: str, suffix: str = ".bin") -> str | None:
    tmp_path = None
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        }
        async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=120) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp_path = tmp.name
                    async for chunk in resp.aiter_bytes(1024 * 256):
                        if chunk:
                            tmp.write(chunk)
        return tmp_path
    except Exception as e:
        logger.warning("Failed to download remote media %s: %s", url, e)
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass
        return None


async def _retry_set_bot_commands(bot: Bot, delay_seconds: int) -> None:
    await asyncio.sleep(delay_seconds)
    await _set_bot_commands(bot, schedule_retry=False)


async def _set_bot_commands(bot: Bot, *, schedule_retry: bool = True) -> None:
    commands = [
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="menu", description="Открыть меню"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="assistant", description="AI-ассистент"),
        BotCommand(command="feed", description="Лента работ"),
        BotCommand(command="trends", description="Тренды от администратора"),
        BotCommand(command="prompts", description="Библиотека промптов"),
    ]
    if settings.ADMIN_IDS:
        commands.append(BotCommand(command="admin", description="Админ-панель"))
    retry_after = 0
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
    except TelegramRetryAfter as exc:
        retry_after = max(retry_after, int(exc.retry_after))
        logger.warning("Telegram setMyCommands rate-limited during startup, retry_after=%s", exc.retry_after)

    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonCommands(),
        )
    except TelegramRetryAfter as exc:
        retry_after = max(retry_after, int(exc.retry_after))
        logger.warning("Telegram setChatMenuButton rate-limited during startup, retry_after=%s", exc.retry_after)

    if retry_after and schedule_retry:
        delay_seconds = min(retry_after + 2, 3600)
        logger.warning("Scheduling Telegram command/menu retry in %s seconds", delay_seconds)
        asyncio.create_task(_retry_set_bot_commands(bot, delay_seconds))


async def _accrue_referral_commissions(session, user: "User", transaction, bot_instance: Bot | None = None) -> None:
    """Начисляет реферальные комиссии и пишет неизменяемый журнал по платежу."""
    amount_rub = float(getattr(transaction, "amount_rub", 0) or 0)
    transaction_id = int(getattr(transaction, "id", 0) or 0)
    if not transaction_id:
        raise ValueError("Referral commission requires a persisted transaction")
    if settings.REFERRAL_FREEZE:
        logger.warning(
            "Referral freeze active: skip commission accrual for user_id=%s transaction_id=%s amount=%.2f",
            getattr(user, "id", None),
            transaction_id,
            amount_rub,
        )
        return
    active_bot = bot_instance or bot
    pairs = [
        (1, user.referrer_id, settings.REFERRAL_COMMISSION_L1),
        (2, user.referrer_l2_id, settings.REFERRAL_COMMISSION_L2),
        (3, user.referrer_l3_id, settings.REFERRAL_COMMISSION_L3),
    ]
    for level, ref_id, pct in pairs:
        if not ref_id or pct <= 0:
            continue
        commission = round(amount_rub * pct, 2)
        entry = await repo.record_referral_commission(
            session,
            transaction_id=transaction_id,
            payer_user_id=user.id,
            recipient_user_id=ref_id,
            level=level,
            rate=float(pct),
            payment_amount_rub=amount_rub,
            amount_rub=commission,
            event_type="accrual",
        )
        if entry is None:
            logger.info(
                "Referral commission duplicate suppressed transaction_id=%s recipient_user_id=%s level=%s",
                transaction_id,
                ref_id,
                level,
            )
            continue
        referrer = await repo.get_user_by_id(session, ref_id)
        if telegram_recipient_id(referrer) is not None and active_bot:
            try:
                await active_bot.send_message(
                    referrer.tg_id,
                    f"💰 Реферальная комиссия: <b>+{commission:.2f}₽</b>\n"
                    f"Один из рефералов пополнил баланс на {amount_rub:.0f}₽.",
                )
            except Exception:
                pass
        logger.info(
            "Referral commission %.2f₽ -> user_id=%s level=%s transaction_id=%s (%.0f%%)",
            commission,
            ref_id,
            level,
            transaction_id,
            pct * 100,
        )


async def _reverse_referral_commissions(session, user: "User", transaction) -> None:
    """Откатывает комиссию один раз и записывает реверс в тот же платёжный журнал."""
    amount_rub = float(getattr(transaction, "amount_rub", 0) or 0)
    transaction_id = int(getattr(transaction, "id", 0) or 0)
    if not transaction_id:
        raise ValueError("Referral commission reversal requires a persisted transaction")

    original_entries = await repo.get_referral_commissions_for_transaction(
        session,
        transaction_id,
        event_type="accrual",
    )
    if not original_entries:
        # Never reconstruct a reversal from today's chain/rates. Missing rows can
        # mean a legacy payment created before the ledger or a payment made while
        # referral accrual was frozen. Auto-debiting either case would fabricate
        # accounting data and can make referral_balance incorrect.
        logger.warning(
            "Referral commission reversal skipped without accrual ledger transaction_id=%s payer_user_id=%s amount=%.2f; manual reconciliation required for legacy/frozen payment",
            transaction_id,
            getattr(user, "id", None),
            amount_rub,
        )
        return

    rows = [
        (
            int(entry.level),
            int(entry.recipient_user_id),
            float(entry.rate),
            float(entry.payment_amount_rub),
            abs(float(entry.amount_rub)),
        )
        for entry in original_entries
    ]

    for level, ref_id, pct, original_payment_amount, commission in rows:
        entry = await repo.record_referral_commission(
            session,
            transaction_id=transaction_id,
            payer_user_id=user.id,
            recipient_user_id=ref_id,
            level=level,
            rate=pct,
            payment_amount_rub=original_payment_amount,
            amount_rub=-commission,
            event_type="reversal",
        )
        if entry is None:
            logger.info(
                "Referral commission reversal duplicate suppressed transaction_id=%s recipient_user_id=%s level=%s",
                transaction_id,
                ref_id,
                level,
            )
            continue
        logger.info(
            "Referral commission reversed %.2f₽ -> user_id=%s level=%s transaction_id=%s (%.0f%%)",
            commission,
            ref_id,
            level,
            transaction_id,
            pct * 100,
        )


# ── Global instances ──────────────────────────────────────────────────────────

bot: Bot | None = None
dp: Dispatcher | None = None
redis_client: aioredis.Redis | None = None
broadcast_scheduler_task: asyncio.Task | None = None
broadcast_scheduler_stop: asyncio.Event | None = None
music_reconcile_task: asyncio.Task | None = None
music_reconcile_stop: asyncio.Event | None = None
neironych_image_reconcile_task: asyncio.Task | None = None
neironych_image_reconcile_stop: asyncio.Event | None = None
neironych_video_reconcile_task: asyncio.Task | None = None
neironych_video_reconcile_stop: asyncio.Event | None = None


async def _run_telegram_startup_step(operation, *, label: str, required: bool = True, attempts: int = 5) -> bool:
    """Retry transient Telegram API failures without a tight restart loop."""
    for attempt in range(1, attempts + 1):
        try:
            await operation()
            return True
        except (TelegramNetworkError, asyncio.TimeoutError, OSError):
            if attempt == attempts:
                logger.exception(
                    "Telegram startup step failed after retries: step=%s required=%s",
                    label,
                    required,
                )
                if required:
                    raise
                return False
            delay = min(2**attempt, 16)
            logger.warning(
                "Telegram startup step failed; retrying: step=%s attempt=%s/%s delay_seconds=%s",
                label,
                attempt,
                attempts,
                delay,
                exc_info=True,
            )
            await asyncio.sleep(delay)
    return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot, dp, redis_client, broadcast_scheduler_task, broadcast_scheduler_stop
    global music_reconcile_task, music_reconcile_stop
    global neironych_image_reconcile_task, neironych_image_reconcile_stop
    global neironych_video_reconcile_task, neironych_video_reconcile_stop
    setup_logging()

    # Redis
    redis_client = aioredis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=3.0,
    )
    try:
        # Mandatory before webhook setup or serving HTTP: a lazy Redis client
        # does not guarantee the worker can claim/persist Seedance tasks.
        await require_neironych_video_redis_ready(redis_client)
    except Exception:
        await redis_client.aclose()
        raise

    # Bot + Dispatcher
    storage = RedisStorage(redis=redis_client)
    bot = Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    commands_ready = await _run_telegram_startup_step(
        lambda: _set_bot_commands(bot),
        label="set_bot_commands",
        required=False,
    )
    if not commands_ready:
        logger.error("Telegram bot commands/menu are temporarily unavailable; app will continue and retry in background")
        asyncio.create_task(_retry_set_bot_commands(bot, 30))
    dp = create_dispatcher(storage)

    # Middlewares (порядок важен)
    dp.update.middleware(DbSessionMiddleware())
    dp.update.middleware(AuthMiddleware())
    dp.message.middleware(ThrottlingMiddleware(redis_client))

    # Routers
    from bot.handlers import channel_share, platform_link

    dp.include_router(platform_link.router)
    dp.include_router(start.router)
    dp.include_router(channel_share.router)
    dp.include_router(assistant.router)
    dp.include_router(trends.router)
    dp.include_router(pinterest_flow.router)
    dp.include_router(feed.router)
    dp.include_router(image_gen.router)
    dp.include_router(happywan.router)
    dp.include_router(video_gen.router)
    dp.include_router(music_gen.router)
    dp.include_router(midjourney.router)
    dp.include_router(balance.router)
    dp.include_router(payment.router)
    dp.include_router(admin.router)
    dp.include_router(marketplace.router)
    dp.include_router(marketplace.mod_router)
    dp.include_router(settings_handler.router)
    dp.include_router(stars_payment.router)
    dp.include_router(stale_callbacks.router)

    await run_seed()

    # Webhook
    webhook_url = f"{settings.WEBHOOK_URL}{settings.WEBHOOK_PATH}"
    await _run_telegram_startup_step(
        lambda: bot.set_webhook(
            url=webhook_url,
            secret_token=settings.WEBHOOK_SECRET,
            allowed_updates=dp.resolve_used_update_types(),
        ),
        label="set_webhook",
        required=True,
    )
    logger.info("Webhook set: %s", webhook_url)

    # Warm up CometAPI client
    get_client()

    broadcast_scheduler_stop = asyncio.Event()
    broadcast_scheduler_task = asyncio.create_task(run_broadcast_scheduler(broadcast_scheduler_stop, bot))
    db_backup_scheduler_stop = asyncio.Event()
    db_backup_scheduler_task = asyncio.create_task(run_database_backup_scheduler(db_backup_scheduler_stop, bot))
    music_reconcile_stop = asyncio.Event()
    music_reconcile_task = asyncio.create_task(run_music_reconcile_scheduler(music_reconcile_stop))
    neironych_image_reconcile_stop = asyncio.Event()
    neironych_image_reconcile_task = asyncio.create_task(
        run_neironych_image_reconcile_scheduler(neironych_image_reconcile_stop)
    )
    neironych_video_reconcile_stop = asyncio.Event()
    neironych_video_reconcile_task = asyncio.create_task(
        run_neironych_video_reconcile_scheduler(neironych_video_reconcile_stop)
    )

    from core.kling4_recovery import run_kling4_recovery
    kling4_stop = asyncio.Event()
    kling4_task = asyncio.create_task(run_kling4_recovery(kling4_stop))

    canonical_task = None
    canonical_stop = asyncio.Event()
    if (settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_GENERATION_ENABLED
            and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED):
        from db.canonical_generation_worker import run_scheduler
        canonical_task = asyncio.create_task(run_scheduler(canonical_stop))

    edit_task = None
    edit_stop = asyncio.Event()
    if settings.APIX_CANONICAL_PHOTO_EDIT_LIVE_RECEIPT_ENABLED:
        from api.canonical_photo_edit_runtime import start_edit_scheduler
        edit_task = start_edit_scheduler(edit_stop)

    yield

    edit_stop.set()
    if edit_task is not None:
        await edit_task
    canonical_stop.set()
    if canonical_task is not None:
        await canonical_task
    kling4_stop.set()
    await kling4_task

    # Shutdown
    if broadcast_scheduler_stop is not None:
        broadcast_scheduler_stop.set()
    if db_backup_scheduler_stop is not None:
        db_backup_scheduler_stop.set()
    if music_reconcile_stop is not None:
        music_reconcile_stop.set()
    if neironych_image_reconcile_stop is not None:
        neironych_image_reconcile_stop.set()
    if neironych_video_reconcile_stop is not None:
        neironych_video_reconcile_stop.set()
    if broadcast_scheduler_task is not None:
        try:
            await broadcast_scheduler_task
        except Exception:
            logger.exception("Broadcast scheduler shutdown failed")
    if db_backup_scheduler_task is not None:
        try:
            await db_backup_scheduler_task
        except Exception:
            logger.exception("DB backup scheduler shutdown failed")
    if music_reconcile_task is not None:
        try:
            await music_reconcile_task
        except Exception:
            logger.exception("Music reconcile scheduler shutdown failed")
    if neironych_image_reconcile_task is not None:
        try:
            await neironych_image_reconcile_task
        except Exception:
            logger.exception("Neironych image reconciliation scheduler shutdown failed")
    if neironych_video_reconcile_task is not None:
        try:
            await neironych_video_reconcile_task
        except Exception:
            logger.exception("Neironych video reconciliation scheduler shutdown failed")
    await close_client()
    await redis_client.aclose()
    logger.info("Shutdown complete")



app = FastAPI(
    title="APIX",
    description="APIX AI API for Telegram auth, content generation, billing, prompt library, feed, and provider webhooks.",
    version="1.0.0",
    lifespan=lifespan,
)


_TRANSPARENT_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
    b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class UploadStaticFiles(StaticFiles):
    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return
        await super().__call__(scope, receive, send)

    async def get_response(self, path: str, scope) -> Response:
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404:
                raise
            logger.warning("Missing static upload requested: %s", path)
            headers = {"Cache-Control": "no-store, max-age=0"}
            media_type, _ = mimetypes.guess_type(path)
            if media_type is None or not media_type.startswith("image/"):
                return Response(status_code=404, headers=headers)
            return Response(
                content=_TRANSPARENT_PNG,
                media_type="image/png",
                headers=headers,
            )


@app.middleware("http")
async def miniapp_no_cache(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/internal/v1/"):
        response.headers["Cache-Control"] = "private, no-store"
        return response
    if path.startswith("/app/assets/") and response.status_code < 400:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        if "Pragma" in response.headers:
            del response.headers["Pragma"]
        if "Expires" in response.headers:
            del response.headers["Expires"]
        return response
    if path.startswith("/js/") or path.startswith("/css/"):
        response.headers["Cache-Control"] = "public, max-age=600"
        if "Pragma" in response.headers:
            del response.headers["Pragma"]
        if "Expires" in response.headers:
            del response.headers["Expires"]
        return response
    if path == "/app" or path.startswith("/app/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
app.mount(settings.STATIC_UPLOAD_URL_PATH, UploadStaticFiles(directory=str(UPLOAD_ROOT)), name="static_upload")
logging.getLogger("uvicorn.access").addFilter(HideInternalIdentityAccessLog())
app.include_router(internal_identity_router)
if settings.APIX_INTERNAL_LINK_ENABLED and (settings.APIX_CANONICAL_REGISTRATION_ENABLED or settings.APIX_CANONICAL_ACCOUNT_MODE_ENABLED):
    from api.internal_registration import router as canonical_registration_router
    app.include_router(canonical_registration_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_TRENDS_READ_ENABLED:
    from api.internal_trends_read import router as canonical_trends_router

    app.include_router(canonical_trends_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_FEED_WRITE_ENABLED:
    from api.internal_feed_write import router as canonical_feed_router

    app.include_router(canonical_feed_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_VIDEO_REF_ENABLED:
    from api.internal_video_ref import router as canonical_video_ref_router

    app.include_router(canonical_video_ref_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_PHOTO_EDIT_ENABLED:
    from api.internal_photo_edit import router as canonical_photo_edit_router

    app.include_router(canonical_photo_edit_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_MEDIA_ENABLED:
    from api.internal_media import router as canonical_media_router

    app.include_router(canonical_media_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_REPEAT_ENABLED:
    from api.internal_feed_repeat import router as canonical_repeat_router

    app.include_router(canonical_repeat_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_GENERATION_ENABLED:
    from api.internal_generation_read import router as canonical_generation_router
    app.include_router(canonical_generation_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_WORKS_ENABLED:
    from api.internal_works import router as canonical_works_router

    app.include_router(canonical_works_router)
if settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_CATALOG_ENABLED:
    from api.internal_catalog import router as canonical_catalog_router

    app.include_router(canonical_catalog_router)
if (settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_PAYMENT_ENABLED
        and settings.APIX_CANONICAL_PAYMENT_DEMO_RUNTIME_ENABLED):
    from api.internal_payment import get_payment_runtime
    from api.internal_payment import router as canonical_payment_router

    # Invalid or missing reviewed config must not expose the callback or API.
    if get_payment_runtime() is not None:
        app.include_router(canonical_payment_router)
app.include_router(miniapp_router)
app.include_router(trends_api_router)
app.include_router(happywan_trend_admin_router)
app.include_router(happywan_trend_router)
app.include_router(happywan_fixed_media_router)
logging.getLogger("uvicorn.access").addFilter(HideSupplierFetchAccessLog())
app.include_router(result_video_download_router)
logging.getLogger("uvicorn.access").addFilter(HideVideoDownloadAccessLog())
app.include_router(realtime_router)
app.include_router(web_router, prefix="/api/web")

PROMPT_RIOT_DIR = Path("web/static/prompt-riot")
WEBAPP_DIST = Path("webapp/dist")
if PROMPT_RIOT_DIR.exists():
    app.mount(
        "/prompt-riot",
        StaticFiles(directory=str(PROMPT_RIOT_DIR), html=True),
        name="prompt_riot_app",
    )

if WEBAPP_DIST.exists():
    @app.api_route("/app", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/app/", methods=["GET", "HEAD"], include_in_schema=False)
    async def miniapp_index() -> FileResponse:
        return FileResponse(WEBAPP_DIST / "index.html")

    @app.api_route("/app/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def miniapp_files(path: str) -> FileResponse:
        parts = [part for part in path.split("/") if part]
        if (
            any(part.startswith(".") for part in parts)
            or any(part in {"__pycache__", "node_modules"} for part in parts)
            or ".." in parts
        ):
            raise HTTPException(status_code=404, detail="Not found")
        candidate = (WEBAPP_DIST / path).resolve()
        dist_root = WEBAPP_DIST.resolve()
        if dist_root in candidate.parents and candidate.is_file():
            return FileResponse(candidate)
        if dist_root not in candidate.parents:
            raise HTTPException(status_code=404, detail="Not found")
        if parts and parts[0] == "assets":
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(WEBAPP_DIST / "index.html")
else:
    @app.get("/app", response_class=PlainTextResponse, include_in_schema=False)
    async def miniapp_not_built() -> str:
        return "Mini app is not built. Run: cd webapp && npm install && npm run build"

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://apixbotai.com",
        "https://www.apixbotai.com",
        "https://apix.chillcreative.ru",
        "https://artflow.ru",
        "http://localhost:3000",
    ],
    allow_methods=["GET", "POST"],
    allow_headers=[
        "Content-Type",
        "Authorization",
        "X-Telegram-Bot-Api-Secret-Token",
        "X-Telegram-Init-Data",
        "X-Web-Auth-Token",
        "X-Dev-Tg-Id",
    ],
)


def _is_supported_reference_image(data: bytes, content_type: str | None) -> bool:
    content = (content_type or "").lower()
    if content and not content.startswith("image/"):
        return False
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or (data.startswith(b"RIFF") and b"WEBP" in data[:16])
    )


@app.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    _user=Depends(get_miniapp_user),
) -> dict:
    """Upload an image for use as a reference in generation."""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="Empty file")
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File too large (max 20 MB)")
    if not _is_supported_reference_image(data, file.content_type):
        raise HTTPException(status_code=422, detail="Only JPEG, PNG and WebP images are supported")
    url = save_public_file(data, file.content_type)
    return {"url": url}


# ── Telegram Webhook ──────────────────────────────────────────────────────────

async def _process_telegram_update(update: Update) -> None:
    try:
        await dp.feed_update(bot, update)  # type: ignore[arg-type]
    except TelegramForbiddenError:
        logger.info(
            "Ignoring Telegram webhook update for unavailable chat update_id=%s",
            update.update_id,
        )
    except TelegramEntityTooLarge:
        logger.warning(
            "Ignoring oversized Telegram webhook update update_id=%s",
            update.update_id,
        )
    except TelegramBadRequest as exc:
        if is_benign_telegram_error(exc):
            logger.debug(
                "Ignoring benign Telegram callback error update_id=%s error_type=%s",
                update.update_id,
                type(exc).__name__,
            )
            return
        logger.warning(
            "Telegram webhook terminal bad request update_id=%s error_type=%s",
            update.update_id,
            type(exc).__name__,
        )
    except Exception as exc:
        logger.warning(
            "Telegram webhook update processing failed update_id=%s error_type=%s",
            update.update_id,
            type(exc).__name__,
        )
        raise


@app.post(settings.WEBHOOK_PATH)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict:
    _verify_telegram_webhook_secret(x_telegram_bot_api_secret_token)

    body = await request.json()
    update = Update.model_validate(body)
    received_at = time.monotonic()
    claim_state, claim_token = await _claim_telegram_update(update.update_id)
    kind = _telegram_receipt_kind(update)
    if claim_state == "done":
        logger.info("Telegram webhook duplicate_completed kind=%s update_id=%s", kind, update.update_id)
        return {"ok": True}
    if claim_state == "processing":
        if await _telegram_duplicate_completed(update.update_id):
            logger.info("Telegram webhook concurrent_duplicate_completed kind=%s update_id=%s", kind, update.update_id)
            return {"ok": True}
        logger.info(
            "Telegram webhook retry_inflight kind=%s update_id=%s elapsed_ms=%.1f",
            kind,
            update.update_id,
            (time.monotonic() - received_at) * 1000,
        )
        raise HTTPException(status_code=503, detail="Telegram update is still processing")
    if not claim_token:
        logger.warning("Telegram webhook retry_claim kind=%s update_id=%s", kind, update.update_id)
        raise HTTPException(status_code=503, detail="Telegram update could not be claimed")

    try:
        await _process_telegram_update(update)
    except Exception as exc:
        await _release_telegram_update(update.update_id, claim_token)
        logger.warning(
            "Telegram webhook retry_handler kind=%s update_id=%s error_type=%s elapsed_ms=%.1f",
            kind,
            update.update_id,
            type(exc).__name__,
            (time.monotonic() - received_at) * 1000,
        )
        raise HTTPException(
            status_code=503,
            detail="Temporary Telegram update processing failure",
        ) from exc

    if not await _complete_telegram_update(update.update_id, claim_token):
        logger.warning("Telegram webhook retry_lease kind=%s update_id=%s", kind, update.update_id)
        raise HTTPException(
            status_code=503,
            detail="Telegram update processing lease expired",
        )
    elapsed_ms = (time.monotonic() - received_at) * 1000
    if elapsed_ms >= 1000:
        logger.info(
            "Telegram webhook slow_completed kind=%s update_id=%s elapsed_ms=%.1f",
            kind,
            update.update_id,
            elapsed_ms,
        )
    return {"ok": True}


@app.post(settings.MIDJOURNEY_WEBHOOK_PATH)
async def midjourney_webhook(request: Request, secret: str | None = None) -> dict:
    _verify_midjourney_webhook_secret(secret)

    payload = await request.json()
    task_result = MJTaskResult.from_dict(payload)
    if not task_result.task_id:
        callback_anomaly(logger, "comet", "missing_midjourney_task_id")
        return {"ok": True}

    if not task_result.is_done:
        logger.info(
            "Midjourney webhook ignoring non-terminal status task=%s status=%s",
            safe_identifier(task_result.task_id),
            safe_identifier(task_result.status),
        )
        return {"ok": True}

    async with AsyncSessionLocal() as session:
        gen = await repo.get_generation_by_task_id(session, task_result.task_id)
        if not gen:
            gen = await repo.get_generation_by_task_id(session, _web_task_lookup_id(task_result.task_id))
        if not gen:
            logger.warning("Midjourney webhook for unknown task_id=%s", safe_identifier(task_result.task_id))
            return {"ok": True}
        if gen.status.value in {"done", "failed"}:
            return {"ok": True}

        user = await repo.get_user_by_id(session, gen.user_id)
        if not user:
            logger.warning("Midjourney webhook user not found for generation=%s", gen.id)
            return {"ok": True}

        recipient = telegram_recipient_id(user)
        state_ctx = await _get_midjourney_context(recipient) if recipient is not None else None

        if not task_result.is_success:
            err = task_result.fail_reason or payload.get("description") or "Midjourney task failed"
            failed, refunded = await _mark_midjourney_failed(
                session, gen, user.tg_id, err, state_ctx=state_ctx
            )
            if not failed:
                logger.info("Midjourney failure callback ignored for final generation=%s", gen.id)
                return {"ok": True}
            if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                user_err = _sanitize_provider_error(None if generation_prompt_is_protected(gen) else err)
                await bot.send_message(
                    user.tg_id,
                    f"❌ Ошибка Midjourney: <code>{user_err[:500]}</code>"
                    + ("\n💋 возвращены." if refunded > 0 else "")
                    + provider_task_reference(task_result.task_id),
                    reply_markup=main_menu_kb(),
                )
            return {"ok": True}

        if gen.model in _MJ_IMAGE_MODELS:
            if not task_result.image_url:
                failed, refunded = await _mark_midjourney_failed(
                    session, gen, user.tg_id, "Midjourney callback success but no imageUrl", state_ctx=state_ctx
                )
                if not failed:
                    logger.info("Midjourney empty-image callback ignored for final generation=%s", gen.id)
                    return {"ok": True}
                if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                    await bot.send_message(
                        user.tg_id,
                        "❌ Midjourney вернул успех, но без изображения."
                        + (" 💋 возвращены." if refunded > 0 else "")
                        + provider_task_reference(task_result.task_id),
                        reply_markup=main_menu_kb(),
                    )
                return {"ok": True}

            await repo.finish_generation(session, gen.id, task_result.image_url)
            if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                await _finish_midjourney_image_generation(gen, user.tg_id, task_result, state_ctx=state_ctx)
            return {"ok": True}

        if gen.model == _MJ_DESCRIBE_MODEL:
            await repo.finish_generation(session, gen.id, task_result.task_id)
            if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                await _finish_midjourney_describe_generation(gen, user.tg_id, task_result, state_ctx=state_ctx)
            return {"ok": True}

        if gen.model == _MJ_VIDEO_MODEL:
            resolved_video_url = (
                task_result.video_url
                or (task_result.video_urls[0] if task_result.video_urls else "")
                or task_result.image_url
            )
            if not resolved_video_url:
                failed, refunded = await _mark_midjourney_failed(
                    session, gen, user.tg_id, "Midjourney callback success but no videoUrl", state_ctx=state_ctx
                )
                if not failed:
                    logger.info("Midjourney empty-video callback ignored for final generation=%s", gen.id)
                    return {"ok": True}
                if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                    await bot.send_message(
                        user.tg_id,
                        "❌ Midjourney вернул успех, но без видео."
                        + (" 💋 возвращены." if refunded > 0 else "")
                        + provider_task_reference(task_result.task_id),
                        reply_markup=main_menu_kb(),
                    )
                return {"ok": True}

            await repo.finish_generation(session, gen.id, resolved_video_url)
            if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                await _finish_midjourney_video_generation(gen, user.tg_id, task_result, state_ctx=state_ctx)
            return {"ok": True}

        logger.info("Midjourney webhook ignored unsupported model=%s task=%s", gen.model, safe_identifier(task_result.task_id))
        return {"ok": True}


# ── CryptoBot Webhook ─────────────────────────────────────────────────────────

@app.post("/webhook/cryptobot")
async def cryptobot_webhook(request: Request) -> dict:
    body_bytes = await request.body()
    check_hash = request.headers.get("crypto-pay-api-signature", "")

    if not verify_webhook_signature(settings.CRYPTOBOT_TOKEN, body_bytes, check_hash):
        raise HTTPException(status_code=403, detail="Invalid signature")

    data = await request.json()
    if data.get("update_type") != "invoice_paid":
        return {"ok": True}

    external_id = str(data["payload"]["invoice_id"])

    async with AsyncSessionLocal() as session:
        confirmed = await repo.confirm_transaction_and_add_credits(
            session,
            external_id,
            note="Payment confirmed via cryptobot",
        )
        if confirmed:
            tx, new_balance = confirmed
            user = await repo.get_user_by_id(session, tx.user_id)
            if user:
                await _accrue_referral_commissions(session, user, tx, bot)
                if bot and telegram_recipient_id(user) is not None:
                    try:
                        await bot.send_message(
                            user.tg_id,
                            f"✅ Оплата криптой подтверждена!\n"
                            f"Зачислено: <b>+{tx.credits} 💋</b>\n"
                            f"Баланс: <b>{new_balance} 💋</b>",
                            reply_markup=back_to_menu_kb(),
                        )
                    except Exception as e:
                        logger.warning('Failed to notify user %s: %s', user.tg_id, type(e).__name__)

    return {"ok": True}


@app.post("/webhook/tbank")
async def tbank_webhook(request: Request) -> PlainTextResponse:
    try:
        data = await request.json()
    except Exception as exc:
        logger.warning('Invalid T-Bank webhook JSON: %s', type(exc).__name__)
        return PlainTextResponse("OK")

    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Invalid T-Bank notification shape")
    if not verify_notification_token(data, settings.TBANK_PASSWORD):
        logger.warning(
            "Invalid T-Bank webhook token: payment_id=%s status=%s order_id=%s",
            safe_identifier(data.get("PaymentId")),
            safe_identifier(data.get("Status")),
            safe_identifier(data.get("OrderId")),
        )
        return PlainTextResponse("OK")

    if data.get("Success") is not True:
        logger.info(
            "T-Bank webhook non-success acknowledged: payment_id=%s status=%s order_id=%s",
            safe_identifier(data.get("PaymentId")),
            safe_identifier(data.get("Status")),
            safe_identifier(data.get("OrderId")),
        )
        return PlainTextResponse("OK")

    status = str(data.get("Status", "")).upper()
    external_id = str(data.get("PaymentId", "")).strip()
    if not external_id:
        callback_anomaly(logger, "tbank", "missing_payment_id")
        return PlainTextResponse("OK")

    async with AsyncSessionLocal() as session:
        if status == "CONFIRMED":
            confirmed = await repo.confirm_transaction_and_add_credits(
                session,
                external_id,
                note="Payment confirmed via tbank",
            )
            if confirmed:
                tx, new_balance = confirmed
                user = await repo.get_user_by_id(session, tx.user_id)
                if user:
                    await _accrue_referral_commissions(session, user, tx, bot)
                    if bot and telegram_recipient_id(user) is not None:
                        try:
                            await bot.send_message(
                                user.tg_id,
                                f"✅ Оплата через T-Банк подтверждена!\n"
                                f"Зачислено: <b>+{tx.credits} 💋</b>\n"
                                f"Баланс: <b>{new_balance} 💋</b>",
                                reply_markup=back_to_menu_kb(),
                            )
                        except Exception as e:
                            logger.warning('Failed to notify user %s: %s', user.tg_id, type(e).__name__)
        elif status in {"CANCELED", "CANCELLED", "REJECTED", "DEADLINE_EXPIRED", "AUTH_FAIL", "REVERSED"}:
            await repo.set_transaction_status(session, external_id, TransactionStatus.failed)
        elif status == "PARTIAL_REVERSED":
            # Authorization hold reversal is not a refund of captured funds.
            logger.info("T-Bank partial hold reversal acknowledged")
        elif status in {"REFUNDED", "PARTIAL_REFUNDED"}:
            from payments.refund_settlement import settle_tbank_refund

            await settle_tbank_refund(session, external_id, status, data.get("Amount"))
        else:
            logger.info("Unhandled T-Bank status acknowledged: payment_id=%s status=%s", safe_identifier(external_id), safe_identifier(status))

    return PlainTextResponse("OK")


@app.get("/pay/lava/{invoice_id}")
async def lava_pay_redirect(invoice_id: str) -> RedirectResponse:
    pay_url = lava_cached_payment_url(invoice_id)
    if not pay_url:
        try:
            data = await lava_get_invoice(invoice_id)
            pay_url = lava_extract_payment_url(data).strip()
        except Exception as exc:
            logger.error("Lava redirect lookup failed for %s: %s", invoice_id, exc)
            raise HTTPException(status_code=502, detail="Payment service error")
    if not pay_url:
        raise HTTPException(status_code=404, detail="Payment link not found")
    return RedirectResponse(pay_url, status_code=307)


# ── KIE.AI Webhook ────────────────────────────────────────────────────────────

@app.post(settings.LAVA_WEBHOOK_PATH)
async def lava_webhook(request: Request) -> PlainTextResponse:
    try:
        data = await request.json()
    except Exception as exc:
        logger.warning('Invalid Lava webhook JSON: %s', type(exc).__name__)
        return PlainTextResponse("OK")

    if not lava_is_success_webhook(data):
        return PlainTextResponse("OK")

    external_id = lava_webhook_contract_id(data)
    if not external_id:
        callback_anomaly(logger, "lava", "missing_invoice_id")
        return PlainTextResponse("OK")

    async with AsyncSessionLocal() as session:
        tx = await repo.get_transaction_by_external_id(session, external_id)
        if not tx:
            logger.warning("Lava webhook for unknown invoice id: %s", safe_identifier(external_id))
            return PlainTextResponse("OK")
        if tx.provider != PaymentProvider.lava:
            logger.warning("Lava webhook invoice id belongs to another provider: %s", safe_identifier(external_id))
            return PlainTextResponse("OK")
        if tx.status != TransactionStatus.pending:
            return PlainTextResponse("OK")

        try:
            # Lava expects a 2xx webhook acknowledgement within 10 seconds.
            # Bound the authoritative read so slow provider I/O triggers a
            # retryable 503 instead of exceeding the delivery deadline.
            invoice = await asyncio.wait_for(lava_get_invoice(external_id), timeout=7.0)
        except Exception as exc:
            logger.error('Lava invoice verification failed for %s: %s', safe_identifier(external_id), type(exc).__name__)
            # The provider lookup is authoritative. A transient read error must
            # not acknowledge the paid webhook or it may never be redelivered.
            return PlainTextResponse("Invoice verification unavailable", status_code=503, headers={"Retry-After": "30"})

        verified_invoice_id = lava_extract_invoice_id(invoice)
        if not verified_invoice_id:
            callback_anomaly(logger, "lava", "verification_missing_invoice_id")
            return PlainTextResponse("Invoice verification incomplete", status_code=503, headers={"Retry-After": "30"})
        if not hmac.compare_digest(str(verified_invoice_id), str(external_id)):
            logger.warning("Lava invoice id mismatch webhook=%s verified=%s", safe_identifier(external_id), safe_identifier(verified_invoice_id))
            return PlainTextResponse("OK")
        if not lava_is_paid_invoice(invoice):
            logger.warning("Lava webhook claimed paid but invoice is not paid: %s", safe_identifier(external_id))
            # The provider may be eventually consistent immediately after a paid
            # notification. Ask for redelivery rather than permanently losing it.
            return PlainTextResponse("Invoice not yet verified paid", status_code=503, headers={"Retry-After": "30"})
        currency = lava_extract_currency(invoice)
        if not currency:
            callback_anomaly(logger, "lava", "verification_missing_currency")
            return PlainTextResponse("Invoice verification incomplete", status_code=503, headers={"Retry-After": "30"})
        if currency != "RUB":
            logger.warning("Lava invoice currency mismatch invoice=%s currency=%s", safe_identifier(external_id), safe_identifier(currency))
            return PlainTextResponse("OK")
        amount_minor = lava_extract_amount_minor(invoice)
        expected_minor = lava_exact_rub_minor(tx.amount_rub)
        if amount_minor is None or expected_minor is None:
            # Do not round fractional kopeks, accept non-finite numbers, or
            # grant credits when the local snapshot is not representable.
            callback_anomaly(logger, "lava", "verification_invalid_amount_precision")
            return PlainTextResponse("Invoice verification incomplete", status_code=503, headers={"Retry-After": "30"})
        if amount_minor != expected_minor:
            logger.warning(
                "Lava invoice amount mismatch invoice=%s",
                safe_identifier(external_id),
            )
            return PlainTextResponse("OK")

        confirmed = await repo.confirm_transaction_and_add_credits(
            session,
            external_id,
            note="Payment confirmed via lava",
        )
        if confirmed:
            tx, new_balance = confirmed
            user = await repo.get_user_by_id(session, tx.user_id)
            if user:
                await _accrue_referral_commissions(session, user, tx, bot)
                if bot and telegram_recipient_id(user) is not None:
                    try:
                        await bot.send_message(
                            user.tg_id,
                            f"✅ Оплата через Lava подтверждена!\n"
                            f"Зачислено: <b>+{tx.credits} 💋</b>\n"
                            f"Баланс: <b>{new_balance} 💋</b>",
                            reply_markup=back_to_menu_kb(),
                        )
                    except Exception as e:
                        logger.warning('Failed to notify user %s: %s', user.tg_id, type(e).__name__)

    return PlainTextResponse("OK")


@app.post(settings.TRIBUTE_WEBHOOK_PATH)
async def tribute_webhook(request: Request) -> dict:
    body = await request.body()
    signature = request.headers.get("trbt-signature", "")
    if not settings.TRIBUTE_API_KEY:
        raise HTTPException(status_code=503, detail="Tribute is not configured")
    if not tribute_verify_webhook_signature(settings.TRIBUTE_API_KEY, body, signature):
        raise HTTPException(status_code=401, detail="Invalid Tribute signature")

    try:
        data = json.loads(body)
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid Tribute webhook JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Invalid Tribute webhook payload")

    event_name = str(data.get("name") or "").strip().lower()
    supported_events = {
        "new_digital_product",
        "digital_product_refunded",
        "shop_order",
        "shop_order_payment_failed",
        "shop_order_refunded",
    }
    if event_name not in supported_events:
        return {"status": "ok"}

    # Current APIX Tribute checkout uses fixed Digital Products. A signed
    # product_id selects the plan, while purchase_id is the idempotency key.
    if event_name in {"new_digital_product", "digital_product_refunded"}:
        product_id = tribute_webhook_product_id(data)
        purchase_id = tribute_webhook_purchase_id(data)
        if product_id is None or purchase_id is None:
            raise HTTPException(status_code=400, detail="Tribute digital product webhook missing product/purchase id")

        external_id = tribute_digital_purchase_external_id(purchase_id)
        async with AsyncSessionLocal() as session:
            if event_name == "digital_product_refunded":
                from payments.refund_settlement import settle_tribute_refund

                await settle_tribute_refund(
                    session, external_id, amount_minor=tribute_webhook_amount_minor(data),
                    currency=tribute_webhook_currency(data), digital=True,
                )
                return {"status": "ok"}

            product = await tribute_digital_product_for_id(session, product_id)
            if product is None:
                logger.warning("Unmapped Tribute receipt product_id=%s", product_id)
                raise HTTPException(status_code=503, detail="Tribute product requires reconciliation")
            telegram_user_id = tribute_webhook_telegram_user_id(data)
            if telegram_user_id is None:
                # Without Telegram ID there is no safe APIX account to credit.
                # Return 503 so Tribute retries rather than silently losing a paid purchase.
                raise HTTPException(status_code=503, detail="Tribute purchase has no Telegram user id")

            plan = await repo.get_price_plan_by_key(session, product.plan_key)
            if not plan:
                logger.error("Mapped Tribute plan is unavailable product=%s plan=%s", safe_identifier(product_id), product.plan_key)
                raise HTTPException(status_code=503, detail="Mapped APIX plan is unavailable")

            currency = tribute_webhook_currency(data)
            amount_minor = tribute_webhook_amount_minor(data)
            if currency != product.currency or amount_minor != product.amount_minor:
                logger.error(
                    "Tribute digital product payment mismatch product=%s expected=%s/%s actual=%s/%s",
                    safe_identifier(product_id),
                    product.currency,
                    product.amount_minor,
                    safe_identifier(currency),
                    amount_minor,
                )
                raise HTTPException(status_code=503, detail="Tribute product payment mismatch")

            user = await repo.get_user_by_tg_id(session, telegram_user_id)
            if user is None:
                try:
                    user = await repo.create_user(
                        session, tg_id=telegram_user_id,
                        username=tribute_webhook_telegram_username(data), full_name=None,
                        welcome_credits=settings.WELCOME_BONUS_CREDITS,
                    )
                except IntegrityError:
                    await session.rollback()
                    user = await repo.get_user_by_tg_id(session, telegram_user_id)
                    if user is None:
                        raise
            payer_id = user.id

            tx = await repo.get_transaction_by_external_id(session, external_id)
            if tx is None:
                try:
                    tx = await repo.create_transaction(
                        session,
                        user_id=payer_id,
                        amount_rub=float(product.amount_rub),
                        credits=float(product.credits),
                        provider=PaymentProvider.tribute,
                        external_id=external_id,
                        provider_amount_minor=product.amount_minor,
                        provider_currency=product.currency,
                    )
                except IntegrityError:
                    await session.rollback()
                    tx = await repo.get_transaction_by_external_id(session, external_id)
                    if tx is None:
                        raise
                    user = await repo.get_user_by_id(session, payer_id)
                    if user is None:
                        raise HTTPException(status_code=503, detail="Tribute payer reconciliation required")

            if tx.provider != PaymentProvider.tribute or tx.user_id != payer_id:
                logger.error("Tribute digital purchase collision external_id=%s", safe_identifier(external_id))
                raise HTTPException(status_code=503, detail="Tribute purchase collision")
            if tx.status != TransactionStatus.pending:
                return {"status": "ok"}

            confirmed = await repo.confirm_transaction_and_add_credits(
                session,
                external_id,
                note="Payment confirmed via tribute digital product",
            )
            if confirmed:
                paid_tx, new_balance = confirmed
                await _accrue_referral_commissions(session, user, paid_tx, bot)
                if bot and telegram_recipient_id(user) is not None:
                    try:
                        await bot.send_message(
                            user.tg_id,
                            f"✅ Оплата в USD подтверждена!\n"
                            f"Зачислено: <b>+{paid_tx.credits} 💋</b>\n"
                            f"Баланс: <b>{new_balance} 💋</b>",
                            reply_markup=back_to_menu_kb(),
                        )
                    except Exception as exc:
                        logger.warning('Failed to notify Tribute payer %s: %s', user.tg_id, type(exc).__name__)
            return {"status": "ok"}

    # Backward compatibility for Shop API orders created before migration to
    # fixed Digital Product links.
    external_id = tribute_webhook_order_uuid(data)
    if not external_id:
        raise HTTPException(status_code=400, detail="Tribute webhook missing order uuid")

    async with AsyncSessionLocal() as session:
        if event_name == "shop_order_refunded":
            from payments.refund_settlement import settle_tribute_refund

            await settle_tribute_refund(
                session, external_id, amount_minor=tribute_webhook_amount_minor(data),
                currency=tribute_webhook_currency(data), digital=False,
            )
            return {"status": "ok"}
        tx = await repo.get_transaction_by_external_id(session, external_id)
        if not tx:
            logger.warning("Tribute webhook for unknown order uuid: %s", safe_identifier(external_id))
            return {"status": "ok"}
        if tx.provider != PaymentProvider.tribute:
            logger.warning("Tribute order uuid belongs to another provider: %s", safe_identifier(external_id))
            return {"status": "ok"}

        if event_name == "shop_order":
            if tx.status != TransactionStatus.pending:
                return {"status": "ok"}
            if tribute_webhook_status(data) != "paid":
                logger.warning("Tribute shop_order without paid status: %s", safe_identifier(external_id))
                return {"status": "ok"}
            currency = tribute_webhook_currency(data)
            if currency != "rub":
                logger.warning("Tribute currency mismatch order=%s currency=%s", safe_identifier(external_id), safe_identifier(currency))
                return {"status": "ok"}
            amount_rub = tribute_webhook_amount_rub(data)
            if amount_rub is None or round(amount_rub, 2) != round(float(tx.amount_rub), 2):
                logger.warning(
                    "Tribute amount mismatch order=%s expected=%s actual=%s",
                    safe_identifier(external_id),
                    tx.amount_rub,
                    amount_rub,
                )
                return {"status": "ok"}

            try:
                verified_status = await tribute_get_order_status(external_id)
            except Exception as exc:
                logger.error('Tribute order verification failed order=%s: %s', safe_identifier(external_id), type(exc).__name__)
                raise HTTPException(status_code=503, detail="Tribute verification unavailable") from exc
            if verified_status != "paid":
                logger.warning("Tribute order not paid server-side order=%s status=%s", safe_identifier(external_id), safe_identifier(verified_status))
                raise HTTPException(status_code=503, detail="Tribute order is not paid yet")

            confirmed = await repo.confirm_transaction_and_add_credits(
                session,
                external_id,
                note="Payment confirmed via tribute",
            )
            if confirmed:
                paid_tx, new_balance = confirmed
                user = await repo.get_user_by_id(session, paid_tx.user_id)
                if user:
                    await _accrue_referral_commissions(session, user, paid_tx, bot)
                    if bot and telegram_recipient_id(user) is not None:
                        try:
                            await bot.send_message(
                                user.tg_id,
                                f"✅ Оплата в USD подтверждена!\n"
                                f"Зачислено: <b>+{paid_tx.credits} 💋</b>\n"
                                f"Баланс: <b>{new_balance} 💋</b>",
                                reply_markup=back_to_menu_kb(),
                            )
                        except Exception as exc:
                            logger.warning('Failed to notify Tribute payer %s: %s', user.tg_id, type(exc).__name__)
            return {"status": "ok"}

        if event_name == "shop_order_payment_failed":
            if tx.status == TransactionStatus.pending:
                await repo.set_transaction_status(session, external_id, TransactionStatus.failed)
            return {"status": "ok"}



    return {"status": "ok"}


async def _recover_nexus_submission(session, request_id: str, task_id: str):
    """Bind a verified signed callback, never replay a possibly paid POST.

    Nexus caches for 24h but does not serialize concurrent requests and does not
    cache 5xx. Even a same-key retry can duplicate remote work after a timeout.
    The immutable submission marker is the compare-and-swap recovery authority.
    """
    from db.repeat_lookup import parse_input_params

    marker = nexus_image_adapter.encode_submission_id(request_id)
    gen = await repo.get_generation_by_task_id(session, marker)
    if not gen:
        marker = _web_task_lookup_id(marker)
        gen = await repo.get_generation_by_task_id(session, marker)
    if not gen:
        return None
    snapshot = parse_input_params(getattr(gen, "input_params", None)).get("nexus_submission", {})
    if (gen.model not in {"nano-banana-2.1", "nano-banana-2", "nano-banana-pro", "nano-banana-pro-vip", "gpt-image-2-vip", "gpt-image-2-text-to-image", "gpt-image-2-image-to-image", "gpt-image-2.5-sunburst"} or gen.gen_type != GenerationType.image
            or snapshot.get("request_id") != request_id or not snapshot.get("has_webhook")):
        raise HTTPException(status_code=409, detail="Nexus submission correlation mismatch")
    if not nexus_image_adapter.submission_scope_matches(gen.input_params):
        raise HTTPException(status_code=503, detail="Nexus credential scope requires manual reconciliation")
    if gen.status == GenerationStatus.failed:
        # The signed callback can still account for supplier work after the
        # customer received an immediate 5xx refund.
        return gen
    bound_task = _web_task_lookup_id(task_id) if is_web_task_id(marker) else task_id
    won = await repo.update_generation_task(
        session, gen.id, bound_task, expected_task_id=marker
    )
    if not won:
        return None
    return await repo.get_generation_by_id(session, gen.id)


def _late_kie_supplier_outcome(payload: dict) -> bool | None:
    """Do not treat an unknown provider callback as proof of no supplier cost."""
    if is_success(payload):
        return True
    if extract_status(payload) in {"fail", "failed", "error"}:
        return False
    return None


@app.post(settings.KIE_WEBHOOK_PATH)
async def kie_webhook(
    request: Request,
    secret: str | None = None,
    provider: str | None = None,
    comet_kind: str | None = None,
    nexus_request_id: str | None = None,
    nexus_signature: str | None = None,
    x_kie_webhook_secret: str | None = Header(default=None, alias="X-KIE-Webhook-Secret"),
    apix_generation_id: int | None = None,
    apix_generation_sig: str | None = None,
) -> dict:
    verified_nexus_correlation = False
    if provider == "nexus" and nexus_request_id:
        signing_key = settings.KIE_WEBHOOK_SECRET or settings.KIE_WEBHOOK_HMAC_KEY
        try:
            expected_signature = nexus_image_adapter.submission_signature(nexus_request_id, signing_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Nexus correlation") from exc
        if not signing_key or not hmac.compare_digest(expected_signature, nexus_signature or ""):
            raise HTTPException(status_code=403, detail="Invalid Nexus correlation signature")
        verified_nexus_correlation = True
    # The dedicated per-submission MAC authenticates only correlated Nexus
    # callbacks. Every other callback retains the outer shared-secret gate.
    if settings.KIE_WEBHOOK_SECRET or not verified_nexus_correlation:
        _verify_kie_webhook_secret(secret, x_kie_webhook_secret)
    if apix_generation_id is not None or apix_generation_sig is not None:
        if not verify_generation_signature(apix_generation_id, apix_generation_sig):
            raise HTTPException(status_code=403, detail="Invalid video generation correlation")

    payload = await request.json()
    task_id = extract_task_id(payload)
    if not task_id:
        callback_anomaly(logger, provider or "kie", "missing_task_id")
        return {"ok": True}

    lookup_task_id = task_id
    if provider == "nexus":
        try:
            payload = await nexus_image_adapter.get_nexus_task_payload(task_id)
        except Exception as exc:
            logger.warning('Nexus webhook canonical task fetch failed task_id=%s: %s', safe_identifier(task_id), type(exc).__name__)
            raise HTTPException(status_code=503, detail="Nexus task status temporarily unavailable") from exc
        if str(payload.get("task_id") or "") != task_id:
            raise HTTPException(status_code=503, detail="Nexus canonical task mismatch")
        lookup_task_id = nexus_image_adapter.prefix_nexus_task_id(task_id)
    elif provider == "comet" and comet_kind:
        lookup_task_id = comet_fallback.prefixed_task_id(comet_kind, task_id)

    async with AsyncSessionLocal() as session:
        gen = await repo.get_generation_by_task_id(session, lookup_task_id)
        if not gen and lookup_task_id != task_id:
            gen = await repo.get_generation_by_task_id(session, task_id)
        if not gen:
            gen = await repo.get_generation_by_task_id(session, _web_task_lookup_id(lookup_task_id))
        if not gen and lookup_task_id != task_id:
            gen = await repo.get_generation_by_task_id(session, _web_task_lookup_id(task_id))
        if not gen and provider == "nexus" and nexus_request_id:
            gen = await _recover_nexus_submission(session, nexus_request_id, lookup_task_id)
        if not gen and apix_generation_id is not None and apix_generation_sig:
            # The signed URL was minted before Kie's paid POST; it survives
            # lost submit replies, process crashes and callback race ordering.
            from core.seedream5_recovery import bind_kie_callback
            gen = await bind_kie_callback(session, apix_generation_id, task_id)
            if gen is None:
                gen = await repo.bind_kie_video_callback(session, apix_generation_id, task_id)
        if not gen:
            logger.warning("KIE webhook for unknown task_id=%s lookup_task_id=%s", safe_identifier(task_id), safe_identifier(lookup_task_id))
            return {"ok": True}

        if provider == "nexus" and nexus_request_id:
            from db.repeat_lookup import parse_input_params
            snapshot = parse_input_params(getattr(gen, "input_params", None)).get("nexus_submission", {})
            if snapshot.get("request_id") != nexus_request_id:
                raise HTTPException(status_code=409, detail="Nexus submission correlation mismatch")

        # Idempotency: final customer status/balance must never be changed.
        # Signed late Kie callbacks instead update the supplier liability
        # review marker for operator reconciliation.
        if gen.status.value in {"done", "failed"}:
            late_outcome = _late_kie_supplier_outcome(payload)
            if (gen.status.value == "failed" and provider == "nexus"
                    and nexus_request_id and late_outcome is not None
                    and gen.gen_type == GenerationType.image):
                recorded = await repo.record_late_image_provider_outcome(
                    session, gen.id, provider="nexus",
                    provider_task_id=lookup_task_id, succeeded=late_outcome,
                )
                if recorded:
                    logger.warning(
                        "Nexus late image outcome recorded after refund gen=%s state=%s",
                        gen.id, "done" if late_outcome else "failed",
                    )
            if (gen.status.value == "failed" and apix_generation_id == gen.id
                    and apix_generation_sig and late_outcome is not None):
                recorded = await repo.record_late_kie_video_callback(
                    session, gen.id, task_id, succeeded=late_outcome,
                )
                if recorded:
                    logger.warning(
                        "Kie late provider outcome recorded after refund gen=%s "
                        "state=%s customer_balance_unchanged=true",
                        gen.id, "done" if late_outcome else "failed",
                    )
            return {"ok": True}

        user = await repo.get_user_by_id(session, gen.user_id)
        if not user:
            logger.warning("KIE webhook user not found for generation=%s", gen.id)
            return {"ok": True}

        from api.kling4_contract import KLING4_MODELS
        from api.wan30_contract import WAN30_MODELS
        if gen.gen_type == GenerationType.video and gen.model in KLING4_MODELS:
            # KIE HMAC does not bind the body. Always read authoritative state.
            from api.kling4_status import canonical_kling4_status
            payload = await canonical_kling4_status(task_id, expected_model=gen.model)
            if is_processing(payload):
                return {"ok": True}
        from core.provider_routing import SEEDREAM_5_MODELS
        if gen.gen_type == GenerationType.image and gen.model in SEEDREAM_5_MODELS:
            from core.seedream5_recovery import canonical_kie_status
            payload = await canonical_kie_status(task_id)
            if is_processing(payload):
                return {"ok": True}
        strict_wan_video = gen.gen_type == GenerationType.video and gen.model in (WAN30_MODELS | KLING4_MODELS)
        strict_nexus_image = (
            provider == "nexus" and gen.gen_type == GenerationType.image
            and gen.model in {"nano-banana-2.1", "nano-banana-2", "nano-banana-pro", "nano-banana-pro-vip", "gpt-image-2-vip", "gpt-image-2-text-to-image", "gpt-image-2-image-to-image", "gpt-image-2.5-sunburst"}
        )
        if strict_nexus_image and not nexus_image_adapter.submission_scope_matches(getattr(gen, "input_params", None)):
            raise HTTPException(status_code=503, detail="Nexus credential scope requires manual reconciliation")
        if strict_nexus_image and payload.get("status") not in {"completed", "failed"}:
            return {"ok": True}

        if not is_success(payload):
            if is_processing(payload):
                logger.info("KIE webhook ignoring non-terminal task_id=%s status update", safe_identifier(task_id))
                return {"ok": True}
            err = extract_error(payload)
            user_err = known_generation_user_error(err) or _sanitize_provider_error(
                None if generation_prompt_is_protected(gen) else err,
            )
            failed, refunded = await repo.fail_generation_and_refund(
                session,
                gen.id,
                err,
                refund_note=f"kie_webhook:{user_err}"[:160],
                **({"video_notice_kind": "failed"} if gen.model in KLING4_MODELS and _should_notify_generation_in_bot(gen) else {}),
                **({"expected_task_id": gen.task_id} if strict_nexus_image else {}),
            )
            if not failed:
                logger.info("KIE failure callback ignored for final generation=%s", gen.id)
                return {"ok": True}
            if gen.model in KLING4_MODELS:
                from api.miniapp_routes import _deliver_pending_neironych_video_notice
                await _deliver_pending_neironych_video_notice(session, gen.id)
                return {"ok": True}
            if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                try:
                    if provider == "nexus" and gen.gen_type == GenerationType.image:
                        public_error = generation_public_error(gen, error_override=err) or "Ошибка генератора."
                        notice = "❌ <b>Изображение не создано.</b>\n\n" + escape(public_error[:500])
                        if refunded > 0:
                            amount = f"{refunded:g}".replace(".", ",")
                            notice += f"\n\n{amount} 💋 вернулись на баланс."
                        notice += f"\n\nЗадача #{gen.id}"
                    else:
                        notice = (
                            f"❌ Генерация не удалась.{_refund_notice_line(refunded)}\n\n"
                            f"<code>{escape(user_err[:500])}</code>"
                            + provider_task_reference(task_id)
                        )
                    await bot.send_message(
                        user.tg_id,
                        notice,
                        reply_markup=back_to_menu_kb(),
                    )
                except Exception as e:
                    logger.warning('Failed to notify KIE failure user=%s: %s', user.tg_id, type(e).__name__)
            return {"ok": True}

        urls = _extract_video_result_urls(payload) if gen.gen_type == GenerationType.video else extract_result_urls(payload)
        image_session = await session.get(ImageSession, gen.image_session_id) if gen.gen_type == GenerationType.image and gen.image_session_id else None
        if image_session is not None:
            reference_urls = _image_session_reference_urls(image_session)
            if reference_urls:
                filtered_urls = [url for url in urls if not _is_reference_echo_url(str(url or "").strip(), reference_urls)]
                if filtered_urls:
                    urls = filtered_urls

        if not urls:
            if strict_nexus_image or strict_wan_video:
                # KIE's success callback can arrive before its media is
                # readable. Leave the paid row live for canonical GET recovery.
                raise HTTPException(status_code=503, detail="Provider video result awaiting recovery")
            err = "Provider callback success but no result urls"
            user_err = "Результат готов, но ссылка на файл не пришла"
            failed, refunded = await repo.fail_generation_and_refund(
                session,
                gen.id,
                err,
                refund_note="kie_webhook:no_result_urls",
            )
            if not failed:
                logger.info("KIE empty-result callback ignored for final generation=%s", gen.id)
                return {"ok": True}
            if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                try:
                    await bot.send_message(
                        user.tg_id,
                        f"❌ {user_err}." + (" Кредиты возвращены." if refunded > 0 else "")
                        + provider_task_reference(task_id),
                        reply_markup=back_to_menu_kb(),
                    )
                except Exception as e:
                    logger.warning('Failed to notify empty KIE result user=%s: %s', user.tg_id, type(e).__name__)
            return {"ok": True}

        if gen.gen_type == GenerationType.video:
            urls = [url for url in urls if not _looks_like_image_asset(url)] or urls

        result_urls: list[str] = []
        for url in urls:
            try:
                if strict_nexus_image:
                    result_urls.append(await nexus_image_adapter.mirror_verified_nano_banana21_result(url))
                elif strict_wan_video:
                    from api.wan30_media import mirror_wan30_result
                    result_urls.append(await mirror_wan30_result(url))
                else:
                    result_urls.append(await mirror_url(url))
            except Exception as e:
                if strict_nexus_image or strict_wan_video:
                    logger.warning("Provider media verification deferred gen=%s error=%s", gen.id, type(e).__name__)
                    raise HTTPException(status_code=503, detail="Video media recovery pending") from e
                callback_anomaly(logger, "kie", "media_mirror_failed", task_id=task_id, error=e)
                result_urls.append(url)
        if image_session is not None:
            reference_urls = _image_session_reference_urls(image_session)
            if reference_urls:
                result_urls = [url for url in result_urls if not _is_reference_echo_url(url, reference_urls)]

        if not result_urls:
            if strict_nexus_image or strict_wan_video:
                raise HTTPException(status_code=503, detail="Provider video result awaiting recovery")
            err = "Provider returned reference image instead of generated result"
            user_err = "Генератор вернул референс вместо нового результата"
            failed, refunded = await repo.fail_generation_and_refund(
                session,
                gen.id,
                err,
                refund_note="kie_webhook:reference_echo",
            )
            if not failed:
                logger.info("KIE reference-echo callback ignored for final generation=%s", gen.id)
                return {"ok": True}
            if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
                try:
                    await bot.send_message(
                        user.tg_id,
                        f"❌ {user_err}." + (" Кредиты возвращены." if refunded > 0 else "")
                        + provider_task_reference(task_id),
                        reply_markup=back_to_menu_kb(),
                    )
                except Exception as e:
                    logger.warning('Failed to notify reference-echo user=%s: %s', user.tg_id, type(e).__name__)
            return {"ok": True}

        result_url = result_urls[0]

        wan_notice_intent = strict_wan_video and _should_notify_generation_in_bot(gen)
        wan_notify = wan_notice_intent and telegram_recipient_id(user) is not None
        finished = await repo.finish_generation(
            session, gen.id, result_url, result_urls=result_urls,
            **({"expected_task_id": gen.task_id} if strict_nexus_image or strict_wan_video else {}),
            **({"queue_neironych_video_notice": True} if wan_notice_intent else {}),
        )
        if not finished:
            return {"ok": True}

        if strict_wan_video:
            # Wan3 delivery uses the existing durable Telegram outbox instead
            # of best-effort sends inside the webhook. A process restart can
            # never erase an unsent notice after the done commit.
            if wan_notify:
                try:
                    from api.miniapp_routes import _deliver_pending_neironych_video_notice
                    await _deliver_pending_neironych_video_notice(session, finished.id)
                except Exception:
                    logger.warning('Wan3 Telegram notice deferred gen=%s', finished.id)
            return {"ok": True}

        if gen.image_session_id:
            await repo.update_image_session_last_result(
                session,
                gen.image_session_id,
                result_url,
                gen.id,
            )

        if bot and telegram_recipient_id(user) is not None and _should_notify_generation_in_bot(gen):
            try:
                from bot.keyboards.models import (
                    after_generation_kb,
                    image_session_kb,
                    public_prompt_text,
                )

                publish_actions_allowed = await _prompt_actions_allowed_for_generation(session, gen)
                prompt_actions_allowed = publish_actions_allowed and not _is_repeat_generation(gen)
                prompt_for_copy = public_prompt_text(gen.prompt) if prompt_actions_allowed else None
                prompt_menu_preview = _prompt_menu_preview_for_generation(gen, prompt_for_copy)
                caption = _kie_result_caption(gen)
                if gen.gen_type == GenerationType.image:
                    if len(result_urls) > 1:
                        caption += f"\n\n🖼️ <b>Вариантов:</b> {len(result_urls)}"
                    caption += (
                        "\n\n🎨 <b>Серия активна.</b>\n"
                        "Теперь просто отправляй новый текст или фото — настройки сохранятся."
                    )
                    deliveries = []
                    if len(result_urls) > 1:
                        group_delivery = await send_image_group_to_chat(
                            bot=bot,
                            chat_id=user.tg_id,
                            result_urls=result_urls,
                            generation_prefix=gen.id,
                            caption=caption,
                            log_prefix="main-image-group",
                        )
                        if group_delivery.delivered:
                            deliveries = [group_delivery]
                        else:
                            for idx, url in enumerate(result_urls):
                                is_first = idx == 0
                                img_caption = caption if is_first else None
                                delivery = await send_image_to_chat(
                                    bot=bot,
                                    chat_id=user.tg_id,
                                    result_url=url,
                                    generation_id=f"{gen.id}_{idx + 1}",
                                    caption=img_caption,
                                    log_prefix="main-image-result",
                                )
                                deliveries.append(delivery)
                                if not delivery.delivered:
                                    logger.warning("Failed to send image result user=%s gen=%s idx=%s", user.tg_id, gen.id, idx)
                    else:
                        delivery = await send_image_to_chat(
                            bot=bot,
                            chat_id=user.tg_id,
                            result_url=result_urls[0],
                            generation_id=f"{gen.id}_1",
                            caption=caption,
                            log_prefix="main-image-result",
                        )
                        deliveries = [delivery]
                        if not delivery.delivered:
                            logger.warning("Failed to send image result user=%s gen=%s", user.tg_id, gen.id)

                    preview_fallback_used = any(item.mode == "document" for item in deliveries)
                    preview_delivered = any(item.delivered for item in deliveries)
                    original_delivery_ok = True
                    should_send_originals = bool(result_urls)
                    if should_send_originals:
                        await bot.send_message(
                            chat_id=user.tg_id,
                            text=(
                                "📎 <b>Оригиналы ниже файлами</b> — можно скачать без сжатия."
                                if not preview_fallback_used
                                else "📎 <b>Telegram не принял часть превью как фото.</b> Ниже дублирую оригиналы файлами без потери качества."
                            ),
                        )
                        for idx, url in enumerate(result_urls):
                            sent = await send_original_document_to_chat(
                                bot=bot,
                                chat_id=user.tg_id,
                                result_url=url,
                                generation_id=f"{gen.id}_{idx + 1}",
                                caption=(f"Исходник {idx + 1}/{len(result_urls)}" if len(result_urls) > 1 else "Исходник")
                                + provider_task_reference(task_id),
                                log_prefix="main-source-document",
                            )
                            if not sent:
                                original_delivery_ok = False
                                logger.warning("Failed to send source document user=%s gen=%s idx=%s", user.tg_id, gen.id, idx)

                    if not preview_delivered or not original_delivery_ok:
                        links = "\n".join(result_urls)
                        await bot.send_message(
                            chat_id=user.tg_id,
                            text=(
                                "✅ <b>Результат готов.</b>\n\n"
                                "Telegram не принял часть файлов, поэтому оставляю прямую ссылку:\n"
                                f"{links}" + provider_task_reference(task_id)
                            ),
                        )

                    await bot.send_message(
                        chat_id=user.tg_id,
                        text=_prompt_menu_text(prompt_menu_preview),
                        reply_markup=image_session_kb(
                            gen.id,
                            prompt=prompt_menu_preview,
                            allow_publish=publish_actions_allowed,
                            allow_copy_prompt=prompt_actions_allowed,
                        ),
                    )
                else:
                    video_reply_markup = after_generation_kb(
                        gen.id,
                        "video",
                        prompt=prompt_menu_preview,
                        allow_publish=True,
                        allow_library=prompt_actions_allowed,
                        allow_copy_prompt=prompt_actions_allowed,
                    )
                    try:
                        await bot.send_message(
                            chat_id=user.tg_id,
                            text="✅ <b>Видео готово.</b> Отправляю ролик ниже." + provider_task_reference(task_id),
                            reply_markup=video_reply_markup,
                        )
                        logger.info("Video ready notification sent user=%s gen=%s", user.tg_id, gen.id)
                    except Exception as notify_err:
                        logger.warning('Video ready notification failed user=%s gen=%s err=%s', user.tg_id, gen.id, type(notify_err).__name__)
                    telegram_safe_video_bytes = 49 * 1024 * 1024
                    video_sent = False
                    video_too_large = False
                    tmp_video = None
                    try:
                        await bot.send_video(
                            chat_id=user.tg_id,
                            video=URLInputFile(result_url, filename="video.mp4"),
                            caption=caption,
                            reply_markup=video_reply_markup,
                        )
                        video_sent = True
                        logger.info("Video URL sent user=%s gen=%s", user.tg_id, gen.id)
                    except TelegramEntityTooLarge as video_url_err:
                        video_too_large = True
                        logger.warning('Video URL send too large user=%s gen=%s err=%s', user.tg_id, gen.id, type(video_url_err).__name__)
                    except Exception as video_url_err:
                        logger.warning('Video URL send failed user=%s gen=%s err=%s', user.tg_id, gen.id, type(video_url_err).__name__)
                        tmp_video = await _download_url_to_tempfile(result_url, suffix=".mp4")
                        if tmp_video:
                            try:
                                await bot.send_video(
                                    chat_id=user.tg_id,
                                    video=FSInputFile(tmp_video, filename=f"video_{gen.id}.mp4"),
                                    caption=caption,
                                    reply_markup=video_reply_markup,
                                )
                                video_sent = True
                                logger.info("Video file sent user=%s gen=%s", user.tg_id, gen.id)
                            except TelegramEntityTooLarge as video_file_err:
                                video_too_large = True
                                logger.warning('Video file send too large user=%s gen=%s err=%s', user.tg_id, gen.id, type(video_file_err).__name__)
                            except Exception as video_file_err:
                                logger.warning('Video file send failed user=%s gen=%s err=%s', user.tg_id, gen.id, type(video_file_err).__name__)
                    if not video_sent:
                        if tmp_video is None:
                            tmp_video = await _download_url_to_tempfile(result_url, suffix=".mp4")
                        tmp_video_size = None
                        if tmp_video:
                            try:
                                tmp_video_size = Path(tmp_video).stat().st_size
                            except Exception:
                                tmp_video_size = None
                        if video_too_large and tmp_video_size and tmp_video_size > telegram_safe_video_bytes:
                            logger.warning('Video exceeds safe Telegram upload limit user=%s gen=%s size_bytes=%s', user.tg_id, gen.id, tmp_video_size)
                        elif tmp_video:
                            try:
                                await bot.send_document(
                                    chat_id=user.tg_id,
                                    document=FSInputFile(tmp_video, filename=f"video_{gen.id}.mp4"),
                                    caption="📎 <b>Видео готово файлом</b>" + provider_task_reference(task_id),
                                    reply_markup=video_reply_markup,
                                )
                                video_sent = True
                                logger.info("Video document sent user=%s gen=%s", user.tg_id, gen.id)
                            except TelegramEntityTooLarge as video_doc_err:
                                video_too_large = True
                                logger.warning('Video document send too large user=%s gen=%s err=%s', user.tg_id, gen.id, type(video_doc_err).__name__)
                            except Exception as video_doc_err:
                                logger.warning('Video document fallback failed user=%s gen=%s err=%s', user.tg_id, gen.id, type(video_doc_err).__name__)
                        if not video_sent:
                            fallback_text = (
                                f"✅ <b>Видео готово</b>\n\n"
                                f"Если Telegram не принял ролик, вот прямая ссылка:\n{result_url}"
                            )
                            if video_too_large:
                                fallback_text = (
                                    f"✅ <b>Видео готово</b>\n\n"
                                    f"Ролик слишком большой для отправки ботом в Telegram.\n"
                                    f"Вот прямая ссылка на видео:\n{result_url}"
                                )
                            fallback_markup, has_download = video_download_markup(
                                video_reply_markup, gen.id, gen.user_id, result_url,
                            )
                            if has_download:
                                fallback_text = "✅ <b>Видео готово</b>\n\nНажмите «Скачать видео», чтобы сохранить оригинал."
                            await bot.send_message(
                                chat_id=user.tg_id,
                                text=fallback_text + provider_task_reference(task_id),
                                reply_markup=fallback_markup,
                                disable_web_page_preview=True,
                            )
                            logger.info("Video link fallback sent user=%s gen=%s", user.tg_id, gen.id)
                    if tmp_video:
                        try:
                            Path(tmp_video).unlink(missing_ok=True)
                        except Exception:
                            pass
            except Exception as e:
                logger.warning('Failed to send KIE result user=%s gen=%s: %s', user.tg_id, gen.id, type(e).__name__)

    return {"ok": True}


def _suno_voice_status_contains(status: str, markers: set[str]) -> bool:
    normalized = status.strip().lower()
    return any(marker in normalized for marker in markers)


@app.post("/webhook/kie/suno-voice")
async def kie_suno_voice_webhook(
    request: Request,
    secret: str | None = None,
    stage: str | None = None,
    x_kie_webhook_secret: str | None = Header(default=None, alias="X-KIE-Webhook-Secret"),
) -> dict:
    _verify_kie_webhook_secret(secret, x_kie_webhook_secret)

    try:
        payload = await request.json()
    except Exception:
        return {"ok": True}

    task_id = extract_suno_voice_task_id(payload) or extract_task_id(payload)
    if not task_id:
        callback_anomaly(logger, "kie", "missing_suno_voice_task_id", status=stage)
        return {"ok": True}

    provider_status = extract_suno_voice_status(payload)
    provider_voice_id = extract_suno_provider_voice_id(payload)
    validate_phrase = extract_suno_validate_phrase(payload)
    error_msg = extract_suno_voice_error(payload)

    async with AsyncSessionLocal() as session:
        voice = await repo.get_suno_voice_by_validate_task_id(session, task_id)
        is_validation_task = voice is not None
        if not voice:
            voice = await repo.get_suno_voice_by_voice_task_id(session, task_id)
        if not voice:
            logger.warning("KIE Suno voice webhook unknown task_id=%s stage=%s", safe_identifier(task_id), safe_identifier(stage))
            return {"ok": True}

        if _suno_voice_status_contains(provider_status, SUNO_VOICE_FAILED_STATUSES):
            await repo.update_suno_voice(
                session,
                voice.id,
                status=SUNO_VOICE_STATUS_FAILED,
                error_msg=error_msg or "Suno voice processing failed",
            )
            return {"ok": True}

        if is_validation_task:
            if validate_phrase or "wait_validating" in provider_status.lower():
                await repo.update_suno_voice(
                    session,
                    voice.id,
                    status=SUNO_VOICE_STATUS_AWAITING_VERIFICATION,
                    validate_phrase=validate_phrase or getattr(voice, "validate_phrase", None),
                    error_msg=None,
                )
            return {"ok": True}

        if provider_voice_id and provider_status.lower() == "success":
            await repo.update_suno_voice(
                session,
                voice.id,
                status=SUNO_VOICE_STATUS_READY,
                voice_id=provider_voice_id,
                error_msg=None,
            )

    return {"ok": True}


@app.post("/webhook/kie/music")
async def kie_music_webhook(
    request: Request,
    secret: str | None = None,
    x_kie_webhook_secret: str | None = Header(default=None, alias="X-KIE-Webhook-Secret"),
) -> dict:
    _verify_kie_webhook_secret(secret, x_kie_webhook_secret)

    try:
        payload = await request.json()
    except Exception:
        return {"ok": True}

    task_id = extract_task_id(payload)
    if not task_id:
        callback_anomaly(logger, "kie", "missing_music_task_id")
        return {"ok": True}

    from api.music_service import pop_miniapp_task

    data = payload.get("data") if isinstance(payload, dict) else {}
    if not isinstance(data, dict):
        data = {}

    status = (
        data.get("status")
        or payload.get("status")
        or data.get("state")
        or payload.get("state")
        or ""
    )

    msg = (
        data.get("errorMessage")
        or payload.get("errorMessage")
        or data.get("msg")
        or payload.get("msg")
        or ""
    )

    extracted_error = extract_error(payload) or ""
    extracted_error_for_flags = "" if extracted_error in {"KIE generation failed", "Generation failed"} else extracted_error
    normalized_msg = f"{msg} {extracted_error_for_flags}".strip().lower()

    # Suno/KIE can send an intermediate callback after lyrics/text are ready.
    # This is NOT a failed generation and task_id must NOT be popped here.
    if (
        status in {"PENDING", "TEXT_SUCCESS"}
        or "text generated successfully" in normalized_msg
        or "lyrics/text generation successful" in normalized_msg
    ):
        logger.info('KIE music still processing task_id=%s status=%s', safe_identifier(task_id), safe_identifier(status))
        return {"ok": True}

    audio_urls = extract_music_urls(payload)

    # If callback has no audio and does not look final-failed, keep waiting.
    # This prevents losing task_id on odd partial callbacks with empty status.
    failed_markers = (
        "failed",
        "sensitive",
        "error",
        "insufficient",
        "unauthorized",
        "invalid",
        "don't reference specific artists",
        "do not reference specific artists",
        "contains artist name",
    )
    looks_failed = (
        status in {"CREATE_TASK_FAILED", "GENERATE_AUDIO_FAILED", "CALLBACK_EXCEPTION", "SENSITIVE_WORD_ERROR"}
        or any(x in normalized_msg for x in failed_markers)
    )
    explicit_success = str(status).upper() in {"SUCCESS", "COMPLETE", "COMPLETED", "DONE"}

    if not audio_urls and not looks_failed and not explicit_success and not is_success(payload):
        if "all generated successfully" in normalized_msg:
            callback_anomaly(logger, "kie", "missing_final_audio", task_id=task_id)
        else:
            logger.info('KIE music non-final callback task_id=%s status=%s', safe_identifier(task_id), safe_identifier(status))
        return {"ok": True}

    db_gen = None
    db_user = None
    async with AsyncSessionLocal() as session:
        db_gen = await repo.get_generation_by_task_id(session, task_id)
        if not db_gen:
            db_gen = await repo.get_generation_by_task_id(session, _web_task_lookup_id(task_id))
        if db_gen:
            if db_gen.status.value in {"done", "failed"}:
                pop_task(task_id)
                pop_miniapp_task(task_id)
                return {"ok": True}
            db_user = await repo.get_user_by_id(session, db_gen.user_id)

    # Pop only on final success or final failure.
    tg_id = positive_telegram_id(pop_task(task_id))
    miniapp_gen_id = pop_miniapp_task(task_id)
    is_web_generation = is_web_task_id(getattr(db_gen, "task_id", None))
    if db_gen is not None:
        tg_id = None if is_web_generation else telegram_recipient_id(db_user)

    generation_id = db_gen.id if db_gen else miniapp_gen_id

    if not tg_id and not generation_id:
        logger.warning("KIE music webhook: unknown task_id=%s status=%s", safe_identifier(task_id), safe_identifier(status))
        return {"ok": True}

    if looks_failed or (not audio_urls and not explicit_success and not is_success(payload)):
        err = extracted_error or msg or f"Music generation failed: {status}"
        user_err = _sanitize_provider_error(err, fallback="Ошибка при генерации музыки")
        logger.warning('KIE music failed task_id=%s status=%s', safe_identifier(task_id), safe_identifier(status))
        refunded = 0.0
        if generation_id:
            async with AsyncSessionLocal() as session:
                gen = await repo.get_generation_by_id(session, generation_id)
                if gen:
                    _, refunded = await repo.fail_generation_and_refund(
                        session,
                        gen.id,
                        err,
                        refund_note="kie_music_webhook",
                    )
        if tg_id and bot:
            try:
                await bot.send_message(
                    tg_id,
                    f"❌ Ошибка генерации музыки:\n{user_err}" + _refund_notice_line(refunded)
                    + provider_task_reference(task_id),
                    reply_markup=back_to_menu_kb(),
                )
            except Exception as e:
                logger.warning('Failed to notify music failure tg_id=%s: %s', tg_id, type(e).__name__)
        return {"ok": True}

    if not audio_urls:
        callback_anomaly(logger, "kie", "missing_audio", task_id=task_id, status=status)
        if tg_id and int(tg_id) > 0 and bot:
            try:
                await bot.send_message(
                    tg_id, "❌ Музыка готова, но ссылка не найдена." + provider_task_reference(task_id),
                    reply_markup=back_to_menu_kb(),
                )
            except Exception:
                pass
        return {"ok": True}

    if generation_id:
        async with AsyncSessionLocal() as session:
            await repo.finish_generation(session, generation_id, audio_urls[0])

    if tg_id and int(tg_id) > 0 and bot:
        try:
            for url in audio_urls:
                await bot.send_audio(
                    chat_id=tg_id,
                    audio=URLInputFile(url, filename="track.mp3"),
                    caption="🎵 <b>Трек готов!</b>" + provider_task_reference(task_id),
                    reply_markup=back_to_menu_kb(),
                )
        except Exception as e:
            logger.warning('Failed to send music result tg_id=%s: %s', tg_id, type(e).__name__)
            try:
                links = "\n".join(audio_urls)
                await bot.send_message(
                    tg_id,
                    f"🎵 <b>Трек готов</b>\n\nTelegram не принял аудио напрямую. Вот ссылка на результат:\n{links}"
                    + provider_task_reference(task_id),
                    reply_markup=back_to_menu_kb(),
                )
                logger.info("Music link fallback sent tg_id=%s task_id=%s", tg_id, safe_identifier(task_id))
            except Exception as fallback_err:
                logger.warning('Failed to send music link fallback tg_id=%s: %s', tg_id, type(fallback_err).__name__)

    return {"ok": True}


@app.get("/health", operation_id="public_health_get")
@app.head("/health", operation_id="public_health_head")
async def health() -> dict:
    return {"status": "ok", "service": "apix"}


LANDING_DIR = Path("landing")
LANDING_PAGE_ALIASES = {
    "/account": "account.html",
    "/login": "account.html",
    "/studio": "studio.html",
    "/gallery": "gallery.html",
    "/models": "models.html",
    "/contact": "contact.html",
    "/features": "features.html",
    "/guide": "guide.html",
}
if LANDING_DIR.exists():
    for route_path, file_name in LANDING_PAGE_ALIASES.items():
        async def _landing_alias(file_name=file_name):
            return FileResponse(LANDING_DIR / file_name)
        app.add_api_route(route_path, _landing_alias, methods=["GET", "HEAD"], include_in_schema=False)
    app.mount("/", StaticFiles(directory=str(LANDING_DIR), html=True), name="landing")
else:
    @app.get("/", response_class=PlainTextResponse)
    async def landing_not_built() -> str:
        return "Landing is not built."


# Schema metadata only; runtime custom authentication remains unchanged.
from api.openapi_security import install_openapi_security  # noqa: E402

install_openapi_security(app)
