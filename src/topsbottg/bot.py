from __future__ import annotations

import logging
from contextlib import suppress
from uuid import uuid4

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from topsbottg.access import AccessDenied, get_principal
from topsbottg.attachments import record_incoming_attachment
from topsbottg.conversations import get_or_create_conversation, record_incoming_message
from topsbottg.fsm_storage import DatabaseFSMStorage
from topsbottg.invitations import decide_invitation
from topsbottg.logging_utils import log_event
from topsbottg.models import BotSensitiveMessage, PayoutRecipient
from topsbottg.payout_notice import CONFIRM_PROFILE_PREFIX, build_payout_notice
from topsbottg.services import (
    ProfileConfirmationStatus,
    confirm_saved_profile,
    format_payout_period_label,
    get_latest_active_recipient,
    get_or_create_user,
    get_payment_profile,
    get_user_by_telegram_id,
    get_user_study_group,
    save_profile_and_snapshot,
    set_user_study_group,
    start_user,
    upsert_full_name,
)

logger = logging.getLogger(__name__)


class RegistrationFSM(StatesGroup):
    registration_full_name = State()
    registration_study_group = State()
    change_full_name = State()
    change_study_group = State()
    payment_decision = State()
    payment_details = State()


YES_BUTTON_TEXT = "Да"
PAYMENT_LATER_BUTTON_TEXT = "Заполнить позже"
MY_DATA_BUTTON_TEXT = "Мои данные"
CHANGE_NAME_BUTTON_TEXT = "Изменить ФИО"
CHANGE_GROUP_BUTTON_TEXT = "Изменить группу"
GROUP_PROMPT = "Укажите учебную группу, например М3О-207СВ-25."
PAYMENT_DETAILS_BUTTON_TEXT = "Платёжные данные"
PAYMENT_DETAILS_BUTTON_TEXT_ALT = "Платежные данные"
CHANGE_PAYMENT_DETAILS_BUTTON_TEXT = "Изменить платёжные данные"
PAYMENT_DETAILS_FORM_HINT = (
    "Открыта форма платёжных данных. После сохранения форма закроется. Для отмены отправьте /cancel."
)
PAYMENT_DETAILS_EDIT_PROMPT = f"{PAYMENT_DETAILS_FORM_HINT}\n\nВведите платёжные данные одним сообщением."
PAYMENT_DETAILS_CONFIRM_TEXT = "Данные подтверждены."
PAYMENT_DETAILS_ALREADY_CONFIRMED_TEXT = "Данные уже подтверждены."
ADMIN_ENTRYPOINT_TEXT = "Админка"
ADMIN_INLINE_BUTTON_TEXT = "Открыть админку"
CHAT_ENTRYPOINT_TEXT = "Написать администратору"


async def _is_admin(settings, telegram_id: int, session_factory) -> bool:
    if telegram_id in settings.admin_ids_set:
        return True
    try:
        async with session_factory() as session:
            return await get_principal(session, telegram_id, settings.admin_ids_set) is not None
    except SQLAlchemyError:
        log_event(
            logger, "ERROR", "bot_admin_role_check_failed",
            "Не удалось проверить права администратора",
            telegram_user_id=telegram_id,
        )
        return False


def main_keyboard(
    *, is_admin: bool = False, mini_app_url: str | None = None, chat_entrypoint_enabled: bool = False
) -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton(text=MY_DATA_BUTTON_TEXT), KeyboardButton(text=CHANGE_NAME_BUTTON_TEXT)],
        [KeyboardButton(text=CHANGE_PAYMENT_DETAILS_BUTTON_TEXT)],
        [KeyboardButton(text=CHANGE_GROUP_BUTTON_TEXT)],
    ]
    if chat_entrypoint_enabled:
        keyboard.append([KeyboardButton(text=CHAT_ENTRYPOINT_TEXT)])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)


def _main_keyboard_for(message: Message, settings) -> ReplyKeyboardMarkup:
    return main_keyboard(
        mini_app_url=settings.mini_app_url,
        chat_entrypoint_enabled=settings.chat_entrypoint_enabled and settings.chat_inbox_enabled,
    )


def admin_keyboard(mini_app_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=ADMIN_INLINE_BUTTON_TEXT, web_app=WebAppInfo(url=mini_app_url))]]
    )


async def _safe_message_answer(message: Message, telegram_user_id: int, *args, **kwargs):
    try:
        return await message.answer(*args, **kwargs)
    except Exception as exc:
        log_event(
            logger,
            "WARNING",
            "telegram_api_call_failed",
            "Ошибка вызова Telegram API",
            telegram_user_id=telegram_user_id,
            operation="message.answer",
            error_type=type(exc).__name__,
        )
        raise


async def _safe_callback_answer(callback: CallbackQuery, telegram_user_id: int, *args, **kwargs):
    try:
        return await callback.answer(*args, **kwargs)
    except Exception as exc:
        log_event(
            logger,
            "WARNING",
            "telegram_api_call_failed",
            "Ошибка вызова Telegram API",
            telegram_user_id=telegram_user_id,
            operation="callback.answer",
            error_type=type(exc).__name__,
        )
        raise


async def _show_admin_entrypoint(message: Message, settings, *, allowed: bool) -> None:
    if not allowed:
        log_event(
            logger,
            "WARNING",
            "bot_admin_entrypoint_denied",
            "Вход в админку отклонён",
            telegram_user_id=message.from_user.id,
            reason="non_admin",
        )
        await _safe_message_answer(message, message.from_user.id, "Команда доступна только админам.")
        return
    if not settings.mini_app_url:
        log_event(
            logger,
            "WARNING",
            "bot_admin_entrypoint_denied",
            "Вход в админку отклонён",
            telegram_user_id=message.from_user.id,
            reason="mini_app_url_missing",
        )
        await _safe_message_answer(message, message.from_user.id, "Админка недоступна.")
        return
    await _safe_message_answer(
        message,
        message.from_user.id,
        "Откройте админку.",
        reply_markup=admin_keyboard(settings.mini_app_url),
    )
    log_event(
        logger,
        "INFO",
        "bot_admin_entrypoint_sent",
        "Бот отправил inline-кнопку админки",
        telegram_user_id=message.from_user.id,
    )


def payment_decision_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=YES_BUTTON_TEXT), KeyboardButton(text=PAYMENT_LATER_BUTTON_TEXT)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def payment_details_message() -> str:
    return (
        f"{PAYMENT_DETAILS_FORM_HINT}\n\n"
        "Отправьте платёжные данные одним сообщением в свободной форме.\n\n"
        "Например:\n"
        "СБП +7 999 999-99-99, Т-Банк, Иван Иванович И.\n"
        "или\n"
        "карта 1111 1111 1111 1111, Сбер, Иван Иванович И."
    )


async def _start_payment_details_flow(
    message: Message | None,
    state: FSMContext,
    session_factory: async_sessionmaker,
    *,
    actor_telegram_id: int,
    update_id: int,
    callback_query_id: str | None = None,
    active_recipient_id: int | None = None,
    confirm_active_recipient: bool = True,
    prompt_text: str | None = None,
    edit_message: bool = False,
    log_edit_failure: bool = False,
) -> bool:
    if active_recipient_id is None and confirm_active_recipient:
        async with session_factory() as session:
            user = await get_or_create_user(session, actor_telegram_id)
            active_recipient = await get_latest_active_recipient(session, user.id)
            log_event(
                logger,
                "INFO",
                "bot_payment_details_update_started",
                "Пользователь начал изменение платежных данных",
                telegram_user_id=actor_telegram_id,
                user_id=user.id,
                active_recipient_id=getattr(active_recipient, "id", None),
            )
        active_recipient_id = active_recipient.id if active_recipient is not None else None
    else:
        async with session_factory() as session:
            user = await get_or_create_user(session, actor_telegram_id)
            log_event(
                logger,
                "INFO",
                "bot_payment_details_update_started",
                "Пользователь начал изменение платежных данных",
                telegram_user_id=actor_telegram_id,
                user_id=user.id,
                active_recipient_id=active_recipient_id,
            )
    payment_state_data: dict[str, int | str | None] = {"active_recipient_id": active_recipient_id}
    if not confirm_active_recipient:
        payment_state_data["confirm_active_recipient"] = False
    if isinstance(state.storage, DatabaseFSMStorage):
        payment_state_data["payment_step_id"] = uuid4().hex
        if message is not None and not edit_message:
            payment_state_data["opened_by_message_id"] = message.message_id
        accepted = await state.storage.replace_state_for_update(
            state.key, RegistrationFSM.payment_details, payment_state_data,
            update_id=update_id,
            message_id=message.message_id if message is not None and callback_query_id is None else None,
            callback_query_id=callback_query_id,
        )
        if not accepted:
            return False
    else:
        await state.clear()
        await state.set_state(RegistrationFSM.payment_details)
        await state.set_data(payment_state_data)
    text = prompt_text or payment_details_message()
    if edit_message:
        if message is None:
            return True
        try:
            await message.edit_text(text, reply_markup=None)
        except Exception as exc:  # noqa: BLE001
            if log_edit_failure:
                log_event(
                    logger,
                    "WARNING",
                    "telegram_api_call_failed",
                    "Ошибка вызова Telegram API",
                    telegram_user_id=actor_telegram_id,
                    operation="message.edit_text",
                    error_type=type(exc).__name__,
                )
        return True
    if message is None:
        return True
    await _safe_message_answer(message, actor_telegram_id, text, reply_markup=ReplyKeyboardRemove())
    return True


def _insert_sensitive_message(session):
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return pg_insert(BotSensitiveMessage)
    if dialect == "sqlite":
        return sqlite_insert(BotSensitiveMessage)
    raise NotImplementedError(f"Unsupported dialect for sensitive messages: {dialect}")


async def _mark_sensitive_message(session, message: Message) -> bool:
    statement = _insert_sensitive_message(session).values(
        telegram_chat_id=message.chat.id, telegram_message_id=message.message_id
    )
    identifier = await session.scalar(
        statement.on_conflict_do_nothing(
            index_elements=[
                BotSensitiveMessage.telegram_chat_id,
                BotSensitiveMessage.telegram_message_id,
            ],
        ).returning(BotSensitiveMessage.telegram_message_id)
    )
    return identifier is not None


def _matches_payment_step(step, expected_id: str | None) -> bool:
    return (
        step is not None
        and step.state == RegistrationFSM.payment_details.state
        and step.data.get("payment_step_id") == expected_id
    )


async def _reserve_payment_input(
    message: Message, state: FSMContext, session_factory, update_id: int,
) -> str | None:
    expected_id = (await state.get_data()).get("payment_step_id")
    async with session_factory() as session:
        step = await state.storage.lock_state(session, state.key)
        newly_marked = await _mark_sensitive_message(session, message)
        reserved_id = None
        if (
            _matches_payment_step(step, expected_id)
            and state.storage.is_fresh_transition(step, update_id, message.message_id)
            and (newly_marked or step.data.get("pending_message_id") == message.message_id)
        ):
            reserved_id = expected_id or uuid4().hex
            step.data = {
                **step.data,
                "payment_step_id": reserved_id,
                "pending_message_id": message.message_id,
            }
        # The inbox must recognize this input even if saving the profile rolls back.
        await session.commit()
        return reserved_id


async def _save_payment_details(
    message: Message,
    state: FSMContext,
    session_factory: async_sessionmaker,
    settings,
    update_id: int,
) -> None:
    raw_text = (message.text or "").strip()
    if not raw_text:
        await _safe_message_answer(
            message,
            message.from_user.id,
            "Отправьте непустые платёжные данные одним сообщением.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    storage = state.storage
    if isinstance(storage, DatabaseFSMStorage):
        expected_id = await _reserve_payment_input(message, state, session_factory, update_id)
        if expected_id is None:
            return

    async with session_factory() as session:
        if isinstance(storage, DatabaseFSMStorage):
            step = await storage.lock_state(session, state.key)
            if (
                not _matches_payment_step(step, expected_id)
                or not storage.is_fresh_transition(step, update_id, message.message_id)
                or step.data.get("pending_message_id") != message.message_id
            ):
                return
            data = step.data
        else:
            step = None
            if not await _mark_sensitive_message(session, message):
                return
            data = await state.get_data()

        active_recipient_id = data.get("active_recipient_id")
        confirm_active_recipient = data.get("confirm_active_recipient", True)
        user = await get_or_create_user(session, message.from_user.id)
        active_recipient = None
        if confirm_active_recipient and active_recipient_id is not None:
            active_recipient = await session.get(PayoutRecipient, active_recipient_id)
            if active_recipient is not None and active_recipient.user_id != user.id:
                active_recipient = None
        if confirm_active_recipient and active_recipient is None:
            active_recipient = await get_latest_active_recipient(session, user.id)
        await save_profile_and_snapshot(
            session,
            user=user,
            payload=raw_text,
            active_recipient=active_recipient,
        )
        if step is not None:
            step.state = None
            step.data = {}
            storage.record_transition(step, update_id, message.message_id)
        await session.commit()
    if step is None:
        await state.clear()
    log_event(
        logger,
        "INFO",
        "bot_payment_details_update_completed",
        "Платёжные данные пользователя обновлены",
        telegram_user_id=message.from_user.id,
        user_id=user.id,
    )
    await _safe_message_answer(
        message,
        message.from_user.id,
        "Платёжные данные сохранены.",
        reply_markup=_main_keyboard_for(message, settings),
    )


def build_router(session_factory: async_sessionmaker, _settings) -> Router:
    router = Router()

    # Consume rejected profile requests before they can become FSM or inbox input.
    @router.message(
        F.text == MY_DATA_BUTTON_TEXT,
        lambda message: (
            message.chat.type != "private"
            or message.from_user is None
            or message.chat.id != message.from_user.id
        ),
    )
    async def ignore_my_data_outside_own_chat(message: Message) -> None:
        return

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext, event_update: Update):
        storage = state.storage
        async with session_factory() as session:
            row = None
            if isinstance(storage, DatabaseFSMStorage):
                row = await storage.lock_or_create_state(session, state.key)
                if not storage.is_fresh_transition(row, event_update.update_id, message.message_id):
                    return
            user, needs_name = await start_user(session, message.from_user.id)
            needs_group = not needs_name and user.registration_completed_at is None
            next_state = (
                RegistrationFSM.registration_full_name if needs_name
                else RegistrationFSM.registration_study_group if needs_group
                else None
            )
            if row is not None:
                storage.record_transition(row, event_update.update_id, message.message_id)
                row.state = next_state.state if next_state is not None else None
                row.data = {}
                row.inbox_trusted_after_start = True
            await session.commit()
        log_event(
            logger,
            "INFO",
            "bot_start_received",
            "Пользователь отправил /start",
            telegram_user_id=message.from_user.id,
            is_admin=await _is_admin(_settings, message.from_user.id, session_factory),
        )
        if row is None:
            await state.clear()
            await state.set_state(next_state)
        if needs_name:
            log_event(
                logger,
                "INFO",
                "bot_registration_started",
                "Пользователь начал регистрацию",
                telegram_user_id=message.from_user.id,
            )
            await _safe_message_answer(message, message.from_user.id, "Здравствуйте. Для регистрации укажите ФИО.")
            return
        if needs_group:
            await _safe_message_answer(
                message, message.from_user.id, GROUP_PROMPT, reply_markup=ReplyKeyboardRemove()
            )
            return
        main_markup = _main_keyboard_for(message, _settings)
        await _safe_message_answer(
            message,
            message.from_user.id,
            "Вы уже зарегистрированы. Что хотите изменить?",
            reply_markup=main_markup,
        )

    @router.message(Command("admin"))
    async def admin_command(message: Message):
        allowed = await _is_admin(_settings, message.from_user.id, session_factory)
        log_event(
            logger,
            "INFO",
            "bot_admin_entrypoint_requested",
            "Пользователь запросил вход в админку",
            telegram_user_id=message.from_user.id,
            is_admin=allowed,
            mini_app_url_present=bool(_settings.mini_app_url),
        )
        await _show_admin_entrypoint(message, _settings, allowed=allowed)

    @router.message(F.text == ADMIN_ENTRYPOINT_TEXT)
    async def admin_text(message: Message):
        allowed = await _is_admin(_settings, message.from_user.id, session_factory)
        log_event(
            logger,
            "INFO",
            "bot_admin_entrypoint_requested",
            "Пользователь запросил вход в админку",
            telegram_user_id=message.from_user.id,
            is_admin=allowed,
            mini_app_url_present=bool(_settings.mini_app_url),
        )
        await _show_admin_entrypoint(message, _settings, allowed=allowed)

    @router.callback_query(F.data.startswith("admin_invite:"))
    async def admin_invitation_response(callback: CallbackQuery):
        parts = (callback.data or "").split(":")
        if (
            len(parts) != 3
            or parts[1] not in {"accept", "decline"}
            or not parts[2].isdecimal()
            or callback.message is None
            or callback.message.chat.type != "private"
        ):
            await _safe_callback_answer(callback, callback.from_user.id, "Неверное приглашение.", show_alert=True)
            return
        invitation_id = int(parts[2])
        if invitation_id <= 0:
            await _safe_callback_answer(callback, callback.from_user.id, "Неверное приглашение.", show_alert=True)
            return
        try:
            async with session_factory() as session:
                outcome = await decide_invitation(
                    session,
                    invitation_id=invitation_id,
                    actor_id=callback.from_user.id,
                    accept=parts[1] == "accept",
                    owner_ids=_settings.admin_ids_set,
                )
                await session.commit()
        except AccessDenied:
            await _safe_callback_answer(
                callback, callback.from_user.id,
                "Это приглашение адресовано другому пользователю.", show_alert=True,
            )
            return
        except ValueError:
            await _safe_callback_answer(
                callback, callback.from_user.id,
                "Приглашение больше недействительно.", show_alert=True,
            )
            return
        responses = {
            "accepted": "Доступ администратора предоставлен. Используйте /admin.",
            "declined": "Приглашение отклонено.",
            "expired": "Срок приглашения истёк.",
            "cancelled": "Приглашение отменено.",
            "missing": "Приглашение не найдено.",
        }
        reply = responses.get(outcome, "Приглашение уже обработано.")
        if callback.message is not None:
            try:
                await callback.message.edit_text(reply, reply_markup=None)
            except Exception as exc:  # noqa: BLE001
                log_event(
                    logger, "WARNING", "telegram_invitation_message_edit_failed",
                    "Не удалось обновить приглашение в Telegram",
                    telegram_user_id=callback.from_user.id,
                    invitation_id=invitation_id,
                    error_type=type(exc).__name__,
                )
        await _safe_callback_answer(callback, callback.from_user.id, reply, show_alert=False)

    @router.message(RegistrationFSM.registration_full_name)
    async def save_registration_name(message: Message, state: FSMContext):
        full_name = (message.text or "").strip()
        if not full_name:
            await _safe_message_answer(message, message.from_user.id, "Введите ФИО.")
            return
        async with session_factory() as session:
            user = await upsert_full_name(session, message.from_user.id, full_name)
            active_recipient = await get_latest_active_recipient(session, user.id)
            await session.commit()
        await state.clear()
        await state.set_state(RegistrationFSM.registration_study_group)
        await state.update_data(active_recipient_id=active_recipient.id if active_recipient is not None else None)
        await _safe_message_answer(
            message, message.from_user.id, f"ФИО сохранено. {GROUP_PROMPT}", reply_markup=ReplyKeyboardRemove()
        )

    @router.message(RegistrationFSM.registration_study_group)
    async def save_registration_group(message: Message, state: FSMContext):
        async with session_factory() as session:
            user = await get_or_create_user(session, message.from_user.id)
            if user.full_name == "Без ФИО":
                await state.set_state(RegistrationFSM.registration_full_name)
                await _safe_message_answer(message, message.from_user.id, "Для регистрации укажите ФИО.")
                return
            try:
                await set_user_study_group(session, user, message.text or "", complete_registration=True)
            except ValueError as exc:
                await _safe_message_answer(message, message.from_user.id, str(exc))
                return
            active_recipient = await get_latest_active_recipient(session, user.id)
            await session.commit()
        await state.set_state(RegistrationFSM.payment_decision)
        await state.update_data(active_recipient_id=active_recipient.id if active_recipient is not None else None)
        await _safe_message_answer(
            message,
            message.from_user.id,
            "Группа сохранена. Хотите добавить платёжные данные сейчас?",
            reply_markup=payment_decision_keyboard(),
        )

    @router.message(RegistrationFSM.change_full_name)
    async def save_changed_name(message: Message, state: FSMContext):
        full_name = (message.text or "").strip()
        if not full_name:
            await _safe_message_answer(message, message.from_user.id, "Введите новое ФИО.")
            return
        async with session_factory() as session:
            await upsert_full_name(session, message.from_user.id, full_name)
            await session.commit()
        await state.clear()
        await _safe_message_answer(
            message,
            message.from_user.id,
            "ФИО обновлено.",
            reply_markup=_main_keyboard_for(message, _settings),
        )

    @router.message(RegistrationFSM.change_study_group)
    async def save_changed_group(message: Message, state: FSMContext):
        async with session_factory() as session:
            user = await get_or_create_user(session, message.from_user.id)
            try:
                group = await set_user_study_group(session, user, message.text or "")
            except ValueError as exc:
                await _safe_message_answer(message, message.from_user.id, str(exc))
                return
            await session.commit()
        await state.clear()
        await _safe_message_answer(
            message,
            message.from_user.id,
            f"Учебная группа изменена: {group.display_code}.",
            reply_markup=_main_keyboard_for(message, _settings),
        )

    @router.message(RegistrationFSM.payment_decision, F.text == YES_BUTTON_TEXT)
    async def yes_fill_payment(message: Message, state: FSMContext, event_update: Update):
        data = await state.get_data()
        await _start_payment_details_flow(
            message,
            state,
            session_factory,
            actor_telegram_id=message.from_user.id,
            update_id=event_update.update_id,
            active_recipient_id=data.get("active_recipient_id"),
        )

    @router.message(RegistrationFSM.payment_decision, F.text == PAYMENT_LATER_BUTTON_TEXT)
    async def maybe_later(message: Message, state: FSMContext):
        await state.clear()
        main_markup = _main_keyboard_for(message, _settings)
        await _safe_message_answer(
            message,
            message.from_user.id,
            "Готово, вы зарегистрированы. Платёжные данные можно добавить позже через меню.",
            reply_markup=main_markup,
        )

    @router.message(RegistrationFSM.payment_decision, F.text)
    async def payment_decision_invalid(message: Message):
        await _safe_message_answer(
            message,
            message.from_user.id,
            "Выберите одну из кнопок.",
            reply_markup=payment_decision_keyboard(),
        )

    @router.message(F.text == MY_DATA_BUTTON_TEXT)
    async def my_data(message: Message):
        async with session_factory() as session:
            user = await get_or_create_user(session, message.from_user.id)
            profile = await get_payment_profile(session, user.id)
            group = await get_user_study_group(session, user)
            summary = f"ФИО: {user.full_name}\nУчебная группа: {group.display_code if group else 'не указана'}"
            text = (
                f"{summary}\nПлатёжные данные: не заполнены"
                if profile is None
                else f"{summary}\nПлатёжные данные:\n{profile.raw_payment_details}"
            )
        await _safe_message_answer(
            message,
            message.from_user.id,
            text,
            reply_markup=_main_keyboard_for(message, _settings),
        )

    @router.message(F.text == CHANGE_NAME_BUTTON_TEXT)
    async def change_name(message: Message, state: FSMContext, event_update: Update):
        if isinstance(state.storage, DatabaseFSMStorage):
            if not await state.storage.replace_state_for_update(
                state.key, RegistrationFSM.change_full_name, {},
                update_id=event_update.update_id, message_id=message.message_id,
            ):
                return
        else:
            await state.clear()
            await state.set_state(RegistrationFSM.change_full_name)
        await _safe_message_answer(message, message.from_user.id, "Введите новое ФИО.")

    @router.message(F.text == CHANGE_GROUP_BUTTON_TEXT)
    async def change_group(message: Message, state: FSMContext, event_update: Update):
        storage = state.storage
        async with session_factory() as session:
            row = None
            if isinstance(storage, DatabaseFSMStorage):
                row = await storage.lock_or_create_state(session, state.key)
                if not storage.is_fresh_transition(row, event_update.update_id, message.message_id):
                    return
            user, needs_name = await start_user(session, message.from_user.id)
            registered = user.registration_completed_at is not None
            next_state = (
                RegistrationFSM.change_study_group if registered
                else RegistrationFSM.registration_full_name if needs_name
                else RegistrationFSM.registration_study_group
            )
            if row is not None:
                storage.record_transition(row, event_update.update_id, message.message_id)
                row.state = next_state.state
                row.data = {}
            await session.commit()
        if row is None:
            await state.clear()
            await state.set_state(next_state)
        if not registered:
            await _safe_message_answer(
                message, message.from_user.id,
                "Для регистрации укажите ФИО." if needs_name else GROUP_PROMPT,
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        await _safe_message_answer(
            message, message.from_user.id, "Введите новую учебную группу.", reply_markup=ReplyKeyboardRemove()
        )

    @router.message(F.text.in_([PAYMENT_DETAILS_BUTTON_TEXT, PAYMENT_DETAILS_BUTTON_TEXT_ALT]))
    async def payment_start(message: Message, state: FSMContext, event_update: Update):
        await _start_payment_details_flow(
            message, state, session_factory,
            actor_telegram_id=message.from_user.id, update_id=event_update.update_id,
        )

    @router.message(F.text == CHANGE_PAYMENT_DETAILS_BUTTON_TEXT)
    async def change_payment_details(message: Message, state: FSMContext, event_update: Update):
        await _start_payment_details_flow(
            message,
            state,
            session_factory,
            actor_telegram_id=message.from_user.id,
            update_id=event_update.update_id,
            confirm_active_recipient=False,
        )

    @router.message(RegistrationFSM.payment_details, Command("cancel"))
    async def cancel_payment_details(message: Message, state: FSMContext, event_update: Update):
        if isinstance(state.storage, DatabaseFSMStorage):
            expected_id = (await state.get_data()).get("payment_step_id")
            async with session_factory() as session:
                step = await state.storage.lock_state(session, state.key)
                if (
                    not _matches_payment_step(step, expected_id)
                    or not state.storage.is_fresh_transition(step, event_update.update_id, message.message_id)
                ):
                    return
                step.state = None
                step.data = {}
                state.storage.record_transition(step, event_update.update_id, message.message_id)
                await session.commit()
        else:
            await state.clear()
        await _safe_message_answer(
            message,
            message.from_user.id,
            "Ввод платёжных данных отменён.",
            reply_markup=_main_keyboard_for(message, _settings),
        )

    @router.message(RegistrationFSM.payment_details, F.text == CHAT_ENTRYPOINT_TEXT)
    async def chat_during_payment_details(message: Message):
        await _safe_message_answer(
            message,
            message.from_user.id,
            "Завершите ввод платёжных данных или отправьте /cancel.",
            reply_markup=ReplyKeyboardRemove(),
        )

    @router.message(RegistrationFSM.payment_details, F.text, ~F.text.lstrip().startswith("/"))
    async def payment_details(message: Message, state: FSMContext, event_update: Update):
        await _save_payment_details(message, state, session_factory, _settings, event_update.update_id)

    @router.callback_query(F.data.startswith("fill_payment:"))
    async def fill_payment(callback: CallbackQuery, state: FSMContext, event_update: Update):
        recipient_id = int(callback.data.split(":", 1)[1])
        async with session_factory() as session:
            user = await get_or_create_user(session, callback.from_user.id)
            recipient = await session.scalar(
                select(PayoutRecipient).where(PayoutRecipient.id == recipient_id, PayoutRecipient.user_id == user.id)
            )
            if recipient is None:
                log_event(
                    logger,
                    "WARNING",
                    "bot_callback_rejected",
                    "Callback отклонён",
                    telegram_user_id=callback.from_user.id,
                    callback_type="fill_payment",
                    reason="recipient_not_found",
                )
                await _safe_callback_answer(
                    callback,
                    callback.from_user.id,
                    "Не удалось открыть данные.",
                    show_alert=False,
                )
                return
        opened = await _start_payment_details_flow(
            callback.message,
            state,
            session_factory,
            actor_telegram_id=callback.from_user.id,
            update_id=event_update.update_id,
            callback_query_id=callback.id,
            active_recipient_id=recipient_id,
            prompt_text=PAYMENT_DETAILS_EDIT_PROMPT,
            edit_message=True,
        )
        await _safe_callback_answer(
            callback, callback.from_user.id, "Введите платёжные данные." if opened else None, show_alert=False,
        )

    @router.callback_query(F.data.startswith("confirm_profile:"))
    @router.callback_query(F.data.startswith(CONFIRM_PROFILE_PREFIX))
    async def confirm_saved_data(callback: CallbackQuery):
        actor_id = callback.from_user.id
        legacy = callback.data.startswith("confirm_profile:")
        prefix = "confirm_profile:" if legacy else CONFIRM_PROFILE_PREFIX
        recipient_key, separator, token = callback.data.removeprefix(prefix).partition(":")
        if (
            not recipient_key.isascii()
            or not recipient_key.isdecimal()
            or len(recipient_key) > 10
            or not 1 <= int(recipient_key) <= 2_147_483_647
            or (legacy and separator)
            or (not legacy and (len(token) != 32 or any(char not in "0123456789abcdef" for char in token)))
        ):
            await _safe_callback_answer(callback, actor_id, "Не удалось подтвердить данные.", show_alert=False)
            return
        recipient_id = int(recipient_key)
        async with session_factory() as session:
            user = await get_user_by_telegram_id(session, actor_id)
            if user is None:
                result = None
            else:
                result = await confirm_saved_profile(
                    session, recipient_id=recipient_id, user_id=user.id, token=token if separator else None,
                )
                if result.status == ProfileConfirmationStatus.confirmed:
                    await session.commit()

        if result is None or result.status == ProfileConfirmationStatus.invalid:
            log_event(
                logger,
                "WARNING",
                "bot_callback_rejected",
                "Callback отклонён",
                telegram_user_id=actor_id,
                callback_type="confirm_profile",
                reason="recipient_not_found_or_invalid_status",
            )
            await _safe_callback_answer(callback, actor_id, "Не удалось подтвердить данные.", show_alert=False)
            return
        if result.status == ProfileConfirmationStatus.already_confirmed:
            if isinstance(callback.message, Message):
                with suppress(Exception):
                    await callback.message.edit_reply_markup(reply_markup=None)
            await _safe_callback_answer(callback, actor_id, PAYMENT_DETAILS_ALREADY_CONFIRMED_TEXT, show_alert=False)
            return
        if result.status == ProfileConfirmationStatus.stale:
            refreshed = False
            if (
                result.payout is not None
                and isinstance(callback.message, Message)
                and callback.message.chat.type == "private"
                and callback.message.chat.id == actor_id
            ):
                try:
                    payout = result.payout
                    period = format_payout_period_label(
                        payout.period_start_day,
                        payout.period_start_month,
                        payout.period_end_day,
                        payout.period_end_month,
                    )
                    text, keyboard = build_payout_notice(
                        f"Сверьте платёжные данные для выплаты за период {period}.",
                        recipient_id,
                        result.profile,
                        review_period=period,
                    )
                    try:
                        await callback.message.edit_text(text, reply_markup=keyboard)
                    except TelegramBadRequest as exc:
                        # Telegram reports identical edits as errors even though the review is already visible.
                        if "message is not modified" not in exc.message.lower():
                            await callback.message.answer(text, reply_markup=keyboard)
                    refreshed = True
                except Exception as exc:  # noqa: BLE001
                    log_event(
                        logger,
                        "WARNING",
                        "bot_payment_review_refresh_failed",
                        "Не удалось обновить сверку платёжных данных",
                        telegram_user_id=actor_id,
                        error_type=type(exc).__name__,
                    )
            await _safe_callback_answer(
                callback,
                actor_id,
                "Сверьте платёжные данные в сообщении от бота."
                if refreshed else "Откройте уведомление о выплате в личном чате с ботом и сверьте данные заново.",
                show_alert=False,
            )
            return

        log_event(
            logger,
            "INFO",
            "bot_profile_confirmed",
            "Пользователь подтвердил профиль",
            telegram_user_id=callback.from_user.id,
            user_id=user.id,
        )
        if callback.message is not None:
            try:
                await callback.message.edit_text(PAYMENT_DETAILS_CONFIRM_TEXT, reply_markup=None)
            except Exception as exc:  # noqa: BLE001
                log_event(
                    logger,
                    "WARNING",
                    "telegram_api_call_failed",
                    "Ошибка вызова Telegram API",
                    telegram_user_id=callback.from_user.id,
                    operation="message.edit_text",
                    error_type=type(exc).__name__,
                )
        await _safe_callback_answer(
            callback,
            callback.from_user.id,
            PAYMENT_DETAILS_CONFIRM_TEXT,
            show_alert=False,
        )


    if _settings.chat_entrypoint_enabled and _settings.chat_inbox_enabled:
        @router.message(StateFilter(None), F.chat.type == "private", F.text == CHAT_ENTRYPOINT_TEXT)
        async def chat_entrypoint(message: Message):
            if message.from_user is None or message.from_user.is_bot:
                return
            async with session_factory() as session:
                user = await get_user_by_telegram_id(session, message.from_user.id)
                if user is None or user.registration_completed_at is None:
                    return
            await _safe_message_answer(message, message.from_user.id, "Напишите сообщение администратору.")

    if _settings.chat_inbox_enabled:
        @router.message(
            StateFilter(None),
            F.chat.type == "private",
            F.text,
            ~F.text.startswith("/"),
        )
        async def incoming_chat_text(message: Message, state: FSMContext):
            if message.from_user is None or message.from_user.is_bot:
                return
            async with session_factory() as session:
                if isinstance(state.storage, DatabaseFSMStorage) and not await state.storage.accepts_inbox_input(
                    session, state.key, message.message_id
                ):
                    return
                user = await get_user_by_telegram_id(session, message.from_user.id)
                if user is None or user.registration_completed_at is None:
                    return
                consumed = await session.get(
                    BotSensitiveMessage,
                    (message.chat.id, message.message_id),
                )
                if consumed is not None:
                    return
                conversation = await get_or_create_conversation(session, user_id=user.id)
                await record_incoming_message(
                    session,
                    conversation_id=conversation.id,
                    telegram_chat_id=message.chat.id,
                    telegram_message_id=message.message_id,
                    text=message.text,
                    reply_to_telegram_message_id=(
                        message.reply_to_message.message_id if message.reply_to_message is not None else None
                    ),
                    source="telegram_reply" if message.reply_to_message is not None else "telegram",
                )
                await session.commit()

        @router.message(
            StateFilter(None),
            F.chat.type == "private",
            F.photo | F.document | F.voice,
        )
        async def incoming_chat_attachment(message: Message, state: FSMContext):
            if message.from_user is None or message.from_user.is_bot:
                return
            if message.caption and message.caption.lstrip().startswith("/"):
                return
            async with session_factory() as session:
                if isinstance(state.storage, DatabaseFSMStorage) and not await state.storage.accepts_inbox_input(
                    session, state.key, message.message_id
                ):
                    return
                user = await get_user_by_telegram_id(session, message.from_user.id)
                if user is None or user.registration_completed_at is None:
                    return
                consumed = await session.get(BotSensitiveMessage, (message.chat.id, message.message_id))
                if consumed is not None:
                    return
                conversation = await get_or_create_conversation(session, user_id=user.id)
                await record_incoming_attachment(session, conversation_id=conversation.id, message=message)
                await session.commit()

    return router
