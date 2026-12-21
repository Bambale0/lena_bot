from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.config import settings


def happywan_repeat_buttons(gen_id: int, *, bot_url: str | None = None) -> tuple[InlineKeyboardButton, InlineKeyboardButton]:
    bot = InlineKeyboardButton(text="Повторить в боте", url=bot_url) if bot_url else InlineKeyboardButton(
        text="Повторить в боте", callback_data=f"hw:feed:{gen_id}",
    )
    miniapp = InlineKeyboardButton(
        text="Повторить в приложении",
        web_app=WebAppInfo(url=f"{settings.WEB_PUBLIC_URL.rstrip('/')}/app?remix={gen_id}"),
    )
    return bot, miniapp


def feed_card_kb(
    gen_id: int,
    *,
    index: int,
    source: str = "feed",
    has_next: bool = True,
    can_delete: bool = False,
    can_repeat: bool = True,
    happywan: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="❤️", callback_data=f"feed:like:{gen_id}:{source}:{index}"),
        InlineKeyboardButton(text="📤", callback_data=f"feed:share:{gen_id}"),
        InlineKeyboardButton(
            text="➡️",
            callback_data=f"feed:next:{source}:{index + 1}" if has_next else f"feed:next:{source}:0",
        ),
    )
    if can_repeat and happywan:
        for button in happywan_repeat_buttons(gen_id):
            builder.row(button)
    elif can_repeat:
        builder.row(
            InlineKeyboardButton(
                text="✨ Повторить со своим фото",
                web_app=WebAppInfo(url=f"{settings.WEB_PUBLIC_URL.rstrip('/')}/app?remix={gen_id}"),
            ),
        )
        builder.row(
            InlineKeyboardButton(text="💬 Повторить в чате", callback_data=f"feed:use:{gen_id}"),
        )
    if can_delete:
        builder.row(
            InlineKeyboardButton(text="🗑 Удалить из ленты", callback_data=f"feed:remove:{gen_id}:{source}:{index}"),
        )
    builder.row(
        InlineKeyboardButton(text="📚 Библиотека промптов", callback_data="menu:prompts"),
        InlineKeyboardButton(text="🏠 Главная", callback_data="menu:main"),
    )
    return builder.as_markup()


def empty_feed_kb(*, top_day: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🎨 Создать изображение", callback_data="menu:image"))
    builder.row(InlineKeyboardButton(text="📚 Библиотека промптов", callback_data="menu:prompts"))
    builder.row(InlineKeyboardButton(text="🏠 Главная", callback_data="menu:main"))
    return builder.as_markup()


def get_generation_result_keyboard(generation_id: int) -> InlineKeyboardMarkup:
    """Buttons shown directly under generated media."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="✨ Ремикс", callback_data=f"feed:remix:{generation_id}"),
        InlineKeyboardButton(text="📚 В библиотеку", callback_data=f"feed:publish:{generation_id}"),
    )
    builder.row(
        InlineKeyboardButton(text="🔁 Ещё вариант", callback_data=f"feed:again:{generation_id}"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="menu:main"),
    )
    return builder.as_markup()
