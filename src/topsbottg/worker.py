from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from topsbottg.access import get_principal
from topsbottg.admin_events import ADMIN_EVENT_DIRECTORY_CHANGED
from topsbottg.attachment_staging import (
    cleanup_staging,
    release_staging_reference,
    remove_staged_file,
    staging_path,
)
from topsbottg.chat_outbox import (
    CHAT_MEDIA_SEND_TIMEOUT_SECONDS,
    claim_chat_outbox,
    settle_chat_outbox,
)
from topsbottg.models import (
    AdminInvitation,
    Payout,
    PayoutDeliveryFailure,
    PayoutReadyNotification,
    PayoutRecipient,
    PayoutStatus,
    RecipientStatus,
)
from topsbottg.payout_notice import build_payout_notice
from topsbottg.services import (
    ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
    claim_pending_recipients,
    claim_ready_notifications,
    finalize_payout_after_worker,
    finalize_settled_payouts,
    get_payment_profile,
    payout_send_lock,
    queue_admin_event,
    recover_stale_sending,
    render_message_template,
    settle_ready_notification,
)


class MessageSender(Protocol):
    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup=None,
    ) -> object: ...


# Aiogram allows 60 seconds for these sends; allow for timeout rounding.
WORKER_SEND_HEALTH_WINDOW = 65
WORKER_HEARTBEAT_MAX_AGE = 30


@dataclass
class WorkerProgress:
    send_deadline: float | None = None
    last_send_finished: float | None = None


def worker_heartbeat_status(stamp: float | None, now: float, progress: WorkerProgress | None = None) -> str:
    if progress is not None:
        if progress.send_deadline is not None:
            return "ok" if now <= progress.send_deadline else "heartbeat_stale"
        if progress.last_send_finished is not None:
            stamp = max(stamp, progress.last_send_finished) if stamp is not None else progress.last_send_finished
    if stamp is None:
        return "heartbeat_missing"
    return "heartbeat_stale" if now - stamp > WORKER_HEARTBEAT_MAX_AGE else "ok"


class _TrackedSender:
    def __init__(self, bot: MessageSender, progress: WorkerProgress) -> None:
        self.bot = bot
        self.progress = progress

    async def send_message(self, chat_id: int | str, text: str, reply_markup=None) -> object:
        loop = asyncio.get_running_loop()
        self.progress.send_deadline = loop.time() + WORKER_SEND_HEALTH_WINDOW
        try:
            return await self.bot.send_message(chat_id, text, reply_markup=reply_markup)
        finally:
            self.progress.last_send_finished = loop.time()
            self.progress.send_deadline = None


async def process_recipient(
    bot: MessageSender, session_factory: async_sessionmaker, settings, recipient_id: int
) -> None:
    async with session_factory() as session:
        payout_id = await session.scalar(select(PayoutRecipient.payout_id).where(PayoutRecipient.id == recipient_id))
        if payout_id is None:
            return
        # Держим блокировку в сессии отправки: отмена и удаление в других процессах ждут её освобождения.
        async with payout_send_lock(payout_id, session):
            recipient = await session.scalar(
                select(PayoutRecipient)
                .options(selectinload(PayoutRecipient.user))
                .options(selectinload(PayoutRecipient.payout))
                .where(PayoutRecipient.id == recipient_id)
            )
            if recipient is None or recipient.status != RecipientStatus.sending.value:
                return
            payout = recipient.payout
            if payout.deleted_at is not None or payout.status in {
                PayoutStatus.cancelled.value,
                PayoutStatus.completed.value,
            }:
                recipient.status = RecipientStatus.cancelled.value
                return
            profile = await get_payment_profile(session, recipient.user_id)
            has_profile = profile is not None
            chat_id = recipient.user.telegram_id
            failure = None
            retry_not_before = None
            try:
                text, keyboard = build_payout_notice(render_message_template(payout), recipient.id, profile)
            except Exception:  # noqa: BLE001
                failure = PayoutDeliveryFailure.local_error
            else:
                try:
                    await bot.send_message(chat_id, text, reply_markup=keyboard)
                except TelegramRetryAfter as exc:
                    if exc.retry_after > 0:
                        with contextlib.suppress(OverflowError):
                            retry_not_before = datetime.now(UTC) + timedelta(seconds=exc.retry_after)
                    failure = (
                        PayoutDeliveryFailure.rate_limited
                        if retry_not_before is not None
                        else PayoutDeliveryFailure.outcome_unknown
                    )
                except (
                    TelegramBadRequest,
                    TelegramEntityTooLarge,
                    TelegramForbiddenError,
                    TelegramMigrateToChat,
                    TelegramNotFound,
                    TelegramUnauthorizedError,
                ):
                    failure = PayoutDeliveryFailure.rejected
                except Exception:  # noqa: BLE001
                    # A lost or invalid response does not prove that the API rejected the message.
                    failure = PayoutDeliveryFailure.outcome_unknown
            updated = await session.get(PayoutRecipient, recipient_id)
            if updated is None or updated.status != RecipientStatus.sending.value:
                return
            if failure is None:
                updated.status = RecipientStatus.sent.value if has_profile else RecipientStatus.payment_required.value
                updated.sent_at = datetime.now(UTC)
                reason = "worker_sent" if has_profile else "worker_payment_required"
            else:
                updated.status = RecipientStatus.failed.value
                updated.failed_at = datetime.now(UTC)
                updated.failure_code = failure.value
                updated.failure_reason = failure.message
                updated.retry_not_before = retry_not_before
                reason = "worker_failed"
            queue_admin_event(
                session, ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED, {"payout_id": payout_id, "reason": reason}
            )


async def deliver_ready_notifications(
    bot: MessageSender, session_factory: async_sessionmaker, settings, *, stop_event: asyncio.Event | None = None,
) -> None:
    for _ in range(5):
        if stop_event is not None and stop_event.is_set():
            return
        async with session_factory() as session:
            rows = await claim_ready_notifications(session, limit=1)
            if not rows:
                return
            row = rows[0]
            message_id, chat_id, message = row.id, row.telegram_id, row.message
            await session.commit()
        await deliver_ready_notification(bot, session_factory, message_id, chat_id, message, settings)


async def deliver_ready_notification(
    bot: MessageSender, session_factory: async_sessionmaker, message_id: int, chat_id: int, message: str, settings
) -> None:
    async with session_factory() as session:
        notification = await session.get(PayoutReadyNotification, message_id)
        if notification is None:
            return
        async with payout_send_lock(notification.payout_id, session):
            notification = await session.scalar(
                select(PayoutReadyNotification)
                .where(PayoutReadyNotification.id == message_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            payout = (
                await session.scalar(
                    select(Payout)
                    .where(Payout.id == notification.payout_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if notification is not None
                else None
            )
            if (
                notification is None
                or notification.delivered_at is not None
                or notification.discarded_at is not None
            ):
                return
            statuses = list(
                await session.scalars(
                    select(PayoutRecipient.status).where(PayoutRecipient.payout_id == notification.payout_id)
                )
            )
            active = [status for status in statuses if status != RecipientStatus.cancelled.value]
            ready = (
                payout is not None
                and payout.deleted_at is None
                and payout.status in {PayoutStatus.sent.value, PayoutStatus.partially_failed.value}
                and active
                and RecipientStatus.payment_received.value in active
                and all(
                    status in {RecipientStatus.payment_received.value, RecipientStatus.paid.value} for status in active
                )
            )
            if not ready:
                await settle_ready_notification(session, message_id, discard=True)
                return
            # Перед отправкой проверяем, что адресату не отозвали доступ.
            if not await get_principal(session, notification.telegram_id, settings.admin_ids_set):
                await settle_ready_notification(session, message_id, discard=True)
                return
            error: Exception | None = None
            try:
                await bot.send_message(chat_id, message)
            except Exception as exc:  # noqa: BLE001
                error = exc
            await settle_ready_notification(session, message_id, error)


def _admin_invitation_keyboard(invitation_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="Принять", callback_data=f"admin_invite:accept:{invitation_id}"
            ),
            InlineKeyboardButton(
                text="Отклонить", callback_data=f"admin_invite:decline:{invitation_id}"
            ),
        ]]
    )


async def deliver_admin_invitations(
    bot: MessageSender, session_factory: async_sessionmaker, *, stop_event: asyncio.Event | None = None,
) -> None:
    """Резервируем отправку до Telegram API. Неопределённые результаты не повторяем."""
    now = datetime.now(UTC)
    async with session_factory() as session:
        expired = await session.execute(
            update(AdminInvitation)
            .where(AdminInvitation.status == "pending", AdminInvitation.expires_at <= now)
            .values(status="expired", decided_at=now)
        )
        # Незавершённый вызов Telegram мог доставить сообщение. Повтор запрещён.
        stalled = await session.execute(
            update(AdminInvitation)
            .where(
                AdminInvitation.status == "pending",
                AdminInvitation.delivery_state == "sending",
                AdminInvitation.updated_at < now - timedelta(minutes=2),
            )
            .values(delivery_state="unknown", last_delivery_error="delivery_outcome_unknown")
        )
        if expired.rowcount or stalled.rowcount:
            queue_admin_event(session, ADMIN_EVENT_DIRECTORY_CHANGED)
        await session.commit()

    for _ in range(10):
        if stop_event is not None and stop_event.is_set():
            return
        async with session_factory() as session:
            now = datetime.now(UTC)
            invitation = await session.scalar(
                select(AdminInvitation)
                .where(
                    AdminInvitation.status == "pending",
                    AdminInvitation.delivery_state == "queued",
                    AdminInvitation.expires_at > now,
                )
                .order_by(AdminInvitation.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if invitation is None:
                break
            invitation.delivery_state = "sending"
            invitation_id = invitation.id
            target_id = invitation.target_telegram_id
            queue_admin_event(session, ADMIN_EVENT_DIRECTORY_CHANGED)
            await session.commit()

        error: Exception | None = None
        try:
            await bot.send_message(
                target_id,
                "Вас приглашают стать администратором TOPSBOT. Подтвердите или отклоните приглашение.",
                reply_markup=_admin_invitation_keyboard(invitation_id),
            )
        except Exception as exc:  # noqa: BLE001
            error = exc

        async with session_factory() as session:
            invitation = await session.scalar(
                select(AdminInvitation)
                .where(AdminInvitation.id == invitation_id)
                .with_for_update()
            )
            if invitation is None or invitation.delivery_state != "sending":
                continue
            if error is None:
                invitation.delivery_state = "delivered"
                invitation.delivered_at = datetime.now(UTC)
                invitation.last_delivery_error = None
            else:
                # Ошибка сети не доказывает, что Telegram не доставил сообщение.
                invitation.delivery_state = "unknown"
                invitation.last_delivery_error = type(error).__name__[:80]
            queue_admin_event(session, ADMIN_EVENT_DIRECTORY_CHANGED)
            await session.commit()


CHAT_SEND_TIMEOUT_SECONDS = 20


def _chat_delivery_error(exc: Exception) -> tuple[str, bool, float | None]:
    if isinstance(exc, TelegramRetryAfter):
        return "rate_limited", False, float(exc.retry_after)
    if isinstance(exc, TelegramForbiddenError):
        return "blocked", True, None
    if isinstance(exc, TelegramBadRequest):
        message = exc.message.lower()
        if "message to be replied not found" in message or "reply message not found" in message:
            return "reply_unavailable", True, None
        if "chat not found" in message:
            return "chat_not_found", True, None
        return "bad_request", True, None
    if isinstance(exc, TelegramUnauthorizedError):
        return "telegram_unauthorized", True, None
    if isinstance(exc, TelegramServerError):
        return "telegram_server_error", False, None
    if isinstance(exc, TelegramNetworkError):
        return "network_error", False, None
    if isinstance(exc, TimeoutError):
        return "timeout", False, None
    return "send_error", False, None


async def deliver_chat_outbox(
    bot: MessageSender, session_factory: async_sessionmaker,
    staging_dir: str = "/var/lib/topsbottg/chat-staging",
    *,
    stop_event: asyncio.Event | None = None,
) -> None:
    if stop_event is not None and stop_event.is_set():
        return
    async with session_factory() as session:
        claims = await claim_chat_outbox(session, limit=1)
        await session.commit()

    for claim in claims:
        error_code: str | None = None
        retry_after: float | None = None
        permanent = False
        outcome_uncertain = False
        telegram_message_id: int | None = None
        telegram_file_id: str | None = None
        telegram_file_unique_id: str | None = None
        try:
            kwargs = (
                {"reply_parameters": ReplyParameters(message_id=claim.reply_to_telegram_message_id)}
                if claim.reply_to_telegram_message_id is not None else {}
            )
            # Telegram has no upload idempotency token: a crash after send and
            # before the final DB commit can deliver the same media twice.
            if claim.kind == "text":
                operation = bot.send_message(claim.chat_id, claim.text, **kwargs)
            else:
                if claim.staging_key is None:
                    raise FileNotFoundError("staging key missing")
                path = staging_path(staging_dir, claim.staging_key)
                if not path.is_file() or path.is_symlink():
                    raise FileNotFoundError("staged media missing")
                media = FSInputFile(path, filename=claim.filename)
                kwargs["request_timeout"] = CHAT_MEDIA_SEND_TIMEOUT_SECONDS
                if claim.kind == "photo":
                    operation = bot.send_photo(claim.chat_id, media, caption=claim.caption, **kwargs)
                elif claim.kind == "document":
                    operation = bot.send_document(claim.chat_id, media, caption=claim.caption, **kwargs)
                elif claim.kind == "voice":
                    operation = bot.send_voice(claim.chat_id, media, caption=claim.caption, **kwargs)
                else:
                    raise ValueError("unsupported outbox media kind")
            response = await asyncio.wait_for(
                operation,
                timeout=(
                    CHAT_SEND_TIMEOUT_SECONDS
                    if claim.kind == "text" else CHAT_MEDIA_SEND_TIMEOUT_SECONDS
                ),
            )
            telegram_message_id = getattr(response, "message_id", None)
            if type(telegram_message_id) is not int or telegram_message_id <= 0:
                telegram_message_id = None
                error_code = "missing_telegram_message_id"
                outcome_uncertain = True
            if telegram_message_id is not None and claim.kind != "text":
                if claim.kind == "photo":
                    photos = getattr(response, "photo", None) or []
                    media_result = photos[-1] if photos else None
                else:
                    media_result = getattr(response, claim.kind, None)
                telegram_file_id = getattr(media_result, "file_id", None)
                telegram_file_unique_id = getattr(media_result, "file_unique_id", None)
                if not telegram_file_id:
                    telegram_message_id = None
                    error_code = "missing_telegram_file_id"
                    outcome_uncertain = True
        except FileNotFoundError:
            error_code, permanent = "staging_file_missing", True
        except Exception as exc:  # noqa: BLE001
            error_code, permanent, retry_after = _chat_delivery_error(exc)
            outcome_uncertain = isinstance(
                exc, (TelegramNetworkError, TelegramServerError, ClientDecodeError, TimeoutError)
            ) and not isinstance(exc, TelegramEntityTooLarge)

        terminal = False
        async with session_factory() as session:
            changed = await settle_chat_outbox(
                session, claim,
                telegram_message_id=telegram_message_id,
                telegram_file_id=telegram_file_id,
                telegram_file_unique_id=telegram_file_unique_id,
                error_code=error_code,
                retry_after=retry_after,
                permanent=permanent,
                outcome_uncertain=outcome_uncertain,
            )
            if changed:
                from topsbottg.models import ChatMessageOutbox

                row = await session.get(ChatMessageOutbox, claim.id)
                terminal = row is not None and row.status in ("sent", "failed")
            await session.commit()
        if terminal and claim.staging_key and remove_staged_file(staging_dir, claim.staging_key):
            await release_staging_reference(
                session_factory, message_id=claim.message_id, key=claim.staging_key,
            )


async def run_worker(
    bot: Bot, session_factory: async_sessionmaker, settings, stop_event: asyncio.Event,
    heartbeat: Callable[[float], None] | None = None,
    *,
    progress: WorkerProgress | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    sender = _TrackedSender(bot, progress) if progress is not None else bot
    broadcast_interval = 1 / settings.broadcast_rate_per_second
    next_recovery = 0.0
    next_notification = 0.0
    next_invitations = 0.0
    next_chat = 0.0
    next_stage_cleanup = 0.0
    chat_task: asyncio.Task[None] | None = None
    try:
        while not stop_event.is_set():
            now = loop.time()
            # Keep at most one in-flight Telegram upload. Its network timeout may
            # be five minutes; payouts, invitations and heartbeat must continue.
            if chat_task is not None and chat_task.done():
                chat_task.result()  # Fail the worker if delivery crashes unexpectedly.
                chat_task = None
            if now >= next_recovery:
                async with session_factory() as session:
                    await recover_stale_sending(session)
                    await finalize_settled_payouts(session)
                    await session.commit()
                next_recovery = loop.time() + 60
            if now >= next_notification:
                await deliver_ready_notifications(sender, session_factory, settings, stop_event=stop_event)
                next_notification = loop.time() + 5
            if now >= next_invitations:
                await deliver_admin_invitations(sender, session_factory, stop_event=stop_event)
                next_invitations = loop.time() + 5
            if stop_event.is_set():
                break
            if now >= next_chat and chat_task is None:
                chat_task = asyncio.create_task(
                    deliver_chat_outbox(bot, session_factory, settings.chat_staging_dir, stop_event=stop_event),
                    name="chat-outbox-delivery",
                )
                next_chat = loop.time() + 1
            if now >= next_stage_cleanup:
                await cleanup_staging(settings.chat_staging_dir, session_factory)
                next_stage_cleanup = loop.time() + 60
            if stop_event.is_set():
                break
            async with session_factory() as session:
                rows = await claim_pending_recipients(session, limit=1)
                await session.commit()
            if not rows:
                if heartbeat is not None:
                    heartbeat(loop.time())
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=1)
                continue
            payout_ids = {row.payout_id for row in rows}
            for row in rows:
                await process_recipient(sender, session_factory, settings, row.id)
                # Start a full interval after each attempt, including a slow one.
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout_at(loop.time() + broadcast_interval):
                        await stop_event.wait()
            async with session_factory() as session:
                payouts = await session.scalars(
                    select(Payout)
                    .where(
                        Payout.id.in_(payout_ids),
                        Payout.deleted_at.is_(None),
                        Payout.status == PayoutStatus.sending.value,
                    )
                    .order_by(Payout.id)
                )
                for payout in payouts:
                    await finalize_payout_after_worker(session, payout)
                await session.commit()
            if heartbeat is not None:
                heartbeat(loop.time())
    finally:
        if chat_task is not None:
            if not stop_event.is_set() and not chat_task.done():
                chat_task.cancel()
            await asyncio.gather(chat_task, return_exceptions=True)
