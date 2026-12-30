"""One-shot publication of an already-public APIX image or video to a Telegram channel."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import subprocess
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from aiogram import Bot, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from api.public_files import local_upload_path_from_url
from bot.utils.deep_links import build_start_payload
from bot.utils.feed_media import canonical_generation_result_url
from bot.utils.telegram_media import local_media_path
from db import repository as repo
from db.models import GenerationType, User

router = Router(name="channel_share")
logger = logging.getLogger(__name__)
TTL = 600
TOKEN = re.compile(r"[0-9a-f]{32}")
EDIT_PROMPT = "✏️ Ответьте на это сообщение новой подписью (до 1024 символов)."
EXPIRED = "Черновик истёк или уже обработан. Нажмите «Поделиться с кнопкой» заново."
NEED_RIGHTS = "Вы и бот должны иметь право публикации в канале. Добавьте APIX администратором и выберите канал заново."
DEFAULT_CAPTION = "Создано в APIX ✨\nПовторите эту работу со своими материалами."


def repeat_markup(username: str, generation_id: int, referral_code: str | None) -> InlineKeyboardMarkup:
    name = str(username or "").lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{3,32}", name) or not 0 < generation_id < 10**18:
        raise ValueError("Invalid repeat target")
    ref = str(referral_code or "")
    # A bare startapp link only works when Telegram has a Main Mini App
    # configured. A bot start link reliably routes to the exact public feed
    # card, whose repeat actions support both the Mini App and the chat.
    payload = build_start_payload(
        ref_code=ref if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", ref) else None,
        target_kind="feed",
        target_id=generation_id,
    )
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💫 Повторить ↗", url=f"https://t.me/{name}?start={payload}", style="danger"),
    ]])


def channel_share_button(generation_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton(text="📤 Поделиться с кнопкой", callback_data=f"cs:begin:{generation_id}")


def _private_message(message: Message, tg_id: int) -> bool:
    return bool(message.chat.type == "private" and message.chat.id == tg_id)


def _private_callback(call: CallbackQuery) -> bool:
    message = call.message
    return bool(
        isinstance(message, Message)
        and _private_message(message, call.from_user.id)
        and message.from_user and message.from_user.id == call.bot.id
        and any(button.callback_data == call.data for row in
                (message.reply_markup.inline_keyboard if message.reply_markup else []) for button in row)
    )


def _key(owner: int, step: str, token: str | int) -> str:
    return f"apix:channel-share:v1:{owner}:{step}:{token}"


async def _store(state: FSMContext, owner: int, step: str, token: str | int, draft: dict) -> bool:
    try:
        return bool(await asyncio.wait_for(
            state.storage.redis.set(_key(owner, step, token), json.dumps(draft), ex=TTL), timeout=2,
        ))
    except (AttributeError, OSError, TimeoutError, RedisError):
        return False


async def _read(state: FSMContext, owner: int, step: str, token: str | int, *, take: bool) -> dict | None:
    try:
        redis = state.storage.redis
        raw = await asyncio.wait_for(
            (redis.getdel if take else redis.get)(_key(owner, step, token)), timeout=2,
        )
        result = json.loads(raw) if raw else None
        return result if isinstance(result, dict) else None
    except (AttributeError, OSError, TimeoutError, ValueError, RedisError):
        return None


async def _load(state: FSMContext, owner: int, step: str, token: str | int) -> dict | None:
    return await _read(state, owner, step, token, take=False)


async def _take(state: FSMContext, owner: int, step: str, token: str | int) -> dict | None:
    return await _read(state, owner, step, token, take=True)


def _media_kind(gen) -> str | None:
    return {GenerationType.image: "photo", GenerationType.video: "video"}.get(gen.gen_type)


async def _public_draft(session: AsyncSession, generation_id: int) -> dict | None:
    gen = await repo.get_public_feed_generation(session, generation_id)
    if gen is None or not (medium := _media_kind(gen)):
        return None
    source = canonical_generation_result_url(gen)
    if not source:
        return None
    # Pure server-owned published URL; never receive a media URL from a callback.
    return {"generation_id": generation_id, "medium": medium, "source_url": source, "caption": DEFAULT_CAPTION}


async def _live(session: AsyncSession, draft: dict) -> bool:
    fresh = await _public_draft(session, draft["generation_id"])
    return bool(fresh and fresh["medium"] == draft["medium"] and fresh["source_url"] == draft["source_url"])


def _post_right(member) -> bool:
    return member.status == "creator" or (
        member.status == "administrator" and bool(getattr(member, "can_post_messages", False))
    )


async def _can_publish(bot: Bot, owner: int, channel_id: int) -> bool:
    try:
        if not _post_right(await bot.get_chat_member(channel_id, bot.id)):
            return False
        if not _post_right(await bot.get_chat_member(channel_id, owner)):
            return False
        chat = await bot.get_chat(channel_id)
        return chat.id == channel_id and chat.type == "channel"
    except (TelegramAPIError, TimeoutError, OSError):
        return False


def _dimensions(width, height) -> dict[str, int]:
    if type(width) is int and type(height) is int and 0 < width <= 16384 and 0 < height <= 16384:
        return {"width": width, "height": height}
    return {}


def video_geometry(path: Path) -> dict[str, int]:
    """Probe the published local file, not its cover or requested generation ratio."""
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation",
             "-of", "json", str(path)], capture_output=True, text=True, timeout=10, check=True,
        )
        data = json.loads(probe.stdout)["streams"][0]
        width, height = int(data["width"]), int(data["height"])
        sar = str(data.get("sample_aspect_ratio") or "1:1")
        if ":" in sar and sar != "N/A":
            n, d = (int(i) for i in sar.split(":", 1))
            if n > 0 and d > 0:
                width = round(width * n / d)
        rotation = (data.get("tags") or {}).get("rotate")
        if rotation is None:
            rotation = next((i["rotation"] for i in data.get("side_data_list", []) if "rotation" in i), 0)
        if int(float(rotation or 0)) % 180 == 90:
            width, height = height, width
        return _dimensions(width, height)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, subprocess.SubprocessError):
        return {}


async def _preview_media(draft: dict):
    source = draft["source_url"]
    is_video = draft["medium"] == "video"
    if draft.get("file_id"):
        return draft["file_id"], _dimensions(draft.get("width"), draft.get("height"))
    path = local_media_path(source, max_bytes=50_000_000 if is_video else 10 * 1024 * 1024)
    if path:
        return FSInputFile(path), await asyncio.to_thread(video_geometry, path) if is_video else {}
    if local_upload_path_from_url(source) is not None:
        raise ValueError("Published file unavailable or too large")
    split = urlsplit(source)
    if split.scheme != "https" or not split.hostname or split.username or split.password:
        raise ValueError("Invalid published media")
    # Telegram may fetch the already-published HTTPS URL. We never fetch arbitrary URLs.
    return source, {}


async def offer_channel_share(message: Message, session: AsyncSession, state: FSMContext, owner: int, generation_id: int) -> bool:
    if not _private_message(message, owner) or not 0 < generation_id < 10**18:
        return False
    draft = await _public_draft(session, generation_id)
    if not draft:
        return False
    request_id = 1 + secrets.randbelow(2**31 - 1)
    if not await _store(state, owner, "pick", request_id, draft):
        return False
    await message.answer(
        "Выберите свой Telegram-канал. APIX должен быть его администратором с правом публикации. "
        "Сначала будет предпросмотр; без подтверждения пост не отправится.",
        parse_mode=None,
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(
            text="Выбрать канал", request_chat=KeyboardButtonRequestChat(
                request_id=request_id, chat_is_channel=True, bot_is_member=True,
            ),
        )]], resize_keyboard=True, one_time_keyboard=True),
    )
    return True


@router.callback_query(F.data.startswith("cs:begin:"))
async def begin_share(call: CallbackQuery, session: AsyncSession, state: FSMContext, db_user: User) -> None:
    if not _private_callback(call):
        await call.answer()
        return
    raw = str(call.data).removeprefix("cs:begin:")
    if not re.fullmatch(r"[0-9]{1,18}", raw):
        await call.answer(EXPIRED, show_alert=True)
        return
    if not await offer_channel_share(call.message, session, state, int(db_user.tg_id), int(raw)):
        await call.answer("Публикация недоступна. Откройте готовую работу из ленты.", show_alert=True)
        return
    await call.answer()


async def _preview(message: Message, session: AsyncSession, state: FSMContext, db_user: User, draft: dict) -> None:
    owner = int(db_user.tg_id)
    if not await _live(session, draft):
        await message.answer(EXPIRED)
        return
    try:
        media, geometry = await _preview_media(draft)
        kwargs = dict(chat_id=owner, caption=draft["caption"], parse_mode=None)
        if draft["medium"] == "video":
            result = await asyncio.wait_for(message.bot.send_video(
                video=media, supports_streaming=True, **geometry, **kwargs,
            ), timeout=90)
            item = result.video
            geometry = geometry or _dimensions(getattr(item, "width", None), getattr(item, "height", None))
        else:
            result = await asyncio.wait_for(message.bot.send_photo(photo=media, **kwargs), timeout=90)
            item = (result.photo or [None])[-1]
        if not item or not item.file_id:
            raise ValueError("Telegram did not return media")
        token = uuid4().hex
        saved = {**draft, "file_id": item.file_id, **geometry}
        if not await _store(state, owner, "send", token, saved):
            raise OSError("Preview not saved")
        me = await message.bot.get_me()
        markup = repeat_markup(me.username, draft["generation_id"], db_user.referral_code)
        markup.inline_keyboard.extend([
            [InlineKeyboardButton(text="✏️ Изменить текст", callback_data=f"cs:edit:{token}")],
            [InlineKeyboardButton(text="Опубликовать", callback_data=f"cs:send:{token}", style="success"),
             InlineKeyboardButton(text="Отмена", callback_data=f"cs:cancel:{token}")],
        ])
        await result.edit_reply_markup(reply_markup=markup)
    except (TelegramAPIError, OSError, TimeoutError, ValueError) as exc:
        logger.info("Channel share preview failed media=%s error=%s", draft["medium"], type(exc).__name__)
        await message.answer("Не удалось подготовить предпросмотр. В канал ничего не отправлено.")


@router.message(F.chat_shared, F.chat.type == "private")
async def channel_selected(message: Message, session: AsyncSession, state: FSMContext, db_user: User) -> None:
    owner = int(db_user.tg_id)
    selected = message.chat_shared
    draft = await _take(state, owner, "pick", selected.request_id)
    if not draft:
        await message.answer(EXPIRED, reply_markup=ReplyKeyboardRemove())
        return
    if not await _can_publish(message.bot, owner, selected.chat_id):
        await message.answer(NEED_RIGHTS, reply_markup=ReplyKeyboardRemove())
        return
    await message.answer("Предпросмотр. Проверьте фото или видео и подпись.", reply_markup=ReplyKeyboardRemove())
    await _preview(message, session, state, db_user, {**draft, "channel_id": selected.chat_id})


def _callback_token(call: CallbackQuery, action: str) -> str | None:
    token = str(call.data or "").removeprefix(f"cs:{action}:")
    return token if _private_callback(call) and TOKEN.fullmatch(token) else None


@router.callback_query(F.data.startswith("cs:cancel:"))
async def cancel_share(call: CallbackQuery, state: FSMContext, db_user: User) -> None:
    token = _callback_token(call, "cancel")
    draft = await _take(state, int(db_user.tg_id), "send", token) if token else None
    await call.answer("Публикация отменена" if draft else EXPIRED, show_alert=not bool(draft))


@router.callback_query(F.data.startswith("cs:edit:"))
async def edit_share(call: CallbackQuery, state: FSMContext, db_user: User) -> None:
    token = _callback_token(call, "edit")
    draft = await _take(state, int(db_user.tg_id), "send", token) if token else None
    if not draft:
        await call.answer(EXPIRED, show_alert=True)
        return
    await call.answer()
    prompt = await call.message.answer(EDIT_PROMPT, parse_mode=None, reply_markup=ForceReply(selective=True))
    if not await _store(state, int(db_user.tg_id), "edit", prompt.message_id, draft):
        await call.message.answer(EXPIRED)


@router.message(F.chat.type == "private", F.reply_to_message.text == EDIT_PROMPT, F.text)
async def edited_caption(message: Message, session: AsyncSession, state: FSMContext, db_user: User) -> None:
    reply = message.reply_to_message
    if not reply.from_user or reply.from_user.id != message.bot.id:
        return
    owner = int(db_user.tg_id)
    text = (message.text or "").strip()
    if not text or len(text.encode("utf-16-le")) // 2 > 1024:
        await message.answer("Подпись должна содержать от 1 до 1024 символов. Ответьте на исходное сообщение.")
        return
    draft = await _take(state, owner, "edit", reply.message_id)
    if not draft:
        await message.answer(EXPIRED)
        return
    await _preview(message, session, state, db_user, {**draft, "caption": text})


@router.callback_query(F.data.startswith("cs:send:"))
async def confirm_share(call: CallbackQuery, session: AsyncSession, db_user: User, state: FSMContext) -> None:
    token = _callback_token(call, "send")
    owner = int(db_user.tg_id)
    draft = await _load(state, owner, "send", token) if token else None
    if not draft or not draft.get("file_id") or not await _live(session, draft):
        await call.answer(EXPIRED, show_alert=True)
        return
    if not await _can_publish(call.bot, owner, draft["channel_id"]):
        await call.answer(NEED_RIGHTS, show_alert=True)
        return
    claimed = await _take(state, owner, "send", token)
    if claimed != draft:
        await call.answer(EXPIRED, show_alert=True)
        return
    # Never retry a channel send after an ambiguous response.
    await call.answer("Публикую пост")
    try:
        me = await call.bot.get_me()
        kwargs = dict(chat_id=draft["channel_id"], caption=draft["caption"], parse_mode=None,
                      allow_paid_broadcast=False,
                      reply_markup=repeat_markup(me.username, draft["generation_id"], db_user.referral_code))
        if draft["medium"] == "video":
            await asyncio.wait_for(call.bot.send_video(
                video=draft["file_id"], supports_streaming=True,
                **_dimensions(draft.get("width"), draft.get("height")), **kwargs,
            ), timeout=90)
        else:
            await asyncio.wait_for(call.bot.send_photo(photo=draft["file_id"], **kwargs), timeout=90)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
        await call.message.answer("Telegram отклонил публикацию. Проверьте права и начните заново.")
        return
    except (TelegramAPIError, OSError, TimeoutError, ValueError) as exc:
        logger.warning("Channel share delivery outcome unknown media=%s error=%s", draft["medium"], type(exc).__name__)
        await call.message.answer("Telegram не подтвердил отправку. Проверьте канал: пост мог появиться.")
        return
    await call.message.answer("✅ Опубликовано. Кнопка «Повторить» находится под постом.")
    try:
        await repo.increment_feed_share(session, draft["generation_id"])
    except Exception:
        logger.info("Channel share delivered; engagement update failed")
