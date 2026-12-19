from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.config import settings
from db.models import PricePlan

RUB_TO_USDT = 90.0


def _fmt_amount(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _plan_list_price(plan: PricePlan) -> str:
    rub = f"{_fmt_amount(plan.price_rub)}₽"
    if not settings.TRIBUTE_API_KEY:
        return rub
    from payments import tribute

    usd = tribute.digital_product_price_text(plan)
    return f"{rub} | {usd}" if usd else rub


def topup_kb(plans: list[PricePlan], lang: str = "ru") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    for plan in plans:
        builder.row(
            InlineKeyboardButton(
                text=f"💳 {plan.label} — {int(plan.credits) if float(plan.credits).is_integer() else _fmt_amount(plan.credits)} 💋 · {_plan_list_price(plan)}",
                callback_data=f"topup:plan:{plan.key}",
            )
        )

    # Package buttons already show RUB | USD and open provider choice.
    # Keep legacy topup:tribute/topup:rub handlers for old Telegram messages only.
    if settings.CRYPTOBOT_TOKEN:
        builder.row(
            InlineKeyboardButton(
                text="🪙 Крипта" if lang == "ru" else "🪙 Crypto",
                callback_data="topup:crypto",
            )
        )
    if settings.lava_is_enabled():
        builder.row(InlineKeyboardButton(text="💸 Lava", callback_data="topup:lava"))
    builder.row(
        InlineKeyboardButton(text="🎟 Ввести промокод", callback_data="promo:enter"),
    )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню" if lang == "ru" else "🏠 Home", callback_data="menu:main"))
    return builder.as_markup()



def plan_payment_methods_kb(plan: PricePlan, lang: str = "ru") -> InlineKeyboardMarkup:
    """Payment methods for a package chosen from the main top-up list."""
    from payments import tribute

    builder = InlineKeyboardBuilder()
    back_text = "← " + ("Назад" if lang == "ru" else "Back")

    if settings.TBANK_TERMINAL_KEY and settings.TBANK_PASSWORD:
        builder.row(
            InlineKeyboardButton(
                text="💳 Карта | СБП" if lang == "ru" else "💳 Card | SBP",
                callback_data=f"topup:rub:{plan.key}",
            )
        )
    if settings.TRIBUTE_API_KEY and tribute.digital_product_for_plan(plan) is not None:
        price_text = tribute.digital_product_price_text(plan)
        label = f"💵 USD · {price_text}" if price_text else "💵 USD"
        builder.row(InlineKeyboardButton(text=label, callback_data=f"topup:tribute_plan:{plan.key}"))
    if settings.CRYPTOBOT_TOKEN:
        builder.row(
            InlineKeyboardButton(
                text="🪙 CryptoBot",
                callback_data=f"topup:crypto_plan:{plan.key}",
            )
        )
    if settings.lava_is_enabled() and settings.lava_offer_id_for_plan(plan.key):
        builder.row(InlineKeyboardButton(text="💸 Lava", callback_data=f"topup:lava_plan:{plan.key}"))

    builder.row(InlineKeyboardButton(text=back_text, callback_data="menu:topup"))
    return builder.as_markup()

def rub_methods_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    back_text = "← " + ("Назад" if lang == "ru" else "Back")
    builder.row(
        InlineKeyboardButton(
            text="💳 " + ("Карта | СБП" if lang == "ru" else "Card | SBP"),
            callback_data="topup:tbank",
        )
    )
    if settings.TRIBUTE_API_KEY:
        builder.row(InlineKeyboardButton(text="💵 USD", callback_data="topup:tribute"))
    if settings.lava_is_enabled():
        builder.row(InlineKeyboardButton(text="💸 Lava", callback_data="topup:lava"))
    builder.row(InlineKeyboardButton(text=back_text, callback_data="menu:topup"))
    return builder.as_markup()


def rub_plans_kb(plans: list[PricePlan], lang: str = "ru") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    back_text = "← " + ("Назад" if lang == "ru" else "Back")
    for plan in plans:
        builder.row(
            InlineKeyboardButton(
                text=f"💳 {plan.label} — {int(plan.credits) if float(plan.credits).is_integer() else _fmt_amount(plan.credits)} 💋 · {_fmt_amount(plan.price_rub)}₽",
                callback_data=f"topup:rub:{plan.key}",
            )
        )
    builder.row(InlineKeyboardButton(text=back_text, callback_data="topup:rub"))
    return builder.as_markup()


def crypto_plans_kb(plans: list[PricePlan], lang: str = "ru", currency: str = "usdt") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    back_text = "← " + ("Назад" if lang == "ru" else "Back")
    for plan in plans:
        amount = plan.price_rub / RUB_TO_USDT
        price_text = f"${_fmt_amount(amount)}" if currency == "usd" else f"{_fmt_amount(amount)} USDT"
        builder.row(
            InlineKeyboardButton(
                text=f"🌕 {plan.label} — {int(plan.credits) if float(plan.credits).is_integer() else _fmt_amount(plan.credits)} 💋 · {price_text}",
                callback_data=f"topup:crypto_plan:{plan.key}",
            )
        )
    builder.row(InlineKeyboardButton(text=back_text, callback_data="menu:topup"))
    return builder.as_markup()


def crypto_pay_kb(
    pay_url: str,
    external_id: str | None = None,
    lang: str = "ru",
    *,
    back_callback: str = "menu:topup",
    back_text: str | None = None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    back_text = back_text or ("← " + ("Назад" if lang == "ru" else "Back"))
    builder.row(InlineKeyboardButton(text="🌕 " + ("Оплатить в CryptoBot" if lang == "ru" else "Pay in CryptoBot"), url=pay_url))
    if external_id:
        builder.row(InlineKeyboardButton(text="✅ " + ("Проверить оплату" if lang == "ru" else "Check payment"), callback_data=f"topup:check:{external_id}"))
    builder.row(InlineKeyboardButton(text=back_text, callback_data=back_callback))
    return builder.as_markup()


def payment_link_kb(
    text: str,
    pay_url: str,
    external_id: str | None = None,
    lang: str = "ru",
    *,
    back_callback: str = "menu:topup",
    back_text: str | None = None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    back_text = back_text or ("← " + ("Назад" if lang == "ru" else "Back"))
    builder.row(InlineKeyboardButton(text=text, url=pay_url))
    if external_id:
        builder.row(InlineKeyboardButton(text="✅ " + ("Проверить оплату" if lang == "ru" else "Check payment"), callback_data=f"topup:check:{external_id}"))
    builder.row(InlineKeyboardButton(text=back_text, callback_data=back_callback))
    return builder.as_markup()


def lava_plans_kb(plans: list[PricePlan], lang: str = "ru", currency: str = "rub") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    back_text = "← " + ("Назад" if lang == "ru" else "Back")
    back_cb = "topup:usd" if currency == "usd" else "menu:topup"
    for plan in plans:
        # Lava invoices use the configured RUB offer price; the DB price is not a charge quote.
        price_text = "Сумма в ₽ на странице оплаты" if lang == "ru" else "RUB amount at checkout"
        builder.row(
            InlineKeyboardButton(
                text=f"💸 {plan.label} — {int(plan.credits) if float(plan.credits).is_integer() else _fmt_amount(plan.credits)} 💋 · {price_text}",
                callback_data=f"topup:lava_plan:{plan.key}",
            )
        )
    builder.row(InlineKeyboardButton(text=back_text, callback_data=back_cb))
    return builder.as_markup()

def tribute_plans_kb(plans: list[PricePlan], lang: str = "ru") -> InlineKeyboardMarkup:
    from payments import tribute

    builder = InlineKeyboardBuilder()
    back_text = "← " + ("Назад" if lang == "ru" else "Back")
    for plan in plans:
        price_text = tribute.digital_product_price_text(plan) or f"{_fmt_amount(plan.price_rub)}₽"
        builder.row(
            InlineKeyboardButton(
                text=f"🟣 {plan.label} — {int(plan.credits) if float(plan.credits).is_integer() else _fmt_amount(plan.credits)} 💋 · {price_text}",
                callback_data=f"topup:tribute_plan:{plan.key}",
            )
        )
    builder.row(InlineKeyboardButton(text=back_text, callback_data="menu:topup"))
    return builder.as_markup()


async def credit_topup_kb(session, db_user) -> InlineKeyboardMarkup:
    """Show the same live package picker as the normal balance menu."""
    from db import repository as repo

    return topup_kb(await repo.get_active_price_plans(session), lang=getattr(db_user, "language", None) or "ru")


async def show_credit_shortfall(call: CallbackQuery, session, db_user, text: str) -> None:
    """Send an actionable payment form without consuming the generation callback."""
    from bot.utils.telegram_ui import safe_answer_callback

    if isinstance(call.message, Message):
        await safe_answer_callback(call)
        await call.message.answer(text, reply_markup=await credit_topup_kb(session, db_user))
    else:
        await safe_answer_callback(call, text, show_alert=True)
