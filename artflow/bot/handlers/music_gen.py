from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from api.music_service import (
    build_music_generation_payload,
    create_music_task,
    register_miniapp_task,
    register_task,
)
from api.suno_source_audio import create_source_audio_generation, upload_source_audio
from bot.keyboards.main_menu import back_to_menu_kb
from bot.keyboards.payment import credit_topup_kb
from bot.states import MusicFSM
from bot.ui.router import render_screen
from bot.utils.generation_reference import provider_task_reference
from bot.utils.telegram_ui import safe_answer_callback, safe_edit_message
from db import repository as repo
from db.models import GenerationType, User

MUSIC_MODEL_KEY = "suno/v5.5"
DEFAULT_MUSIC_CREDITS = 20
_MUSIC_MODEL_FALLBACK_KEYS = ["suno/v5.5", "suno/v5.0", "suno/v4.5"]

router = Router(name="music_gen")


async def _resolve_active_music_model(session: AsyncSession):
    model_cost = await repo.get_first_active_model_cost(session, _MUSIC_MODEL_FALLBACK_KEYS)
    if model_cost and getattr(model_cost, "gen_type", None) == GenerationType.music:
        return model_cost
    model_cost = await repo.get_model_cost(session, MUSIC_MODEL_KEY)
    if model_cost and getattr(model_cost, "is_active", True):
        return model_cost
    all_costs = await repo.get_all_model_costs(session)
    for item in all_costs:
        if getattr(item, "gen_type", None) == GenerationType.music and getattr(item, "is_active", True):
            return item
    return None


def _music_model_title(model_key: str | None) -> str:
    key = str(model_key or "").lower()
    if "5.5" in key or "v5_5" in key:
        return "Suno 5.5"
    if "5" in key:
        return "Suno 5"
    if "4.5" in key or "v4_5" in key:
        return "Suno 4.5"
    return "Suno"


def _source_actions_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎛 Cover / изменить стиль", callback_data="music:source:cover")],
            [InlineKeyboardButton(text="➕ Продолжить трек", callback_data="music:source:extend")],
            [InlineKeyboardButton(text="🎤 Добавить вокал", callback_data="music:source:add_vocals")],
            [InlineKeyboardButton(text="🎹 Добавить инструментал", callback_data="music:source:add_instrumental")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:main")],
        ]
    )


@router.callback_query(F.data == "menu:music")
async def music_menu(
    call: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    db_user: User,
) -> None:
    await state.set_state(MusicFSM.prompt_input)
    await state.update_data(instrumental=False, music_model_key=None, music_quoted_credits=None)
    model_cost = await _resolve_active_music_model(session)
    model_key = getattr(model_cost, "model_key", MUSIC_MODEL_KEY)
    music_cost = float(model_cost.credits) if model_cost else float(DEFAULT_MUSIC_CREDITS)
    music_model_name = _music_model_title(model_key)
    screen = await render_screen(screen="music", session=session, db_user=db_user, extra={"music_cost": music_cost, "music_model_name": music_model_name})
    await call.message.answer(  # type: ignore[union-attr]
        screen.text + "\n\n🎧 <b>Есть свой трек?</b> Просто пришли сюда аудиофайл — можно сделать cover, продолжить его или добавить вокал/инструментал.",
        reply_markup=screen.reply_markup,
    )
    await state.update_data(music_model_key=model_key, music_model_name=music_model_name, music_quoted_credits=music_cost)
    await safe_answer_callback(call)


@router.callback_query(MusicFSM.prompt_input, F.data.startswith("music:mode:"))
async def music_mode(call: CallbackQuery, state: FSMContext) -> None:
    mode = call.data.split(":")[-1]  # type: ignore[union-attr]
    await state.set_state(MusicFSM.prompt_input)
    await state.update_data(instrumental=(mode == "instrumental"))
    label = "без текста" if mode == "instrumental" else "с текстом"
    await call.message.answer(  # type: ignore[union-attr]
        f"🎵 Режим выбран: <b>{label}</b>\n\nТеперь напиши описание трека.\n\n🎧 Или пришли свой аудиофайл для обработки.",
        reply_markup=back_to_menu_kb(back_cb="menu:music"),
    )
    await safe_answer_callback(call)


@router.message(F.text == "🎵 Песня")
async def music_entry(msg: Message, state: FSMContext, session: AsyncSession):
    await state.set_state(MusicFSM.prompt_input)
    await state.update_data(instrumental=False, music_model_key=None, music_quoted_credits=None)
    model_cost = await _resolve_active_music_model(session)
    model_key = getattr(model_cost, "model_key", MUSIC_MODEL_KEY)
    music_cost = float(model_cost.credits) if model_cost else float(DEFAULT_MUSIC_CREDITS)
    music_model_name = _music_model_title(model_key)
    await msg.answer(
        f"🎵 <b>{music_model_name}</b> · <b>{music_cost:g} 💋</b> за трек. "
        "Напиши описание до 500 символов.\n\n"
        "🎧 Или пришли свой аудиофайл для Cover / Extend / Vocals / Instrumental.",
        reply_markup=back_to_menu_kb(),
    )
    await state.update_data(music_model_key=model_key, music_model_name=music_model_name, music_quoted_credits=music_cost)


@router.message(MusicFSM.prompt_input, F.audio | F.voice | F.document)
async def music_source_audio(msg: Message, state: FSMContext, bot: Bot):
    media = msg.audio or msg.voice or msg.document
    if media is None:
        return
    mime = str(getattr(media, "mime_type", "") or "").lower()
    filename = str(getattr(media, "file_name", "") or "")
    if msg.voice and not filename:
        filename = "voice.ogg"
    if msg.document and not (mime.startswith("audio/") or filename.lower().endswith((".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"))):
        await msg.answer("Пришли именно аудиофайл: MP3, WAV, M4A, AAC, FLAC, OGG или OPUS.")
        return

    try:
        telegram_file = await bot.get_file(media.file_id)
        downloaded = await bot.download_file(telegram_file.file_path)
        raw = downloaded.read() if hasattr(downloaded, "read") else bytes(downloaded)
        prepared = await upload_source_audio(raw, filename=filename or "source.mp3", content_type=mime or None)
    except ValueError as exc:
        await msg.answer(f"❌ {exc}", reply_markup=back_to_menu_kb())
        return
    except Exception:
        await msg.answer("❌ Не удалось подготовить аудио. Попробуй другой файл.", reply_markup=back_to_menu_kb())
        return

    await state.update_data(
        suno_source_url=prepared["url"],
        suno_source_duration=prepared["duration_seconds"],
        suno_source_filename=prepared["filename"],
        suno_source_operation=None,
    )
    await msg.answer(
        f"🎧 <b>Аудио готово</b> · {prepared['duration_seconds']:.1f} сек\n\nЧто сделать с исходником?",
        reply_markup=_source_actions_kb(),
    )


@router.callback_query(MusicFSM.prompt_input, F.data.startswith("music:source:"))
@router.callback_query(MusicFSM.source_prompt_input, F.data.startswith("music:source:"))
async def music_source_action(call: CallbackQuery, state: FSMContext) -> None:
    operation = str(call.data or "").rsplit(":", 1)[-1]
    if operation not in {"cover", "extend", "add_vocals", "add_instrumental"}:
        await safe_answer_callback(call, "Неизвестное действие", show_alert=True)
        return
    data = await state.get_data()
    if not data.get("suno_source_url"):
        await safe_answer_callback(call, "Сначала пришли аудиофайл", show_alert=True)
        return
    await state.update_data(suno_source_operation=operation)
    await state.set_state(MusicFSM.source_prompt_input)
    if operation == "cover":
        text = "🎛 Напиши, каким должен стать трек: жанр, настроение, инструменты, вокал."
    elif operation == "extend":
        text = "➕ Напиши, как продолжить трек. Продолжение начнётся с конца загруженного аудио."
    elif operation == "add_vocals":
        text = "🎤 Пришли одной строкой:\n<b>Название | Стиль | Текст/описание вокала</b>"
    else:
        text = "🎹 Пришли одной строкой:\n<b>Название | Стиль инструментала</b>"
    await call.message.answer(text, reply_markup=back_to_menu_kb(back_cb="music:source_back"))  # type: ignore[union-attr]
    await safe_answer_callback(call)


@router.callback_query(MusicFSM.source_prompt_input, F.data == "music:source_back")
async def back_to_source_actions(call: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(suno_source_operation=None)
    await state.set_state(MusicFSM.prompt_input)
    await safe_edit_message(call.message, "🎧 <b>Что сделать с загруженным аудио?</b>",
                            reply_markup=_source_actions_kb())
    await safe_answer_callback(call)


@router.message(MusicFSM.source_prompt_input, F.text)
async def music_source_prompt(msg: Message, state: FSMContext, session: AsyncSession, db_user: User):
    data = await state.get_data()
    operation = str(data.get("suno_source_operation") or "")
    upload_url = str(data.get("suno_source_url") or "")
    source_duration = float(data.get("suno_source_duration") or 0)
    if not operation or not upload_url:
        await state.set_state(MusicFSM.prompt_input)
        await msg.answer("Сначала пришли аудиофайл.", reply_markup=back_to_menu_kb())
        return

    prompt = str(msg.text or "").strip()
    title = None
    style = None
    if operation == "add_vocals":
        parts = [part.strip() for part in prompt.split("|", 2)]
        if len(parts) != 3 or not all(parts):
            await msg.answer("Нужен формат: <b>Название | Стиль | Текст/описание вокала</b>")
            return
        title, style, prompt = parts
    elif operation == "add_instrumental":
        parts = [part.strip() for part in prompt.split("|", 1)]
        if len(parts) != 2 or not all(parts):
            await msg.answer("Нужен формат: <b>Название | Стиль инструментала</b>")
            return
        title, style = parts
        prompt = style

    model_cost = await _resolve_active_music_model(session)
    selected_model_key = data.get("music_model_key") or getattr(model_cost, "model_key", MUSIC_MODEL_KEY)
    continue_at = max(0.1, source_duration - 0.5) if operation == "extend" else None
    await msg.answer("⏳ Запускаю обработку аудио...", reply_markup=back_to_menu_kb())
    try:
        gen = await create_source_audio_generation(
            session=session,
            user=db_user,
            operation=operation,
            upload_url=upload_url,
            prompt=prompt,
            model_key=selected_model_key,
            instrumental=bool(data.get("instrumental", False)),
            style=style,
            title=title,
            continue_at=continue_at,
            source_duration=source_duration,
            surface="telegram",
        )
        if gen.task_id:
            register_task(str(gen.task_id), msg.from_user.id)  # type: ignore[union-attr]
        await msg.answer(
            "🎵 <b>Задача с твоим аудио запущена!</b>\n\nРезультат придёт сюда автоматически."
            + provider_task_reference(gen.task_id),
            reply_markup=back_to_menu_kb(),
        )
    except PermissionError as exc:
        await msg.answer(f"😔 {exc}", reply_markup=back_to_menu_kb())
    except ValueError as exc:
        await msg.answer(f"❌ {exc}", reply_markup=back_to_menu_kb())
    except Exception as exc:
        await msg.answer(f"❌ Ошибка запуска: {exc}", reply_markup=back_to_menu_kb())
    await state.clear()


@router.message(MusicFSM.prompt_input, F.text)
async def music_prompt(msg: Message, state: FSMContext, session: AsyncSession, db_user: User):
    data = await state.get_data()
    model_cost = await _resolve_active_music_model(session)
    music_cost = float(model_cost.credits) if model_cost else float(DEFAULT_MUSIC_CREDITS)

    selected_model_key = getattr(model_cost, "model_key", MUSIC_MODEL_KEY)
    if data.get("music_model_key") != selected_model_key or data.get("music_quoted_credits") != music_cost:
        await msg.answer(
            "Модель или цена могли измениться. Открой раздел музыки заново перед запуском.",
            reply_markup=back_to_menu_kb(back_cb="menu:music"),
        )
        return

    prompt = str(msg.text or "").strip()
    if not prompt:
        await msg.answer("Напиши описание трека.")
        return
    try:
        build_music_generation_payload(prompt, data.get("instrumental", False), model_key=selected_model_key)
    except ValueError:
        await msg.answer(
            f"В простом режиме Suno максимум 500 символов. Сейчас: {len(prompt)}. "
            "Сократи описание и отправь ещё раз.",
            reply_markup=back_to_menu_kb(back_cb="menu:music"),
        )
        return

    async def report_shortfall(available: float) -> None:
        missing = max(0.0, music_cost - available)
        if missing:
            detail = (f"Нужно <b>{music_cost:g}</b>, доступно <b>{available:g}</b>, "
                      f"не хватает <b>{missing:g}</b>. Пополни баланс и отправь запрос ещё раз.")
        else:
            detail = "Не удалось подтвердить списание. Генерация не запущена. Отправь запрос ещё раз."
        await msg.answer(detail, reply_markup=await credit_topup_kb(session, db_user) if missing else back_to_menu_kb(back_cb="menu:music"))

    available = float(db_user.credits or 0)
    if available < music_cost:
        await report_shortfall(available)
        return
    if not await repo.spend_credits(session, db_user.id, music_cost):
        await session.refresh(db_user, attribute_names=["credits"])
        await report_shortfall(float(db_user.credits or 0))
        return

    gen = await repo.create_generation(
        session,
        db_user.id,
        selected_model_key,
        GenerationType.music,
        prompt,
        music_cost,
    )

    await msg.answer("⏳ Генерирую...", reply_markup=back_to_menu_kb())

    try:
        task_id = await create_music_task(prompt, data.get("instrumental", False), model_key=selected_model_key)
        register_task(task_id, msg.from_user.id)  # type: ignore[union-attr]
        register_miniapp_task(task_id, gen.id)
        await repo.update_generation_task(session, gen.id, task_id)
        await msg.answer(
            "🎵 <b>Генерация запущена!</b>\n\nТрек придёт сюда автоматически (~1-2 мин)."
            + provider_task_reference(task_id),
            reply_markup=back_to_menu_kb(),
        )
    except Exception as e:
        await repo.fail_generation_and_refund(
            session,
            gen.id,
            str(e),
            refund_note="bot_music_gen",
        )
        await msg.answer(f"❌ Ошибка: {e}", reply_markup=back_to_menu_kb())

    await state.clear()
