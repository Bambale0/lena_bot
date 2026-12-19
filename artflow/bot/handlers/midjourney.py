# bot/handlers/midjourney.py
"""
Midjourney handler — полный flow:
  Imagine → Webhook → Buttons (U/V/🔄) → Action → Poll [→ Modal → Poll]
  Blend → Webhook
  Describe → Webhook
  Video → Webhook
"""
from __future__ import annotations

import asyncio
import base64
import logging

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, PhotoSize, URLInputFile
from sqlalchemy.ext.asyncio import AsyncSession

from api import midjourney_service as mj
from api import polling
from api.midjourney_service import (
    MJBotType,
    MJButton,
    MJSpeed,
    MJTaskResult,
    MJTaskStatus,
    MJVideoMotion,
)
from api.public_files import mirror_telegram_file
from bot.keyboards.main_menu import back_to_menu_kb, main_menu_kb
from bot.keyboards.midjourney import (
    mj_action_buttons_kb,
    mj_action_callback,
    mj_blend_submit_kb,
    mj_bot_type_kb,
    mj_reference_upload_kb,
    mj_skip_prompt_kb,
    mj_speed_kb,
    mj_submenu_kb,
    mj_video_speed_kb,
)
from bot.keyboards.payment import credit_topup_kb, show_credit_shortfall
from bot.states import MidjourneyFSM
from bot.utils.generation_reference import provider_task_reference
from bot.utils.midjourney_state import owns_midjourney_task
from core.config import settings
from db import repository as repo
from db.models import GenerationType, User
from db.session import AsyncSessionLocal

logger = logging.getLogger(__name__)
router = Router(name="midjourney")


async def _show_midjourney_task_started(status_msg: Message, task_id: str) -> None:
    try:
        await status_msg.edit_text(
            "⏳ Задача Midjourney запущена. Пришлю результат автоматически."
            + provider_task_reference(task_id)
        )
    except Exception as exc:
        logger.warning("Could not update Midjourney acknowledgment task_id=%s: %s", task_id, exc)


def _ensure_admin_access(tg_id: int) -> bool:
    return tg_id in settings.ADMIN_IDS

_MJ_IMAGINE_MODEL = "midjourney-imagine"
_MJ_BLEND_MODEL = "midjourney-blend"
_MJ_DESCRIBE_MODEL = "midjourney-describe"
_MJ_VIDEO_MODEL = "midjourney-video"
_MJ_ACTION_MODEL = "midjourney-action"


def _mj_price_tag(credits: float | int | None) -> str:
    return f" · {float(credits):g} 💋" if credits is not None else ""


def _button_state(buttons: list[MJButton]) -> list[dict[str, str]]:
    return [
        {"custom_id": button.custom_id, "label": button.label, "emoji": button.emoji}
        for button in buttons
    ]


async def _safe_delete_message(message) -> None:
    try:
        await message.delete()
    except Exception:
        return


async def _fail_generation_and_refund(gen_id: int, error: str) -> tuple[bool, float]:
    async with AsyncSessionLocal() as session:
        return await repo.fail_generation_and_refund(
            session,
            gen_id,
            error,
            refund_note="bot_midjourney_poll",
        )


async def _finish_initial_mj_image(
    *,
    task_id: str,
    gen_id: int,
    user_id: int,
    credits: float | int,
    chat_id: int,
    caption: str,
    state: FSMContext,
    status_msg,
    bot: Bot,
) -> None:
    async def on_success(url: str) -> None:
        try:
            task_result = await mj.fetch_task(task_id)
        except Exception:
            task_result = MJTaskResult(task_id=task_id, status=MJTaskStatus.SUCCESS, image_url=url)

        media_url = task_result.image_url or url
        if not media_url:
            await on_failure("Midjourney вернул успех, но без изображения")
            return

        async with AsyncSessionLocal() as session:
            finished = await repo.finish_generation(session, gen_id, media_url)
        if not finished:
            return

        if await owns_midjourney_task(state, task_id):
            await state.update_data(
                task_id=task_id,
                buttons=_button_state(task_result.buttons),
                mj_status_message_id=None,
            )
            await state.set_state(MidjourneyFSM.viewing_result)
        await _safe_delete_message(status_msg)

        reply_markup = mj_action_buttons_kb(task_result.buttons, task_id=task_result.task_id) if task_result.buttons else main_menu_kb()
        await bot.send_photo(
            chat_id=chat_id,
            photo=URLInputFile(media_url, filename="image.jpg"),
            caption=caption + provider_task_reference(task_id),
            reply_markup=reply_markup,
        )
        await bot.send_document(
            chat_id=chat_id,
            document=URLInputFile(media_url, filename="image.jpg"),
            caption="📎 Оригинал" + provider_task_reference(task_id),
        )

    async def on_failure(err: str) -> None:
        await _fail_generation_and_refund(gen_id, err)
        try:
            await status_msg.edit_text(f"❌ Ошибка Midjourney: {err}\n💋 возвращены." + provider_task_reference(task_id), reply_markup=main_menu_kb())
        except Exception:
            await bot.send_message(chat_id, f"❌ Ошибка Midjourney: {err}\n💋 возвращены." + provider_task_reference(task_id), reply_markup=main_menu_kb())
        if await owns_midjourney_task(state, task_id):
            await state.clear()

    asyncio.create_task(
        polling.poll_until_done(task_id, mj.poll_mj_image, on_success, on_failure)
    )


async def _finish_initial_mj_video(
    *,
    task_id: str,
    gen_id: int,
    user_id: int,
    credits: float | int,
    chat_id: int,
    state: FSMContext,
    status_msg,
    bot: Bot,
) -> None:
    async def on_success(url: str) -> None:
        try:
            task_result = await mj.fetch_task(task_id)
        except Exception:
            task_result = MJTaskResult(task_id=task_id, status=MJTaskStatus.SUCCESS, video_url=url)

        media_url = task_result.video_url or (task_result.video_urls[0] if task_result.video_urls else "") or url
        if not media_url:
            await on_failure("Midjourney вернул успех, но без видео")
            return

        async with AsyncSessionLocal() as session:
            finished = await repo.finish_generation(session, gen_id, media_url)
        if not finished:
            return

        if await owns_midjourney_task(state, task_id):
            await state.clear()
        await _safe_delete_message(status_msg)
        await bot.send_video(
            chat_id=chat_id,
            video=URLInputFile(media_url, filename="video.mp4"),
            caption="✅ MJ Видео готово!" + provider_task_reference(task_id),
            reply_markup=main_menu_kb(),
        )

    async def on_failure(err: str) -> None:
        await _fail_generation_and_refund(gen_id, err)
        try:
            await status_msg.edit_text(f"❌ Ошибка Midjourney: {err}\n💋 возвращены." + provider_task_reference(task_id), reply_markup=main_menu_kb())
        except Exception:
            await bot.send_message(chat_id, f"❌ Ошибка Midjourney: {err}\n💋 возвращены." + provider_task_reference(task_id), reply_markup=main_menu_kb())
        if await owns_midjourney_task(state, task_id):
            await state.clear()

    asyncio.create_task(
        polling.poll_until_done(task_id, mj.poll_mj_video, on_success, on_failure)
    )


async def _finish_initial_mj_describe(
    *,
    task_id: str,
    gen_id: int,
    user_id: int,
    credits: float | int,
    chat_id: int,
    state: FSMContext,
    status_msg,
    bot: Bot,
) -> None:
    async def on_success(_url: str) -> None:
        try:
            task_result = await mj.fetch_task(task_id)
        except Exception as exc:
            await on_failure(str(exc))
            return

        prompts_text = task_result.prompt or "Промпт не получен"
        async with AsyncSessionLocal() as session:
            finished = await repo.finish_generation(session, gen_id, task_id)
        if not finished:
            return

        if await owns_midjourney_task(state, task_id):
            await state.clear()
        await _safe_delete_message(status_msg)
        await bot.send_message(
            chat_id=chat_id,
            text=f"🔍 <b>Описание изображения:</b>\n\n{prompts_text}" + provider_task_reference(task_id),
            reply_markup=main_menu_kb(),
        )

    async def on_failure(err: str) -> None:
        await _fail_generation_and_refund(gen_id, err)
        try:
            await status_msg.edit_text(f"❌ Ошибка Midjourney: {err}\n💋 возвращены." + provider_task_reference(task_id), reply_markup=main_menu_kb())
        except Exception:
            await bot.send_message(chat_id, f"❌ Ошибка Midjourney: {err}\n💋 возвращены." + provider_task_reference(task_id), reply_markup=main_menu_kb())
        if await owns_midjourney_task(state, task_id):
            await state.clear()

    asyncio.create_task(
        polling.poll_until_done(task_id, mj.poll_mj_image, on_success, on_failure)
    )


async def _mj_menu_prices(session: AsyncSession) -> tuple[dict[str, str], str]:
    mapping = {
        "imagine": _MJ_IMAGINE_MODEL,
        "blend": _MJ_BLEND_MODEL,
        "describe": _MJ_DESCRIBE_MODEL,
        "video": _MJ_VIDEO_MODEL,
    }
    prices: dict[str, str] = {}
    for key, model_key in mapping.items():
        model_cost = await repo.get_model_cost(session, model_key)
        prices[key] = _mj_price_tag(model_cost.credits if model_cost else None)
    action_cost = await repo.get_model_cost(session, _MJ_ACTION_MODEL)
    action_price = _mj_price_tag(action_cost.credits if action_cost else 3)
    return prices, action_price


# ═══════════════════════════════════════════════════════════════════
# SUBMENU
# ═══════════════════════════════════════════════════════════════════

@router.callback_query(F.data.in_({"menu:mj", "midjourney"}))
async def cb_mj_menu(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    if not _ensure_admin_access(call.from_user.id):
        await call.answer("Раздел временно доступен только администраторам", show_alert=True)
        return
    await state.clear()
    prices, action_price = await _mj_menu_prices(session)
    await call.message.edit_text(  # type: ignore[union-attr]
        "🖌️ <b>Midjourney</b>\n\n"
        "Мощнейший AI для генерации изображений и видео. Что умеет:\n\n"
        f"🎨 <b>Imagine</b>{prices.get('imagine', '')} — создать изображение по текстовому промпту "
        "(+ референс-фото опционально). Получаешь 4 варианта с кнопками U (upscale), "
        "V (variation), 🔄 (reroll) и другими действиями.\n\n"
        f"🖼️ <b>Blend</b>{prices.get('blend', '')} — смешать от 2 до 5 изображений в одно. "
        "Отлично для создания уникальных стилей.\n\n"
        f"🔍 <b>Describe</b>{prices.get('describe', '')} — загрузи любое фото и получи готовый промпт, "
        "который его описывает. Удобно для изучения стилей.\n\n"
        f"🎞️ <b>Video</b>{prices.get('video', '')} — оживи изображение, превратив его в видео "
        "с настраиваемой интенсивностью движения.\n\n"
        f"✨ Действия после генерации: <b>{action_price.strip(' ·')}</b>\n\n"
        "👇 Выбери действие:",
        reply_markup=mj_submenu_kb(prices),
    )
    await call.answer()

# ═══════════════════════════════════════════════════════════════════
# IMAGINE FLOW
# ═══════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "mj:imagine")
async def cb_imagine_start(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(MidjourneyFSM.bot_type_select)
    await call.message.edit_text(  # type: ignore[union-attr]
        "🎨 <b>Imagine — выбор модели бота</b>\n\n"
        "🎨 <b>Midjourney</b> — универсальный стиль, реализм, концепт-арт, "
        "архитектура, продуктовые снимки. Работает с любыми промптами.\n\n"
        "🌸 <b>Niji Journey</b> — специализирован на аниме, манге и японской "
        "иллюстрации. Идеален для персонажей в аниме-стиле.\n\n"
        "👇 Выбери:",
        reply_markup=mj_bot_type_kb(),
    )
    await call.answer()


@router.callback_query(MidjourneyFSM.bot_type_select, F.data.startswith("mj_bt:"))
async def cb_bot_type(call: CallbackQuery, state: FSMContext) -> None:
    bot_type_val = call.data.split(":")[1]  # type: ignore[union-attr]
    await state.update_data(bot_type=bot_type_val)
    await state.set_state(MidjourneyFSM.speed_select)
    await call.message.edit_text(  # type: ignore[union-attr]
        "⚡ <b>Выбери скорость генерации</b>\n\n"
        "⚡ <b>Fast</b> — быстрая очередь, результат за ~1 мин. Стандартный выбор.\n\n"
        "🚀 <b>Turbo</b> — приоритетная очередь, ещё быстрее. "
        "Подходит, когда нужно срочно.\n\n"
        "😌 <b>Relax</b> — дольше, но дешевле. Когда результат не нужен немедленно.",
        reply_markup=mj_speed_kb(),
    )
    await call.answer()


@router.callback_query(MidjourneyFSM.speed_select, F.data.startswith("mj_sp:"))
async def cb_speed(call: CallbackQuery, state: FSMContext, session: AsyncSession, db_user: User) -> None:
    speed_val = call.data.split(":")[1]  # type: ignore[union-attr]

    model_cost = await repo.get_model_cost(session, _MJ_IMAGINE_MODEL)
    credits = model_cost.credits if model_cost else 10

    if (
        db_user.credits < credits
        and not await repo.has_unlimited_image_model(session, db_user.id, _MJ_IMAGINE_MODEL)
    ):
        await show_credit_shortfall(call, session, db_user, f"Недостаточно 💋! Нужно {credits}, у тебя {db_user.credits}.")
        return

    await state.update_data(speed=speed_val, credits=credits)
    await state.set_state(MidjourneyFSM.reference_upload)

    await call.message.edit_text(  # type: ignore[union-attr]
        f"📎 <b>Референс-изображение</b> (опционально) · {credits} 💋\n\n"
        "Если хочешь, чтобы Midjourney ориентировался на стиль конкретного изображения, "
        "загрузи его сейчас. Ссылка будет добавлена в начало промпта автоматически.\n\n"
        "Или просто сразу напиши промпт сообщением — референс можно пропустить.",
        reply_markup=mj_reference_upload_kb(),
    )
    await call.answer()


@router.callback_query(MidjourneyFSM.reference_upload, F.data == "mj_ref:skip")
async def cb_mj_ref_skip(call: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(reference_b64=None, reference_url=None)
    await state.set_state(MidjourneyFSM.prompt_input)
    data = await state.get_data()
    credits: int = data.get("credits", 10)
    await call.message.edit_text(  # type: ignore[union-attr]
        f"✏️ <b>Введи промпт для Midjourney</b> · {credits} 💋\n\n"
        "Пиши на английском — MJ понимает его лучше всего.\n\n"
        "<b>Параметры:</b>\n"
        "• <code>--ar 16:9</code> / <code>--ar 1:1</code> — соотношение сторон\n"
        "• <code>--v 6.1</code> — версия Midjourney\n"
        "• <code>--style raw</code> — меньше AI-обработки, ближе к промпту\n"
        "• <code>--q 2</code> — высокое качество (медленнее)\n\n"
        "<b>Примеры:</b>\n"
        "<i>a cute cat in neon city, cyberpunk, 8k --ar 16:9 --v 6.1</i>\n"
        "<i>portrait of a warrior, epic fantasy, oil painting --ar 2:3</i>",
        reply_markup=back_to_menu_kb(),
    )
    await call.answer()


@router.message(MidjourneyFSM.reference_upload, F.photo)
async def handle_mj_reference_photo(message: Message, state: FSMContext, bot: Bot) -> None:
    photo = message.photo[-1]
    file = await bot.get_file(photo.file_id)
    buf = await bot.download_file(file.file_path)
    raw = buf.read() if hasattr(buf, "read") else bytes(buf)
    b64 = "data:image/jpeg;base64," + base64.b64encode(raw).decode()
    reference_url = await mirror_telegram_file(bot, photo.file_id)
    await state.update_data(reference_b64=b64, reference_url=reference_url)
    await state.set_state(MidjourneyFSM.prompt_input)
    data = await state.get_data()
    credits: int = data.get("credits", 10)
    await message.answer(
        f"✅ Референс получен! · {credits} 💋\n\n"
        "✏️ <b>Введи промпт</b> — публичная ссылка на изображение будет добавлена в начало prompt автоматически.\n\n"
        "Если хочешь усилить влияние референса, добавь в prompt параметр <code>--iw 1.5</code>.\n\n"
        "<i>Пример: same style portrait, cinematic, studio light --ar 3:4</i>",
        reply_markup=back_to_menu_kb(),
    )


@router.message(MidjourneyFSM.reference_upload, F.text)
async def handle_mj_prompt_without_reference(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    await state.update_data(reference_b64=None, reference_url=None)
    await state.set_state(MidjourneyFSM.prompt_input)
    await handle_imagine_prompt(message, state, session, db_user, bot)


@router.message(MidjourneyFSM.prompt_input, F.text)
async def handle_imagine_prompt(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    data = await state.get_data()
    prompt = message.text.strip()  # type: ignore[union-attr]
    bot_type = MJBotType(data.get("bot_type", MJBotType.MIDJOURNEY))
    speed = MJSpeed(data.get("speed", MJSpeed.FAST))
    credits: int = data.get("credits", 10)
    reference_b64: str | None = data.get("reference_b64")
    reference_url: str | None = data.get("reference_url")
    base64_array = [reference_b64] if reference_b64 else None
    submitted_prompt = f"{reference_url} {prompt}".strip() if reference_url else prompt

    charge = await repo.charge_image_generation(
        session,
        user_id=db_user.id,
        model_key=_MJ_IMAGINE_MODEL,
        amount=credits,
    )
    if not charge.allowed:
        await message.answer("❌ Недостаточно 💋.", reply_markup=await credit_topup_kb(session, db_user))
        await state.clear()
        return
    credits = charge.charged_credits

    gen = await repo.create_generation(
        session, db_user.id, _MJ_IMAGINE_MODEL, GenerationType.image, prompt, credits
    )
    await state.set_state(MidjourneyFSM.generating)
    status_msg = await message.answer(
        f"⏳ Отправляю запрос в Midjourney...\n"
        f"Модель: <b>{bot_type.label()}</b> · <b>{speed.label()}</b>"
    )

    try:
        task_id = await mj.imagine(
            submitted_prompt,
            bot_type=bot_type,
            speed=speed,
            base64_array=base64_array,
            reference_url=reference_url,
        )
    except Exception as e:
        logger.error("MJ imagine submit error: %s", e)
        await repo.fail_generation_and_refund(
            session,
            gen.id,
            str(e),
            refund_note="bot_mj_imagine",
        )
        await status_msg.edit_text("❌ Ошибка при отправке запроса. 💋 возвращены.", reply_markup=main_menu_kb())
        await state.clear()
        return

    await repo.update_generation_task(session, gen.id, task_id)
    await _show_midjourney_task_started(status_msg, task_id)

    await state.update_data(mj_status_message_id=status_msg.message_id, pending_mj_task_id=task_id)
    await _finish_initial_mj_image(
        task_id=task_id,
        gen_id=gen.id,
        user_id=db_user.id,
        credits=credits,
        chat_id=message.chat.id,
        caption=f"✅ Готово!\n\n<i>{prompt[:200]}</i>",
        state=state,
        status_msg=status_msg,
        bot=bot,
    )


# ═══════════════════════════════════════════════════════════════════
# ACTION BUTTONS (U1/V1/🔄/zoom/pan …)
# ═══════════════════════════════════════════════════════════════════

@router.callback_query(MidjourneyFSM.viewing_result, F.data.startswith("mj_btn:"))
async def cb_mj_action(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    parts = (call.data or "").split(":")
    idx = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else -1
    data = await state.get_data()
    task_id: str = data["task_id"]
    raw_buttons: list[dict] = data.get("buttons", [])

    if idx < 0 or idx >= len(raw_buttons) or call.data != mj_action_callback(idx, task_id):
        await call.answer("Кнопка недоступна", show_alert=True)
        return

    btn_data = raw_buttons[idx]
    custom_id = btn_data["custom_id"]

    model_cost = await repo.get_model_cost(session, _MJ_ACTION_MODEL)
    credits = model_cost.credits if model_cost else 3

    charge = await repo.charge_image_generation(
        session,
        user_id=db_user.id,
        model_key=_MJ_ACTION_MODEL,
        amount=credits,
    )
    if not charge.allowed:
        await show_credit_shortfall(call, session, db_user, "Недостаточно 💋")
        return
    credits = charge.charged_credits

    label = (btn_data.get("emoji", "") + btn_data.get("label", "")).strip()
    await call.answer(f"⏳ Выполняю: {label}")
    await state.set_state(MidjourneyFSM.action_polling)

    try:
        new_task_id = await mj.action(task_id, custom_id)
    except Exception as e:
        if credits > 0:
            await repo.add_credits(session, db_user.id, credits)
        await call.message.answer(  # type: ignore[union-attr]
            f"❌ Ошибка: {e}", reply_markup=main_menu_kb()
        )
        await state.clear()
        return

    status_msg = await call.message.answer(  # type: ignore[union-attr]
        f"⏳ Обрабатываю <b>{label}</b>..." + provider_task_reference(new_task_id)
    )

    await _show_midjourney_task_started(status_msg, new_task_id)
    await state.update_data(pending_mj_task_id=new_task_id)

    async def on_success(url: str) -> None:
        try:
            task_result = await mj.fetch_task(new_task_id)
        except Exception:
            task_result = MJTaskResult(task_id=new_task_id, status=MJTaskStatus.SUCCESS, image_url=url)

        if await owns_midjourney_task(state, new_task_id):
            await state.update_data(
                task_id=new_task_id,
                buttons=[{"custom_id": b.custom_id, "label": b.label, "emoji": b.emoji} for b in task_result.buttons],
            )
            await state.set_state(MidjourneyFSM.viewing_result)

        try:
            await status_msg.delete()
        except Exception:
            pass

        media_url = task_result.image_url or url
        caption = f"✅ <b>{label}</b> готово!" + provider_task_reference(new_task_id)
        await bot.send_photo(
            chat_id=call.message.chat.id,  # type: ignore[union-attr]
            photo=URLInputFile(media_url, filename="image.jpg"),
            caption=caption,
            reply_markup=mj_action_buttons_kb(task_result.buttons, task_id=task_result.task_id),
        )
        await bot.send_document(
            chat_id=call.message.chat.id,  # type: ignore[union-attr]
            document=URLInputFile(media_url, filename="image.jpg"),
            caption="📎 Оригинал" + provider_task_reference(new_task_id),
        )

    async def on_failure(err: str) -> None:
        if err == "__MODAL__":
            if not await owns_midjourney_task(state, new_task_id):
                return
            await state.update_data(modal_task_id=new_task_id)
            await state.set_state(MidjourneyFSM.waiting_modal_input)
            await status_msg.edit_text(
                "🖌 Midjourney требует дополнительный ввод.\n"
                "Введи уточняющий промпт или нажми 'Без промпта':" + provider_task_reference(new_task_id),
                reply_markup=mj_skip_prompt_kb(),
            )
            return

        await repo.add_credits(session, db_user.id, credits)
        await status_msg.edit_text(
            f"❌ Ошибка: {err}\nвозвращены." + provider_task_reference(new_task_id), reply_markup=main_menu_kb()
        )
        if await owns_midjourney_task(state, new_task_id):
            await state.clear()

    asyncio.create_task(
        polling.poll_until_done(new_task_id, mj.poll_mj_image, on_success, on_failure)
    )


# ═══════════════════════════════════════════════════════════════════
# MODAL INPUT (Custom Zoom / Vary Region)
# ═══════════════════════════════════════════════════════════════════

@router.callback_query(MidjourneyFSM.waiting_modal_input, F.data == "mj_skip_prompt")
async def cb_modal_skip(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await call.answer()
    await _submit_modal(call.message, state, bot, prompt="")  # type: ignore[arg-type]


@router.message(MidjourneyFSM.waiting_modal_input, F.text)
async def handle_modal_prompt(message: Message, state: FSMContext, bot: Bot) -> None:
    await _submit_modal(message, state, bot, prompt=message.text.strip())  # type: ignore[arg-type]


async def _submit_modal(
    message: Message,
    state: FSMContext,
    bot: Bot,
    prompt: str,
) -> None:
    data = await state.get_data()
    modal_task_id: str = data.get("modal_task_id", "")

    status_msg = await message.answer("⏳ Отправляю данные в Midjourney...")

    try:
        new_task_id = await mj.modal(modal_task_id, prompt=prompt)
    except Exception as e:
        await status_msg.edit_text(f"❌ Ошибка modal: {e}", reply_markup=main_menu_kb())
        await state.clear()
        return

    await _show_midjourney_task_started(status_msg, new_task_id)
    await state.update_data(pending_mj_task_id=new_task_id)

    async def on_success(url: str) -> None:
        try:
            task_result = await mj.fetch_task(new_task_id)
        except Exception:
            task_result = MJTaskResult(task_id=new_task_id, status=MJTaskStatus.SUCCESS, image_url=url)

        if await owns_midjourney_task(state, new_task_id):
            await state.update_data(
                task_id=new_task_id,
                buttons=[{"custom_id": b.custom_id, "label": b.label, "emoji": b.emoji} for b in task_result.buttons],
            )
            await state.set_state(MidjourneyFSM.viewing_result)

        try:
            await status_msg.delete()
        except Exception:
            pass

        _modal_url = task_result.image_url or url
        await bot.send_photo(
            chat_id=message.chat.id,
            photo=URLInputFile(_modal_url, filename="image.jpg"),
            caption="✅ Modal готово!" + provider_task_reference(new_task_id),
            reply_markup=mj_action_buttons_kb(task_result.buttons, task_id=task_result.task_id),
        )
        await bot.send_document(
            chat_id=message.chat.id,
            document=URLInputFile(_modal_url, filename="image.jpg"),
            caption="📎 Оригинал" + provider_task_reference(new_task_id),
        )

    async def on_failure(err: str) -> None:
        await status_msg.edit_text(f"❌ Ошибка: {err}" + provider_task_reference(new_task_id), reply_markup=main_menu_kb())
        if await owns_midjourney_task(state, new_task_id):
            await state.clear()

    asyncio.create_task(
        polling.poll_until_done(new_task_id, mj.poll_mj_image, on_success, on_failure)
    )


# ═══════════════════════════════════════════════════════════════════
# BLEND FLOW
# ═══════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "mj:blend")
async def cb_blend_start(call: CallbackQuery, state: FSMContext, session: AsyncSession, db_user: User) -> None:
    model_cost = await repo.get_model_cost(session, _MJ_BLEND_MODEL)
    credits = model_cost.credits if model_cost else 12

    if (
        db_user.credits < credits
        and not await repo.has_unlimited_image_model(session, db_user.id, _MJ_BLEND_MODEL)
    ):
        await show_credit_shortfall(call, session, db_user, f"Недостаточно 💋 ({credits})")
        return

    await state.clear()
    await state.update_data(blend_images=[], blend_credits=credits)
    await state.set_state(MidjourneyFSM.blend_collecting)
    await call.message.edit_text(  # type: ignore[union-attr]
        f"🖼️ <b>Blend — смешивание изображений</b> · {credits} 💋\n\n"
        "Отправляй фото по одному — от 2 до 6 штук. "
        "Midjourney смешает их в одно изображение, сохраняя стиль, цвета и элементы каждого.\n\n"
        "💡 <b>Советы:</b>\n"
        "• Выбирай изображения с похожей композицией\n"
        "• Хорошо сочетаются портрет + текстура или пейзаж + стиль\n"
        "• После 2-х фото появится кнопка «Блендить» (до 6 изображений)",
        reply_markup=mj_blend_submit_kb(0),
    )
    await call.answer()


@router.message(MidjourneyFSM.blend_collecting, F.photo)
async def handle_blend_photo(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    data = await state.get_data()
    images: list[str] = data.get("blend_images", [])

    if len(images) >= 6:
        await message.answer("Максимум 6 изображений. Нажми «Блендить».")
        return

    photo: PhotoSize = message.photo[-1]  # type: ignore[index]
    file = await bot.get_file(photo.file_id)
    file_bytes = await bot.download_file(file.file_path)  # type: ignore[arg-type]
    b64 = "data:image/jpeg;base64," + base64.b64encode(file_bytes.read()).decode()  # type: ignore[union-attr]
    images.append(b64)
    await state.update_data(blend_images=images)

    count = len(images)
    await message.answer(
        f"✅ Фото {count}/6 добавлено.",
        reply_markup=mj_blend_submit_kb(count),
    )


@router.callback_query(MidjourneyFSM.blend_collecting, F.data == "mj_blend:submit")
async def cb_blend_submit(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    data = await state.get_data()
    images: list[str] = data.get("blend_images", [])
    credits: int = data.get("blend_credits", 12)

    if len(images) < 2:
        await call.answer("Нужно минимум 2 изображения", show_alert=True)
        return

    charge = await repo.charge_image_generation(
        session,
        user_id=db_user.id,
        model_key=_MJ_BLEND_MODEL,
        amount=credits,
    )
    if not charge.allowed:
        await show_credit_shortfall(call, session, db_user, "Недостаточно 💋")
        return
    credits = charge.charged_credits

    await state.set_state(MidjourneyFSM.blend_generating)
    status_msg = await call.message.answer(  # type: ignore[union-attr]
        f"⏳ Блендю {len(images)} изображений..."
    )
    await call.answer()

    gen = await repo.create_generation(
        session, db_user.id, _MJ_BLEND_MODEL, GenerationType.image, f"blend:{len(images)}", credits
    )

    try:
        task_id = await mj.blend(images)
    except Exception as e:
        await repo.fail_generation_and_refund(
            session,
            gen.id,
            str(e),
            refund_note="bot_mj_blend",
        )
        await status_msg.edit_text(f"❌ Ошибка: {e}", reply_markup=main_menu_kb())
        await state.clear()
        return

    await repo.update_generation_task(session, gen.id, task_id)
    await _show_midjourney_task_started(status_msg, task_id)

    await state.update_data(mj_status_message_id=status_msg.message_id, pending_mj_task_id=task_id)
    await _finish_initial_mj_image(
        task_id=task_id,
        gen_id=gen.id,
        user_id=db_user.id,
        credits=credits,
        chat_id=call.message.chat.id,  # type: ignore[union-attr]
        caption="✅ Blend готово!",
        state=state,
        status_msg=status_msg,
        bot=bot,
    )


@router.callback_query(MidjourneyFSM.blend_collecting, F.data == "mj_blend:add")
async def cb_blend_add(call: CallbackQuery) -> None:
    await call.answer("Отправь следующее фото в чат.")


# ═══════════════════════════════════════════════════════════════════
# DESCRIBE FLOW
# ═══════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "mj:describe")
async def cb_describe_start(call: CallbackQuery, state: FSMContext, session: AsyncSession, db_user: User) -> None:
    model_cost = await repo.get_model_cost(session, _MJ_DESCRIBE_MODEL)
    credits = model_cost.credits if model_cost else 5

    if (
        db_user.credits < credits
        and not await repo.has_unlimited_image_model(session, db_user.id, _MJ_DESCRIBE_MODEL)
    ):
        await show_credit_shortfall(call, session, db_user, f"Недостаточно 💋 ({credits})")
        return

    await state.clear()
    await state.update_data(describe_credits=credits)
    await state.set_state(MidjourneyFSM.describe_upload)
    await call.message.edit_text(  # type: ignore[union-attr]
        f"🔍 <b>Describe</b> · {credits} 💋\n\n"
        "Загрузи любое изображение — Midjourney проанализирует его и выдаст "
        "4 варианта текстового промпта, которые описывают это изображение.\n\n"
        "💡 <b>Зачем это нужно:</b>\n"
        "• Узнать, как описать понравившийся стиль\n"
        "• Получить базу для своего промпта\n"
        "• Изучить язык Midjourney\n\n"
        "👇 Отправь фото:",
        reply_markup=back_to_menu_kb(),
    )
    await call.answer()


@router.message(MidjourneyFSM.describe_upload, F.photo)
async def handle_describe_photo(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
) -> None:
    data = await state.get_data()
    credits: int = data.get("describe_credits", 5)

    charge = await repo.charge_image_generation(
        session,
        user_id=db_user.id,
        model_key=_MJ_DESCRIBE_MODEL,
        amount=credits,
    )
    if not charge.allowed:
        await message.answer("❌ Недостаточно 💋.", reply_markup=await credit_topup_kb(session, db_user))
        await state.clear()
        return
    credits = charge.charged_credits

    photo: PhotoSize = message.photo[-1]  # type: ignore[index]
    file = await bot.get_file(photo.file_id)
    file_bytes = await bot.download_file(file.file_path)  # type: ignore[arg-type]
    b64 = "data:image/jpeg;base64," + base64.b64encode(file_bytes.read()).decode()  # type: ignore[union-attr]

    gen = await repo.create_generation(
        session, db_user.id, _MJ_DESCRIBE_MODEL, GenerationType.image, "describe", credits
    )
    await state.set_state(MidjourneyFSM.describe_polling)
    status_msg = await message.answer("⏳ Анализирую изображение...")

    try:
        task_id = await mj.describe(base64=b64)
    except Exception as e:
        await repo.fail_generation_and_refund(
            session,
            gen.id,
            str(e),
            refund_note="bot_mj_describe",
        )
        await status_msg.edit_text(f"❌ Ошибка: {e}", reply_markup=main_menu_kb())
        await state.clear()
        return

    await repo.update_generation_task(session, gen.id, task_id)
    await _show_midjourney_task_started(status_msg, task_id)

    await state.update_data(mj_status_message_id=status_msg.message_id, pending_mj_task_id=task_id)
    await _finish_initial_mj_describe(
        task_id=task_id,
        gen_id=gen.id,
        user_id=db_user.id,
        credits=credits,
        chat_id=message.chat.id,
        state=state,
        status_msg=status_msg,
        bot=bot,
    )


# ═══════════════════════════════════════════════════════════════════
# VIDEO FLOW (MJ Image → Video)
# ═══════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "mj:video")
async def cb_mj_video_start(call: CallbackQuery, state: FSMContext, session: AsyncSession, db_user: User) -> None:
    model_cost = await repo.get_model_cost(session, _MJ_VIDEO_MODEL)
    credits = model_cost.credits if model_cost else 15

    if db_user.credits < credits:
        await show_credit_shortfall(call, session, db_user, f"Недостаточно 💋 ({credits})")
        return

    await state.clear()
    await state.update_data(video_credits=credits)
    await state.set_state(MidjourneyFSM.video_upload)
    await call.message.edit_text(  # type: ignore[union-attr]
        f"🎞️ <b>MJ Video — изображение в видео</b> · {credits} 💋\n\n"
        "Отправь изображение — оно станет первым кадром. "
        "Midjourney оживит его, добавив движение.\n\n"
        "💡 <b>Лучше всего работает с:</b>\n"
        "• Портретами людей и персонажей\n"
        "• Пейзажами с природой\n"
        "• Абстрактными и фантастическими сценами\n\n"
        "👇 Отправь фото:",
        reply_markup=back_to_menu_kb(),
    )
    await call.answer()


@router.message(MidjourneyFSM.video_upload, F.photo)
async def handle_video_upload(message: Message, state: FSMContext, bot: Bot) -> None:
    photo: PhotoSize = message.photo[-1]  # type: ignore[index]
    image_url = await mirror_telegram_file(bot, photo.file_id)
    await state.update_data(video_image_url=image_url)
    await state.set_state(MidjourneyFSM.video_speed_select)
    await message.answer(
        "⚡ <b>Интенсивность движения</b>\n\n"
        "🐢 <b>Low</b> — плавное, едва заметное движение. Хорошо для портретов.\n"
        "🏎 <b>High</b> — активное, динамичное движение. Больше эффекта.",
        reply_markup=mj_video_speed_kb(),
    )


@router.callback_query(MidjourneyFSM.video_speed_select, F.data.startswith("mj_vmot:"))
async def cb_video_motion(call: CallbackQuery, state: FSMContext) -> None:
    motion_val = call.data.split(":")[1]  # type: ignore[union-attr]
    await state.update_data(video_motion=motion_val)
    await state.set_state(MidjourneyFSM.video_prompt)
    await call.message.edit_text(  # type: ignore[union-attr]
        "✍️ <b>Промпт для видео</b> (опционально)\n\n"
        "Можно добавить текстовое описание движения или атмосферы. "
        "Если не нужно — нажми «Без промпта».\n\n"
        "<i>Пример: gentle wind, hair flowing, soft bokeh</i>",
        reply_markup=mj_skip_prompt_kb(),
    )
    await call.answer()


@router.callback_query(MidjourneyFSM.video_prompt, F.data == "mj_skip_prompt")
async def cb_video_skip_prompt(
    call: CallbackQuery, state: FSMContext, session: AsyncSession, db_user: User, bot: Bot
) -> None:
    await call.answer()
    await _submit_mj_video(call.message, state, session, db_user, bot, prompt="")  # type: ignore[arg-type]


@router.message(MidjourneyFSM.video_prompt, F.text)
async def handle_video_prompt(
    message: Message, state: FSMContext, session: AsyncSession, db_user: User, bot: Bot
) -> None:
    await _submit_mj_video(message, state, session, db_user, bot, prompt=message.text.strip())  # type: ignore[arg-type]


async def _submit_mj_video(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
    bot: Bot,
    prompt: str,
) -> None:
    data = await state.get_data()
    credits: int = data.get("video_credits", 15)
    image_url: str = data.get("video_image_url", "")
    motion_val: str = data.get("video_motion", MJVideoMotion.LOW)
    motion = MJVideoMotion(motion_val)

    ok = await repo.spend_credits(session, db_user.id, credits)
    if not ok:
        await message.answer("❌ Недостаточно 💋.", reply_markup=await credit_topup_kb(session, db_user))
        await state.clear()
        return

    gen = await repo.create_generation(
        session, db_user.id, _MJ_VIDEO_MODEL, GenerationType.video, prompt or "mj-video", credits
    )
    await state.set_state(MidjourneyFSM.video_generating)
    status_msg = await message.answer(
        f"⏳ Генерирую видео ({motion.label()})..."
    )

    try:
        task_id = await mj.submit_video(image=image_url, motion=motion, prompt=prompt)
    except Exception as e:
        await repo.fail_generation_and_refund(
            session,
            gen.id,
            str(e),
            refund_note="bot_mj_video",
        )
        await status_msg.edit_text(f"❌ Ошибка: {e}", reply_markup=main_menu_kb())
        await state.clear()
        return

    await repo.update_generation_task(session, gen.id, task_id)
    await _show_midjourney_task_started(status_msg, task_id)

    await state.update_data(mj_status_message_id=status_msg.message_id, pending_mj_task_id=task_id)
    await _finish_initial_mj_video(
        task_id=task_id,
        gen_id=gen.id,
        user_id=db_user.id,
        credits=credits,
        chat_id=message.chat.id,
        state=state,
        status_msg=status_msg,
        bot=bot,
    )
