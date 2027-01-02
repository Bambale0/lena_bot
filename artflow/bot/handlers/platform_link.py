"""Private Telegram proof for a MAX-initiated existing-account link."""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from api.internal_identity import claim_by_tg, confirm_by_tg
from core.config import settings

router = Router(name="platform_link")


def _private(message, tg_user):
    return bool(message and message.chat.type == "private" and tg_user and
                tg_user.id > 0 and message.chat.id == tg_user.id)


@router.message(Command("link"))
async def link_command(message: Message, command: CommandObject, session, db_user):
    if not _private(message, message.from_user):
        return
    if not settings.APIX_INTERNAL_LINK_ENABLED or not db_user or db_user.is_banned:
        await message.answer("Привязка сейчас недоступна.")
        return
    challenge_id = await claim_by_tg(session, db_user.id, (command.args or "").strip())
    if not challenge_id:
        await message.answer("Код недействителен или привязка недоступна. Начните заново в MAX.")
        return
    await message.answer(
        "Подтвердите привязку текущего аккаунта APIX к MAX только если сами начали её в MAX. "
        "После этого потребуется ещё одно подтверждение в MAX. Баланс и история остаются здесь.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Подтвердить привязку", callback_data=f"apix_link:{challenge_id}")]]),
    )


@router.callback_query(F.data.startswith("apix_link:"))
async def link_confirm(call: CallbackQuery, session, db_user):
    if not _private(call.message, call.from_user):
        await call.answer("Действие недоступно.", show_alert=True)
        return
    if not db_user or db_user.is_banned or not await confirm_by_tg(session, db_user.id, (call.data or "")[10:]):
        await call.answer("Код недействителен или привязка недоступна.", show_alert=True)
        return
    await call.answer("Подтверждено.")
    if isinstance(call.message, Message):
        await call.message.answer("Теперь подтвердите привязку в MAX.")
