"""Mini-app REST API — generation endpoints for the Telegram WebApp frontend."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import math
import re
import socket
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse

import httpx
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import LabeledPrice, URLInputFile
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Date, String, cast, desc, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api import (
    image_service,
    kieai_client,
    midjourney_service,
    neironych_gpt_image,
    neironych_image_adapter,
    neironych_nano2,
    neironych_nano3,
    neironych_nano_pro_runtime,
    nexus_image_adapter,
    seedance25_adapter,
    suno_full_service,
    video_service,
)
from api.assistant_service import generate_assistant_reply, generate_prompt_moderation_decision
from api.feed_reference_requirements import (
    reader_photo_shortfall_message,
    required_feed_reader_photos,
)
from api.happywan_checkout import HappyWanInput
from api.image_errors import (
    ImagePromptTooLong,
    ImageReferenceUnavailable,
    image_generation_user_error,
)
from api.image_http_failure import is_http_5xx, settle_image_http_5xx
from api.image_prompt_limits import validate_image_prompt
from api.image_service import ImageModel, normalize_quality_for_aspect_ratio
from api.kie_webhook import extract_error, extract_status
from api.kieai_client import KieSubmissionOutcomeUnknown
from api.kling4_contract import KLING4_MODELS, Kling4Input
from api.midjourney_service import MJDimensions, MJVideoMotion
from api.miniapp_auth import create_web_auth_token, get_miniapp_user, verify_telegram_login_data
from api.music_service import (
    SUNO_VOICE_FAILED_STATUSES,
    SUNO_VOICE_STATUS_AWAITING_VERIFICATION,
    SUNO_VOICE_STATUS_FAILED,
    SUNO_VOICE_STATUS_GENERATING,
    SUNO_VOICE_STATUS_READY,
    SUNO_VOICE_STATUS_VALIDATING,
    build_music_generation_payload,
    check_suno_voice_available,
    create_suno_voice_generation_task,
    create_suno_voice_validation_task,
    extract_music_urls,
    extract_suno_provider_voice_id,
    extract_suno_validate_phrase,
    extract_suno_voice_error,
    extract_suno_voice_status,
    get_suno_voice_record_info,
    get_suno_voice_validation_info,
    is_supported_suno_voice_audio,
    normalize_music_model,
    upload_suno_voice_audio,
)
from api.neironych_missing_media_telemetry import should_log_missing_media
from api.neironych_seedance import NeironychPreSubmitFailure, NeironychSubmissionUnknown
from api.photo_prompt_service import generate_prompt_from_photo
from api.public_files import (
    delete_public_file,
    preview_public_image_url,
    public_url_is_available,
    save_public_file,
)
from api.result_video_download import video_download_markup
from api.seedance25_adapter import MODEL_KEY as SEEDANCE25_MODEL_KEY
from api.seedance25_audio import PRIVATE_AUDIO_REPEAT_ERROR, validate_audio_references
from api.video_prompt_limits import validate_video_prompt, video_prompt_max_chars
from api.video_prompt_service import (
    VIDEO_PROMPT_MODEL_KEY,
    generate_prompt_from_video_url,
    is_supported_video_prompt_video,
)
from api.video_reference_billing import VideoSeconds, measured_video_seconds
from api.video_runtime_fixes import seedance25_edit_billing_duration
from api.video_service import VideoModel
from api.wan30_contract import WAN30_MODELS
from api.wan30_feed_recipe import recipe_options, restore_feed_recipe
from bot.keyboards.models import (
    _IMAGE_MODEL_ORDER,
    _VIDEO_MODEL_ORDER,
    IMAGE_CAPS,
    VIDEO_CAPS,
    after_generation_kb,
    image_session_kb,
)
from bot.utils.deep_links import build_start_payload
from bot.utils.feed_media import (
    canonical_feed_source_reference,
    feed_identity_references,
    is_feed_source_alias,
    validated_feed_source_reference,
)
from bot.utils.generation_reference import provider_task_reference
from bot.utils.telegram_images import (
    send_image_group_to_chat,
    send_image_to_chat,
    send_original_document_to_chat,
)
from core.config import TELEGRAM_STARS_CHECKOUT_ENABLED, settings
from core.feed_recipe_identity_policy import get_feed_recipe_identity_instruction
from core.feed_remix_prompt import (
    FEED_REMIX_CONTEXT_KEY,
    FeedRemixUnavailable,
    apply_feed_video_personalization,
    build_feed_image_prompt,
    build_feed_image_recipe_prompt,
    build_owned_feed_image_prompt,
    feed_image_original_recipe_allowed,
    feed_image_recipe_context,
    feed_image_recipe_source_parameters,
    feed_image_remix_context,
    feed_remix_context,
    feed_video_edit_prompt,
    generation_public_error,
    order_feed_image_references,
    original_feed_video_inputs,
    original_feed_video_references,
    owned_generation_prompt_is_visible,
    photo_one_identity_instruction,
    resolve_feed_image_recipe_origin,
    supports_feed_source_media,
)
from core.feed_remix_prompt import build_feed_remix_prompt as _build_feed_remix_prompt
from core.gemini_omni import (
    GEMINI_OMNI_MAX_AUDIO_IDS,
    GEMINI_OMNI_MAX_CHARACTER_IDS,
    GEMINI_OMNI_VIDEO_MODEL,
    normalize_gemini_omni_ids,
    normalize_gemini_omni_resolution,
    normalize_gemini_omni_seed,
    validate_gemini_omni_media_slots,
)
from core.image_recovery_policy import get_image_recovery_policy
from core.kie_seedance_callback import callback_url_for_generation
from core.kling4_access import require_kling4_access, visible_model_costs
from core.model_pricing import split_pricing_variant_key
from core.neironych_nano3_contract import MULTI_IMAGE_MODELS
from core.neironych_video_poll_gate import (
    NeironychVideoPollLeaseLost,
    neironych_video_poll_guard,
    protect_neironych_video_poll_settlement,
)
from core.provider_routing import (
    GPT_IMAGE_MODELS,
    NANO_PRO_MODELS,
    SEEDREAM_5_MODELS,
    get_gpt2_route,
    get_gpt25_route,
    get_nano2_route,
    get_nano21_route,
    get_nano_pro_route,
    get_seedream5_route,
)
from core.repeat_duration import duration_offer, resolve_repeat_duration
from core.seedance_reconciliation import (
    handle_submission_not_sent,
    handle_submission_unknown,
    has_paid_submission_journal,
    make_submission_context,
    pause_neironych_route,
    persist_submission_result,
    public_generation_status,
    recover_submission_identity,
)
from core.telegram_identity import telegram_recipient_id
from core.trend_user_fields import TrendUserFieldsError, render_trend_prompt
from core.trends import is_trend_prompt, trend_kind, trend_user_fields
from db import feed_remix_claims
from db import repository as repo
from db.models import (
    CreditLedgerEntry,
    Generation,
    GenerationStatus,
    GenerationType,
    ImageGenerationAction,
    PaymentProvider,
    PromptStatus,
    ReferralWithdrawalRequest,
    Transaction,
    TransactionStatus,
    User,
    UserPrompt,
    WithdrawalStatus,
)
from db.payment_reporting import net_paid_amount_expr
from db.session import get_session
from db.trend_category_repository import (
    get_visible_trend_category_for_prompt,
    public_prompt_library_item_is_visible,
)
from payments.checkout_options import crypto_amount_usdt, payment_options_for_plan

MUSIC_MODEL_KEY = "suno/v5.5"
DEFAULT_MUSIC_CREDITS = 20
_MUSIC_MODEL_FALLBACK_KEYS = ["suno/v5.5", "suno/v5.0", "suno/v4.5"]

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["miniapp"])


class PreSubmitRejection(HTTPException):
    """A generation rejected before any provider submission or paid task exists."""


async def _require_visible_trend_category(
    session: AsyncSession,
    prompt: UserPrompt | None,
    *,
    lock: bool = False,
) -> None:
    if is_trend_prompt(prompt) and await get_visible_trend_category_for_prompt(
        session, prompt, lock=lock
    ) is None:
        raise HTTPException(status_code=404, detail="Prompt not found or not public")


@router.get("/health", operation_id="miniapp_health_get")
@router.head("/health", operation_id="miniapp_health_head")
async def health() -> dict:
    return {"status": "ok"}


MAX_CONCURRENT = 6
STALE_GENERATION_TIMEOUT = timedelta(minutes=20)
MAX_REFERENCE_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PHOTO_PROMPT_BYTES = 20 * 1024 * 1024
MAX_VIDEO_PROMPT_BYTES = 100 * 1024 * 1024
MAX_SUNO_VOICE_AUDIO_BYTES = 30 * 1024 * 1024
MAX_REFERENCE_REDIRECTS = 3
FEED_REMIX_MAX_REFS = 4
WEB_TASK_PREFIX = "web:"

async def _register_seedance_callback_before_submit(
    session: AsyncSession, gen_id: int, *, surface: str,
) -> bool:
    """Settle a definite pre-submit failure without a second paid POST."""
    try:
        if await repo.register_kie_video_callback(session, gen_id, surface=surface):
            return True
    except Exception:
        logger.exception("Seedance callback registration failed gen=%s", gen_id)
    await session.rollback()
    failed, refunded = await repo.fail_generation_and_refund(
        session, gen_id, "Видео не было отправлено провайдеру.",
        refund_note="seedance:callback_registration_failed",
        require_missing_task_id=True,
    )
    if failed:
        logger.warning("Seedance pre-submit refund gen=%s credits=%s", gen_id, refunded)
        raise HTTPException(status_code=503, detail="Видео не отправлено. Поцелуи возвращены.")
    logger.warning("Seedance callback registration requires reconciliation gen=%s", gen_id)
    return False

_TELEGRAM_STARS_RUB_PER_STAR = 10.5


def task_id_for_surface(task_id: str | None, surface: str = "miniapp") -> str:
    value = str(task_id or "").strip()
    if not value:
        return ""
    if str(surface or "").lower() == "web" and not value.startswith(WEB_TASK_PREFIX):
        return f"{WEB_TASK_PREFIX}{value}"
    return value


def provider_task_id(task_id: str | None) -> str:
    value = str(task_id or "").strip()
    return value[len(WEB_TASK_PREFIX):] if value.startswith(WEB_TASK_PREFIX) else value


def is_web_task_id(task_id: str | None) -> bool:
    return str(task_id or "").strip().startswith(WEB_TASK_PREFIX)

def _plan_stars_price(plan: Any) -> int:
    explicit = getattr(plan, "price_stars", None)
    if explicit is not None:
        try:
            return max(1, int(explicit))
        except (TypeError, ValueError):
            pass
    return max(1, math.ceil(float(plan.price_rub) / _TELEGRAM_STARS_RUB_PER_STAR))

_VEO_MODEL_KEYS = {item.value for item in (VideoModel.VEO_3, VideoModel.VEO_3_FAST, VideoModel.VEO_3_LITE)}
_MIDJOURNEY_IMAGE_MODEL_KEYS = {"midjourney-imagine", "midjourney-blend", "midjourney-action"}
_MIDJOURNEY_VIDEO_MODEL_KEYS = {"midjourney-video"}
_MJ_STUDIO_IMAGE_MODELS = {"midjourney-imagine", "midjourney-blend"}
_MJ_VIDEO_MODELS = {"midjourney-video"}
_MJ_ALL_MODELS = _MJ_STUDIO_IMAGE_MODELS | _MJ_VIDEO_MODELS | {"midjourney-describe", "midjourney-action"}
_MJ_BLEND_DIMENSIONS = {"1:1": "SQUARE", "2:3": "PORTRAIT", "3:2": "LANDSCAPE"}
_MJ_IMAGE_CAPS: dict[str, dict[str, Any]] = {
    "midjourney-imagine": {"modes": ["text", "image"], "aspect_ratios": ["1:1", "4:3", "3:4", "16:9", "9:16", "2:3", "3:2"], "counts": [1], "max_refs": 1, "has_quality": False},
    "midjourney-blend": {"modes": ["image"], "aspect_ratios": ["1:1", "2:3", "3:2"], "aspect_ratio_min_refs": 2, "counts": [1], "max_refs": 5, "has_quality": False},
}
_MJ_VIDEO_CAPS: dict[str, dict[str, Any]] = {
    "midjourney-video": {"modes": ["image"], "duration_options": [5], "mode_options": ["low", "high"], "max_refs": 1},
}

_FRIENDLY_MODEL_NAMES: dict[str, str] = {
    "seedream/5-pro-text-to-image": "Seedream 5.0 Pro",
    "seedream/5-pro-image-to-image": "Seedream 5.0 Pro Edit",
    "seedream/4.5-text-to-image": "Seedream 4.5",
    "seedream/4.5-edit": "Seedream 4.5 Edit",
    "grok-imagine/text-to-image": "Grok Imagine",
    "grok-imagine/image-to-image": "Grok Imagine Edit",
    "wan/2-7-image": "WAN 2.7",
    "wan/2-7-image-pro": "WAN 2.7 Pro",
    "google/nano-banana": "Nano Banana",
    "nano-banana-2": "Nano Banana 2",
    "nano-banana-2.1": "Nano Banana 2.1",
    "nano-banana-3": "Nano Banana 3",
    "muse-image-2": "Muse Image 2",
    "nano-banana-pro": "Nano Banana Pro",
    "nano-banana-pro-vip": "Нана Банано Про ВИП",
    "qwen/text-to-image": "Qwen",
    "qwen/image-to-image": "Qwen Edit",
    "qwen/image-edit": "Qwen Edit Pro",
    "qwen2/text-to-image": "Qwen 2",
    "qwen2/image-edit": "Qwen 2 Edit",
    "gpt-image-2-text-to-image": "GPT Image 2",
    "gpt-image-2-image-to-image": "GPT Image 2 Edit",
    "gpt-image-2-vip": "ГПТ 2 ВИП",
    "kling-2.6/text-to-video": "Kling 2.6",
    "kling-2.6/image-to-video": "Kling 2.6 Animate",
    "kling-2.6/motion-control": "Kling Motion",
    "kling-3.0/video": "Kling 3.0",
    "kling-3.0/motion-control": "Kling 3.0 Motion",
    "wan/3-0-video": "Wan 3.0",
    "wan/3-0-video-prime": "Wan 3.0 Prime",
    "wan/2-7-text-to-video": "WAN Video",
    "wan/2-7-image-to-video": "WAN Animate",
    "bytedance/seedance-2": "Seedance 2",
    "bytedance/seedance-2-fast": "Seedance 2 Fast",
    "grok-imagine/text-to-video": "Grok Video",
    "grok-imagine/image-to-video": "Grok Animate",
    "happyhorse/text-to-video": "HappyHorse Video",
    "happyhorse/image-to-video": "HappyHorse Animate",
    "veo3_fast": "Veo Fast",
    "veo3": "Veo",
    "veo3_lite": "Veo Lite",
    "suno/v4.5": "Suno",
    "midjourney-imagine": "Midjourney Imagine",
    "midjourney-action": "Midjourney Action",
    "midjourney-blend": "Midjourney Blend",
    "midjourney-describe": "Midjourney Describe",
    "midjourney-video": "Midjourney Video",
}


def _friendly_model_name(model_key: str, display_name: str | None = None) -> str:
    if model_key in _FRIENDLY_MODEL_NAMES:
        return _FRIENDLY_MODEL_NAMES[model_key]
    cleaned = re.sub(r"^[^\wА-Яа-я]+\s*", "", display_name or model_key)
    cleaned = re.sub(r"(?:T2I|I2I|T2V|I2V)", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s*·\s*(?:1K|2K|4K|720p|1080p|2160p|за сек)$", "", cleaned).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip(" ·") or model_key



def _is_admin_user(user: User | None) -> bool:
    tg_id = getattr(user, "tg_id", None)
    return bool(tg_id and tg_id in settings.ADMIN_IDS)


def _is_prompt_public_approved(prompt: Any | None) -> bool:
    return bool(
        prompt
        and getattr(prompt, "status", None) == PromptStatus.approved
        and getattr(prompt, "is_public", False)
    )


def _can_view_prompt(prompt: Any | None, user: User | None) -> bool:
    if not prompt:
        return False
    if _is_prompt_public_approved(prompt):
        return True
    if user and getattr(prompt, "author_id", None) == getattr(user, "id", None):
        return True
    return _is_admin_user(user)


def _generation_prompt_hidden(gen: Any) -> bool:
    if getattr(gen, "source_feed_gen_id", None):
        return True
    raw = getattr(gen, "input_params", None)
    if not raw:
        return False
    if isinstance(raw, dict):
        payload = raw
    else:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
    return bool(isinstance(payload, dict) and payload.get("hidden_prompt"))


def _is_midjourney_model(model_key: str) -> bool:
    return model_key in _MJ_ALL_MODELS

def _telegram_bot_username() -> str:
    return str(getattr(settings, "BOT_USERNAME", "") or "").strip().lstrip("@")


def _telegram_start_link(start_param: str) -> str:
    username = _telegram_bot_username()
    if not username:
        return ""
    return f"https://t.me/{username}?start={start_param}"


def _public_miniapp_link(*, feed_id: int | None = None, prompt_id: int | None = None, trend_id: int | None = None) -> str:
    base = str(getattr(settings, "WEB_PUBLIC_URL", "") or "").strip().rstrip("/")
    if not base:
        return ""
    params: list[str] = []
    if feed_id is not None:
        params.append(f"feed={int(feed_id)}")
    if prompt_id is not None:
        params.append(f"prompt={int(prompt_id)}")
    if trend_id is not None:
        params.append(f"trend={int(trend_id)}")
    query = f"?{'&'.join(params)}" if params else ""
    return f"{base}/app{query}"


def _withdrawal_out(item: Any) -> "ReferralWithdrawalOut":
    status = getattr(getattr(item, "status", None), "value", None) or str(getattr(item, "status", "pending"))
    created_at = getattr(item, "created_at", None)
    amount_rub = float(getattr(item, "amount_rub", 0) or 0)
    payout_details = str(getattr(item, "payout_details", "") or "")
    amount_credits = getattr(item, "amount_credits", None)
    if amount_credits is None and payout_details == "AUTO_CREDITS":
        rub_per_credit = float(getattr(settings, "REFERRAL_EXCHANGE_RUB_PER_CREDIT", 10.0) or 10.0)
        amount_credits = amount_rub / rub_per_credit
    return ReferralWithdrawalOut(
        id=int(getattr(item, "id", 0) or 0),
        amount_rub=amount_rub,
        amount_credits=float(amount_credits) if amount_credits is not None else None,
        payout_details=payout_details,
        status=status,
        created_at=created_at.isoformat() if created_at else "",
    )


def _preview_media_url(url: str | None, gen_type: Any) -> str | None:
    raw_type = getattr(gen_type, "value", gen_type)
    if str(raw_type or "").lower() in {"video", "music", "audio"}:
        return url
    return preview_public_image_url(url) or url


def _feed_card_out(card: Any, user: User | None) -> dict:
    generation = card.generation
    result_urls = _generation_result_urls(generation)
    gen_type = getattr(generation, "gen_type", "image")
    source_kind = getattr(gen_type, "value", gen_type)
    replay_videos = original_feed_video_references(generation) if source_kind == "video" else None
    creator_inputs = original_feed_video_inputs(generation) if replay_videos is not None else None
    photo_recipe = source_kind == "image" and bool(user) and feed_image_original_recipe_allowed(
        generation, user_id=user.id, model_key=str(generation.model),
        enabled=settings.FEED_ORIGINAL_RECIPE_ENABLED,
    )
    nano21_recipe = source_kind == "image" and bool(user) and (
        owned_generation_prompt_is_visible(generation, user.id)
        or feed_image_original_recipe_allowed(
            generation, user_id=user.id, model_key="nano-banana-2.1",
            enabled=settings.FEED_ORIGINAL_RECIPE_ENABLED,
        )
    )
    image_recipe_settings = feed_image_recipe_source_parameters(generation) if photo_recipe else {}
    return {
        "id": generation.id,
        "model": generation.model,
        "gen_type": getattr(gen_type, "value", gen_type),
        "result_url": (result_urls[0] if result_urls else _generation_primary_result_url(generation)) or "",
        "result_urls": result_urls,
        "preview_url": _preview_media_url((result_urls[0] if result_urls else _generation_primary_result_url(generation)) or "", gen_type),
        "preview_urls": [_preview_media_url(url, gen_type) or url for url in result_urls],
        "likes_count": generation.likes_count,
        "shares_count": generation.shares_count,
        "aspect_ratio": card.aspect_ratio,
        "source_has_video_reference": bool(replay_videos) if replay_videos is not None else None,
        "source_required_photo_count": required_feed_reader_photos(generation.model, creator_inputs or {}, str(getattr(generation, "prompt", "") or "")),
        "source_image_recipe_available": bool(photo_recipe),
        "source_image_recipe_available_for_nano21": bool(nano21_recipe),
        "original_image_quality": image_recipe_settings.get("quality"),
        "original_duration": (creator_inputs or {}).get("duration"),
        "original_aspect_ratio": (creator_inputs or {}).get("aspect_ratio")
        if replay_videos is not None else image_recipe_settings.get("aspect_ratio"),
        "original_resolution": (creator_inputs or {}).get("resolution"),
        "original_grok_mode": (creator_inputs or {}).get("grok_mode") or (
            (creator_inputs or {}).get("mode") if (creator_inputs or {}).get("mode") in {"fun", "normal", "spicy", "low", "high"} else None
        ),
        "author": card.username or card.full_name or "anon",
        "author_photo_url": getattr(card, "author_photo_url", None),
        "is_mine": user is not None and generation.user_id == user.id,
        "remixes": card.remix_count,
        "score": getattr(card, "score", 0),
    }


async def _mark_prompt_used_after_generation(
    session: AsyncSession,
    *,
    prompt_id: int | None,
    user_id: int,
    credits_spent: float | None,
) -> None:
    if prompt_id is None:
        return
    try:
        from db.prompt_repository import use_prompt
        await use_prompt(
            session, prompt_id, user_id,
            credits_spent=int(credits_spent) if credits_spent is not None else None,
        )
    except Exception as exc:
        logger.warning(
            "Failed to mark prompt used after generation prompt=%s user=%s: %s",
            prompt_id,
            user_id,
            exc,
        )


def _defer_wan_prompt_reward(
    input_params: dict[str, Any], *, prompt_id: int | None, is_wan: bool,
) -> bool:
    """Attach an auditable deferred royalty intent to an unsettled WAN quote."""
    billing = input_params.get("wan30_billing")
    if (
        not is_wan
        or not isinstance(billing, dict)
        or billing.get("settled") is not False
        or not isinstance(prompt_id, int)
        or isinstance(prompt_id, bool)
        or prompt_id <= 0
    ):
        return False
    billing["prompt_reward_deferred"] = True
    return True


# ── helpers ───────────────────────────────────────────────────────────────────

def _fmt_amount(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _clean_model_name(value: str) -> str:
    return _friendly_model_name(value, value)


def _landing_models_payload(model_costs: list[Any]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {"image": [], "video": [], "music": []}
    seen: dict[str, set[str]] = {"image": set(), "video": set(), "music": set()}
    image_keys = {m.value for m in ImageModel} | _MJ_STUDIO_IMAGE_MODELS
    video_keys = {m.value for m in VideoModel} | _MJ_VIDEO_MODELS

    for mc in model_costs:
        if mc.model_key in image_keys:
            bucket = "image"
        elif mc.model_key in video_keys:
            bucket = "video"
        elif getattr(mc, "gen_type", None) == GenerationType.music or mc.model_key == MUSIC_MODEL_KEY:
            bucket = "music"
        else:
            continue
        name = _clean_model_name(getattr(mc, "display_name", "") or getattr(mc, "model_key", ""))
        if name and name not in seen[bucket]:
            seen[bucket].add(name)
            grouped[bucket].append(name)

    if not grouped["music"]:
        grouped["music"].append("Suno v4.5")

    return grouped


async def _resolve_active_music_model(session: AsyncSession, requested_model: str | None = None):
    def is_active_music(model_cost: Any | None) -> bool:
        if not model_cost or not getattr(model_cost, "is_active", True):
            return False
        return getattr(model_cost, "gen_type", GenerationType.music) == GenerationType.music

    requested = str(requested_model or "").strip().lower()
    if requested:
        model_cost = await repo.get_model_cost(session, requested)
        if is_active_music(model_cost):
            return model_cost
    preferred = [requested] if requested else []
    preferred.extend([key for key in _MUSIC_MODEL_FALLBACK_KEYS if key not in preferred])
    for key in preferred:
        if not key:
            continue
        model_cost = await repo.get_model_cost(session, key)
        if is_active_music(model_cost):
            return model_cost
    model_cost = await repo.get_first_active_model_cost(session, preferred)
    if is_active_music(model_cost):
        return model_cost
    model_costs = await repo.get_all_model_costs(session)
    for item in model_costs:
        if getattr(item, "gen_type", None) == GenerationType.music and getattr(item, "is_active", True):
            return item
    return None


async def _resolve_music_credits(session: AsyncSession, requested_model: str | None = None) -> float:
    model_cost = await _resolve_active_music_model(session, requested_model)
    if model_cost:
        return float(model_cost.credits)
    return float(DEFAULT_MUSIC_CREDITS)


def _kie_callback_url() -> str:
    params = {}
    if settings.KIE_WEBHOOK_SECRET:
        params["secret"] = settings.KIE_WEBHOOK_SECRET
    qs = f"?{urlencode(params)}" if params else ""
    return f"{settings.WEBHOOK_URL.rstrip('/')}" + f"{settings.KIE_WEBHOOK_PATH}{qs}"


def _improve_image_prompt(prompt: str) -> str:
    return prompt


def _improve_video_prompt(prompt: str) -> str:
    return prompt


def _improve_music_prompt(prompt: str) -> str:
    return prompt


async def _reconcile_music_generation_status(session: AsyncSession, gen, task_id: str, age: timedelta):
    try:
        payload = await kieai_client.get_task_status(task_id)
        code = payload.get("code")
        if code is not None and str(code) not in {"0", "200"}:
            logger.warning("Suno reconcile status unavailable gen=%s task=%s code=%s", gen.id, task_id, code)
            return gen
        state = extract_status(payload)
        if state in {"success", "succeeded", "complete", "completed", "done"}:
            music_payload = await suno_full_service.get_music_task(task_id)
            result_urls = extract_music_urls(music_payload)
        else:
            result_urls = []
    except Exception as exc:
        logger.warning("Suno reconcile poll error gen=%s task=%s: %s", gen.id, task_id, exc)
        return gen

    if state in {"fail", "failed", "error", "cancel", "cancelled"}:
        reason = extract_error(payload)
        logger.warning(
            "Suno reconcile provider failure gen=%s model=%s task=%s state=%s reason=%s",
            gen.id, gen.model, task_id, state, reason,
        )
        await repo.fail_generation_and_refund(
            session, gen.id, reason, refund_note="reconcile:music_provider_failure",
        )
        return await repo.get_generation_by_id(session, gen.id)
    if result_urls:
        finished = await repo.finish_generation(session, gen.id, result_urls[0], result_urls=result_urls)
        if finished:
            logger.info("Suno reconcile completed gen=%s task=%s tracks=%s", gen.id, task_id, len(result_urls))
        return await repo.get_generation_by_id(session, gen.id)
    if state in {"success", "succeeded", "complete", "completed", "done"}:
        logger.warning("Suno reconcile completed without audio gen=%s task=%s", gen.id, task_id)
        return gen
    if state not in {"submitted", "submit", "queued", "queueing", "pending", "processing", "running", "generating", "in_progress"}:
        logger.warning("Suno reconcile unknown state gen=%s task=%s state=%s", gen.id, task_id, state)
        return gen
    if age >= STALE_GENERATION_TIMEOUT:
        logger.warning("Suno reconcile timed out gen=%s task=%s age=%s", gen.id, task_id, age)
        await repo.fail_generation_and_refund(
            session, gen.id, "Generation timed out before completion", refund_note="reconcile:timeout",
        )
        return await repo.get_generation_by_id(session, gen.id)
    return gen


async def _reconcile_neironych_image_generation(
    session: AsyncSession, gen, request_id: str
):
    """Check paid submissions by persisted UUID without speculative refunds.

    Completed Nano Banana 2 b64 responses can be recovered by the exact frozen
    request and tenant-scoped key. Other models retain their existing policy;
    an absent result URL is never proof of an unpaid request.
    """
    expected_task_id = gen.task_id
    age = datetime.now(timezone.utc) - (getattr(gen, "created_at", None) or datetime.now(timezone.utc))

    async def refund_if_overdue(reason: str, current=None):
        policy = await get_image_recovery_policy(session, "neironych")
        if age.total_seconds() < policy.auto_refund_seconds:
            return current or gen
        logger.warning("Image customer SLA expired gen=%s provider=neironych state=%s", gen.id, reason)
        await repo.fail_generation_and_refund(
            session, gen.id, "Изображение не пришло вовремя. Кредиты возвращены.",
            refund_note=f"image:auto_timeout:neironych:{reason}",
            expected_task_id=expected_task_id,
        )
        return await repo.get_generation_by_id(session, gen.id)

    try:
        state = await neironych_image_adapter.fetch_nano_banana21_status(
            request_id, **({"expected_model": neironych_gpt_image.MODELS[gen.model]} if str(getattr(gen, "model", "")) in GPT_IMAGE_MODELS else
                {"expected_model": "nano-banana-pro"} if str(getattr(gen, "model", "")) in NANO_PRO_MODELS else
                {"expected_model": str(gen.model)} if str(getattr(gen, "model", "")) in ({"nano-banana-2"} | MULTI_IMAGE_MODELS) else
                {"expected_model": "seedream-5.0-pro"} if str(getattr(gen, "model", "")) in SEEDREAM_5_MODELS else {}),
        )
    except Exception as exc:
        logger.warning("Neironych image reconciliation delayed gen=%s request_id=%s error=%s",
                       gen.id, request_id, type(exc).__name__)
        return await refund_if_overdue("poll_unavailable")

    provider_state = state["status"]
    if provider_state in {"failed", "timeout", "cancelled"}:
        await repo.fail_generation_and_refund(
            session, gen.id, f"Neironych definitively failed ({provider_state})",
            refund_note="neironych_image_provider_failed",
            expected_task_id=expected_task_id,
        )
        return await repo.get_generation_by_id(session, gen.id)

    if provider_state == "completed":
        url = state.get("result_url")
        recovered_url = None
        recovered_urls = []
        if str(getattr(gen, "model", "")) in MULTI_IMAGE_MODELS:
            try:
                params = repo.parse_input_params(getattr(gen, "input_params", None))
                recovered_urls = await neironych_nano3.recover_completed(params.get(neironych_nano3.snapshot_key(gen.model)), request_id, model_key=gen.model)
                url = recovered_url = recovered_urls[0]
            except Exception as exc:
                logger.warning("Native image cached response recovery delayed gen=%s reason=%s", gen.id, type(exc).__name__)
                return await refund_if_overdue("completed_no_media")
        if not url and str(getattr(gen, "model", "")) in ({"nano-banana-2"} | NANO_PRO_MODELS | GPT_IMAGE_MODELS):
            try:
                params = repo.parse_input_params(getattr(gen, "input_params", None))
                adapter = neironych_gpt_image if gen.model in GPT_IMAGE_MODELS else neironych_nano_pro_runtime if gen.model in NANO_PRO_MODELS else neironych_nano2
                recovered_url = await adapter.recover_completed(
                    params.get(adapter.SNAPSHOT_KEY), request_id,
                    **({"model_key": gen.model} if gen.model in GPT_IMAGE_MODELS or gen.model == "nano-banana-pro-vip" else {}),
                )
                url = recovered_url
            except Exception as exc:
                logger.warning("Nano Banana 2 cached response recovery delayed gen=%s reason=%s", gen.id, type(exc).__name__)
        if not url:
            # A single provider-completed job can be polled repeatedly.
            # Keep an actionable ERROR without flooding logs or exposing
            # provider request identifiers; do not change refund/retry policy.
            if should_log_missing_media(gen.id):
                logger.error(
                    "Neironych completed without recoverable image gen=%s model=%s",
                    gen.id, getattr(gen, "model", "unknown"),
                )
            return await refund_if_overdue("completed_no_media")
        try:
            durable_url = recovered_url or await neironych_image_adapter.mirror_verified_nano_banana21_result(url)
            finished = await repo.finish_generation(
                session, gen.id, durable_url, result_urls=recovered_urls or [durable_url],
                expected_task_id=expected_task_id,
            )
            if finished:
                final_urls = _generation_result_urls(finished) or [durable_url]
                final_url = final_urls[0]
                if gen.image_session_id:
                    await repo.update_image_session_last_result(
                        session, gen.image_session_id, final_url, gen.id
                    )
                if not is_web_task_id(gen.task_id):
                    # Only the successful DB state transition winner delivers.
                    user = await repo.get_user_by_id(session, finished.user_id)
                    if user:
                        await _notify_direct_image_result_in_bot(
                            user=user, gen=finished, result_urls=final_urls
                        )
        except Exception:
            logger.exception(
                "Neironych image delivery/reconcile failed gen=%s request_id=%s",
                gen.id, request_id,
            )
        current = await repo.get_generation_by_id(session, gen.id)
        if current and getattr(current, "status", None) in {GenerationStatus.pending, GenerationStatus.processing}:
            return await refund_if_overdue("media_unavailable", current)
        return current

    # not_found, reconciliation_required, submitting, processing, queued:
    # no definitive evidence that the provider did not reserve credits.
    return await refund_if_overdue(provider_state)


async def _reconcile_neironych_video_generation(
    session: AsyncSession, gen, *, task_id: str, stored_task_id: str,
):
    """Single-provider, single-poller settlement: no repeated paid submits."""
    from core.happywan_billing import HappyWanBillingError

    async with neironych_video_poll_guard(task_id) as acquired:
        if not acquired:
            # Another process/request owns the same video status/download.
            return gen

        # The history/status API already loaded this ORM row in a read
        # transaction. Release its PostgreSQL connection BEFORE any slow GET
        # or 250 MB media download, exactly as the scheduled worker does.
        # Existing FastAPI generation/history callers are read-only until
        # the subsequent guarded finish/refund starts a fresh transaction.
        if isinstance(session, AsyncSession):
            await session.commit()

        try:
            # Bound status GET and media download for both background and
            # on-demand (history) callers. A timed-out GET never refunds.
            happywan_usage = None
            if gen.model == "happywan":
                result_url, happywan_usage = await asyncio.wait_for(
                    video_service.neironych_seedance_runtime.poll_happywan_video(task_id),
                    timeout=settings.NEIRONYCH_VIDEO_RECONCILE_TIMEOUT_SECONDS,
                )
            else:
                result_url = await asyncio.wait_for(
                    video_service.get_poll_fn("neironych")(task_id),
                    timeout=settings.NEIRONYCH_VIDEO_RECONCILE_TIMEOUT_SECONDS,
                )
        except video_service.neironych_seedance_runtime.NeironychVideoReconciliationRequired as exc:
            if exc.request_id != video_service.neironych_seedance_runtime.decode_task_id(task_id):
                logger.error("Neironych mismatched review identity gen=%s", gen.id)
                return gen
            # This is NOT a failed/free provider job. Do not refund/replay.
            await repo.mark_neironych_video_reconciliation(
                session, gen.id, expected_task_id=stored_task_id,
            )
            await pause_neironych_route(str(gen.model), exc.request_id)
            if not is_web_task_id(stored_task_id):
                await _deliver_pending_neironych_video_notice(session, gen.id)
            return await repo.get_generation_by_id(session, gen.id)
        except video_service.neironych_seedance_runtime.NeironychVideoTaskFailed as exc:
            if exc.request_id != video_service.neironych_seedance_runtime.decode_task_id(task_id):
                logger.error("Neironych mismatched terminal response gen=%s", gen.id)
                return gen
            # The refund and credit-ledger transition must not be cancelled
            # by loss of the Redis lock after irreversible settlement begins.
            protect_neironych_video_poll_settlement()
            failed, refunded = await repo.fail_generation_and_refund(
                session, gen.id, str(exc),
                expected_task_id=stored_task_id,
                refund_note="reconcile:neironych_provider_failed",
                video_notice_kind="failed" if not is_web_task_id(stored_task_id) else None,
            )
            if failed and not is_web_task_id(stored_task_id):
                # Notice is already durable in the refund transaction.
                await _deliver_pending_neironych_video_notice(session, gen.id)
            logger.info("Neironych confirmed failure gen=%s refunded=%s", gen.id, refunded)
            return await repo.get_generation_by_id(session, gen.id)
        except HappyWanBillingError:
            await repo.mark_neironych_video_reconciliation(session, gen.id, expected_task_id=stored_task_id)
            return await repo.get_generation_by_id(session, gen.id)
        except Exception as exc:
            logger.warning(
                "Neironych video poll deferred gen=%s provider_task=%s error=%s",
                gen.id, task_id[:96], type(exc).__name__,
            )
            return gen

        if not result_url:
            return gen
        from api.wan30_contract import WAN30_MODELS
        if gen.model in WAN30_MODELS:
            from api.wan30_media import mirror_wan30_result
            try:
                result_url = await mirror_wan30_result(result_url)
            except Exception as exc:
                logger.warning(
                    "Neironych Wan3 permanent video copy deferred gen=%s type=%s",
                    gen.id, type(exc).__name__,
                )
                return gen

        # Once the first done-commit succeeds, feed royalties and linked
        # image-session state must finish even if Redis ownership is lost.
        protect_neironych_video_poll_settlement()
        generation_id = gen.id
        try:
            finished = await repo.finish_generation(
                session, generation_id, result_url,
                expected_task_id=stored_task_id,
                queue_neironych_video_notice=not is_web_task_id(stored_task_id),
                **({"happywan_billed_seconds": happywan_usage} if gen.model == "happywan" else {}),
            )
        except HappyWanBillingError:
            await session.rollback()
            await repo.mark_neironych_video_reconciliation(
                session, generation_id, expected_task_id=stored_task_id,
            )
            return await repo.get_generation_by_id(session, generation_id)
        if finished and gen.image_session_id:
            await repo.update_image_session_last_result(
                session, gen.image_session_id, result_url, gen.id
            )
        if finished and not is_web_task_id(stored_task_id):
            await _deliver_pending_neironych_video_notice(session, finished.id)
        return await repo.get_generation_by_id(session, gen.id)


async def _reconcile_generation_status(session: AsyncSession, gen):
    if not gen or gen.status not in {GenerationStatus.pending, GenerationStatus.processing}:
        return gen

    now = datetime.now(timezone.utc)
    created_at = gen.created_at or now
    age = now - created_at

    stored_task_id = (gen.task_id or '').strip()
    if stored_task_id.removeprefix("web:").startswith("canonical-held:"):
        # Canonical outbox exclusively owns submission, reconciliation and settlement.
        return gen
    if gen.model == "happywan" and stored_task_id.removeprefix("web:").startswith("happywan-ready:"):
        # Customer status/history is read-only. Only the worker may submit this job.
        return gen
    if stored_task_id.startswith(("neironych-submit:", "web:neironych-submit:")):
        gen = await recover_submission_identity(session, gen)
        stored_task_id = (gen.task_id or "").strip()
        if (gen.status not in {GenerationStatus.pending, GenerationStatus.processing}
                or stored_task_id.startswith(("neironych-submit:", "web:neironych-submit:"))):
            if stored_task_id.startswith("neironych-submit:"):
                await _deliver_pending_neironych_video_notice(session, gen.id)
            return gen
    if gen.gen_type == GenerationType.image:
        neironych_request_id = neironych_image_adapter.decode_task_id(stored_task_id)
        if neironych_request_id:
            return await _reconcile_neironych_image_generation(
                session, gen, neironych_request_id
            )
        if nexus_image_adapter.decode_submission_id(stored_task_id):
            # This is a persisted idempotency identity, not a pollable task id.
            # Keep the charge and generation active for safe manual recovery.
            return gen
    task_id = provider_task_id(stored_task_id)
    if gen.gen_type == GenerationType.image and task_id.startswith("kie-submit:"):
        # A signed callback can bind a lost KIE submit response. Do not refund
        # or resubmit an image whose paid acceptance is unknown.
        return gen
    if gen.gen_type == GenerationType.video and task_id.startswith("kie-submit:"):
        # A submission journal marker is not a provider task ID. A delayed
        # signed webhook may still bind it; never poll KIE with this marker
        # or issue a second paid submission.
        return gen
    if not task_id:
        if (
            gen.gen_type == GenerationType.video
            and str(gen.model) in video_service.neironych_seedance_runtime.PRODUCT_MODELS
        ):
            if age.total_seconds() >= settings.NEIRONYCH_VIDEO_ALERT_AGE_SECONDS:
                logger.warning("Seedance video missing task identity gen=%s age_seconds=%d",
                               gen.id, age.total_seconds())
            return gen
        if age >= STALE_GENERATION_TIMEOUT:
            logger.warning(
                'Marking stale generation without task_id as failed: gen=%s model=%s age=%s',
                gen.id, gen.model, age,
            )
            await repo.fail_generation_and_refund(
                session,
                gen.id,
                'Generation lost task id before completion',
                refund_note='reconcile:lost_task_id',
            )
            return await repo.get_generation_by_id(session, gen.id)
        return gen

    if gen.gen_type == GenerationType.music and str(gen.model).startswith("suno/"):
        return await _reconcile_music_generation_status(session, gen, task_id, age)

    strict_neironych_video = (
        gen.gen_type == GenerationType.video
        and video_service.neironych_seedance_runtime.is_task_id(task_id)
    )
    if strict_neironych_video:
        try:
            return await _reconcile_neironych_video_generation(
                session, gen, task_id=task_id, stored_task_id=stored_task_id
            )
        except NeironychVideoPollLeaseLost:
            logger.warning("Neironych video poll ownership lost gen=%s; retry later", gen.id)
            return gen

    from api.wan30_contract import WAN30_MODELS

    strict_wan_video = gen.gen_type == GenerationType.video and gen.model in (WAN30_MODELS | KLING4_MODELS)
    strict_nexus_image = (
        gen.gen_type == GenerationType.image
        and nexus_image_adapter.is_nexus_image_model(str(gen.model))
        and nexus_image_adapter.is_nexus_task_id(task_id)
    )
    async def refund_stale_nexus(reason: str):
        policy = await get_image_recovery_policy(session, "nexus")
        if age.total_seconds() < policy.auto_refund_seconds:
            return gen
        logger.warning("Image customer SLA expired gen=%s provider=nexus state=%s", gen.id, reason)
        await repo.fail_generation_and_refund(
            session, gen.id, "Изображение не пришло вовремя. Кредиты возвращены.",
            refund_note=f"image:auto_timeout:nexus:{reason}",
            expected_task_id=stored_task_id,
        )
        return await repo.get_generation_by_id(session, gen.id)

    if strict_nexus_image and not nexus_image_adapter.submission_scope_matches(getattr(gen, "input_params", None)):
        logger.error("Nexus credential scope changed; manual reconciliation required gen=%s", gen.id)
        return await refund_stale_nexus("credential_scope_changed")
    try:
        result_urls: list[str] | None = None
        if gen.gen_type == GenerationType.image:
            if gen.model in _MIDJOURNEY_IMAGE_MODEL_KEYS:
                result_url = await midjourney_service.poll_mj_image(task_id)
            else:
                result_urls = await image_service.poll_image_result_urls(
                    task_id, **({"strict_nexus": True} if strict_nexus_image else {})
                )
                result_url = result_urls[0] if result_urls else None
        elif gen.gen_type == GenerationType.video:
            if gen.model in _MIDJOURNEY_VIDEO_MODEL_KEYS:
                result_url = await midjourney_service.poll_mj_video(task_id)
            elif gen.model in _VEO_MODEL_KEYS:
                result_url = await video_service.poll_veo_status(task_id)
            else:
                if gen.model in KLING4_MODELS:
                    from api.kling4_status import canonical_kling4_status
                    payload = await canonical_kling4_status(task_id, expected_model=gen.model)
                    provider_data = payload["data"]
                    if provider_data["state"] == "fail":
                        raise video_service.KieVideoTaskFailed(str(provider_data.get("failMsg") or "Kling 4 failed"))
                    output = provider_data.get("resultJson")
                    if provider_data["state"] == "success":
                        output = json.loads(output) if isinstance(output, str) else output
                        urls = video_service._result_urls_from_value(output)
                        result_url = urls[0] if urls else None
                    else:
                        result_url = None
                else:
                    result_url = await video_service.poll_kieai_status(task_id)
        else:
            return gen
    except Exception as exc:
        logger.warning('Reconcile failed generation gen=%s task=%s error=%s', gen.id, task_id, type(exc).__name__)
        if strict_wan_video and not isinstance(exc, video_service.KieVideoTaskFailed):
            # A GET timeout, 5xx or malformed response cannot prove that
            # KIE accepted no paid work. Keep the task recoverable.
            return gen
        if strict_nexus_image:
            if (not isinstance(exc, nexus_image_adapter.NexusImageTaskFailed)
                    or exc.task_id != nexus_image_adapter.strip_nexus_task_id(task_id)):
                return await refund_stale_nexus("poll_or_media_unavailable")
        confirmed_wan_failure = strict_wan_video and isinstance(
            exc, video_service.KieVideoTaskFailed,
        )
        terminal, _ = await repo.fail_generation_and_refund(
            session,
            gen.id,
            str(exc),
            refund_note='reconcile:poll_error',
            **(
                {'expected_task_id': stored_task_id}
                if strict_nexus_image or confirmed_wan_failure else {}
            ),
            **(
                {'video_notice_kind': 'failed'}
                if confirmed_wan_failure and not is_web_task_id(stored_task_id) else {}
            ),
        )
        if terminal and confirmed_wan_failure and not is_web_task_id(stored_task_id):
            try:
                await _deliver_pending_neironych_video_notice(session, gen.id)
            except Exception as notice_exc:
                logger.warning(
                    "Wan3 failure notice deferred gen=%s reason=%s",
                    gen.id, type(notice_exc).__name__,
                )
        return await repo.get_generation_by_id(session, gen.id)

    if result_url:
        if strict_wan_video:
            from api.wan30_media import mirror_wan30_result
            try:
                result_url = await mirror_wan30_result(result_url)
                result_urls = [result_url]
            except Exception as exc:
                # Never call finish_generation with a short-lived KIE CDN URL.
                logger.warning("Wan3 media mirror deferred gen=%s error=%s", gen.id, type(exc).__name__)
                return gen
        if strict_nexus_image:
            try:
                result_urls = [
                    await nexus_image_adapter.mirror_verified_nano_banana21_result(url)
                    for url in (result_urls or [result_url])
                ]
                result_url = result_urls[0]
            except Exception:
                logger.exception("Nexus image verification deferred gen=%s", gen.id)
                return await refund_stale_nexus("media_unavailable")
        finished = await repo.finish_generation(
            session, gen.id, result_url, result_urls=result_urls,
            **({"expected_task_id": stored_task_id} if strict_nexus_image or strict_wan_video else {}),
            **({"queue_neironych_video_notice": True}
               if strict_wan_video and not is_web_task_id(stored_task_id) else {}),
        )
        if finished and gen.image_session_id:
            await repo.update_image_session_last_result(session, gen.image_session_id, result_url, gen.id)

        if finished and strict_nexus_image and not is_web_task_id(gen.task_id):
            user = await repo.get_user_by_id(session, finished.user_id)
            if user:
                await _notify_direct_image_result_in_bot(
                    user=user, gen=finished, result_urls=result_urls
                )

        # Poll-only providers (notably Neironych Seedance) do not have the KIE
        # webhook path that normally delivers completed videos to Telegram.
        # Notify only the winner of the atomic pending/processing -> done
        # transition, so reconcile/webhook races cannot duplicate messages.
        if (
            finished
            and gen.gen_type == GenerationType.video
            and not is_web_task_id(getattr(finished, "task_id", None))
        ):
            user = await repo.get_user_by_id(session, finished.user_id)
            if user:
                if strict_wan_video:
                    await _deliver_pending_neironych_video_notice(session, finished.id)
                else:
                    await _notify_reconciled_video_result_in_bot(user=user, gen=finished)
            else:
                logger.warning(
                    "Reconciled video user not found gen=%s user_id=%s",
                    finished.id,
                    finished.user_id,
                )

        return await repo.get_generation_by_id(session, gen.id)

    if strict_nexus_image:
        # A pending/unknown Nexus task is not proof that paid work failed.
        return await refund_stale_nexus("provider_pending")

    if strict_wan_video:
        # Wan runs under the guarded provider recovery SLA, not the
        # 20-minute generic timeout for short legacy generations.
        return gen

    if age >= STALE_GENERATION_TIMEOUT:
        logger.warning(
            'Marking stale generation with unfinished task as failed: gen=%s model=%s task=%s age=%s',
            gen.id, gen.model, stored_task_id, age,
        )
        await repo.fail_generation_and_refund(
            session,
            gen.id,
            'Generation timed out before completion',
            refund_note='reconcile:timeout',
        )
        return await repo.get_generation_by_id(session, gen.id)

    return gen


async def _finish_direct_image_result(session: AsyncSession, gen, result, *, surface: str = "miniapp"):
    result_urls = list(getattr(result, "result_urls", None) or [])
    result_url = getattr(result, "url", None)
    if result_url and result_url not in result_urls:
        result_urls.insert(0, result_url)
    result_urls = [url for url in result_urls if url]
    if not result_urls:
        raise RuntimeError("CometAPI image fallback returned no result URL")

    result_task_id = task_id_for_surface(getattr(result, "task_id", None) or "comet:image:direct", surface)
    guard = {"expected_task_id": result_task_id} if neironych_image_adapter.decode_task_id(result_task_id) else {}
    await repo.update_generation_task(session, gen.id, result_task_id, **guard)
    finished = await repo.finish_generation(
        session, gen.id, result_urls[0], result_urls=result_urls, **guard
    )
    if finished and gen.image_session_id:
        await repo.update_image_session_last_result(session, gen.image_session_id, result_urls[0], gen.id)
    return await repo.get_generation_by_id(session, gen.id), finished is not None


def _direct_result_should_notify_bot(gen, *, surface: str) -> bool:
    if str(surface or "").lower() == "web":
        return False
    task_id = getattr(gen, "task_id", None)
    return not is_web_task_id(task_id)


def _direct_result_prompt_actions_allowed(gen) -> bool:
    if _generation_prompt_hidden(gen):
        return False
    action_type = getattr(gen, "action_type", None)
    action_value = str(getattr(action_type, "value", action_type) or "")
    return action_value != "repeat" and not action_value.endswith(".repeat")


async def _notify_reconciled_video_result_in_bot(*, user: User, gen) -> bool:
    """Deliver a video that reached done through polling/reconciliation.

    The DB transition is the idempotency gate: callers invoke this helper only
    when finish_generation() actually changed pending/processing -> done.
    """
    if is_web_task_id(getattr(gen, "task_id", None)):
        return False

    tg_id = telegram_recipient_id(user)
    result_url = str(getattr(gen, "result_url", None) or "").strip()
    if not tg_id or not result_url:
        logger.warning(
            "Skip reconciled video delivery user=%s gen=%s reason=missing_chat_or_result",
            tg_id,
            getattr(gen, "id", None),
        )
        return False

    prompt_actions_allowed = _direct_result_prompt_actions_allowed(gen)
    reply_markup = after_generation_kb(
        gen.id,
        "video",
        prompt=getattr(gen, "prompt", None) if prompt_actions_allowed else None,
        allow_publish=True,
        allow_library=prompt_actions_allowed,
        allow_copy_prompt=prompt_actions_allowed,
    )
    caption = "✅ <b>Видео готово.</b>" + provider_task_reference(
        getattr(gen, "task_id", None)
    )

    delivery_bot = Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    # A stalled upload must not exhaust the outbox attempt's entire timeout.
    # Preserve a separate, bounded window for delivering the permanent URL.
    total_budget = float(settings.NEIRONYCH_VIDEO_RECONCILE_TIMEOUT_SECONDS)
    video_budget = max(0.001, total_budget * settings.NEIRONYCH_VIDEO_TELEGRAM_UPLOAD_BUDGET_FRACTION)
    link_budget = max(0.001, (total_budget - video_budget) * 0.8)
    try:
        try:
            message = await asyncio.wait_for(
                delivery_bot.send_video(
                    chat_id=tg_id,
                    video=URLInputFile(result_url, filename=f"video_{gen.id}.mp4"),
                    caption=caption,
                    reply_markup=reply_markup,
                ),
                timeout=video_budget,
            )
            logger.info(
                "Reconciled video delivered user=%s gen=%s message_id=%s",
                tg_id,
                gen.id,
                getattr(message, "message_id", None),
            )
            return True
        except Exception as video_exc:
            logger.warning(
                "Reconciled video direct delivery failed user=%s gen=%s url=%s err=%s",
                tg_id,
                gen.id,
                result_url,
                video_exc,
            )

        fallback_markup, has_download = video_download_markup(reply_markup, gen.id, gen.user_id, result_url)
        fallback_text = (
            "Нажмите «Скачать видео», чтобы сохранить оригинал." if has_download
            else f"Telegram не принял ролик как видео. Вот прямая ссылка:\n{result_url}"
        )
        message = await asyncio.wait_for(
            delivery_bot.send_message(
                chat_id=tg_id,
                text=f"{caption}\n\n{fallback_text}",
                reply_markup=fallback_markup,
                disable_web_page_preview=True,
            ),
            timeout=link_budget,
        )
        logger.info(
            "Reconciled video link fallback delivered user=%s gen=%s message_id=%s",
            tg_id,
            gen.id,
            getattr(message, "message_id", None),
        )
        return True
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.warning(
            "Reconciled video delivery failed user=%s gen=%s err=%s",
            tg_id,
            gen.id,
            exc,
        )
    except Exception as exc:
        logger.exception(
            "Unexpected reconciled video delivery error user=%s gen=%s err=%s",
            tg_id,
            gen.id,
            exc,
        )
    finally:
        await delivery_bot.session.close()
    return False


async def _notify_reconciled_video_failure_in_bot(*, user: User, gen) -> bool:
    """Tell Telegram users when provider rejects a paid video (once credits refunded)."""
    tg_id = telegram_recipient_id(user)
    if not tg_id:
        logger.warning("Skip Neironych video failure notice gen=%s reason=no_telegram_chat", gen.id)
        return False

    params = repo.parse_input_params(getattr(gen, "input_params", None))
    refunded = bool(params.get("refund_applied"))
    credits = float(getattr(gen, "credits_spent", 0.0) or 0.0)
    finance_text = (
        f"💳 На баланс возвращено {credits:g} кредитов."
        if refunded and credits > 0
        else "💳 Состояние баланса можно проверить в истории."
    )
    from core.provider_errors import known_generation_user_error

    reason = known_generation_user_error(getattr(gen, "error_msg", None))
    text = (
        "❌ <b>Видео не удалось создать.</b>\n"
        + (reason + "\n\n" if reason else "")
        + finance_text
        + provider_task_reference(getattr(gen, "task_id", None))
    )
    bot = Bot(token=settings.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        message = await bot.send_message(chat_id=tg_id, text=text)
        logger.info(
            "Neironych failed video user notified gen=%s message_id=%s",
            gen.id, getattr(message, "message_id", None),
        )
        return True
    except Exception as exc:
        logger.warning(
            "Neironych failed video notification deferred gen=%s error=%s",
            gen.id, type(exc).__name__,
        )
        return False
    finally:
        await bot.session.close()


async def _notify_neironych_video_reconciliation_in_bot(*, user: User, gen) -> bool:
    """Compatibility guard: intermediate recovery never sends a customer message."""
    logger.debug("Skipped intermediate video notice gen=%s", getattr(gen, "id", None))
    return False


async def _deliver_pending_neironych_video_notice(session: AsyncSession, gen_id: int) -> bool:
    """Claim + send + acknowledge the durable notice; no money or provider POST."""
    claim = await repo.claim_neironych_video_notice(session, gen_id)
    if claim is None:
        return False
    if claim.kind == "reconciliation":
        # Also guard legacy/in-flight claims before user lookup or Telegram IO.
        # Suppression is token-checked, so a newly queued result is never lost.
        await repo.suppress_claimed_neironych_review_notice(session, gen_id, claim.token)
        return False
    delivered = False
    try:
        user = await repo.get_user_by_id(session, claim.generation.user_id)
        await session.commit()  # Do not keep a DB transaction open during Telegram I/O.
        if user is not None:
            if claim.kind == "done":
                send = _notify_reconciled_video_result_in_bot(
                    user=user, gen=claim.generation,
                )
            else:
                send = _notify_reconciled_video_failure_in_bot(
                    user=user, gen=claim.generation,
                )
            # The same bound applies to foreground/history and scheduler sends.
            # It must be shorter than the validated notice lease.
            delivered = await asyncio.wait_for(
                send, timeout=settings.NEIRONYCH_VIDEO_RECONCILE_TIMEOUT_SECONDS,
            )
        else:
            logger.warning("Neironych video notice user missing gen=%s", gen_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Neironych video notice send failed gen=%s", gen_id)
    finally:
        try:
            await repo.complete_neironych_video_notice(
                session, gen_id, claim.token, delivered=delivered,
            )
        except Exception:
            logger.exception("Neironych video notice receipt persistence failed gen=%s", gen_id)
    logger.info(
        "Neironych video notification receipt gen=%s kind=%s attempt=%s delivered=%s",
        gen_id, claim.kind, claim.attempt, delivered,
    )
    return delivered


async def _notify_direct_image_result_in_bot(
    *,
    user: User,
    gen,
    result_urls: list[str],
    surface: str = "miniapp",
) -> None:
    if not result_urls or not _direct_result_should_notify_bot(gen, surface=surface):
        return

    tg_id = telegram_recipient_id(user)
    if not tg_id:
        return

    bot = Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    try:
        caption = (
            "✅ <b>Готово!</b>\n\n"
            + (f"🖼️ <b>Вариантов:</b> {len(result_urls)}\n\n" if len(result_urls) > 1 else "")
            + "🎨 <b>Серия активна.</b>\n"
            + "Теперь просто отправляй новый текст или фото — настройки сохранятся."
        )

        deliveries = []
        if len(result_urls) > 1:
            group_delivery = await send_image_group_to_chat(
                bot=bot,
                chat_id=tg_id,
                result_urls=result_urls,
                generation_prefix=gen.id,
                caption=caption,
                log_prefix="miniapp-direct-image-group",
                stop_on_forbidden=True,
            )
            if group_delivery.delivered:
                deliveries = [group_delivery]
            else:
                for idx, url in enumerate(result_urls):
                    delivery = await send_image_to_chat(
                        bot=bot,
                        chat_id=tg_id,
                        result_url=url,
                        generation_id=f"{gen.id}_{idx + 1}",
                        caption=caption if idx == 0 else None,
                        log_prefix="miniapp-direct-image-result",
                        stop_on_forbidden=True,
                    )
                    deliveries.append(delivery)
                    if not delivery.delivered:
                        logger.warning("Failed to send miniapp direct image user=%s gen=%s idx=%s", tg_id, gen.id, idx)
        else:
            delivery = await send_image_to_chat(
                bot=bot,
                chat_id=tg_id,
                result_url=result_urls[0],
                generation_id=f"{gen.id}_1",
                caption=caption,
                log_prefix="miniapp-direct-image-result",
                stop_on_forbidden=True,
            )
            deliveries = [delivery]
            if not delivery.delivered:
                logger.warning("Failed to send miniapp direct image user=%s gen=%s", tg_id, gen.id)

        preview_fallback_used = any(item.mode == "document" for item in deliveries)
        preview_delivered = any(item.delivered for item in deliveries)
        original_delivery_ok = True
        await bot.send_message(
            chat_id=tg_id,
            text=(
                "📎 <b>Оригиналы ниже файлами</b> — можно скачать без сжатия."
                if not preview_fallback_used
                else "📎 <b>Telegram не принял часть превью как фото.</b> Ниже дублирую оригиналы файлами без потери качества."
            ),
        )
        for idx, url in enumerate(result_urls):
            sent = await send_original_document_to_chat(
                bot=bot,
                chat_id=tg_id,
                result_url=url,
                generation_id=f"{gen.id}_{idx + 1}",
                caption=(f"Исходник {idx + 1}/{len(result_urls)}" if len(result_urls) > 1 else "Исходник"),
                log_prefix="miniapp-direct-source-document",
                stop_on_forbidden=True,
            )
            if not sent:
                original_delivery_ok = False
                logger.warning("Failed to send miniapp direct source user=%s gen=%s idx=%s", tg_id, gen.id, idx)

        if not preview_delivered or not original_delivery_ok:
            await bot.send_message(
                chat_id=tg_id,
                text=(
                    "✅ <b>Результат готов.</b>\n\n"
                    "Telegram не принял часть файлов, поэтому оставляю прямую ссылку:\n"
                    f"{chr(10).join(result_urls)}"
                ),
            )

        prompt_actions_allowed = _direct_result_prompt_actions_allowed(gen)
        await bot.send_message(
            chat_id=tg_id,
            text="Что делаем дальше?",
            reply_markup=image_session_kb(
                gen.id,
                prompt=getattr(gen, "prompt", None) if prompt_actions_allowed else None,
                allow_publish=not bool(getattr(gen, "source_feed_gen_id", None)),
                allow_copy_prompt=prompt_actions_allowed,
            ),
        )
    except TelegramForbiddenError:
        # Keep the canonical result in the Mini App; sending a second format
        # to a blocked chat cannot help and is not a storage failure.
        logger.info("Mini App direct result delivery blocked gen=%s", getattr(gen, "id", None))
    except TelegramBadRequest as exc:
        logger.warning("Failed to notify miniapp direct result user=%s gen=%s: %s", tg_id, getattr(gen, "id", None), exc)
    except Exception as exc:
        logger.warning("Unexpected miniapp direct result notify error user=%s gen=%s: %s", tg_id, getattr(gen, "id", None), exc)
    finally:
        await bot.session.close()


def _neironych_video_status_is_background_only(gen) -> bool:
    """Don't block Mini App/website GET responses on paid provider I/O.

    Background reconciliation owns the status GET, media download, settlement
    and durable notification. Other video providers retain existing behavior.
    """
    return bool(
        gen
        and gen.gen_type == GenerationType.video
        and video_service.neironych_seedance_runtime.is_task_id(
            provider_task_id(str(getattr(gen, "task_id", None) or ""))
        )
    )


async def _reconcile_user_active_generations(session: AsyncSession, user_id: int) -> None:
    if session.__class__.__module__.startswith('unittest.mock'):
        return

    try:
        active_gens = await repo.get_user_active_generations(session, user_id)
    except Exception as exc:
        logger.debug('Skip active generation reconcile for user=%s: %s', user_id, exc)
        return

    for gen in active_gens:
        if _neironych_video_status_is_background_only(gen):
            continue
        await _reconcile_generation_status(session, gen)


def _is_supported_reference_image(data: bytes, content_type: str | None) -> bool:
    content = (content_type or "").lower()
    if content and not content.startswith("image/"):
        return False
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or (data.startswith(b"RIFF") and b"WEBP" in data[:16])
    )


def _is_supported_photo_prompt_image(data: bytes, content_type: str | None) -> bool:
    return _is_supported_reference_image(data, content_type) or data.startswith((b"GIF87a", b"GIF89a"))


def _url_has_safe_public_shape(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    if not parsed.hostname:
        return False

    host = parsed.hostname.strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return ip.is_global


async def _resolve_public_host(hostname: str, port: int | None) -> None:
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            hostname,
            port,
            proto=socket.IPPROTO_TCP,
        )
    except socket.gaierror as exc:
        raise HTTPException(status_code=422, detail="Reference URL host cannot be resolved") from exc

    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise HTTPException(status_code=422, detail="Reference URL host resolved to an invalid address")
        if not ip.is_global:
            raise HTTPException(status_code=422, detail="Reference URL host is not public")


async def _validate_fetchable_public_url(url: str) -> None:
    if not _url_has_safe_public_shape(url):
        raise HTTPException(status_code=422, detail="Reference URL must be a public HTTP(S) URL")
    parsed = urlparse(url)
    await _resolve_public_host(parsed.hostname or "", parsed.port)


async def _data_uri_from_url(url: str) -> str:
    current_url = url
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            for _ in range(MAX_REFERENCE_REDIRECTS + 1):
                await _validate_fetchable_public_url(current_url)
                async with client.stream("GET", current_url, follow_redirects=False) as resp:
                    if 300 <= resp.status_code < 400:
                        location = resp.headers.get("location")
                        if not location:
                            raise HTTPException(status_code=422, detail="Reference URL redirect has no location")
                        current_url = urljoin(str(resp.url), location)
                        continue

                    resp.raise_for_status()
                    content_type = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if not content_type.startswith("image/"):
                        raise HTTPException(status_code=422, detail="Reference URL must point to an image")

                    content_length = resp.headers.get("content-length")
                    if content_length and int(content_length) > MAX_REFERENCE_IMAGE_BYTES:
                        raise HTTPException(status_code=413, detail="Reference image is too large")

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_REFERENCE_IMAGE_BYTES:
                            raise HTTPException(status_code=413, detail="Reference image is too large")
                        chunks.append(chunk)

                    data = b"".join(chunks)
                    if not _is_supported_reference_image(data, content_type):
                        raise HTTPException(status_code=422, detail="Reference URL must point to a JPEG, PNG or WebP image")
                    return f"data:{content_type};base64,{base64.b64encode(data).decode()}"
            raise HTTPException(status_code=422, detail="Reference URL has too many redirects")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to fetch reference image: {exc}") from exc


def _mj_catalog_item(mc: Any) -> MidjourneyCatalogItem:
    raw_gen_type = getattr(mc, "gen_type", None)
    gen_type = getattr(raw_gen_type, "value", raw_gen_type)
    if not gen_type:
        gen_type = "video" if mc.model_key in _MJ_VIDEO_MODELS else "image"
    return MidjourneyCatalogItem(
        key=mc.model_key,
        display_name=_friendly_model_name(mc.model_key, mc.display_name),
        credits=float(mc.credits),
        gen_type=str(gen_type),
        available_in_studio=mc.model_key in (_MJ_STUDIO_IMAGE_MODELS | _MJ_VIDEO_MODELS),
    )


def _normalize_public_urls(*urls: str | None) -> list[str]:
    normalized: list[str] = []
    for raw in urls:
        if not raw:
            continue
        if raw.startswith("blob:") or not _url_has_safe_public_shape(raw):
            raise HTTPException(status_code=422, detail="Invalid reference URL — upload the image first")
        normalized.append(raw)
    return normalized


def _normalize_mode(requested_mode: str | None, supported_modes: list[str]) -> str:
    if not supported_modes:
        return requested_mode or "text"
    if requested_mode in supported_modes:
        return requested_mode
    if len(supported_modes) == 1:
        return supported_modes[0]
    raise HTTPException(
        status_code=422,
        detail=f"Unsupported mode for selected model. Allowed: {', '.join(supported_modes)}",
    )


def _normalize_choice(
    value: str | None,
    allowed: list[str],
    *,
    field_name: str,
    default: str | None = None,
) -> str | None:
    if not allowed:
        return None
    if value is None:
        return default or allowed[0]
    if value not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported {field_name} for selected model. Allowed: {', '.join(allowed)}",
        )
    return value


def _normalize_int_choice(
    value: int | None,
    allowed: list[int],
    *,
    field_name: str,
    default: int | None = None,
) -> int:
    if not allowed:
        return value if value is not None else (default or 0)
    if value is None:
        return default if default is not None else allowed[0]
    if value not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported {field_name} for selected model. Allowed: {', '.join(str(item) for item in allowed)}",
        )
    return value


def _normalize_video_resolution(model_key: str, resolution: str | None) -> str | None:
    if resolution is None:
        return None
    if model_key == "kling-3.0/video":
        aliases = {
            "2K": "pro",
            "720p": "std",
            "1080p": "pro",
            "2160p": "4K",
        }
        return aliases.get(resolution, resolution)
    if model_key == "kling-3.0/motion-control":
        aliases = {
            "std": "720p",
            "pro": "1080p",
            "2K": "1080p",
            "4K": "1080p",
        }
        return aliases.get(resolution, resolution)
    if model_key == GEMINI_OMNI_VIDEO_MODEL:
        try:
            return normalize_gemini_omni_resolution(resolution)
        except ValueError:
            return resolution
    return resolution


def _normalize_image_request(
    *,
    model_key: str,
    reference_urls: list[str],
    aspect_ratio: str | None,
    quality: str | None,
) -> tuple[str | None, str]:
    caps: dict[str, Any] = IMAGE_CAPS.get(model_key, {})
    modes = caps.get("modes", ["text"])
    has_reference = bool(reference_urls)

    if has_reference and "image" not in modes:
        raise HTTPException(status_code=422, detail="Selected model does not support reference images")
    if not has_reference and "text" not in modes:
        raise HTTPException(status_code=422, detail="Selected model requires at least one reference image")

    ratio_modes = caps.get("aspect_ratio_modes", modes)
    allowed_ratios = caps.get("aspect_ratios", [])
    normalized_ratio = aspect_ratio
    if allowed_ratios:
        uses_ratio = ("image" if has_reference else "text") in ratio_modes
        if uses_ratio:
            normalized_ratio = _normalize_choice(
                aspect_ratio,
                allowed_ratios,
                field_name="aspect_ratio",
            )
        else:
            normalized_ratio = None

    quality_options = [value for value, _label in caps.get("quality_options", [])]
    normalized_quality = quality or "basic"
    if quality_options:
        legacy_quality_aliases = {
            "basic": "1K" if model_key in MULTI_IMAGE_MODELS else "2K" if "2K" in quality_options else quality_options[0],
            "high": "4K" if "4K" in quality_options else quality_options[-1],
        }
        normalized_quality = legacy_quality_aliases.get(normalized_quality, normalized_quality)
        # Legacy trend tags are lowercased by the tag resolver. Resolve only
        # known quality choices case-insensitively before price lookup.
        normalized_quality = {value.casefold(): value for value in quality_options}.get(
            str(normalized_quality).casefold(), normalized_quality,
        )
        normalized_quality = str(
            _normalize_choice(
                normalized_quality,
                quality_options,
                field_name="quality",
                default=quality_options[0],
            )
        )
        normalized_quality = str(
            normalize_quality_for_aspect_ratio(model_key, normalized_ratio, normalized_quality) or normalized_quality
        )

    return normalized_ratio, normalized_quality


def _normalize_video_request(
    *,
    model_key: str,
    mode: str,
    duration: int,
    aspect_ratio: str | None,
    resolution: str | None,
    image_url: str | None,
    reference_urls: list[str] | None,
    video_url: str | None = None,
    video_start: float | None = None,
    video_end: float | None = None,
    audio_ids: list[str] | None = None,
    character_ids: list[str] | None = None,
    seed: int | None = None,
    grok_mode: str | None = None,
) -> dict[str, Any]:
    caps: dict[str, Any] = VIDEO_CAPS.get(model_key, {})
    supported_modes = caps.get("modes", ["text"])
    normalized_mode = _normalize_mode(mode, supported_modes)
    from api.wan30_contract import WAN30_MODELS
    is_wan30 = model_key in WAN30_MODELS
    all_refs = (
        _normalize_public_urls(image_url, *(reference_urls or []))
        if normalized_mode == "image" or (is_wan30 and (image_url or reference_urls))
        else []
    )
    if is_wan30:
        # Composer repeats image_url in reference_urls. Duplicates must not
        # use up slots before the supplier-bound input is deduplicated.
        all_refs = list(dict.fromkeys(all_refs))
    max_refs = int(caps.get("max_refs", 1) or 1)
    if len(all_refs) > max_refs:
        raise HTTPException(status_code=422, detail=f"Model supports at most {max_refs} reference image(s)")
    normalized_image_url: str | list[str] | None
    if all_refs:
        normalized_image_url = all_refs[0] if len(all_refs) == 1 else all_refs
    elif normalized_mode == "image":
        raise HTTPException(status_code=422, detail="Selected mode requires image_url")
    else:
        normalized_image_url = None

    normalized_video_url: str | None = None
    if video_url:
        if "video" not in supported_modes:
            raise HTTPException(status_code=422, detail="Selected model does not support video input")
        video_urls = _normalize_public_urls(video_url)
        normalized_video_url = video_urls[0] if video_urls else None
    if normalized_mode == "video" and not normalized_video_url:
        raise HTTPException(status_code=422, detail="Selected mode requires video_url")

    duration_input = None if model_key == GEMINI_OMNI_VIDEO_MODEL and duration == 5 else duration
    if is_wan30:
        # Provider allows every integer second from 2 to 30. Keep the
        # visible presets compact, but do not artificially reject 4/7/17s.
        if type(duration) is not int or not 2 <= duration <= 30:
            raise HTTPException(status_code=422, detail="Wan duration must be 2–30 seconds")
        normalized_duration = duration
    else:
        normalized_duration = _normalize_int_choice(
            duration_input,
            caps.get("duration_options", []),
            field_name="duration",
            default=None if model_key == GEMINI_OMNI_VIDEO_MODEL else duration,
        )
    normalized_resolution_input = _normalize_video_resolution(model_key, resolution)
    normalized_resolution = _normalize_choice(
        normalized_resolution_input,
        caps.get("resolutions", []) if caps.get("has_resolution") else [],
        field_name="resolution",
    )
    aspect_ratio_allowed = caps.get("aspect_ratios", [])
    aspect_ratio_min_refs = int(caps.get("aspect_ratio_min_refs", 0) or 0)
    if aspect_ratio_min_refs and normalized_mode == "image" and len(all_refs) < aspect_ratio_min_refs:
        aspect_ratio_allowed = []
    normalized_aspect_ratio = _normalize_choice(
        aspect_ratio,
        aspect_ratio_allowed,
        field_name="aspect_ratio",
    )
    mode_options = caps.get("mode_options", [])
    normalized_grok_mode = grok_mode or "normal"
    if mode_options:
        normalized_grok_mode = str(
            _normalize_choice(
                normalized_grok_mode,
                mode_options,
                field_name="mode option",
                default="normal" if "normal" in mode_options else mode_options[0],
            )
        )
    else:
        normalized_grok_mode = "normal"

    normalized_audio_ids: list[str] = []
    normalized_character_ids: list[str] = []
    normalized_seed: int | None = None
    if model_key == GEMINI_OMNI_VIDEO_MODEL:
        try:
            normalized_audio_ids = normalize_gemini_omni_ids(
                audio_ids,
                max_items=GEMINI_OMNI_MAX_AUDIO_IDS,
                field_name="audio_ids",
            )
            normalized_character_ids = normalize_gemini_omni_ids(
                character_ids,
                max_items=GEMINI_OMNI_MAX_CHARACTER_IDS,
                field_name="character_ids",
            )
            normalized_seed = normalize_gemini_omni_seed(seed)
            validate_gemini_omni_media_slots(
                image_count=len(all_refs),
                video_count=1 if normalized_video_url else 0,
                character_count=len(normalized_character_ids),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    elif model_key == SEEDANCE25_MODEL_KEY:
        normalized_audio_ids = list(dict.fromkeys(
            token for token in (audio_ids or [])
            if token != f"__apix_seedance25:video_ref={normalized_video_url}"
        ))
        if character_ids or seed is not None:
            raise HTTPException(status_code=422, detail="Unsupported video controls for selected model")
    elif is_wan30:
        if audio_ids or character_ids:
            raise HTTPException(status_code=422, detail="Unsupported Gemini Omni controls for Wan")
        normalized_seed = seed
    elif audio_ids or character_ids or seed is not None:
        raise HTTPException(status_code=422, detail="Gemini Omni extras are not supported by selected model")

    start = float(video_start or 0)
    end = video_end
    if normalized_video_url and model_key == GEMINI_OMNI_VIDEO_MODEL:
        end = float(end if end is not None else min(normalized_duration or 10, 10))
        if end <= start:
            raise HTTPException(status_code=422, detail="video_end must be greater than video_start")
        if end - start > 10:
            raise HTTPException(status_code=422, detail="Gemini Omni video trim must be 10 seconds or shorter")

    return {
        "mode": normalized_mode,
        "duration": normalized_duration,
        "aspect_ratio": normalized_aspect_ratio,
        "resolution": normalized_resolution,
        "image_url": normalized_image_url,
        "reference_video_url": normalized_video_url,
        "video_start": start if normalized_video_url else None,
        "video_end": end if normalized_video_url else None,
        "audio_ids": normalized_audio_ids,
        "character_ids": normalized_character_ids,
        "seed": normalized_seed,
        "grok_mode": normalized_grok_mode,
    }


def _is_per_second_video_model(caps: dict[str, Any]) -> bool:
    return caps.get("billing_mode") == "per_second"


def _video_total_credits(duration: int, rate_or_flat: float, *, is_per_second: bool) -> float:
    if is_per_second:
        return rate_or_flat * duration
    return rate_or_flat


async def _video_reference_price(
    normalized: dict[str, Any], caps: dict[str, Any], rate_or_flat: float,
) -> tuple[VideoSeconds, float]:
    per_second = _is_per_second_video_model(caps)
    try:
        seconds = await measured_video_seconds(normalized, per_second=per_second)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        logger.warning("Video reference pricing probe failed type=%s", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="Не удалось проверить длительность видеореференса; кредиты не списаны.",
        ) from exc
    return seconds, round(_video_total_credits(
        seconds.billable, float(rate_or_flat), is_per_second=per_second,
    ), 6)


def _require_video_price_confirmation(quoted: float | None, total: float, seconds: VideoSeconds) -> None:
    if seconds.reference_count and (quoted is None or round(float(quoted), 6) != round(total, 6)):
        raise HTTPException(
            status_code=409,
            detail="Цена видео изменилась или не подтверждена. Проверь стоимость и подтверди запуск ещё раз.",
        )


async def _video_model_rate_info(
    session: AsyncSession,
    model_key: str,
    caps: dict[str, Any],
    fallback_credits: float,
) -> tuple[bool, float | None]:
    is_per_second = _is_per_second_video_model(caps)
    if not is_per_second:
        return False, None

    resolutions = caps.get("resolutions") or []
    reference_resolution = resolutions[0] if resolutions else None
    variant_cost = await repo.resolve_video_model_cost(session, model_key, resolution=reference_resolution)
    credits_per_sec = variant_cost.credits if variant_cost else fallback_credits
    return True, float(credits_per_sec)


async def _resolve_video_price_table(
    session: AsyncSession,
    model_key: str,
    caps: dict[str, Any],
    fallback_credits: float,
) -> dict[str, dict[int, float]]:
    static_table = caps.get("price_table") or {}
    if static_table:
        return {
            str(resolution): {int(duration): float(price) for duration, price in prices.items()}
            for resolution, prices in static_table.items()
        }

    if not _is_per_second_video_model(caps):
        return {}

    durations = [
        int(duration)
        for duration in caps.get("duration_options", [])
        if int(duration or 0) > 0
    ]
    if not durations:
        return {}

    resolutions = [str(item) for item in (caps.get("resolutions") or [])]
    if not resolutions:
        resolutions = [""]

    table: dict[str, dict[int, float]] = {}
    for resolution in resolutions:
        lookup_resolution = resolution or None
        try:
            variant_cost = await repo.resolve_video_model_cost(
                session,
                model_key,
                resolution=lookup_resolution,
            )
        except Exception as exc:
            logger.warning(
                "Failed to resolve video price model=%s resolution=%s: %s",
                model_key,
                lookup_resolution,
                exc,
            )
            variant_cost = None
        rate = float(getattr(variant_cost, "credits", fallback_credits) or fallback_credits)
        table[resolution] = {duration: rate * duration for duration in durations}
    return table


# ── schemas ───────────────────────────────────────────────────────────────────

class UserProfile(BaseModel):
    # Studio availability is separate from server-authorized administrative rights.
    miniapp_ux2_available: bool = False
    is_admin: bool = False
    id: int
    tg_id: int
    username: str | None
    full_name: str | None
    photo_url: str | None = None
    credits: float
    referral_code: str
    referral_link: str
    referral_balance: float
    referral_withdraw_min_rub: float
    language: str = "ru"


class MidjourneyCatalogItem(BaseModel):
    key: str
    display_name: str
    credits: float
    gen_type: str
    available_in_studio: bool = False


class ModelInfo(BaseModel):
    auto_route_by_inputs: bool = False
    key: str
    display_name: str
    credits: float
    modes: list[str]
    aspect_ratios: list[str]
    aspect_ratio_modes: list[str] = Field(default_factory=list)
    aspect_ratio_min_refs: int = 0
    quality_options: list[dict[str, str]]
    quality_prices: dict[str, float] = Field(default_factory=dict)
    max_refs: int = 1
    max_refs_with_video: int | None = Field(default=None, ge=0)
    counts: list[int]
    price_per_output: bool = False
    repeat_max_refs: int | None = None
    submission_timeout_ms: int | None = None
    has_quality: bool
    is_per_second: bool = False
    credits_per_sec: float | None = None
    durations: list[int] = []
    resolutions: list[str] = []
    motion_controls: list[str] = []
    mode_options: list[str] = []
    supports_video_input: bool = False
    requires_video_input: bool = False
    requires_reference_images: bool = False
    duration_from_source: bool = False
    max_audio_ids: int = 0
    max_character_ids: int = 0
    has_seed: bool = False
    video_input_prices: dict[str, float] = Field(default_factory=dict)
    price_table: dict[str, dict[int, float]] = Field(default_factory=dict)


class GenerationOut(BaseModel):
    id: int
    model: str
    gen_type: str
    prompt: str
    prompt_hidden: bool = False
    prompt_actions_allowed: bool = True
    curated_trend_id: int | None = None
    source_feed_gen_id: int | None = None
    status: str
    error: str | None = None
    result_url: str | None
    preview_url: str | None = None
    credits_spent: float
    created_at: str
    is_public_feed: bool = False
    is_prompt_library: bool = False
    remixes: int | None = None
    result_urls: list[str] = Field(default_factory=list)
    preview_urls: list[str] = Field(default_factory=list)


class ImageGenRequest(BaseModel):
    model: str
    prompt: str = Field(..., min_length=1, max_length=4000)
    prompt_id: int | None = None
    aspect_ratio: str | None = None
    quality: str = "basic"
    count: int = Field(default=1, ge=1, le=6)
    reference_url: str | None = None
    reference_urls: list[str] = []
    trend_user_values: dict[str, str] = Field(default_factory=dict, max_length=6)


class VideoGenRequest(BaseModel):
    model: str
    happywan: HappyWanInput | None = None
    happywan_owner_id: int | None = Field(default=None, strict=True, gt=0)
    kling4: Kling4Input | None = None
    intent_id: str | None = None
    # Model-specific validation happens after prompt_id resolution. Keep the DTO
    # wide enough for Seedance 2.5, whose KIE contract accepts 30k characters.
    prompt: str = Field(..., max_length=30000)
    prompt_id: int | None = None
    mode: str = "text"                    # "text" | "image" | "video"
    duration: int = Field(default=5, ge=1, le=30)
    aspect_ratio: str | None = None
    resolution: str | None = None
    image_url: str | None = None
    reference_urls: list[str] = []
    video_url: str | None = None
    video_start: float = Field(default=0, ge=0)
    video_end: float | None = None
    audio_ids: list[str] = []
    character_ids: list[str] = []
    seed: int | None = None
    grok_mode: str = "normal"
    # Wan3: sensible defaults; extra materials live behind Advanced settings.
    wan_audio: bool = True
    wan_nsfw_checker: bool = True
    wan_reference_audio_urls: list[str] = Field(default_factory=list, max_length=5)
    wan_reference_video_urls: list[str] = Field(default_factory=list, max_length=5)
    wan_reference_file_urls: list[str] = Field(default_factory=list, max_length=1)
    wan_reference_link_urls: list[str] = Field(default_factory=list, max_length=1)
    wan_first_frame_url: str | None = None
    wan_last_frame_url: str | None = None
    quoted_credits: float | None = Field(default=None, ge=0)
    trend_user_values: dict[str, str] = Field(default_factory=dict, max_length=6)

    @field_validator("duration", mode="before")
    @classmethod
    def strict_kling4_duration(cls, value, info):
        if info.data.get("model") in KLING4_MODELS and type(value) is not int:
            raise ValueError("Kling 4 duration must be an integer")
        return value


class FeedRemixRequest(BaseModel):
    model: str
    idempotency_key: str | None = Field(
        default=None, min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$",
    )
    change_request: str = Field(default="", max_length=800)
    mode: str = "text"                    # "text" | "image"
    duration: int = Field(default=5, ge=2, le=30)
    duration_override: int | None = Field(default=None, strict=True, ge=1, le=30)
    aspect_ratio: str | None = None
    resolution: str | None = None
    aspect_ratio_override: str | None = None
    resolution_override: str | None = None
    image_url: str | None = None
    source_image_url: str | None = None
    reference_urls: list[str] = []
    video_url: str | None = None
    video_start: float = Field(default=0, ge=0)
    video_end: float | None = None
    audio_ids: list[str] = []
    character_ids: list[str] = []
    seed: int | None = None
    grok_mode: str = "normal"
    quoted_credits: float | None = Field(default=None, ge=0)
    quality: str = "basic"
    count: int = Field(default=1, ge=1, le=6)




class PromptImproveRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=4000)
    kind: str = "image"


class PromptSubmitRequest(BaseModel):
    title: str = Field(..., min_length=3, max_length=120)
    description: str = Field(default="", max_length=500)
    prompt_text: str = Field(..., min_length=10, max_length=4000)
    category: str = "other"


class MusicGenRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=5000)
    instrumental: bool = False
    model: str | None = None
    title: str | None = Field(default=None, max_length=100)
    style: str | None = Field(default=None, max_length=1000)
    voice_record_id: int | None = Field(default=None, ge=1)
    quoted_credits: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class SunoVoiceOut(BaseModel):
    id: int
    name: str
    description: str | None = None
    style: str | None = None
    source_audio_url: str
    validate_phrase: str | None = None
    provider_voice_id: str | None = None
    status: str
    error: str | None = None
    language: str = "en"
    vocal_start_s: float = 0.0
    vocal_end_s: float = 10.0
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_voice(cls, voice: Any) -> "SunoVoiceOut":
        return cls(
            id=int(getattr(voice, "id", 0)),
            name=str(getattr(voice, "name", "") or ""),
            description=getattr(voice, "description", None),
            style=getattr(voice, "style", None),
            source_audio_url=str(getattr(voice, "source_audio_url", "") or ""),
            validate_phrase=getattr(voice, "validate_phrase", None),
            provider_voice_id=getattr(voice, "voice_id", None),
            status=str(getattr(voice, "status", "") or ""),
            error=(
                "Не удалось подготовить голос. Попробуй ещё раз."
                if getattr(voice, "status", None) == SUNO_VOICE_STATUS_FAILED else None
            ),
            language=str(getattr(voice, "language", "en") or "en"),
            vocal_start_s=float(getattr(voice, "vocal_start_s", 0) or 0),
            vocal_end_s=float(getattr(voice, "vocal_end_s", 10) or 10),
            created_at=(getattr(voice, "created_at", None) or "").isoformat()
            if getattr(voice, "created_at", None)
            else "",
            updated_at=(getattr(voice, "updated_at", None) or "").isoformat()
            if getattr(voice, "updated_at", None)
            else "",
        )


class TopupRequest(BaseModel):
    plan_key: str


class AssistantChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    history: list[dict[str, str]] = Field(default_factory=list)


class AssistantChatResponse(BaseModel):
    reply: str


class LanguageRequest(BaseModel):
    language: str = Field(..., pattern="^(ru|en)$")


class ProfilePhotoRequest(BaseModel):
    photo_url: str | None = Field(default=None, max_length=2048)


class ReferralChildOut(BaseModel):
    id: int
    username: str | None
    full_name: str | None
    generations_count: int
    paid_rub: float


class ReferralCommissionOut(BaseModel):
    id: int
    transaction_id: int
    payer_user_id: int
    payer_username: str | None
    payer_full_name: str | None
    level: int
    rate: float
    payment_amount_rub: float
    amount_rub: float
    balance_after_rub: float
    event_type: str
    provider: str
    created_at: str


class ReferralWithdrawalOut(BaseModel):
    id: int
    amount_rub: float
    amount_credits: float | None = None
    payout_details: str
    status: str
    created_at: str


class ReferralStatsOut(BaseModel):
    referral_code: str
    referral_link: str
    bonus_l1_credits: float
    commission_l1: float
    commission_l2: float
    commission_l3: float
    withdraw_min_rub: float
    withdraw_min_credits: float | None = None
    exchange_min_rub: float | None = None
    exchange_rate_rub_per_credit: float | None = None
    counts: dict[str, int]
    balance: dict[str, float]
    feed_remix_reward_rub: float
    children: dict[str, list[ReferralChildOut]]
    commission_ledger: list[ReferralCommissionOut]
    withdrawals: list[ReferralWithdrawalOut]


class ReferralWithdrawalRequestIn(BaseModel):
    amount_rub: float = Field(..., gt=0)
    payout_details: str = Field(..., min_length=5, max_length=500)


class ReferralExchangeRequestIn(BaseModel):
    amount_rub: float = Field(..., gt=0)


class TelegramLoginRequest(BaseModel):
    id: int
    first_name: str | None = None
    last_name: str | None = None
    username: str | None = None
    photo_url: str | None = None
    auth_date: int
    hash: str


# ── user ─────────────────────────────────────────────────────────────────────

def _credits_out(value: float | int | None) -> float:
    return round(float(value or 0), 2)


def _user_profile(user: User) -> UserProfile:
    return UserProfile(
        miniapp_ux2_available=True,
        is_admin=_is_admin_user(user),
        id=user.id,
        tg_id=user.tg_id,
        username=user.username,
        full_name=user.full_name,
        photo_url=getattr(user, "photo_url", None),
        credits=_credits_out(user.credits),
        referral_code=user.referral_code,
        referral_link=_telegram_start_link(user.referral_code),
        referral_balance=_credits_out(user.referral_balance),
        referral_withdraw_min_rub=settings.REFERRAL_WITHDRAW_MIN_RUB,
        language=getattr(user, "language", "ru") or "ru",
    )


@router.get("/theme/winter")
async def get_public_winter_theme(response: Response, session: AsyncSession = Depends(get_session)) -> dict:
    """Only the public appearance flag; no administrative metadata."""
    from core.winter_theme import get_winter_theme

    response.headers["Cache-Control"] = "no-store"
    return {"enabled": (await get_winter_theme(session))["enabled"]}


@router.get("/auth/config")
async def web_auth_config() -> dict[str, str]:
    """Public auth config for the standalone website."""
    return {"bot_username": _telegram_bot_username()}


@router.post("/auth/telegram-login")
async def web_telegram_login(
    body: TelegramLoginRequest,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Login for the standalone website via Telegram Login Widget."""
    payload = body.model_dump()
    tg_user = verify_telegram_login_data(payload)
    first_name = str(tg_user.get("first_name") or "").strip()
    last_name = str(tg_user.get("last_name") or "").strip()
    full_name = " ".join(part for part in (first_name, last_name) if part).strip() or None
    username = str(tg_user.get("username") or "").strip() or None

    user = await repo.get_user_by_tg_id(session, int(tg_user["id"]))
    if not user:
        user = await repo.create_user(
            session,
            tg_id=int(tg_user["id"]),
            username=username,
            full_name=full_name,
            welcome_credits=settings.WELCOME_BONUS_CREDITS,
        )
    if user.is_banned:
        raise HTTPException(status_code=403, detail="User is banned")

    return {
        "token": create_web_auth_token(user.tg_id),
        "token_type": "web",
        "expires_in": 30 * 24 * 60 * 60,
        "user": _user_profile(user).model_dump(),
    }


@router.get("/me", response_model=UserProfile)
async def get_me(user: User = Depends(get_miniapp_user)) -> UserProfile:
    """Current user profile with balance."""
    return _user_profile(user)


@router.get("/studio/preview")
async def admit_lilac_studio(
    response: Response,
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Admit an authenticated user to the standard Studio UI.

    Shared generation/payment endpoints retain their existing authorization.
    The query string and browser storage are never authorization inputs.
    """
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "X-Telegram-Init-Data, X-Web-Auth-Token"
    logger.info("lilac_studio_admitted actor=%s ui_version=3", user.id)
    return {"allowed": True, "ui_version": 3}


@router.get("/me/feed")
async def get_my_feed(
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> list[dict]:
    """Current user's public image/video feed posts.

    NOTE (parity): unlike /history, this stays a bounded window (max 1000):
    feed cards join user/session/remix metadata and are heavy, and the "Мои"
    tab re-fetches on every selection. Paging beyond that needs cursor
    pagination, not offset.
    """
    cards = await repo.get_user_feed_generations(session, user.id, limit=limit, offset=offset)
    return [_feed_card_out(card, user) for card in cards]


@router.post("/me/photo", response_model=UserProfile)
async def set_me_photo(
    body: ProfilePhotoRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> UserProfile:
    """Save a profile photo uploaded by the current user."""
    photo_url = (body.photo_url or "").strip() or None
    if photo_url and (not photo_url.startswith("http") or not public_url_is_available(photo_url)):
        raise HTTPException(status_code=422, detail="Invalid profile photo URL")
    updated = await repo.set_user_photo_url(session, user.id, photo_url)
    return _user_profile(updated or user)


@router.post("/assistant", response_model=AssistantChatResponse)
async def miniapp_assistant(
    body: AssistantChatRequest,
    user: User = Depends(get_miniapp_user),
) -> AssistantChatResponse:
    """Assistant chat inside the mini app, backed by the same assistant as the bot."""
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=422, detail="Message cannot be empty")

    history: list[dict[str, str]] = []
    for item in body.history[-10:]:
        role = str(item.get("role", "")).strip()
        content = str(item.get("content", "")).strip()
        if role in {"user", "assistant"} and content:
            history.append({"role": role, "content": content[:4000]})
    history.append({"role": "user", "content": message})

    try:
        reply = await generate_assistant_reply(history, admin_mode=_is_admin_user(user))
    except Exception as exc:  # pragma: no cover - external LLM/network failure
        logger.exception("Mini-app assistant failed: %s", exc)
        raise HTTPException(status_code=502, detail="Assistant service error") from exc
    return AssistantChatResponse(reply=reply)


@router.post("/settings/language")
async def miniapp_set_language(
    body: LanguageRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict[str, str]:
    await repo.set_user_language(session, user.id, body.language)
    return {"language": body.language}


@router.get("/referrals", response_model=ReferralStatsOut)
async def miniapp_referrals(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> ReferralStatsOut:
    l1, l2, l3 = await repo.count_user_referrals(session, user.id)
    snapshot = await repo.get_user_referral_balance_snapshot(session, user.id)
    feed_reward = await repo.get_user_feed_remix_reward_rub(session, user.id)
    commission_rows = await repo.get_referral_commission_ledger(session, user.id, limit=50)
    withdrawals = await repo.get_user_withdrawal_requests(session, user.id, limit=10)

    children: dict[str, list[ReferralChildOut]] = {}
    for level in (1, 2, 3):
        rows = await repo.get_referral_children(session, user.id, level=level, limit=10)
        children[f"l{level}"] = [
            ReferralChildOut(
                id=row.user.id,
                username=row.user.username,
                full_name=row.user.full_name,
                generations_count=row.generations_count,
                paid_rub=row.paid_rub,
            )
            for row in rows
        ]

    total = float(snapshot.total_earned if snapshot else getattr(user, "referral_balance", 0) or 0)
    pending = float(snapshot.pending_withdrawals if snapshot else 0)
    available = float(snapshot.available_to_withdraw if snapshot else total)
    return ReferralStatsOut(
        referral_code=user.referral_code,
        referral_link=_telegram_start_link(user.referral_code),
        bonus_l1_credits=float(settings.REFERRAL_L1_CREDITS),
        commission_l1=float(settings.REFERRAL_COMMISSION_L1),
        commission_l2=float(settings.REFERRAL_COMMISSION_L2),
        commission_l3=float(settings.REFERRAL_COMMISSION_L3),
        withdraw_min_rub=float(settings.REFERRAL_WITHDRAW_MIN_RUB),
        withdraw_min_credits=float(settings.REFERRAL_EXCHANGE_MIN_RUB / float(settings.REFERRAL_EXCHANGE_RUB_PER_CREDIT)),
        exchange_min_rub=float(settings.REFERRAL_EXCHANGE_MIN_RUB),
        exchange_rate_rub_per_credit=float(settings.REFERRAL_EXCHANGE_RUB_PER_CREDIT),
        counts={"l1": l1, "l2": l2, "l3": l3},
        balance={
            "total_earned": total,
            "pending_withdrawals": pending,
            "available_to_withdraw": available,
        },
        feed_remix_reward_rub=float(feed_reward or 0),
        children=children,
        commission_ledger=[
            ReferralCommissionOut(
                id=row.entry.id,
                transaction_id=row.entry.transaction_id,
                payer_user_id=row.payer.id,
                payer_username=row.payer.username,
                payer_full_name=row.payer.full_name,
                level=row.entry.level,
                rate=float(row.entry.rate),
                payment_amount_rub=float(row.entry.payment_amount_rub),
                amount_rub=float(row.entry.amount_rub),
                balance_after_rub=float(row.entry.balance_after_rub),
                event_type=str(row.entry.event_type),
                provider=str(getattr(row.transaction.provider, "value", row.transaction.provider)),
                created_at=row.entry.created_at.isoformat(),
            )
            for row in commission_rows
        ],
        withdrawals=[_withdrawal_out(item) for item in withdrawals],
    )


@router.post("/referrals/withdrawals", response_model=ReferralWithdrawalOut, status_code=201)
async def miniapp_create_referral_withdrawal(
    body: ReferralWithdrawalRequestIn,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> ReferralWithdrawalOut:
    min_amount = float(settings.REFERRAL_WITHDRAW_MIN_RUB)
    if body.amount_rub < min_amount:
        raise HTTPException(status_code=422, detail=f"Минимальная сумма вывода — {min_amount:.0f}₽")
    try:
        item = await repo.create_withdrawal_request(
            session,
            user_id=user.id,
            amount_rub=body.amount_rub,
            payout_details=body.payout_details.strip(),
        )
    except repo.InsufficientReferralBalanceError as exc:
        raise HTTPException(
            status_code=402,
            detail=f"Доступно к выводу {exc.available_amount:.2f}₽",
        ) from exc

    from bot.handlers.balance import withdrawal_request_admin_kb
    from bot.i18n import t
    from main import bot

    admin_text = t(
        "withdraw_admin_notify", getattr(user, "language", "ru") or "ru",
        id=item.id,
        username=user.username or "—",
        tg_id=user.tg_id,
        full_name=user.full_name or "—",
        amount=float(item.amount_rub),
        details=item.payout_details,
    )
    if bot:
        for admin_id in settings.ADMIN_IDS:
            try:
                await bot.send_message(
                    admin_id,
                    admin_text,
                    reply_markup=withdrawal_request_admin_kb(item.id),
                )
            except (TelegramBadRequest, TelegramForbiddenError, Exception):
                continue

    return _withdrawal_out(item)


@router.post("/referrals/exchange", response_model=ReferralWithdrawalOut, status_code=201)
async def miniapp_exchange_referral_balance(
    body: ReferralExchangeRequestIn,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> ReferralWithdrawalOut:
    min_amount = float(settings.REFERRAL_EXCHANGE_MIN_RUB)
    if body.amount_rub < min_amount:
        raise HTTPException(status_code=422, detail=f"Минимальный обмен — {min_amount:.0f}₽")
    try:
        item = await repo.convert_referral_balance_to_credits(
            session,
            user_id=user.id,
            amount_rub=body.amount_rub,
            rub_per_credit=float(settings.REFERRAL_EXCHANGE_RUB_PER_CREDIT),
        )
    except repo.InsufficientReferralBalanceError as exc:
        raise HTTPException(
            status_code=402,
            detail=f"Доступно для обмена {exc.available_amount:.2f}₽",
        ) from exc
    return _withdrawal_out(item)


# ── models ────────────────────────────────────────────────────────────────────



@router.post("/photo-prompt")
async def miniapp_photo_prompt(
    file: UploadFile = File(...),
    user: User = Depends(get_miniapp_user),
):
    """Generate prompt from uploaded photo for miniapp studio."""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="Empty file")
    if len(data) > MAX_PHOTO_PROMPT_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 20 MB)")

    mime = file.content_type or "image/jpeg"
    if not _is_supported_photo_prompt_image(data, mime):
        raise HTTPException(status_code=422, detail="Only JPEG, PNG, WebP and GIF images are supported")

    try:
        prompt = await generate_prompt_from_photo(data, mime)
    except Exception as e:
        logger.exception("miniapp photo prompt error user=%s: %s", user.id, e)
        raise HTTPException(status_code=502, detail=f"Photo prompt failed: {e}")

    return {"prompt": prompt}


async def _resolve_video_prompt_cost(session: AsyncSession):
    model_cost = await repo.get_model_cost(session, VIDEO_PROMPT_MODEL_KEY)
    if model_cost is None or not getattr(model_cost, "is_active", True):
        raise HTTPException(status_code=503, detail="Video prompt price is not configured")
    return model_cost


@router.post("/video-prompt")
async def miniapp_video_prompt(
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
):
    """Generate prompt from uploaded video for miniapp studio."""
    # Multipart parsing has already spooled the upload. Bound this heap copy,
    # including rejection; canonical ingress separately caps the body at 101 MiB.
    data = await file.read(MAX_VIDEO_PROMPT_BYTES + 1)
    if not data:
        raise HTTPException(status_code=422, detail="Empty file")
    if len(data) > MAX_VIDEO_PROMPT_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 100 MB)")

    mime = file.content_type or "video/mp4"
    if not is_supported_video_prompt_video(data, mime):
        raise HTTPException(status_code=422, detail="Only MP4, MOV and WebM videos are supported")

    model_cost = await _resolve_video_prompt_cost(session)
    credits = float(model_cost.credits or 0)
    if credits <= 0:
        raise HTTPException(status_code=503, detail="Video prompt price is not configured")

    source_id = f"video-prompt:{hashlib.sha256(data).hexdigest()[:24]}"
    spent = await repo.spend_credits(
        session,
        user.id,
        credits,
        entry_type="video_prompt_spend",
        source_type=VIDEO_PROMPT_MODEL_KEY,
        source_id=source_id,
        note="Video to prompt analysis",
    )
    if not spent:
        raise HTTPException(
            status_code=402,
            detail=f"Недостаточно кредитов. Нужно {credits:g} 💋",
        )

    video_url: str | None = None
    try:
        video_url = await asyncio.to_thread(
            save_public_file,
            data,
            mime,
            subdir="video-prompt",
            unique=True,
        )
        result = await generate_prompt_from_video_url(video_url)
        prompt = result.text if hasattr(result, "text") else str(result)
    except Exception as e:
        await repo.add_credits(
            session,
            user.id,
            credits,
            entry_type="video_prompt_refund",
            source_type=VIDEO_PROMPT_MODEL_KEY,
            source_id=source_id,
            note=f"Video prompt refund: {type(e).__name__}",
        )
        logger.exception("miniapp video prompt error user=%s: %s", user.id, e)
        raise HTTPException(status_code=502, detail="Не удалось разобрать видео. Кредиты возвращены; попробуй другой файл.") from e
    finally:
        if video_url and not await asyncio.to_thread(delete_public_file, video_url):
            logger.warning("miniapp video prompt temporary file cleanup failed user=%s", user.id)

    return {
        "prompt": prompt,
        "credits_spent": credits,
        "model_hint": getattr(model_cost, "display_name", None) or "Видео → промпт",
    }


@router.post("/prompt/improve")
async def miniapp_improve_prompt(
    body: PromptImproveRequest,
    user: User = Depends(get_miniapp_user),
):
    """Return prompt unchanged; generation payloads must use user text verbatim."""
    prompt = body.prompt
    kind = body.kind

    if kind == "video":
        improved = _improve_video_prompt(prompt)
    elif kind == "music":
        improved = _improve_music_prompt(prompt)
    else:
        improved = _improve_image_prompt(prompt)

    return {"prompt": improved}


@router.get("/help")
async def miniapp_help(
    topic: str = Query(default="main", pattern="^(main|stars)$"),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Help texts from the Telegram bot, exposed for the Mini App."""
    from bot.handlers.start import _help_text, _stars_help_text

    lang = getattr(user, "language", "ru") or "ru"
    text = _stars_help_text(lang) if topic == "stars" else _help_text(lang)
    return {"topic": topic, "language": lang, "text": text}


async def _resolve_image_quality_prices(
    session: AsyncSession,
    model_key: str,
    quality_raw: list[tuple[str, str]] | list[list[str]],
    fallback_credits: float,
) -> dict[str, float]:
    prices: dict[str, float] = {}
    for raw in quality_raw or []:
        if not raw:
            continue
        quality_value = str(raw[0])
        try:
            variant = await repo.resolve_image_model_cost(session, model_key, quality=quality_value)
        except Exception as exc:
            logger.warning("Failed to resolve quality price model=%s quality=%s: %s", model_key, quality_value, exc)
            variant = None
        if model_key in MULTI_IMAGE_MODELS and variant is None:
            continue
        prices[quality_value] = float(getattr(variant, "credits", fallback_credits) or fallback_credits)
    return prices


@router.get("/models/image", response_model=list[ModelInfo])
async def list_image_models(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> list[ModelInfo]:
    """All active image models with costs and capabilities."""
    model_costs = await repo.get_all_model_costs(session)
    image_keys = {m.value for m in ImageModel} | _MJ_STUDIO_IMAGE_MODELS
    result = []
    for mc in model_costs:
        if mc.model_key not in image_keys:
            continue
        caps: dict[str, Any] = IMAGE_CAPS.get(mc.model_key, _MJ_IMAGE_CAPS.get(mc.model_key, {}))
        quality_raw = caps.get("quality_options", [])
        quality_prices = await _resolve_image_quality_prices(session, mc.model_key, quality_raw, float(mc.credits))
        if mc.model_key in MULTI_IMAGE_MODELS:
            if "1K" not in quality_prices:
                continue
            quality_raw = [option for option in quality_raw if option[0] in quality_prices]
        result.append(ModelInfo(
            key=mc.model_key,
            display_name=_friendly_model_name(mc.model_key, mc.display_name),
            credits=mc.credits,
            modes=caps.get("modes", ["text"]),
            aspect_ratios=caps.get("aspect_ratios", []),
            aspect_ratio_modes=caps.get("aspect_ratio_modes", caps.get("modes", ["text"])),
            aspect_ratio_min_refs=int(caps.get("aspect_ratio_min_refs", 0) or 0),
            quality_options=[{"value": value, "label": label} for value, label in quality_raw],
            quality_prices=quality_prices,
            counts=caps.get("counts", [1]),
            price_per_output=bool(caps.get("price_per_output")),
            repeat_max_refs=int(caps.get("max_refs", 1) or 1) if mc.model_key in MULTI_IMAGE_MODELS else min(4, int(caps.get("max_refs", 1) or 1)),
            submission_timeout_ms=110000 if mc.model_key in (MULTI_IMAGE_MODELS | {"nano-banana-2.1"}) else None,
            has_quality=bool(caps.get("has_quality")),
            max_refs=int(caps.get("max_refs", 1) or 1),
        ))
    order = {key: idx for idx, key in enumerate(_IMAGE_MODEL_ORDER)}
    return sorted(result, key=lambda item: (order.get(item.key, 10_000), item.display_name.lower()))


def _happywan_catalog_card(model_costs: list[Any]) -> ModelInfo | None:
    from api.happywan_contract import HAPPYWAN_MODEL
    from api.happywan_launch import validate_happywan_tariffs

    if not settings.NEIRONYCH_API_KEY.strip():
        return None
    try:
        tariffs = validate_happywan_tariffs(model_costs)
    except ValueError:
        return None
    resolutions = ["480p", "720p", "1080p"]
    durations = [2, 5, 10, 15, 30, 45]
    modes = ["text"]  # HappyWan's dedicated Studio owns reference/edit controls.
    rates = {quality: float(tariffs[f"happywan__resolution={quality}"].credits)
             for quality in resolutions}
    return ModelInfo(
        key=HAPPYWAN_MODEL, display_name=tariffs[HAPPYWAN_MODEL].display_name,
        credits=rates["720p"], modes=modes, is_per_second=True, credits_per_sec=rates["720p"],
        aspect_ratios=["adaptive", "1:1", "16:9", "9:16", "4:3", "3:4", "21:9"],
        aspect_ratio_modes=modes, quality_options=[{"value": q, "label": q} for q in resolutions],
        counts=[], has_quality=True, resolutions=resolutions, durations=durations, max_refs=50,
        supports_video_input=True,
        price_table={quality: {d: rate * d for d in durations} for quality, rate in rates.items()},
    )


@router.get("/models/video", response_model=list[ModelInfo])
async def list_video_models(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> list[ModelInfo]:
    """All active video models with costs and capabilities."""
    model_costs = await visible_model_costs(session, await repo.get_all_model_costs(session), user)
    video_keys = {m.value for m in VideoModel} | _MJ_VIDEO_MODELS
    result = []
    for mc in model_costs:
        if mc.model_key not in video_keys:
            continue
        caps: dict[str, Any] = VIDEO_CAPS.get(mc.model_key, _MJ_VIDEO_CAPS.get(mc.model_key, {}))
        is_per_sec, credits_per_sec = await _video_model_rate_info(session, mc.model_key, caps, mc.credits)
        price_table = await _resolve_video_price_table(session, mc.model_key, caps, mc.credits)
        result.append(ModelInfo(
            key=mc.model_key,
            display_name=_friendly_model_name(mc.model_key, mc.display_name),
            credits=credits_per_sec if is_per_sec and credits_per_sec is not None else mc.credits,
            modes=caps.get("modes", ["text"]),
            aspect_ratios=caps.get("aspect_ratios", []),
            aspect_ratio_modes=caps.get("aspect_ratio_modes", caps.get("modes", ["text"])),
            aspect_ratio_min_refs=int(caps.get("aspect_ratio_min_refs", 0) or 0),
            quality_options=[{"value": r, "label": (caps.get("resolution_labels", {}) or {}).get(r, r)} for r in (caps.get("resolutions") or [])],
            counts=[],
            has_quality=bool(caps.get("has_resolution")),
            is_per_second=is_per_sec,
            credits_per_sec=credits_per_sec,
            durations=caps.get("duration_options", []),
            resolutions=caps.get("resolutions") or [],
            motion_controls=caps.get("motion_controls", []),
            mode_options=caps.get("mode_options", []),
            max_refs=int(caps.get("max_refs", 1) or 1),
            max_refs_with_video=caps.get("max_refs_with_video"),
            auto_route_by_inputs=caps.get("auto_route_by_inputs") is True,
            supports_video_input=bool(caps.get("supports_video_input")),
            requires_video_input=bool(caps.get("requires_video_input")),
            requires_reference_images=bool(caps.get("requires_reference_images")),
            duration_from_source=bool(caps.get("duration_from_source")),
            max_audio_ids=int(caps.get("max_audio_ids", 0) or 0),
            max_character_ids=int(caps.get("max_character_ids", 0) or 0),
            has_seed=bool(caps.get("has_seed")),
            video_input_prices={str(k): float(v) for k, v in (caps.get("video_input_prices") or {}).items()},
            price_table=price_table,
        ))
    if (happywan := _happywan_catalog_card(model_costs)) is not None:
        result.append(happywan)
    order = {key: idx for idx, key in enumerate(_VIDEO_MODEL_ORDER)}
    return sorted(result, key=lambda item: (order.get(item.key, 10_000), item.display_name.lower()))


@router.get("/models/music", response_model=list[ModelInfo])
async def list_music_models(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> list[ModelInfo]:
    """All active music models with costs and capabilities."""
    del user
    model_costs = await repo.get_all_model_costs(session)
    result = []
    for mc in model_costs:
        if getattr(mc, "gen_type", None) != GenerationType.music and mc.model_key != MUSIC_MODEL_KEY:
            continue
        if not getattr(mc, "is_active", True):
            continue
        result.append(ModelInfo(
            key=mc.model_key,
            display_name=_friendly_model_name(mc.model_key, mc.display_name),
            credits=mc.credits,
            modes=["text"],
            aspect_ratios=[],
            aspect_ratio_min_refs=0,
            quality_options=[],
            counts=[1],
            has_quality=False,
            max_refs=0,
        ))
    if result:
        return result
    fallback_key = normalize_music_model(MUSIC_MODEL_KEY).lower().replace("v5_5", "v5.5").replace("v4_5", "v4.5")
    return [ModelInfo(
        key=MUSIC_MODEL_KEY,
        display_name=_friendly_model_name(fallback_key, "Suno 5.5"),
        credits=await _resolve_music_credits(session),
        modes=["text"],
        aspect_ratios=[],
        aspect_ratio_min_refs=0,
        quality_options=[],
        counts=[1],
        has_quality=False,
        max_refs=0,
    )]


@router.get("/public/midjourney", response_model=list[MidjourneyCatalogItem])
async def public_midjourney_models(
    session: AsyncSession = Depends(get_session),
) -> list[MidjourneyCatalogItem]:
    model_costs = await repo.get_all_model_costs(session)
    return [
        _mj_catalog_item(mc)
        for mc in model_costs
        if _is_midjourney_model(mc.model_key) and getattr(mc, "is_active", True)
    ]


@router.get("/public/models")
async def public_models_summary(
    session: AsyncSession = Depends(get_session),
) -> dict[str, list[str]]:
    """Public model summary for the landing page."""
    model_costs = await visible_model_costs(session, await repo.get_all_model_costs(session))
    public_model_costs = [mc for mc in model_costs if not _is_midjourney_model(mc.model_key)]
    result = _landing_models_payload(public_model_costs)
    if (happywan := _happywan_catalog_card(model_costs)) is not None:
        result["video"].append(happywan.display_name)
    return result


@router.get("/public/feed/{gen_id}")
async def public_feed_post(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
) -> dict:
    card = await repo.get_feed_generation_card(session, gen_id, require_media=False)
    if card is None:
        raise HTTPException(status_code=404, detail="Public post not found")
    return _feed_card_out(card, None)


# ── image generation ──────────────────────────────────────────────────────────

def _validate_image_prompt_request(model_key: str, prompt: str) -> None:
    try:
        validate_image_prompt(model_key, prompt)
    except ImagePromptTooLong as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/generate/image", response_model=GenerationOut, status_code=202)
async def create_image_generation(
    body: ImageGenRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
    surface: str = "miniapp",
) -> GenerationOut:
    """
    Start an async image generation.

    Returns immediately with `status: pending` and the generation `id`.
    Poll `GET /api/v1/generations/{id}` until `status` is `done` or `failed`.
    """
    # Browser clients repeat the lead URL in the plural list. Count each image
    # once before validation and persist the same ordered set sent upstream.
    all_refs = list(dict.fromkeys(_normalize_public_urls(body.reference_url, *body.reference_urls)))
    user_prompt = body.prompt
    prompt_source = None
    if body.prompt_id is not None:
        from db.prompt_repository import get_prompt_by_id

        prompt_source = await get_prompt_by_id(session, body.prompt_id)
        if not _is_prompt_public_approved(prompt_source):
            raise HTTPException(status_code=404, detail="Prompt not found or not public")
        await _require_visible_trend_category(session, prompt_source)
        user_prompt = prompt_source.prompt_text
        if is_trend_prompt(prompt_source):
            if trend_kind(prompt_source) != "image":
                raise HTTPException(status_code=422, detail="Selected trend is not an image trend")
            configured_model, _pricing_options = split_pricing_variant_key(
                str(prompt_source.model or "")
            )
            if configured_model and body.model != configured_model:
                raise HTTPException(status_code=422, detail="Trend must use its configured model")
            try:
                user_prompt = render_trend_prompt(
                    prompt_source.prompt_text,
                    trend_user_fields(prompt_source),
                    body.trend_user_values,
                )
            except TrendUserFieldsError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        elif body.trend_user_values:
            raise HTTPException(status_code=422, detail="Personalization values are only supported for trends")

    if body.prompt_id is None and body.trend_user_values:
        raise HTTPException(status_code=422, detail="Personalization values require a trend")

    _validate_image_prompt_request(body.model, user_prompt)

    prompt_meta = {
        "prompt_id": getattr(prompt_source, "id", None),
        "hidden_prompt": bool(is_trend_prompt(prompt_source)),
        "trend_user_values": dict(body.trend_user_values) if is_trend_prompt(prompt_source) else {},
    }

    if body.model in _MJ_STUDIO_IMAGE_MODELS:
        caps: dict[str, Any] = _MJ_IMAGE_CAPS.get(body.model, {})
        normalized_ratio = _normalize_choice(body.aspect_ratio, caps.get("aspect_ratios", []), field_name="aspect ratio")
        model_cost = await repo.get_model_cost(session, body.model)
        if not model_cost or not getattr(model_cost, "is_active", True):
            raise HTTPException(status_code=422, detail="Model not available")
        max_refs = int(caps.get("max_refs", 1) or 1)
        if len(all_refs) > max_refs:
            raise HTTPException(status_code=422, detail=f"Model supports at most {max_refs} reference image(s)")
        if body.model == "midjourney-blend" and len(all_refs) < 2:
            raise HTTPException(status_code=422, detail="Blend requires at least 2 reference images")
        if body.model == "midjourney-imagine" and not user_prompt:
            raise HTTPException(status_code=422, detail="Prompt is required")
        await _reconcile_user_active_generations(session, user.id)
        active = await repo.count_user_active_generations(session, user.id)
        if active >= MAX_CONCURRENT:
            raise PreSubmitRejection(status_code=429, detail="Too many concurrent generations")
        await _require_visible_trend_category(session, prompt_source, lock=True)
        charge = await repo.charge_image_generation(
            session,
            user_id=user.id,
            model_key=body.model,
            amount=model_cost.credits,
        )
        if not charge.allowed:
            raise PreSubmitRejection(status_code=402, detail="Failed to spend credits")
        charged_credits = charge.charged_credits
        gen_prompt = user_prompt or f"blend:{len(all_refs)}"
        image_session = await repo.create_image_session(session=session, user_id=user.id, model=body.model, mode="image" if all_refs else "text", aspect_ratio=normalized_ratio, quality="basic", count=1, base_prompt=None if prompt_meta["hidden_prompt"] else gen_prompt, reference_file_id=None, reference_url=all_refs[0] if all_refs else None, reference_urls=all_refs, prompt_provenance="user_supplied" if body.prompt_id is None else None)
        gen = await repo.create_generation(session, user.id, body.model, GenerationType.image, gen_prompt, charged_credits, image_session_id=image_session.id, action_type=ImageGenerationAction.initial, input_params=prompt_meta)
        try:
            if body.model == "midjourney-imagine":
                task_id = await midjourney_service.imagine(user_prompt, reference_url=all_refs[0] if all_refs else None)
            else:
                blend_images = [await _data_uri_from_url(url) for url in all_refs]
                task_id = await midjourney_service.blend(blend_images, dimensions=MJDimensions(_MJ_BLEND_DIMENSIONS.get(normalized_ratio or "1:1", "SQUARE")))
        except Exception as exc:
            logger.error("miniapp Midjourney image error user=%s model=%s: %s", user.id, body.model, exc)
            if await repo.fail_generation(session, gen.id, str(exc)) and charged_credits > 0:
                await repo.add_credits(session, user.id, charged_credits)
            raise HTTPException(status_code=502, detail="Generation service error")
        await repo.update_generation_task(session, gen.id, task_id_for_surface(task_id, surface))
        await repo.update_image_session_last_prompt(session, image_session.id, None if prompt_meta["hidden_prompt"] else gen_prompt)
        await _mark_prompt_used_after_generation(
            session,
            prompt_id=getattr(prompt_source, "id", None),
            user_id=user.id,
            credits_spent=charged_credits,
        )
        await session.refresh(gen)
        return _gen_out(gen)

    try:
        model = ImageModel(body.model)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Unknown image model: {body.model!r}")

    caps: dict[str, Any] = IMAGE_CAPS.get(model.value, {})
    normalized_ratio, normalized_quality = _normalize_image_request(
        model_key=model.value,
        reference_urls=all_refs,
        aspect_ratio=body.aspect_ratio,
        quality=body.quality,
    )
    model_cost = await repo.resolve_image_model_cost(session, body.model, quality=normalized_quality)
    if not model_cost:
        raise HTTPException(status_code=422, detail="Model not available")
    image_primary = (
        "neironych" if model in MULTI_IMAGE_MODELS else
        (await get_nano21_route(session)).primary_provider
        if model == ImageModel.NANO_BANANA_21 else
        (await get_nano2_route(session)).primary_provider if model == ImageModel.NANO_BANANA_2 else
        (await get_nano_pro_route(session)).primary_provider if model.value in NANO_PRO_MODELS else
        (await get_gpt25_route(session)).primary_provider if model == ImageModel.GPT_IMAGE_25 else
        (await get_gpt2_route(session)).primary_provider if model.value in GPT_IMAGE_MODELS else
        (await get_seedream5_route(session)).primary_provider if model.value in SEEDREAM_5_MODELS else None
    )

    max_refs = int(caps.get("max_refs", 1) or 1)
    if len(all_refs) > max_refs:
        raise HTTPException(status_code=422, detail=f"Model supports at most {max_refs} reference image(s)")
    if body.count not in (caps.get("counts") or [1]):
        raise HTTPException(status_code=422, detail="Unsupported count for selected model")
    has_ref = bool(all_refs)

    await _reconcile_user_active_generations(session, user.id)
    active = await repo.count_user_active_generations(session, user.id)
    if active >= MAX_CONCURRENT:
        raise PreSubmitRejection(status_code=429, detail="Too many concurrent generations")

    await _require_visible_trend_category(session, prompt_source, lock=True)
    image_total = float(model_cost.credits) * (body.count if model in MULTI_IMAGE_MODELS else 1)
    charge = await repo.charge_image_generation(
        session,
        user_id=user.id,
        model_key=body.model,
        amount=image_total,
    )
    if not charge.allowed:
        raise PreSubmitRejection(
            status_code=402,
            detail=f"Insufficient credits: need {image_total}, have {user.credits}",
        )
    charged_credits = charge.charged_credits

    # Determine mode from reference presence
    image_session = await repo.create_image_session(
        session=session,
        user_id=user.id,
        model=body.model,
        mode="image" if has_ref else "text",
        aspect_ratio=normalized_ratio,
        quality=normalized_quality,
        count=body.count,
        base_prompt=None if prompt_meta["hidden_prompt"] else user_prompt,
        prompt_provenance="user_supplied" if body.prompt_id is None else None,
        reference_file_id=None,
        reference_url=all_refs[0] if all_refs else None,
        reference_urls=all_refs,
    )

    gen = await repo.create_generation(
        session, user.id, body.model, GenerationType.image,
        user_prompt, charged_credits,
        image_session_id=image_session.id,
        action_type=ImageGenerationAction.initial,
        input_params=prompt_meta,
    )

    ref_urls: str | list[str] | None = None
    if len(all_refs) == 1:
        ref_urls = all_refs[0]
    elif len(all_refs) > 1:
        ref_urls = all_refs

    image_request_id = (
        neironych_image_adapter.client_request_id_for_generation(gen.id)
        if model in (MULTI_IMAGE_MODELS | {ImageModel.NANO_BANANA_21, ImageModel.NANO_BANANA_2, ImageModel.NANO_BANANA_PRO, ImageModel.NANO_BANANA_PRO_VIP}) or model.value in (SEEDREAM_5_MODELS | GPT_IMAGE_MODELS) else None
    )

    async def persist_kie_handoff() -> None:
        if not image_request_id:
            return
        saved = await repo.update_generation_task(
            session, gen.id, task_id_for_surface(neironych_image_adapter.encode_kie_handoff_id(image_request_id), surface),
            expected_task_id=task_id_for_surface(neironych_image_adapter.encode_task_id(image_request_id), surface),
        )
        if not saved:
            raise RuntimeError("Seedream KIE handoff lost generation ownership")

    async def persist_neironych_submission(request_id: str, snapshot: dict) -> None:
        saved = await (repo.persist_neironych_gpt_submission if body.model in GPT_IMAGE_MODELS else repo.persist_neironych_nano_pro_submission if body.model in NANO_PRO_MODELS
            else repo.persist_neironych_nano3_submission if body.model in MULTI_IMAGE_MODELS
            else repo.persist_neironych_nano2_submission)(
            session, gen.id, task_id_for_surface(neironych_image_adapter.encode_task_id(request_id), surface), snapshot,
        )
        if not saved:
            raise neironych_image_adapter.NeironychImageError(
                "Nano Banana 2 submission already admitted or finalized", request_id=request_id,
            )

    async def persist_nexus_submission(request_id: str, snapshot: dict) -> None:
        saved = await repo.persist_nexus_image_submission(
            session, gen.id, task_id_for_surface(nexus_image_adapter.encode_submission_id(request_id), surface), snapshot
        )
        if not saved:
            raise nexus_image_adapter.NexusImageSubmissionUnknown(
                "Nexus submission already persisted or generation finalized",
                idempotency_key=request_id,
            )

    try:
        if image_request_id:
            # Commit a provider-specific recovery identity before every paid POST.
            initial_identity = (
                neironych_image_adapter.encode_task_id(image_request_id)
                if image_primary == "neironych" or model.value in SEEDREAM_5_MODELS
                else nexus_image_adapter.encode_submission_id(image_request_id)
            )
            await repo.update_generation_task(
                session, gen.id, task_id_for_surface(initial_identity, surface),
            )
        result = await image_service.generate_image(
            model,
            user_prompt,
            image_url=ref_urls,
            aspect_ratio=normalized_ratio,
            n=body.count,
            quality=normalized_quality,
            callback_url=callback_url_for_generation(_kie_callback_url(), gen.id) if model.value in SEEDREAM_5_MODELS else _kie_callback_url(),
            request_id=image_request_id,
            primary_provider=image_primary,
            before_nexus_submit=persist_nexus_submission,
            before_neironych_submit=persist_neironych_submission,
            before_kie_submit=persist_kie_handoff,
        )
    except KieSubmissionOutcomeUnknown:
        logger.warning("Seedream KIE acceptance unknown gen=%s; awaiting signed callback", gen.id)
        await session.rollback()
        await session.refresh(gen)
        return _gen_out(gen)
    except ImageReferenceUnavailable as exc:
        await repo.fail_generation_and_refund(
            session, gen.id, str(exc), refund_note="image:reference_admission_failed",
            **({"expected_task_id": task_id_for_surface(neironych_image_adapter.encode_task_id(image_request_id), surface)}
               if image_request_id and (model.value in (SEEDREAM_5_MODELS | GPT_IMAGE_MODELS) or model in (MULTI_IMAGE_MODELS | {ImageModel.NANO_BANANA_2, ImageModel.NANO_BANANA_PRO, ImageModel.NANO_BANANA_PRO_VIP})) else {"require_missing_task_id": True}),
        )
        raise HTTPException(status_code=422, detail=image_generation_user_error(exc)) from exc
    except nexus_image_adapter.NexusImageSubmissionUnknown as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="nexus",
            expected_task_id=task_id_for_surface(
                nexus_image_adapter.encode_submission_id(exc.idempotency_key), surface,
            ),
        ) if is_http_5xx(exc) else None
        if settlement is not None:
            logger.warning("Nexus image HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            await session.refresh(gen)
            return _gen_out(gen)
        logger.warning(
            "Nexus image awaiting reconciliation gen=%s idempotency_key=%s",
            gen.id, exc.idempotency_key,
        )
        await session.refresh(gen)
        return _gen_out(gen)
    except nexus_image_adapter.NexusApiError as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="nexus",
        )
        if settlement is not None:
            logger.warning("Nexus image HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            await session.refresh(gen)
            return _gen_out(gen)
        await repo.fail_generation_and_refund(
            session, gen.id, str(exc), refund_note="image:nexus_error",
        )
        raise HTTPException(status_code=502, detail=image_generation_user_error(exc))
    except neironych_image_adapter.NeironychImageRejected as exc:
        await repo.fail_generation_and_refund(
            session, gen.id, "Генератор не принял запрос. Кредиты возвращены.",
            refund_note="image:neironych_not_accepted",
            **({"expected_task_id": task_id_for_surface(
                neironych_image_adapter.encode_task_id(image_request_id), surface,
            )} if image_request_id else {"require_missing_task_id": True}),
        )
        logger.warning("Neironych image definitively rejected gen=%s request_id=%s status=%s",
                       gen.id, exc.request_id, exc.status_code)
        await session.refresh(gen)
        return _gen_out(gen)
    except neironych_image_adapter.NeironychImageError as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="neironych",
            expected_task_id=task_id_for_surface(
                neironych_image_adapter.encode_task_id(image_request_id), surface,
            ),
        ) if is_http_5xx(exc) and image_request_id else None
        if settlement is not None:
            logger.warning("Neironych image HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            await session.refresh(gen)
            return _gen_out(gen)
        logger.warning("Neironych image awaiting reconciliation gen=%s request_id=%s status=%s",
                       gen.id, exc.request_id, exc.status_code)
        await session.refresh(gen)
        return _gen_out(gen)
    except Exception as exc:
        logger.error("miniapp image gen error user=%s: %s", user.id, exc)
        if await repo.fail_generation(session, gen.id, str(exc)) and charged_credits > 0:
            await repo.add_credits(session, user.id, charged_credits)
        raise HTTPException(status_code=502, detail=image_generation_user_error(exc))

    if not getattr(result, "is_async", True):
        gen, won = await _finish_direct_image_result(session, gen, result, surface=surface)
        if won:
            await _notify_direct_image_result_in_bot(
                user=user,
                gen=gen,
                result_urls=_generation_result_urls(gen),
                surface=surface,
            )
    else:
        await repo.update_generation_task(
            session, gen.id, task_id_for_surface(result.task_id or "", surface),
            **({"expected_task_id": task_id_for_surface((neironych_image_adapter.encode_kie_handoff_id(image_request_id)
                    if str(model.value) in SEEDREAM_5_MODELS else nexus_image_adapter.encode_submission_id(image_request_id)), surface)}
               if image_request_id else {}),
        )
    await repo.update_image_session_last_prompt(session, image_session.id, None if prompt_meta["hidden_prompt"] else user_prompt)
    await _mark_prompt_used_after_generation(
        session,
        prompt_id=getattr(prompt_source, "id", None),
        user_id=user.id,
        credits_spent=charged_credits,
    )

    await session.refresh(gen)
    return _gen_out(gen)


# ── video generation ──────────────────────────────────────────────────────────

async def _video_prompt_and_source(
    body: VideoGenRequest,
    session: AsyncSession,
    *,
    require_visible_category: bool = True,
) -> tuple[str, Any]:
    user_prompt = body.prompt
    prompt_source = None
    if body.prompt_id is not None:
        from db.prompt_repository import get_prompt_by_id

        prompt_source = await get_prompt_by_id(session, body.prompt_id)
        if not _is_prompt_public_approved(prompt_source):
            raise HTTPException(status_code=404, detail="Prompt not found or not public")
        if require_visible_category:
            await _require_visible_trend_category(session, prompt_source)
        user_prompt = prompt_source.prompt_text
        if is_trend_prompt(prompt_source):
            if trend_kind(prompt_source) != "video":
                raise HTTPException(status_code=422, detail="Selected trend is not a video trend")
            configured_model, _pricing_options = split_pricing_variant_key(
                str(prompt_source.model or "")
            )
            if configured_model and body.model != configured_model:
                raise HTTPException(status_code=422, detail="Trend must use its configured model")
            try:
                user_prompt = render_trend_prompt(
                    prompt_source.prompt_text, trend_user_fields(prompt_source), body.trend_user_values,
                )
            except TrendUserFieldsError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        elif body.trend_user_values:
            raise HTTPException(status_code=422, detail="Personalization values are only supported for trends")

    try:
        validate_video_prompt(body.model, user_prompt)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    from api.genjutsu_adapter import MODEL_KEYS as GENJUTSU_MODEL_KEYS
    if not user_prompt.strip() and body.model not in GENJUTSU_MODEL_KEYS:
        raise HTTPException(status_code=422, detail="Video prompt is required")
    if video_prompt_max_chars(body.model) is None and len(user_prompt) > 4000:
        raise HTTPException(status_code=422, detail="Video prompt must be at most 4000 characters for this model")
    if body.prompt_id is None and body.trend_user_values:
        raise HTTPException(status_code=422, detail="Personalization values require a trend")
    return user_prompt, prompt_source


async def _prepared_video_input(
    body: VideoGenRequest, prompt: str, *, audio_owner_id: int | None = None,
) -> dict[str, Any]:
    normalized = _normalize_video_request(
        model_key=body.model, mode=body.mode, duration=body.duration,
        aspect_ratio=body.aspect_ratio, resolution=body.resolution,
        image_url=body.image_url, reference_urls=body.reference_urls,
        video_url=body.video_url, video_start=body.video_start,
        video_end=body.video_end, audio_ids=body.audio_ids,
        character_ids=body.character_ids, seed=body.seed, grok_mode=body.grok_mode,
    )
    if body.model == SEEDANCE25_MODEL_KEY:
        audios, _, controls = seedance25_adapter._control_payload(
            [str(item) for item in (normalized.get("audio_ids") or [])]
        )
        identity_transfer = bool(controls.get("identity_transfer"))
        try:
            await validate_audio_references(audios, owner_id=audio_owner_id)
            edit_duration = await seedance25_edit_billing_duration(
                prompt, normalized["reference_video_url"], force_edit=identity_transfer,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if edit_duration is not None:
            normalized.update(
                duration=edit_duration, billing_duration=edit_duration,
                provider_duration=-1, aspect_ratio="adaptive",
            )

    from api.genjutsu_adapter import MODEL_KEYS as GENJUTSU_MODEL_KEYS
    from api.genjutsu_adapter import resolve_source_duration_seconds
    if body.model in GENJUTSU_MODEL_KEYS:
        try:
            normalized["duration"] = await resolve_source_duration_seconds(normalized["reference_video_url"])
            normalized["billing_duration"] = normalized["duration"]
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return normalized


async def _video_cost_quote(
    session: AsyncSession, model_key: str, normalized: dict[str, Any],
) -> tuple[Any, VideoSeconds, float]:
    has_gemini_omni_video_input = model_key == GEMINI_OMNI_VIDEO_MODEL and bool(normalized["reference_video_url"])
    model_cost = await repo.resolve_video_model_cost(
        session, model_key,
        duration=None if has_gemini_omni_video_input else normalized["duration"],
        resolution=normalized["resolution"],
    )
    if not model_cost or not bool(getattr(model_cost, "is_active", True)):
        raise HTTPException(status_code=422, detail="Model not available")
    seconds, total = await _video_reference_price(
        normalized, VIDEO_CAPS.get(model_key, {}), model_cost.credits,
    )
    return model_cost, seconds, total


def _wan30_billable_seconds(quote) -> VideoSeconds:
    return VideoSeconds(
        output=quote.request.duration,
        references=math.ceil(sum(quote.request.reference_video_durations)),
        billable=quote.billable_seconds,
        reference_count=len(quote.request.reference_video_urls),
    )


async def _wan30_checkout_quote(
    body: VideoGenRequest | FeedRemixRequest, prompt: str,
    normalized: dict[str, Any], session: AsyncSession,
    *, options: dict[str, Any] | None = None,
):
    """One strict paid Wan quote shared by read-only preflight and checkout."""
    from api.wan30_launch import create_wan30_request, get_wan30_quote

    try:
        request = await create_wan30_request(
            model=body.model, prompt=prompt, mode=normalized["mode"],
            image_urls=normalized["image_url"],
            video_url=normalized["reference_video_url"],
            duration=normalized["duration"],
            resolution=normalized["resolution"] or "720p",
            aspect_ratio=normalized["aspect_ratio"],
            options=options if options is not None else {
                "audio": body.wan_audio,
                "nsfw_checker": body.wan_nsfw_checker,
                "seed": normalized["seed"],
                "reference_audio_urls": body.wan_reference_audio_urls,
                "reference_video_urls": body.wan_reference_video_urls,
                "reference_file_urls": body.wan_reference_file_urls,
                "reference_link_urls": body.wan_reference_link_urls,
                "first_frame_url": body.wan_first_frame_url,
                "last_frame_url": body.wan_last_frame_url,
            },
        )
        quote = await get_wan30_quote(session, request)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        logger.warning("Wan media preflight unavailable model=%s error_type=%s", body.model, type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="Не удалось проверить исходные материалы Wan; кредиты не списаны. Попробуй позже.",
        ) from exc
    return request, quote


@router.post("/generate/video/quote")
async def quote_video_generation(
    body: VideoGenRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict[str, Any]:
    """Read-only tariff quote after the same normalization and media probe as launch."""
    if body.model == "happywan":
        from api.happywan_checkout import happywan_quote_response

        prompt, _ = await _video_prompt_and_source(body, session)
        return await happywan_quote_response(body, prompt, session, user)
    if body.model in KLING4_MODELS:
        await require_kling4_access(session, user)
        from api.kling4_checkout import quote_kling4, quote_response
        prompt, _ = await _video_prompt_and_source(body, session)
        data, quote = await quote_kling4(body, prompt, session, user)
        return quote_response(body, data, quote, user)
    prompt, _ = await _video_prompt_and_source(body, session)
    if body.model in _MJ_VIDEO_MODELS:
        model_cost = await repo.get_model_cost(session, body.model)
        if not model_cost or not bool(getattr(model_cost, "is_active", True)):
            raise HTTPException(status_code=422, detail="Model not available")
        cost = round(float(model_cost.credits), 6)
        balance = float(user.credits or 0)
        return {
            "model": body.model, "cost_credits": cost,
            "balance_credits": balance, "can_run": balance >= cost,
            "output_seconds": int(body.duration), "reference_seconds": 0,
            "billable_seconds": int(body.duration), "reference_count": 0,
            "rate_credits_per_second": None, "tariff_key": model_cost.model_key,
        }
    try:
        VideoModel(body.model)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Unknown video model: {body.model!r}") from exc
    normalized = await _prepared_video_input(body, prompt, audio_owner_id=getattr(user, "tg_id", None))
    from api.wan30_contract import WAN30_MODELS
    if body.model in WAN30_MODELS:
        from core.model_pricing import pricing_variant_key
        request, quote = await _wan30_checkout_quote(body, prompt, normalized, session)
        balance = float(user.credits or 0)
        ref_total = sum(request.reference_video_durations)
        return {
            "model": body.model,
            "cost_credits": quote.credits,
            "balance_credits": balance,
            "can_run": balance >= quote.credits,
            "output_seconds": request.duration,
            "reference_seconds": math.ceil(ref_total),
            "billable_seconds": quote.billable_seconds,
            "reference_count": len(request.reference_video_urls),
            "rate_credits_per_second": quote.rate,
            "tariff_key": pricing_variant_key(body.model, resolution=quote.resolution),
            # Backward-compatible Wan-specific fields for compact UI estimate.
            "credits": quote.credits,
            "rate": quote.rate,
            "input_video_seconds": round(ref_total, 3),
            "max_output_seconds": max(0, int(30 - ref_total)),
            "user_credits": balance,
        }
    model_cost, seconds, total = await _video_cost_quote(session, body.model, normalized)
    balance = float(user.credits or 0)
    return {
        "model": body.model,
        "cost_credits": total,
        "balance_credits": balance,
        "can_run": balance >= total,
        "output_seconds": seconds.output,
        "reference_seconds": seconds.references,
        "billable_seconds": seconds.billable,
        "reference_count": seconds.reference_count,
        "rate_credits_per_second": (
            float(model_cost.credits) if _is_per_second_video_model(VIDEO_CAPS.get(body.model, {})) else None
        ),
        "tariff_key": model_cost.model_key,
    }

@router.post("/generate/video", response_model=GenerationOut, status_code=202)
async def create_video_generation(
    body: VideoGenRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
    surface: str = "miniapp",
) -> GenerationOut:
    """
    Start an async video generation.

    Returns immediately with `status: pending`.
    Poll `GET /api/v1/generations/{id}` until done.
    """
    if body.model == "happywan":
        from api.happywan_checkout import create_happywan_job

        prompt, prompt_source = await _video_prompt_and_source(body, session)

        async def guard():
            await _require_visible_trend_category(session, prompt_source, lock=True)

        gen = await create_happywan_job(
            body, prompt, session, user, surface=surface, max_active=MAX_CONCURRENT, admission_guard=guard,
        )
        return _gen_out(gen)
    if body.model in KLING4_MODELS:
        await require_kling4_access(session, user)
        from api.kling4_checkout import create_kling4_generation
        from db.kling4_repository import canonical_intent
        from db.models import Kling4Intent

        existing_intent = await session.get(Kling4Intent, canonical_intent(body.intent_id))
        prompt, prompt_source = await _video_prompt_and_source(
            body,
            session,
            require_visible_category=existing_intent is None,
        )

        async def require_visible_category_for_admission() -> None:
            await _require_visible_trend_category(session, prompt_source, lock=True)

        gen = await create_kling4_generation(
            body,
            prompt,
            session,
            user,
            surface=surface,
            callback_url=_kie_callback_url(),
            admission_guard=(
                require_visible_category_for_admission if existing_intent is None else None
            ),
        )
        return _gen_out(gen)
    user_prompt, prompt_source = await _video_prompt_and_source(body, session)

    prompt_meta = {
        "prompt_id": getattr(prompt_source, "id", None),
        "hidden_prompt": bool(is_trend_prompt(prompt_source)),
        "trend_user_values": dict(body.trend_user_values) if is_trend_prompt(prompt_source) else {},
    }

    if body.model in _MJ_VIDEO_MODELS:
        image_urls = _normalize_public_urls(body.image_url, *body.reference_urls)
        if not image_urls:
            raise HTTPException(status_code=422, detail="Midjourney Video requires a reference image")
        motion_value = body.grok_mode if body.grok_mode in {"low", "high"} else "low"
        model_cost = await repo.get_model_cost(session, body.model)
        if not model_cost or not getattr(model_cost, "is_active", True):
            raise HTTPException(status_code=422, detail="Model not available")
        if user.credits < model_cost.credits:
            raise PreSubmitRejection(status_code=402, detail=f"Insufficient credits: need {model_cost.credits}, have {user.credits}")
        await _reconcile_user_active_generations(session, user.id)
        active = await repo.count_user_active_generations(session, user.id)
        if active >= MAX_CONCURRENT:
            raise PreSubmitRejection(status_code=429, detail="Too many concurrent generations")
        await _require_visible_trend_category(session, prompt_source, lock=True)
        ok = await repo.spend_credits(session, user.id, model_cost.credits)
        if not ok:
            raise PreSubmitRejection(status_code=402, detail="Failed to spend credits")
        prompt = user_prompt
        gen = await repo.create_generation(session, user.id, body.model, GenerationType.video, prompt or "mj-video", model_cost.credits, input_params=prompt_meta)
        try:
            task_id = await midjourney_service.submit_video(image=image_urls[0], motion=MJVideoMotion(motion_value), prompt=prompt)
        except Exception as exc:
            logger.error("miniapp Midjourney video error user=%s: %s", user.id, exc)
            if await repo.fail_generation(session, gen.id, str(exc)):
                await repo.add_credits(session, user.id, model_cost.credits)
            raise HTTPException(status_code=502, detail="Generation service error")
        await repo.update_generation_task(session, gen.id, task_id_for_surface(task_id, surface))
        await _mark_prompt_used_after_generation(
            session,
            prompt_id=getattr(prompt_source, "id", None),
            user_id=user.id,
            credits_spent=model_cost.credits,
        )
        await session.refresh(gen)
        return _gen_out(gen)

    try:
        model = VideoModel(body.model)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Unknown video model: {body.model!r}")

    normalized = await _prepared_video_input(body, user_prompt, audio_owner_id=getattr(user, "tg_id", None))
    from api.wan30_contract import WAN30_MODELS

    wan_quote = None
    if body.model in WAN30_MODELS:
        wan_request, wan_quote = await _wan30_checkout_quote(
            body, user_prompt, normalized, session,
        )
        model_cost = await repo.resolve_video_model_cost(
            session, body.model, duration=normalized["duration"],
            resolution=normalized["resolution"],
        )
        if not model_cost:
            raise HTTPException(status_code=422, detail="Model not available")
        ref_seconds = math.ceil(sum(wan_request.reference_video_durations))
        billing_seconds = VideoSeconds(
            output=wan_request.duration, references=ref_seconds,
            billable=wan_quote.billable_seconds,
            reference_count=len(wan_request.reference_video_urls),
        )
        total_credits = wan_quote.credits
        normalized.update(wan_quote.stored_params())
        # A user-visible, exact server quote must be confirmed before any
        # Wan paid request, including text-only generation.
        if (body.quoted_credits is None
                or round(float(body.quoted_credits), 6) != round(total_credits, 6)):
            raise HTTPException(
                status_code=409,
                detail="Цена Wan изменилась или не подтверждена. Проверь сумму и подтверди запуск.",
            )
    else:
        model_cost, billing_seconds, total_credits = await _video_cost_quote(
            session, body.model, normalized,
        )
        _require_video_price_confirmation(body.quoted_credits, total_credits, billing_seconds)
    image_url = normalized["image_url"]

    if user.credits < total_credits:
        raise PreSubmitRejection(
            status_code=402,
            detail=f"Insufficient credits: need {total_credits}, have {user.credits}",
        )

    await _reconcile_user_active_generations(session, user.id)
    active = await repo.count_user_active_generations(session, user.id)
    if active >= MAX_CONCURRENT:
        raise PreSubmitRejection(status_code=429, detail="Too many concurrent generations")

    await _require_visible_trend_category(session, prompt_source, lock=True)
    ok = await repo.spend_credits(session, user.id, total_credits)
    if not ok:
        raise PreSubmitRejection(status_code=402, detail="Failed to spend credits")

    normalized.update(prompt_meta)
    # The reserved WAN amount may be partially refunded after video verification.
    # Count the library use on submission, but defer its author/referral awards
    # until final billing, under the same Generation lock as the refund.
    defer_wan_prompt_rewards = _defer_wan_prompt_reward(
        normalized, prompt_id=prompt_meta["prompt_id"], is_wan=wan_quote is not None,
    )
    normalized["billing_output_seconds"] = billing_seconds.output
    normalized["billing_reference_seconds"] = billing_seconds.references
    normalized["billing_total_seconds"] = billing_seconds.billable
    normalized["billing_rate"] = float(model_cost.credits)
    gen = await repo.create_generation(
        session, user.id, body.model, GenerationType.video,
        user_prompt, total_credits,
        input_params=normalized,
    )
    failed_generation_id = gen.id
    failed_user_id = user.id
    submission_context = make_submission_context(session, gen.id, body.model, surface=surface)

    if submission_context and not await _register_seedance_callback_before_submit(
        session, gen.id, surface=surface,
    ):
        await session.refresh(gen)
        return _gen_out(gen)

    try:
        result = await video_service.generate_video(
            model,
            user_prompt,
            image_url=image_url,
            duration=normalized["duration"],
            aspect_ratio=normalized["aspect_ratio"],
            resolution=normalized["resolution"],
            reference_video_url=normalized["reference_video_url"],
            grok_mode=normalized["grok_mode"],
            audio_ids=normalized["audio_ids"],
            **({"seedance_audio_owner_id": getattr(user, "tg_id", None)} if body.model == SEEDANCE25_MODEL_KEY else {}),
            character_ids=normalized["character_ids"],
            video_start=normalized["video_start"],
            video_end=normalized["video_end"],
            seed=normalized["seed"],
            callback_url=callback_url_for_generation(
                _kie_callback_url(), gen.id if submission_context else None,
            ),
            idempotency_key=f"apix-video-{gen.id}",
            **({"neironych_submission": submission_context} if submission_context else {}),
            **({"wan_request": wan_quote.request} if wan_quote else {}),
        )
    except NeironychPreSubmitFailure:
        if await handle_submission_not_sent(session, failed_generation_id, submission_context):
            raise HTTPException(status_code=503, detail="Video was not submitted; credits restored")
        await session.refresh(gen)
        return _gen_out(gen)
    except NeironychSubmissionUnknown:
        await handle_submission_unknown(session, failed_generation_id, submission_context)
        await session.refresh(gen)
        return _gen_out(gen)
    except KieSubmissionOutcomeUnknown:
        await session.rollback()
        await repo.mark_kie_video_submission_unknown(session, failed_generation_id)
        await session.refresh(gen)
        return _gen_out(gen)
    except Exception as exc:
        logger.error("miniapp video gen error user=%s: %s", failed_user_id, exc)
        await session.rollback()
        await repo.fail_generation_and_refund(
            session, failed_generation_id, str(exc), refund_note="miniapp_video_gen",
        )
        raise HTTPException(status_code=502, detail="Generation service error")

    if has_paid_submission_journal(submission_context):
        try:
            saved = await persist_submission_result(
                session, gen.id, submission_context, result.task_id or "", surface=surface,
            )
        except Exception:
            logger.warning("Seedance result identity persistence deferred gen=%s", failed_generation_id)
            await handle_submission_unknown(session, failed_generation_id, submission_context)
            saved = False
        if not saved:
            await session.refresh(gen)
            return _gen_out(gen)
    else:
        await repo.update_generation_task(
            session, gen.id, task_id_for_surface(result.task_id or "", surface),
            **({"expected_task_id": ""} if submission_context else {}),
        )
    await _mark_prompt_used_after_generation(
        session,
        prompt_id=getattr(prompt_source, "id", None),
        user_id=user.id,
        credits_spent=None if defer_wan_prompt_rewards else total_credits,
    )

    await session.refresh(gen)
    return _gen_out(gen)


# ── Suno custom voices ───────────────────────────────────────────────────────

def _clean_optional_text(value: str | None, limit: int) -> str | None:
    text = (value or "").strip()
    return text[:limit] if text else None


def _normalize_suno_voice_language(language: str | None) -> str:
    value = (language or "en").strip().lower()
    return value if re.fullmatch(r"[a-z]{2,8}", value) else "en"


def _validate_suno_voice_segment(start: float, end: float) -> tuple[float, float]:
    start_s = max(0.0, round(float(start), 2))
    end_s = round(float(end), 2)
    duration = end_s - start_s
    if duration < 3:
        raise HTTPException(status_code=422, detail="Voice segment must be at least 3 seconds")
    if duration > 60:
        raise HTTPException(status_code=422, detail="Voice segment must be at most 60 seconds")
    return start_s, end_s


async def _read_suno_voice_audio(file: UploadFile) -> bytes:
    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="Empty audio file")
    if len(data) > MAX_SUNO_VOICE_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio file is too large")
    if not is_supported_suno_voice_audio(data, file.content_type, file.filename):
        raise HTTPException(status_code=422, detail="Only MP3, WAV, M4A, AAC, FLAC and OGG audio are supported")
    return data


def _suno_status_contains(status: str, markers: set[str]) -> bool:
    normalized = status.strip().lower()
    return any(marker in normalized for marker in markers)


async def _refresh_suno_voice(session: AsyncSession, voice: Any) -> Any:
    status = str(getattr(voice, "status", "") or "")
    if status == SUNO_VOICE_STATUS_VALIDATING and getattr(voice, "validate_task_id", None):
        payload = await get_suno_voice_validation_info(str(voice.validate_task_id))
        provider_status = extract_suno_voice_status(payload).lower()
        phrase = extract_suno_validate_phrase(payload) or getattr(voice, "validate_phrase", None)
        error = extract_suno_voice_error(payload)
        if _suno_status_contains(provider_status, SUNO_VOICE_FAILED_STATUSES):
            return await repo.update_suno_voice(
                session,
                voice.id,
                status=SUNO_VOICE_STATUS_FAILED,
                error_msg=error or "Failed to prepare Suno voice validation phrase",
            )
        if phrase or "wait_validating" in provider_status:
            return await repo.update_suno_voice(
                session,
                voice.id,
                status=SUNO_VOICE_STATUS_AWAITING_VERIFICATION,
                validate_phrase=phrase,
                error_msg=None,
            )
        return voice

    if status == SUNO_VOICE_STATUS_GENERATING and getattr(voice, "voice_task_id", None):
        payload = await get_suno_voice_record_info(str(voice.voice_task_id))
        provider_status = extract_suno_voice_status(payload).lower()
        provider_voice_id = extract_suno_provider_voice_id(payload) or getattr(voice, "voice_id", None)
        error = extract_suno_voice_error(payload)
        if _suno_status_contains(provider_status, SUNO_VOICE_FAILED_STATUSES):
            return await repo.update_suno_voice(
                session,
                voice.id,
                status=SUNO_VOICE_STATUS_FAILED,
                error_msg=error or "Failed to create Suno voice",
            )
        if provider_voice_id and provider_status == "success":
            is_available = True
            try:
                is_available = await check_suno_voice_available(str(voice.voice_task_id))
            except Exception as exc:
                logger.warning("Suno voice availability check failed voice=%s: %s", voice.id, exc)
            return await repo.update_suno_voice(
                session,
                voice.id,
                status=SUNO_VOICE_STATUS_READY if is_available else SUNO_VOICE_STATUS_GENERATING,
                voice_id=provider_voice_id,
                error_msg=None,
            )
        return voice

    return voice


@router.get("/music/voices", response_model=list[SunoVoiceOut])
async def list_suno_voices(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> list[SunoVoiceOut]:
    voices = await repo.list_suno_voices(session, user.id)
    return [SunoVoiceOut.from_voice(voice) for voice in voices]


@router.post("/music/voices", response_model=SunoVoiceOut, status_code=202)
async def create_suno_voice(
    file: UploadFile = File(...),
    name: str = Form(..., min_length=1, max_length=128),
    description: str | None = Form(default=None, max_length=1000),
    style: str | None = Form(default=None, max_length=256),
    language: str = Form(default="en", max_length=8),
    vocal_start_s: float = Form(default=0.0),
    vocal_end_s: float = Form(default=10.0),
    singer_skill_level: str | None = Form(default=None, max_length=32),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> SunoVoiceOut:
    start_s, end_s = _validate_suno_voice_segment(vocal_start_s, vocal_end_s)
    data = await _read_suno_voice_audio(file)
    try:
        source_audio_url = await upload_suno_voice_audio(
            data,
            filename=file.filename,
            content_type=file.content_type,
        )
        validate_task_id = await create_suno_voice_validation_task(
            voice_url=source_audio_url,
            vocal_start_s=start_s,
            vocal_end_s=end_s,
            language=_normalize_suno_voice_language(language),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Suno voice validation start failed user=%s: %s", user.id, exc)
        raise HTTPException(status_code=502, detail="Suno voice service error") from exc

    voice = await repo.create_suno_voice(
        session,
        user_id=user.id,
        name=name.strip()[:128],
        description=_clean_optional_text(description, 1000),
        style=_clean_optional_text(style, 256),
        source_audio_url=source_audio_url,
        validate_task_id=validate_task_id,
        language=_normalize_suno_voice_language(language),
        vocal_start_s=start_s,
        vocal_end_s=end_s,
        singer_skill_level=_clean_optional_text(singer_skill_level, 32),
    )
    return SunoVoiceOut.from_voice(voice)


@router.post("/music/voices/{voice_id}/refresh", response_model=SunoVoiceOut)
async def refresh_suno_voice(
    voice_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> SunoVoiceOut:
    voice = await repo.get_suno_voice(session, user.id, voice_id)
    if not voice:
        raise HTTPException(status_code=404, detail="Suno voice not found")
    try:
        refreshed = await _refresh_suno_voice(session, voice)
    except Exception as exc:
        logger.warning("Suno voice refresh failed voice=%s user=%s: %s", voice_id, user.id, exc)
        raise HTTPException(status_code=502, detail="Suno voice status error") from exc
    return SunoVoiceOut.from_voice(refreshed or voice)


@router.post("/music/voices/{voice_id}/verify", response_model=SunoVoiceOut, status_code=202)
async def verify_suno_voice(
    voice_id: int,
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> SunoVoiceOut:
    voice = await repo.get_suno_voice(session, user.id, voice_id)
    if not voice:
        raise HTTPException(status_code=404, detail="Suno voice not found")
    voice = await _refresh_suno_voice(session, voice)
    if (
        str(getattr(voice, "status", "") or "") != SUNO_VOICE_STATUS_AWAITING_VERIFICATION
        or not getattr(voice, "validate_task_id", None)
        or not getattr(voice, "validate_phrase", None)
    ):
        raise HTTPException(status_code=409, detail="Suno voice is not waiting for verification audio")

    data = await _read_suno_voice_audio(file)
    try:
        verify_url = await upload_suno_voice_audio(
            data,
            filename=file.filename,
            content_type=file.content_type,
        )
        voice_task_id = await create_suno_voice_generation_task(
            validate_task_id=str(voice.validate_task_id),
            verify_url=verify_url,
            voice_name=str(voice.name),
            description=getattr(voice, "description", None),
            style=getattr(voice, "style", None),
            singer_skill_level=getattr(voice, "singer_skill_level", None),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Suno voice generation start failed voice=%s user=%s: %s", voice_id, user.id, exc)
        raise HTTPException(status_code=502, detail="Suno voice service error") from exc

    updated = await repo.update_suno_voice(
        session,
        voice.id,
        status=SUNO_VOICE_STATUS_GENERATING,
        verify_audio_url=verify_url,
        voice_task_id=voice_task_id,
        error_msg=None,
    )
    return SunoVoiceOut.from_voice(updated or voice)


# ── music generation ──────────────────────────────────────────────────────────

@router.post("/generate/music", response_model=GenerationOut, status_code=202)
async def create_music_generation(
    body: MusicGenRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
    surface: str = "miniapp",
) -> GenerationOut:
    """Start Suno music generation. Returns immediately; poll /generations/{id}."""
    from api.music_service import create_music_task, register_miniapp_task

    selected_music_model = await _resolve_active_music_model(session, body.model)
    if body.quoted_credits is not None and not getattr(selected_music_model, "is_active", False):
        raise HTTPException(status_code=409, detail="Эта модель больше недоступна. Обновите студию.")
    selected_music_key = getattr(selected_music_model, "model_key", None) or str(body.model or MUSIC_MODEL_KEY)
    music_credits = float(getattr(selected_music_model, "credits", 0) or 0) if selected_music_model else await _resolve_music_credits(session, body.model)

    if body.quoted_credits is not None and (body.model != selected_music_key or body.quoted_credits != music_credits):
        raise HTTPException(status_code=409, detail="Стоимость изменилась. Обновите студию перед запуском.")

    def current_shortfall() -> str:
        missing = max(0.0, music_credits - float(user.credits or 0))
        return f"Не хватает {missing:g} кредитов для этого трека."

    if user.credits < music_credits:
        if body.quoted_credits is not None:
            raise HTTPException(status_code=402, detail=current_shortfall())
        raise HTTPException(
            status_code=402,
            detail=f"Insufficient credits: need {music_credits}, have {user.credits}",
        )

    await _reconcile_user_active_generations(session, user.id)
    active = await repo.count_user_active_generations(session, user.id)
    if active >= MAX_CONCURRENT:
        raise HTTPException(status_code=429, detail="Too many concurrent generations")

    voice = None
    voice_provider_id = None
    custom_style = body.style
    if body.voice_record_id is not None:
        voice = await repo.get_suno_voice(session, user.id, body.voice_record_id)
        if not voice:
            raise HTTPException(status_code=404, detail="Suno voice not found")
        voice = await _refresh_suno_voice(session, voice)
        if str(getattr(voice, "status", "") or "") != SUNO_VOICE_STATUS_READY or not getattr(voice, "voice_id", None):
            raise HTTPException(status_code=409, detail="Suno voice is not ready yet")
        if body.instrumental:
            raise HTTPException(status_code=422, detail="Custom voice cannot be used with instrumental mode")
        if not (body.style or getattr(voice, "style", None)):
            raise HTTPException(status_code=422, detail="Music style is required when using a custom voice")
        if not body.title:
            raise HTTPException(status_code=422, detail="Track title is required when using a custom voice")
        voice_provider_id = str(getattr(voice, "voice_id", "") or "")
        custom_style = body.style or getattr(voice, "style", None)

    try:
        build_music_generation_payload(
            body.prompt,
            body.instrumental,
            model_key=selected_music_key,
            title=body.title,
            style=custom_style,
            voice_id=voice_provider_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    ok = await repo.spend_credits(session, user.id, music_credits)
    if not ok:
        if body.quoted_credits is not None:
            await session.refresh(user, attribute_names=["credits"])
            if user.credits < music_credits:
                raise HTTPException(status_code=402, detail=current_shortfall())
        raise HTTPException(status_code=402, detail="Failed to spend credits")

    gen = await repo.create_generation(
        session, user.id, selected_music_key, GenerationType.music,
        body.prompt, music_credits,
    )

    try:
        task_id = await create_music_task(
            body.prompt,
            body.instrumental,
            model_key=selected_music_key,
            title=body.title,
            style=custom_style,
            voice_id=voice_provider_id,
        )
    except Exception as exc:
        logger.error("miniapp music gen error user=%s: %s", user.id, exc)
        if await repo.fail_generation(session, gen.id, str(exc)):
            await repo.add_credits(session, user.id, music_credits)
        raise HTTPException(status_code=502, detail="Music generation service error")

    await repo.update_generation_task(session, gen.id, task_id_for_surface(task_id, surface))
    register_miniapp_task(task_id, gen.id)

    await session.refresh(gen)
    return _gen_out(gen)


# ── generation status / history ───────────────────────────────────────────────

@router.get("/generations/{gen_id}", response_model=GenerationOut)
async def get_generation(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> GenerationOut:
    """Poll a single generation for status and result_url."""
    gen = await repo.get_generation_by_id(session, gen_id)
    if not gen or gen.user_id != user.id:
        raise HTTPException(status_code=404, detail="Generation not found")
    if not _neironych_video_status_is_background_only(gen):
        gen = await _reconcile_generation_status(session, gen)
    remix_counts = await repo.get_public_generation_remix_counts(session, [gen])
    return _gen_out(gen, remixes=remix_counts.get(gen.id))


@router.get("/history", response_model=list[GenerationOut])
async def get_history(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> list[GenerationOut]:
    """Paginated generations for the current user, newest first."""
    # Reconcile only the first page: provider polling is per active
    # generation, and re-running it for every bootstrap page would multiply
    # external calls P×K. Later pages are stable history; their pending
    # items (if any) converge on the next offset=0 poll / refresh.
    if offset == 0:
        await _reconcile_user_active_generations(session, user.id)
    gens = await repo.get_user_history(session, user.id, limit=limit, offset=offset)
    remix_counts = await repo.get_public_generation_remix_counts(session, gens)
    return [_gen_out(g, remixes=remix_counts.get(g.id)) for g in gens]


# ── feed ──────────────────────────────────────────────────────────────────────

@router.get("/feed")
async def get_feed(
    source: str = Query(default="recent", pattern="^(recent|top_day|top)$"),
    limit: int = Query(default=10000, ge=1),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> list[dict]:
    """Public image feed — prompt is hidden from non-authors."""
    if source == "top_day":
        cards = await repo.get_top_day_generations(session, limit=limit)
    elif source == "top":
        cards = await repo.get_top_generations(session, limit=limit)
    else:
        cards = await repo.get_feed_generations(session, limit=limit)
    return [_feed_card_out(c, user) for c in cards]


@router.get("/feed/{gen_id}")
async def get_feed_item(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Hydrate shared posts with the same media and privacy contract as the list."""
    card = await repo.get_feed_generation_card(session, gen_id, require_media=False)
    if card is None:
        raise HTTPException(status_code=404, detail="Post not found")
    return _feed_card_out(card, user)


@router.post("/generations/{gen_id}/share", status_code=200)
async def share_generation(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Publish own generation to the public feed and return its repost link."""
    existing = await repo.get_generation_by_id(session, gen_id)
    if not existing or existing.user_id != user.id:
        raise HTTPException(status_code=404, detail="Generation not found")
    gen_type = getattr(getattr(existing, "gen_type", None), "value", getattr(existing, "gen_type", None))
    if _generation_prompt_hidden(existing) and gen_type != GenerationType.video.value:
        raise HTTPException(status_code=403, detail="Cannot publish a feed remix")

    gen = await repo.share_to_feed(session, gen_id, user.id)
    if not gen:
        raise HTTPException(status_code=404, detail="Generation not found or not ready")
    link = _public_miniapp_link(feed_id=gen.id)
    return {"id": gen.id, "is_public_feed": gen.is_public_feed, "link": link}


@router.post("/feed/{gen_id}/remove", status_code=200)
async def remove_feed_post(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Remove own generation from the public feed."""
    gen = await repo.remove_from_feed(session, gen_id, user.id)
    if not gen:
        raise HTTPException(status_code=404, detail="Post not found or not yours")
    return {"id": gen.id, "is_public_feed": gen.is_public_feed}


@router.post("/feed/{gen_id}/like", status_code=200)
async def like_feed_post(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
    _: User = Depends(get_miniapp_user),
) -> dict:
    gen = await repo.like_feed_generation(session, gen_id)
    if not gen:
        raise HTTPException(status_code=404, detail="Post not found")
    return {"likes_count": gen.likes_count}


def _feed_source_reference_urls(source: Generation, source_image_url: str | None) -> list[str]:
    """Never feed an MP4 from the source post into an image-reference slot."""
    explicit_image = _normalize_public_urls(source_image_url)
    if explicit_image:
        source_urls = _generation_result_urls(source)
        return [
            _canonical_feed_source_reference(source, url, source_urls)
            for url in explicit_image
        ]
    gen_type = getattr(getattr(source, "gen_type", None), "value", getattr(source, "gen_type", None))
    if gen_type == GenerationType.video.value:
        return []
    return _generation_result_urls(source)


def _canonical_feed_source_reference(source: Generation, url: str, source_urls: list[str]) -> str:
    return canonical_feed_source_reference(source, url, source_urls)


def _prepare_feed_remix_inputs(
    source: Generation, body: FeedRemixRequest, *, user_id: int | None = None,
    recipe_source: Generation | None = None,
) -> tuple[str, list[str], FeedRemixRequest, bool, bool, bool]:
    """Return normalized inputs and original-recipe provenance for photo repeats."""
    from core.canonical_private_edit import generation_has_private_refs

    if user_id is not None and getattr(source, "user_id", None) == user_id and generation_has_private_refs(source):
        raise HTTPException(422, "Приватные референсы нужно открыть в новом редакторе; поцелуи не списаны.")
    if getattr(source, "model", None) == "happywan":
        raise HTTPException(409, "Открой повтор в студии HappyWan.")
    if body.duration_override is not None and body.model not in VIDEO_CAPS:
        if body.model != "midjourney-video":
            raise HTTPException(status_code=422, detail="Длительность доступна только для видео")
        try:
            resolve_repeat_duration(body.model, 5, body.duration_override)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    source_urls = _generation_result_urls(source)
    source_type = getattr(getattr(source, "gen_type", None), "value", getattr(source, "gen_type", None))
    if source_type == "image":
        def validated_scene(url: str) -> str:
            try:
                return validated_feed_source_reference(source, url, source_urls)
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail="Выбранное фото недоступно или выбор устарел. Выберите фото заново в ленте; поцелуи не списаны.",
                ) from exc

        # Only server-resolved output bindings survive a restored payment draft.
        # Same-source aliases in any slot must never become identity inputs.
        body = body.model_copy(update={
            "source_image_url": validated_scene(body.source_image_url) if body.source_image_url else None,
            "image_url": validated_scene(body.image_url) if body.image_url and is_feed_source_alias(source, body.image_url) else body.image_url,
            "reference_urls": [
                validated_scene(url) if is_feed_source_alias(source, url) else url
                for url in body.reference_urls or []
            ],
        })
    requested_refs = list(dict.fromkeys(
        _canonical_feed_source_reference(source, url, source_urls)
        for url in _normalize_public_urls(
            body.source_image_url, body.image_url, *(body.reference_urls or []),
        )
    ))
    # A feed card is the rendered OUTPUT. Replaying a creator's video must
    # use the source generation's INPUT recipe, not the published MP4.
    if source_type == "video":
        original_videos = original_feed_video_references(source)
        creator_inputs = original_feed_video_inputs(source) or {}
        creator_audio, _, _ = seedance25_adapter._control_payload(
            seedance25_adapter._list(creator_inputs.get("audio_ids")),
        ) if body.model == SEEDANCE25_MODEL_KEY else ([], [], {})
        if body.model in WAN30_MODELS and original_videos is None:
            raise HTTPException(
                status_code=422,
                detail="Исходные параметры Wan не сохранены. Готовое видео не заменяет оригинал; кредиты не списаны.",
            )
        if original_videos is not None:
            if body.model not in VIDEO_CAPS or body.model != getattr(source, "model", None):
                raise HTTPException(status_code=422, detail="Для точного повтора выбери модель автора")
            if creator_audio:
                raise HTTPException(status_code=422, detail=PRIVATE_AUDIO_REPEAT_ERROR)
            if body.audio_ids or body.character_ids or body.seed is not None:
                raise HTTPException(status_code=422, detail="Точный повтор не принимает дополнительные аудио и управляющие референсы")
            # Older clients may submit the public MP4 as if it were a photo.
            if any(url in source_urls for url in requested_refs):
                raise HTTPException(status_code=422, detail="Для повтора загрузи фото вместо готового видео автора")
            if any(urlparse(url).path.lower().endswith((".mp4", ".webm", ".mov", ".m4v")) for url in requested_refs):
                raise HTTPException(status_code=422, detail="Фото-референс не может быть видео")
            if body.video_url and body.video_url not in source_urls:
                raise HTTPException(status_code=422, detail="Нельзя добавлять новый видео-референс к повтору из ленты")
            caps = VIDEO_CAPS.get(body.model, {})
            supports_photo = supports_feed_source_media(caps, "image")
            supports_text = "text" in caps.get("modes", [])
            if not requested_refs and supports_photo:
                raise HTTPException(status_code=422, detail="Для повтора с исходным промптом загрузи своё фото")
            if requested_refs and not supports_photo:
                raise HTTPException(status_code=422, detail="Модель автора не принимает фото. Доступен повтор по тексту.")
            if not requested_refs and not supports_text and not original_videos:
                raise HTTPException(status_code=422, detail="Для повтора нет совместимых входных референсов")
            if original_videos and not supports_feed_source_media(caps, "video"):
                raise HTTPException(status_code=422, detail="Модель не поддерживает исходный видео-референс автора")
            if len(original_videos) > 1 and body.model not in (WAN30_MODELS | {SEEDANCE25_MODEL_KEY}):
                raise HTTPException(status_code=422, detail="Модель не поддерживает несколько исходных видео")
            limit = int(caps.get("max_refs", 1) or 1)
            if original_videos and caps.get("max_refs_with_video") is not None:
                limit = min(limit, int(caps["max_refs_with_video"]))
            if len(requested_refs) > limit:
                raise HTTPException(status_code=422, detail=f"Модель поддерживает до {limit} фото-референсов")
            video_url = original_videos[0] if original_videos else None
            extra_videos = [
                f"__apix_seedance25:video_ref={url}" for url in original_videos[1:]
            ] if body.model == SEEDANCE25_MODEL_KEY else []
            multimodal = bool(caps.get("auto_route_by_inputs") and "multimodal" in caps.get("modes", []))
            replay_settings = {}
            source_duration = creator_inputs.get("duration")
            if isinstance(source_duration, int) and not isinstance(source_duration, bool) and 2 <= source_duration <= 30:
                replay_settings["duration"] = source_duration
            for field, choices in (
                ("aspect_ratio", "aspect_ratios"),
                ("resolution", "resolutions"),
            ):
                allowed = caps.get(choices, [])
                override = getattr(body, f"{field}_override")
                if override is not None:
                    if override not in allowed:
                        raise HTTPException(
                            status_code=422,
                            detail="Выбранный формат или разрешение больше недоступны",
                        )
                    replay_settings[field] = override
                elif isinstance(creator_inputs.get(field), str) and creator_inputs[field] in allowed:
                    replay_settings[field] = creator_inputs[field]
            source_grok_mode = creator_inputs.get("grok_mode") or creator_inputs.get("mode")
            if source_grok_mode in caps.get("mode_options", []):
                replay_settings["grok_mode"] = source_grok_mode
            body = body.model_copy(update={
                **replay_settings,
                "mode": "multimodal" if multimodal and (requested_refs or original_videos) else (
                    "image" if requested_refs else "video" if original_videos else "text"
                ),
                "video_url": video_url,
                "video_start": 0,
                "video_end": None,
                "audio_ids": [*body.audio_ids, *extra_videos],
            })
            logger.info(
                "feed_creator_replay source_gen=%s model=%s photo_refs=%s original_video_refs=%s personalized=%s",
                source.id, body.model, len(requested_refs), len(original_videos), bool(body.change_request.strip()),
            )
            try:
                prompt = apply_feed_video_personalization(body.model, source.prompt, body.change_request)
            except FeedRemixUnavailable as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            required_photos = required_feed_reader_photos(body.model, creator_inputs, prompt)
            if required_photos is not None and len(requested_refs) < required_photos:
                raise HTTPException(
                    status_code=422,
                    detail=reader_photo_shortfall_message(required_photos, len(requested_refs)),
                )
            return prompt, requested_refs, body, True, False, False

    image_repeat = source_type == "image" and body.model in (IMAGE_CAPS.keys() | _MJ_STUDIO_IMAGE_MODELS)
    own_recipe = image_repeat and user_id is not None and owned_generation_prompt_is_visible(source, user_id)
    identity_refs = feed_identity_references(source, requested_refs) if image_repeat else requested_refs
    recipe_model_supported = (
        body.model == "midjourney-imagine"
        or "image" in IMAGE_CAPS.get(body.model, {}).get("modes", [])
    )
    if image_repeat and not own_recipe and not recipe_model_supported:
        raise HTTPException(status_code=422, detail="Эта модель не поддерживает повтор по промпту и фото; поцелуи не списаны.")
    if image_repeat and not own_recipe and not identity_refs:
        raise HTTPException(status_code=422, detail="Для повтора фото из ленты загрузи своё фото; поцелуи не списаны.")
    recipe_source = recipe_source or source
    original_recipe_replay = bool(
        image_repeat and recipe_model_supported and identity_refs and user_id is not None
        and feed_image_original_recipe_allowed(
            source, user_id=user_id, model_key=body.model,
            enabled=settings.FEED_ORIGINAL_RECIPE_ENABLED,
        )
    )
    if image_repeat and not own_recipe and not original_recipe_replay:
        raise HTTPException(status_code=422, detail="Повтор по промпту автора временно недоступен; поцелуи не списаны.")
    has_user_inputs = bool(
        (bool(identity_refs) if image_repeat else any(url not in source_urls or source_type != "image" for url in requested_refs))
        or (body.video_url and (source_type != "video" or body.video_url not in source_urls))
        or body.audio_ids or body.character_ids
    )
    personalized = bool(body.change_request.strip() or has_user_inputs)
    if not personalized:
        user_refs = [
            _canonical_feed_source_reference(source, url, source_urls)
            for url in _normalize_public_urls(body.image_url, *(body.reference_urls or []))
        ]
        source_refs = _feed_source_reference_urls(source, body.source_image_url)
        if body.model in IMAGE_CAPS:
            refs = user_refs or source_refs
        else:
            refs = source_refs + user_refs
        return _build_feed_remix_prompt(source.prompt, ""), list(dict.fromkeys(refs)), body, False, own_recipe, False

    caps = (
        IMAGE_CAPS.get(body.model) or VIDEO_CAPS.get(body.model)
        or _MJ_IMAGE_CAPS.get(body.model) or _MJ_VIDEO_CAPS.get(body.model) or {}
    )
    explicit_source_url = (
        _canonical_feed_source_reference(source, body.source_image_url, source_urls)
        if body.source_image_url else None
    )
    source_url = (
        explicit_source_url if source_type == "image" and explicit_source_url in source_urls
        else source_urls[0] if source_urls else None
    )
    applicable = bool(source_url) and supports_feed_source_media(caps, source_type)
    if image_repeat and any(not public_url_is_available(url) for url in identity_refs):
        raise HTTPException(status_code=422, detail="Часть твоих фото недоступна. Загрузи их заново; поцелуи не списаны.")
    if original_recipe_replay:
        identity_refs = feed_identity_references(recipe_source, identity_refs)
        if not identity_refs:
            raise HTTPException(status_code=422, detail="Для повтора фото из ленты загрузи своё фото; поцелуи не списаны.")
        creator_settings = feed_image_recipe_source_parameters(recipe_source)
        if len(identity_refs) < creator_settings["required_images"]:
            raise HTTPException(
                status_code=422,
                detail=f"Для повтора по рецепту добавь {creator_settings['required_images']} своих фото; поцелуи не списаны.",
            )
        if any(ref in creator_settings["original_urls"] for ref in identity_refs):
            raise HTTPException(status_code=422, detail="Нельзя использовать приватный референс автора.")
        updated = {}
        if "aspect_ratio" not in body.model_fields_set and creator_settings["aspect_ratio"]:
            updated["aspect_ratio"] = creator_settings["aspect_ratio"]
        if "quality" not in body.model_fields_set and creator_settings["quality"]:
            updated["quality"] = creator_settings["quality"]
        if updated:
            body = body.model_copy(update=updated)
    try:
        if original_recipe_replay:
            # Creator's scene recipe with the reader's identity as the priority.
            # The finished author image is *not* a provider reference.
            prompt = str(recipe_source.prompt or "").strip()
            if body.change_request.strip():
                prompt += "\n\nИзменения, которые запросил пользователь для повтора: " + body.change_request.strip()
        elif image_repeat and own_recipe:
            if identity_refs and not supports_feed_source_media(caps, "image"):
                raise FeedRemixUnavailable("Модель не поддерживает фото-референсы.")
            prompt = build_owned_feed_image_prompt(source.prompt, body.change_request)
        elif image_repeat:
            prompt = build_feed_image_prompt(
                body.change_request, has_user_references=bool(identity_refs),
                has_source_media=applicable, scene_first=body.model in IMAGE_CAPS,
            )
        else:
            prompt = _build_feed_remix_prompt(
                "", body.change_request,
                has_user_references=has_user_inputs, has_source_media=applicable,
            )
    except FeedRemixUnavailable as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.model == "midjourney-blend" and body.change_request.strip():
        raise HTTPException(status_code=422, detail="Blend does not support text edits; select an image edit model")

    multimodal = bool(caps.get("auto_route_by_inputs") and "multimodal" in caps.get("modes", []))
    if source_type == "image":
        refs = (
            identity_refs if image_repeat and (own_recipe or original_recipe_replay) and identity_refs
            else order_feed_image_references(source_url, identity_refs, source_first=body.model in IMAGE_CAPS)
        )
        body = body.model_copy(update={"mode": "multimodal" if multimodal else "image"})
    else:
        if body.video_url and body.video_url != source_url:
            raise HTTPException(status_code=422, detail="A feed edit requires the original public video; remove the additional video")
        refs = requested_refs
        body = body.model_copy(update={"video_url": source_url, "mode": "multimodal" if multimodal else ("image" if refs else "video")})
        if body.model == SEEDANCE25_MODEL_KEY:
            prompt = feed_video_edit_prompt(prompt)
    max_refs = int(caps.get("max_refs", 1) or 1)
    if len(refs) > max_refs:
        suffix = "" if original_recipe_replay else ", including the source post"
        raise HTTPException(status_code=422, detail=f"Model supports at most {max_refs} reference image(s){suffix}")
    return prompt, refs, body, True, bool(image_repeat and own_recipe), original_recipe_replay


async def _feed_recipe_source(session: AsyncSession, source: Generation, model_key: str) -> Generation:
    source_kind = getattr(getattr(source, "gen_type", None), "value", getattr(source, "gen_type", None))
    if (model_key not in IMAGE_CAPS and model_key != "midjourney-imagine") or (
        source_kind != "image" or not getattr(source, "source_feed_gen_id", None)
    ):
        return source
    origin = await resolve_feed_image_recipe_origin(
        source, lambda generation_id: repo.get_public_feed_generation(session, generation_id),
    )
    if origin is None or not str(getattr(origin, "prompt", "") or "").strip():
        raise HTTPException(status_code=422, detail="Исходный рецепт автора недоступен; поцелуи не списаны.")
    return origin



async def _normalize_feed_video_inputs(
    body: FeedRemixRequest, prompt: str, refs: list[str],
    *, source: Generation | None = None, audio_owner_id: int | None = None,
) -> dict[str, Any]:
    """Use the installed model normalizer and identical pre-charge edit billing."""
    restored = {}
    if body.model in WAN30_MODELS and source is not None:
        inputs = original_feed_video_inputs(source)
        if inputs is not None:
            try:
                restored = restore_feed_recipe(body.model, inputs, refs)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            body = body.model_copy(update={
                **{k: restored[k] for k in ("mode", "duration", "resolution", "aspect_ratio", "seed") if k in restored},
                **({"video_url": restored["reference_video_url"]} if restored else {}),
            })
    normalized = _normalize_video_request(
        model_key=body.model, mode=body.mode, duration=body.duration,
        aspect_ratio=body.aspect_ratio, resolution=body.resolution,
        image_url=refs[0] if refs else None, reference_urls=refs[1:],
        video_url=body.video_url, video_start=body.video_start, video_end=body.video_end,
        audio_ids=body.audio_ids, character_ids=body.character_ids,
        seed=body.seed, grok_mode=body.grok_mode,
    )
    if body.model in WAN30_MODELS:
        normalized.update(restored)
    try:
        normalized["duration"] = resolve_repeat_duration(body.model, normalized["duration"], body.duration_override)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.model == SEEDANCE25_MODEL_KEY:
        audios, _, controls = seedance25_adapter._control_payload(
            [str(item) for item in (normalized.get("audio_ids") or [])]
        )
        identity_transfer = bool(controls.get("identity_transfer"))
        try:
            await validate_audio_references(audios, owner_id=audio_owner_id)
            duration = await seedance25_edit_billing_duration(
                prompt, normalized["reference_video_url"], force_edit=identity_transfer,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, RuntimeError) as exc:
            logger.warning("Seedance feed source preflight unavailable: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Не удалось проверить исходное видео. Попробуй позже; поцелуи не списаны.") from exc
        if duration is not None:
            if body.duration_override is not None:
                raise HTTPException(status_code=422, detail="Длительность определяется исходным видео; изменить её нельзя.")
            normalized.update(
                duration=duration, billing_duration=duration, provider_duration=-1,
                aspect_ratio="adaptive", seedance_video_edit=True,
            )
    from api.genjutsu_adapter import MODEL_KEYS as GENJUTSU_MODEL_KEYS
    from api.genjutsu_adapter import resolve_source_duration_seconds
    if body.model in GENJUTSU_MODEL_KEYS:
        try:
            measured = await resolve_source_duration_seconds(normalized["reference_video_url"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail="Не удалось проверить исходное видео; поцелуи не списаны.") from exc
        normalized.update(duration=measured, billing_duration=measured, seedance_video_edit=True)
    return normalized


def _normalize_feed_midjourney_request(
    body: FeedRemixRequest, prompt: str, reference_urls: list[str],
) -> dict[str, Any]:
    """One validation path for read-only quote and paid submission."""
    caps = (_MJ_VIDEO_CAPS if body.model in _MJ_VIDEO_MODELS else _MJ_IMAGE_CAPS).get(body.model, {})
    refs = reference_urls
    max_refs = int(caps.get("max_refs", 1) or 1)
    if body.model == "midjourney-blend" and len(refs) < 2:
        raise HTTPException(status_code=422, detail="Blend requires at least 2 reference images")
    if body.model in _MJ_VIDEO_MODELS and not refs:
        raise HTTPException(status_code=422, detail="Midjourney Video requires a reference image")
    if len(refs) > max_refs:
        raise HTTPException(status_code=422, detail=f"Model supports at most {max_refs} reference image(s)")
    ratio = None
    if body.model in _MJ_STUDIO_IMAGE_MODELS:
        ratio = _normalize_choice(body.aspect_ratio, caps.get("aspect_ratios", []), field_name="aspect ratio")
    if body.model == "midjourney-imagine" and not prompt.strip():
        raise HTTPException(status_code=422, detail="Prompt is required")
    return {
        "gen_type": "video" if body.model in _MJ_VIDEO_MODELS else "image",
        "reference_urls": refs,
        "aspect_ratio": ratio,
        "motion": body.grok_mode if body.grok_mode in {"low", "high"} else "low",
    }


async def _required_feed_photo1_instruction(session: AsyncSession) -> str:
    try:
        return await get_feed_recipe_identity_instruction(session)
    except (RuntimeError, ValueError, SQLAlchemyError) as exc:
        logger.error("feed_photo_recipe_identity_policy_unavailable error_type=%s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Настройка переноса лица временно недоступна; поцелуи не списаны.",
        ) from exc


@router.post("/feed/{gen_id}/remix/quote")
async def quote_feed_remix(
    gen_id: int,
    body: FeedRemixRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict[str, Any]:
    """Read-only exact DB tariff quote, with no reservation or paid submission."""
    if body.model in KLING4_MODELS:
        await require_kling4_access(session, user)
        raise HTTPException(status_code=422, detail="Открой Kling 4 в студии: роли материалов требуют отдельного подтверждения")
    source = await repo.get_public_feed_generation(session, gen_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Post not found or not public")

    recipe_source = await _feed_recipe_source(session, source, body.model)
    repeat_prompt, repeat_refs, body, _, _, original_recipe_replay = _prepare_feed_remix_inputs(
        source, body, user_id=user.id, recipe_source=recipe_source,
    )
    if original_recipe_replay:
        instruction = await _required_feed_photo1_instruction(session)
        repeat_prompt = build_feed_image_recipe_prompt(
            repeat_prompt, identity_instruction=instruction,
        )
    _validate_image_prompt_request(body.model, repeat_prompt)
    gen_type: str
    count = 1
    edit_quote = {}
    wan_quote = None
    cost_row = None

    if body.model in (_MJ_STUDIO_IMAGE_MODELS | _MJ_VIDEO_MODELS):
        gen_type = "video" if body.model in _MJ_VIDEO_MODELS else "image"
        cost_row = await repo.get_model_cost(session, body.model)
        _normalize_feed_midjourney_request(
            body, repeat_prompt, repeat_refs,
        )
    else:
        try:
            VideoModel(body.model)
            gen_type = "video"
        except ValueError:
            try:
                ImageModel(body.model)
                gen_type = "image"
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Unknown model") from exc

        if gen_type == "video":
            video_refs = repeat_refs
            normalized = await _normalize_feed_video_inputs(
                body, repeat_prompt, video_refs, source=source, audio_owner_id=getattr(user, "tg_id", None),
            )
            has_video_input = (
                body.model == GEMINI_OMNI_VIDEO_MODEL
                and bool(normalized["reference_video_url"])
            )
            if body.model in WAN30_MODELS:
                _, wan_quote = await _wan30_checkout_quote(
                    body, repeat_prompt, normalized, session, options=recipe_options(normalized),
                )
            else:
                cost_row = await repo.resolve_video_model_cost(
                    session, body.model,
                    duration=None if has_video_input else normalized["duration"],
                    resolution=normalized["resolution"],
                )
            count = int(normalized["duration"])
            if normalized.get("seedance_video_edit"):
                edit_quote = {"source_video_edit": True, "effective_duration_seconds": count}
            edit_quote.update(duration_offer(body.model, body.duration, count, source_edit=bool(normalized.get("seedance_video_edit"))))
        else:
            image_refs = repeat_refs
            _, quality = _normalize_image_request(
                model_key=body.model,
                reference_urls=image_refs,
                aspect_ratio=body.aspect_ratio,
                quality=body.quality,
            )
            max_refs = int(IMAGE_CAPS.get(body.model, {}).get("max_refs", FEED_REMIX_MAX_REFS) or FEED_REMIX_MAX_REFS)
            if len(image_refs) > max_refs:
                raise HTTPException(status_code=422, detail=f"Model supports at most {max_refs} reference image(s)")
            if body.model in MULTI_IMAGE_MODELS and body.count not in IMAGE_CAPS[body.model]["counts"]:
                raise HTTPException(status_code=422, detail="Выбери от 1 до 4 изображений")
            cost_row = await repo.resolve_image_model_cost(session, body.model, quality=quality)
            count = body.count

    if body.model == "midjourney-video":
        edit_quote.update(duration_offer(body.model, 5, 5))
    if wan_quote is None and (cost_row is None or not bool(getattr(cost_row, "is_active", True))):
        raise HTTPException(status_code=422, detail="Model not available")

    nominal = wan_quote.credits if wan_quote else float(cost_row.credits)
    if gen_type == "video" and body.model not in _MJ_VIDEO_MODELS:
        if wan_quote:
            billing_seconds = _wan30_billable_seconds(wan_quote)
        else:
            billing_seconds, nominal = await _video_reference_price(
                normalized, VIDEO_CAPS.get(body.model, {}), nominal,
            )
        edit_quote.update({
            "output_seconds": billing_seconds.output,
            "reference_seconds": billing_seconds.references,
            "billable_seconds": billing_seconds.billable,
            "rate_credits_per_second": wan_quote.rate if wan_quote else float(cost_row.credits) if _is_per_second_video_model(VIDEO_CAPS.get(body.model, {})) else None,
        })
    elif gen_type == "image" and body.model not in _MJ_STUDIO_IMAGE_MODELS:
        nominal *= count

    unlimited = (
        gen_type == "image"
        and await repo.has_unlimited_image_model(session, user.id, body.model)
    )
    cost = round(0.0 if unlimited else nominal, 6)
    balance = round(float(user.credits or 0), 6)
    deficit = round(max(0.0, cost - balance), 6)
    plan = None
    if deficit:
        from api.trends_routes import _recommended_checkout_plan
        purchasable_plans = [
            candidate for candidate in await repo.get_active_price_plans(session)
            if payment_options_for_plan(candidate)
        ]
        recommended = _recommended_checkout_plan(purchasable_plans, deficit)
        if recommended:
            plan = {
                "key": str(recommended.key),
                "label": str(recommended.label),
                "credits": float(recommended.credits),
                "price_rub": float(recommended.price_rub),
                "payment_options": payment_options_for_plan(recommended),
            }

    logger.debug(
        "feed_remix_quote source_gen=%s user=%s model=%s type=%s count=%s cost=%s deficit=%s",
        gen_id, user.id, body.model, gen_type, count, cost, deficit,
    )
    return {
        "cost_credits": cost,
        "balance_credits": balance,
        "deficit_credits": deficit,
        "can_run": deficit <= 0,
        "recommended_plan": plan,
        "model": body.model,
        "gen_type": gen_type,
        **edit_quote,
    }


def _feed_remix_request_hash(gen_id: int, body: FeedRemixRequest, *, surface: str) -> str:
    """Freeze the requested paid inputs; the opaque key itself is not hashed in."""
    frozen = {
        "source_generation_id": gen_id,
        "surface": surface,
        "body": body.model_dump(mode="json", exclude={"idempotency_key"}),
    }
    return hashlib.sha256(
        json.dumps(frozen, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


async def _existing_feed_remix_claim_response(
    session: AsyncSession, user: User, claim: Any,
    *, source_id: int, request_hash: str,
) -> GenerationOut:
    if claim.source_generation_id != source_id or claim.request_hash != request_hash:
        raise HTTPException(
            status_code=409,
            detail={"code": "feed_remix_request_key_conflict", "message": "Ключ уже относится к другому запуску"},
        )
    if claim.generation_id is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "feed_remix_processing", "message": "Исходный запуск ещё обрабатывается; проверь его статус"},
        )
    previous = await repo.get_generation_by_id(session, claim.generation_id)
    if previous is None or previous.user_id != user.id:
        raise HTTPException(
            status_code=409,
            detail={"code": "feed_remix_unavailable", "message": "Результат запуска требует ручной проверки"},
        )
    return _gen_out(previous)


@router.get("/feed/remix-claim/{request_key}")
async def feed_remix_claim_status(
    request_key: str,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict[str, Any]:
    """Exact user-scoped read-only recovery; never creates or pays for a job."""
    if not (16 <= len(request_key) <= 128) or re.fullmatch(r"[A-Za-z0-9_-]+", request_key) is None:
        raise HTTPException(status_code=422, detail="Invalid feed-remix request key")
    claim = await feed_remix_claims.get_claim(session, user_id=user.id, request_key=request_key)
    if claim is None:
        return {"state": "unavailable", "task": None}
    if claim.generation_id is None:
        return {"state": "processing", "task": None}
    generation = await repo.get_generation_by_id(session, claim.generation_id)
    if generation is None or generation.user_id != user.id:
        return {"state": "unavailable", "task": None}
    return {"state": "complete", "task": _gen_out(generation).model_dump(mode="json")}


@router.post("/feed/{gen_id}/remix", response_model=GenerationOut, status_code=202)
async def remix_feed_post(
    gen_id: int,
    body: FeedRemixRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
    surface: str = "miniapp",
) -> GenerationOut:
    """
    Repeat a public post, or edit its public media without disclosing author text.
    """
    request_hash = (
        _feed_remix_request_hash(gen_id, body, surface=surface)
        if body.idempotency_key else None
    )
    if body.idempotency_key:
        previous_claim = await feed_remix_claims.get_claim(
            session, user_id=user.id, request_key=body.idempotency_key,
        )
        if previous_claim is not None:
            return await _existing_feed_remix_claim_response(
                session, user, previous_claim,
                source_id=gen_id, request_hash=request_hash,
            )

    async def reserve_before_charge() -> GenerationOut | None:
        if body.idempotency_key is None:
            return None  # Legacy clients remain compatible during rollout.
        claim, created = await feed_remix_claims.reserve_claim(
            session,
            user_id=user.id,
            request_key=body.idempotency_key,
            request_hash=request_hash,
            source_generation_id=gen_id,
        )
        if not created:
            return await _existing_feed_remix_claim_response(
                session, user, claim, source_id=gen_id, request_hash=request_hash,
            )
        return None

    async def release_proven_precharge_reject() -> None:
        if body.idempotency_key:
            await feed_remix_claims.release_precharge_claim(
                session, user_id=user.id,
                request_key=body.idempotency_key, request_hash=request_hash,
            )

    def precharge_denial_detail(message: str) -> str | dict[str, str]:
        # Only this exact code certifies no financial side effect happened.
        return (
            {"code": "feed_remix_precharge_denied", "message": message}
            if body.idempotency_key else message
        )

    async def link_before_provider_submit(generation_id: int) -> None:
        if body.idempotency_key and not await feed_remix_claims.link_generation(
            session, user_id=user.id,
            request_key=body.idempotency_key, generation_id=generation_id,
        ):
            # Charge may already be recorded; an unlinked claim must be
            # investigated, never retried or sent to the paid provider.
            raise HTTPException(
                status_code=503,
                detail="Запуск ожидает проверки. Повторная оплата заблокирована.",
            )

    if body.model in KLING4_MODELS:
        await require_kling4_access(session, user)
        raise HTTPException(status_code=422, detail="Открой Kling 4 в студии: роли материалов требуют отдельного подтверждения")
    source = await repo.get_public_feed_generation(session, gen_id)
    if not source:
        raise HTTPException(status_code=404, detail="Post not found or not public")

    recipe_source = await _feed_recipe_source(session, source, body.model)
    repeat_prompt, repeat_refs, body, personalized, own_recipe, original_recipe_replay = _prepare_feed_remix_inputs(
        source, body, user_id=user.id, recipe_source=recipe_source,
    )
    identity_instruction = None
    if original_recipe_replay:
        instruction = await _required_feed_photo1_instruction(session)
        identity_instruction = photo_one_identity_instruction(instruction)
        repeat_prompt = build_feed_image_recipe_prompt(
            repeat_prompt, identity_instruction=instruction,
        )
        logger.info(
            "feed_original_recipe_submit source_gen=%s user=%s model=%s references=%s",
            gen_id, user.id, body.model, len(repeat_refs),
        )
    _validate_image_prompt_request(body.model, repeat_prompt)
    feed_context = (
        {FEED_REMIX_CONTEXT_KEY: (
            feed_image_recipe_context(
                gen_id, repeat_prompt, identity_instruction,
            ) if original_recipe_replay else
            feed_image_remix_context(
                gen_id, repeat_prompt,
                source_image_url=(
                    (repeat_refs[0] if body.model in IMAGE_CAPS else repeat_refs[-1])
                    if repeat_refs else None
                ),
            )
            if body.model in IMAGE_CAPS and getattr(getattr(source, "gen_type", None), "value", getattr(source, "gen_type", None)) == "image"
            else feed_remix_context(gen_id, repeat_prompt)
        )} if personalized and not own_recipe else {}
    )

    if body.model in (_MJ_STUDIO_IMAGE_MODELS | _MJ_VIDEO_MODELS):
        source_prompt = (repeat_prompt or "").strip()
        model_cost = await repo.get_model_cost(session, body.model)
        if not model_cost or not getattr(model_cost, "is_active", True):
            raise HTTPException(status_code=422, detail="Model not available")

        normalized_mj = _normalize_feed_midjourney_request(body, source_prompt, repeat_refs)
        gen_type = normalized_mj["gen_type"]
        normalized_ratio = normalized_mj["aspect_ratio"]
        normalized_quality = "basic"
        refs = normalized_mj["reference_urls"]
        motion_value = normalized_mj["motion"]

        nominal_credits = float(model_cost.credits)
        await _reconcile_user_active_generations(session, user.id)
        active = await repo.count_user_active_generations(session, user.id)
        if active >= MAX_CONCURRENT:
            raise HTTPException(status_code=429, detail="Too many concurrent generations")

        existing_submission = await reserve_before_charge()
        if existing_submission is not None:
            return existing_submission

        if gen_type == "image":
            charge = await repo.charge_image_generation(
                session,
                user_id=user.id,
                model_key=body.model,
                amount=nominal_credits,
            )
            if not charge.allowed:
                await release_proven_precharge_reject()
                raise HTTPException(
                    status_code=402,
                    detail=precharge_denial_detail(f"Insufficient credits: need {nominal_credits}"),
                )
            total_credits = charge.charged_credits
        else:
            total_credits = nominal_credits
            if user.credits < total_credits:
                await release_proven_precharge_reject()
                raise HTTPException(
                    status_code=402,
                    detail=precharge_denial_detail(f"Insufficient credits: need {total_credits}"),
                )
            ok = await repo.spend_credits(session, user.id, total_credits)
            if not ok:
                await release_proven_precharge_reject()
                raise HTTPException(
                    status_code=402,
                    detail=precharge_denial_detail("Failed to spend credits"),
                )

        image_session_id: int | None = None
        if gen_type == "image":
            image_session = await repo.create_image_session(
                session=session,
                user_id=user.id,
                model=body.model,
                mode="image" if refs else "text",
                aspect_ratio=normalized_ratio,
                quality=normalized_quality,
                count=1,
                base_prompt=None if original_recipe_replay else source_prompt if personalized or own_recipe else None,
                prompt_provenance="user_supplied" if own_recipe else None,
                reference_file_id=None,
                reference_url=refs[0] if refs else None,
                reference_urls=refs,
            )
            image_session_id = image_session.id

        from db.models import GenerationType as GT
        gen_type_enum = GT.video if gen_type == "video" else GT.image
        gen = await repo.create_generation(
            session, user.id, body.model, gen_type_enum,
            source_prompt, total_credits,
            image_session_id=image_session_id,
            parent_generation_id=source.id if gen_type == "image" else None,
            action_type=ImageGenerationAction.remix if gen_type == "image" else None,
            source_feed_gen_id=None if own_recipe else gen_id,
            input_params=feed_context or None,
        )

        await link_before_provider_submit(gen.id)

        try:
            if body.model == "midjourney-imagine":
                submitted_prompt = f"{refs[0]} {source_prompt}".strip() if refs else source_prompt
                task_id = await midjourney_service.imagine(submitted_prompt, reference_url=refs[0] if refs else None)
            elif body.model == "midjourney-blend":
                blend_images = [await _data_uri_from_url(url) for url in refs]
                task_id = await midjourney_service.blend(
                    blend_images,
                    dimensions=MJDimensions(_MJ_BLEND_DIMENSIONS.get(normalized_ratio or "1:1", "SQUARE")),
                )
            else:
                task_id = await midjourney_service.submit_video(
                    image=refs[0],
                    motion=MJVideoMotion(motion_value),
                    prompt=source_prompt,
                )
        except Exception as exc:
            logger.error("feed Midjourney remix error user=%s gen=%s model=%s: %s", user.id, gen_id, body.model, exc)
            if await repo.fail_generation(session, gen.id, str(exc)):
                await repo.add_credits(session, user.id, total_credits)
            raise HTTPException(status_code=502, detail="Generation service error")

        await repo.update_generation_task(session, gen.id, task_id_for_surface(task_id, surface))
        await repo.increment_feed_share(session, gen_id)
        await session.refresh(gen)
        return _gen_out(gen)

    # Use the isolated repeat/edit inputs with the user-chosen model.
    try:
        model = VideoModel(body.model)
        gen_type = "video"
    except ValueError:
        try:
            img_model = ImageModel(body.model)
            gen_type = "image"
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Unknown model: {body.model!r}")

    normalized_video: dict[str, Any] | None = None
    wan_quote = None
    model_cost = None
    normalized_image_url: str | None = None
    normalized_ratio = body.aspect_ratio
    normalized_quality = body.quality or "basic"

    if gen_type == "video":
        video_refs = repeat_refs
        normalized_video = await _normalize_feed_video_inputs(
            body, repeat_prompt, video_refs, source=source, audio_owner_id=getattr(user, "tg_id", None),
        )
        has_gemini_omni_video_input = (
            body.model == GEMINI_OMNI_VIDEO_MODEL
            and bool(normalized_video["reference_video_url"])
        )
        if body.model in WAN30_MODELS:
            _, wan_quote = await _wan30_checkout_quote(
                body, repeat_prompt, normalized_video, session, options=recipe_options(normalized_video),
            )
        else:
            model_cost = await repo.resolve_video_model_cost(
                session,
                body.model,
                duration=None if has_gemini_omni_video_input else normalized_video["duration"],
                resolution=normalized_video["resolution"],
            )
    else:
        image_refs = repeat_refs
        if image_refs:
            normalized_image_url = image_refs[0] if len(image_refs) == 1 else image_refs
        else:
            normalized_image_url = None
        normalized_ratio, normalized_quality = _normalize_image_request(
            model_key=body.model,
            reference_urls=image_refs,
            aspect_ratio=body.aspect_ratio,
            quality=body.quality or "basic",
        )
        max_refs = int(IMAGE_CAPS.get(body.model, {}).get("max_refs", FEED_REMIX_MAX_REFS) or FEED_REMIX_MAX_REFS)
        if len(image_refs) > max_refs:
            raise HTTPException(status_code=422, detail=f"Model supports at most {max_refs} reference image(s)")
        if body.model in MULTI_IMAGE_MODELS and body.count not in IMAGE_CAPS[body.model]["counts"]:
            raise HTTPException(status_code=422, detail="Выбери от 1 до 4 изображений")
        model_cost = await repo.resolve_image_model_cost(session, body.model, quality=normalized_quality)

    if not model_cost and wan_quote is None:
        raise HTTPException(status_code=422, detail="Model not available")
    image_primary = (
        "neironych" if gen_type == "image" and body.model in MULTI_IMAGE_MODELS else
        (await get_nano21_route(session)).primary_provider
        if gen_type == "image" and body.model == ImageModel.NANO_BANANA_21.value
        else (await get_nano2_route(session)).primary_provider
        if gen_type == "image" and body.model == ImageModel.NANO_BANANA_2.value
        else (await get_nano_pro_route(session)).primary_provider
        if gen_type == "image" and body.model in NANO_PRO_MODELS
        else (await get_gpt25_route(session)).primary_provider
        if gen_type == "image" and body.model == ImageModel.GPT_IMAGE_25.value
        else (await get_gpt2_route(session)).primary_provider
        if gen_type == "image" and body.model in GPT_IMAGE_MODELS
        else (await get_seedream5_route(session)).primary_provider
        if gen_type == "image" and body.model in SEEDREAM_5_MODELS else None
    )

    if gen_type == "video":
        if wan_quote:
            billing_seconds = _wan30_billable_seconds(wan_quote)
            nominal_credits = wan_quote.credits
            normalized_video.update(wan_quote.stored_params())
            if body.quoted_credits is None or round(float(body.quoted_credits), 6) != round(nominal_credits, 6):
                raise HTTPException(status_code=409, detail={"code": "feed_remix_preadmission_price_changed", "message": "Цена Wan изменилась или не подтверждена. Проверь сумму и подтверди запуск."})
        else:
            billing_seconds, nominal_credits = await _video_reference_price(
                normalized_video, VIDEO_CAPS.get(body.model, {}), model_cost.credits,
            )
            try:
                _require_video_price_confirmation(body.quoted_credits, nominal_credits, billing_seconds)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                raise HTTPException(status_code=409, detail={"code": "feed_remix_preadmission_price_changed", "message": str(exc.detail)}) from exc
            if body.duration_override is not None and (body.quoted_credits is None or round(body.quoted_credits, 6) != round(nominal_credits, 6)):
                raise HTTPException(status_code=409, detail={"code": "feed_remix_preadmission_price_changed", "message": "Цена изменилась. Проверь сумму и подтверди запуск."})
        normalized_video.update({
            "billing_output_seconds": billing_seconds.output,
            "billing_reference_seconds": billing_seconds.references,
            "billing_total_seconds": billing_seconds.billable,
            "billing_rate": wan_quote.rate if wan_quote else float(model_cost.credits),
        })
    else:
        nominal_credits = float(model_cost.credits) * body.count

    await _reconcile_user_active_generations(session, user.id)
    active = await repo.count_user_active_generations(session, user.id)
    if active >= MAX_CONCURRENT:
        raise HTTPException(status_code=429, detail="Too many concurrent generations")

    existing_submission = await reserve_before_charge()
    if existing_submission is not None:
        return existing_submission

    if gen_type == "image":
        charge = await repo.charge_image_generation(
            session,
            user_id=user.id,
            model_key=body.model,
            amount=nominal_credits,
        )
        if not charge.allowed:
            await release_proven_precharge_reject()
            raise HTTPException(
                status_code=402,
                detail=precharge_denial_detail(f"Insufficient credits: need {nominal_credits}"),
            )
        total_credits = charge.charged_credits
    else:
        total_credits = nominal_credits
        if user.credits < total_credits:
            await release_proven_precharge_reject()
            raise HTTPException(
                status_code=402,
                detail=precharge_denial_detail(f"Insufficient credits: need {total_credits}"),
            )
        ok = await repo.spend_credits(session, user.id, total_credits)
        if not ok:
            await release_proven_precharge_reject()
            raise HTTPException(
                status_code=402,
                detail=precharge_denial_detail("Failed to spend credits"),
            )

    image_session_id: int | None = None
    if gen_type == "image":
        image_session = await repo.create_image_session(
            session=session,
            user_id=user.id,
            model=body.model,
            mode="image" if normalized_image_url else "text",
            aspect_ratio=normalized_ratio,
            quality=normalized_quality,
            count=body.count,
            base_prompt=None if original_recipe_replay else repeat_prompt if personalized or own_recipe else None,
            prompt_provenance="user_supplied" if own_recipe else None,
            reference_url=normalized_image_url,
            reference_urls=image_refs,
        )
        image_session_id = image_session.id

    from db.models import GenerationType as GT
    gen_type_enum = GT.video if gen_type == "video" else GT.image
    gen = await repo.create_generation(
        session, user.id, body.model, gen_type_enum,
        repeat_prompt, total_credits,
        image_session_id=image_session_id,
        parent_generation_id=source.id if gen_type == "image" else None,
        action_type=ImageGenerationAction.remix if gen_type == "image" else None,
        source_feed_gen_id=None if own_recipe else gen_id,
        input_params={**(normalized_video or {}), **feed_context} or None,
    )
    await link_before_provider_submit(gen.id)
    failed_generation_id = gen.id
    failed_user_id = user.id
    image_request_id = (
        neironych_image_adapter.client_request_id_for_generation(gen.id)
        if gen_type == "image" and (body.model in (MULTI_IMAGE_MODELS | {ImageModel.NANO_BANANA_21.value, ImageModel.NANO_BANANA_2.value, ImageModel.NANO_BANANA_PRO.value, ImageModel.NANO_BANANA_PRO_VIP.value})
            or body.model in (SEEDREAM_5_MODELS | GPT_IMAGE_MODELS)) else None
    )

    submission_context = (
        make_submission_context(session, gen.id, body.model, surface=surface)
        if gen_type == "video" else None
    )

    if submission_context and not await _register_seedance_callback_before_submit(
        session, gen.id, surface=surface,
    ):
        await session.refresh(gen)
        return _gen_out(gen)

    async def persist_kie_handoff() -> None:
        if not image_request_id:
            return
        saved = await repo.update_generation_task(
            session, gen.id, task_id_for_surface(neironych_image_adapter.encode_kie_handoff_id(image_request_id), surface),
            expected_task_id=task_id_for_surface(neironych_image_adapter.encode_task_id(image_request_id), surface),
        )
        if not saved:
            raise RuntimeError("Seedream KIE handoff lost generation ownership")

    async def persist_neironych_submission(request_id: str, snapshot: dict) -> None:
        saved = await (repo.persist_neironych_gpt_submission if body.model in GPT_IMAGE_MODELS else repo.persist_neironych_nano_pro_submission if body.model in NANO_PRO_MODELS
            else repo.persist_neironych_nano3_submission if body.model in MULTI_IMAGE_MODELS
            else repo.persist_neironych_nano2_submission)(
            session, gen.id, task_id_for_surface(neironych_image_adapter.encode_task_id(request_id), surface), snapshot,
        )
        if not saved:
            raise neironych_image_adapter.NeironychImageError(
                "Nano Banana 2 submission already admitted or finalized", request_id=request_id,
            )

    async def persist_remix_nexus_submission(request_id: str, snapshot: dict) -> None:
        saved = await repo.persist_nexus_image_submission(
            session, gen.id, task_id_for_surface(nexus_image_adapter.encode_submission_id(request_id), surface), snapshot
        )
        if not saved:
            raise nexus_image_adapter.NexusImageSubmissionUnknown(
                "Nexus submission already persisted or generation finalized",
                idempotency_key=request_id,
            )

    try:
        if image_request_id:
            initial_identity = (
                neironych_image_adapter.encode_task_id(image_request_id)
                if image_primary == "neironych" or body.model in SEEDREAM_5_MODELS
                else nexus_image_adapter.encode_submission_id(image_request_id)
            )
            await repo.update_generation_task(
                session, gen.id, task_id_for_surface(initial_identity, surface),
            )
        if gen_type == "video":
            result = await video_service.generate_video(
                model,
                repeat_prompt,
                image_url=normalized_video["image_url"],
                duration=normalized_video["duration"],
                aspect_ratio=normalized_video["aspect_ratio"],
                resolution=normalized_video["resolution"],
                reference_video_url=normalized_video["reference_video_url"],
                grok_mode=normalized_video["grok_mode"],
                audio_ids=normalized_video["audio_ids"],
                **({"seedance_audio_owner_id": getattr(user, "tg_id", None)} if body.model == SEEDANCE25_MODEL_KEY else {}),
                character_ids=normalized_video["character_ids"],
                video_start=normalized_video["video_start"],
                video_end=normalized_video["video_end"],
                seed=normalized_video["seed"],
                callback_url=callback_url_for_generation(
                    _kie_callback_url(), gen.id if submission_context else None,
                ),
                idempotency_key=f"apix-video-{gen.id}",
                **({"neironych_submission": submission_context} if submission_context else {}),
                **({"wan_request": wan_quote.request} if wan_quote else {}),
            )
        else:
            result = await image_service.generate_image(
                img_model,
                repeat_prompt,
                image_url=normalized_image_url,
                aspect_ratio=normalized_ratio,
                n=body.count,
                quality=normalized_quality,
                callback_url=callback_url_for_generation(_kie_callback_url(), gen.id) if body.model in SEEDREAM_5_MODELS else _kie_callback_url(),
                request_id=image_request_id,
                primary_provider=image_primary,
                before_nexus_submit=persist_remix_nexus_submission,
                before_neironych_submit=persist_neironych_submission,
                before_kie_submit=persist_kie_handoff,
            )
    except NeironychPreSubmitFailure:
        if await handle_submission_not_sent(session, failed_generation_id, submission_context):
            raise HTTPException(status_code=503, detail="Video was not submitted; credits restored")
        await session.refresh(gen)
        return _gen_out(gen)
    except NeironychSubmissionUnknown:
        await handle_submission_unknown(session, failed_generation_id, submission_context)
        await repo.increment_feed_share(session, gen_id)
        await session.refresh(gen)
        return _gen_out(gen)
    except KieSubmissionOutcomeUnknown:
        await session.rollback()
        if gen_type != "image":
            await repo.mark_kie_video_submission_unknown(session, failed_generation_id)
        await repo.increment_feed_share(session, gen_id)
        await session.refresh(gen)
        return _gen_out(gen)
    except nexus_image_adapter.NexusImageSubmissionUnknown as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="nexus",
            expected_task_id=task_id_for_surface(
                nexus_image_adapter.encode_submission_id(exc.idempotency_key), surface,
            ),
        ) if is_http_5xx(exc) else None
        if settlement is not None:
            logger.warning("Nexus remix HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            await session.refresh(gen)
            if not settlement[0] and gen.status in (
                GenerationStatus.pending, GenerationStatus.processing, GenerationStatus.done,
            ):
                await repo.increment_feed_share(session, gen_id)
            return _gen_out(gen)
        logger.warning(
            "Nexus remix awaiting reconciliation gen=%s idempotency_key=%s",
            gen.id, exc.idempotency_key,
        )
        await repo.increment_feed_share(session, gen_id)
        await session.refresh(gen)
        return _gen_out(gen)
    except nexus_image_adapter.NexusApiError as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="nexus",
        )
        if settlement is not None:
            logger.warning("Nexus remix HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            await session.refresh(gen)
            if not settlement[0] and gen.status in (
                GenerationStatus.pending, GenerationStatus.processing, GenerationStatus.done,
            ):
                await repo.increment_feed_share(session, gen_id)
            return _gen_out(gen)
        await repo.fail_generation_and_refund(
            session, gen.id, str(exc), refund_note="feed_image_nexus_error",
        )
        raise HTTPException(status_code=502, detail="Generation service error")
    except neironych_image_adapter.NeironychImageRejected as exc:
        await repo.fail_generation_and_refund(
            session, gen.id, "Генератор не принял запрос. Кредиты возвращены.",
            refund_note="image:neironych_not_accepted",
            **({"expected_task_id": task_id_for_surface(
                neironych_image_adapter.encode_task_id(image_request_id), surface,
            )} if image_request_id else {"require_missing_task_id": True}),
        )
        logger.warning("Neironych image definitively rejected gen=%s request_id=%s status=%s",
                       gen.id, exc.request_id, exc.status_code)
        await session.refresh(gen)
        return _gen_out(gen)
    except neironych_image_adapter.NeironychImageError as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="neironych",
            expected_task_id=task_id_for_surface(
                neironych_image_adapter.encode_task_id(image_request_id), surface,
            ),
        ) if is_http_5xx(exc) and image_request_id else None
        if settlement is not None:
            logger.warning("Neironych remix HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            await session.refresh(gen)
            if not settlement[0] and gen.status in (
                GenerationStatus.pending, GenerationStatus.processing, GenerationStatus.done,
            ):
                await repo.increment_feed_share(session, gen_id)
            return _gen_out(gen)
        logger.warning("Neironych remix awaiting reconciliation gen=%s request_id=%s",
                       gen.id, exc.request_id)
        await repo.increment_feed_share(session, gen_id)
        await session.refresh(gen)
        return _gen_out(gen)
    except Exception as exc:
        logger.error("feed remix error user=%s gen=%s: %s", failed_user_id, gen_id, exc)
        await session.rollback()
        await repo.fail_generation_and_refund(
            session, failed_generation_id, str(exc),
            refund_note="feed_video_remix" if gen_type == "video" else "feed_image_remix",
        )
        raise HTTPException(status_code=502, detail="Generation service error")

    if gen_type == "image" and not getattr(result, "is_async", True):
        gen, won = await _finish_direct_image_result(session, gen, result, surface=surface)
        if won:
            await _notify_direct_image_result_in_bot(
                user=user,
                gen=gen,
                result_urls=_generation_result_urls(gen),
                surface=surface,
            )
    elif has_paid_submission_journal(submission_context):
        try:
            saved = await persist_submission_result(
                session, gen.id, submission_context, result.task_id or "", surface=surface,
            )
        except Exception:
            logger.warning("Seedance remix identity persistence deferred gen=%s", failed_generation_id)
            await handle_submission_unknown(session, failed_generation_id, submission_context)
            saved = False
        if not saved:
            await session.refresh(gen)
            return _gen_out(gen)
    else:
        await repo.update_generation_task(
            session, gen.id, task_id_for_surface(result.task_id or "", surface),
            **({"expected_task_id": task_id_for_surface((neironych_image_adapter.encode_kie_handoff_id(image_request_id)
                    if body.model in SEEDREAM_5_MODELS else nexus_image_adapter.encode_submission_id(image_request_id)), surface)}
               if image_request_id else {}),
            **({"expected_task_id": ""} if submission_context else {}),
        )
    await repo.increment_feed_share(session, gen_id)
    await session.refresh(gen)
    return _gen_out(gen)


@router.get("/feed/{gen_id}/link")
async def get_feed_share_link(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Returns a shareable public Mini App link for a public post."""
    gen = await repo.increment_feed_share(session, gen_id)
    if not gen:
        raise HTTPException(status_code=404, detail="Public post not found")
    link = _public_miniapp_link(feed_id=gen_id)
    return {"link": link, "gen_id": gen_id}


@router.post("/generations/{gen_id}/share-library", status_code=200)
async def share_to_library(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Opt this generation's prompt into the public prompt library."""
    existing = await repo.get_generation_by_id(session, gen_id)
    if not existing or existing.user_id != user.id:
        raise HTTPException(status_code=404, detail="Generation not found")
    if _generation_prompt_hidden(existing):
        raise HTTPException(status_code=403, detail="Cannot save a feed remix prompt")

    gen = await repo.share_to_library(session, gen_id, user.id)
    if not gen:
        raise HTTPException(status_code=404, detail="Generation not found or not ready")
    return {"id": gen.id, "is_prompt_library": gen.is_prompt_library}


@router.post("/generations/{gen_id}/remove-library", status_code=200)
async def remove_from_library(
    gen_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Remove own generation's prompt from the public prompt library."""
    gen = await repo.remove_from_library(session, gen_id, user.id)
    if not gen:
        raise HTTPException(status_code=404, detail="Generation not found in your library")
    return {"id": gen.id, "is_prompt_library": gen.is_prompt_library}


# ── prompt library ────────────────────────────────────────────────────────────

@router.get("/prompts")
async def list_prompts(
    category: str | None = Query(default=None),
    source: str = Query(default="catalog"),
    tag: str | None = Query(default=None, min_length=1, max_length=32),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=40, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
    _: User = Depends(get_miniapp_user),
) -> dict:
    """Prompt marketplace: catalog plus bot-like top/popular/collection sources."""
    from db.models import PromptCategory
    from db.prompt_repository import (
        COLLECTION_TAGS,
        count_approved_prompts,
        get_approved_prompts,
        get_popular_prompts,
        get_prompts_by_tag,
        get_top_prompts,
    )

    cat = None
    if category:
        try:
            cat = PromptCategory(category)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Unknown category: {category!r}")

    if source in {"top", "top_today", "best"}:
        prompts = await get_top_prompts(session, limit=limit)
        total = len(prompts)
    elif source in {"popular", "trending"}:
        prompts = await get_popular_prompts(session, limit=limit)
        total = len(prompts)
    elif source == "tag":
        prompts = await get_prompts_by_tag(session, tag or "best", limit=limit)
        total = len(prompts)
    elif source == "collections":
        return {
            "total": len(COLLECTION_TAGS),
            "page": page,
            "limit": limit,
            "items": [
                {"key": key, "title": title, "source": "tag", "tag": key}
                for key, title in COLLECTION_TAGS.items()
            ],
        }
    else:
        prompts = await get_approved_prompts(session, category=cat, limit=limit, offset=(page - 1) * limit)
        total = await count_approved_prompts(session, category=cat)

    return {
        "total": total,
        "page": page,
        "limit": limit,
        "items": [_prompt_out(p) for p in prompts],
    }


@router.get("/prompts/my")
async def my_prompts(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Prompts submitted by the current user, including moderation status."""
    from db.prompt_repository import get_author_prompts, get_author_total_uses

    prompts = await get_author_prompts(session, user.id)
    return {
        "total": len(prompts),
        "total_uses": await get_author_total_uses(session, user.id),
        "items": [_prompt_out(p) for p in prompts],
    }


@router.get("/prompts/{prompt_id}")
async def get_prompt(
    prompt_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    from db.prompt_repository import get_prompt_by_id

    p = await get_prompt_by_id(session, prompt_id)
    if not _can_view_prompt(p, user) or not await public_prompt_library_item_is_visible(
        session, p
    ):
        raise HTTPException(status_code=404, detail="Prompt not found")
    return _prompt_out(p)


@router.post("/prompts/{prompt_id}/like")
async def like_prompt_web(
    prompt_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    from db.prompt_repository import get_prompt_by_id, like_prompt

    current = await get_prompt_by_id(session, prompt_id)
    if not _is_prompt_public_approved(current) or not await public_prompt_library_item_is_visible(
        session, current, lock=True
    ):
        raise HTTPException(status_code=404, detail="Prompt not found")

    prompt, like_status = await like_prompt(session, prompt_id, user.id)
    if like_status == "duplicate":
        current = await get_prompt_by_id(session, prompt_id)
        if not _is_prompt_public_approved(current) or not await public_prompt_library_item_is_visible(
            session, current
        ):
            raise HTTPException(status_code=404, detail="Prompt not found")
        return {"status": "duplicate", "likes": current.likes}
    if like_status == "missing" or not _is_prompt_public_approved(prompt):
        raise HTTPException(status_code=404, detail="Prompt not found")
    return {"status": "liked", "likes": prompt.likes}


@router.get("/prompts/{prompt_id}/link")
async def get_prompt_share_link(
    prompt_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    from db.prompt_repository import get_prompt_by_id

    prompt = await get_prompt_by_id(session, prompt_id)
    if not _is_prompt_public_approved(prompt) or not await public_prompt_library_item_is_visible(
        session, prompt
    ):
        raise HTTPException(status_code=404, detail="Prompt not found")
    link = _telegram_start_link(build_start_payload(ref_code=user.referral_code, target_kind="prompt", target_id=prompt_id))
    return {"link": link, "prompt_id": prompt_id}


@router.post("/prompts/{prompt_id}/use")
async def use_prompt_web(
    prompt_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Mark a prompt as used when it is loaded into the web studio."""
    from db.prompt_repository import get_prompt_by_id, use_prompt

    current = await get_prompt_by_id(session, prompt_id)
    if not _is_prompt_public_approved(current) or not await public_prompt_library_item_is_visible(
        session, current, lock=True
    ):
        raise HTTPException(status_code=404, detail="Prompt not found or not public")

    try:
        prompt, rewards = await use_prompt(session, prompt_id, user.id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Prompt not found or not public") from exc
    return {"prompt": _prompt_out(prompt), "rewards": rewards}


@router.post("/prompts/{prompt_id}/deactivate")
async def deactivate_prompt_web(
    prompt_id: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    from db.prompt_repository import deactivate_prompt, get_prompt_by_id

    prompt = await get_prompt_by_id(session, prompt_id)
    if not prompt or prompt.author_id != user.id:
        raise HTTPException(status_code=404, detail="Prompt not found")
    prompt = await deactivate_prompt(session, prompt_id)
    return _prompt_out(prompt)


@router.post("/prompts", status_code=201)
async def submit_prompt(
    body: PromptSubmitRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Submit a new prompt for moderation."""
    from db.models import PromptCategory
    from db.prompt_repository import create_prompt, set_ai_moderation_result

    try:
        cat = PromptCategory(body.category)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Unknown category: {body.category!r}")

    p = await create_prompt(
        session,
        user.id,
        body.title,
        body.description,
        cat,
        body.prompt_text,
    )
    try:
        decision = await generate_prompt_moderation_decision(
            prompt_id=p.id,
            title=p.title,
            description=p.description,
            prompt_text=p.prompt_text,
            tags=list(p.tags or []),
            model=p.model,
        )
        p = await set_ai_moderation_result(
            session,
            p.id,
            decision=decision.decision,
            risk=decision.risk,
            reason=decision.reason,
            recommendation=decision.recommendation,
            raw=decision.raw,
        ) or p
    except Exception as exc:
        logger.warning("prompt auto moderation failed prompt=%s: %s", p.id, exc)
        return {"id": p.id, "status": p.status.value, "message": "Submitted for manual moderation"}

    if decision.decision == "approve":
        from db.prompt_repository import approve_prompt
        p = await approve_prompt(session, p.id) or p
        return {"id": p.id, "status": p.status.value, "message": "Approved automatically"}

    if decision.decision == "reject":
        from db.prompt_repository import reject_prompt
        p = await reject_prompt(session, p.id, decision.reason[:500]) or p
        return {"id": p.id, "status": p.status.value, "message": decision.reason or "Rejected automatically"}

    return {"id": p.id, "status": p.status.value, "message": "Sent to manual moderation"}



class AdminCreditsRequest(BaseModel):
    amount: float
    note: str | None = None


class AdminBanRequest(BaseModel):
    banned: bool


class AdminWithdrawalReviewRequest(BaseModel):
    action: str = Field(pattern="^(approve|reject)$")
    note: str | None = None


def _admin_guard(user: User | None) -> None:
    if not _is_admin_user(user):
        raise HTTPException(status_code=403, detail="Admin access required")


def _admin_iso(value: Any) -> str:
    return value.isoformat() if value else ""


def _admin_series(rows: list[tuple[Any, Any]], labels: list[str]) -> list[dict[str, Any]]:
    mapping = {str(day): float(value or 0) for day, value in rows}
    return [{"date": label, "value": mapping.get(label, 0)} for label in labels]


@router.get("/admin/overview")
async def admin_overview(
    days: int = Query(default=14, ge=7, le=60),
    user: User = Depends(get_miniapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _admin_guard(user)

    today = datetime.now(timezone.utc).date()
    since_day = today - timedelta(days=days - 1)
    since_dt = datetime.combine(since_day, datetime.min.time(), tzinfo=timezone.utc)
    seven_days_ago = datetime.now(timezone.utc) - timedelta(days=7)
    thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)
    labels = [str(since_day + timedelta(days=i)) for i in range(days)]

    users_total = int((await session.execute(select(func.count(User.id)))).scalar() or 0)
    users_new_7d = int((await session.execute(select(func.count(User.id)).where(User.created_at >= seven_days_ago))).scalar() or 0)
    paid_users = int((await session.execute(select(func.count(func.distinct(Transaction.user_id))).where(Transaction.status == TransactionStatus.paid))).scalar() or 0)
    revenue_total = float((await session.execute(select(func.coalesce(func.sum(net_paid_amount_expr()), 0)).where(Transaction.status == TransactionStatus.paid))).scalar() or 0)
    revenue_7d = float((await session.execute(select(func.coalesce(func.sum(net_paid_amount_expr()), 0)).where(Transaction.status == TransactionStatus.paid, Transaction.created_at >= seven_days_ago))).scalar() or 0)
    generations_total = int((await session.execute(select(func.count(Generation.id)))).scalar() or 0)
    generations_7d = int((await session.execute(select(func.count(Generation.id)).where(Generation.created_at >= seven_days_ago))).scalar() or 0)
    image_7d = int((await session.execute(select(func.count(Generation.id)).where(Generation.created_at >= seven_days_ago, Generation.gen_type == GenerationType.image))).scalar() or 0)
    video_7d = int((await session.execute(select(func.count(Generation.id)).where(Generation.created_at >= seven_days_ago, Generation.gen_type == GenerationType.video))).scalar() or 0)
    music_7d = int((await session.execute(select(func.count(Generation.id)).where(Generation.created_at >= seven_days_ago, Generation.gen_type == GenerationType.music))).scalar() or 0)
    done_7d = int((await session.execute(select(func.count(Generation.id)).where(Generation.created_at >= seven_days_ago, Generation.status == GenerationStatus.done))).scalar() or 0)
    failed_7d = int((await session.execute(select(func.count(Generation.id)).where(Generation.created_at >= seven_days_ago, Generation.status == GenerationStatus.failed))).scalar() or 0)
    pending_withdrawals_count = int((await session.execute(select(func.count(ReferralWithdrawalRequest.id)).where(ReferralWithdrawalRequest.status == WithdrawalStatus.pending))).scalar() or 0)
    pending_withdrawals_amount = float((await session.execute(select(func.coalesce(func.sum(ReferralWithdrawalRequest.amount_rub), 0)).where(ReferralWithdrawalRequest.status == WithdrawalStatus.pending))).scalar() or 0)
    pending_prompts = int((await session.execute(select(func.count(UserPrompt.id)).where(UserPrompt.status == PromptStatus.pending))).scalar() or 0)

    users_rows = (await session.execute(
        select(cast(User.created_at, Date), func.count(User.id))
        .where(User.created_at >= since_dt)
        .group_by(cast(User.created_at, Date))
        .order_by(cast(User.created_at, Date))
    )).all()
    revenue_rows = (await session.execute(
        select(cast(Transaction.created_at, Date), func.coalesce(func.sum(net_paid_amount_expr()), 0))
        .where(Transaction.status == TransactionStatus.paid, Transaction.created_at >= since_dt)
        .group_by(cast(Transaction.created_at, Date))
        .order_by(cast(Transaction.created_at, Date))
    )).all()
    generation_rows = (await session.execute(
        select(cast(Generation.created_at, Date), func.count(Generation.id))
        .where(Generation.created_at >= since_dt)
        .group_by(cast(Generation.created_at, Date))
        .order_by(cast(Generation.created_at, Date))
    )).all()
    top_models = (await session.execute(
        select(Generation.model, func.count(Generation.id).label("count"))
        .where(Generation.created_at >= seven_days_ago)
        .group_by(Generation.model)
        .order_by(desc("count"))
        .limit(8)
    )).all()
    providers = (await session.execute(
        select(Transaction.provider, func.count(Transaction.id), func.coalesce(func.sum(net_paid_amount_expr()), 0))
        .where(Transaction.created_at >= thirty_days_ago)
        .group_by(Transaction.provider)
        .order_by(desc(func.count(Transaction.id)))
    )).all()

    return {
        "summary": {
            "users_total": users_total,
            "users_new_7d": users_new_7d,
            "paid_users": paid_users,
            "revenue_total": revenue_total,
            "revenue_7d": revenue_7d,
            "generations_total": generations_total,
            "generations_7d": generations_7d,
            "image_7d": image_7d,
            "video_7d": video_7d,
            "music_7d": music_7d,
            "success_rate_7d": round((done_7d / max(done_7d + failed_7d, 1)) * 100, 1),
            "pending_withdrawals_count": pending_withdrawals_count,
            "pending_withdrawals_amount": pending_withdrawals_amount,
            "pending_prompts": pending_prompts,
        },
        "charts": {
            "users": _admin_series(users_rows, labels),
            "revenue": _admin_series(revenue_rows, labels),
            "generations": _admin_series(generation_rows, labels),
        },
        "top_models": [{"model": str(model or "unknown"), "count": int(count or 0)} for model, count in top_models],
        "providers": [
            {"provider": getattr(provider, "value", str(provider or "unknown")), "count": int(count or 0), "revenue": float(revenue or 0)}
            for provider, count, revenue in providers
        ],
    }


@router.get("/admin/users")
async def admin_users(
    query: str | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    user: User = Depends(get_miniapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _admin_guard(user)

    cleaned = str(query or "").strip()
    stmt = select(User).order_by(desc(User.created_at)).limit(limit)
    if cleaned:
        like = f"%{cleaned}%"
        stmt = (
            select(User)
            .where(
                or_(
                    cast(User.id, String).ilike(like),
                    cast(User.tg_id, String).ilike(like),
                    func.coalesce(User.username, "").ilike(like),
                    func.coalesce(User.full_name, "").ilike(like),
                )
            )
            .order_by(desc(User.created_at))
            .limit(limit)
        )
    rows = list((await session.execute(stmt)).scalars().all())
    items = []
    for row in rows:
        generations_count = int((await session.execute(select(func.count(Generation.id)).where(Generation.user_id == row.id))).scalar() or 0)
        paid_rub = float((await session.execute(select(func.coalesce(func.sum(net_paid_amount_expr()), 0)).where(Transaction.user_id == row.id, Transaction.status == TransactionStatus.paid))).scalar() or 0)
        items.append({
            "id": int(row.id),
            "tg_id": row.tg_id,
            "username": row.username,
            "full_name": row.full_name,
            "credits": float(row.credits or 0),
            "referral_balance": float(row.referral_balance or 0),
            "is_banned": bool(row.is_banned),
            "created_at": _admin_iso(row.created_at),
            "generations_count": generations_count,
            "paid_rub": paid_rub,
        })
    return {"items": items}


@router.get("/admin/users/{user_id}")
async def admin_user_detail(
    user_id: int,
    user: User = Depends(get_miniapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _admin_guard(user)
    target = await repo.get_user_by_id(session, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    generations = list((await session.execute(select(Generation).where(Generation.user_id == user_id).order_by(desc(Generation.created_at)).limit(20))).scalars().all())
    transactions = list((await session.execute(select(Transaction).where(Transaction.user_id == user_id).order_by(desc(Transaction.created_at)).limit(20))).scalars().all())
    ledger = list((await session.execute(select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == user_id).order_by(desc(CreditLedgerEntry.created_at)).limit(20))).scalars().all())
    withdrawals = await repo.get_user_withdrawal_requests(session, user_id, limit=20)
    l1, l2, l3 = await repo.count_user_referrals(session, user_id)

    return {
        "user": {
            "id": int(target.id),
            "tg_id": target.tg_id,
            "username": target.username,
            "full_name": target.full_name,
            "photo_url": target.photo_url,
            "credits": float(target.credits or 0),
            "referral_balance": float(target.referral_balance or 0),
            "language": target.language,
            "is_banned": bool(target.is_banned),
            "created_at": _admin_iso(target.created_at),
        },
        "stats": {
            "generations_count": int((await session.execute(select(func.count(Generation.id)).where(Generation.user_id == user_id))).scalar() or 0),
            "paid_rub": float((await session.execute(select(func.coalesce(func.sum(net_paid_amount_expr()), 0)).where(Transaction.user_id == user_id, Transaction.status == TransactionStatus.paid))).scalar() or 0),
            "payments_count": int((await session.execute(select(func.count(Transaction.id)).where(Transaction.user_id == user_id, Transaction.status == TransactionStatus.paid))).scalar() or 0),
            "referrals": {"l1": l1, "l2": l2, "l3": l3},
        },
        "generations": [
            {
                "id": int(item.id),
                "model": item.model,
                "gen_type": getattr(item.gen_type, "value", item.gen_type),
                "status": getattr(item.status, "value", item.status),
                "credits_spent": float(item.credits_spent or 0),
                "result_url": item.result_url,
                "created_at": _admin_iso(item.created_at),
            }
            for item in generations
        ],
        "transactions": [
            {
                "id": int(item.id),
                "provider": getattr(item.provider, "value", item.provider),
                "status": getattr(item.status, "value", item.status),
                "amount_rub": float(item.amount_rub or 0),
                "credits": float(item.credits or 0),
                "external_id": item.external_id,
                "created_at": _admin_iso(item.created_at),
            }
            for item in transactions
        ],
        "ledger": [
            {
                "id": int(item.id),
                "delta": float(item.delta or 0),
                "balance_after": float(item.balance_after or 0),
                "entry_type": item.entry_type,
                "note": item.note,
                "created_at": _admin_iso(item.created_at),
            }
            for item in ledger
        ],
        "withdrawals": [
            {
                "id": int(item.id),
                "amount_rub": float(item.amount_rub or 0),
                "status": getattr(item.status, "value", item.status),
                "payout_details": item.payout_details,
                "admin_note": item.admin_note,
                "created_at": _admin_iso(item.created_at),
                "reviewed_at": _admin_iso(item.reviewed_at),
            }
            for item in withdrawals
        ],
    }


@router.post("/admin/users/{user_id}/credits")
async def admin_user_credits(
    user_id: int,
    body: AdminCreditsRequest,
    user: User = Depends(get_miniapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    admin = user
    _admin_guard(admin)
    target = await repo.get_user_by_id(session, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    amount = float(body.amount or 0)
    if amount == 0:
        return {"ok": True, "balance": float(target.credits or 0)}
    if amount > 0:
        balance = await repo.add_credits(
            session,
            user_id,
            amount,
            entry_type="admin_adjustment",
            source_type="admin",
            source_id=str(getattr(admin, "tg_id", "")),
            note=body.note or "Admin credit adjustment",
        )
    else:
        spent = await repo.spend_credits(
            session,
            user_id,
            abs(amount),
            entry_type="admin_adjustment",
            source_type="admin",
            source_id=str(getattr(admin, "tg_id", "")),
            note=body.note or "Admin credit adjustment",
        )
        if not spent:
            raise HTTPException(status_code=400, detail="Insufficient user credits")
        refreshed = await repo.get_user_by_id(session, user_id)
        balance = float(getattr(refreshed, "credits", 0) or 0)
    return {"ok": True, "balance": float(balance)}


@router.post("/admin/users/{user_id}/ban")
async def admin_user_ban(
    user_id: int,
    body: AdminBanRequest,
    user: User = Depends(get_miniapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _admin_guard(user)
    target = await repo.get_user_by_id(session, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    changed = await repo.set_user_banned_by_id(session, target.id, banned=body.banned)
    return {"ok": True, "changed": bool(changed), "banned": bool(body.banned)}


@router.get("/admin/withdrawals")
async def admin_withdrawals(
    status: str = Query(default="pending", pattern="^(pending|approved|rejected|all)$"),
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(get_miniapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _admin_guard(user)
    stmt = select(ReferralWithdrawalRequest, User).join(User, ReferralWithdrawalRequest.user_id == User.id)
    if status != "all":
        stmt = stmt.where(ReferralWithdrawalRequest.status == WithdrawalStatus(status))
    stmt = stmt.order_by(desc(ReferralWithdrawalRequest.created_at)).limit(limit)
    rows = (await session.execute(stmt)).all()
    items = []
    for request, owner in rows:
        items.append({
            "id": int(request.id),
            "status": getattr(request.status, "value", request.status),
            "amount_rub": float(request.amount_rub or 0),
            "payout_details": request.payout_details,
            "admin_note": request.admin_note,
            "created_at": _admin_iso(request.created_at),
            "reviewed_at": _admin_iso(request.reviewed_at),
            "user": {
                "id": int(owner.id),
                "tg_id": owner.tg_id,
                "username": owner.username,
                "full_name": owner.full_name,
            },
        })
    return {"items": items}


@router.post("/admin/withdrawals/{request_id}/review")
async def admin_withdrawal_review(
    request_id: int,
    body: AdminWithdrawalReviewRequest,
    user: User = Depends(get_miniapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _admin_guard(user)
    result = await repo.set_withdrawal_status(
        session,
        request_id,
        status=WithdrawalStatus.approved if body.action == "approve" else WithdrawalStatus.rejected,
        admin_tg_id=int(getattr(user, "tg_id", 0) or 0),
        admin_note=body.note,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Withdrawal request not found or already reviewed")
    return {
        "ok": True,
        "item": {
            "id": int(result.request.id),
            "status": getattr(result.request.status, "value", result.request.status),
            "reviewed_at": _admin_iso(result.request.reviewed_at),
            "admin_note": result.request.admin_note,
        },
    }

# ── payments ──────────────────────────────────────────────────────────────────



@router.get("/payment-methods")
async def list_payment_methods(
    session: AsyncSession = Depends(get_session),
) -> list[str]:
    plans = await repo.get_active_price_plans(session)
    plan_keys = [str(plan.key) for plan in plans]
    methods: list[str] = []
    if settings.TBANK_TERMINAL_KEY and settings.TBANK_PASSWORD:
        methods.append("tbank")
    if settings.CRYPTOBOT_TOKEN:
        methods.append("crypto")
    if settings.TRIBUTE_API_KEY:
        from payments import tribute

        if any(tribute.digital_product_for_plan(plan) is not None for plan in plans):
            methods.append("tribute")
    if settings.LAVA_API_KEY and any(settings.lava_offer_id_for_plan(key) for key in plan_keys):
        methods.append("lava")
    return methods



@router.get("/payment-options")
async def list_payment_options(
    session: AsyncSession = Depends(get_session),
) -> dict:
    plans = await repo.get_active_price_plans(session)
    plan_keys = [str(plan.key) for plan in plans]
    lava_plan_keys = [key for key in plan_keys if settings.lava_offer_id_for_plan(key)]
    methods: list[str] = []
    if settings.TBANK_TERMINAL_KEY and settings.TBANK_PASSWORD:
        methods.append("tbank")
    if settings.CRYPTOBOT_TOKEN:
        methods.append("crypto")
    if settings.LAVA_API_KEY and lava_plan_keys:
        methods.append("lava")
    return {"methods": methods, "lava_plan_keys": lava_plan_keys}

@router.get("/plans")
async def list_plans(
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """Active price plans."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    plans = await repo.get_active_price_plans(session)
    from payments import tribute

    return [
        {
            "key": p.key,
            "label": p.label,
            "title": p.label,
            "credits": p.credits,
            "price_rub": p.price_rub,
            "price_rub_display": f"{_fmt_amount(p.price_rub)}₽",
            "price_stars": _plan_stars_price(p),
            "price_usdt": crypto_amount_usdt(p.price_rub),
            "price_tribute_usd": tribute.digital_product_price_usd(p),
        }
        for p in plans
    ]


@router.post("/topup/tbank")
async def topup_tbank(
    body: TopupRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Create a T-Bank payment invoice. Returns `pay_url` to redirect the user."""
    from db.models import PaymentProvider
    from payments.tbank import create_payment as tbank_create_payment

    plan = await repo.get_price_plan_by_key(session, body.plan_key)
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")

    try:
        payment = await tbank_create_payment(plan, user.id)
    except Exception as exc:
        logger.error("T-Bank invoice error user=%s: %s", user.id, exc)
        raise HTTPException(status_code=502, detail="Payment service error")

    tx = await repo.create_transaction(
        session=session,
        user_id=user.id,
        amount_rub=plan.price_rub,
        credits=plan.credits,
        provider=PaymentProvider.tbank,
        external_id=payment.payment_id,
    )

    return {"pay_url": payment.payment_url, "transaction_id": tx.id, "credits": plan.credits, "amount_rub": plan.price_rub}


@router.post("/topup/stars")
async def topup_stars(
    body: TopupRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Create a Telegram Stars invoice link for the mini app."""
    from main import bot

    if not TELEGRAM_STARS_CHECKOUT_ENABLED:
        raise HTTPException(status_code=404, detail="Telegram Stars are not available")

    plan = await repo.get_price_plan_by_key(session, body.plan_key)
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")

    stars = _plan_stars_price(plan)
    pending_external_id = f"stars_pending:{user.id}:{plan.key}"
    tx = await repo.get_transaction_by_external_id(session, pending_external_id)
    if not tx or tx.status != TransactionStatus.pending or tx.user_id != user.id or tx.provider != PaymentProvider.telegram_stars:
        external_id = pending_external_id if not tx else f"{pending_external_id}:{int(datetime.now(timezone.utc).timestamp())}"
        tx = await repo.create_transaction(
            session=session,
            user_id=user.id,
            amount_rub=plan.price_rub,
            credits=plan.credits,
            provider=PaymentProvider.telegram_stars,
            external_id=external_id,
        )

    try:
        invoice_link = await bot.create_invoice_link(
            title=f"⭐ {plan.label}",
            description=f"Пополнение {plan.label} · {plan.credits} 💋 · {stars} ⭐",
            payload=f"stars:{tx.id}:{plan.key}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"{plan.credits} credits", amount=stars)],
        )
    except Exception as exc:
        logger.error("Stars invoice error user=%s: %s", user.id, exc)
        raise HTTPException(status_code=502, detail="Payment service error")

    return {
        "invoice_link": invoice_link,
        "transaction_id": tx.id,
        "credits": plan.credits,
        "amount_stars": stars,
        "amount_rub": plan.price_rub,
    }


@router.post("/topup/crypto")
async def topup_crypto(
    body: TopupRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Create a CryptoBot invoice. Returns `pay_url` to open in CryptoBot."""
    from db.models import PaymentProvider
    from payments.cryptobot import create_invoice as crypto_create_invoice

    plan = await repo.get_price_plan_by_key(session, body.plan_key)
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")

    usdt_amount = crypto_amount_usdt(plan.price_rub)
    try:
        invoice = await crypto_create_invoice(
            credits=plan.credits,
            amount_usd=usdt_amount,
            plan_key=plan.key,
            user_id=user.id,
        )
    except Exception as exc:
        logger.error("CryptoBot invoice error user=%s: %s", user.id, exc)
        raise HTTPException(status_code=502, detail="Payment service error")

    tx = await repo.create_transaction(
        session=session,
        user_id=user.id,
        amount_rub=plan.price_rub,
        credits=plan.credits,
        provider=PaymentProvider.cryptobot,
        external_id=str(invoice.invoice_id),
    )

    return {"pay_url": invoice.pay_url, "transaction_id": tx.id, "credits": plan.credits, "amount_usdt": usdt_amount}


@router.post("/topup/tribute")
async def topup_tribute(
    body: TopupRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Return the fixed Tribute Digital Product checkout for a credit pack."""
    from payments import tribute

    if not settings.TRIBUTE_API_KEY:
        raise HTTPException(status_code=404, detail="Tribute is not enabled")

    plan = await repo.get_price_plan_by_key(session, body.plan_key)
    if not plan or not plan.is_active or tribute.digital_product_for_plan(plan) is None:
        raise HTTPException(status_code=404, detail="Plan not found")

    try:
        product = await tribute.get_digital_product_checkout(plan)
    except Exception as exc:
        logger.error("Tribute digital product error user=%s plan=%s: %s", user.id, plan.key, exc)
        raise HTTPException(status_code=502, detail="Payment service error")

    return {
        "pay_url": product.payment_url,
        "credits": plan.credits,
        "amount_rub": plan.price_rub,
        "amount_usd": product.amount_major,
        "provider": "tribute",
    }


@router.post("/topup/lava")
async def topup_lava(
    body: TopupRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    """Create a Lava invoice. Returns `pay_url` to open checkout."""
    from db.models import PaymentProvider
    from payments.lava import create_invoice as lava_create_invoice

    plan = await repo.get_price_plan_by_key(session, body.plan_key)
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")

    try:
        invoice = await lava_create_invoice(plan, user.id)
    except Exception as exc:
        logger.error("Lava invoice error user=%s: %s", user.id, exc)
        raise HTTPException(status_code=502, detail="Payment service error")

    tx = await repo.create_transaction(
        session=session,
        user_id=user.id,
        amount_rub=plan.price_rub,
        credits=plan.credits,
        provider=PaymentProvider.lava,
        external_id=invoice.invoice_id,
    )

    return {"pay_url": invoice.payment_url, "transaction_id": tx.id, "credits": plan.credits, "amount_rub": plan.price_rub}


# ── serializers ───────────────────────────────────────────────────────────────

def _generation_result_urls(gen) -> list[str]:
    raw = getattr(gen, "result_urls", None)
    urls: list[str] = []
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            parsed = []
        if isinstance(parsed, list):
            urls = [str(url) for url in parsed if url]
    urls = [url for url in urls if public_url_is_available(url)]
    if not urls and gen.result_url and public_url_is_available(str(gen.result_url)):
        urls = [str(gen.result_url)]
    return urls


def _generation_primary_result_url(gen) -> str | None:
    result_url = getattr(gen, "result_url", None)
    if result_url and public_url_is_available(str(result_url)):
        return str(result_url)
    urls = _generation_result_urls(gen)
    return urls[0] if urls else None


def _gen_out(gen, *, remixes: int | None = None) -> GenerationOut:
    prompt_hidden = _generation_prompt_hidden(gen)
    curated_id = None
    if gen.model == "happywan" and prompt_hidden:
        curated = repo.parse_input_params(gen.input_params).get("happywan_curated")
        if isinstance(curated, dict) and type(curated.get("trend_id")) is int and curated["trend_id"] > 0:
            curated_id = curated["trend_id"]
    return GenerationOut(
        id=gen.id,
        model=gen.model,
        gen_type=gen.gen_type.value,
        prompt="" if prompt_hidden else (gen.prompt or ""),
        prompt_hidden=prompt_hidden,
        prompt_actions_allowed=not prompt_hidden,
        curated_trend_id=curated_id,
        source_feed_gen_id=getattr(gen, "source_feed_gen_id", None) if gen.model == "happywan" else None,
        status=public_generation_status(gen),
        error=generation_public_error(gen),
        result_url=_generation_primary_result_url(gen),
        preview_url=_preview_media_url(_generation_primary_result_url(gen), gen.gen_type),
        credits_spent=gen.credits_spent,
        created_at=gen.created_at.isoformat() if gen.created_at else "",
        is_public_feed=bool(gen.is_public_feed),
        is_prompt_library=bool(getattr(gen, "is_prompt_library", False)),
        remixes=remixes if gen.is_public_feed else None,
        result_urls=_generation_result_urls(gen),
        preview_urls=[_preview_media_url(url, gen.gen_type) or url for url in _generation_result_urls(gen)],
    )


def _prompt_out(p) -> dict:
    return {
        "id": p.id,
        "title": p.title,
        "description": p.description or "",
        "prompt_text": p.prompt_text,
        "category": p.category.value if p.category else "other",
        "tags": p.tags or [],
        "uses_count": p.uses_count,
        "likes": p.likes,
        "preview_url": p.preview_url,
        "model": p.model,
        "author_id": p.author_id,
        "status": p.status.value if p.status else "pending",
        "reject_reason": p.reject_reason,
        "ai_moderation_decision": getattr(p, "ai_moderation_decision", None),
        "ai_moderation_risk": getattr(p, "ai_moderation_risk", None),
        "ai_moderation_reason": getattr(p, "ai_moderation_reason", None),
        "ai_moderation_recommendation": getattr(p, "ai_moderation_recommendation", None),
        "ai_moderated_at": p.ai_moderated_at.isoformat() if getattr(p, "ai_moderated_at", None) else None,
        "created_at": p.created_at.isoformat() if p.created_at else "",
    }


@router.post("/generations/{gen_id}/publish")
async def publish_generation_to_library(
    gen_id: int,
    user: User = Depends(get_miniapp_user),
    session: AsyncSession = Depends(get_session),
):
    """User explicitly publishes own generation to public feed/prompt library."""
    gen = await repo.get_generation_by_id(session, gen_id)
    if not gen or gen.user_id != user.id:
        raise HTTPException(status_code=404, detail="Generation not found")
    if _generation_prompt_hidden(gen):
        raise HTTPException(status_code=403, detail="Cannot publish a feed remix")

    shared = await repo.share_to_feed(session, gen_id, user.id)
    if not shared:
        raise HTTPException(status_code=404, detail="Generation not found or not ready")
    gen = await repo.share_to_library(session, gen_id, user.id) or shared
    link = _public_miniapp_link(feed_id=gen.id)

    return {
        "ok": True,
        "id": gen.id,
        "is_public_feed": gen.is_public_feed,
        "is_prompt_library": gen.is_prompt_library,
        "link": link,
    }
