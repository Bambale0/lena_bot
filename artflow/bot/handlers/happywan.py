"""HappyWan composer in Telegram, backed by the common APIX quote and queue."""
from __future__ import annotations

import asyncio
import logging
import os
import stat
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from fastapi import HTTPException

from api.happywan_checkout import (
    HappyWanInput,
    create_happywan_job,
    happywan_is_open,
    happywan_quote_response,
)
from api.kling4_assets import EXTENSIONS, MAX_ASSET_BYTES, store_happywan_asset
from api.public_files import UPLOAD_ROOT, local_upload_path_from_url
from db import repository as repo
from db.models import GenerationStatus, GenerationType

router = Router(name="happywan")
logger = logging.getLogger(__name__)
_MODES = {"text": "По описанию", "reference": "PRO · референсы", "edit": "PRO · монтаж"}
_LIMITS = {"image": 50, "video": 10, "audio": 10}


class HappyWanFSM(StatesGroup):
    compose = State()
    curated = State()


def _keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"hw:mode:{value}") for value, label in _MODES.items()],
        [InlineKeyboardButton(text=value, callback_data=f"hw:res:{value}") for value in ("480p", "720p", "1080p")],
        [InlineKeyboardButton(text="Звук вкл/выкл", callback_data="hw:audio"),
         InlineKeyboardButton(text="Проверить цену", callback_data="hw:quote")],
        [InlineKeyboardButton(text="Отмена", callback_data="hw:cancel")],
    ])


async def _start(
    target: Message, session, state: FSMContext, *,
    draft: HappyWanInput | None = None, prompt_text: str = "",
) -> None:
    if not await happywan_is_open(session):
        await target.answer("HappyWan пока недоступен.")
        return
    await state.clear()
    await state.set_state(HappyWanFSM.compose)
    await state.set_data({
        "draft": (draft or HappyWanInput(duration=5)).model_dump(),
        "intent": str(uuid4()), "prompt": prompt_text,
    })
    await _show(target, await state.get_data())


async def _show(message: Message, data: dict) -> None:
    d = data["draft"]
    audio = "со звуком" if d["generate_audio"] else "без звука"
    ref = "формат и время первого видео" if d["scenario"] == "edit" else f'{d["duration"]}с · {d["aspect_ratio"]}'
    materials = " · ".join(f"{key}: {len(d[name])}" for key, name in (
        ("Фото", "image_urls"), ("Видео", "video_urls"), ("Аудио", "audio_urls"),
    ))
    await message.answer(
        f'HappyWan · {_MODES[d["scenario"]]} · {d["resolution"]} · {ref} · {audio}\n'
        f'{materials}\n\nПришли промпт и, для PRO, файлы. Слоты: @Image 1, @Video 1, @Audio 1.\n'
        '/hwseconds 5 — длительность (2–45 сек), /hwratio 9:16 — формат.\n'
        'Цена появится перед отдельным подтверждением.',
        reply_markup=_keyboard(), parse_mode=None,
    )


@router.message(Command("happywan"), F.chat.type == ChatType.PRIVATE)
async def start_happywan(message: Message, session, state: FSMContext) -> None:
    await _start(message, session, state)


@router.callback_query(F.data == "hw:start", F.message.chat.type == ChatType.PRIVATE)
async def start_happywan_callback(call: CallbackQuery, session, state: FSMContext) -> None:
    await call.answer()
    if isinstance(call.message, Message):
        await _start(call.message, session, state)


def add_entry(markup: InlineKeyboardMarkup, button: InlineKeyboardButton) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[button], *markup.inline_keyboard])


async def with_photo_entry(markup: InlineKeyboardMarkup, call: CallbackQuery, session) -> InlineKeyboardMarkup:
    if getattr(getattr(call.message, "chat", None), "type", None) != ChatType.PRIVATE:
        return markup
    if not await happywan_is_open(session):
        return markup
    return add_entry(markup, InlineKeyboardButton(text="HappyWan · Оживить фото", callback_data="hw:photo"))


@router.callback_query(F.data == "hw:photo", F.message.chat.type == ChatType.PRIVATE)
async def start_happywan_photo(call: CallbackQuery, session, state: FSMContext) -> None:
    await call.answer()
    if isinstance(call.message, Message):
        await _start(call.message, session, state, draft=HappyWanInput(scenario="reference", duration=5))


def _read_own_photo(url: str) -> tuple[bytes, str]:
    path = local_upload_path_from_url(url)
    if path is None or path.resolve() != path.absolute() or not path.resolve().is_relative_to(UPLOAD_ROOT.resolve()):
        raise ValueError("not a local original image")
    if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise ValueError("unsupported image format")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= MAX_ASSET_BYTES:
            raise ValueError("unsupported image size")
        data = source.read(MAX_ASSET_BYTES + 1)
        if not data or len(data) != metadata.st_size:
            raise ValueError("image changed while reading")
    return data, path.name


@router.callback_query(F.data.startswith("hw:animate:"), F.message.chat.type == ChatType.PRIVATE)
async def animate_own_photo(call: CallbackQuery, session, db_user, state: FSMContext) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    raw = (call.data or "").rsplit(":", 1)[-1]
    if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) <= 2147483647:
        await call.answer("Кнопка устарела.", show_alert=True)
        return
    gen = await repo.get_generation_by_id(session, int(raw))
    if (gen is None or gen.user_id != db_user.id or gen.gen_type != GenerationType.image
            or gen.status != GenerationStatus.done or not gen.result_url):
        await call.answer("Готовое фото не найдено.", show_alert=True)
        return
    if not await happywan_is_open(session):
        await call.answer("HappyWan пока недоступен.", show_alert=True)
        return
    await call.answer()
    try:
        data, filename = await asyncio.to_thread(_read_own_photo, gen.result_url)
        asset = await store_happywan_asset(data, filename, user_id=db_user.id)
        if asset["kind"] != "image":
            raise ValueError("wrong asset kind")
    except (HTTPException, OSError, ValueError):
        await call.message.answer("Не удалось перенести исходное фото. Загрузи его в HappyWan заново; ничего не списано.")
        await _start(call.message, session, state, draft=HappyWanInput(scenario="reference", duration=5))
        return
    await _start(call.message, session, state, draft=HappyWanInput(
        scenario="reference", duration=5, image_urls=[asset["url"]],
    ))


def own_repeat_recipe(generation, owner_id: int) -> tuple[HappyWanInput, str] | None:
    from api.miniapp_routes import _generation_prompt_hidden

    if (generation is None or generation.user_id != owner_id or generation.model != "happywan"
            or generation.status != GenerationStatus.done or _generation_prompt_hidden(generation)):
        return None
    recipe = repo.parse_input_params(generation.input_params).get("happywan_recipe")
    if not isinstance(recipe, dict) or recipe.get("model") != "happywan":
        return None
    prompt_text = recipe.get("prompt")
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        return None
    try:
        draft = HappyWanInput.model_validate({k: v for k, v in recipe.items() if k not in {"model", "prompt"}})
    except ValueError:
        return None
    return draft, prompt_text


async def _curated_repeat_bound(session, db_user, generation, *, public_only=False):
    """Resolve only a currently public recipe or a receipt owned by the viewer."""
    from api.happywan_canary_access import authorized_trend
    from api.happywan_feed import load_feed
    from db.happywan_trend_repository import load_bound_public_trend

    if generation is None or generation.model != "happywan" or not await happywan_is_open(session):
        return None
    if public_only:
        if not getattr(generation, "is_public_feed", False):
            return None
        try:
            return await load_feed(session, -generation.id)
        except HTTPException:
            return None
    if generation.user_id != db_user.id or generation.status != GenerationStatus.done:
        return None
    receipt = repo.parse_input_params(generation.input_params).get("happywan_curated")
    source = receipt.get("trend_id") if isinstance(receipt, dict) else None
    if type(source) is not int or not 0 < abs(source) <= 2147483647:
        return None
    try:
        if source < 0:
            return await load_feed(session, source)
        _, canary = await authorized_trend(session, db_user, source)
        if canary is None:
            return await load_bound_public_trend(session, source)
    except HTTPException:
        pass
    return None


async def repeat_owned_generation(call: CallbackQuery, session, state: FSMContext, generation, db_user) -> None:
    if (generation is None or generation.user_id != db_user.id
            or generation.model != "happywan" or generation.status != GenerationStatus.done
            or not isinstance(call.message, Message) or call.message.chat.type != ChatType.PRIVATE):
        await call.answer("Рецепт HappyWan недоступен.", show_alert=True)
        return
    recipe = own_repeat_recipe(generation, db_user.id)
    if recipe:
        await call.answer()
        draft, prompt_text = recipe
        await _start(call.message, session, state, draft=draft, prompt_text=prompt_text)
        return
    bound = await _curated_repeat_bound(session, db_user, generation)
    if bound is None:
        await call.answer("Рецепт HappyWan недоступен.", show_alert=True)
        return
    from api.happywan_trend_public import _restore_owned_inputs

    try:
        restored = await _restore_owned_inputs(
            session, bound, owner_id=db_user.id, generation_id=generation.id,
            include_options=bound.trend_id < 0,
        )
    except (HTTPException, ValueError):
        await call.answer("Рецепт HappyWan недоступен. Открой исходную работу заново.", show_alert=True)
        return
    if bound.trend_id > 0:
        restored = {"reader_assets": restored}
    await _start_curated(call, state, db_user, bound, restored=restored)


async def repeat_feed_generation(call: CallbackQuery, session, state: FSMContext, generation, db_user) -> None:
    if (generation is None or generation.model != "happywan"
            or not isinstance(call.message, Message) or call.message.chat.type != ChatType.PRIVATE):
        await call.answer("Эта работа больше недоступна для повтора.", show_alert=True)
        return
    # Public replay always respects the current publication revision. Private
    # author inputs may only be restored through the owner's history.
    bound = await _curated_repeat_bound(session, db_user, generation, public_only=True)
    if bound is not None:
        await _start_curated(call, state, db_user, bound)
        return
    if own_repeat_recipe(generation, db_user.id):
        await repeat_owned_generation(call, session, state, generation, db_user)
        return
    await call.answer("Эта работа больше недоступна для повтора.", show_alert=True)


async def with_repeat_entry(markup: InlineKeyboardMarkup, call: CallbackQuery, session, db_user, generation):
    """Telegram repeat buttons open a native composer, not the web Studio."""
    if (generation is None or generation.model != "happywan"
            or getattr(getattr(call.message, "chat", None), "type", None) != ChatType.PRIVATE
            or not await happywan_is_open(session)):
        return markup
    public = bool(getattr(generation, "is_public_feed", False))
    if own_repeat_recipe(generation, db_user.id):
        prefix = "hw:feed:" if public else "hw:repeat:"
        return add_entry(markup, InlineKeyboardButton(
            text="HappyWan · Повторить", callback_data=f"{prefix}{generation.id}",
        ))
    bound = await _curated_repeat_bound(session, db_user, generation, public_only=public)
    if bound is not None:
        prefix = "hw:feed:" if public else "hw:repeat:"
        return add_entry(markup, InlineKeyboardButton(
            text="HappyWan · Повторить", callback_data=f"{prefix}{generation.id}",
        ))
    return markup


@router.callback_query(F.data.startswith("hw:feed:"), F.message.chat.type == ChatType.PRIVATE)
@router.callback_query(F.data.startswith("hw:repeat:"), F.message.chat.type == ChatType.PRIVATE)
async def repeat_public_own_happywan(call: CallbackQuery, session, db_user, state: FSMContext) -> None:
    raw = (call.data or "").rsplit(":", 1)[-1]
    if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) <= 2147483647:
        await call.answer("Кнопка устарела.", show_alert=True)
        return
    if (call.data or "").startswith("hw:repeat:"):
        gen = await repo.get_generation_by_id(session, int(raw))
        await repeat_owned_generation(call, session, state, gen, db_user)
    else:
        gen = await repo.get_public_feed_generation(session, int(raw))
        await repeat_feed_generation(call, session, state, gen, db_user)


async def _start_curated(call, state, db_user, bound, *, restored=None) -> None:
    if not isinstance(call.message, Message) or call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Повтор доступен в личном чате.", show_alert=True)
        return
    restored = restored or {}
    await call.answer()
    await state.clear()
    await state.set_state(HappyWanFSM.curated)
    await state.set_data({
        "source": bound.trend_id, "revision": bound.revision, "owner_id": db_user.id,
        "public_recipe": bound.recipe.public(), "reader_assets": restored.get("reader_assets", {}),
        "options": restored.get("options", {}), "intent": str(uuid4()), "quote": None,
    })
    logger.info("HappyWan native repeat opened user_id=%s source=%s revision=%s",
                db_user.id, bound.trend_id, bound.revision)
    await _show_curated(call.message, await state.get_data())


def _curated_keyboard(data) -> InlineKeyboardMarkup:
    recipe = data["public_recipe"]
    rows = []
    if data["source"] < 0:
        rows.append([InlineKeyboardButton(text=value, callback_data=f"hwc:res:{value}")
                     for value in ("480p", "720p", "1080p")])
        if recipe["scenario"] != "edit":
            rows.append([InlineKeyboardButton(text="− 1 сек.", callback_data="hwc:seconds:-1"),
                         InlineKeyboardButton(text="+ 1 сек.", callback_data="hwc:seconds:1")])
            rows.append([InlineKeyboardButton(text=value, callback_data=f"hwc:ratio:{value}")
                         for value in ("9:16", "16:9", "1:1", "adaptive")])
            rows.append([InlineKeyboardButton(text=value, callback_data=f"hwc:ratio:{value}")
                         for value in ("4:3", "3:4", "21:9")])
        rows.append([InlineKeyboardButton(text="Звук вкл/выкл", callback_data="hwc:audio")])
    if data["reader_assets"]:
        rows.append([InlineKeyboardButton(text="Заменить мои материалы", callback_data="hwc:clear")])
    rows.extend([
        [InlineKeyboardButton(text="Проверить цену", callback_data="hwc:quote")],
        [InlineKeyboardButton(text="Отмена", callback_data="hwc:cancel")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_curated(message: Message, data: dict) -> None:
    recipe = {**data["public_recipe"], **data["options"]}
    labels = {"image": "Фото", "video": "Видео", "audio": "Аудио"}
    details = []
    for kind, label in labels.items():
        slots = [slot for slot in recipe["slots"] if slot["kind"] == kind and slot["replaceable"]]
        if slots:
            uploaded = sum(slot["id"] in data["reader_assets"] for slot in slots)
            required = sum(slot["required"] and slot["id"] not in data["reader_assets"] for slot in slots)
            details.append(f"{label}: {uploaded}/{len(slots)} · ещё обязательно: {required}")
    duration = "как у исходного видео" if recipe["scenario"] == "edit" else f'{recipe["duration"]} сек.'
    ratio = recipe.get("aspect_ratio") or "авто"
    sound = "со звуком" if recipe["generate_audio"] else "без звука"
    text = (f'🎬 Повторить видео · HappyWan\n{recipe["resolution"]} · {duration} · {ratio} · {sound}\n\n'
            "Используем исходный рецепт автора, не раскрывая его промпт.")
    if details:
        text += "\nПришли свои материалы прямо в чат:\n" + "\n".join(details)
    else:
        text += "\nДополнительные материалы не требуются."
    if data["source"] < 0:
        text += "\nМожно написать свои пожелания к видео (или −, чтобы очистить)."
    if recipe.get("personalization"):
        text += "\nТвои пожелания сохранены."
    text += "\n\nПроверь цену перед запуском. Без подтверждения ничего не списывается."
    await message.answer(text, reply_markup=_curated_keyboard(data), parse_mode=None)


def _curated_body(data):
    from api.happywan_trend_public import CheckoutBody

    return CheckoutBody(owner_id=data["owner_id"], revision=data["revision"],
                        reader_assets=data["reader_assets"],
                        options=data["options"] if data["source"] < 0 else None)


@router.callback_query(HappyWanFSM.curated, F.data.startswith("hwc:"))
async def curated_action(call: CallbackQuery, session, db_user, state: FSMContext) -> None:
    from api.happywan_trend_public import ConfirmBody, admit_happywan_trend, quote_happywan_trend

    await call.answer()
    if not isinstance(call.message, Message) or call.message.chat.type != ChatType.PRIVATE:
        return
    message = call.message
    data = await state.get_data()
    if data.get("owner_id") != db_user.id:
        await state.clear()
        await message.answer("Открой работу заново.")
        return
    choice = call.data or ""
    if choice == "hwc:cancel":
        await state.clear()
        await message.answer("Повтор отменён. Ничего не списано.")
        return
    if choice == "hwc:quote":
        await _update(state)
        data = await state.get_data()
        try:
            quote = await quote_happywan_trend(data["source"], _curated_body(data), session, db_user)
        except (HTTPException, ValueError) as exc:
            await message.answer(str(getattr(exc, "detail", "Проверь материалы и настройки.")), parse_mode=None)
            return
        text = f'Стоимость резерва: {quote["cost_credits"]:g} кр. · {quote["billable_seconds"]:g} сек.\n'
        text += "Неиспользованный резерв вернётся."
        if quote["can_run"]:
            await state.update_data(quote=quote["confirmation"])
            markup = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Подтвердить запуск", callback_data=f'hwc:go:{data["intent"]}')],
                [InlineKeyboardButton(text="Назад к настройкам", callback_data="hwc:settings")],
            ])
            await message.answer(text, reply_markup=markup, parse_mode=None)
        else:
            await message.answer(text + "\nНедостаточно кредитов.", reply_markup=_curated_keyboard(data))
        return
    if choice.startswith("hwc:go:"):
        if choice != f'hwc:go:{data["intent"]}' or not data.get("quote"):
            await message.answer("Параметры изменились. Снова проверь цену.")
            return
        try:
            body = ConfirmBody(**_curated_body(data).model_dump(), confirmation=data["quote"])
            result = await admit_happywan_trend(data["source"], body, session, db_user, surface="telegram")
        except (HTTPException, ValueError) as exc:
            await session.rollback()
            await _update(state)
            await message.answer(str(getattr(exc, "detail", "Не удалось поставить видео в очередь.")), parse_mode=None)
            return
        await state.clear()
        await message.answer(f'HappyWan №{result["task"]["id"]} в очереди. Бот пришлёт ролик по готовности.')
        return
    if choice == "hwc:settings":
        await _update(state)
        await _show_curated(message, await state.get_data())
        return
    if choice == "hwc:clear":
        await _update(state, reader_assets={})
    elif data["source"] < 0:
        options = dict(data["options"])
        current = {**data["public_recipe"], **options}
        value = choice.rsplit(":", 1)[-1]
        if choice.startswith("hwc:res:") and value in {"480p", "720p", "1080p"}:
            options["resolution"] = value
        elif choice.startswith("hwc:seconds:") and value in {"-1", "1"} and current["scenario"] != "edit":
            options["duration"] = min(45, max(2, (current["duration"] or 5) + int(value)))
        elif choice.startswith("hwc:ratio:") and value in {"adaptive", "1:1", "16:9", "9:16", "4:3", "3:4", "21:9"} and current["scenario"] != "edit":
            options["aspect_ratio"] = value
        elif choice == "hwc:audio":
            options["generate_audio"] = not current["generate_audio"]
        else:
            return
        await _update(state, options=options)
    else:
        return
    await _show_curated(message, await state.get_data())


@router.message(HappyWanFSM.curated, F.chat.type == ChatType.PRIVATE, F.text & ~F.text.startswith("/"))
async def curated_personalization(message: Message, state: FSMContext, db_user) -> None:
    data = await state.get_data()
    if data.get("owner_id") != db_user.id:
        return
    if data["source"] >= 0:
        await message.answer("У этого тренда настройки автора зафиксированы.", reply_markup=_curated_keyboard(data))
        return
    note = (message.text or "").strip()
    if len(note) > 500:
        await message.answer("Сократи пожелания до 500 символов.")
        return
    await _update(state, options={**data["options"], "personalization": "" if note in {"-", "−"} else note})
    await _show_curated(message, await state.get_data())


@router.message(HappyWanFSM.curated, F.chat.type == ChatType.PRIVATE, F.photo | F.video | F.audio | F.document | F.voice)
async def curated_upload(message: Message, state: FSMContext, session, db_user, bot: Bot) -> None:
    from fastapi import UploadFile

    from api.happywan_trend_public import upload_happywan_reader_asset

    data = await state.get_data()
    if data.get("owner_id") != db_user.id:
        return
    parsed = _telegram_media(message)
    if parsed is None:
        return
    media, filename, kind = parsed
    slot = next((slot for slot in data["public_recipe"]["slots"]
                 if slot["kind"] == kind and slot["replaceable"] and slot["id"] not in data["reader_assets"]), None)
    if slot is None:
        await message.answer("Для этого типа файла нет свободной позиции. Проверь материалы.",
                             reply_markup=_curated_keyboard(data))
        return
    if not 0 < (media.file_size or 0) <= MAX_ASSET_BYTES:
        await message.answer("Размер файла слишком большой.")
        return
    try:
        out = BytesIO()
        await bot.download(media, destination=out, timeout=60)
        out.seek(0)
        asset = await upload_happywan_reader_asset(
            data["source"], data["owner_id"], data["revision"], slot["id"],
            UploadFile(file=out, filename=filename), session, db_user,
        )
    except HTTPException as exc:
        await message.answer(str(exc.detail), parse_mode=None)
        return
    except Exception as exc:
        logger.info("HappyWan native repeat upload declined error_type=%s source=%s", type(exc).__name__, data["source"])
        await message.answer("Не удалось загрузить файл. Попробуй файл меньшего размера.")
        return
    await _update(state, reader_assets={**data["reader_assets"], slot["id"]: asset["asset_id"]})
    await _show_curated(message, await state.get_data())


def _body(data: dict, *, confirmed: float | None = None):
    from api.miniapp_routes import VideoGenRequest

    values = dict(data["draft"])
    if values["scenario"] == "text":
        for key in ("image_urls", "video_urls", "audio_urls"):
            values[key] = []
    elif values["scenario"] == "edit":
        values.pop("duration", None)
        values.pop("aspect_ratio", None)
    return VideoGenRequest(
        model="happywan", prompt=data.get("prompt", ""), happywan=HappyWanInput(**values),
        intent_id=data["intent"], quoted_credits=confirmed,
    )


async def _update(state: FSMContext, **changes) -> None:
    await state.update_data(intent=str(uuid4()), quote=None, **changes)


@router.callback_query(HappyWanFSM.compose, F.data.startswith("hw:"))
async def action(call: CallbackQuery, session, db_user, state: FSMContext) -> None:
    await call.answer()
    if not isinstance(call.message, Message):
        return
    message = call.message
    choice = call.data or ""
    if choice == "hw:cancel":
        await state.clear()
        await message.answer("Создание HappyWan отменено. Запрос не отправлен.")
        return
    data = await state.get_data()
    draft = dict(data["draft"])
    if choice.startswith("hw:mode:") and choice.rsplit(":", 1)[-1] in _MODES:
        draft["scenario"] = choice.rsplit(":", 1)[-1]
    elif choice.startswith("hw:res:") and choice.rsplit(":", 1)[-1] in {"480p", "720p", "1080p"}:
        draft["resolution"] = choice.rsplit(":", 1)[-1]
    elif choice == "hw:audio":
        draft["generate_audio"] = not draft["generate_audio"]
    elif choice == "hw:quote":
        try:
            body = _body(data)
            quote = await happywan_quote_response(body, body.prompt, session, db_user)
        except (HTTPException, ValueError) as exc:
            await message.answer(str(getattr(exc, "detail", "Проверь промпт и настройки HappyWan.")), parse_mode=None)
            return
        await state.update_data(quote=quote["cost_credits"])
        title = f'Резерв: {quote["cost_credits"]:g} кр. · {quote["billable_seconds"]:g} сек.\n'
        title += 'Учитываются выход и входные видео. Неиспользованный резерв вернётся.'
        if quote["can_run"]:
            reply = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Подтвердить запуск", callback_data=f'hw:go:{data["intent"]}')
            ]])
            await message.answer(title, reply_markup=reply, parse_mode=None)
        else:
            await message.answer(title + "\nНедостаточно кредитов.", parse_mode=None)
        return
    elif choice.startswith("hw:go:"):
        if choice != f'hw:go:{data["intent"]}' or data.get("quote") is None:
            await message.answer("Параметры изменились. Снова проверь цену.")
            return
        try:
            from api.miniapp_routes import MAX_CONCURRENT

            body = _body(data, confirmed=data["quote"])
            gen = await create_happywan_job(
                body, body.prompt, session, db_user, surface="telegram", max_active=MAX_CONCURRENT,
            )
        except (HTTPException, ValueError) as exc:
            await session.rollback()
            await message.answer(str(getattr(exc, "detail", "Не удалось поставить HappyWan в очередь.")), parse_mode=None)
            return
        await state.clear()
        await message.answer(f"HappyWan №{gen.id} в очереди. Бот пришлёт ролик по готовности.")
        return
    else:
        return
    await _update(state, draft=draft)
    await _show(message, await state.get_data())


@router.message(HappyWanFSM.compose, Command("hwseconds", "hwratio"))
async def control(message: Message, command: CommandObject, state: FSMContext) -> None:
    data = await state.get_data()
    draft = dict(data["draft"])
    value = (command.args or "").strip()
    if command.command.lower() == "hwseconds" and value.isascii() and value.isdigit() and len(value) <= 2 and 2 <= int(value) <= 45:
        draft["duration"] = int(value)
    elif command.command.lower() == "hwratio" and value in {"adaptive", "1:1", "16:9", "9:16", "4:3", "3:4", "21:9"}:
        draft["aspect_ratio"] = value
    else:
        await message.answer("Длительность 2–45 с, формат: adaptive, 1:1, 16:9, 9:16, 4:3, 3:4 или 21:9.")
        return
    await _update(state, draft=draft)
    await _show(message, await state.get_data())


@router.message(HappyWanFSM.compose, F.text & ~F.text.startswith("/"))
async def prompt(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text or len(text) > 20_000:
        await message.answer("Напиши промпт до 20 000 символов.")
        return
    await _update(state, prompt=text)
    await message.answer("Промпт сохранён.", reply_markup=_keyboard())


def _telegram_media(message: Message):
    if message.photo:
        media, filename, kind = message.photo[-1], "photo.jpg", "image"
    elif message.video:
        media, filename, kind = message.video, message.video.file_name or "video.mp4", "video"
    elif message.audio or message.voice:
        media = message.audio or message.voice
        filename, kind = getattr(media, "file_name", None) or ("audio.ogg" if message.voice else "audio.mp3"), "audio"
    elif message.document:
        media, filename = message.document, message.document.file_name or ""
        kind = EXTENSIONS.get(Path(filename).suffix.lower(), (message.document.mime_type or "").split("/", 1)[0])
    else:
        return None
    return media, filename, kind


@router.message(HappyWanFSM.compose, F.photo | F.video | F.audio | F.document | F.voice)
async def upload(message: Message, state: FSMContext, session, db_user, bot: Bot) -> None:
    if not await happywan_is_open(session):
        await message.answer("HappyWan пока недоступен.")
        return
    data = await state.get_data()
    draft = dict(data["draft"])
    if draft["scenario"] == "text":
        await message.answer("Сначала выбери PRO-режим для файлов.", reply_markup=_keyboard())
        return
    parsed = _telegram_media(message)
    if parsed is None:
        return
    media, filename, kind = parsed
    if kind not in _LIMITS:
        await message.answer("Поддерживаются только фото, видео и аудио.")
        return
    field = kind + "_urls"
    refs = draft[field]
    if len(refs) >= _LIMITS[kind] or not 0 < (media.file_size or 0) <= MAX_ASSET_BYTES:
        await message.answer("Достигнут лимит файлов или размер файла слишком большой.")
        return
    try:
        # Production Telegram File API can have a lower download ceiling than
        # shared web upload. Do not retry or charge if Telegram rejects size.
        out = BytesIO()
        await bot.download(media, destination=out, timeout=60)
        asset = await store_happywan_asset(out.getvalue(), filename, user_id=db_user.id)
        if asset["kind"] != kind:
            raise ValueError("Тип файла отличается от выбранного.")
    except Exception as exc:
        logger.info("HappyWan Telegram upload declined error_type=%s", type(exc).__name__)
        await message.answer("Не удалось загрузить файл через Telegram. Для больших файлов используй Mini App.")
        return
    draft[field] = [*refs, asset["url"]]
    await _update(state, draft=draft)
    token = {"image": "Image", "video": "Video", "audio": "Audio"}[kind]
    await message.answer(f"Материал сохранён: @{token} {len(refs) + 1}", reply_markup=_keyboard())
