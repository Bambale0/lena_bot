from __future__ import annotations

import hashlib
import html
import json
import logging
from pathlib import Path
from urllib.parse import urlencode

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api import image_service, neironych_image_adapter, nexus_image_adapter
from api.image_errors import telegram_image_error_text
from api.image_http_failure import is_http_5xx, settle_image_http_5xx
from api.image_prompt_limits import validate_image_prompt
from api.image_service import ImageModel, normalize_quality_for_aspect_ratio
from api.kie_model_specs import IMAGE_SPECS, KieReferenceType
from api.photo_prompt_service import generate_prompt_from_photo
from api.public_files import (
    local_upload_path_from_url,
    mirror_telegram_file,
    public_url_is_available,
)
from bot.keyboards.main_menu import back_to_menu_kb, main_menu_kb
from bot.keyboards.models import (
    IMAGE_CAPS,
    IMAGE_SCENARIOS,
    NANA_BANANO_DEFAULT_MODEL,
    NANA_BANANO_MODEL_CHOICES,
    image_aspect_ratio_kb,
    image_count_kb,
    image_dynamic_settings_kb,
    image_mode_kb,
    image_nana_banano_kb,
    image_quality_kb,
    image_session_kb,
    image_session_settings_kb,
    image_style_edit_kb,
    multi_ref_kb,
    public_prompt_text,
    reference_upload_kb,
)
from bot.states import ImageGenFSM
from bot.ui.router import render_screen
from bot.utils.feed_media import (
    canonical_generation_result_url,
    feed_identity_references,
    generation_result_reference_urls,
    selected_feed_source_url,
)
from bot.utils.generation_reference import provider_task_reference
from bot.utils.telegram_images import (
    send_image_group_to_message,
    send_image_to_message,
    send_original_document_to_message,
)
from bot.utils.telegram_ui import safe_answer_callback, safe_edit_message, split_text_chunks
from core.config import settings
from core.feed_recipe_identity_policy import get_feed_recipe_identity_instruction
from core.feed_remix_prompt import (
    FEED_REMIX_CONTEXT_KEY,
    FeedRemixUnavailable,
    build_feed_image_prompt,
    build_feed_image_recipe_prompt,
    build_owned_feed_image_prompt,
    feed_image_original_recipe_allowed,
    feed_image_recipe_claimed,
    feed_image_recipe_context,
    feed_image_recipe_source_parameters,
    feed_image_remix_context,
    generation_has_hidden_prompt_metadata,
    generation_prompt_is_protected,
    legacy_feed_edit_unavailable,
    order_feed_image_references,
    owned_generation_prompt_is_visible,
    photo_one_identity_instruction,
    resolve_feed_image_recipe_origin,
    trusted_feed_image_legacy_changes,
    trusted_feed_image_prompt,
    trusted_feed_image_recipe_instruction,
    trusted_feed_image_recipe_prompt,
    trusted_feed_image_scene,
)
from core.kie_seedance_callback import callback_url_for_generation
from core.model_pricing import pricing_variant_key
from core.neironych_nano3_contract import MULTI_IMAGE_MODELS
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
from db import repository as repo
from db.models import (
    Generation,
    GenerationStatus,
    GenerationType,
    ImageGenerationAction,
    ImageSession,
    User,
)

logger = logging.getLogger(__name__)
router = Router(name="image_gen")

MAX_CONCURRENT_GENERATIONS = 6

STYLE_EDIT_HINTS: dict[str, tuple[str, str]] = {
    "clothes": ("одежду", "Напиши, на какую одежду заменить. Например: белый костюм, шелковое платье, oversize худи."),
    "haircut": ("прическу", "Напиши, какую прическу сделать. Например: каре, высокий хвост, мягкие локоны."),
    "hair_color": ("цвет волос", "Напиши новый цвет волос. Например: медный блонд, холодный брюнет, пастельно-розовый."),
    "nails": ("ногти", "Напиши, какие ногти нужны. Например: нюдовый маникюр, красный френч, хром."),
}


def _style_edit_prompt(edit_kind: str | None, user_detail: str) -> str:
    detail = user_detail.strip()
    if not edit_kind or not detail:
        return detail

    prompts = {
        "clothes": (
            "Edit the reference image. Change ONLY the main person's clothing to: {detail}. "
            "Keep the face, hair, body, pose, background, vehicles, and all other objects unchanged. "
            "Do not recolor anything except the clothing."
        ),
        "haircut": (
            "Edit the reference image. Change ONLY the main person's hairstyle or haircut to: {detail}. "
            "Keep the face, hair color, clothing, body, pose, background, vehicles, and all other objects unchanged."
        ),
        "hair_color": (
            "Edit the reference image. Change ONLY the main person's hair color to: {detail}. "
            "Keep the hairstyle, face, skin, clothing, body, pose, background, cars, vehicles, and all other objects unchanged. "
            "Do not recolor anything except the hair."
        ),
        "nails": (
            "Edit the reference image. Change ONLY the main person's nails or manicure to: {detail}. "
            "Keep the hands shape, face, hair, clothing, body, pose, background, vehicles, and all other objects unchanged."
        ),
    }
    template = prompts.get(edit_kind)
    return template.format(detail=detail) if template else detail


def _kie_callback_url() -> str:
    params = {}
    if settings.KIE_WEBHOOK_SECRET:
        params["secret"] = settings.KIE_WEBHOOK_SECRET
    query = f"?{urlencode(params)}" if params else ""
    return f"{settings.WEBHOOK_URL.rstrip('/')}{settings.KIE_WEBHOOK_PATH}{query}"


def _sha256_local_url(url: str | None) -> str | None:
    path = local_upload_path_from_url(url)
    if path is None or not path.exists() or not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _filter_reference_echoes(result_urls: list[str], reference_url: str | list[str] | None) -> list[str]:
    refs: list[str] = []
    if isinstance(reference_url, str) and reference_url.strip():
        refs = [reference_url.strip()]
    elif isinstance(reference_url, list):
        refs = [str(item).strip() for item in reference_url if str(item or "").strip()]
    if not refs:
        return result_urls

    ref_hashes = {_sha256_local_url(ref) for ref in refs}
    filtered: list[str] = []
    for url in result_urls:
        item = str(url or "").strip()
        if not item or item in refs:
            continue
        item_hash = _sha256_local_url(item)
        if item_hash and item_hash in ref_hashes:
            continue
        filtered.append(item)
    return filtered


def _direct_image_result_urls(result: image_service.ImageResult) -> list[str]:
    result_urls = list(result.result_urls or [])
    if result.url and result.url not in result_urls:
        result_urls.insert(0, result.url)
    return [url for url in result_urls if url]


def _normalize_image_count(model_key: str, count: object) -> int:
    allowed = [int(item) for item in IMAGE_CAPS.get(model_key, {}).get("counts", [1]) if int(item) > 0]
    if not allowed:
        allowed = [1]
    try:
        value = int(count or 1)
    except (TypeError, ValueError):
        value = 1
    if value in allowed:
        return value
    return 1 if 1 in allowed else allowed[0]


async def _telegram_file_url(bot: Bot, file_id: str | None) -> str | None:
    return await mirror_telegram_file(bot, file_id)


def get_image_model_label(model_key: str) -> str:
    """Возвращает человекочитаемое имя модели."""
    from bot.keyboards.models import IMAGE_MODEL_DESC
    return IMAGE_MODEL_DESC.get(model_key, model_key)


def _supports_img2img(model_key: str) -> bool:
    caps = IMAGE_CAPS.get(model_key, {})
    spec = IMAGE_SPECS.get(model_key)
    return "image" in caps.get("modes", []) or bool(spec and spec.remix_model)


def _requires_reference_image(model_key: str) -> bool:
    spec = IMAGE_SPECS.get(model_key)
    if spec:
        return spec.reference_type != KieReferenceType.NONE and "text" not in spec.supported_modes

    modes = IMAGE_CAPS.get(model_key, {}).get("modes", ["text"])
    return "image" in modes and "text" not in modes


def _safe_image_model(model_key: str) -> ImageModel | None:
    try:
        return ImageModel(model_key)
    except ValueError:
        logger.warning("Unknown image model in session flow: %s", model_key)
        return None


def _ratio_options_for_mode(model_key: str, mode: str | None) -> list[str]:
    caps = IMAGE_CAPS.get(model_key, {})
    ratio_modes = caps.get("aspect_ratio_modes", caps.get("modes", ["text"]))
    if mode and mode not in ratio_modes:
        return []
    return caps.get("aspect_ratios", [])


def _should_select_aspect_ratio(model_key: str, mode: str | None) -> bool:
    return bool(_ratio_options_for_mode(model_key, mode))


def _quality_options(model_key: str) -> list[tuple[str, str]]:
    return IMAGE_CAPS.get(model_key, {}).get(
        "quality_options",
        [("basic", "🔷 2K"), ("high", "💎 4K")],
    )


def _default_image_quality(model_key: str) -> str:
    if IMAGE_CAPS.get(model_key, {}).get("has_quality"):
        return _quality_options(model_key)[0][0]
    return "basic"


def _quality_label(model_key: str, quality: str | None) -> str:
    clean_labels = {
        value: label.replace("🔷 ", "").replace("💎 ", "").replace(" (стандарт)", "").replace(" (высокое)", "")
        for value, label in _quality_options(model_key)
    }
    return clean_labels.get(quality or "", quality or "по умолчанию")


def _image_review_kb(image_session: ImageSession) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    caps = IMAGE_CAPS.get(image_session.model, {})
    if _ratio_options_for_mode(image_session.model, image_session.mode):
        builder.button(text="📐 Формат", callback_data="img_review:ratio")
    if caps.get("has_quality"):
        builder.button(text="💎 Качество", callback_data="img_review:quality")
    if len(caps.get("counts") or [1]) > 1:
        builder.button(text="🔢 Количество", callback_data="img_review:count")
    builder.adjust(2)
    builder.row(InlineKeyboardButton(text="✅ Запустить", callback_data="img_review:launch"))
    builder.row(InlineKeyboardButton(text="← Изменить промпт", callback_data="img_review:back"))
    return builder.as_markup()


def _image_review_choice_kb(
    *,
    values: list[tuple[str, str]],
    selected: str,
    callback_prefix: str,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for value, label in values:
        builder.button(
            text=f"{'✅ ' if value == selected else ''}{label}",
            callback_data=f"{callback_prefix}:{value}",
        )
    builder.adjust(3)
    builder.row(InlineKeyboardButton(text="← К запуску", callback_data="img_review:settings"))
    return builder.as_markup()


def _image_review_text(
    *,
    image_session: ImageSession,
    prompt: str,
    credits: float,
    has_reference: bool,
) -> str:
    if image_session.model in MULTI_IMAGE_MODELS:
        credits *= _normalize_image_count(image_session.model, image_session.count)
    mode_label = "img2img · по референсам" if has_reference else "text-to-image · с нуля"
    ratio = image_session.aspect_ratio or "auto"
    quality = _quality_label(image_session.model, image_session.quality)
    header = (
        "✅ <b>Проверь задачу</b>\n\n"
        f"🎨 <b>{html.escape(get_image_model_label(image_session.model))}</b>\n"
        f"🔀 Режим: <b>{mode_label}</b>\n"
        f"📐 Формат: <b>{html.escape(str(ratio))}</b>\n"
        f"💎 Качество: <b>{html.escape(str(quality))}</b>\n"
        f"🔢 Количество: <b>{image_session.count or 1}</b>\n"
        f"💋 Стоимость: <b>{credits:g}</b>\n\n"
        "📝 <b>Промпт</b>\n"
    )
    # Telegram allows 4096 displayed characters. Reserve room for markup,
    # escaped entities and the preview notice; the FSM retains the full prompt.
    budget = max(0, 3800 - len(header))
    preview_parts: list[str] = []
    for char in prompt:
        escaped_char = html.escape(char)
        if len(escaped_char) > budget:
            break
        preview_parts.append(escaped_char)
        budget -= len(escaped_char)
    shortened = len(preview_parts) < len(prompt)
    preview = "".join(preview_parts)
    return header + preview + ("\n\n… (полный промпт сохранён)" if shortened else "")


def _normalize_session_quality(model_key: str, aspect_ratio: str | None, quality: str | None) -> str:
    if model_key in MULTI_IMAGE_MODELS and str(quality or "basic").lower() == "basic":
        return "1K"
    normalized = normalize_quality_for_aspect_ratio(model_key, aspect_ratio, quality)
    return str(normalized or quality or "basic")


def _detect_image_ext(raw: bytes) -> str:
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"RIFF") and b"WEBP" in raw[:16]:
        return ".webp"
    return ".jpg"


async def _telegram_photo_public_url(bot: Bot, file_id: str) -> str:
    """Download Telegram photo and save as public image file for KIE."""
    upload_dir = Path(settings.STATIC_UPLOAD_DIR)
    upload_dir.mkdir(parents=True, exist_ok=True)

    file = await bot.get_file(file_id)
    downloaded = await bot.download_file(file.file_path)
    raw = downloaded.read() if hasattr(downloaded, "read") else bytes(downloaded)

    ext = _detect_image_ext(raw)
    digest = hashlib.sha256(raw).hexdigest()[:32]
    filename = f"{digest}{ext}"
    out = upload_dir / filename
    out.write_bytes(raw)

    return f"{settings.WEBHOOK_URL.rstrip('/')}{settings.STATIC_UPLOAD_URL_PATH.rstrip('/')}/{filename}"



async def _resolve_image_session(
    session: AsyncSession,
    db_user: User,
    state: FSMContext,
    gen_id: int | None = None,
) -> tuple[ImageSession | None, int | None]:
    data = await state.get_data()
    image_session_id = data.get("image_session_id")

    if gen_id:
        gen = await repo.get_generation_by_id(session, gen_id)
        if gen and gen.user_id == db_user.id and gen.image_session_id:
            image_session = await repo.get_image_session(session, gen.image_session_id, db_user.id)
            if image_session:
                return image_session, gen.id

    if image_session_id:
        image_session = await repo.get_image_session(session, image_session_id, db_user.id)
        if image_session:
            return image_session, gen_id

    image_session = await repo.get_active_image_session(session, db_user.id)
    return image_session, gen_id


def _stored_reference_file_ids(image_session: ImageSession) -> list[str]:
    raw = getattr(image_session, "reference_file_ids", None)
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        parsed = None
    refs = list(dict.fromkeys(
        item.strip() for item in (parsed if isinstance(parsed, list) else [])
        if isinstance(item, str) and item.strip()
    ))
    scalar = getattr(image_session, "reference_file_id", None)
    scalar = scalar.strip() if isinstance(scalar, str) else ""
    if scalar and scalar not in refs:
        refs.insert(0, scalar)
    return refs


def _stored_reference_urls(image_session: ImageSession) -> list[str]:
    """Read the complete web/Mini App reference set, with legacy scalar fallback."""
    raw = getattr(image_session, "reference_urls", None)
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        parsed = None
    refs = list(dict.fromkeys(
        item.strip() for item in (parsed if isinstance(parsed, list) else [])
        if isinstance(item, str) and item.strip()
    ))
    scalar = getattr(image_session, "reference_url", None)
    scalar = scalar.strip() if isinstance(scalar, str) else ""
    if scalar and scalar not in refs:
        refs.insert(0, scalar)
    return refs


def _state_reference_file_ids(data: dict) -> list[str]:
    ref_file_ids = [item for item in list(data.get("ref_file_ids", data.get("carryover_ref_file_ids", [])) or []) if item]
    image_file_id = data.get("image_file_id", data.get("carryover_image_file_id"))
    if image_file_id and image_file_id not in ref_file_ids:
        ref_file_ids.insert(0, image_file_id)
    return ref_file_ids


def _state_refs_belong_to_session(data: dict, image_session: ImageSession) -> bool:
    state_session_id = data.get("image_session_id")
    session_id = getattr(image_session, "id", None)
    if not state_session_id or not session_id:
        return True
    try:
        return int(state_session_id) == int(session_id)
    except (TypeError, ValueError):
        return False


def _active_reference_file_ids(image_session: ImageSession, data: dict) -> list[str]:
    refs: list[str] = []
    for file_id in _stored_reference_file_ids(image_session):
        if file_id not in refs:
            refs.append(file_id)
    reference_file_id = getattr(image_session, "reference_file_id", None)
    if reference_file_id and reference_file_id not in refs:
        refs.append(reference_file_id)
    if _state_refs_belong_to_session(data, image_session):
        for file_id in _state_reference_file_ids(data):
            if file_id not in refs:
                refs.append(file_id)
    return refs


def _state_reference_urls(data: dict) -> list[str]:
    raw = data.get("reference_urls", data.get("carryover_reference_urls", []))
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(item.strip() for item in raw if isinstance(item, str) and item.strip()))


def _state_reference_url(data: dict) -> str | None:
    for key in ("remix_reference_url", "carryover_reference_url", "reference_url"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _state_reference_count(data: dict) -> int:
    urls = _state_reference_urls(data)
    scalar = _state_reference_url(data)
    if scalar and scalar not in urls:
        urls.append(scalar)
    return len(set(_state_reference_file_ids(data))) + len(urls)


class ImageReferenceUnavailable(ValueError):
    def __init__(self) -> None:
        super().__init__("Не удалось подготовить все фото. Референсы сохранены; попробуй ещё раз или добавь фото в новую серию.")


async def _reference_count_for_limit(bot: Bot, data: dict, max_refs: int) -> int:
    """Resolve the complete candidate before admission, even below the cap."""
    urls = _state_reference_urls(data)
    scalar = _state_reference_url(data)
    if scalar and scalar not in urls:
        urls.append(scalar)
    file_ids = list(dict.fromkeys(_state_reference_file_ids(data)))
    for file_id in file_ids:
        url = await _telegram_file_url(bot, file_id)
        if not url:
            raise ValueError("Unresolved image reference")
        if url not in urls:
            urls.append(url)
    return len(urls)


async def _accept_reference_candidate(
    source: Message | CallbackQuery, bot: Bot, data: dict, max_refs: int,
) -> int | None:
    """Reject unresolved/over-cap candidates before any FSM or session mutation."""
    try:
        count = await _reference_count_for_limit(bot, data, max_refs)
        error = f"Эта модель принимает до {max_refs} фото. Убери лишние референсы или выбери другую модель." if count > max_refs else None
    except Exception:
        count = None
        error = "Не удалось проверить фото. Попробуй ещё раз."
    if error:
        if getattr(source, "message", None) is not None:
            await safe_answer_callback(source, error, show_alert=True)
        else:
            await source.answer(error)
        return None
    return count


async def _accept_model_reference_candidate(
    call: CallbackQuery, data: dict, model_key: str, *, intended_mode: str | None = None,
) -> int | None:
    from bot.handlers.image_wizard_v2 import _reference_payload_from_state

    if model_key not in IMAGE_CAPS:
        await safe_answer_callback(call, "Модель недоступна", show_alert=True)
        return None
    caps = IMAGE_CAPS[model_key]
    max_refs = int(caps.get("max_refs", 0) or 0)
    supports_refs = _supports_img2img(model_key) and intended_mode != "text"
    payload = _reference_payload_from_state(data, max_refs=max_refs, supports_refs=supports_refs)
    return await _accept_reference_candidate(call, getattr(call, "bot", None), payload, max_refs)


async def _accept_model_reference_transition(
    call: CallbackQuery, state: FSMContext, model_key: str, *, intended_mode: str | None = None,
) -> int | None:
    data = await state.get_data()
    count = await _accept_model_reference_candidate(call, data, model_key, intended_mode=intended_mode)
    if count is not None and (intended_mode == "text" or not _supports_img2img(model_key)):
        # Match the composer reset: an explicit text transition starts without
        # inputs, while the old persisted series remains available separately.
        await state.update_data(
            image_file_id=None, ref_file_ids=[], reference_url=None, reference_urls=[],
            carryover_image_file_id=None, carryover_ref_file_ids=[],
            carryover_reference_url=None, carryover_reference_urls=[], carryover_mode=None,
            remix_reference_url=None, pending_reference_url=None, mode="text", image_mode="text",
        )
    return count


def _state_has_reference(data: dict) -> bool:
    return bool(_state_reference_file_ids(data) or _state_reference_urls(data) or _state_reference_url(data))


def _session_has_stored_reference(image_session: ImageSession) -> bool:
    return bool(
        _stored_reference_file_ids(image_session)
        or getattr(image_session, "reference_file_id", None)
        or _stored_reference_urls(image_session)
    )


async def _external_source_feed_id(
    *,
    session: AsyncSession,
    db_user: User,
    source_feed_gen_id: int | None,
) -> int | None:
    if not source_feed_gen_id:
        return None
    source = await repo.get_generation_by_id(session, source_feed_gen_id)
    if (source is not None and getattr(source, "id", None) == source_feed_gen_id
            and owned_generation_prompt_is_visible(source, db_user.id)):
        return None
    return source_feed_gen_id


async def _resolve_feed_image_scene(
    *, session: AsyncSession, db_user: User, source, references: list[str],
    previous=None, edit_parent=None, retain_user_references: bool = True,
) -> tuple[object, str, list[str]]:
    """One exact scene/identity union for admission and the paid launch boundary."""
    scene = edit_parent or source
    selected = selected_feed_source_url(scene, references)
    saved = trusted_feed_image_scene(previous, user_id=db_user.id, source_generation_id=source.id)
    if edit_parent is None and saved is not None:
        scene_id, selected = saved
        if scene_id != source.id:
            scene = await repo.get_generation_by_id(session, scene_id)
            if scene is None or getattr(scene, "id", None) != scene_id:
                raise legacy_feed_edit_unavailable()
            if getattr(scene, "user_id", None) != db_user.id:
                scene = await repo.get_public_feed_generation(session, scene_id)
            if (scene is None or getattr(scene, "id", None) != scene_id
                    or getattr(scene, "source_feed_gen_id", None) != source.id):
                raise legacy_feed_edit_unavailable()
    scene_type = getattr(getattr(scene, "gen_type", None), "value", getattr(scene, "gen_type", None))
    if (scene_type != "image" or selected not in generation_result_reference_urls(scene)
            or not selected or not public_url_is_available(selected)):
        raise FeedRemixUnavailable("Выбранное исходное фото из ленты больше недоступно; поцелуи не списаны.")
    identities = feed_identity_references(scene, feed_identity_references(source, references)) if retain_user_references else []
    if any(not public_url_is_available(url) for url in identities):
        raise FeedRemixUnavailable("Часть твоих фото недоступна. Загрузи их заново; поцелуи не списаны.")
    return scene, selected, identities


async def _accept_generation_reference_candidate(
    source: Message | CallbackQuery, bot: Bot, *, session: AsyncSession, db_user: User,
    model_key: str, reference_url: str | list[str] | None, source_feed_gen_id: int | None = None,
    parent_generation_id: int | None = None,
) -> bool:
    """Validate the provider union before replacing an existing image series."""
    refs = [reference_url] if isinstance(reference_url, str) else list(reference_url or [])
    own_source = await repo.get_generation_by_id(session, source_feed_gen_id) if source_feed_gen_id else None
    own_recipe = (
        own_source is not None and getattr(own_source, "id", None) == source_feed_gen_id
        and owned_generation_prompt_is_visible(own_source, db_user.id)
    )
    external_source_id = None if own_recipe else source_feed_gen_id
    if own_recipe:
        refs = feed_identity_references(own_source, refs) or refs
    try:
        if external_source_id and _supports_img2img(model_key):
            feed_source = await repo.get_public_feed_generation(session, external_source_id)
            if feed_source is None or getattr(feed_source, "id", None) != external_source_id:
                raise legacy_feed_edit_unavailable()
            previous = await repo.get_generation_by_id(session, parent_generation_id) if parent_generation_id else None
            scene_marker = trusted_feed_image_scene(
                previous, user_id=db_user.id, source_generation_id=external_source_id,
            )
            identities = feed_identity_references(feed_source, refs)
            original_recipe = not (scene_marker and scene_marker[0] != external_source_id) and model_key in IMAGE_CAPS and feed_image_original_recipe_allowed(
                feed_source, user_id=db_user.id, model_key=model_key,
                enabled=settings.FEED_ORIGINAL_RECIPE_ENABLED,
            ) and bool(identities)
            if original_recipe:
                refs = identities
            elif scene_marker and scene_marker[0] != external_source_id:
                _, selected, identities = await _resolve_feed_image_scene(
                    session=session, db_user=db_user, source=feed_source, references=refs, previous=previous,
                )
                refs = order_feed_image_references(selected, identities, source_first=True)
            else:
                raise FeedRemixUnavailable("Повтор по промпту автора временно недоступен; поцелуи не списаны.")
        if any(not public_url_is_available(url) for url in refs):
            raise FeedRemixUnavailable("Часть сохранённых фото недоступна. Загрузи их заново; поцелуи не списаны.")
    except FeedRemixUnavailable as exc:
        if getattr(source, "message", None) is not None:
            await safe_answer_callback(source, str(exc), show_alert=True)
        else:
            await source.answer(str(exc))
        return False
    max_refs = int(IMAGE_CAPS.get(model_key, {}).get("max_refs", 0) or 0)
    return await _accept_reference_candidate(source, bot, {"reference_urls": refs}, max_refs) is not None


async def _source_feed_id_from_parent(
    *,
    session: AsyncSession,
    data: dict,
    parent_gen,
    db_user: User,
) -> int | None:
    if parent_gen and getattr(parent_gen, "user_id", None) == getattr(db_user, "id", None):
        source_feed_gen_id = getattr(parent_gen, "source_feed_gen_id", None)
    else:
        source_feed_gen_id = data.get("source_feed_gen_id")
    return await _external_source_feed_id(
        session=session,
        db_user=db_user,
        source_feed_gen_id=source_feed_gen_id,
    )


async def _source_feed_id_for_generation_or_state(
    *,
    session: AsyncSession,
    db_user: User,
    generation_id: int | None,
    data: dict,
) -> int | None:
    if not generation_id:
        return await _external_source_feed_id(
            session=session,
            db_user=db_user,
            source_feed_gen_id=data.get("source_feed_gen_id"),
        )
    parent_gen = await repo.get_generation_by_id(session, generation_id)
    return await _source_feed_id_from_parent(
        session=session,
        data=data,
        parent_gen=parent_gen,
        db_user=db_user,
    )


async def _generation_prompt_actions_allowed(
    *,
    session: AsyncSession,
    gen,
    db_user: User,
) -> bool:
    if not gen or getattr(gen, "user_id", None) != getattr(db_user, "id", None):
        return False
    if generation_has_hidden_prompt_metadata(gen):
        return False
    source_feed_gen_id = getattr(gen, "source_feed_gen_id", None)
    if not source_feed_gen_id:
        return True
    source = await repo.get_generation_by_id(session, source_feed_gen_id)
    return bool(source and getattr(source, "user_id", None) == getattr(db_user, "id", None)
                and not generation_prompt_is_protected(source))


async def _generation_feed_publish_allowed(
    *,
    session: AsyncSession,
    gen,
    db_user: User,
) -> bool:
    if not gen or getattr(gen, "user_id", None) != getattr(db_user, "id", None):
        return False
    gen_type = getattr(gen, "gen_type", None)
    if getattr(gen_type, "value", gen_type) == GenerationType.video.value:
        return True
    return await _generation_prompt_actions_allowed(
        session=session,
        gen=gen,
        db_user=db_user,
    )


async def _session_reference_url(
    bot: Bot,
    image_session: ImageSession,
    *,
    prefer_last_result: bool = False,
    state: FSMContext | None = None,
) -> str | list[str] | None:
    """
    Returns reference URL(s) for the current session.
    For remix: uses last_result_url.
    For multi-ref models: returns list of resolved URLs from ref_file_ids in FSM state.
    For single-ref: returns single URL string.
    """
    if not _supports_img2img(image_session.model):
        return None

    last_result_url = getattr(image_session, "last_result_url", None)
    if prefer_last_result and last_result_url:
        return last_result_url

    stored_file_ids = _stored_reference_file_ids(image_session)
    reference_file_id = getattr(image_session, "reference_file_id", None)
    if not stored_file_ids and reference_file_id:
        stored_file_ids = [reference_file_id]

    file_ids = stored_file_ids
    urls = _stored_reference_urls(image_session)
    if state:
        data = await state.get_data()
        state_file_ids = _state_reference_file_ids(data) if _state_refs_belong_to_session(data, image_session) else []
        if state_file_ids:
            # An unchanged FSM copy is still the persisted mixed set. A newly
            # selected Telegram set intentionally replaces carried public URLs.
            if "reference_urls" in data:
                urls = _state_reference_urls(data)
                # Legacy FSM snapshots also kept the lead URL separately.
                # Only merge their canonical scalar, never stale carryover.
                scalar = data.get("reference_url")
                scalar = scalar.strip() if isinstance(scalar, str) else ""
                if scalar and scalar not in urls:
                    urls.insert(0, scalar)
            elif state_file_ids != stored_file_ids:
                urls = []
            file_ids = state_file_ids

    # Legacy mixed sessions retain original public URLs followed by later
    # Telegram uploads. Do not return early after resolving only one storage kind.
    for file_id in file_ids:
        try:
            url = await _telegram_file_url(bot, file_id)
        except Exception as exc:
            raise ImageReferenceUnavailable() from exc
        if not url:
            raise ImageReferenceUnavailable()
        if url not in urls:
            urls.append(url)
    return urls[0] if len(urls) == 1 else urls or None


def _session_settings_text(image_session: ImageSession) -> str:
    caps = IMAGE_CAPS.get(image_session.model, {})
    ratios = _ratio_options_for_mode(image_session.model, image_session.mode)
    quality_label = _quality_label(image_session.model, image_session.quality) if caps.get("has_quality") else "фиксированное"
    count_label = str(image_session.count) if len(caps.get("counts", [1])) > 1 else "фиксированное"
    ratio_label = image_session.aspect_ratio or ("по умолчанию" if ratios else "не используется")
    mode_label = "Референс → изображение" if image_session.mode == "image" else "Текст → изображение"
    return (
        "⚙️ <b>Настройки активной серии</b>\n\n"
        f"Модель: <b>{get_image_model_label(image_session.model)}</b>\n"
        f"Режим: <b>{mode_label}</b>\n"
        f"Формат кадра: <b>{ratio_label}</b>\n"
        f"Детализация: <b>{quality_label}</b>\n"
        f"Вариантов за запуск: <b>{count_label}</b>\n\n"
        "Показываю только те настройки, которые реально работают у этой модели."
    )


def _active_image_session_text(image_session: ImageSession) -> str:
    caps = IMAGE_CAPS.get(image_session.model, {})
    ratios = _ratio_options_for_mode(image_session.model, image_session.mode)
    quality_label = _quality_label(image_session.model, image_session.quality) if caps.get("has_quality") else "фиксированное"
    count_label = str(image_session.count) if len(caps.get("counts", [1])) > 1 else "фиксированное"
    ratio_label = image_session.aspect_ratio or ("по умолчанию" if ratios else "не используется")
    return (
        "🎨 <b>Активная серия изображений</b>\n\n"
        f"Модель: <b>{get_image_model_label(image_session.model)}</b>\n"
        f"Формат кадра: <b>{ratio_label}</b>\n"
        f"Детализация: <b>{quality_label}</b>\n"
        f"Вариантов за запуск: <b>{count_label}</b>\n\n"
        "Просто отправь новый prompt или фото.\n"
        "Все настройки уже сохранены."
    )


async def _sync_state_with_image_session(state: FSMContext, image_session: ImageSession) -> None:
    await state.set_state(ImageGenFSM.session_active)
    await state.update_data(
        image_session_id=image_session.id,
        model_key=image_session.model,
        aspect_ratio=image_session.aspect_ratio,
        count=image_session.count,
        quality=image_session.quality,
        mode=image_session.mode,
        image_mode=image_session.mode,
        image_file_id=image_session.reference_file_id,
        ref_file_ids=_stored_reference_file_ids(image_session),
        reference_urls=_stored_reference_urls(image_session),
        reference_url=next(iter(_stored_reference_urls(image_session)), None),
        carryover_reference_urls=[],
        carryover_reference_url=None,
        carryover_ref_file_ids=[],
        carryover_image_file_id=None,
        remix_mode=False,
        remix_parent_generation_id=None,
        remix_reference_url=None,
    )


async def _accept_targeted_session_callback(call: CallbackQuery, state: FSMContext, image_session: ImageSession) -> bool:
    """A stale settings button must not relabel another series' reference state."""
    data = await state.get_data()
    state_id = data.get("image_session_id")
    if state_id:
        if str(state_id) == str(image_session.id):
            return True
    elif not _state_has_reference(data) and not any(data.get(key) for key in (
        "pending_reference_url", "repeat_reference_images", "repeat_base_reference_urls",
        "repeat_new_reference_file_ids", "prompt_multi_ref_file_ids",
    )):
        await state.clear()
        await _sync_state_with_image_session(state, image_session)
        return True
    await safe_answer_callback(call, "Это меню другой серии. Открой настройки активной серии.", show_alert=True)
    return False


async def _show_active_image_session_message(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    image_session: ImageSession,
) -> None:
    await _sync_state_with_image_session(state, image_session)
    screen = await render_screen(
        screen="image_active",
        session=session,
        db_user=db_user,
        extra={"image_session": image_session},
    )
    await message.answer(screen.text, reply_markup=screen.reply_markup)


async def _show_active_image_session_callback(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    image_session: ImageSession,
) -> None:
    await _sync_state_with_image_session(state, image_session)
    screen = await render_screen(
        screen="image_active",
        session=session,
        db_user=db_user,
        extra={"image_session": image_session},
    )
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        screen.text,
        reply_markup=screen.reply_markup,
    )


async def _ensure_active_image_session_from_state(
    *,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
    source: Message | CallbackQuery | None = None,
    bot: Bot | None = None,
) -> ImageSession | None:
    data = await state.get_data()
    existing = await repo.get_active_image_session(session, db_user.id)
    raw_model_key = str(data.get("model_key") or "").strip()
    if existing and not raw_model_key:
        await _sync_state_with_image_session(state, existing)
        return existing

    model_key = _image_model_key(raw_model_key or NANA_BANANO_DEFAULT_MODEL)

    if existing:
        try:
            state_session_id = int(data.get("image_session_id") or 0)
        except (TypeError, ValueError):
            state_session_id = 0
        if state_session_id == getattr(existing, "id", None) and existing.model == model_key:
            return existing

    max_refs = int(IMAGE_CAPS.get(model_key, {}).get("max_refs", 0) or 0)
    if source is None:
        if await _reference_count_for_limit(bot, data, max_refs) > max_refs:
            raise ValueError(f"Model supports at most {max_refs} reference images")
    elif await _accept_reference_candidate(source, bot, data, max_refs) is None:
        return None
    if raw_model_key != model_key:
        await state.update_data(model_key=model_key)

    aspect_ratio = data.get("aspect_ratio")
    mode = data.get("image_mode") or data.get("mode", "text")
    if _supports_img2img(model_key) and _state_has_reference(data):
        mode = "image"
        await state.update_data(mode=mode, image_mode=mode)
    quality = _normalize_session_quality(
        model_key,
        aspect_ratio,
        data.get("quality", "basic"),
    )
    count = _normalize_image_count(model_key, data.get("count", 1))

    image_session = await repo.create_image_session(
        session=session,
        user_id=db_user.id,
        model=model_key,
        mode=mode,
        aspect_ratio=aspect_ratio,
        quality=quality,
        count=count,
        base_prompt=None,
        reference_file_id=data.get("image_file_id"),
        reference_file_ids=_state_reference_file_ids(data) if mode == "image" else None,
        reference_url=_state_reference_url(data) if mode == "image" else None,
        reference_urls=_state_reference_urls(data) if mode == "image" else None,
    )
    await state.update_data(image_session_id=image_session.id, count=count, image_count=count)
    return image_session


async def _remember_direct_user_prompt(
    *, session: AsyncSession, db_user: User, image_session: ImageSession,
    prompt: str, data: dict, parent_generation_id: int | None = None,
) -> None:
    """Promote only authenticated direct text, never copied session/history text."""
    if (not prompt or getattr(image_session, "user_id", None) != db_user.id
            or data.get("source_feed_gen_id") or data.get("pending_source_feed_gen_id")
            or data.get("hidden_prompt") or data.get("style_edit_kind")):
        return
    parent_ids = [value for value in (image_session.last_generation_id, parent_generation_id) if value]
    history = await session.execute(
        select(Generation.user_id, Generation.source_feed_gen_id, Generation.input_params)
        .where(or_(Generation.image_session_id == image_session.id, Generation.id.in_(parent_ids)))
    )
    if any(row.user_id != db_user.id or generation_prompt_is_protected(row) for row in history.all()):
        return
    # An old unmarked session may contain a foreign prompt even without history.
    # Replacing both fields prevents a new user message from blessing that text.
    if image_session.prompt_provenance != "user_supplied":
        image_session.base_prompt = prompt
    image_session.last_prompt = prompt
    image_session.prompt_provenance = "user_supplied"
    await session.commit()


async def _promote_reference_mode_if_needed(
    *,
    session: AsyncSession,
    state: FSMContext,
    image_session: ImageSession,
    data: dict,
    current_mode: str | None,
    reference_url: str | list[str] | None,
) -> str | None:
    if current_mode == "image" or not reference_url or not _supports_img2img(image_session.model):
        return current_mode
    if not (_state_has_reference(data) or _session_has_stored_reference(image_session)):
        return current_mode

    image_session.mode = "image"
    await session.commit()
    await state.update_data(mode="image", image_mode="image")
    return "image"


def _session_ratio_choices_kb(image_session: ImageSession) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    ratios = _ratio_options_for_mode(image_session.model, image_session.mode)
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅ ' if ratio == image_session.aspect_ratio else ''}{ratio}",
            callback_data=f"img_sset_ratio:set:{image_session.id}:{ratio}",
        )
        for ratio in ratios
    ]
    for i in range(0, len(buttons), 3):
        builder.row(*buttons[i:i + 3])
    builder.row(InlineKeyboardButton(text="← К настройкам", callback_data="img_session:settings"))
    return builder.as_markup()


def _session_quality_choices_kb(image_session: ImageSession) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for quality, label in _quality_options(image_session.model):
        builder.row(
            InlineKeyboardButton(
                text=f"{'✅ ' if image_session.quality == quality else ''}{label}",
                callback_data=f"img_sset_quality:set:{image_session.id}:{quality}",
            )
        )
    builder.row(InlineKeyboardButton(text="← К настройкам", callback_data="img_session:settings"))
    return builder.as_markup()


def _session_count_choices_kb(image_session: ImageSession) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    counts = IMAGE_CAPS.get(image_session.model, {}).get("counts", [1])
    for count in counts:
        builder.row(
            InlineKeyboardButton(
                text=f"{'✅ ' if image_session.count == count else ''}{count} шт",
                callback_data=f"img_sset_count:set:{image_session.id}:{count}",
            )
        )
    builder.row(InlineKeyboardButton(text="← К настройкам", callback_data="img_session:settings"))
    return builder.as_markup()


def _repeat_reference_count(image_session: ImageSession, data: dict) -> int:
    return len(_active_reference_file_ids(image_session, data)) + len(_stored_reference_urls(image_session))


def _apply_default_repeat_ratio(image_session: ImageSession, data: dict) -> bool:
    """Default repeats to portrait unless the repeat flow selected a ratio explicitly."""
    explicitly_selected = (
        data.get("pending_action_type") == ImageGenerationAction.repeat.value
        and data.get("repeat_aspect_ratio_explicit")
    )
    if data.get("repeat_aspect_ratio") or explicitly_selected:
        return False
    if "9:16" not in _ratio_options_for_mode(image_session.model, image_session.mode):
        return False
    if image_session.aspect_ratio == "9:16":
        return False
    image_session.aspect_ratio = "9:16"
    image_session.quality = _normalize_session_quality(
        image_session.model,
        image_session.aspect_ratio,
        image_session.quality,
    )
    return True


def _repeat_setup_text(image_session: ImageSession, prompt: str, data: dict) -> str:
    caps = IMAGE_CAPS.get(image_session.model, {})
    max_refs = int(caps.get("max_refs", 1) or 1)
    quality_label = _quality_label(image_session.model, image_session.quality) if caps.get("has_quality") else "фиксированное"
    ratio_label = image_session.aspect_ratio or "по умолчанию"
    protected = bool(data.get("source_feed_gen_id") or data.get("pending_source_feed_gen_id"))
    prompt_text = "Промпт автора скрыт" if protected else html.escape(prompt)
    return (
        "🔁 <b>Повтор генерации</b>\n\n"
        "Перед запуском можно добавить референсы и выбрать формат кадра.\n\n"
        f"🎨 <b>{html.escape(get_image_model_label(image_session.model))}</b>\n"
        f"Референсы: <b>{_repeat_reference_count(image_session, data)}/{max_refs}</b>\n"
        f"Формат: <b>{html.escape(str(ratio_label))}</b>\n"
        f"Качество: <b>{html.escape(str(quality_label))}</b>\n\n"
        f"📝 <b>Промпт</b>\n{prompt_text}"
    )


def _repeat_setup_kb(image_session: ImageSession) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    caps = IMAGE_CAPS.get(image_session.model, {})
    ratios = _ratio_options_for_mode(image_session.model, image_session.mode)
    if ratios:
        builder.button(text="📐 Формат", callback_data=f"img_repeat:ratio:{image_session.id}")
    if caps.get("has_quality"):
        builder.button(text="💎 Качество", callback_data=f"img_repeat:quality:{image_session.id}")
    builder.adjust(2)
    builder.row(InlineKeyboardButton(text="🧠 Сменить модель", callback_data=f"img_repeat:model:{image_session.id}"))
    if _supports_img2img(image_session.model):
        builder.row(InlineKeyboardButton(text="📎 Добавить референс", callback_data="img_repeat:refs"))
    builder.row(InlineKeyboardButton(text="✅ Запустить повтор", callback_data="img_repeat:launch"))
    builder.row(InlineKeyboardButton(text="← К серии", callback_data=f"img_sset:back:{image_session.id}"))
    return builder.as_markup()


def _repeat_ratio_choices_kb(image_session: ImageSession) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    ratios = _ratio_options_for_mode(image_session.model, image_session.mode)
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅ ' if ratio == image_session.aspect_ratio else ''}{ratio}",
            callback_data=f"img_repeat:ratio:set:{image_session.id}:{ratio}",
        )
        for ratio in ratios
    ]
    for i in range(0, len(buttons), 3):
        builder.row(*buttons[i:i + 3])
    builder.row(InlineKeyboardButton(text="← К повтору", callback_data=f"img_repeat:back:{image_session.id}"))
    return builder.as_markup()


def _repeat_quality_choices_kb(image_session: ImageSession) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for quality, label in _quality_options(image_session.model):
        builder.row(
            InlineKeyboardButton(
                text=f"{'✅ ' if image_session.quality == quality else ''}{label}",
                callback_data=f"img_repeat:quality:set:{image_session.id}:{quality}",
            )
        )
    builder.row(InlineKeyboardButton(text="← К повтору", callback_data=f"img_repeat:back:{image_session.id}"))
    return builder.as_markup()


async def _current_feed_image_edit_parent(
    *, session: AsyncSession, state: FSMContext, db_user: User,
    image_session: ImageSession, parent_generation_id: int | None,
    action_type: ImageGenerationAction, source_feed_gen_id: int,
):
    """Intent comes only from a current, owned explicit Telegram edit flow."""
    data = await state.get_data()
    if (
        action_type != ImageGenerationAction.remix or not isinstance(data, dict)
        or data.get("remix_mode") is not True
        or getattr(image_session, "user_id", None) != db_user.id
        or data.get("image_session_id") != image_session.id
        or not parent_generation_id
        or data.get("remix_parent_generation_id") != parent_generation_id
    ):
        return None
    parent = await repo.get_generation_by_id(session, parent_generation_id)
    if parent is None or getattr(parent, "id", None) != parent_generation_id:
        return None
    if getattr(parent, "user_id", None) != db_user.id:
        parent = await repo.get_public_feed_generation(session, parent_generation_id)
        if parent is None or getattr(parent, "id", None) != parent_generation_id:
            return None
    if parent_generation_id != source_feed_gen_id and getattr(parent, "source_feed_gen_id", None) != source_feed_gen_id:
        return None
    source_type = getattr(getattr(parent, "gen_type", None), "value", getattr(parent, "gen_type", None))
    if source_type != "image" or not canonical_generation_result_url(parent):
        return None
    if (
        getattr(parent, "image_session_id", None) != image_session.id
        and getattr(image_session, "last_generation_id", None) != parent_generation_id
        and not set(_stored_reference_urls(image_session)).intersection(generation_result_reference_urls(parent))
    ):
        return None
    return parent


async def _launch_session_generation(
    *,
    source_message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    image_session: ImageSession,
    prompt: str,
    action_type: ImageGenerationAction,
    reference_url: str | list[str] | None,
    parent_generation_id: int | None,
    source_feed_gen_id: int | None = None,
    feed_change_request: str | None = None,
    launching_text: str,
    queued_text: str,
) -> bool:
    from core.canonical_private_edit import PRIVATE_REFS_MARKER, generation_has_private_refs

    if getattr(image_session, "prompt_provenance", None) == PRIVATE_REFS_MARKER:
        await source_message.answer("Приватные референсы нужно открыть в новом редакторе; поцелуи не списаны.")
        return False
    # Resolve permission from the authenticated actor and actual source row.
    requested_source = await repo.get_generation_by_id(session, source_feed_gen_id) if source_feed_gen_id else None
    if requested_source is not None and getattr(requested_source, "user_id", None) == db_user.id and generation_has_private_refs(requested_source):
        await source_message.answer("Приватные референсы нужно открыть в новом редакторе; поцелуи не списаны.")
        return False
    if parent_generation_id and parent_generation_id != source_feed_gen_id:
        previous_private = await repo.get_generation_by_id(session, parent_generation_id)
        if previous_private is not None and getattr(previous_private, "user_id", None) == db_user.id and generation_has_private_refs(previous_private):
            await source_message.answer("Приватные референсы нужно открыть в новом редакторе; поцелуи не списаны.")
            return False
    own_recipe = (
        requested_source is not None and getattr(requested_source, "id", None) == source_feed_gen_id
        and owned_generation_prompt_is_visible(requested_source, db_user.id)
    )
    original_source_id = source_feed_gen_id
    source_feed_gen_id = None if own_recipe else source_feed_gen_id
    feed_context = None
    original_recipe_replay = False
    edit_parent = await _current_feed_image_edit_parent(
        session=session, state=state, db_user=db_user, image_session=image_session,
        parent_generation_id=parent_generation_id, action_type=action_type,
        source_feed_gen_id=original_source_id,
    ) if original_source_id else None
    if own_recipe and original_source_id:
        refs = [reference_url] if isinstance(reference_url, str) else list(reference_url or [])
        identity_refs = feed_identity_references(requested_source, refs)
        if any(not public_url_is_available(url) for url in identity_refs):
            await source_message.answer("Часть твоих фото недоступна. Загрузи их заново; поцелуи не списаны.")
            return False
        if edit_parent is None and (identity_refs or feed_change_request):
            # Visible own recipe is authorized; no finished face competes with the user's photos.
            previous = (
                await repo.get_generation_by_id(session, parent_generation_id)
                if parent_generation_id and parent_generation_id != original_source_id else None
            )
            safe_previous = trusted_feed_image_prompt(
                previous, user_id=db_user.id, source_generation_id=original_source_id,
                has_user_references=bool(identity_refs),
            )
            if (previous is not None and safe_previous is None and feed_change_request is None
                    and prompt.strip() != str(requested_source.prompt or "").strip()):
                await source_message.answer(str(legacy_feed_edit_unavailable()), reply_markup=main_menu_kb())
                return False
            if safe_previous is not None:
                prompt = safe_previous
                if feed_change_request:
                    prompt += "\n\n" + feed_change_request.strip()
            else:
                prompt = build_owned_feed_image_prompt(
                    requested_source.prompt, feed_change_request or "",
                )
            if identity_refs:
                reference_url = identity_refs
    if source_feed_gen_id:
        image_session.base_prompt = None
        image_session.last_prompt = None
        image_session.prompt_provenance = None
        await session.commit()
        source = await repo.get_public_feed_generation(session, source_feed_gen_id)
        source_type = getattr(getattr(source, "gen_type", None), "value", getattr(source, "gen_type", None))
        refs = [reference_url] if isinstance(reference_url, str) else list(reference_url or [])
        source_url = selected_feed_source_url(source, refs) if source_type == "image" else None
        identity_refs = feed_identity_references(source, refs)
        fixed_composition = (
            edit_parent is not None
            and getattr(edit_parent, "id", None) != source_feed_gen_id
            and getattr(edit_parent, "user_id", None) == db_user.id
        )
        previous_scene = (
            await repo.get_generation_by_id(session, parent_generation_id)
            if parent_generation_id and parent_generation_id != source_feed_gen_id else None
        )
        scene_marker = trusted_feed_image_scene(
            previous_scene, user_id=db_user.id, source_generation_id=source_feed_gen_id,
        )
        owned_derived_scene = bool(scene_marker and scene_marker[0] != source_feed_gen_id)
        if source_type == "image" and not own_recipe and not _supports_img2img(image_session.model):
            await source_message.answer("Эта модель не поддерживает повтор по промпту и фото; поцелуи не списаны.")
            return False
        if source_type == "image" and not own_recipe and not fixed_composition and not owned_derived_scene and not identity_refs:
            await source_message.answer("Для повтора фото из ленты загрузи своё фото; поцелуи не списаны.")
            return False
        original_recipe_replay = bool(
            (not fixed_composition or image_session.model == "nano-banana-2.1")
            and not owned_derived_scene
            and identity_refs and image_session.model in IMAGE_CAPS
            and feed_image_original_recipe_allowed(
                source, user_id=db_user.id, model_key=image_session.model,
                enabled=settings.FEED_ORIGINAL_RECIPE_ENABLED,
            )
        )
        if (source_type == "image" and not own_recipe and not original_recipe_replay
                and not fixed_composition and not owned_derived_scene):
            await source_message.answer("Повтор по промпту автора временно недоступен; поцелуи не списаны.")
            return False
        if original_recipe_replay:
            recipe_source = await resolve_feed_image_recipe_origin(
                source, lambda generation_id: repo.get_public_feed_generation(session, generation_id),
            )
            if recipe_source is None or not str(getattr(recipe_source, "prompt", "") or "").strip():
                await source_message.answer("Исходный рецепт автора недоступен; поцелуи не списаны.")
                return False
            identity_refs = feed_identity_references(recipe_source, identity_refs)
            if not identity_refs:
                await source_message.answer("Для повтора фото из ленты загрузи своё фото; поцелуи не списаны.")
                return False
            if any(not public_url_is_available(ref) for ref in identity_refs):
                await source_message.answer("Часть твоих фото недоступна. Загрузи их заново; поцелуи не списаны.")
                return False
            creator = feed_image_recipe_source_parameters(recipe_source)
            if len(identity_refs) < creator["required_images"]:
                await source_message.answer(
                    f"Для повтора по рецепту загрузи {creator['required_images']} своих фото; поцелуи не списаны.",
                    reply_markup=main_menu_kb(),
                )
                return False
            if any(ref in creator["original_urls"] for ref in identity_refs):
                await source_message.answer("Нельзя использовать скрытые референсы автора.")
                return False
            previous = (
                await repo.get_generation_by_id(session, parent_generation_id)
                if parent_generation_id and parent_generation_id != source.id else None
            )
            inherited = trusted_feed_image_recipe_prompt(
                previous, user_id=db_user.id, source_generation_id=source.id,
            )
            if feed_image_recipe_claimed(previous) and inherited is None:
                await source_message.answer(str(legacy_feed_edit_unavailable()))
                return False
            previous_instruction = trusted_feed_image_recipe_instruction(
                previous, user_id=db_user.id, source_generation_id=source.id,
            )
            legacy_changes = (
                trusted_feed_image_legacy_changes(
                    previous, user_id=db_user.id, source_generation_id=source.id,
                ) if inherited is None else None
            )
            changes = "\n\n".join(part for part in (legacy_changes, feed_change_request) if part)
            try:
                instruction = await get_feed_recipe_identity_instruction(session)
            except (RuntimeError, ValueError, SQLAlchemyError):
                logger.exception("feed_photo_recipe_identity_policy_unavailable source_gen=%s", source.id)
                await source_message.answer("Настройка переноса лица временно недоступна; поцелуи не списаны.")
                return False
            prompt = build_feed_image_recipe_prompt(
                inherited or str(recipe_source.prompt or ""),
                change_request=changes, previous_instruction=previous_instruction,
                identity_instruction=instruction,
            )
            state_data = await state.get_data()
            explicitly_selected = isinstance(state_data, dict) and (
                "repeat_aspect_ratio" in state_data or "aspect_ratio_explicit" in state_data
            )
            if (
                not explicitly_selected and creator["aspect_ratio"]
                and creator["aspect_ratio"] in _ratio_options_for_mode(image_session.model, image_session.mode)
            ):
                image_session.aspect_ratio = creator["aspect_ratio"]
            if not (isinstance(state_data, dict) and state_data.get("quality_explicit")) and creator["quality"]:
                image_session.quality = creator["quality"]
            refs = identity_refs
            feed_context = {
                FEED_REMIX_CONTEXT_KEY: feed_image_recipe_context(
                    source.id, prompt, photo_one_identity_instruction(instruction),
                ),
            }
            logger.info(
                "feed_photo_recipe_bot source_gen=%s user=%s model=%s identity_refs=%s",
                source.id, db_user.id, image_session.model, len(refs),
            )
            reference_url = refs[0] if len(refs) == 1 else refs
        if fixed_composition:
            source_url = canonical_generation_result_url(edit_parent)
            identity_refs = feed_identity_references(edit_parent, identity_refs)
        personalized = bool(
            action_type == ImageGenerationAction.remix or feed_change_request
            or prompt.strip() != str(getattr(source, "prompt", "") or "").strip()
            or identity_refs
        )
        if personalized and not original_recipe_replay:
            try:
                previous = (
                    await repo.get_generation_by_id(session, parent_generation_id)
                    if parent_generation_id and parent_generation_id != source_feed_gen_id else None
                )
                if source is None or getattr(source, "id", None) != source_feed_gen_id:
                    raise legacy_feed_edit_unavailable()
                scene, source_url, identity_refs = await _resolve_feed_image_scene(
                    session=session, db_user=db_user, source=source, references=refs,
                    previous=previous, edit_parent=edit_parent,
                )
                safe_previous = trusted_feed_image_prompt(
                    previous, user_id=db_user.id, source_generation_id=source_feed_gen_id,
                    has_user_references=bool(identity_refs), fixed_composition=fixed_composition,
                    scene_first=True,
                )
                if feed_change_request is None and prompt.strip() != str(getattr(source, "prompt", "") or "").strip() and safe_previous is None:
                    raise legacy_feed_edit_unavailable()
                public_base = build_feed_image_prompt(
                    has_user_references=bool(identity_refs), fixed_composition=fixed_composition,
                    scene_first=True,
                    has_source_media=bool(source_url and public_url_is_available(source_url) and _supports_img2img(image_session.model)),
                )
                if any(not public_url_is_available(url) for url in identity_refs):
                    raise FeedRemixUnavailable("Часть твоих фото недоступна. Загрузи их заново; поцелуи не списаны.")
                prompt = safe_previous or public_base
                if feed_change_request:
                    prompt += "\n\n" + feed_change_request.strip()
                feed_context = {FEED_REMIX_CONTEXT_KEY: feed_image_remix_context(
                    source_feed_gen_id, prompt, source_image_url=source_url, scene_generation_id=scene.id,
                )}
                refs = order_feed_image_references(source_url, identity_refs, source_first=True)
                max_refs = int(IMAGE_CAPS.get(image_session.model, {}).get("max_refs", 1) or 1)
                if len(refs) > max_refs:
                    raise FeedRemixUnavailable(
                        f"Модель поддерживает до {max_refs} фото, включая исходное фото из ленты. Выбери другую модель или убери лишние референсы."
                    )
            except FeedRemixUnavailable as exc:
                await source_message.answer(str(exc), reply_markup=main_menu_kb())
                return False
            reference_url = refs[0] if len(refs) == 1 else refs
    try:
        validate_image_prompt(image_session.model, prompt)
    except ValueError as exc:
        await source_message.answer(str(exc), reply_markup=main_menu_kb())
        return False

    # Validate the exact deduplicated set before creating or charging any task.
    # Every Telegram image launch (including legacy/review/repeat) crosses here.
    refs = [reference_url] if isinstance(reference_url, str) else list(reference_url or [])
    refs = list(dict.fromkeys(url.strip() for url in refs if isinstance(url, str) and url.strip()))
    max_refs = int(IMAGE_CAPS.get(image_session.model, {}).get("max_refs", 1) or 1)
    if len(refs) > max_refs:
        await source_message.answer(
            f"Модель поддерживает до {max_refs} фото. Убери лишние референсы или выбери другую модель.",
            reply_markup=image_session_kb(parent_generation_id, allow_publish=not bool(source_feed_gen_id)),
        )
        return False
    reference_url = refs[0] if isinstance(reference_url, str) and refs else refs or None

    normalized_count = _normalize_image_count(image_session.model, image_session.count)
    if normalized_count != image_session.count:
        image_session.count = normalized_count
        await session.commit()
        await state.update_data(count=normalized_count, image_count=normalized_count)

    normalized_quality = _normalize_session_quality(
        image_session.model,
        image_session.aspect_ratio,
        image_session.quality,
    )
    if normalized_quality != image_session.quality:
        image_session.quality = normalized_quality
        await session.commit()
        await state.update_data(quality=normalized_quality)

    model_cost = await repo.resolve_image_model_cost(
        session,
        image_session.model,
        quality=normalized_quality,
    )
    if image_session.model in MULTI_IMAGE_MODELS and model_cost is None:
        await source_message.answer("Это качество временно недоступно. Выбери другое в настройках.")
        return False
    nominal_credits = float(model_cost.credits if model_cost else 1)
    if image_session.model in MULTI_IMAGE_MODELS:
        nominal_credits *= normalized_count

    model = _safe_image_model(image_session.model)
    if model is None:
        await source_message.answer(
            "❌ Модель серии больше не поддерживается.",
            reply_markup=main_menu_kb(),
        )
        return False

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

    if _requires_reference_image(image_session.model) and not reference_url:
        await source_message.answer(
            "❌ Эта модель требует референс-изображение. Отправь фото.",
            reply_markup=image_session_kb(parent_generation_id, allow_publish=not bool(source_feed_gen_id)),
        )
        return False

    active_count = await repo.count_user_active_generations(session, db_user.id)
    if active_count >= MAX_CONCURRENT_GENERATIONS:
        await source_message.answer(
            f"⏳ У тебя уже {active_count} генераций в очереди. "
            f"Подожди, пока завершатся текущие.",
            reply_markup=main_menu_kb(),
        )
        return False

    charge = await repo.charge_image_generation(
        session,
        user_id=db_user.id,
        model_key=image_session.model,
        amount=nominal_credits,
    )
    if not charge.allowed:
        await source_message.answer("❌ Недостаточно 💋.", reply_markup=main_menu_kb())
        return False
    charged_credits = charge.charged_credits

    gen = await repo.create_generation(
        session,
        db_user.id,
        image_session.model,
        GenerationType.image,
        prompt,
        charged_credits,
        image_session_id=image_session.id,
        parent_generation_id=parent_generation_id,
        action_type=action_type,
        source_feed_gen_id=source_feed_gen_id,
        input_params={
            "reference_images": ([reference_url] if isinstance(reference_url, str) else list(reference_url or [])),
            **(feed_context or {}),
        },
    )
    session_prompt = None if original_recipe_replay else prompt if not source_feed_gen_id or feed_context is not None else None
    await repo.update_image_session_last_prompt(session, image_session.id, session_prompt)
    image_session.last_prompt = session_prompt

    status_msg = await source_message.answer(launching_text)
    image_request_id = (
        neironych_image_adapter.client_request_id_for_generation(gen.id)
        if model in (MULTI_IMAGE_MODELS | {ImageModel.NANO_BANANA_21, ImageModel.NANO_BANANA_2, ImageModel.NANO_BANANA_PRO, ImageModel.NANO_BANANA_PRO_VIP}) or model.value in (SEEDREAM_5_MODELS | GPT_IMAGE_MODELS) else None
    )

    async def persist_kie_handoff() -> None:
        if not image_request_id:
            return
        saved = await repo.update_generation_task(
            session, gen.id, neironych_image_adapter.encode_kie_handoff_id(image_request_id),
            expected_task_id=neironych_image_adapter.encode_task_id(image_request_id),
        )
        if not saved:
            raise RuntimeError("Seedream KIE handoff lost generation ownership")

    async def persist_neironych_submission(request_id: str, snapshot: dict) -> None:
        saved = await (repo.persist_neironych_gpt_submission if model.value in GPT_IMAGE_MODELS else repo.persist_neironych_nano_pro_submission if model.value in NANO_PRO_MODELS
            else repo.persist_neironych_nano3_submission if model in MULTI_IMAGE_MODELS
            else repo.persist_neironych_nano2_submission)(
            session, gen.id, neironych_image_adapter.encode_task_id(request_id), snapshot,
        )
        if not saved:
            raise neironych_image_adapter.NeironychImageError(
                "Nano Banana 2 submission already admitted or finalized", request_id=request_id,
            )

    async def persist_nexus_submission(request_id: str, snapshot: dict) -> None:
        saved = await repo.persist_nexus_image_submission(
            session, gen.id, nexus_image_adapter.encode_submission_id(request_id), snapshot
        )
        if not saved:
            raise nexus_image_adapter.NexusImageSubmissionUnknown(
                "Nexus submission already persisted or generation finalized",
                idempotency_key=request_id,
            )

    async def show_http_5xx_settlement(settlement: tuple[bool, float]) -> bool:
        if settlement[0]:
            text = "❌ Генератор вернул ошибку сервера."
            if settlement[1] > 0:
                text += " Кредиты возвращены."
            await status_msg.edit_text(
                text,
                reply_markup=image_session_kb(
                    parent_generation_id, allow_publish=not bool(source_feed_gen_id),
                ),
            )
            return False
        # A signed callback or another reconciler won the guarded transition.
        await session.refresh(gen)
        await _sync_state_with_image_session(state, image_session)
        current = getattr(gen.status, "value", gen.status)
        if current == GenerationStatus.done.value:
            text = f"✅ Результат получен. Задача APIX: <code>{gen.id}</code>"
        elif current == GenerationStatus.failed.value:
            text = f"❌ Генерация завершилась с ошибкой. Задача APIX: <code>{gen.id}</code>"
        else:
            text = (
                "⏳ Запрос отправлен, проверяем статус.\n"
                f"Задача APIX: <code>{gen.id}</code>\n"
                "Не запускай её повторно: результат может ещё прийти."
            )
        await status_msg.edit_text(text)
        return current in {GenerationStatus.pending.value, GenerationStatus.processing.value}

    try:
        if image_request_id:
            initial_identity = (
                neironych_image_adapter.encode_task_id(image_request_id)
                if image_primary == "neironych" or model.value in SEEDREAM_5_MODELS
                else nexus_image_adapter.encode_submission_id(image_request_id)
            )
            await repo.update_generation_task(session, gen.id, initial_identity)
        result = await image_service.generate_image(
            model,
            prompt,
            image_url=reference_url,
            aspect_ratio=image_session.aspect_ratio,
            n=normalized_count,
            quality=normalized_quality,
            callback_url=callback_url_for_generation(_kie_callback_url(), gen.id) if model.value in SEEDREAM_5_MODELS else _kie_callback_url(),
            request_id=image_request_id,
            primary_provider=image_primary,
            before_nexus_submit=persist_nexus_submission,
            before_neironych_submit=persist_neironych_submission,
            before_kie_submit=persist_kie_handoff,
        )
    except image_service.kieai_client.KieSubmissionOutcomeUnknown:
        logger.warning("Seedream KIE acceptance unknown gen=%s; awaiting signed callback", gen.id)
        await status_msg.edit_text("⏳ Уточняем результат у генератора. Не запускай запрос повторно.")
        return True
    except nexus_image_adapter.NexusImageSubmissionUnknown as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="nexus",
            expected_task_id=nexus_image_adapter.encode_submission_id(exc.idempotency_key),
        ) if is_http_5xx(exc) else None
        if settlement is not None:
            logger.warning("Telegram Nexus image HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            return await show_http_5xx_settlement(settlement)
        logger.warning(
            "Telegram Nano Banana 2.1 Nexus outcome unknown gen=%s idempotency_key=%s",
            gen.id, exc.idempotency_key,
        )
        await _sync_state_with_image_session(state, image_session)
        await status_msg.edit_text(
            f"⏳ Запрос отправлен, проверяем статус.\n"
            f"Задача APIX: <code>{gen.id}</code>\n"
            "Не запускай её повторно: результат может ещё прийти."
        )
        return True
    except nexus_image_adapter.NexusApiError as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="nexus",
        )
        if settlement is not None:
            logger.warning("Telegram Nexus image HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            return await show_http_5xx_settlement(settlement)
        await repo.fail_generation_and_refund(
            session, gen.id, str(exc), refund_note="bot_image_nexus_error",
        )
        await status_msg.edit_text(
            telegram_image_error_text(exc),
            reply_markup=image_session_kb(
                parent_generation_id, allow_publish=not bool(source_feed_gen_id),
            ),
        )
        return False
    except neironych_image_adapter.NeironychImageRejected as exc:
        won, refunded = await repo.fail_generation_and_refund(
            session, gen.id, "Генератор не принял запрос.",
            refund_note="bot_image:neironych_not_accepted",
            **({"expected_task_id": neironych_image_adapter.encode_task_id(image_request_id)}
               if image_request_id else {"require_missing_task_id": True}),
        )
        logger.warning("Telegram image definitively rejected gen=%s request_id=%s status=%s",
                       gen.id, exc.request_id, exc.status_code)
        if won:
            await status_msg.edit_text(
                "❌ Не удалось запустить генерацию." + (" Кредиты возвращены." if refunded > 0 else ""),
                reply_markup=image_session_kb(parent_generation_id, allow_publish=not bool(source_feed_gen_id)),
            )
        return not won
    except neironych_image_adapter.NeironychImageError as exc:
        settlement = await settle_image_http_5xx(
            session, gen.id, exc, provider="neironych",
            expected_task_id=neironych_image_adapter.encode_task_id(image_request_id),
        ) if is_http_5xx(exc) and image_request_id else None
        if settlement is not None:
            logger.warning("Telegram Neironych image HTTP 5xx settled gen=%s refunded=%s", gen.id, settlement[1])
            return await show_http_5xx_settlement(settlement)
        logger.warning("Telegram Nano Banana 2.1 awaiting reconciliation gen=%s request_id=%s",
                       gen.id, exc.request_id)
        await _sync_state_with_image_session(state, image_session)
        await status_msg.edit_text(
            f"⏳ Запрос отправлен, проверяем статус.\n"
            f"Задача APIX: <code>{gen.id}</code>\n"
            "Не запускай её повторно: результат может ещё прийти."
        )
        return True
    except Exception as e:
        logger.error("Session image generation error: %s", e)
        _, refunded = await repo.fail_generation_and_refund(
            session,
            gen.id,
            str(e),
            refund_note="bot_image_gen",
        )
        await status_msg.edit_text(
            telegram_image_error_text(e),
            reply_markup=image_session_kb(parent_generation_id, allow_publish=not bool(source_feed_gen_id)),
        )
        return False

    publish_actions_allowed = not bool(source_feed_gen_id)
    prompt_actions_allowed = publish_actions_allowed and action_type != ImageGenerationAction.repeat
    prompt_for_menu = prompt if prompt_actions_allowed else None
    expected_task_id = (
        nexus_image_adapter.encode_submission_id(image_request_id)
        if image_request_id and getattr(result, "is_async", True) and model.value not in SEEDREAM_5_MODELS
        else (neironych_image_adapter.encode_kie_handoff_id(image_request_id)
              if model.value in SEEDREAM_5_MODELS and getattr(result, "is_async", True)
              else neironych_image_adapter.encode_task_id(image_request_id)) if image_request_id else None
    )
    guard = {"expected_task_id": expected_task_id} if expected_task_id else {}
    await repo.update_generation_task(session, gen.id, result.task_id or "", **guard)
    task_reference = provider_task_reference(result.task_id)
    await _sync_state_with_image_session(state, image_session)
    await state.update_data(credits=nominal_credits, source_feed_gen_id=source_feed_gen_id)

    if not getattr(result, "is_async", True):
        result_urls = _direct_image_result_urls(result)
        result_urls = _filter_reference_echoes(result_urls, reference_url)
        if not result_urls:
            err = "Provider returned reference image instead of generated result"
            _, refunded = await repo.fail_generation_and_refund(
                session,
                gen.id,
                err,
                refund_note="bot_image_reference_echo",
            )
            await status_msg.edit_text(
                "❌ Генератор вернул референс вместо нового результата. 💋 возвращены." + task_reference,
                reply_markup=image_session_kb(parent_generation_id, allow_publish=publish_actions_allowed),
            )
            return False

        finished = await repo.finish_generation(session, gen.id, result_urls[0], result_urls=result_urls, **guard)
        if not finished:
            return True
        await repo.update_image_session_last_result(session, image_session.id, result_urls[0], gen.id)
        image_session.last_result_url = result_urls[0]
        image_session.last_generation_id = gen.id
        try:
            await status_msg.delete()
        except Exception:
            pass

        caption = (
            "✅ <b>Готово!</b>\n\n"
            + (f"🖼️ <b>Вариантов:</b> {len(result_urls)}\n\n" if len(result_urls) > 1 else "")
            + "🎨 <b>Серия активна.</b>\n"
            + "Теперь просто отправляй новый текст или фото — настройки сохранятся."
            + task_reference
        )
        deliveries = []
        if len(result_urls) > 1:
            group_delivery = await send_image_group_to_message(
                message=source_message,
                result_urls=result_urls,
                generation_prefix=gen.id,
                caption=caption,
                log_prefix="image-gen-direct-group",
            )
            if group_delivery.delivered:
                deliveries = [group_delivery]
            else:
                for idx, url in enumerate(result_urls):
                    delivery = await send_image_to_message(
                        message=source_message,
                        result_url=url,
                        generation_id=f"{gen.id}_{idx + 1}",
                        caption=caption if idx == 0 else None,
                        log_prefix="image-gen-direct",
                    )
                    deliveries.append(delivery)
                    if not delivery.delivered:
                        logger.warning("Failed to send direct image result user=%s gen=%s idx=%s", db_user.tg_id, gen.id, idx)
        else:
            delivery = await send_image_to_message(
                message=source_message,
                result_url=result_urls[0],
                generation_id=f"{gen.id}_1",
                caption=caption,
                log_prefix="image-gen-direct",
            )
            deliveries = [delivery]
            if not delivery.delivered:
                logger.warning("Failed to send direct image result user=%s gen=%s", db_user.tg_id, gen.id)

        preview_fallback_used = any(item.mode == "document" for item in deliveries)
        preview_delivered = any(item.delivered for item in deliveries)
        original_delivery_ok = True
        should_send_originals = bool(result_urls)
        if should_send_originals:
            await source_message.answer(
                "📎 <b>Оригиналы ниже файлами</b> — можно скачать без сжатия."
                if not preview_fallback_used
                else "📎 <b>Telegram не принял часть превью как фото.</b> Ниже дублирую оригиналы файлами без потери качества.",
            )
            for idx, url in enumerate(result_urls):
                sent = await send_original_document_to_message(
                    message=source_message,
                    result_url=url,
                    generation_id=f"{gen.id}_{idx + 1}",
                    caption=(f"Исходник {idx + 1}/{len(result_urls)}" if len(result_urls) > 1 else "Исходник")
                    + task_reference,
                    log_prefix="image-gen-source-document",
                )
                if not sent:
                    original_delivery_ok = False
                    logger.warning("Failed to send direct image source document user=%s gen=%s idx=%s", db_user.tg_id, gen.id, idx)

        if not preview_delivered or not original_delivery_ok:
            links = "\n".join(result_urls)
            await source_message.answer(
                "✅ <b>Результат готов.</b>\n\n"
                "Telegram не принял часть файлов, поэтому оставляю прямую ссылку:\n"
                f"{links}" + task_reference,
            )

        await source_message.answer(
            "Что делаем дальше?",
            reply_markup=image_session_kb(
                gen.id,
                prompt=prompt_for_menu,
                allow_publish=publish_actions_allowed,
                allow_copy_prompt=prompt_actions_allowed,
            ),
        )
        return True

    await status_msg.edit_text(
        queued_text + task_reference,
        reply_markup=image_session_kb(
            gen.id,
            prompt=prompt_for_menu,
            allow_publish=publish_actions_allowed,
            allow_copy_prompt=prompt_actions_allowed,
        ),
    )
    return True


# ── Model select ──────────────────────────────────────────────────────────────

_NANA_BANANO_MODEL_LABELS = {
    ImageModel.NANO_BANANA_PRO.value: "Nano Banana Pro",
    ImageModel.NANO_BANANA_2.value: "Nano Banana 2",
    ImageModel.NANO_BANANA_21.value: "Nano Banana 2.1",
    ImageModel.NANO_BANANA_PRO_VIP.value: "Нана Банано Про ВИП",
}


def _nana_banano_ref_count(data: dict) -> int:
    return _state_reference_count(data)


def _image_model_key(model_key: str | ImageModel) -> str:
    return model_key.value if isinstance(model_key, ImageModel) else str(model_key)


def _nana_banano_text(model_key: str, refs_count: int, quality: str | None = None) -> str:
    model_label = _NANA_BANANO_MODEL_LABELS.get(model_key, model_key)
    max_refs = int(IMAGE_CAPS.get(model_key, {}).get("max_refs", 0) or 0)
    refs_label = f"{refs_count}/{max_refs}" if max_refs else str(refs_count)
    quality_line = (
        f"💎 Качество: <b>{_quality_label(model_key, quality or _default_image_quality(model_key))}</b>\n"
        if IMAGE_CAPS.get(model_key, {}).get("has_quality") else ""
    )
    return (
        "🍌 <b>nana banano</b>\n\n"
        f"Модель: <b>{model_label}</b>\n"
        f"Референсы: <b>{refs_label}</b>\n"
        f"{quality_line}\n"
        "👇 <b>Как запустить</b>\n"
        "1️⃣ <b>Отправь фото-референс</b> сюда же.\n"
        "2️⃣ <b>Затем отправь промпт текстом</b> — сразу запущу генерацию."
    )


async def _show_nana_banano_flow(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    model_key: str = NANA_BANANO_DEFAULT_MODEL,
    *,
    preserve_refs: bool = True,
) -> bool:
    model_key = _image_model_key(model_key)
    allowed_models = set(NANA_BANANO_MODEL_CHOICES)
    if model_key not in allowed_models:
        await call.answer("Модель недоступна", show_alert=True)
        return False

    default_quality = _default_image_quality(model_key)
    model_cost = await repo.resolve_image_model_cost(
        session,
        model_key,
        quality=default_quality,
    )
    if not model_cost:
        await call.answer("Модель недоступна", show_alert=True)
        return False

    if (
        db_user.credits < model_cost.credits
        and not await repo.has_unlimited_image_model(session, db_user.id, model_key)
    ):
        await call.answer(
            f"Недостаточно 💋! Нужно {model_cost.credits}, у тебя {db_user.credits}.",
            show_alert=True,
        )
        return False

    data = await state.get_data()
    refs_count = 0
    if preserve_refs:
        refs_count = await _accept_model_reference_candidate(call, data, model_key)
        if refs_count is None:
            return False
    mode = "image" if refs_count else "text"

    updates = dict(
        nana_banano_flow=True,
        image_session_id=None,
        model_key=model_key,
        image_model=model_key,
        mode=mode,
        image_mode=mode,
        credits=model_cost.credits,
        aspect_ratio=None,
        image_aspect_ratio=None,
        count=1,
        image_count=1,
        quality=default_quality,
        image_quality=default_quality,
        remix_mode=False,
        remix_parent_generation_id=None,
        source_feed_gen_id=None,
    )
    if not preserve_refs:
        updates.update(
            image_file_id=None,
            ref_file_ids=[],
            carryover_ref_file_ids=[],
            carryover_image_file_id=None,
            reference_urls=[],
            carryover_reference_urls=[],
            reference_url=None,
            carryover_reference_url=None,
            remix_reference_url=None,
        )
    await state.update_data(**updates)
    await state.set_state(ImageGenFSM.prompt_input)
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _nana_banano_text(model_key, refs_count, default_quality),
        reply_markup=image_nana_banano_kb(model_key, refs_count, quality=default_quality),
    )
    return True


async def _open_image_model_select(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    await state.set_state(ImageGenFSM.model_select)
    screen = await render_screen(screen="image_advanced", session=session, db_user=db_user)
    await safe_edit_message(call.message, screen.text, reply_markup=screen.reply_markup)  # type: ignore[arg-type]


async def _start_image_model_flow(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    model_key: str,
    forced_mode: str | None = None,
) -> None:
    default_quality = _default_image_quality(model_key)

    model_cost = await repo.resolve_image_model_cost(
        session,
        model_key,
        quality=default_quality,
    )
    if not model_cost:
        await call.answer("Модель недоступна", show_alert=True)
        return

    if (
        db_user.credits < model_cost.credits
        and not await repo.has_unlimited_image_model(session, db_user.id, model_key)
    ):
        await call.answer(
            f"Недостаточно 💋! Нужно {model_cost.credits}, у тебя {db_user.credits}.",
            show_alert=True,
        )
        return

    from bot.handlers.image_wizard_v2 import open_model_composer_for_selection

    await open_model_composer_for_selection(
        call,
        state,
        session,
        model_key,
        forced_mode=forced_mode,
    )


@router.callback_query(F.data == "menu:image")
async def cb_image_menu(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    image_session = await repo.get_active_image_session(session, db_user.id)
    if image_session:
        model_cost = await repo.resolve_image_model_cost(
            session,
            image_session.model,
            quality=image_session.quality,
        )
        await _sync_state_with_image_session(state, image_session)
        await state.update_data(credits=model_cost.credits if model_cost else 1)
        screen = await render_screen(
            screen="image_active",
            session=session,
            db_user=db_user,
            extra={"image_session": image_session},
        )
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            screen.text,
            reply_markup=screen.reply_markup,
        )
        await safe_answer_callback(call)
        return

    screen = await render_screen(screen="image_entry", session=session, db_user=db_user)
    await state.clear()
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        screen.text,
        reply_markup=screen.reply_markup,
    )
    await safe_answer_callback(call)


@router.callback_query(F.data == "img_menu:advanced")
async def cb_image_advanced_menu(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    await _open_image_model_select(call, session, state, db_user)
    await safe_answer_callback(call)


@router.callback_query(F.data.startswith("img_scn:"))
async def cb_image_scenario(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    scenario_key = call.data.split(":")[-1]  # type: ignore[union-attr]
    scenario = IMAGE_SCENARIOS.get(scenario_key)
    if not scenario:
        await call.answer("Сценарий недоступен", show_alert=True)
        return
    if scenario_key == "fast":
        if await _show_nana_banano_flow(
            call=call,
            session=session,
            state=state,
            db_user=db_user,
            model_key=scenario["model"],
            preserve_refs=False,
        ):
            await safe_answer_callback(call)
        return
    await _start_image_model_flow(
        call=call,
        session=session,
        state=state,
        db_user=db_user,
        model_key=scenario["model"],
        forced_mode=scenario["mode"],
    )


@router.callback_query(ImageGenFSM.prompt_input, F.data.startswith("img_nb:model:"))
async def cb_nana_banano_model(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    model_key = call.data.split(":", 2)[2]  # type: ignore[union-attr]
    if await _show_nana_banano_flow(call, state, session, db_user, model_key):
        await call.answer(f"Модель: {_NANA_BANANO_MODEL_LABELS.get(model_key, model_key)}")


@router.callback_query(ImageGenFSM.prompt_input, F.data.startswith("img_nb:quality:"))
async def cb_nana_banano_quality(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    """Update the fast-flow resolution before its paid generation is submitted."""
    data = await state.get_data()
    model_key = _image_model_key(data.get("model_key") or "")
    requested = (call.data or "").removeprefix("img_nb:quality:")  # type: ignore[union-attr]
    requested_model, _, quality = requested.rpartition(":")
    allowed = {value for value, _ in _quality_options(model_key)}
    if (
        not data.get("nana_banano_flow")
        or model_key not in NANA_BANANO_MODEL_CHOICES
        or requested_model != model_key
        or quality not in allowed
    ):
        await call.answer("Это качество недоступно для выбранной модели", show_alert=True)
        return

    normalized = _normalize_session_quality(model_key, data.get("aspect_ratio"), quality)
    # The general price resolver falls back to the base model: here that
    # would silently allow 4K even after an admin disabled the 4K tariff.
    # Nano Banana 2.1's 1K is deliberately billed by its base price row.
    exact_price_key = (
        model_key if model_key == ImageModel.NANO_BANANA_21.value and normalized == "1K"
        else pricing_variant_key(model_key, quality=normalized)
    )
    model_cost = await repo.get_model_cost(session, exact_price_key)
    if not model_cost or not model_cost.is_active:
        await call.answer("Тариф этого качества недоступен", show_alert=True)
        return

    await state.update_data(
        quality=normalized, image_quality=normalized, credits=model_cost.credits,
    )
    refs_count = _nana_banano_ref_count(data)
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _nana_banano_text(model_key, refs_count, normalized),
        reply_markup=image_nana_banano_kb(model_key, refs_count, quality=normalized),
    )
    await call.answer(f"Качество: {normalized} · {model_cost.credits:g} 💋")


@router.callback_query(ImageGenFSM.prompt_input, F.data == "img_nb:refs")
async def cb_nana_banano_refs_hint(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    model_key = _image_model_key(data.get("model_key") or NANA_BANANO_DEFAULT_MODEL)
    refs_count = _nana_banano_ref_count(data)
    max_refs = int(IMAGE_CAPS.get(model_key, {}).get("max_refs", 0) or 0)
    refs_label = f"{refs_count}/{max_refs}" if max_refs else str(refs_count)
    await call.answer(
        f"Отправь фото сюда сообщением до промпта. Сейчас: {refs_label}.",
        show_alert=True,
    )


@router.callback_query(ImageGenFSM.model_select, F.data.startswith("img_dyn:mode:"))
async def cb_image_dynamic_mode(call: CallbackQuery, state: FSMContext) -> None:
    model_key = call.data.split(":", 2)[2]
    # Opening a mode picker consumes no references and changes no selection.
    await safe_edit_message(
        call.message,
        "🔀 <b>Выбери режим модели</b>",
        reply_markup=image_mode_kb(model_key),
    )
    await state.set_state(ImageGenFSM.mode_select)
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.model_select, F.data.startswith("img_dyn:ratio:"))
async def cb_image_dynamic_ratio(call: CallbackQuery, state: FSMContext) -> None:
    model_key = call.data.split(":", 2)[2]
    if await _accept_model_reference_transition(call, state, model_key) is None:
        return
    await state.update_data(image_session_id=None, model_key=model_key, image_model=model_key)
    await safe_edit_message(
        call.message,
        "📐 <b>Выбери формат</b>",
        reply_markup=image_aspect_ratio_kb(model_key),
    )
    await state.set_state(ImageGenFSM.aspect_ratio_select)
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.model_select, F.data.startswith("img_dyn:quality:"))
async def cb_image_dynamic_quality(call: CallbackQuery, state: FSMContext) -> None:
    model_key = call.data.split(":", 2)[2]
    if await _accept_model_reference_transition(call, state, model_key) is None:
        return
    await state.update_data(image_session_id=None, model_key=model_key, image_model=model_key)
    await safe_edit_message(
        call.message,
        "💎 <b>Выбери качество</b>",
        reply_markup=image_quality_kb(model_key),
    )
    await state.set_state(ImageGenFSM.count_select)
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.model_select, F.data.startswith("img_dyn:count:"))
async def cb_image_dynamic_count(call: CallbackQuery, state: FSMContext) -> None:
    model_key = call.data.split(":", 2)[2]
    if await _accept_model_reference_transition(call, state, model_key) is None:
        return
    await state.update_data(image_session_id=None, model_key=model_key, image_model=model_key)
    await safe_edit_message(
        call.message,
        "🔢 <b>Выбери количество</b>",
        reply_markup=image_count_kb(model_key),
    )
    await state.set_state(ImageGenFSM.count_select)
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.model_select, F.data.startswith("img_dyn:enhance:"))
async def cb_image_dynamic_enhance(call: CallbackQuery, state: FSMContext) -> None:
    model_key = call.data.split(":", 2)[2]
    if await _accept_model_reference_transition(call, state, model_key) is None:
        return
    data = await state.get_data()
    mode = data.get("image_mode") or data.get("mode")
    current = bool(data.get("image_prompt_enhance"))
    await state.update_data(
        image_session_id=None,
        model_key=model_key,
        image_model=model_key,
        image_prompt_enhance=not current,
    )
    await safe_edit_message(
        call.message,
        "✨ <b>Улучшение промпта</b>\n\n"
        f"Статус: <b>{'включено' if not current else 'выключено'}</b>\n\n"
        "Выбери параметры или нажми «Продолжить».",
        reply_markup=image_dynamic_settings_kb(model_key, mode),
    )
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.model_select, F.data.startswith("img_dyn:reference:"))
async def cb_image_dynamic_reference(call: CallbackQuery, state: FSMContext) -> None:
    model_key = call.data.split(":", 2)[2]
    if await _accept_model_reference_transition(call, state, model_key) is None:
        return
    await state.update_data(image_session_id=None, model_key=model_key, image_model=model_key)
    await safe_edit_message(
        call.message,
        "🖼 <b>Загрузи фото-референс</b>\n\n"
        "Отправь фото, которое будет использоваться как основа для генерации.",
        reply_markup=back_to_menu_kb(),
    )
    await state.set_state(ImageGenFSM.image_upload)
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.model_select, F.data.startswith("img_dyn:continue:"))
async def cb_image_dynamic_continue(call: CallbackQuery, state: FSMContext) -> None:
    model_key = call.data.split(":", 2)[2]
    if await _accept_model_reference_transition(call, state, model_key) is None:
        return
    data = await state.get_data()
    caps = IMAGE_CAPS.get(model_key, {})
    modes = caps.get("modes", ["text"])
    mode = data.get("image_mode") or data.get("mode") or data.get("carryover_mode") or ("text" if "text" in modes else modes[0])

    await state.update_data(
        image_session_id=None,
        model_key=model_key,
        image_model=model_key,
        mode=mode,
        image_mode=mode,
    )

    if mode == "image":
        if _state_has_reference(data):
            await safe_edit_message(
                call.message,
                "✍️ <b>Напиши промпт для изображения</b>\n\n"
                "Референс уже сохранён из предыдущего результата.",
                reply_markup=back_to_menu_kb(),
            )
            await state.set_state(ImageGenFSM.prompt_input)
        else:
            await safe_edit_message(
                call.message,
                "🖼 <b>Загрузи фото-референс</b>\n\n"
                "После фото отправь текст, что нужно изменить или какой стиль сделать.",
                reply_markup=back_to_menu_kb(),
            )
            await state.set_state(ImageGenFSM.image_upload)
    else:
        await safe_edit_message(
            call.message,
            "✍️ <b>Напиши промпт для изображения</b>\n\n"
            "Опиши, что нужно создать. Можно обычным языком.",
            reply_markup=back_to_menu_kb(),
        )
        await state.set_state(ImageGenFSM.prompt_input)

    await safe_answer_callback(call)


@router.callback_query(F.data.startswith("img_model:"))
async def cb_image_model(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    model_key = call.data.removeprefix("img_model:")
    current_state = await state.get_state()
    data = await state.get_data()

    if current_state == ImageGenFSM.photo_to_prompt_model.state:
        model_cost = await repo.get_model_cost(session, model_key)
        display_name = model_cost.display_name if model_cost else model_key

        await state.set_state(ImageGenFSM.photo_to_prompt)
        await state.update_data(p2p_model_key=model_key, p2p_model_name=display_name)

        data = await state.get_data()
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            _p2p_prompt_text(ref_file_id=data.get("p2p_ref_file_id"), model_name=display_name),
            reply_markup=_p2p_result_kb(
                ref_file_id=data.get("p2p_ref_file_id"),
                model_key=model_key,
                model_name=display_name,
            ),
        )
        await call.answer(f"Модель: {display_name}")
        return

    if data.get("repeat_model_select"):
        image_session, _ = await _resolve_image_session(session, db_user, state)
        if not image_session:
            await safe_answer_callback(call, "Активная серия не найдена", show_alert=True)
            return

        caps = IMAGE_CAPS.get(model_key, {})
        modes = list(caps.get("modes") or ["text"])
        candidate = {
            "ref_file_ids": _active_reference_file_ids(image_session, data),
            "reference_urls": _stored_reference_urls(image_session),
        }
        if await _accept_model_reference_candidate(call, candidate, model_key) is None:
            return
        has_references = bool(
            _active_reference_file_ids(image_session, data)
            or _stored_reference_urls(image_session)
            or image_session.last_result_url
        )
        if has_references and "image" in modes:
            next_mode = "image"
        elif image_session.mode in modes:
            next_mode = image_session.mode
        elif "text" in modes:
            next_mode = "text"
        else:
            next_mode = str(modes[0])

        next_ratio = image_session.aspect_ratio
        allowed_ratios = _ratio_options_for_mode(model_key, next_mode)
        if allowed_ratios:
            if next_ratio not in allowed_ratios:
                next_ratio = "9:16" if "9:16" in allowed_ratios else allowed_ratios[0]
        else:
            next_ratio = None

        next_quality = _normalize_session_quality(
            model_key,
            next_ratio,
            image_session.quality or _default_image_quality(model_key),
        )
        next_count = _normalize_image_count(model_key, image_session.count)

        image_session.model = model_key
        image_session.mode = next_mode
        image_session.aspect_ratio = next_ratio
        image_session.quality = next_quality
        image_session.count = next_count
        await session.commit()
        await _sync_state_with_image_session(state, image_session)

        prompt = str(data.get("pending_image_prompt") or getattr(image_session, "last_prompt", "") or "")
        await state.update_data(
            repeat_model_select=False,
            pending_action_type=ImageGenerationAction.repeat.value,
            repeat_aspect_ratio=next_ratio,
            quality=next_quality,
            image_quality=next_quality,
            count=next_count,
            image_count=next_count,
        )
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            _repeat_setup_text(
                image_session,
                prompt,
                {
                    **data,
                    "pending_image_prompt": prompt,
                    "pending_action_type": ImageGenerationAction.repeat.value,
                    "repeat_aspect_ratio": next_ratio,
                    "quality": next_quality,
                    "image_quality": next_quality,
                    "count": next_count,
                    "image_count": next_count,
                },
            ),
            reply_markup=_repeat_setup_kb(image_session),
        )
        await safe_answer_callback(call, f"Модель: {get_image_model_label(model_key)}")
        return

    from bot.handlers.image_wizard_v2 import open_model_composer_for_selection

    await open_model_composer_for_selection(call, state, session, model_key)
    return


@router.callback_query(ImageGenFSM.mode_select, F.data.startswith("img_mode:"))
async def cb_image_mode(call: CallbackQuery, state: FSMContext) -> None:
    _, mode, model_key = call.data.split(":", 2)
    if mode not in IMAGE_CAPS.get(model_key, {}).get("modes", ["text"]):
        await call.answer("Этот режим недоступен для модели", show_alert=True)
        return
    if await _accept_model_reference_transition(call, state, model_key, intended_mode=mode) is None:
        return

    await state.update_data(
        image_session_id=None,
        model_key=model_key,
        image_model=model_key,
        mode=mode,
        image_mode=mode,
    )

    model_title = get_image_model_label(model_key)
    mode_label = "Референс → изображение" if mode == "image" else "Текст → изображение"

    text = (
        f"🎛 <b>{model_title}</b>\n\n"
        f"Режим: <b>{mode_label}</b>\n\n"
        "Теперь доступны только подходящие настройки для этого режима."
    )

    await call.message.edit_text(
        text,
        reply_markup=image_dynamic_settings_kb(model_key, mode),
    )
    await state.set_state(ImageGenFSM.model_select)
    await call.answer()


@router.callback_query(ImageGenFSM.aspect_ratio_select, F.data.startswith("img_ratio:"))
async def cb_image_ratio(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    ratio = call.data.removeprefix("img_ratio:")  # type: ignore[union-attr]
    await state.update_data(aspect_ratio=ratio)
    data = await state.get_data()
    model_key = data["model_key"]
    caps = IMAGE_CAPS.get(model_key, {})
    model_cost = await repo.get_model_cost(session, model_key)
    display_name = model_cost.display_name if model_cost else model_key

    if caps.get("has_quality"):
        await state.set_state(ImageGenFSM.count_select)
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            f"✅ <b>{display_name}</b> · {ratio}\n\n💎 <b>Выбери детализацию</b>\n"
            "Доступные варианты качества для выбранной модели.",
            reply_markup=image_quality_kb(model_key),
        )
    elif len(caps.get("counts", [1])) > 1:
        await state.set_state(ImageGenFSM.count_select)
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            f"✅ <b>{display_name}</b> · {ratio}\n\n🔢 <b>Сколько вариантов создать?</b>",
            reply_markup=image_count_kb(model_key),
        )
    else:
        image_session = await _ensure_active_image_session_from_state(session=session, state=state, db_user=db_user,
            source=call, bot=getattr(call, "bot", None),
        )
        if image_session is None:
            return
        await _show_active_image_session_callback(call, state, session, db_user, image_session)
    await call.answer(ratio)


@router.callback_query(ImageGenFSM.aspect_ratio_select, F.data.startswith("img_back:mode:"))
async def cb_image_back_to_mode(call: CallbackQuery, state: FSMContext) -> None:
    model_key = call.data.split(":")[-1]  # type: ignore[union-attr]
    data = await state.get_data()
    mode = data.get("mode", "text")
    caps = IMAGE_CAPS.get(model_key, {})
    if mode == "image":
        await state.set_state(ImageGenFSM.image_upload)
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            "🖼️ Загрузи референс-изображение:",
            reply_markup=reference_upload_kb("menu:image", allow_skip="text" in caps.get("modes", [])),
        )
    else:
        await state.set_state(ImageGenFSM.mode_select)
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            "Выбери режим:",
            reply_markup=image_mode_kb(model_key),
        )
    await call.answer()


# ── Quality / Count ───────────────────────────────────────────────────────────

@router.callback_query(ImageGenFSM.count_select, F.data.startswith("img_quality:"))
async def cb_image_quality(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    quality = call.data.split(":")[1]  # type: ignore[union-attr]
    await state.update_data(quality=quality)
    data = await state.get_data()
    model_key = data["model_key"]
    ratio = data.get("aspect_ratio")
    normalized_quality = _normalize_session_quality(model_key, ratio, quality)
    model_cost = await repo.resolve_image_model_cost(session, model_key, quality=normalized_quality)
    display_name = model_cost.display_name if model_cost else model_key
    q_label = _quality_label(model_key, normalized_quality)
    await state.update_data(credits=model_cost.credits if model_cost else data.get("credits"))
    if normalized_quality != quality:
        await state.update_data(quality=normalized_quality, image_quality=normalized_quality)
    summary = " · ".join(part for part in (display_name, ratio, q_label) if part)

    if len(IMAGE_CAPS.get(model_key, {}).get("counts", [1])) > 1:
        await state.set_state(ImageGenFSM.count_select)
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            f"✅ <b>{summary}</b>\n\n🔢 Количество изображений:",
            reply_markup=image_count_kb(model_key),
        )
    else:
        image_session = await _ensure_active_image_session_from_state(session=session, state=state, db_user=db_user,
            source=call, bot=getattr(call, "bot", None),
        )
        if image_session is None:
            return
        await _show_active_image_session_callback(call, state, session, db_user, image_session)
    if normalized_quality != quality:
        await call.answer("Для формата 1:1 доступно только 2K")
        return
    await call.answer(q_label)


@router.callback_query(ImageGenFSM.count_select, F.data.startswith("img_count:"))
async def cb_image_count(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    count = int(call.data.split(":")[1])  # type: ignore[union-attr]
    await state.update_data(count=count)

    image_session = await _ensure_active_image_session_from_state(session=session, state=state, db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    await _show_active_image_session_callback(call, state, session, db_user, image_session)
    await call.answer(f"{count} шт")


@router.callback_query(ImageGenFSM.count_select, F.data == "img_back:ratio")
async def cb_count_back(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    data = await state.get_data()
    model_key = data["model_key"]
    model_cost = await repo.get_model_cost(session, model_key)
    display_name = model_cost.display_name if model_cost else model_key
    mode = data.get("mode", "text")
    if _should_select_aspect_ratio(model_key, mode):
        await state.set_state(ImageGenFSM.aspect_ratio_select)
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            f"✅ <b>{display_name}</b>\n\n📐 Соотношение сторон:",
            reply_markup=image_aspect_ratio_kb(model_key),
        )
    else:
        caps = IMAGE_CAPS.get(model_key, {})
        if mode == "image":
            await state.set_state(ImageGenFSM.image_upload)
            await safe_edit_message(
                call.message,  # type: ignore[arg-type]
                "🖼️ Загрузи референс-изображение:",
                reply_markup=reference_upload_kb("menu:image", allow_skip="text" in caps.get("modes", [])),
            )
        else:
            await state.set_state(ImageGenFSM.mode_select)
            await safe_edit_message(
                call.message,  # type: ignore[arg-type]
                f"✅ <b>{display_name}</b>\n\nВыбери режим:",
                reply_markup=image_mode_kb(model_key),
            )
    await call.answer()


# ── Image upload (img2img референс) ───────────────────────────────────────────

@router.message(ImageGenFSM.image_upload, F.photo)
async def handle_reference_upload(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    best = sorted(message.photo, key=lambda p: p.file_size or 0, reverse=True)  # type: ignore[union-attr]
    file_id = best[0].file_id
    data = await state.get_data()
    model_key = data["model_key"]

    # Collect into multi-ref list
    existing = _state_reference_file_ids(data)
    caps = IMAGE_CAPS.get(model_key, {})
    max_refs: int = caps.get("max_refs", 1)

    if file_id not in existing:
        existing.append(file_id)
    reference_count = await _accept_reference_candidate(
        message, bot, {**data, "image_file_id": existing[0], "ref_file_ids": existing}, max_refs,
    )
    if reference_count is None:
        return
    await state.update_data(image_session_id=None, image_file_id=existing[0], ref_file_ids=existing)
    if (message.caption or "").strip():
        await state.update_data(mode="image", image_mode="image")
        await handle_prompt(message, state, session, db_user, bot)
        return

    model_cost = await repo.get_model_cost(session, model_key)
    display_name = model_cost.display_name if model_cost else model_key

    # If model supports multiple refs and we haven't hit the max, ask for more
    if max_refs > 1:
        can_add_more = reference_count < max_refs
        await message.answer(
            f"✅ Фото {reference_count}/{max_refs} загружено!"
            + (f"\nМожно добавить ещё (до {max_refs} фото)" if can_add_more else "\nДостигнут максимум."),
            reply_markup=multi_ref_kb(reference_count, max_refs),
        )
        return

    # Single-ref flow (unchanged)
    await state.update_data(image_file_id=file_id)
    await _after_ref_upload(message, state, session, db_user, model_key, display_name, caps)


async def _after_ref_upload(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    model_key: str,
    display_name: str,
    caps: dict,
) -> None:
    data = await state.get_data()
    if _should_select_aspect_ratio(model_key, data.get("mode", "image")) and not data.get("aspect_ratio"):
        await state.set_state(ImageGenFSM.aspect_ratio_select)
        await message.answer(
            f"✅ Референс загружен!\n\n📐 <b>Выбери формат кадра</b> · {display_name}\n"
            "Квадрат, вертикаль или горизонталь.",
            reply_markup=image_aspect_ratio_kb(model_key),
        )
    elif caps.get("has_quality"):
        await state.set_state(ImageGenFSM.count_select)
        await message.answer(
            f"✅ Референс загружен!\n\n💎 <b>Выбери детализацию</b> · {display_name}\n"
            "Доступные варианты качества для выбранной модели.",
            reply_markup=image_quality_kb(model_key),
        )
    elif len(caps.get("counts", [1])) > 1:
        await state.set_state(ImageGenFSM.count_select)
        await message.answer(
            f"✅ Референс загружен!\n\n🔢 <b>Сколько вариантов создать?</b> · {display_name}",
            reply_markup=image_count_kb(model_key),
        )
    else:
        image_session = await _ensure_active_image_session_from_state(session=session, state=state, db_user=db_user,
            source=message, bot=getattr(message, "bot", None),
        )
        if image_session is None:
            return
        await _show_active_image_session_message(message, state, session, db_user, image_session)


@router.callback_query(ImageGenFSM.image_upload, F.data == "ref:add_more")
async def cb_ref_add_more(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("Отправь следующее фото 📸")


@router.callback_query(ImageGenFSM.image_upload, F.data == "ref:done_multi")
async def cb_ref_done_multi(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    data = await state.get_data()
    model_key = data["model_key"]
    model_cost = await repo.get_model_cost(session, model_key)
    display_name = model_cost.display_name if model_cost else model_key
    caps = IMAGE_CAPS.get(model_key, {})
    await call.answer()
    await _after_ref_upload(call.message, state, session, db_user, model_key, display_name, caps)  # type: ignore[arg-type]


@router.callback_query(ImageGenFSM.image_upload, F.data == "ref:skip")
async def cb_image_reference_skip(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    data = await state.get_data()
    model_key = data["model_key"]
    caps = IMAGE_CAPS.get(model_key, {})
    modes = caps.get("modes", ["text"])
    if "text" not in modes:
        await call.answer("Для этой модели референс обязателен", show_alert=True)
        return

    await state.update_data(
        mode="text", image_mode="text", image_file_id=None, ref_file_ids=[],
        carryover_ref_file_ids=[], carryover_image_file_id=None,
        reference_urls=[], reference_url=None, carryover_reference_urls=[],
        carryover_reference_url=None, remix_reference_url=None,
    )
    from bot.handlers.image_wizard_v2 import open_model_composer_for_selection

    await open_model_composer_for_selection(
        call,
        state,
        session,
        model_key,
        forced_mode="text",
    )
    await call.answer()


# ── First prompt starts a session ─────────────────────────────────────────────

@router.message(ImageGenFSM.prompt_input, F.photo)
async def handle_prompt_reference_upload(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    best = sorted(message.photo, key=lambda p: p.file_size or 0, reverse=True)  # type: ignore[union-attr]
    file_id = best[0].file_id
    data = await state.get_data()
    model_key = _image_model_key(data.get("model_key") or NANA_BANANO_DEFAULT_MODEL)

    if not _supports_img2img(model_key):
        await message.answer(
            "Эта модель не принимает фото-референсы. Выбери модель с поддержкой референсов или отправь текстовый промпт.",
            reply_markup=image_nana_banano_kb(
                model_key, _nana_banano_ref_count(data), quality=data.get("quality"),
            )
            if data.get("nana_banano_flow")
            else back_to_menu_kb(),
        )
        return

    caps = IMAGE_CAPS.get(model_key, {})
    max_refs = int(caps.get("max_refs", 1) or 1)
    existing = _state_reference_file_ids(data)

    if file_id not in existing:
        existing.append(file_id)
    reference_count = await _accept_reference_candidate(
        message, bot, {**data, "image_file_id": existing[0], "ref_file_ids": existing}, max_refs,
    )
    if reference_count is None:
        return

    await state.update_data(
        image_session_id=None,
        image_file_id=existing[0],
        ref_file_ids=existing,
        mode="image",
        image_mode="image",
    )
    if (message.caption or "").strip():
        await handle_prompt(message, state, session, db_user, bot)
        return

    reply_markup = (
        image_nana_banano_kb(model_key, reference_count, quality=data.get("quality"))
        if data.get("nana_banano_flow")
        else back_to_menu_kb()
    )
    await message.answer(
        f"✅ Референс {reference_count}/{max_refs} добавлен.\n\n"
        "👇 <b>Следующий шаг</b>\n"
        "<b>Отправь промпт текстом.</b> Можно сначала добавить ещё фото.",
        reply_markup=reply_markup,
    )


@router.message(ImageGenFSM.prompt_input, F.text)
async def handle_prompt(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    prompt = ((message.text or message.caption or "")).strip()
    image_session = await _ensure_active_image_session_from_state(session=session, state=state, db_user=db_user,
        source=message, bot=bot,
    )
    if image_session is None:
        return

    try:
        reference_url = await _session_reference_url(bot, image_session, prefer_last_result=False, state=state)
    except ImageReferenceUnavailable as exc:
        await message.answer(str(exc))
        return
    data = await state.get_data()
    current_mode = data.get("image_mode") or data.get("mode") or getattr(image_session, "mode", None)
    current_mode = await _promote_reference_mode_if_needed(
        session=session,
        state=state,
        image_session=image_session,
        data=data,
        current_mode=current_mode,
        reference_url=reference_url,
    )

    if current_mode != "image" or not _supports_img2img(image_session.model):
        reference_url = None

    await _remember_direct_user_prompt(
        session=session, db_user=db_user, image_session=image_session, prompt=prompt, data=data,
    )

    if current_mode == "image" and not reference_url:
        await message.answer(
            "🖼 Для выбранной модели нужен фото-референс.\n\n"
            "Отправь фото, а потом напиши, что нужно изменить.",
            reply_markup=back_to_menu_kb(),
        )
        await state.set_state(ImageGenFSM.image_upload)
        return

    model_cost = await repo.resolve_image_model_cost(
        session,
        image_session.model,
        quality=image_session.quality,
    )
    credits = model_cost.credits if model_cost else 1
    await state.update_data(
        pending_image_prompt=prompt,
        pending_reference_url=reference_url,
        pending_parent_generation_id=None,
        pending_source_feed_gen_id=None,
        pending_action_type=ImageGenerationAction.initial.value,
        credits=credits,
    )
    await state.set_state(ImageGenFSM.review)
    await message.answer(
        _image_review_text(
            image_session=image_session,
            prompt=prompt,
            credits=credits,
            has_reference=bool(reference_url),
        ),
        reply_markup=_image_review_kb(image_session),
    )


async def _show_image_review(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    data = await state.get_data()
    image_session = await _ensure_active_image_session_from_state(
        session=session,
        state=state,
        db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    model_cost = await repo.resolve_image_model_cost(
        session,
        image_session.model,
        quality=image_session.quality,
    )
    credits = model_cost.credits if model_cost else float(data.get("credits") or 1)
    await state.update_data(
        aspect_ratio=image_session.aspect_ratio,
        image_aspect_ratio=image_session.aspect_ratio,
        quality=image_session.quality,
        image_quality=image_session.quality,
        count=image_session.count,
        image_count=image_session.count,
        credits=credits,
    )
    await safe_edit_message(
        call.message,
        _image_review_text(
            image_session=image_session,
            prompt=str(data.get("pending_image_prompt") or ""),
            credits=credits,
            has_reference=bool(data.get("pending_reference_url")),
        ),
        reply_markup=_image_review_kb(image_session),
    )
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.review, F.data == "img_review:settings")
async def cb_image_review_settings(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    await _show_image_review(call, state, session, db_user)


@router.callback_query(ImageGenFSM.review, F.data == "img_review:ratio")
async def cb_image_review_ratio(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    image_session = await _ensure_active_image_session_from_state(
        session=session,
        state=state,
        db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    ratios = _ratio_options_for_mode(image_session.model, image_session.mode)
    await safe_edit_message(
        call.message,
        "📐 <b>Выбери формат первой генерации</b>",
        reply_markup=_image_review_choice_kb(
            values=[(ratio, ratio) for ratio in ratios],
            selected=str(image_session.aspect_ratio or ""),
            callback_prefix="img_review:ratio:set",
        ),
    )
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.review, F.data.startswith("img_review:ratio:set:"))
async def cb_image_review_ratio_set(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    image_session = await _ensure_active_image_session_from_state(
        session=session,
        state=state,
        db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    ratio = (call.data or "").removeprefix("img_review:ratio:set:")
    if ratio not in _ratio_options_for_mode(image_session.model, image_session.mode):
        await call.answer("Этот формат недоступен для модели", show_alert=True)
        return
    image_session.aspect_ratio = ratio
    image_session.quality = _normalize_session_quality(image_session.model, ratio, image_session.quality)
    await session.commit()
    await _show_image_review(call, state, session, db_user)


@router.callback_query(ImageGenFSM.review, F.data == "img_review:quality")
async def cb_image_review_quality(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    image_session = await _ensure_active_image_session_from_state(
        session=session,
        state=state,
        db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    await safe_edit_message(
        call.message,
        "💎 <b>Выбери качество первой генерации</b>",
        reply_markup=_image_review_choice_kb(
            values=[(value, label) for value, label in _quality_options(image_session.model)],
            selected=str(image_session.quality or ""),
            callback_prefix="img_review:quality:set",
        ),
    )
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.review, F.data.startswith("img_review:quality:set:"))
async def cb_image_review_quality_set(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    image_session = await _ensure_active_image_session_from_state(
        session=session,
        state=state,
        db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    quality = (call.data or "").removeprefix("img_review:quality:set:")
    allowed = {value for value, _label in _quality_options(image_session.model)}
    if quality not in allowed:
        await call.answer("Это качество недоступно для модели", show_alert=True)
        return
    image_session.quality = _normalize_session_quality(
        image_session.model,
        image_session.aspect_ratio,
        quality,
    )
    await session.commit()
    await _show_image_review(call, state, session, db_user)


@router.callback_query(ImageGenFSM.review, F.data == "img_review:count")
async def cb_image_review_count(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    image_session = await _ensure_active_image_session_from_state(
        session=session,
        state=state,
        db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    counts = [int(value) for value in IMAGE_CAPS.get(image_session.model, {}).get("counts", [1])]
    await safe_edit_message(
        call.message,
        "🔢 <b>Выбери количество изображений</b>",
        reply_markup=_image_review_choice_kb(
            values=[(str(count), f"{count} шт") for count in counts],
            selected=str(image_session.count or 1),
            callback_prefix="img_review:count:set",
        ),
    )
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.review, F.data.startswith("img_review:count:set:"))
async def cb_image_review_count_set(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    image_session = await _ensure_active_image_session_from_state(
        session=session,
        state=state,
        db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    raw_count = (call.data or "").removeprefix("img_review:count:set:")
    counts = [int(value) for value in IMAGE_CAPS.get(image_session.model, {}).get("counts", [1])]
    count = int(raw_count) if raw_count.isdigit() else 0
    if count not in counts:
        await call.answer("Это количество недоступно для модели", show_alert=True)
        return
    image_session.count = count
    await session.commit()
    await _show_image_review(call, state, session, db_user)


@router.callback_query(ImageGenFSM.review, F.data == "img_review:back")
async def cb_image_review_back(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(ImageGenFSM.prompt_input)
    await safe_edit_message(
        call.message,
        "📝 <b>Ок, поправь задачу</b>\n\nОтправь новый текст или фото с подписью.",
        reply_markup=back_to_menu_kb(),
    )
    await safe_answer_callback(call)


@router.callback_query(ImageGenFSM.review, F.data == "img_review:launch")
async def cb_image_review_launch(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    data = await state.get_data()
    prompt = str(data.get("pending_image_prompt") or "").strip()
    if not prompt:
        await call.answer("Промпт пустой. Отправь задачу ещё раз.", show_alert=True)
        await state.set_state(ImageGenFSM.prompt_input)
        return

    image_session = await _ensure_active_image_session_from_state(
        session=session,
        state=state,
        db_user=db_user,
        source=call, bot=getattr(call, "bot", None),
    )
    if image_session is None:
        return
    await safe_answer_callback(call)
    await _launch_session_generation(
        source_message=call.message,  # type: ignore[arg-type]
        state=state,
        session=session,
        db_user=db_user,
        image_session=image_session,
        prompt=prompt,
        action_type=ImageGenerationAction.initial,
        reference_url=data.get("pending_reference_url"),
        parent_generation_id=None,
        source_feed_gen_id=data.get("pending_source_feed_gen_id"),
        launching_text=f"⏳ <b>Запускаю генерацию...</b>\n<b>{get_image_model_label(image_session.model)}</b>",
        queued_text="⏳ <b>Задача запущена.</b> Пришлю результат, когда генерация будет готова.",
    )


# ── Active image session ──────────────────────────────────────────────────────

@router.message(ImageGenFSM.session_active, F.text)
async def handle_session_prompt(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    data = await state.get_data()
    image_session, _ = await _resolve_image_session(session, db_user, state)

    if not image_session:
        await message.answer("Серия не найдена. Начни новую генерацию.", reply_markup=main_menu_kb())
        await state.clear()
        return

    prompt = message.text.strip()
    is_remix = bool(data.get("remix_mode"))
    style_edit_kind = data.get("style_edit_kind") if is_remix else None
    prompt_for_generation = _style_edit_prompt(style_edit_kind, prompt)
    parent_id = data.get("remix_parent_generation_id") or image_session.last_generation_id
    source_feed_gen_id = (
        await _source_feed_id_for_generation_or_state(
            session=session,
            db_user=db_user,
            generation_id=parent_id,
            data=data,
        )
        if is_remix
        else None
    )

    reference_url = data.get("remix_reference_url") if is_remix else None
    if not reference_url:
        try:
            reference_url = await _session_reference_url(
                bot,
                image_session,
                prefer_last_result=is_remix and not _state_reference_file_ids(data),
                state=state,
            )
        except ImageReferenceUnavailable as exc:
            await message.answer(str(exc))
            return

    current_mode = data.get("image_mode") or data.get("mode") or getattr(image_session, "mode", None)
    current_mode = await _promote_reference_mode_if_needed(
        session=session,
        state=state,
        image_session=image_session,
        data=data,
        current_mode=current_mode,
        reference_url=reference_url,
    )

    if current_mode != "image" or not _supports_img2img(image_session.model):
        reference_url = None

    await _remember_direct_user_prompt(
        session=session, db_user=db_user, image_session=image_session, prompt=prompt, data=data,
        parent_generation_id=parent_id,
    )

    if current_mode == "image" and not reference_url:
        await message.answer(
            "🖼 Для выбранной модели нужен фото-референс.\n\n"
            "Отправь фото, а потом напиши, что нужно изменить.",
            reply_markup=back_to_menu_kb(),
        )
        await state.set_state(ImageGenFSM.image_upload)
        return

    launched = await _launch_session_generation(
        source_message=message,
        state=state,
        session=session,
        db_user=db_user,
        image_session=image_session,
        prompt=prompt_for_generation,
        feed_change_request=prompt_for_generation if source_feed_gen_id else None,
        action_type=ImageGenerationAction.remix if is_remix else ImageGenerationAction.initial,
        reference_url=reference_url,
        parent_generation_id=parent_id,
        source_feed_gen_id=source_feed_gen_id,
        launching_text=f"⏳ <b>Генерирую в активной серии...</b>\n<b>{get_image_model_label(image_session.model)}</b>",
        queued_text="⏳ <b>Задача запущена.</b> Результат придёт сюда автоматически.",
    )
    if launched and style_edit_kind:
        await state.update_data(style_edit_kind=None)


@router.message(ImageGenFSM.session_active, F.photo)
async def handle_session_photo(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    image_session, _ = await _resolve_image_session(session, db_user, state)

    if not image_session:
        await message.answer("Серия не найдена. Начни новую генерацию.", reply_markup=main_menu_kb())
        await state.clear()
        return

    if not _supports_img2img(image_session.model):
        await message.answer(
            "Эта модель не принимает фото-референсы. Выбери модель с поддержкой референсов.",
            reply_markup=main_menu_kb(),
        )
        return

    best = sorted(message.photo, key=lambda p: p.file_size or 0, reverse=True)  # type: ignore[union-attr]
    file_id = best[0].file_id
    data = await state.get_data()
    max_refs = int(IMAGE_CAPS.get(image_session.model, {}).get("max_refs", 1) or 1)
    replacing = bool(data.get("remix_mode")) or max_refs == 1
    existing = [] if replacing else _active_reference_file_ids(image_session, data)
    public_refs = [] if replacing else _stored_reference_urls(image_session)
    if file_id not in existing:
        existing.append(file_id)
    reference_file_ids = existing
    reference_count = await _accept_reference_candidate(
        message, getattr(message, "bot", None),
        {"reference_urls": public_refs, "ref_file_ids": reference_file_ids}, max_refs,
    )
    if reference_count is None:
        return

    reference_kwargs = {"reference_urls": public_refs} if public_refs else {}
    await repo.update_image_session_references(
        session, image_session.id, reference_file_ids, mode="image", **reference_kwargs,
    )
    image_session.mode = "image"
    image_session.reference_file_id = reference_file_ids[0] if reference_file_ids else None
    image_session.reference_file_ids = json.dumps(reference_file_ids, ensure_ascii=True) if reference_file_ids else None
    image_session.reference_url = public_refs[0] if public_refs else None
    image_session.reference_urls = json.dumps(public_refs, ensure_ascii=True) if public_refs else None
    await state.update_data(
        image_file_id=reference_file_ids[0] if reference_file_ids else None,
        ref_file_ids=reference_file_ids,
        reference_urls=public_refs,
        reference_url=None,
        carryover_reference_urls=[],
        carryover_reference_url=None,
        remix_reference_url=None,
        image_session_id=image_session.id,
        mode="image",
        image_mode="image",
    )
    label = (
        f"✅ Референс {reference_count}/{max_refs} добавлен для активной серии."
        if not replacing
        else "✅ Новый референс сохранён для активной серии."
    )
    source_feed_gen_id = await _source_feed_id_for_generation_or_state(
        session=session,
        db_user=db_user,
        generation_id=image_session.last_generation_id,
        data=data,
    )
    if source_feed_gen_id != data.get("source_feed_gen_id"):
        await state.update_data(source_feed_gen_id=source_feed_gen_id)

    await message.answer(
        (
            _repeat_setup_text(
                image_session,
                str((await state.get_data()).get("pending_image_prompt") or getattr(image_session, "last_prompt", "") or ""),
                await state.get_data(),
            )
            if data.get("pending_action_type") == ImageGenerationAction.repeat.value
            else f"{label} Теперь напиши, что изменить."
        ),
        reply_markup=(
            _repeat_setup_kb(image_session)
            if data.get("pending_action_type") == ImageGenerationAction.repeat.value
            else image_session_kb(
                image_session.last_generation_id,
                allow_publish=not bool(source_feed_gen_id),
            )
        ),
    )


# ── Session callbacks ─────────────────────────────────────────────────────────

@router.callback_query(F.data == "img_remix")
@router.callback_query(F.data.startswith("img_session:remix:"))
async def cb_image_session_remix(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    gen_id = None
    if call.data and call.data.startswith("img_session:remix:"):
        gen_id_raw = call.data.split(":")[-1]  # type: ignore[union-attr]
        gen_id = int(gen_id_raw) if gen_id_raw.isdigit() and int(gen_id_raw) > 0 else None

    image_session, parent_id = await _resolve_image_session(session, db_user, state, gen_id)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    data = await state.get_data()
    if not _supports_img2img(image_session.model):
        await call.answer("Эта модель не поддерживает ремикс по изображению", show_alert=True)
        return

    source_parent_id = parent_id or image_session.last_generation_id
    parent_gen = None
    remix_reference_url = getattr(image_session, "last_result_url", None) or getattr(image_session, "reference_url", None)
    if source_parent_id:
        parent_gen = await repo.get_generation_by_id(session, source_parent_id)
        if parent_gen and parent_gen.user_id == db_user.id and parent_gen.result_url:
            remix_reference_url = parent_gen.result_url
    source_feed_gen_id = await _source_feed_id_from_parent(
        session=session,
        data=data,
        parent_gen=parent_gen,
        db_user=db_user,
    )

    if not remix_reference_url:
        await call.answer("Не нашёл изображение для ремикса", show_alert=True)
        return

    await state.set_state(ImageGenFSM.session_active)
    await state.update_data(
        image_session_id=image_session.id,
        mode="image",
        image_mode="image",
        image_file_id=None,
        ref_file_ids=[],
        carryover_ref_file_ids=[],
        carryover_image_file_id=None,
        reference_urls=[],
        carryover_reference_urls=[],
        reference_url=None,
        carryover_reference_url=None,
        remix_mode=True,
        remix_parent_generation_id=parent_id or image_session.last_generation_id,
        remix_reference_url=remix_reference_url,
        style_edit_kind=None,
        source_feed_gen_id=source_feed_gen_id,
    )
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "✨ <b>Режим ремикса</b>\n\n"
        "✍️ Напиши, что изменить.\n"
        "Можно также отправить новое фото, чтобы заменить референс.",
        reply_markup=image_session_kb(
            image_session.last_generation_id,
            allow_publish=not bool(source_feed_gen_id),
        ),
    )
    await call.answer()


@router.callback_query(F.data.startswith("img_session:style:"))
async def cb_image_session_style_menu(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    gen_id_raw = call.data.split(":")[-1]  # type: ignore[union-attr]
    gen_id = int(gen_id_raw) if gen_id_raw.isdigit() and int(gen_id_raw) > 0 else None
    if not gen_id:
        await call.answer("Генерация не найдена", show_alert=True)
        return

    image_session, parent_id = await _resolve_image_session(session, db_user, state, gen_id)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return
    if not _supports_img2img(image_session.model):
        await call.answer("Эта модель не поддерживает редактирование по изображению", show_alert=True)
        return

    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "💅 <b>Что поменять в образе?</b>\n\n"
        "Выбери направление, а потом напиши конкретные детали.",
        reply_markup=image_style_edit_kb(parent_id or gen_id),
    )
    await call.answer()


@router.callback_query(F.data.startswith("img_style:"))
async def cb_image_style_choice(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    parts = call.data.split(":") if call.data else []
    if len(parts) < 3:
        await call.answer("Не понял, что менять", show_alert=True)
        return

    edit_kind = parts[1]
    gen_id_raw = parts[2]
    gen_id = int(gen_id_raw) if gen_id_raw.isdigit() and int(gen_id_raw) > 0 else None
    label, hint = STYLE_EDIT_HINTS.get(edit_kind, STYLE_EDIT_HINTS["clothes"])

    image_session, parent_id = await _resolve_image_session(session, db_user, state, gen_id)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return
    data = await state.get_data()
    if not _supports_img2img(image_session.model):
        await call.answer("Эта модель не поддерживает редактирование по изображению", show_alert=True)
        return

    source_parent_id = parent_id or gen_id or image_session.last_generation_id
    parent_gen = None
    result_url = getattr(image_session, "last_result_url", None) or getattr(image_session, "reference_url", None)
    if source_parent_id:
        parent_gen = await repo.get_generation_by_id(session, source_parent_id)
        if parent_gen and parent_gen.user_id == db_user.id and parent_gen.result_url:
            result_url = parent_gen.result_url
    source_feed_gen_id = await _source_feed_id_from_parent(
        session=session,
        data=data,
        parent_gen=parent_gen,
        db_user=db_user,
    )

    if not result_url:
        await call.answer("Не нашёл изображение для редактирования", show_alert=True)
        return

    await state.set_state(ImageGenFSM.session_active)
    await state.update_data(
        image_session_id=image_session.id,
        model_key=image_session.model,
        mode="image",
        image_mode="image",
        image_file_id=None,
        ref_file_ids=[],
        carryover_ref_file_ids=[],
        carryover_image_file_id=None,
        reference_urls=[],
        carryover_reference_urls=[],
        reference_url=None,
        carryover_reference_url=None,
        remix_mode=True,
        remix_parent_generation_id=parent_id or gen_id or image_session.last_generation_id,
        remix_reference_url=result_url,
        style_edit_kind=edit_kind,
        source_feed_gen_id=source_feed_gen_id,
    )
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        f"💅 <b>Меняем {label}</b>\n\n{hint}\n\n"
        "Остальное в кадре постараюсь сохранить.",
        reply_markup=image_session_kb(
            parent_id or gen_id or image_session.last_generation_id,
            allow_publish=not bool(source_feed_gen_id),
        ),
    )
    await call.answer()


@router.callback_query(F.data == "img_variation")
@router.callback_query(F.data.startswith("img_session:repeat:"))
async def cb_image_session_repeat(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
    bot: Bot,
) -> None:
    gen_id = None
    if call.data and call.data.startswith("img_session:repeat:"):
        gen_id_raw = call.data.split(":")[-1]  # type: ignore[union-attr]
        gen_id = int(gen_id_raw) if gen_id_raw.isdigit() and int(gen_id_raw) > 0 else None

    image_session, parent_id = await _resolve_image_session(session, db_user, state, gen_id)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    last_gen = await repo.get_last_session_generation(session, image_session.id)
    if not last_gen:
        await call.answer("Нечего повторять", show_alert=True)
        return

    source_feed_gen_id = getattr(last_gen, "source_feed_gen_id", None)
    if _apply_default_repeat_ratio(image_session, {}):
        await session.commit()
    await _sync_state_with_image_session(state, image_session)
    data = await state.get_data()
    await state.update_data(
        pending_image_prompt=last_gen.prompt,
        pending_parent_generation_id=parent_id or last_gen.id,
        pending_source_feed_gen_id=source_feed_gen_id,
        pending_action_type=ImageGenerationAction.repeat.value,
        repeat_aspect_ratio=None,
        repeat_aspect_ratio_explicit=False,
        source_feed_gen_id=source_feed_gen_id,
    )
    data = {**data, "pending_image_prompt": last_gen.prompt, "source_feed_gen_id": source_feed_gen_id}
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _repeat_setup_text(image_session, last_gen.prompt, data),
        reply_markup=_repeat_setup_kb(image_session),
    )
    await call.answer("Проверь параметры повтора")


@router.callback_query(F.data == "img_repeat:refs")
async def cb_image_repeat_refs(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer(
        "Отправь фото сюда сообщением. Можно добавить несколько референсов до лимита модели.",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("img_repeat:model:"))
async def cb_image_repeat_model(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    await state.update_data(repeat_model_select=True)
    await _open_image_model_select(call, session, state, db_user)
    await safe_answer_callback(call)


@router.callback_query(F.data.startswith("img_repeat:back:"))
async def cb_image_repeat_back(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    image_session, _ = await _resolve_image_session(session, db_user, state)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return
    data = await state.get_data()
    prompt = str(data.get("pending_image_prompt") or getattr(image_session, "last_prompt", "") or "")
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _repeat_setup_text(image_session, prompt, data),
        reply_markup=_repeat_setup_kb(image_session),
    )
    await call.answer()


@router.callback_query(F.data.startswith("img_repeat:ratio:"))
async def cb_image_repeat_ratio(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    if call.data and call.data.startswith("img_repeat:ratio:set:"):
        _, _, _, session_id_raw, ratio = call.data.split(":", 4)
        image_session = await repo.get_image_session(session, int(session_id_raw), db_user.id)
        if not image_session:
            await call.answer("Активная серия не найдена", show_alert=True)
            return
        if ratio not in _ratio_options_for_mode(image_session.model, image_session.mode):
            await call.answer("Этот формат недоступен для модели", show_alert=True)
            return
        if not await _accept_targeted_session_callback(call, state, image_session):
            return
        image_session.aspect_ratio = ratio
        image_session.quality = _normalize_session_quality(image_session.model, ratio, image_session.quality)
        await session.commit()
        await state.update_data(
            image_session_id=image_session.id,
            aspect_ratio=ratio,
            image_aspect_ratio=ratio,
            repeat_aspect_ratio_explicit=True,
            quality=image_session.quality,
            image_quality=image_session.quality,
        )
        data = await state.get_data()
        prompt = str(data.get("pending_image_prompt") or getattr(image_session, "last_prompt", "") or "")
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            _repeat_setup_text(image_session, prompt, data),
            reply_markup=_repeat_setup_kb(image_session),
        )
        await call.answer(f"Формат: {ratio}")
        return

    image_session, _ = await _resolve_image_session(session, db_user, state)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "📐 <b>Выбери формат для повтора</b>",
        reply_markup=_repeat_ratio_choices_kb(image_session),
    )
    await call.answer()


@router.callback_query(F.data.startswith("img_repeat:quality:"))
async def cb_image_repeat_quality(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    if call.data and call.data.startswith("img_repeat:quality:set:"):
        _, _, _, session_id_raw, quality = call.data.split(":", 4)
        image_session = await repo.get_image_session(session, int(session_id_raw), db_user.id)
        if not image_session:
            await call.answer("Активная серия не найдена", show_alert=True)
            return
        allowed_quality = {value for value, _ in _quality_options(image_session.model)}
        if quality not in allowed_quality:
            await call.answer("Это качество недоступно для модели", show_alert=True)
            return
        if not await _accept_targeted_session_callback(call, state, image_session):
            return
        image_session.quality = _normalize_session_quality(image_session.model, image_session.aspect_ratio, quality)
        await session.commit()
        await state.update_data(image_session_id=image_session.id, quality=image_session.quality, image_quality=image_session.quality)
        data = await state.get_data()
        prompt = str(data.get("pending_image_prompt") or getattr(image_session, "last_prompt", "") or "")
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            _repeat_setup_text(image_session, prompt, data),
            reply_markup=_repeat_setup_kb(image_session),
        )
        await call.answer(f"Качество: {_quality_label(image_session.model, image_session.quality)}")
        return

    image_session, _ = await _resolve_image_session(session, db_user, state)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "💎 <b>Выбери качество для повтора</b>",
        reply_markup=_repeat_quality_choices_kb(image_session),
    )
    await call.answer()


@router.callback_query(F.data == "img_repeat:launch")
async def cb_image_repeat_launch(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
    bot: Bot,
) -> None:
    data = await state.get_data()
    image_session, _ = await _resolve_image_session(session, db_user, state)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return
    prompt = str(data.get("pending_image_prompt") or getattr(image_session, "last_prompt", "") or "").strip()
    if not prompt:
        await call.answer("Не нашла промпт для повтора", show_alert=True)
        return
    try:
        reference_url = await _session_reference_url(bot, image_session, prefer_last_result=False, state=state)
    except ImageReferenceUnavailable as exc:
        await call.answer(str(exc), show_alert=True)
        return
    if _apply_default_repeat_ratio(image_session, data):
        await session.commit()
        await state.update_data(
            aspect_ratio=image_session.aspect_ratio,
            image_aspect_ratio=image_session.aspect_ratio,
            quality=image_session.quality,
            image_quality=image_session.quality,
        )

    current_mode = data.get("image_mode") or data.get("mode") or getattr(image_session, "mode", None)
    current_mode = await _promote_reference_mode_if_needed(
        session=session,
        state=state,
        image_session=image_session,
        data=data,
        current_mode=current_mode,
        reference_url=reference_url,
    )
    if current_mode != "image" or not _supports_img2img(image_session.model):
        reference_url = None

    await safe_answer_callback(call)
    launched = await _launch_session_generation(
        source_message=call.message,  # type: ignore[arg-type]
        state=state,
        session=session,
        db_user=db_user,
        image_session=image_session,
        prompt=prompt,
        action_type=ImageGenerationAction.repeat,
        reference_url=reference_url,
        parent_generation_id=data.get("pending_parent_generation_id") or image_session.last_generation_id,
        source_feed_gen_id=data.get("pending_source_feed_gen_id"),
        launching_text="🔁 <b>Повторяю последнюю генерацию...</b>",
        queued_text="⏳ <b>Повтор запущен.</b> Результат придёт сюда автоматически.",
    )
    if launched:
        await state.update_data(
            pending_image_prompt=None,
            pending_parent_generation_id=None,
            pending_source_feed_gen_id=None,
            pending_action_type=None,
        )


@router.callback_query(F.data == "img_settings")
@router.callback_query(F.data == "img_session:settings")
async def cb_image_session_settings(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    image_session, _ = await _resolve_image_session(session, db_user, state)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    await state.set_state(ImageGenFSM.session_active)
    await state.update_data(image_session_id=image_session.id)

    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _session_settings_text(image_session),
        reply_markup=image_session_settings_kb(image_session.id, image_session.model, image_session.mode),
    )
    await call.answer()


@router.callback_query(F.data.startswith("img_sset:back:"))
async def cb_image_settings_back(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    image_session, _ = await _resolve_image_session(session, db_user, state)

    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    await _show_active_image_session_callback(call, state, session, db_user, image_session)
    await call.answer()


@router.callback_query(F.data == "img_new")
@router.callback_query(F.data == "img_session:new")
async def cb_image_session_new(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    await repo.archive_active_image_sessions(session, db_user.id)
    await state.clear()
    screen = await render_screen(screen="image_entry", session=session, db_user=db_user)
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        screen.text,
        reply_markup=screen.reply_markup,
    )
    await safe_answer_callback(call)


@router.callback_query(F.data.startswith("img_session:animate:"))
@router.callback_query(F.data.startswith("img_session:animate-grok:"))
async def cb_image_session_animate(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    from api.video_service import VideoModel
    from bot.handlers.video_gen import _DEFAULT_DURATION, _DEFAULT_RATIO, _DEFAULT_RES
    from bot.keyboards.models import VIDEO_CAPS, video_params_kb
    from bot.states import VideoGenFSM

    gen_id_raw = call.data.split(":")[-1]  # type: ignore[union-attr]
    gen_id = int(gen_id_raw) if gen_id_raw.isdigit() and int(gen_id_raw) > 0 else None

    result_url: str | None = None
    if gen_id:
        gen = await repo.get_generation_by_id(session, gen_id)
        if gen and gen.user_id == db_user.id:
            result_url = gen.result_url
            if (call.data.startswith("img_session:animate:") and result_url and
                    getattr(gen, "gen_type", None) == GenerationType.image and getattr(gen, "status", None) == GenerationStatus.done and
                    getattr(getattr(call.message, "chat", None), "type", None) == "private"):
                from bot.handlers.happywan import happywan_is_open

                if await happywan_is_open(session):
                    markup = InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="HappyWan · Оживить фото", callback_data=f"hw:animate:{gen_id}")],
                        [InlineKeyboardButton(text="Grok Animate", callback_data=f"img_session:animate-grok:{gen_id}")],
                    ])
                    await safe_edit_message(call.message, "Выбери модель, чтобы оживить готовое фото:", reply_markup=markup)
                    await safe_answer_callback(call)
                    return

    if call.data.startswith("img_session:animate-grok:") and (
        not result_url or not gen_id or getattr(gen, "gen_type", None) != GenerationType.image
        or getattr(gen, "status", None) != GenerationStatus.done
    ):
        await call.answer("Готовое фото больше недоступно.", show_alert=True)
        return

    if not result_url:
        image_session, _ = await _resolve_image_session(session, db_user, state)
        if image_session:
            result_url = image_session.last_result_url

    if not result_url:
        await call.answer("Сначала дождись готового изображения", show_alert=True)
        return

    model_key = VideoModel.GROK_I2V
    duration = _DEFAULT_DURATION.get(model_key, 6)
    aspect_ratio = _DEFAULT_RATIO.get(model_key)
    resolution = _DEFAULT_RES.get(model_key, "480p")
    grok_mode = "normal" if VIDEO_CAPS.get(model_key, {}).get("mode_options") else None
    model_cost = await repo.resolve_video_model_cost(
        session,
        model_key,
        duration=duration,
        resolution=resolution,
    )
    if not model_cost:
        await call.answer("Модель Grok Animate недоступна", show_alert=True)
        return
    if db_user.credits < model_cost.credits:
        await call.answer(
            f"Недостаточно 💋! Нужно {model_cost.credits}, у тебя {db_user.credits}.",
            show_alert=True,
        )
        return

    await state.set_state(VideoGenFSM.params_select)
    await state.update_data(
        model_key=model_key,
        mode="image",
        credits=model_cost.credits,
        duration=duration,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        grok_mode=grok_mode,
        image_file_id=None,
        ref_file_ids=[],
        carryover_ref_file_ids=[],
        carryover_image_file_id=None,
        reference_urls=[],
        carryover_reference_urls=[],
        reference_url=None,
        carryover_reference_url=None,
        image_url=result_url,
        reference_video_url=None,
        motion_step=None,
        parent_generation_id=gen_id,
    )

    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        f"🎬 <b>Оживляем изображение</b>\n\n"
        f"Модель: <code>{model_cost.display_name}</code>\n\n"
        "⚙️ Настрой параметры и нажми <b>Далее →</b>",
        reply_markup=video_params_kb(
            model_key,
            duration,
            aspect_ratio,
            resolution,
            grok_mode,
            selected_mode="image",
            ref_count=1,
        ),
    )
    await safe_answer_callback(call)


# ── Session settings actions ──────────────────────────────────────────────────

@router.callback_query(F.data.startswith("img_sset:ratio:"))
async def cb_image_settings_ratio(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    image_session, _ = await _resolve_image_session(session, db_user, state)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    ratios = _ratio_options_for_mode(image_session.model, image_session.mode)
    if not ratios:
        await call.answer("У модели нет выбора формата", show_alert=True)
        return

    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "📐 <b>Выбери формат кадра для активной серии</b>\n"
        "Квадрат, вертикаль или горизонталь.",
        reply_markup=_session_ratio_choices_kb(image_session),
    )
    await call.answer()


@router.callback_query(F.data.startswith("img_sset_ratio:set:"))
async def cb_image_settings_ratio_set(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    _, _, session_id_raw, ratio = call.data.split(":", 3)  # type: ignore[union-attr]
    image_session = await repo.get_image_session(session, int(session_id_raw), db_user.id)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    ratios = _ratio_options_for_mode(image_session.model, image_session.mode)
    if ratio not in ratios:
        await call.answer("Этот формат недоступен для модели", show_alert=True)
        return

    if not await _accept_targeted_session_callback(call, state, image_session):
        return
    previous_quality = image_session.quality
    image_session.aspect_ratio = ratio
    normalized_quality = _normalize_session_quality(image_session.model, ratio, image_session.quality)
    if normalized_quality != image_session.quality:
        image_session.quality = normalized_quality
    await session.commit()
    model_cost = await repo.resolve_image_model_cost(session, image_session.model, quality=image_session.quality)
    await state.update_data(
        image_session_id=image_session.id,
        aspect_ratio=ratio,
        quality=image_session.quality,
        image_quality=image_session.quality,
        credits=model_cost.credits if model_cost else None,
    )
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _session_settings_text(image_session),
        reply_markup=image_session_settings_kb(image_session.id, image_session.model, image_session.mode),
    )
    if previous_quality != image_session.quality:
        await call.answer("Формат обновлён, качество снижено до 2K для 1:1")
        return
    await call.answer("Формат обновлён")


@router.callback_query(F.data.startswith("img_sset:quality:"))
async def cb_image_settings_quality(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    image_session, _ = await _resolve_image_session(session, db_user, state)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    if not IMAGE_CAPS.get(image_session.model, {}).get("has_quality"):
        await call.answer("У модели нет настройки качества", show_alert=True)
        return

    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "💎 <b>Выбери детализацию для активной серии</b>\n"
        "Доступные варианты качества для выбранной модели.",
        reply_markup=_session_quality_choices_kb(image_session),
    )
    await call.answer()


@router.callback_query(F.data.startswith("img_sset_quality:set:"))
async def cb_image_settings_quality_set(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    _, _, session_id_raw, quality = call.data.split(":", 3)  # type: ignore[union-attr]
    image_session = await repo.get_image_session(session, int(session_id_raw), db_user.id)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    if not IMAGE_CAPS.get(image_session.model, {}).get("has_quality"):
        await call.answer("У модели нет настройки качества", show_alert=True)
        return

    allowed_quality = {value for value, _ in _quality_options(image_session.model)}
    if quality not in allowed_quality:
        await call.answer("Это качество недоступно для модели", show_alert=True)
        return

    if not await _accept_targeted_session_callback(call, state, image_session):
        return
    normalized_quality = _normalize_session_quality(image_session.model, image_session.aspect_ratio, quality)
    image_session.quality = normalized_quality
    await session.commit()
    model_cost = await repo.resolve_image_model_cost(session, image_session.model, quality=normalized_quality)
    await state.update_data(
        image_session_id=image_session.id,
        quality=normalized_quality,
        image_quality=normalized_quality,
        credits=model_cost.credits if model_cost else None,
    )
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _session_settings_text(image_session),
        reply_markup=image_session_settings_kb(image_session.id, image_session.model, image_session.mode),
    )
    if normalized_quality != quality:
        await call.answer("Для формата 1:1 доступно только 2K")
        return
    await call.answer("Качество обновлено")


@router.callback_query(F.data.startswith("img_sset:count:"))
async def cb_image_settings_count(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    image_session, _ = await _resolve_image_session(session, db_user, state)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    counts = IMAGE_CAPS.get(image_session.model, {}).get("counts", [1])
    if len(counts) <= 1:
        await call.answer("У модели фиксированное количество изображений", show_alert=True)
        return

    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "🔢 <b>Сколько вариантов создавать за один запуск?</b>",
        reply_markup=_session_count_choices_kb(image_session),
    )
    await call.answer()


@router.callback_query(F.data.startswith("img_sset_count:set:"))
async def cb_image_settings_count_set(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    _, _, session_id_raw, count_raw = call.data.split(":", 3)  # type: ignore[union-attr]
    image_session = await repo.get_image_session(session, int(session_id_raw), db_user.id)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    count = int(count_raw)
    counts = IMAGE_CAPS.get(image_session.model, {}).get("counts", [1])
    if count not in counts:
        await call.answer("Это количество недоступно для модели", show_alert=True)
        return

    if not await _accept_targeted_session_callback(call, state, image_session):
        return
    image_session.count = count
    await session.commit()
    await state.update_data(image_session_id=image_session.id, count=count)
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _session_settings_text(image_session),
        reply_markup=image_session_settings_kb(image_session.id, image_session.model, image_session.mode),
    )
    await call.answer("Количество обновлено")


@router.callback_query(F.data.startswith("img_sset:model:"))
async def cb_image_settings_model(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    image_session, _ = await _resolve_image_session(session, db_user, state)
    carryover_ref_file_ids: list[str] = []
    carryover_image_file_id: str | None = None
    carryover_reference_url: str | None = None
    carryover_reference_urls: list[str] = []
    carryover_mode: str | None = None

    if image_session:
        carryover_ref_file_ids = _stored_reference_file_ids(image_session)
        carryover_image_file_id = image_session.reference_file_id or (carryover_ref_file_ids[0] if carryover_ref_file_ids else None)
        carryover_reference_urls = _stored_reference_urls(image_session)
        if carryover_reference_urls:
            carryover_reference_url = carryover_reference_urls[0]
        elif not carryover_ref_file_ids and not carryover_image_file_id:
            carryover_reference_url = image_session.last_result_url
        if carryover_ref_file_ids or carryover_image_file_id or carryover_reference_url:
            carryover_mode = "image"
        elif image_session.mode:
            carryover_mode = image_session.mode

    # Keep the previous active series until a valid replacement is created.
    # Merely opening a picker (or rejecting a lower-cap model) is not a reset.
    await state.clear()
    if image_session:
        await state.update_data(
            image_session_id=image_session.id, model_key=image_session.model, image_model=image_session.model,
        )
    await state.update_data(
        carryover_mode=carryover_mode,
        carryover_image_file_id=carryover_image_file_id,
        carryover_ref_file_ids=carryover_ref_file_ids,
        carryover_reference_url=carryover_reference_url,
        carryover_reference_urls=carryover_reference_urls,
    )
    await _open_image_model_select(call, session, state, db_user)
    await safe_answer_callback(call)


# ── Share to feed ─────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("gen:share:"))
async def cb_gen_share(call: CallbackQuery, session: AsyncSession, db_user: User, bot: Bot) -> None:
    from bot.utils.deep_links import build_start_payload
    from bot.utils.telegram_ui import safe_answer_callback

    gen_id = int(call.data.split(":")[-1])
    existing = await repo.get_generation_by_id(session, gen_id)
    if not await _generation_feed_publish_allowed(session=session, gen=existing, db_user=db_user):
        await safe_answer_callback(call, "❌ Нельзя опубликовать этот результат")
        return

    if (getattr(existing, "model", None) == "happywan"
            and not getattr(existing, "is_public_feed", False)
            and not (call.data or "").startswith("gen:share:ok:")):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        await call.message.answer(
            "Работа появится в ленте. Оригинальный сценарий можно будет повторить со своими "
            "материалами. Твои исходные файлы и текст промпта останутся закрытыми.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Опубликовать", callback_data=f"gen:share:ok:{gen_id}"),
            ]]),
        )
        await safe_answer_callback(call)
        return

    gen = await repo.share_to_feed(session, gen_id, db_user.id)
    if not gen:
        await safe_answer_callback(call, "❌ Не удалось поделиться")
        return

    bot_info = await bot.get_me()
    share_payload = build_start_payload(ref_code=db_user.referral_code, target_kind="feed", target_id=gen.id)
    share_link = f"https://t.me/{bot_info.username}?start={share_payload}"
    media_label = "Видео" if getattr(gen, "gen_type", None) == GenerationType.video else "Фото"
    markup = back_to_menu_kb()
    if gen.gen_type in {GenerationType.image, GenerationType.video} and call.message.chat.type == "private":
        from bot.handlers.channel_share import channel_share_button

        markup.inline_keyboard.insert(0, [channel_share_button(gen.id)])

    await call.message.answer(  # type: ignore[union-attr]
        f"📤 <b>{media_label} добавлено в ленту</b>\n\n"
        f"🔗 Ссылка на пост для повтора:\n{share_link}",
        reply_markup=markup,
    )
    await safe_answer_callback(call, "✅ Ссылка на пост готова")


@router.callback_query(F.data.startswith("gen:library:"))
async def cb_gen_library(call: CallbackQuery, session: AsyncSession, db_user: User) -> None:
    from bot.utils.telegram_ui import safe_answer_callback
    gen_id = int(call.data.split(":")[-1])
    existing = await repo.get_generation_by_id(session, gen_id)
    if not await _generation_prompt_actions_allowed(session=session, gen=existing, db_user=db_user):
        await safe_answer_callback(call, "❌ Нельзя сохранить промпт из ленты")
        return

    gen = await repo.share_to_library(session, gen_id, db_user.id)
    if not gen:
        await safe_answer_callback(call, "❌ Не удалось сохранить промпт")
        return
    await safe_answer_callback(call, "💾 Промпт сохранён в библиотеке!")


@router.callback_query(F.data.startswith("gen:prompt:"))
async def cb_gen_prompt(call: CallbackQuery, session: AsyncSession, db_user: User) -> None:
    gen_id = int(call.data.split(":")[-1])
    gen = await repo.get_generation_by_id(session, gen_id)
    if not await _generation_prompt_actions_allowed(session=session, gen=gen, db_user=db_user):
        await safe_answer_callback(call, "❌ Промпт недоступен")
        return

    prompt = public_prompt_text(gen.prompt)
    if not prompt:
        await safe_answer_callback(call, "❌ Промпт пустой")
        return

    # Split the raw text, then escape each complete HTML block. A 2000-codepoint
    # budget also fits 4000 UTF-16 units when every character is an emoji.
    chunks = split_text_chunks(prompt, max_chars=2000)
    for index, chunk in enumerate(chunks):
        await call.message.answer(  # type: ignore[union-attr]
            f"📋 <b>Промпт</b>\n\n<code>{html.escape(chunk)}</code>",
            reply_markup=back_to_menu_kb() if index == len(chunks) - 1 else None,
        )
    await safe_answer_callback(call, "Промпт отправлен")


# ── Regen ─────────────────────────────────────────────────────────────────────

async def _image_generation_for_result_action(
    call: CallbackQuery,
    session: AsyncSession,
    db_user: User,
):
    parts = (call.data or "").split(":")
    gen_id_raw = parts[2] if len(parts) >= 3 else ""
    if not gen_id_raw.isdigit():
        await call.answer("Генерация не найдена", show_alert=True)
        return None

    gen = await repo.get_generation_by_id(session, int(gen_id_raw))
    gen_type = getattr(getattr(gen, "gen_type", None), "value", getattr(gen, "gen_type", None))
    if (
        not gen
        or getattr(gen, "user_id", None) != db_user.id
        or (gen_type is not None and gen_type != GenerationType.image.value)
    ):
        await call.answer("Генерация не найдена", show_alert=True)
        return None
    return gen


async def _image_session_for_result_action(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
    gen,
) -> ImageSession | None:
    image_session, _ = await _resolve_image_session(session, db_user, state, gen.id)
    if image_session:
        return image_session

    prev_session = None
    if getattr(gen, "image_session_id", None):
        prev_session = await repo.get_image_session(session, gen.image_session_id, db_user.id)

    try:
        reference_url = await _session_reference_url(getattr(call, "bot", None), prev_session) if prev_session else None
    except ImageReferenceUnavailable as exc:
        await call.answer(str(exc), show_alert=True)
        return None
    if not await _accept_generation_reference_candidate(
        call, getattr(call, "bot", None), session=session, db_user=db_user, model_key=gen.model,
        reference_url=reference_url, source_feed_gen_id=getattr(gen, "source_feed_gen_id", None),
        parent_generation_id=gen.id,
    ):
        return None
    image_session = await repo.create_image_session(
        session=session,
        user_id=db_user.id,
        model=gen.model,
        mode=prev_session.mode if prev_session else "text",
        aspect_ratio=(
            "9:16"
            if "9:16" in _ratio_options_for_mode(
                gen.model,
                prev_session.mode if prev_session else "text",
            )
            else (prev_session.aspect_ratio if prev_session else None)
        ),
        quality=prev_session.quality if prev_session else "basic",
        count=prev_session.count if prev_session else 1,
        base_prompt=None,
        reference_file_id=prev_session.reference_file_id if prev_session else None,
        reference_file_ids=_stored_reference_file_ids(prev_session) if prev_session else None,
        reference_url=prev_session.reference_url if prev_session else None,
        reference_urls=_stored_reference_urls(prev_session) if prev_session else None,
    )
    return image_session


@router.callback_query(F.data.startswith("reprompt:image:"))
async def cb_reprompt_image(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    gen = await _image_generation_for_result_action(call, session, db_user)
    if not gen:
        return

    image_session = await _image_session_for_result_action(call, session, state, db_user, gen)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    await _sync_state_with_image_session(state, image_session)
    await state.update_data(
        remix_mode=False,
        remix_parent_generation_id=None,
        remix_reference_url=None,
        style_edit_kind=None,
        source_feed_gen_id=None,
    )
    prompt_allowed = not bool(getattr(gen, "source_feed_gen_id", None))
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "✏️ <b>Новый промпт</b>\n\n"
        f"Серия: <b>{html.escape(get_image_model_label(image_session.model))}</b>\n"
        f"Настройки сохранены. Отправь новый текст:",
        reply_markup=image_session_kb(
            gen.id,
            prompt=gen.prompt if prompt_allowed else None,
            allow_publish=prompt_allowed,
            allow_copy_prompt=prompt_allowed,
        ),
    )
    await safe_answer_callback(call)


@router.callback_query(F.data.startswith("reparams:image:"))
async def cb_reparams_image(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    gen = await _image_generation_for_result_action(call, session, db_user)
    if not gen:
        return

    image_session = await _image_session_for_result_action(call, session, state, db_user, gen)
    if not image_session:
        await call.answer("Активная серия не найдена", show_alert=True)
        return

    await _sync_state_with_image_session(state, image_session)
    prompt_allowed = not bool(getattr(gen, "source_feed_gen_id", None))
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _session_settings_text(image_session),
        reply_markup=image_session_settings_kb(image_session.id, image_session.model, image_session.mode),
    )
    await state.update_data(source_feed_gen_id=None if prompt_allowed else getattr(gen, "source_feed_gen_id", None))
    await safe_answer_callback(call)


@router.callback_query(F.data.startswith("regen:image:"))
async def cb_regen_image(
    call: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
    bot: Bot,
) -> None:
    gen_id = int(call.data.split(":")[2])  # type: ignore[union-attr]
    prev = await repo.get_generation_by_id(session, gen_id)
    if not prev or getattr(prev, "user_id", None) != db_user.id:
        await call.answer("Генерация не найдена", show_alert=True)
        return

    prev_session = None
    if prev.image_session_id:
        prev_session = await repo.get_image_session(session, prev.image_session_id, db_user.id)

    try:
        reference_url = await _session_reference_url(bot, prev_session, prefer_last_result=False) if prev_session else None
    except ImageReferenceUnavailable as exc:
        await call.answer(str(exc), show_alert=True)
        return
    if not await _accept_generation_reference_candidate(
        call, bot, session=session, db_user=db_user, model_key=prev.model,
        reference_url=reference_url, source_feed_gen_id=getattr(prev, "source_feed_gen_id", None),
        parent_generation_id=prev.id,
    ):
        return
    image_session = await repo.create_image_session(
        session=session,
        user_id=db_user.id,
        model=prev.model,
        mode=prev_session.mode if prev_session else "text",
        aspect_ratio=prev_session.aspect_ratio if prev_session else None,
        quality=prev_session.quality if prev_session else "basic",
        count=prev_session.count if prev_session else 1,
        base_prompt=None,
        reference_file_id=prev_session.reference_file_id if prev_session else None,
        reference_file_ids=_stored_reference_file_ids(prev_session) if prev_session else None,
        reference_url=prev_session.reference_url if prev_session else None,
        reference_urls=_stored_reference_urls(prev_session) if prev_session else None,
    )
    await _launch_session_generation(
        source_message=call.message,  # type: ignore[arg-type]
        state=state,
        session=session,
        db_user=db_user,
        image_session=image_session,
        prompt=prev.prompt,
        action_type=ImageGenerationAction.repeat,
        reference_url=reference_url,
        parent_generation_id=prev.id,
        source_feed_gen_id=getattr(prev, "source_feed_gen_id", None),
        launching_text="🔁 <b>Повторяю генерацию...</b>",
        queued_text="⏳ <b>Задача запущена.</b> Результат придёт сюда автоматически.",
    )
    await call.answer()


# ── Photo → Prompt ────────────────────────────────────────────────────────────


def _p2p_result_kb(*, ref_file_id: str | None, model_key: str | None, model_name: str | None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    ref_label = "🖼️ Изменить референс ✅" if ref_file_id else "🖼️ Загрузить референс"
    builder.row(InlineKeyboardButton(text=ref_label, callback_data="p2p:ref"))
    model_label = f"🎨 {model_name} ✅" if model_key else "🎨 Выбрать модель"
    builder.row(InlineKeyboardButton(text=model_label, callback_data="p2p:model"))
    builder.row(InlineKeyboardButton(text="✅ Сгенерировать", callback_data="p2p:generate"))
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="img:cancel_prompt"))
    return builder.as_markup()


def _p2p_prompt_text(*, ref_file_id: str | None, model_name: str | None) -> str:
    ref_line = "📎 Референс: ✅ добавлен\n" if ref_file_id else "📎 Референс: не выбран (необязательно)\n"
    model_line = f"🎨 Модель: <b>{model_name}</b>\n" if model_name else "🎨 Модель: не выбрана\n"
    return (
        "✨ <b>Промпт готов!</b>\n\n"
        "ИИ проанализировал фото и создал промпт — он применится автоматически.\n\n"
        f"{ref_line}{model_line}\n"
        "Выбери модель и нажми <b>Сгенерировать</b>."
    )


@router.callback_query(F.data == "img:photo2prompt")
async def cb_photo_to_prompt(
    call: CallbackQuery,
    state: FSMContext,
) -> None:
    await state.set_state(ImageGenFSM.photo_to_prompt)
    await state.update_data(
        generated_prompt=None,
        p2p_ref_file_id=None,
        p2p_model_key=None,
        p2p_model_name=None,
    )
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "📸 <b>Фото → Генерация</b>\n\n"
        "Отправь фотографию — ИИ проанализирует её и сразу запустит генерацию.\n\n"
        "Можно также выбрать модель и загрузить референс перед стартом.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отмена", callback_data="img:cancel_prompt"),
        ]]),
    )
    await safe_answer_callback(call)


@router.message(ImageGenFSM.photo_to_prompt, F.photo)
async def handle_photo_to_prompt(
    message: Message,
    state: FSMContext,
    bot: Bot,
) -> None:
    best = sorted(message.photo, key=lambda p: p.file_size or 0, reverse=True)  # type: ignore[union-attr]
    file_id = best[0].file_id

    wait_msg = await message.answer("⏳ Анализирую фотографию…")

    try:
        tg_file = await bot.get_file(file_id)
        downloaded = await bot.download_file(tg_file.file_path)
        raw = downloaded.read() if hasattr(downloaded, "read") else bytes(downloaded)  # type: ignore[union-attr]
        ext = _detect_image_ext(raw)
        mime = "image/jpeg" if ext == ".jpg" else ("image/png" if ext == ".png" else "image/webp")
        prompt = await generate_prompt_from_photo(raw, mime)
    except Exception as exc:
        logger.error("photo_to_prompt error: %s", exc)
        await wait_msg.edit_text(
            "❌ Не удалось проанализировать фото. Попробуй ещё раз.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="❌ Закрыть", callback_data="img:cancel_prompt"),
            ]]),
        )
        return

    await state.update_data(generated_prompt=prompt, p2p_ref_file_id=file_id)
    data = await state.get_data()

    await wait_msg.delete()
    await message.answer(
        _p2p_prompt_text(ref_file_id=file_id, model_name=data.get("p2p_model_name")),
        reply_markup=_p2p_result_kb(
            ref_file_id=file_id,
            model_key=data.get("p2p_model_key"),
            model_name=data.get("p2p_model_name"),
        ),
    )


# ── p2p: reference upload ─────────────────────────────────────────────────────

@router.callback_query(F.data == "p2p:ref")
async def cb_p2p_ref(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(ImageGenFSM.photo_to_prompt_ref)
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "🖼️ <b>Загрузи референс-изображение</b>\n\n"
        "Отправь фото, которое будет использоваться как референс при генерации.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="← Назад", callback_data="p2p:back_to_result"),
        ]]),
    )
    await safe_answer_callback(call)


@router.message(ImageGenFSM.photo_to_prompt_ref, F.photo)
async def handle_p2p_ref_upload(message: Message, state: FSMContext) -> None:
    best = sorted(message.photo, key=lambda p: p.file_size or 0, reverse=True)  # type: ignore[union-attr]
    ref_file_id = best[0].file_id
    await state.update_data(p2p_ref_file_id=ref_file_id)
    await state.set_state(ImageGenFSM.photo_to_prompt)

    data = await state.get_data()
    await message.answer(
        _p2p_prompt_text(ref_file_id=ref_file_id, model_name=data.get("p2p_model_name")),
        reply_markup=_p2p_result_kb(
            ref_file_id=ref_file_id,
            model_key=data.get("p2p_model_key"),
            model_name=data.get("p2p_model_name"),
        ),
    )


@router.callback_query(F.data == "p2p:back_to_result")
async def cb_p2p_back_to_result(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(ImageGenFSM.photo_to_prompt)
    data = await state.get_data()
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        _p2p_prompt_text(ref_file_id=data.get("p2p_ref_file_id"), model_name=data.get("p2p_model_name")),
        reply_markup=_p2p_result_kb(
            ref_file_id=data.get("p2p_ref_file_id"),
            model_key=data.get("p2p_model_key"),
            model_name=data.get("p2p_model_name"),
        ),
    )
    await safe_answer_callback(call)


# ── p2p: model select ─────────────────────────────────────────────────────────

@router.callback_query(F.data == "p2p:model")
async def cb_p2p_model(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    await state.set_state(ImageGenFSM.photo_to_prompt_model)
    model_costs = await repo.get_all_model_costs(session)
    from bot.ui.router import render_screen
    screen = await render_screen(screen="image_advanced", session=session, db_user=db_user, extra={"model_costs": model_costs})
    await safe_edit_message(
        call.message,  # type: ignore[arg-type]
        "🎨 <b>Выбери модель для генерации</b>\n\n" + screen.text.split("\n\n", 1)[-1],
        reply_markup=screen.reply_markup,
    )
    await safe_answer_callback(call)


# ── p2p: generate ─────────────────────────────────────────────────────────────

@router.callback_query(F.data == "p2p:generate")
async def cb_p2p_generate(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    data = await state.get_data()
    prompt = data.get("generated_prompt", "").strip()
    model_key = data.get("p2p_model_key")
    ref_file_id = data.get("p2p_ref_file_id")

    if not prompt:
        await call.answer("Промпт не найден", show_alert=True)
        return

    image_session = None
    if not model_key:
        image_session = await repo.get_active_image_session(session, db_user.id)
        if not image_session:
            await call.answer("Выбери модель или открой активную серию", show_alert=True)
            return
    effective_model = model_key or image_session.model
    reference_url: str | None = None
    if ref_file_id and _supports_img2img(effective_model):
        try:
            reference_url = await _telegram_file_url(bot, ref_file_id)
            if not reference_url:
                raise ImageReferenceUnavailable()
        except Exception:
            await call.answer(str(ImageReferenceUnavailable()), show_alert=True)
            return

    # Resolve model: explicit choice → active session → error
    if model_key:
        if not await _accept_generation_reference_candidate(
            call, bot, session=session, db_user=db_user, model_key=model_key, reference_url=reference_url,
        ):
            return
        quality_opts = IMAGE_CAPS.get(model_key, {}).get("quality_options") or []
        quality = quality_opts[0][0] if quality_opts else "basic"
        mode = "image" if ref_file_id and _supports_img2img(model_key) else "text"
        image_session = await repo.create_image_session(
            session=session,
            user_id=db_user.id,
            model=model_key,
            mode=mode,
            aspect_ratio=None,
            quality=quality,
            count=1,
            base_prompt=None,
            reference_file_id=ref_file_id if mode == "image" else None,
        )

    if not _supports_img2img(image_session.model):
        reference_url = None

    await _launch_session_generation(
        source_message=call.message,  # type: ignore[arg-type]
        state=state,
        session=session,
        db_user=db_user,
        image_session=image_session,
        prompt=prompt,
        action_type=ImageGenerationAction.initial,
        reference_url=reference_url,
        parent_generation_id=None,
        launching_text="📸 <b>Генерирую по промпту из фото...</b>",
        queued_text="⏳ <b>Задача запущена.</b> Результат придёт сюда автоматически.",
    )
    await safe_answer_callback(call)


# ── p2p: cancel ───────────────────────────────────────────────────────────────

@router.callback_query(F.data == "img:cancel_prompt")
async def cb_cancel_prompt(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    image_session = await repo.get_active_image_session(session, db_user.id)
    if image_session:
        await _show_active_image_session_callback(call, state, session, db_user, image_session)
    else:
        await state.clear()
        from bot.ui.router import render_screen
        screen = await render_screen(screen="image_entry", session=session, db_user=db_user)
        await safe_edit_message(
            call.message,  # type: ignore[arg-type]
            screen.text,
            reply_markup=screen.reply_markup,
        )
    await safe_answer_callback(call)
