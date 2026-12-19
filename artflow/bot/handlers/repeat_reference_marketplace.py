"""Multi-reference collection for feed repeats and prompt-library launches."""
from __future__ import annotations

from bot.keyboards.payment import show_credit_shortfall
from types import SimpleNamespace
from typing import Any

from aiogram import Bot, F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from api.public_files import mirror_telegram_file, public_url_is_available
from bot.handlers import image_gen, marketplace, repeat_references
from bot.keyboards.main_menu import back_to_menu_kb
from bot.states import PromptUseFSM
from bot.utils.feed_media import feed_identity_references
from bot.utils.telegram_ui import safe_answer_callback
from core.config import settings
from core.feed_remix_prompt import feed_image_original_recipe_allowed
from core.kling4_access import visible_model_costs
from db import repository as repo
from db.models import ImageGenerationAction, User


async def _reference_candidate(
    session: AsyncSession,
    data: dict[str, Any],
    *,
    file_ids: list[str] | None = None,
    reference_urls: list[str] | None = None,
    reader_user_id: int | None = None,
) -> tuple[dict[str, Any], int, int]:
    """Count a public source once, including aliases in the user's photo set."""
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    max_refs = repeat_references._repeat_max_refs(model_key)
    urls = list(reference_urls or [])
    source_slots = 0
    if data.get("feed_use_prompt") is not None:
        user_id = reader_user_id if reader_user_id is not None else int(data.get("feed_use_user_id") or 0)
        source_id = marketplace._feed_use_source_id(data)
        source = await repo.get_public_feed_generation(session, source_id) if source_id else None
        source_type = getattr(getattr(source, "gen_type", None), "value", getattr(source, "gen_type", None))
        original_recipe = model_key in image_gen.IMAGE_CAPS and feed_image_original_recipe_allowed(
            source,
            user_id=user_id,
            model_key=model_key,
            enabled=settings.FEED_ORIGINAL_RECIPE_ENABLED,
        )
        if source_type == "image" and original_recipe:
            urls = feed_identity_references(source, urls)
            return {"ref_file_ids": list(file_ids or []), "reference_urls": urls}, max_refs, 0
        if source_type == "image" and getattr(source, "user_id", None) != user_id:
            # A stale form or disabled recipe must never attach the author's image.
            return {"ref_file_ids": list(file_ids or []), "reference_urls": []}, max_refs, 0
        source_url = image_gen.canonical_generation_result_url(source) if source_type == "image" else None
        if source_url and public_url_is_available(source_url):
            urls = image_gen.order_feed_image_references(source_url, urls, source_first=True)
            source_slots = 1
        else:
            # Unavailable source identity cannot justify treating an upload as
            # its alias. Retain the conservative reserved-slot behavior.
            max_refs = max(0, max_refs - 1)
    return {"ref_file_ids": list(file_ids or []), "reference_urls": urls}, max_refs, source_slots


def _keyboard(*, uploaded: int, max_refs: int, feed_repeat: bool, model_key: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if uploaded:
        builder.row(
            InlineKeyboardButton(
                text=f"▶️ Запустить · {uploaded} фото",
                callback_data="prompt_multi_ref:run",
            )
        )
    if uploaded < max_refs:
        builder.row(
            InlineKeyboardButton(
                text=f"📸 Добавить ещё · {uploaded}/{max_refs}",
                callback_data="prompt_multi_ref:hint",
            )
        )
    if uploaded:
        builder.row(
            InlineKeyboardButton(text="🖼 Режим · Фото → фото", callback_data="prompt_multi_ref:mode"),
            InlineKeyboardButton(text="📐 Выбрать формат", callback_data="prompt_multi_ref:ratio_menu"),
        )
        builder.row(
            InlineKeyboardButton(text="🧠 Выбрать нейросеть", callback_data="prompt_multi_ref:model_menu")
        )
        if model_key and _quality_options(model_key, None):
            builder.row(
                InlineKeyboardButton(text="💎 Выбрать качество", callback_data="prompt_multi_ref:quality_menu")
            )
    if uploaded:
        builder.row(
            InlineKeyboardButton(text="🧹 Очистить", callback_data="prompt_multi_ref:clear")
        )
    if not feed_repeat:
        builder.row(
            InlineKeyboardButton(text="⏭ Без референса", callback_data="prompt_multi_ref:skip")
        )
    builder.row(InlineKeyboardButton(text="✖️ Отменить", callback_data="prompt_multi_ref:cancel"))
    return builder.as_markup()


def _uploaded_count(data: dict[str, Any]) -> int:
    return int(data.get("prompt_multi_ref_count", len(data.get("prompt_multi_ref_file_ids") or [])))


def _text(data: dict[str, Any]) -> str:
    uploaded = _uploaded_count(data)
    max_refs = int(data.get("prompt_multi_ref_max") or 1)
    feed_repeat = data.get("feed_use_prompt") is not None
    title = "🔁 <b>Повтор из ленты</b>" if feed_repeat else "🎨 <b>Генерация по промпту</b>"
    if feed_repeat:
        note = "" if data.get("feed_original_recipe_replay") else (
            "Повтор создадим по опубликованному изображению. Оно занимает ещё один слот референса. Добавь свои фото."
        )
    else:
        note = "Добавь фото для лица, объекта, стиля или композиции."
    footer = f"\n\n{note}" if note else ""
    if not feed_repeat:
        footer += "\nМожно отправлять фото по одному или альбомом. Генерация начнётся только после кнопки запуска."
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    ratio = str(data.get("prompt_multi_ref_ratio") or "авто")
    quality_options = _quality_options(model_key, _current_ratio(data, model_key))
    quality = _current_quality(data, model_key) if quality_options else None
    quality_text = f"Качество: <b>{image_gen._quality_label(model_key, quality)}</b>\n" if quality else ""
    return (
        f"{title}\n\n"
        f"Референсы: <b>{uploaded}/{max_refs}</b>\n\n"
        f"Режим: <b>Фото → фото</b>\n"
        f"Формат: <b>{ratio}</b>\n"
        f"{quality_text}"
        f"Нейросеть: <b>{image_gen.get_image_model_label(model_key)}</b>{footer}"
    )


def _current_ratio(data: dict[str, Any], model_key: str) -> str | None:
    options = repeat_references._repeat_ratio_options(model_key)
    current = str(data.get("prompt_multi_ref_ratio") or "")
    if current in options:
        return current
    return options[0] if options else None


def _quality_options(model_key: str, ratio: str | None) -> list[tuple[str, str]]:
    if not image_gen.IMAGE_CAPS.get(model_key, {}).get("has_quality"):
        return []
    return [
        (value, label)
        for value, label in image_gen._quality_options(model_key)
        if image_gen._normalize_session_quality(model_key, ratio, value) == value
    ]


def _current_quality(data: dict[str, Any], model_key: str) -> str | None:
    options = _quality_options(model_key, _current_ratio(data, model_key))
    if not options:
        return None
    selected = str(data.get("prompt_multi_ref_quality") or "")
    return selected if selected in {value for value, _ in options} else options[0][0]


def _quality_keyboard(model_key: str, selected: str | None, ratio: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    options = _quality_options(model_key, ratio)
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅ ' if value == selected else ''}{label}",
            callback_data=f"prompt_multi_ref:quality:{value}",
        )
        for value, label in options
    ]
    for offset in range(0, len(buttons), 3):
        builder.row(*buttons[offset : offset + 3])
    builder.row(InlineKeyboardButton(text="← К референсам", callback_data="prompt_multi_ref:back"))
    return builder.as_markup()


def _ratio_keyboard(model_key: str, selected: str | None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅ ' if ratio == selected else ''}{ratio}",
            callback_data=f"prompt_multi_ref:ratio:{ratio}",
        )
        for ratio in repeat_references._repeat_ratio_options(model_key)
    ]
    for offset in range(0, len(buttons), 3):
        builder.row(*buttons[offset : offset + 3])
    builder.row(InlineKeyboardButton(text="← К референсам", callback_data="prompt_multi_ref:back"))
    return builder.as_markup()


def _model_keyboard(
    costs: list[Any], *, uploaded: int, selected: str, feed_repeat: bool = False,
    original_recipe: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    seen: set[str] = set()
    for cost in costs:
        model_key = str(getattr(cost, "model_key", "") or "")
        if (
            not model_key
            or model_key in seen
            or "__" in model_key
            or not image_gen._supports_img2img(model_key)
            or repeat_references._prompt_user_reference_limit(
                model_key,
                {"feed_use_prompt": "", "feed_original_recipe_replay": original_recipe}
                if feed_repeat else {},
            ) < max(uploaded, 1)
        ):
            continue
        seen.add(model_key)
        label = image_gen.get_image_model_label(model_key)
        builder.row(
            InlineKeyboardButton(
                text=f"{'✅ ' if model_key == selected else ''}{label}",
                callback_data=f"pmr:m:{model_key}",
            )
        )
    builder.row(InlineKeyboardButton(text="← К референсам", callback_data="prompt_multi_ref:back"))
    return builder.as_markup()


async def _collect_prompt_reference(
    message: Message,
    session: AsyncSession,
    db_user: User,
    state: FSMContext,
    bot: Bot,
) -> None:
    data = await state.get_data()
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    max_refs = repeat_references._prompt_user_reference_limit(model_key, data)
    if data.get("feed_use_prompt") is not None and (
        max_refs < 1 or not image_gen._supports_img2img(model_key)
    ):
        await message.answer("Эта модель не вместит исходный пост и твоё фото. Выбери другую модель.")
        return
    if data.get("feed_use_prompt") is None and (max_refs <= 1 or not image_gen._supports_img2img(model_key)):
        await marketplace.fsm_prompt_use_reference(message, session, db_user, state, bot)
        return

    existing = list(data.get("prompt_multi_ref_file_ids") or [])
    best = sorted(message.photo, key=lambda item: item.file_size or 0, reverse=True)  # type: ignore[union-attr]
    file_id = best[0].file_id
    if file_id not in existing:
        existing.append(file_id)
    candidate, provider_limit, source_slots = await _reference_candidate(session, data, file_ids=existing)
    uploaded = await image_gen._accept_reference_candidate(
        message, bot, candidate, provider_limit,
    )
    if uploaded is None:
        return
    uploaded -= source_slots

    await state.update_data(
        prompt_multi_ref_file_ids=existing,
        prompt_multi_ref_count=uploaded,
        prompt_multi_ref_max=max_refs,
    )
    data = await state.get_data()
    await message.answer(
        _text(data),
        reply_markup=_keyboard(
            uploaded=uploaded,
            max_refs=max_refs,
            feed_repeat=data.get("feed_use_prompt") is not None,
            model_key=model_key,
        ),
    )


async def _hint(call: CallbackQuery) -> None:
    await call.answer("Отправь следующее фото обычным сообщением", show_alert=True)


async def _mode(call: CallbackQuery) -> None:
    await call.answer(
        "В повторе с референсами используется режим «Фото → фото».",
        show_alert=True,
    )


async def _ratio_menu(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    if not repeat_references._repeat_ratio_options(model_key):
        await call.answer("Для этой модели формат определяется автоматически", show_alert=True)
        return
    selected = _current_ratio(data, model_key)
    await call.message.answer(  # type: ignore[union-attr]
        "📐 <b>Выбери формат результата</b>",
        reply_markup=_ratio_keyboard(model_key, selected),
    )
    await safe_answer_callback(call)


async def _quality_menu(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    ratio = _current_ratio(data, model_key)
    options = _quality_options(model_key, ratio)
    if not options:
        await call.answer("Для этой модели качество выбирается автоматически", show_alert=True)
        return
    await call.message.answer(  # type: ignore[union-attr]
        "💎 <b>Выбери качество изображения</b>",
        reply_markup=_quality_keyboard(model_key, _current_quality(data, model_key), ratio),
    )
    await safe_answer_callback(call)


async def _set_quality(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    requested = (call.data or "").removeprefix("prompt_multi_ref:quality:")
    if requested not in {value for value, _ in _quality_options(model_key, _current_ratio(data, model_key))}:
        await call.answer("Это качество недоступно для выбранной нейросети и формата", show_alert=True)
        return
    await state.update_data(prompt_multi_ref_quality=requested, prompt_multi_ref_quality_explicit=True)
    data = await state.get_data()
    await call.message.answer(  # type: ignore[union-attr]
        _text(data),
        reply_markup=_keyboard(
            uploaded=_uploaded_count(data),
            max_refs=int(data.get("prompt_multi_ref_max") or 1),
            feed_repeat=data.get("feed_use_prompt") is not None,
            model_key=model_key,
        ),
    )
    await safe_answer_callback(call, f"Качество: {requested}")


async def _set_ratio(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    ratio = (call.data or "").removeprefix("prompt_multi_ref:ratio:")
    if ratio not in repeat_references._repeat_ratio_options(model_key):
        await call.answer("Этот формат недоступен для выбранной нейросети", show_alert=True)
        return
    next_data = {**data, "prompt_multi_ref_ratio": ratio}
    quality = _current_quality(next_data, model_key)
    await state.update_data(
        prompt_multi_ref_ratio=ratio,
        prompt_multi_ref_quality=quality,
        prompt_multi_ref_quality_explicit=bool(data.get("prompt_multi_ref_quality_explicit") and quality == data.get("prompt_multi_ref_quality")),
    )
    data = await state.get_data()
    await call.message.answer(  # type: ignore[union-attr]
        _text(data),
        reply_markup=_keyboard(
            uploaded=_uploaded_count(data),
            max_refs=int(data.get("prompt_multi_ref_max") or 1),
            feed_repeat=data.get("feed_use_prompt") is not None,
            model_key=model_key,
        ),
    )
    await safe_answer_callback(call, f"Формат: {ratio}")


async def _model_menu(call: CallbackQuery, session: AsyncSession, state: FSMContext) -> None:
    data = await state.get_data()
    try:
        candidate, _, source_slots = await _reference_candidate(
            session, data, file_ids=list(data.get("prompt_multi_ref_file_ids") or []),
        )
        uploaded = await image_gen._reference_count_for_limit(
            getattr(call, "bot", None), candidate, 0,
        ) - source_slots
    except Exception:
        await call.answer("Не удалось проверить фото. Попробуй ещё раз.", show_alert=True)
        return
    selected = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    costs = await visible_model_costs(session, await repo.get_all_model_costs(session), SimpleNamespace(tg_id=call.from_user.id))
    await call.message.answer(  # type: ignore[union-attr]
        "🧠 <b>Выбери нейросеть</b>\n\n"
        "Показаны только модели, которые примут все загруженные референсы.",
        reply_markup=_model_keyboard(
            costs, uploaded=uploaded, selected=selected,
            feed_repeat=data.get("feed_use_prompt") is not None,
            original_recipe=bool(data.get("feed_original_recipe_replay")),
        ),
    )
    await safe_answer_callback(call)


async def _set_model(call: CallbackQuery, session: AsyncSession, state: FSMContext) -> None:
    model_key = (call.data or "").removeprefix("pmr:m:")
    data = await state.get_data()
    model_cost = await repo.get_model_cost(session, model_key)
    max_refs = repeat_references._prompt_user_reference_limit(model_key, data)
    if not model_cost or not image_gen._supports_img2img(model_key) or max_refs < 1:
        await call.answer("Эта нейросеть не поддерживает все загруженные фото", show_alert=True)
        return
    candidate, provider_limit, source_slots = await _reference_candidate(
        session, {**data, "use_model_key": model_key},
        file_ids=list(data.get("prompt_multi_ref_file_ids") or []),
    )
    uploaded = await image_gen._accept_reference_candidate(
        call, getattr(call, "bot", None), candidate, provider_limit,
    )
    if uploaded is None:
        return
    uploaded -= source_slots
    ratio = _current_ratio(data, model_key)
    quality = _current_quality({**data, "prompt_multi_ref_ratio": ratio}, model_key)
    await state.update_data(
        use_model_key=model_key,
        prompt_multi_ref_count=uploaded,
        prompt_multi_ref_max=max_refs,
        prompt_multi_ref_ratio=ratio,
        prompt_multi_ref_quality=quality,
        prompt_multi_ref_quality_explicit=bool(data.get("prompt_multi_ref_quality_explicit") and quality == data.get("prompt_multi_ref_quality")),
    )
    data = await state.get_data()
    await call.message.answer(  # type: ignore[union-attr]
        _text(data),
        reply_markup=_keyboard(
            uploaded=uploaded,
            max_refs=max_refs,
            feed_repeat=data.get("feed_use_prompt") is not None,
            model_key=model_key,
        ),
    )
    await safe_answer_callback(call, "Нейросеть изменена")


async def _back(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    await call.message.answer(  # type: ignore[union-attr]
        _text(data),
        reply_markup=_keyboard(
            uploaded=_uploaded_count(data),
            max_refs=int(data.get("prompt_multi_ref_max") or 1),
            feed_repeat=data.get("feed_use_prompt") is not None,
            model_key=model_key,
        ),
    )
    await safe_answer_callback(call)


async def _clear(call: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(prompt_multi_ref_file_ids=[], prompt_multi_ref_count=0)
    data = await state.get_data()
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    await call.message.answer(  # type: ignore[union-attr]
        _text(data),
        reply_markup=_keyboard(
            uploaded=0,
            max_refs=int(data.get("prompt_multi_ref_max") or 1),
            feed_repeat=data.get("feed_use_prompt") is not None,
            model_key=model_key,
        ),
    )
    await safe_answer_callback(call, "Референсы очищены")


async def _cancel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await call.message.answer("✖️ Генерация отменена.", reply_markup=back_to_menu_kb())  # type: ignore[union-attr]
    await safe_answer_callback(call)


async def _skip(call: CallbackQuery, session: AsyncSession, db_user: User, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    prompt_id = data.get("use_prompt_id")
    if data.get("feed_use_prompt") is not None:
        await call.answer("Для повтора из ленты нужен хотя бы один референс", show_alert=True)
        return
    if not prompt_id:
        await call.answer("Промпт не найден", show_alert=True)
        return
    # Reuse the legacy, already tested no-reference launch path.
    call.data = f"prompt_skip_ref:{prompt_id}"
    await marketplace.cb_prompt_skip_ref(call, session, db_user, state, bot)


async def _notify_prompt_rewards(bot: Bot, session: AsyncSession, prompt: Any, rewards: dict[str, Any]) -> None:
    if rewards.get("author", 0) <= 0:
        return
    author = await repo.get_user_by_id(session, prompt.author_id)
    if not author:
        return
    try:
        parts = [f"+{rewards['author']} 💋 автору"]
        if rewards.get("l2", 0) > 0:
            parts.append(f"+{rewards['l2']} 💋 lvl2")
        if rewards.get("l3", 0) > 0:
            parts.append(f"+{rewards['l3']} 💋 lvl3")
        await bot.send_message(
            author.tg_id,
            f"💰 Промпт «<b>{prompt.title}</b>» использовали.\n" + " · ".join(parts),
        )
    except Exception:
        marketplace.logger.exception("Failed to notify prompt author %s", author.tg_id)


async def _run(
    call: CallbackQuery,
    session: AsyncSession,
    db_user: User,
    state: FSMContext,
    bot: Bot,
) -> None:
    data = await state.get_data()
    model_key = str(data.get("use_model_key") or marketplace.DEFAULT_PROMPT_MODEL)
    source_feed_gen_id = marketplace._feed_use_source_id(data)
    if data.get("feed_use_prompt") is not None and source_feed_gen_id is None:
        await call.answer("Не удалось определить исходный пост. Открой его в ленте заново.", show_alert=True)
        await state.clear()
        return
    if data.get("feed_use_prompt") is not None and not image_gen._supports_img2img(model_key):
        await call.answer("Эта модель не поддерживает повтор по промпту и фото; поцелуи не списаны.", show_alert=True)
        return
    if data.get("feed_use_prompt") is not None:
        feed_source = await repo.get_public_feed_generation(session, source_feed_gen_id)
        source_type = getattr(getattr(feed_source, "gen_type", None), "value", getattr(feed_source, "gen_type", None))
        if feed_source is None or (
            source_type == "image" and getattr(feed_source, "user_id", None) != db_user.id
            and not feed_image_original_recipe_allowed(
                feed_source, user_id=db_user.id, model_key=model_key,
                enabled=settings.FEED_ORIGINAL_RECIPE_ENABLED,
            )
        ):
            await call.answer("Исходный рецепт автора недоступен; поцелуи не списаны.", show_alert=True)
            return
    file_ids = list(data.get("prompt_multi_ref_file_ids") or [])
    max_refs = repeat_references._prompt_user_reference_limit(model_key, data)
    if data.get("feed_use_prompt") is not None and max_refs < 1:
        await call.answer("Слишком много фото с учётом исходного поста. Убери лишние или выбери другую модель.", show_alert=True)
        return
    if not file_ids:
        await call.answer("Сначала добавь хотя бы одно фото", show_alert=True)
        return

    reference_urls: list[str] = []
    for file_id in file_ids:
        try:
            url = str(await mirror_telegram_file(bot, file_id) or "").strip()
        except Exception:
            url = ""
        if not url:
            await call.answer("Не удалось подготовить референсы. Отправь фото ещё раз.", show_alert=True)
            return
        if url not in reference_urls:
            reference_urls.append(url)
    if not reference_urls:
        await call.answer("Не удалось подготовить референсы. Отправь фото ещё раз.", show_alert=True)
        return

    # Validate every resolved photo before prompt rewards or session mutation.
    # Keep all accepted file IDs: several IDs may resolve to the same photo.
    candidate, provider_limit, source_slots = await _reference_candidate(
        session, data, reference_urls=reference_urls, reader_user_id=db_user.id,
    )
    if any(not public_url_is_available(url) for url in candidate["reference_urls"]):
        await call.answer("Часть твоих фото недоступна. Загрузи их заново; поцелуи не списаны.", show_alert=True)
        return
    if (
        data.get("feed_use_prompt") is not None
        and not source_slots and not data.get("feed_original_recipe_replay")
    ):
        await call.answer("Исходное фото из ленты недоступно. Выбери другую публикацию.", show_alert=True)
        return
    if await image_gen._accept_reference_candidate(
        call, bot, candidate, provider_limit,
    ) is None:
        return

    selected_quality = str(data.get("prompt_multi_ref_quality") or "")
    aspect_ratio = _current_ratio(data, model_key)
    allowed_quality = {value for value, _ in _quality_options(model_key, aspect_ratio)}
    quality = _current_quality(data, model_key)
    if allowed_quality and selected_quality and selected_quality not in allowed_quality:
        await call.answer("Выбранное качество больше недоступно. Выбери его заново; поцелуи не списаны.", show_alert=True)
        return
    if quality is None:
        quality = marketplace._default_quality_for_model(model_key)
    model_cost = await repo.resolve_image_model_cost(
        session,
        model_key,
        quality=quality,
    )
    if not model_cost:
        await call.answer("Модель недоступна", show_alert=True)
        return
    if db_user.credits < model_cost.credits:
        await show_credit_shortfall(call, session, db_user, f"Недостаточно 💋. Нужно {model_cost.credits}, у тебя {db_user.credits}.")
        return

    feed_prompt = data.get("feed_use_prompt")
    if feed_prompt is not None:
        prompt_text = str(feed_prompt)
        image_session = await repo.create_image_session(
            session=session,
            user_id=db_user.id,
            model=model_key,
            mode="image",
            aspect_ratio=aspect_ratio,
            quality=quality,
            count=marketplace._default_count_for_model(model_key),
            base_prompt=None,
            reference_file_id=file_ids[0],
            reference_file_ids=file_ids,
            reference_url=None,
        )
        await state.clear()
        # The recipe launch reads explicit settings from FSM; retain only the
        # selected ratio after clearing the private source/prompt state.
        await state.update_data(repeat_aspect_ratio=aspect_ratio, quality_explicit=True)
        launched = await image_gen._launch_session_generation(
            source_message=call.message,  # type: ignore[arg-type]
            state=state,
            session=session,
            db_user=db_user,
            image_session=image_session,
            prompt=prompt_text,
            action_type=ImageGenerationAction.repeat,
            reference_url=reference_urls,
            parent_generation_id=source_feed_gen_id,
            source_feed_gen_id=source_feed_gen_id,
            launching_text="⏳ <b>Запускаю повтор из ленты с референсами...</b>",
            queued_text="⏳ <b>Повтор из ленты запущен.</b> Результат придёт сюда автоматически.",
        )
        if launched:
            await safe_answer_callback(call, f"Запущено · референсов {len(reference_urls)}")
        else:
            await safe_answer_callback(call)
        return

    prompt_id = data.get("use_prompt_id")
    prompt = await marketplace.get_prompt_by_id(session, prompt_id) if prompt_id else None
    if not await marketplace._public_prompt_is_available(
        session, prompt, lock=True
    ):
        await call.answer("Промпт не найден", show_alert=True)
        await state.clear()
        return

    prompt, rewards = await marketplace.use_prompt(
        session,
        prompt.id,
        db_user.id,
        credits_spent=model_cost.credits,
    )
    image_session = await repo.create_image_session(
        session=session,
        user_id=db_user.id,
        model=model_key,
        mode="image",
        aspect_ratio=aspect_ratio,
        quality=quality,
        count=marketplace._default_count_for_model(model_key),
        base_prompt=prompt.prompt_text,
        reference_file_id=file_ids[0],
        reference_file_ids=file_ids,
        reference_url=None,
    )
    await state.clear()
    await image_gen._launch_session_generation(
        source_message=call.message,  # type: ignore[arg-type]
        state=state,
        session=session,
        db_user=db_user,
        image_session=image_session,
        prompt=prompt.prompt_text,
        action_type=ImageGenerationAction.initial,
        reference_url=reference_urls,
        parent_generation_id=None,
        launching_text="⏳ <b>Запускаю генерацию с несколькими референсами...</b>",
        queued_text="⏳ <b>Генерация запущена.</b> Результат придёт сюда автоматически.",
    )
    await _notify_prompt_rewards(bot, session, prompt, rewards)
    await safe_answer_callback(call, f"Запущено · референсов {len(reference_urls)}")


def _register_front(observer: Any, callback: Any, *filters: Any) -> None:
    observer.register(callback, *filters)
    observer.handlers.insert(0, observer.handlers.pop())


_register_front(
    marketplace.router.message,
    _collect_prompt_reference,
    PromptUseFSM.reference_upload,
    F.photo,
)
marketplace.router.callback_query.register(_hint, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:hint")
marketplace.router.callback_query.register(_mode, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:mode")
marketplace.router.callback_query.register(_ratio_menu, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:ratio_menu")
marketplace.router.callback_query.register(_quality_menu, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:quality_menu")
marketplace.router.callback_query.register(_set_quality, PromptUseFSM.reference_upload, F.data.startswith("prompt_multi_ref:quality:"))
marketplace.router.callback_query.register(_set_ratio, PromptUseFSM.reference_upload, F.data.startswith("prompt_multi_ref:ratio:"))
marketplace.router.callback_query.register(_model_menu, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:model_menu")
marketplace.router.callback_query.register(_set_model, PromptUseFSM.reference_upload, F.data.startswith("pmr:m:"))
marketplace.router.callback_query.register(_back, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:back")
marketplace.router.callback_query.register(_clear, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:clear")
marketplace.router.callback_query.register(_cancel, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:cancel")
marketplace.router.callback_query.register(_skip, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:skip")
marketplace.router.callback_query.register(_run, PromptUseFSM.reference_upload, F.data == "prompt_multi_ref:run")
