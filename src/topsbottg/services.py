from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import weakref
from collections.abc import Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from itertools import batched
from string import Formatter
from uuid import uuid4

from sqlalchemy import and_, delete, event, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, selectinload

from topsbottg.access import require_admin
from topsbottg.admin_events import (
    ADMIN_EVENT_PAYOUT_CHANGED as ADMIN_EVENT_PAYOUT_CHANGED,
)
from topsbottg.admin_events import (
    ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED as ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
)
from topsbottg.admin_events import (
    ADMIN_EVENT_PAYOUTS_CHANGED as ADMIN_EVENT_PAYOUTS_CHANGED,
)
from topsbottg.admin_events import (
    ADMIN_EVENT_USERS_CHANGED as ADMIN_EVENT_USERS_CHANGED,
)
from topsbottg.admin_events import (
    ADMIN_EVENTS_CHANNEL,
    ADMIN_EVENTS_TOKEN_TTL_SECONDS,
    AdminEventsBroadcaster,
    AdminEventsToken,
    notification,
)
from topsbottg.constants import MAX_PAYOUT_MESSAGE_LENGTH
from topsbottg.logging_utils import log_event
from topsbottg.models import (
    AuditLog,
    PaymentProfile,
    PaymentReply,
    Payout,
    PayoutDeliveryFailure,
    PayoutReadyNotification,
    PayoutRecipient,
    PayoutSendReceipt,
    PayoutStatus,
    RecipientStatus,
    StudyGroup,
    User,
)
from topsbottg.payout_notice import MAX_TELEGRAM_MESSAGE_LENGTH, PayoutNoticeTooLong, build_payout_notice
from topsbottg.payout_notice import profile_confirmation_token as profile_confirmation_token
from topsbottg.schemas import PayoutLifecycleConfirmation, PayoutSendPreviewOut, PayoutSendPreviewRecipientOut
from topsbottg.study_groups import normalize_study_group_code

logger = logging.getLogger(__name__)


_send_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


@asynccontextmanager
async def payout_send_lock(payout_id: int, session: AsyncSession):
    """Serialize send/cancel/delete locally and across PostgreSQL processes."""
    lock = _send_locks.get(payout_id)
    if lock is None:
        lock = asyncio.Lock()
        _send_locks[payout_id] = lock
    async with lock:
        try:
            if session.get_bind().dialect.name != "sqlite":
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:namespace, :payout_id)"),
                    {"namespace": 428, "payout_id": payout_id},
                )
            yield
        except BaseException:
            await session.rollback()
            raise
        else:
            await session.commit()


_ADMIN_EVENT_QUEUE_KEY = "_topsbottg_admin_events"


class AdminEventsTokenStore:
    def __init__(self, ttl_seconds: int = ADMIN_EVENTS_TOKEN_TTL_SECONDS) -> None:
        self._ttl_seconds = ttl_seconds
        self._tokens: dict[str, AdminEventsToken] = {}

    def issue(self, telegram_id: int) -> AdminEventsToken:
        self._purge_expired()
        token = secrets.token_urlsafe(32)
        issued = AdminEventsToken(
            token=token,
            expires_at=utcnow() + timedelta(seconds=self._ttl_seconds),
            telegram_id=telegram_id,
        )
        self._tokens[token] = issued
        return issued

    def consume(self, token: str) -> AdminEventsToken | None:
        self._purge_expired()
        return self._tokens.pop(token, None)

    def _purge_expired(self) -> None:
        now = utcnow()
        for token, issued in list(self._tokens.items()):
            if issued.expires_at <= now:
                self._tokens.pop(token, None)


_admin_events_broadcaster = AdminEventsBroadcaster()
_admin_events_token_store = AdminEventsTokenStore()


def configure_admin_events(
    broadcaster: AdminEventsBroadcaster | None = None,
    token_store: AdminEventsTokenStore | None = None,
) -> tuple[AdminEventsBroadcaster, AdminEventsTokenStore]:
    global _admin_events_broadcaster, _admin_events_token_store
    _admin_events_broadcaster = broadcaster or AdminEventsBroadcaster()
    _admin_events_token_store = token_store or AdminEventsTokenStore()
    return _admin_events_broadcaster, _admin_events_token_store


def get_admin_events_broadcaster() -> AdminEventsBroadcaster:
    return _admin_events_broadcaster


def get_admin_events_token_store() -> AdminEventsTokenStore:
    return _admin_events_token_store


def issue_admin_events_token(telegram_id: int) -> AdminEventsToken:
    return _admin_events_token_store.issue(telegram_id)


def consume_admin_events_token(token: str) -> AdminEventsToken | None:
    return _admin_events_token_store.consume(token)


def publish_admin_event(event_type: str, payload: dict[str, object] | None = None) -> None:
    _admin_events_broadcaster.publish(event_type, payload)


def queue_admin_event(session: AsyncSession, event_type: str, payload: dict[str, object] | None = None) -> None:
    transaction = (session.get_nested_transaction() or session.get_transaction())
    if transaction is None:
        raise RuntimeError("admin event queued outside a transaction")
    queued = session.info.setdefault(_ADMIN_EVENT_QUEUE_KEY, {}).setdefault(transaction.sync_transaction, [])
    item = {"event_type": event_type, "payload": payload or {}}
    # Incoming handlers in older deployments may enqueue the same chat event
    # after the storage layer; one refetch per conversation/commit is enough.
    if event_type == "chat.changed" and item in queued:
        return
    queued.append(item)


def queue_admin_events(session: AsyncSession, events: Sequence[tuple[str, dict[str, object] | None]]) -> None:
    for event_type, payload in events:
        queue_admin_event(session, event_type, payload)


@event.listens_for(Session, "before_commit")
def _notify_admin_events(sync_session: Session) -> None:
    transaction = sync_session.get_nested_transaction() or sync_session.get_transaction()
    events = sync_session.info.get(_ADMIN_EVENT_QUEUE_KEY, {})
    if not events.get(transaction) or sync_session.get_bind().dialect.name != "postgresql":
        return
    payloads = {
        payload for item in events[transaction]
        if (payload := notification(item["event_type"], item["payload"])) is not None
    }
    for payload in sorted(payloads):
        # PostgreSQL releases NOTIFY only when this transaction commits.
        sync_session.execute(
            text("SELECT pg_notify(:channel, :payload)"),
            {"channel": ADMIN_EVENTS_CHANNEL, "payload": payload},
        )


@event.listens_for(Session, "after_commit")
def _after_commit(sync_session: Session) -> None:
    transaction = sync_session.get_nested_transaction() or sync_session.get_transaction()
    events = sync_session.info.get(_ADMIN_EVENT_QUEUE_KEY, {})
    queued = events.pop(transaction, [])
    if not queued or sync_session.get_bind().dialect.name == "postgresql":
        return
    if transaction is not None and transaction.parent is not None:
        events.setdefault(transaction.parent, []).extend(queued)
        return
    for queued_event in queued:
        publish_admin_event(queued_event["event_type"], queued_event["payload"])


@event.listens_for(Session, "after_transaction_end")
def _discard_uncommitted_admin_events(sync_session: Session, transaction) -> None:
    if transaction.parent is None:
        sync_session.info.pop(_ADMIN_EVENT_QUEUE_KEY, None)
    else:
        sync_session.info.get(_ADMIN_EVENT_QUEUE_KEY, {}).pop(transaction, None)


DEFAULT_MESSAGE_TEMPLATE = """Всем привет!
Выплачиваем ЗАРПЛАТУ за работу в период {period_label}.

Для получения выплаты проверьте или заполните платежные данные.

Если перевод на ваши данные:
укажите фамилию и имя, номер телефона для перевода / СБП, банк.

Если перевод на чужие данные:
укажите ваши фамилию и имя, имя владельца, номер телефона владельца, банк."""

ACTIVATED_PAYOUT_STATUSES = {
    PayoutStatus.sending.value,
    PayoutStatus.sent.value,
    PayoutStatus.partially_failed.value,
}

PAYMENT_RECEIPT_RECIPIENT_STATUSES = {
    RecipientStatus.sent.value,
    RecipientStatus.payment_required.value,
}

_PAYOUT_PERIOD_MONTH_MAX_DAYS = {
    1: 31,
    2: 29,
    3: 31,
    4: 30,
    5: 31,
    6: 30,
    7: 31,
    8: 31,
    9: 30,
    10: 31,
    11: 30,
    12: 31,
}


def utcnow() -> datetime:
    return datetime.now(UTC)


class SnapshotVersionConflict(ValueError):
    """Recipient payment details changed since the admin reviewed them."""


class PayoutClosedConflict(ValueError):
    """Payment may not be recorded for a closed or cancelled payout."""


class PayoutDeliveryRetryConflict(ValueError):
    """The recorded delivery outcome prohibits retry."""


class PayoutLifecycleConflict(ValueError):
    """The payout can no longer be changed as confirmed."""


class AdditionalPayoutConflict(ValueError):
    """The payout status prevents an additional delivery."""


class InvalidAdditionalRecipients(ValueError):
    """Some new recipients do not satisfy the registration requirements."""


def payment_profile_snapshot(profile: PaymentProfile) -> dict[str, str | None]:
    return {
        "raw_payment_details": profile.raw_payment_details,
    }


def payout_workflow_state(payout: Payout, recipients: list[PayoutRecipient]) -> str:
    """Compute the business lifecycle separately from the delivery status."""
    if payout.status == PayoutStatus.cancelled.value:
        return "cancelled"
    if payout.status == PayoutStatus.completed.value:
        active = [recipient for recipient in recipients if recipient.status != RecipientStatus.cancelled.value]
        if active and all(recipient.status == RecipientStatus.paid.value for recipient in active):
            return "paid"
        return "closed"
    if payout.status == PayoutStatus.draft.value:
        return "draft"
    if payout.status == PayoutStatus.sending.value:
        return "sending"
    if not recipients:
        return "no_recipients"
    cancelled = RecipientStatus.cancelled.value
    active_recipients = [recipient for recipient in recipients if recipient.status != cancelled]
    statuses = {recipient.status for recipient in active_recipients}
    allowed = {
        RecipientStatus.pending.value,
        RecipientStatus.sending.value,
        RecipientStatus.sent.value,
        RecipientStatus.payment_required.value,
        RecipientStatus.payment_received.value,
        RecipientStatus.paid.value,
    }
    unknown = statuses - allowed - {RecipientStatus.failed.value}
    if unknown:
        raise ValueError(f"unsupported recipient status in payout: {sorted(unknown)}")
    if any(recipient.status == RecipientStatus.failed.value for recipient in active_recipients):
        return "delivery_errors"
    if not active_recipients:
        return "no_active_recipients"
    if all(recipient.status == RecipientStatus.paid.value for recipient in active_recipients):
        return "paid"
    if (
        statuses <= {RecipientStatus.payment_received.value, RecipientStatus.paid.value}
        and RecipientStatus.payment_received.value in statuses
    ):
        return "ready_for_payment"
    return "awaiting_confirmation"


def format_payout_period_label(
    start_day: int,
    start_month: int,
    end_day: int,
    end_month: int,
) -> str:
    return f"{start_day:02d}.{start_month:02d} \u2013 {end_day:02d}.{end_month:02d}"


def validate_payout_message_length(text: str) -> None:
    if len(text) > MAX_PAYOUT_MESSAGE_LENGTH:
        raise ValueError(f"Текст выплаты вместе с периодом не должен превышать {MAX_PAYOUT_MESSAGE_LENGTH} символов.")


def validate_payout_period_parts(
    period_start_day: int,
    period_start_month: int,
    period_end_day: int,
    period_end_month: int,
) -> None:
    def _validate_part(day: int, month: int, *, side: str) -> None:
        if not 1 <= month <= 12:
            raise ValueError(f"Месяц {side} периода должен быть от 1 до 12.")
        if not 1 <= day <= 31:
            raise ValueError(f"День {side} периода должен быть от 1 до 31.")
        max_day = _PAYOUT_PERIOD_MONTH_MAX_DAYS[month]
        if day > max_day:
            raise ValueError(f"Для {side} периода указана невозможная дата.")

    _validate_part(period_start_day, period_start_month, side="начала")
    _validate_part(period_end_day, period_end_month, side="окончания")


def render_message_template(payout: Payout) -> str:
    period = format_payout_period_label(
        payout.period_start_day, payout.period_start_month, payout.period_end_day, payout.period_end_month
    )
    if payout.message_before_period is not None and payout.message_after_period is not None:
        return payout.message_before_period + period + payout.message_after_period
    return payout.message_template.format(
        period_label=format_payout_period_label(
            payout.period_start_day,
            payout.period_start_month,
            payout.period_end_day,
            payout.period_end_month,
        ),
    )


def _normalize_raw_payment_details(payload: dict | str) -> str:
    if isinstance(payload, str):
        raw_text = payload
    else:
        payload = dict(payload)
        if set(payload) != {"raw_payment_details"}:
            raise ValueError("payment details must contain raw_payment_details only")
        raw_text = payload["raw_payment_details"]
    if not isinstance(raw_text, str):
        raise ValueError("payment details must be a string")
    raw_text = raw_text.strip()
    if not raw_text:
        raise ValueError("payment details must be non-empty")
    return raw_text


def _has_payment_details(profile: PaymentProfile | None) -> bool:
    return bool(
        profile and profile.deleted_at is None and profile.raw_payment_details and profile.raw_payment_details.strip()
    )


def validate_message_template(template: str) -> None:
    formatter = Formatter()
    try:
        parts = list(formatter.parse(template))
    except ValueError as exc:
        raise ValueError("Шаблон сообщения некорректен.") from exc
    allowed_fields = {"period_start", "period_end", "period_label"}
    for _literal_text, field_name, format_spec, conversion in parts:
        if field_name is None:
            continue
        if field_name not in allowed_fields:
            raise ValueError("В шаблоне можно использовать только {period_start}, {period_end} и {period_label}.")
        if format_spec or conversion:
            raise ValueError("Плейсхолдеры шаблона не должны использовать форматирование.")


def _log_payout_action(
    event: str,
    message: str,
    *,
    action: str,
    payout_id: int | None = None,
    actor_telegram_id: int | None = None,
    admin_id: int | None = None,
    recipients_count: int | None = None,
    result_status: str | None = None,
    result_count: int | None = None,
    reason: str | None = None,
    error_type: str | None = None,
) -> None:
    log_event(
        logger,
        "INFO" if event.endswith("_requested") or event.endswith("_completed") else "ERROR",
        event,
        message,
        action=action,
        payout_id=payout_id,
        actor_telegram_id=actor_telegram_id,
        admin_id=admin_id,
        recipients_count=recipients_count,
        result_status=result_status,
        result_count=result_count,
        reason=reason,
        error_type=error_type,
    )


async def log_audit(
    session: AsyncSession,
    *,
    actor_telegram_id: int,
    action: str,
    entity_type: str,
    entity_id: str,
    metadata: dict | None = None,
) -> None:
    try:
        session.add(
            AuditLog(
                actor_telegram_id=actor_telegram_id,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                meta=metadata,
            )
        )
    except Exception as exc:
        log_event(
            logger,
            "ERROR",
            "audit_log_write_failed",
            "Не удалось записать audit log",
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            error_type=type(exc).__name__,
        )
        raise


async def get_or_create_user(session: AsyncSession, telegram_id: int, full_name: str | None = None) -> User:
    user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
    if user:
        return user
    user = User(
        telegram_id=telegram_id,
        full_name=full_name or "Без ФИО",
        # Запись с ФИО считается зарегистрированной; /start создаёт черновик без ФИО.
        registration_completed_at=datetime.now(UTC)
        if full_name and full_name.strip() and full_name.strip() != "Без ФИО"
        else None,
    )
    session.add(user)
    await session.flush()
    return user


async def start_user(session: AsyncSession, telegram_id: int) -> tuple[User, bool]:
    user = await get_user_by_telegram_id(session, telegram_id)
    if user is not None:
        return user, user.full_name == "Без ФИО"
    user = User(telegram_id=telegram_id, full_name="Без ФИО")
    session.add(user)
    await session.flush()
    return user, True


async def set_user_study_group(
    session: AsyncSession, user: User, raw_code: str, *, complete_registration: bool = False
) -> StudyGroup:
    """Находит или создаёт группу по нормализованному коду без дублей."""
    code = normalize_study_group_code(raw_code)
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        statement = pg_insert(StudyGroup).values(display_code=code, normalized_code=code)
    elif dialect == "sqlite":
        statement = sqlite_insert(StudyGroup).values(display_code=code, normalized_code=code)
    else:
        raise RuntimeError(f"Unsupported database dialect for study groups: {dialect}")
    await session.execute(statement.on_conflict_do_nothing(index_elements=[StudyGroup.normalized_code]))
    group = await session.scalar(select(StudyGroup).where(StudyGroup.normalized_code == code))
    if group is None:
        raise RuntimeError("Unable to resolve study group after insertion")

    user.study_group_id = group.id
    if complete_registration:
        user.registration_completed_at = datetime.now(UTC)
    await session.flush()
    queue_admin_event(
        session, ADMIN_EVENT_USERS_CHANGED, {"user_id": user.id, "telegram_user_id": user.telegram_id}
    )
    return group


async def get_user_study_group(session: AsyncSession, user: User) -> StudyGroup | None:
    return await session.get(StudyGroup, user.study_group_id) if user.study_group_id is not None else None


async def get_payment_profile(
    session: AsyncSession, user_id: int, *, for_update: bool = False
) -> PaymentProfile | None:
    stmt = select(PaymentProfile).where(PaymentProfile.user_id == user_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    profile = await session.scalar(stmt)
    if not _has_payment_details(profile):
        return None
    return profile


async def get_payment_profile_for_admin_reveal(session: AsyncSession, user_id: int) -> PaymentProfile | None:
    return await get_payment_profile(session, user_id)


async def get_user_by_id(session: AsyncSession, user_id: int) -> User | None:
    return await session.get(User, user_id)


async def get_user_by_telegram_id(session: AsyncSession, telegram_id: int) -> User | None:
    return await session.scalar(select(User).where(User.telegram_id == telegram_id))


async def upsert_full_name(session: AsyncSession, telegram_id: int, full_name: str) -> User:
    log_event(
        logger,
        "INFO",
        "user_profile_upsert_requested",
        "Запрошено обновление профиля пользователя",
        telegram_user_id=telegram_id,
    )
    try:
        user = await get_or_create_user(session, telegram_id, full_name=full_name)
        user.full_name = full_name
        await session.flush()
    except Exception as exc:
        log_event(
            logger,
            "ERROR",
            "user_profile_upsert_failed",
            "Не удалось обновить профиль пользователя",
            telegram_user_id=telegram_id,
            error_type=type(exc).__name__,
        )
        raise
    log_event(
        logger,
        "INFO",
        "user_profile_upsert_completed",
        "Профиль пользователя обновлён",
        telegram_user_id=telegram_id,
        user_id=user.id,
    )
    queue_admin_event(session, ADMIN_EVENT_USERS_CHANGED, {"user_id": user.id, "telegram_user_id": telegram_id})
    return user


async def upsert_payment_profile(session: AsyncSession, user: User, payload: dict | str) -> PaymentProfile:
    log_event(
        logger,
        "INFO",
        "payment_details_upsert_requested",
        "Запрошено обновление платёжных данных",
        telegram_user_id=user.telegram_id,
        user_id=user.id,
    )
    try:
        raw_payment_details = _normalize_raw_payment_details(payload)
        profile = await session.scalar(select(PaymentProfile).where(PaymentProfile.user_id == user.id))
        if profile is None:
            profile = PaymentProfile(user_id=user.id, raw_payment_details=raw_payment_details)
            session.add(profile)
        elif profile.raw_payment_details != raw_payment_details or profile.deleted_at is not None:
            profile.raw_payment_details = raw_payment_details
            profile.details_revision = uuid4().hex
            profile.deleted_at = None
        await session.flush()
    except Exception as exc:
        log_event(
            logger,
            "ERROR",
            "payment_details_upsert_failed",
            "Не удалось обновить платёжные данные",
            telegram_user_id=user.telegram_id,
            user_id=user.id,
            error_type=type(exc).__name__,
        )
        raise
    log_event(
        logger,
        "INFO",
        "payment_details_upsert_completed",
        "Платёжные данные обновлены",
        telegram_user_id=user.telegram_id,
        user_id=user.id,
    )
    queue_admin_event(session, ADMIN_EVENT_USERS_CHANGED, {"user_id": user.id, "telegram_user_id": user.telegram_id})
    return profile


async def soft_delete_payment_profile(session: AsyncSession, user: User) -> None:
    profile = await session.scalar(select(PaymentProfile).where(PaymentProfile.user_id == user.id))
    if profile and profile.deleted_at is None:
        profile.deleted_at = utcnow()
        profile.details_revision = uuid4().hex
        await session.flush()
        queue_admin_event(
            session,
            ADMIN_EVENT_USERS_CHANGED,
            {"user_id": user.id, "telegram_user_id": user.telegram_id},
        )


_REGISTERED_USER_CONDITIONS = (
    User.registration_completed_at.is_not(None),
    func.length(func.trim(User.full_name)) > 0,
    func.trim(User.full_name) != "Без ФИО",
)


async def list_users(
    session: AsyncSession,
    *,
    search: str | None = None,
    has_payment_profile: bool | None = None,
    study_group_id: int | None = None,
    registered_only: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> list[tuple[User, PaymentProfile | None]]:
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    dialect_name = _session_dialect_name(session)
    profile_exists = exists(
        select(1).where(
            PaymentProfile.user_id == User.id,
            PaymentProfile.deleted_at.is_(None),
            func.length(func.trim(PaymentProfile.raw_payment_details)) > 0,
        )
    )
    stmt = select(User.id).order_by(func.lower(User.full_name), User.id)
    if registered_only:
        stmt = stmt.where(*_REGISTERED_USER_CONDITIONS)
    if study_group_id is not None:
        stmt = stmt.where(User.study_group_id == study_group_id)
    if search:
        needle = search.strip()
        if needle:
            if dialect_name == "sqlite":
                stmt = stmt.where(User.full_name.like(f"%{needle}%"))
            else:
                stmt = stmt.where(func.lower(User.full_name).like(f"%{needle.lower()}%"))
    if has_payment_profile is True:
        stmt = stmt.where(profile_exists)
    elif has_payment_profile is False:
        stmt = stmt.where(~profile_exists)
    stmt = stmt.offset(offset).limit(limit + 1)
    user_ids = list((await session.scalars(stmt)).all())
    if not user_ids:
        return []
    selected_ids = user_ids[:limit]
    rows = await session.scalars(
        select(User)
        .options(selectinload(User.payment_profile), selectinload(User.study_group))
        .where(User.id.in_(selected_ids))
    )
    users_by_id = {user.id: user for user in rows}
    result: list[tuple[User, PaymentProfile | None]] = []
    for user_id in selected_ids:
        user = users_by_id[user_id]
        profile = user.payment_profile
        if not _has_payment_details(profile):
            profile = None
        result.append((user, profile))
    return result


class PayoutCreateConflict(ValueError):
    pass


async def create_payout(
    session: AsyncSession, *, actor_telegram_id: int, payload: dict, idempotency_key: str | None = None
) -> Payout:
    if idempotency_key is not None:
        canonical_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        digest = sha256(canonical_payload.encode("ascii")).hexdigest()
        existing = select(Payout).where(
            Payout.created_by_telegram_id == actor_telegram_id,
            Payout.create_idempotency_key == idempotency_key,
        )
        payout = await session.scalar(existing)
        if payout is not None:
            if payout.create_payload_digest != digest:
                raise PayoutCreateConflict("payout_create_key_conflict")
            return payout

    _log_payout_action(
        "payout_action_requested",
        "Запрошено создание выплаты",
        action="create_payout",
        actor_telegram_id=actor_telegram_id,
    )
    try:
        before = payload.get("message_before_period")
        after = payload.get("message_after_period")
        message_template = payload.get("message_template") or DEFAULT_MESSAGE_TEMPLATE
        if before is None and after is None:
            validate_message_template(message_template)
        elif before is None or after is None:
            raise ValueError("Both message parts must be provided together.")
        period_start_day = payload["period_start_day"]
        period_start_month = payload["period_start_month"]
        period_end_day = payload["period_end_day"]
        period_end_month = payload["period_end_month"]
        validate_payout_period_parts(period_start_day, period_start_month, period_end_day, period_end_month)
        period_label = format_payout_period_label(
            period_start_day, period_start_month, period_end_day, period_end_month
        )
        rendered_message = (
            before + period_label + after
            if before is not None and after is not None
            else message_template.format(period_label=period_label)
        )
        validate_payout_message_length(rendered_message)
        values = dict(
            period_start_day=period_start_day,
            period_start_month=period_start_month,
            period_end_day=period_end_day,
            period_end_month=period_end_month,
            message_template=message_template,
            message_before_period=before,
            message_after_period=after,
            status=PayoutStatus.draft.value,
            created_by_telegram_id=actor_telegram_id,
        )
        if idempotency_key is None:
            payout = Payout(**values)
            session.add(payout)
            await session.flush()
        else:
            insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
            statement = (
                insert(Payout)
                .values(**values, create_idempotency_key=idempotency_key, create_payload_digest=digest)
                .on_conflict_do_nothing(index_elements=[Payout.created_by_telegram_id, Payout.create_idempotency_key])
                .returning(Payout)
            )
            payout = await session.scalar(statement)
            if payout is None:
                # The conflicting commit may be invisible to INSERT's snapshot at READ COMMITTED.
                payout = (await session.scalars(existing)).one()
                if payout.create_payload_digest != digest:
                    raise PayoutCreateConflict("payout_create_key_conflict")
                return payout

        await log_audit(
            session,
            actor_telegram_id=actor_telegram_id,
            action="create_payout",
            entity_type="payout",
            entity_id=str(payout.id),
        )
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось создать выплату",
            action="create_payout",
            actor_telegram_id=actor_telegram_id,
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Выплата создана",
        action="create_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
    )
    queue_admin_event(session, ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": payout.id, "reason": "create_payout"})
    return payout


async def update_payout(session: AsyncSession, payout: Payout, *, actor_telegram_id: int, payload: dict) -> Payout:
    _log_payout_action(
        "payout_action_requested",
        "Запрошено обновление выплаты",
        action="update_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
    )
    try:
        locked_payout = await session.scalar(
            select(Payout).where(Payout.id == payout.id).with_for_update().execution_options(populate_existing=True)
        )
        if (
            locked_payout is None
            or locked_payout.status != PayoutStatus.draft.value
            or locked_payout.deleted_at is not None
        ):
            raise ValueError("Редактировать можно только черновик.")
        payout = locked_payout
        payload_before = payload.get("message_before_period")
        payload_after = payload.get("message_after_period")
        if (payload_before is None) != (payload_after is None):
            raise ValueError("Both message parts must be provided together.")
        payload_message_template = payload.get("message_template")
        next_message_template = (
            payout.message_template if payload_message_template is None else payload_message_template
        )
        if next_message_template is not None and payload_before is None:
            validate_message_template(next_message_template)
        next_period_start_day = payload.get("period_start_day", payout.period_start_day)
        next_period_start_month = payload.get("period_start_month", payout.period_start_month)
        next_period_end_day = payload.get("period_end_day", payout.period_end_day)
        next_period_end_month = payload.get("period_end_month", payout.period_end_month)
        validate_payout_period_parts(
            next_period_start_day,
            next_period_start_month,
            next_period_end_day,
            next_period_end_month,
        )
        next_message_before = payout.message_before_period if payload_before is None else payload_before
        next_message_after = payout.message_after_period if payload_after is None else payload_after
        period_label = format_payout_period_label(
            next_period_start_day,
            next_period_start_month,
            next_period_end_day,
            next_period_end_month,
        )
        rendered_message = (
            next_message_before + period_label + next_message_after
            if next_message_before is not None and next_message_after is not None
            else next_message_template.format(period_label=period_label)
        )
        validate_payout_message_length(rendered_message)

        payout.message_before_period = next_message_before
        payout.message_after_period = next_message_after
        payout.period_start_day = next_period_start_day
        payout.period_start_month = next_period_start_month
        payout.period_end_day = next_period_end_day
        payout.period_end_month = next_period_end_month
        if next_message_template is not None:
            payout.message_template = next_message_template
        await session.flush()
        await log_audit(
            session,
            actor_telegram_id=actor_telegram_id,
            action="update_payout",
            entity_type="payout",
            entity_id=str(payout.id),
            metadata={"changed_fields": sorted(payload)},
        )
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось обновить выплату",
            action="update_payout",
            payout_id=payout.id,
            actor_telegram_id=actor_telegram_id,
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Выплата обновлена",
        action="update_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
    )
    return payout


async def _set_payout_sending(session: AsyncSession, payout: Payout, *, actor_telegram_id: int) -> Payout:
    _log_payout_action(
        "payout_action_requested",
        "Запрошен перевод выплаты в sending",
        action="send_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
    )
    try:
        payout.status = PayoutStatus.sending.value
        await session.flush()
        await log_audit(
            session,
            actor_telegram_id=actor_telegram_id,
            action="send_payout",
            entity_type="payout",
            entity_id=str(payout.id),
        )
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось перевести выплату в sending",
            action="send_payout",
            payout_id=payout.id,
            actor_telegram_id=actor_telegram_id,
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Выплата переведена в sending",
        action="send_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
        result_status=payout.status,
    )
    queue_admin_events(
        session,
        [
            (ADMIN_EVENT_PAYOUT_CHANGED, {"payout_id": payout.id, "reason": "set_payout_sending"}),
            (ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": payout.id, "reason": "set_payout_sending"}),
        ],
    )
    return payout


async def _verify_payout_lifecycle_confirmation(
    session: AsyncSession, payout: Payout, confirmation: PayoutLifecycleConfirmation
) -> None:
    if payout.status != confirmation.status:
        raise PayoutLifecycleConflict("payout_status_changed")
    period = format_payout_period_label(
        payout.period_start_day, payout.period_start_month, payout.period_end_day, payout.period_end_month
    )
    if period != confirmation.period_label:
        raise PayoutLifecycleConflict("payout_confirmation_changed")
    unfinished_count = await session.scalar(
        select(func.count()).select_from(PayoutRecipient).where(
            PayoutRecipient.payout_id == payout.id,
            PayoutRecipient.status.not_in({RecipientStatus.paid.value, RecipientStatus.cancelled.value}),
        )
    )
    if unfinished_count != confirmation.unfinished_recipient_count:
        raise PayoutLifecycleConflict("payout_confirmation_changed")


async def complete_payout(
    session: AsyncSession,
    payout: Payout,
    *,
    actor_telegram_id: int,
    confirmation: PayoutLifecycleConfirmation | None = None,
) -> Payout:
    _log_payout_action(
        "payout_action_requested",
        "Запрошено закрытие выплаты",
        action="complete_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
    )
    try:
        # The API may have loaded this payout before another transaction changed it.
        # Re-read after acquiring the lock so closing and marking paid serialize.
        locked_payout = await session.scalar(
            select(Payout).where(Payout.id == payout.id).with_for_update().execution_options(populate_existing=True)
        )
        if locked_payout is None or locked_payout.deleted_at is not None:
            raise ValueError("payout not found")
        payout = locked_payout
        if confirmation is not None:
            await _verify_payout_lifecycle_confirmation(session, payout, confirmation)
        if payout.status == PayoutStatus.completed.value:
            return payout
        if payout.status == PayoutStatus.cancelled.value:
            raise ValueError("cancelled payout cannot be completed")
        if payout.status not in {PayoutStatus.sent.value, PayoutStatus.partially_failed.value}:
            raise ValueError("payout can only be completed after worker finished")
        payout.status = PayoutStatus.completed.value
        await session.flush()
        await log_audit(
            session,
            actor_telegram_id=actor_telegram_id,
            action="complete_payout",
            entity_type="payout",
            entity_id=str(payout.id),
        )
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось закрыть выплату",
            action="complete_payout",
            payout_id=payout.id,
            actor_telegram_id=actor_telegram_id,
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Выплата закрыта",
        action="complete_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
        result_status=payout.status,
    )
    queue_admin_events(
        session,
        [
            (ADMIN_EVENT_PAYOUT_CHANGED, {"payout_id": payout.id, "reason": "complete_payout"}),
            (ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": payout.id, "reason": "complete_payout"}),
        ],
    )
    return payout


class PayoutRecipientSetConflict(ValueError):
    def __init__(self, code: str, preview: PayoutSendPreviewOut):
        super().__init__(code)
        self.preview = preview


async def preview_payout_send(
    session: AsyncSession, payout_id: int, user_ids: Sequence[int]
) -> PayoutSendPreviewOut:
    saved = dict((await session.execute(
        select(PayoutRecipient.user_id, PayoutRecipient.status).where(PayoutRecipient.payout_id == payout_id)
    )).all())
    pending = {uid for uid, status in saved.items() if status == RecipientStatus.pending.value}
    send_ids = sorted(pending | (set(user_ids) - saved.keys()))
    users = {}
    for batch in batched(send_ids, 500):
        rows = await session.execute(
            select(User.id, User.full_name, and_(*_REGISTERED_USER_CONDITIONS)).where(User.id.in_(batch))
        )
        users.update({uid: (name, bool(registered)) for uid, name, registered in rows})
    recipients = []
    for user_id in send_ids:
        full_name, registered = users.get(user_id, (None, False))
        recipients.append(PayoutSendPreviewRecipientOut(
            user_id=user_id, full_name=full_name, saved=user_id in pending, registered=registered
        ))
    return PayoutSendPreviewOut(recipient_count=len(recipients), recipients=recipients)


class PayoutSendKeyConflict(ValueError):
    pass


class PayoutNoticesTooLong(ValueError):
    def __init__(self, recipient_count: int) -> None:
        super().__init__(
            f"Итоговое уведомление превышает {MAX_TELEGRAM_MESSAGE_LENGTH} символов. "
            f"Проблемных получателей — {recipient_count}."
        )


async def _validate_payout_notices(session: AsyncSession, payout: Payout, user_ids: Iterable[int]) -> None:
    try:
        message = render_message_template(payout)
    except (AttributeError, IndexError, KeyError, ValueError):
        # Keep the existing worker handling for malformed legacy templates.
        return

    invalid_count = 0
    for batch in batched(user_ids, 500):
        profiles = {
            profile.user_id: profile
            for profile in await session.scalars(select(PaymentProfile).where(PaymentProfile.user_id.in_(batch)))
            if _has_payment_details(profile)
        }
        for user_id in batch:
            try:
                build_payout_notice(message, None, profiles.get(user_id))
            except PayoutNoticeTooLong:
                invalid_count += 1
    if invalid_count:
        raise PayoutNoticesTooLong(invalid_count)


async def send_selected_payout(
    session: AsyncSession,
    payout_id: int,
    *,
    actor_telegram_id: int,
    user_ids: Sequence[int],
    confirmed_user_ids: Sequence[int] | None,
    owner_ids: set[int],
    idempotency_key: str | None = None,
) -> Payout | PayoutSendReceipt:
    confirmed = set(user_ids if confirmed_user_ids is None else confirmed_user_ids)
    # Payment operations acquire User before Payout. SHARE protects registration without blocking FK key checks.
    locked_ids: set[int] = set()
    for batch in batched(sorted(confirmed), 500):
        locked_ids.update(await session.scalars(
            select(User.id).where(User.id.in_(batch)).order_by(User.id).with_for_update(read=True)
        ))
    payout = await session.scalar(
        select(Payout).where(Payout.id == payout_id).with_for_update().execution_options(populate_existing=True)
    )
    # Lock the grant after User and Payout so a revocation cannot race the receipt or the write.
    await require_admin(session, actor_telegram_id, owner_ids, lock_grant=True)
    if payout is None or payout.deleted_at is not None:
        raise LookupError("payout not found")
    if idempotency_key is not None:
        key_digest = sha256(idempotency_key.encode()).hexdigest()
        payload_digest = sha256(json.dumps([sorted(set(user_ids)), sorted(confirmed)]).encode()).hexdigest()
        receipt = await session.get(PayoutSendReceipt, payout_id)
        if receipt is not None and receipt.actor_telegram_id == actor_telegram_id and receipt.key_digest == key_digest:
            if receipt.payload_digest != payload_digest:
                raise PayoutSendKeyConflict("payout_send_key_conflict")
            return receipt
    if payout.status != PayoutStatus.draft.value:
        raise ValueError("payout can only be sent from draft")

    preview = await preview_payout_send(session, payout_id, user_ids)
    if confirmed != {recipient.user_id for recipient in preview.recipients}:
        raise PayoutRecipientSetConflict("payout_recipient_set_changed", preview)
    if not preview.recipients:
        raise ValueError("Нельзя отправить пустую выплату.")
    if any(not recipient.registered for recipient in preview.recipients):
        raise PayoutRecipientSetConflict("payout_recipients_unregistered", preview)
    if locked_ids != confirmed:
        raise PayoutRecipientSetConflict("payout_recipient_set_changed", preview)
    await _validate_payout_notices(session, payout, confirmed)
    new_ids = [recipient.user_id for recipient in preview.recipients if not recipient.saved]
    if new_ids:
        await add_recipients(session, payout, new_ids)
    await _set_payout_sending(session, payout, actor_telegram_id=actor_telegram_id)
    if idempotency_key is None:
        return payout
    receipt = PayoutSendReceipt(
        payout_id=payout_id,
        actor_telegram_id=actor_telegram_id,
        key_digest=key_digest,
        payload_digest=payload_digest,
        recipient_count=preview.recipient_count,
    )
    session.add(receipt)
    return receipt


async def send_additional_payout(
    session: AsyncSession,
    payout_id: int,
    *,
    actor_telegram_id: int,
    user_ids: Sequence[int],
) -> tuple[Payout, list[int], list[int]]:
    if not 1 <= payout_id <= 2**31 - 1:
        raise LookupError("payout not found")
    unique_ids = list(dict.fromkeys(user_ids))
    async with payout_send_lock(payout_id, session):
        payout = await session.scalar(
            select(Payout).where(Payout.id == payout_id).with_for_update().execution_options(populate_existing=True)
        )
        if payout is None or payout.deleted_at is not None:
            raise LookupError("payout not found")
        conflict = {
            PayoutStatus.draft.value: "payout_not_sent",
            PayoutStatus.completed.value: "payout_closed",
            PayoutStatus.cancelled.value: "payout_cancelled",
        }.get(payout.status)
        if conflict:
            raise AdditionalPayoutConflict(conflict)

        existing_ids = set(await session.scalars(
            select(PayoutRecipient.user_id).where(PayoutRecipient.payout_id == payout_id)
        ))
        already_present = [user_id for user_id in unique_ids if user_id in existing_ids]
        added = [user_id for user_id in unique_ids if user_id not in existing_ids]
        if not added:
            return payout, added, already_present
        if payout.status == PayoutStatus.sending.value:
            raise AdditionalPayoutConflict("payout_sending")

        # Payment operations lock User before Payout. Check registration without locking User rows.
        for batch in batched(added, 500):
            registered_ids = set(await session.scalars(
                select(User.id).where(User.id.in_(batch), *_REGISTERED_USER_CONDITIONS)
            ))
            if len(registered_ids) != len(batch):
                raise InvalidAdditionalRecipients("Users must exist and be registered")
        await _validate_payout_notices(session, payout, added)
        session.add_all(
            PayoutRecipient(payout_id=payout_id, user_id=user_id, status=RecipientStatus.pending.value)
            for user_id in added
        )
        payout.status = PayoutStatus.sending.value
        await session.execute(
            delete(PayoutReadyNotification).where(
                PayoutReadyNotification.payout_id == payout_id,
                PayoutReadyNotification.delivered_at.is_(None),
            )
        )
        action = "send_additional_payout"
        await log_audit(
            session,
            actor_telegram_id=actor_telegram_id,
            action=action,
            entity_type="payout",
            entity_id=str(payout_id),
            metadata={"added_count": len(added)},
        )
        queue_admin_events(
            session,
            [
                (event_type, {"payout_id": payout_id, "reason": action})
                for event_type in (
                    ADMIN_EVENT_PAYOUT_CHANGED,
                    ADMIN_EVENT_PAYOUTS_CHANGED,
                    ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
                )
            ],
        )
    return payout, added, already_present


async def cancel_payout(
    session: AsyncSession,
    payout: Payout,
    *,
    actor_telegram_id: int,
    confirmation: PayoutLifecycleConfirmation | None = None,
) -> Payout:
    _log_payout_action(
        "payout_action_requested",
        "Запрошена отмена выплаты",
        action="cancel_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
    )
    try:
        locked_payout = await session.scalar(
            select(Payout).where(Payout.id == payout.id).with_for_update().execution_options(populate_existing=True)
        )
        if locked_payout is None or locked_payout.deleted_at is not None:
            raise ValueError("payout not found")
        payout = locked_payout
        if confirmation is not None:
            await _verify_payout_lifecycle_confirmation(session, payout, confirmation)
        if payout.status == PayoutStatus.completed.value:
            raise ValueError("completed payout cannot be cancelled")
        if payout.status == PayoutStatus.cancelled.value:
            return payout
        payout.status = PayoutStatus.cancelled.value
        await session.flush()
        await log_audit(
            session,
            actor_telegram_id=actor_telegram_id,
            action="cancel_payout",
            entity_type="payout",
            entity_id=str(payout.id),
        )
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось отменить выплату",
            action="cancel_payout",
            payout_id=payout.id,
            actor_telegram_id=actor_telegram_id,
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Выплата отменена",
        action="cancel_payout",
        payout_id=payout.id,
        actor_telegram_id=actor_telegram_id,
        result_status=payout.status,
    )
    queue_admin_events(
        session,
        [
            (ADMIN_EVENT_PAYOUT_CHANGED, {"payout_id": payout.id, "reason": "cancel_payout"}),
            (ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": payout.id, "reason": "cancel_payout"}),
        ],
    )
    return payout


async def add_recipients(session: AsyncSession, payout: Payout, user_ids: Sequence[int]) -> list[PayoutRecipient]:
    user_ids = list(dict.fromkeys(user_ids))
    _log_payout_action(
        "payout_action_requested",
        "Запрошено добавление получателей",
        action="add_recipients",
        payout_id=payout.id,
        recipients_count=len(user_ids),
    )
    try:
        locked_payout = await session.scalar(
            select(Payout).where(Payout.id == payout.id).with_for_update().execution_options(populate_existing=True)
        )
        if locked_payout is None:
            raise ValueError("payout not found")
        payout = locked_payout
        created: list[PayoutRecipient] = []
        existing = await session.scalars(
            select(PayoutRecipient.user_id).where(
                PayoutRecipient.payout_id == payout.id, PayoutRecipient.user_id.in_(list(user_ids))
            )
        )
        existing_ids = set(existing.all())
        for user_id in user_ids:
            if user_id in existing_ids:
                continue
            recipient = PayoutRecipient(payout_id=payout.id, user_id=user_id, status=RecipientStatus.pending.value)
            session.add(recipient)
            created.append(recipient)
        await session.flush()
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось добавить получателей",
            action="add_recipients",
            payout_id=payout.id,
            recipients_count=len(user_ids),
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Получатели добавлены",
        action="add_recipients",
        payout_id=payout.id,
        recipients_count=len(created),
        result_count=len(created),
    )
    if created:
        queue_admin_events(
            session,
            [
                (
                    ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
                    {"payout_id": payout.id, "reason": "add_recipients"},
                ),
                (ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": payout.id, "reason": "add_recipients"}),
            ],
        )
    return created


async def cancel_recipient(
    session: AsyncSession, recipient: PayoutRecipient, *, actor_telegram_id: int
) -> PayoutRecipient:
    _log_payout_action(
        "payout_action_requested",
        "Запрошена отмена получателя",
        action="cancel_recipient",
        payout_id=recipient.payout_id,
        actor_telegram_id=actor_telegram_id,
    )
    try:
        payout = await session.scalar(
            select(Payout)
            .where(Payout.id == recipient.payout_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            payout is None
            or payout.deleted_at is not None
            or payout.status
            in {
                PayoutStatus.completed.value,
                PayoutStatus.cancelled.value,
            }
        ):
            raise ValueError("Выплата закрыта.")
        locked_recipient = await session.scalar(
            select(PayoutRecipient)
            .where(PayoutRecipient.id == recipient.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_recipient is None or locked_recipient.status == RecipientStatus.paid.value:
            raise ValueError("paid recipient cannot be cancelled")
        recipient = locked_recipient
        if recipient.status != RecipientStatus.cancelled.value:
            recipient.status = RecipientStatus.cancelled.value
            await session.flush()
            await queue_payout_ready(session, recipient.payout_id)
            await log_audit(
                session,
                actor_telegram_id=actor_telegram_id,
                action="cancel_recipient",
                entity_type="payout_recipient",
                entity_id=str(recipient.id),
            )
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось отменить получателя",
            action="cancel_recipient",
            payout_id=recipient.payout_id,
            actor_telegram_id=actor_telegram_id,
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Получатель отменён",
        action="cancel_recipient",
        payout_id=recipient.payout_id,
        actor_telegram_id=actor_telegram_id,
        result_status=recipient.status,
    )
    queue_admin_event(
        session,
        ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
        {"payout_id": recipient.payout_id, "reason": "cancel_recipient"},
    )
    return recipient


async def retry_failed_recipient(
    session: AsyncSession,
    recipient: PayoutRecipient,
    *,
    actor_telegram_id: int,
    expected_retry_count: int | None = None,
) -> PayoutRecipient:
    _log_payout_action(
        "payout_action_requested",
        "Запрошен повторный запуск получателя",
        action="retry_failed_recipient",
        payout_id=recipient.payout_id,
        actor_telegram_id=actor_telegram_id,
    )
    try:
        payout = await session.scalar(
            select(Payout)
            .where(Payout.id == recipient.payout_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            payout is None
            or payout.deleted_at is not None
            or payout.status not in {PayoutStatus.sending.value, PayoutStatus.partially_failed.value}
        ):
            raise ValueError("Повторная отправка для этой выплаты недоступна.")
        locked_recipient = await session.scalar(
            select(PayoutRecipient)
            .options(selectinload(PayoutRecipient.user), selectinload(PayoutRecipient.payment_replies))
            .where(PayoutRecipient.id == recipient.id, PayoutRecipient.payout_id == payout.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            locked_recipient is not None
            and expected_retry_count is not None
            and locked_recipient.delivery_retry_count != expected_retry_count
        ):
            raise PayoutDeliveryRetryConflict("Статус доставки изменился. Проверьте получателя.")
        if locked_recipient is None or locked_recipient.status != RecipientStatus.failed.value:
            raise ValueError("recipient can only be retried from failed")
        recipient = locked_recipient
        failure = recipient.delivery_failure
        if failure is PayoutDeliveryFailure.rate_limited:
            retry_not_before = recipient.delivery_retry_not_before
            if retry_not_before is None or retry_not_before > utcnow():
                raise PayoutDeliveryRetryConflict("Telegram временно ограничил отправку. Повтор пока недоступен.")
        elif failure is not PayoutDeliveryFailure.local_error:
            if failure is PayoutDeliveryFailure.rejected:
                raise PayoutDeliveryRetryConflict("Telegram окончательно отклонил сообщение.")
            raise PayoutDeliveryRetryConflict("Исход отправки неизвестен. Проверьте Telegram.")
        if payout.status == PayoutStatus.partially_failed.value:
            payout.status = PayoutStatus.sending.value
        recipient.delivery_retry_count += 1
        recipient.status = RecipientStatus.pending.value
        recipient.failed_at = None
        recipient.failure_reason = None
        recipient.failure_code = None
        recipient.retry_not_before = None
        await session.flush()
        await log_audit(
            session,
            actor_telegram_id=actor_telegram_id,
            action="retry_failed_recipient",
            entity_type="payout_recipient",
            entity_id=str(recipient.id),
        )
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось повторно запустить получателя",
            action="retry_failed_recipient",
            payout_id=recipient.payout_id,
            actor_telegram_id=actor_telegram_id,
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Получатель повторно запущен",
        action="retry_failed_recipient",
        payout_id=recipient.payout_id,
        actor_telegram_id=actor_telegram_id,
        result_status=recipient.status,
    )
    queue_admin_events(
        session,
        [
            (
                ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
                {"payout_id": recipient.payout_id, "reason": "retry_failed_recipient"},
            ),
            (ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": recipient.payout_id, "reason": "retry_failed_recipient"}),
        ],
    )
    return recipient


async def mark_paid(
    session: AsyncSession,
    recipient: PayoutRecipient,
    *,
    actor_telegram_id: int,
    paid_at: datetime | None = None,
    paid_note: str | None = None,
    expected_snapshot_version: int,
) -> PayoutRecipient:
    _log_payout_action(
        "payout_action_requested",
        "Запрошена отметка выплаты получателю",
        action="recipient_marked_paid",
        payout_id=recipient.payout_id,
        actor_telegram_id=actor_telegram_id,
    )
    try:
        # All payment/profile updates lock User -> Payout -> Recipient.
        # Closing takes the Payout lock, so either action wins atomically.
        user = await session.scalar(select(User).where(User.id == recipient.user_id).with_for_update())
        locked_payout = await session.scalar(
            select(Payout)
            .where(Payout.id == recipient.payout_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_payout is None:
            raise ValueError("payout not found")
        payout = locked_payout
        if payout.deleted_at is not None or payout.status == PayoutStatus.completed.value:
            raise PayoutClosedConflict("payout_closed")
        if payout.status == PayoutStatus.cancelled.value:
            raise PayoutClosedConflict("payout_cancelled")
        locked_recipient = await session.scalar(
            select(PayoutRecipient)
            .options(selectinload(PayoutRecipient.user))
            .options(selectinload(PayoutRecipient.payment_replies))
            .where(PayoutRecipient.id == recipient.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user is None or locked_recipient is None:
            raise ValueError("recipient not found")
        recipient = locked_recipient
        if recipient.payment_snapshot_version != expected_snapshot_version:
            raise SnapshotVersionConflict("payment details changed")
        if recipient.status != RecipientStatus.payment_received.value:
            raise ValueError("recipient can only be marked paid from payment_received")
        recipient.status = RecipientStatus.paid.value
        recipient.paid_at = paid_at or utcnow()
        recipient.paid_by_admin_id = actor_telegram_id
        recipient.paid_note = paid_note
        await session.flush()
        await log_audit(
            session,
            actor_telegram_id=actor_telegram_id,
            action="recipient_marked_paid",
            entity_type="payout_recipient",
            entity_id=str(recipient.id),
        )
    except Exception as exc:
        _log_payout_action(
            "payout_action_failed",
            "Не удалось отметить выплату получателю",
            action="recipient_marked_paid",
            payout_id=recipient.payout_id,
            actor_telegram_id=actor_telegram_id,
            reason="validation_or_db_error",
            error_type=type(exc).__name__,
        )
        raise
    _log_payout_action(
        "payout_action_completed",
        "Выплата получателю отмечена",
        action="recipient_marked_paid",
        payout_id=recipient.payout_id,
        actor_telegram_id=actor_telegram_id,
        result_status=recipient.status,
    )
    queue_admin_event(
        session,
        ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
        {"payout_id": recipient.payout_id, "reason": "mark_paid"},
    )
    return recipient


async def get_payout(session: AsyncSession, payout_id: int, *, for_update: bool = False) -> Payout | None:
    stmt = select(Payout).where(Payout.id == payout_id, Payout.deleted_at.is_(None))
    return await session.scalar(stmt.with_for_update() if for_update else stmt)


async def list_payouts(
    session: AsyncSession, *, limit: int | None = None, offset: int = 0, before_id: int | None = None
) -> list[Payout]:
    stmt = select(Payout).where(Payout.deleted_at.is_(None)).order_by(Payout.id.desc())
    if before_id is not None:
        stmt = stmt.where(Payout.id < before_id)
    if limit is not None:
        stmt = stmt.limit(limit)
    if offset:
        stmt = stmt.offset(offset)
    rows = await session.scalars(stmt)
    return list(rows)


async def get_payout_recipients(session: AsyncSession, payout_id: int) -> list[PayoutRecipient]:
    stmt = (
        select(PayoutRecipient)
        .options(selectinload(PayoutRecipient.user))
        .where(PayoutRecipient.payout_id == payout_id)
        .order_by(PayoutRecipient.id.asc())
    )
    rows = await session.scalars(stmt)
    return list(rows)


async def get_payout_recipients_for_payouts(session: AsyncSession, payout_ids: Sequence[int]) -> list[PayoutRecipient]:
    if not payout_ids:
        return []
    rows = await session.scalars(
        select(PayoutRecipient)
        .where(PayoutRecipient.payout_id.in_(payout_ids))
        .order_by(PayoutRecipient.payout_id, PayoutRecipient.id)
    )
    return list(rows)


async def get_latest_active_recipient(session: AsyncSession, user_id: int) -> PayoutRecipient | None:
    stmt = (
        select(PayoutRecipient)
        .join(Payout)
        .where(
            PayoutRecipient.user_id == user_id,
            PayoutRecipient.status.in_(list(PAYMENT_RECEIPT_RECIPIENT_STATUSES)),
            Payout.status.in_(list(ACTIVATED_PAYOUT_STATUSES)),
            Payout.deleted_at.is_(None),
        )
        .order_by(PayoutRecipient.id.desc())
    )
    return await session.scalar(stmt)


async def save_payment_reply(
    session: AsyncSession,
    recipient: PayoutRecipient,
    raw_text: str,
    *,
    parsed: dict | None = None,
) -> PaymentReply:
    reply = PaymentReply(payout_recipient_id=recipient.id, raw_text=raw_text, parsed=parsed)
    session.add(reply)
    recipient.replied_at = utcnow()
    await session.flush()
    return reply


async def save_profile_and_snapshot(
    session: AsyncSession,
    *,
    user: User,
    payload: dict | str,
    active_recipient: PayoutRecipient | None,
) -> PaymentProfile:
    # Match mark_paid's lock order: User -> Payout -> PayoutRecipient.
    await session.scalar(select(User).where(User.id == user.id).with_for_update())
    old_profile = await session.scalar(
        select(PaymentProfile).where(PaymentProfile.user_id == user.id).execution_options(populate_existing=True)
    )
    old_details = (
        old_profile.raw_payment_details if old_profile is not None and _has_payment_details(old_profile) else None
    )
    profile = await upsert_payment_profile(session, user, payload)
    details_changed = old_details != profile.raw_payment_details
    active_recipient_id = active_recipient.id if active_recipient is not None else None
    now = utcnow()
    payout_ids: set[int] = set()

    if details_changed or active_recipient_id is not None:
        eligible_recipient = (PayoutRecipient.id == active_recipient_id) & (
            PayoutRecipient.status.in_(PAYMENT_RECEIPT_RECIPIENT_STATUSES)
        )
        if details_changed:
            eligible_recipient = or_(
                eligible_recipient, PayoutRecipient.status == RecipientStatus.payment_received.value
            )

        # The User lock stabilizes confirmations and payments. Lock the whole
        # payout set before any recipient, even when two users confirm opposite payouts.
        payout_candidates = select(PayoutRecipient.payout_id).where(
            PayoutRecipient.user_id == user.id, eligible_recipient
        )
        locked_payouts = {
            payout.id: payout
            for payout in await session.scalars(
                select(Payout)
                .where(
                    Payout.id.in_(payout_candidates),
                    Payout.deleted_at.is_(None),
                    ~Payout.status.in_({PayoutStatus.cancelled.value, PayoutStatus.completed.value}),
                )
                .order_by(Payout.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        }
        recipients = await session.scalars(
            select(PayoutRecipient)
            .where(
                PayoutRecipient.user_id == user.id,
                PayoutRecipient.payout_id.in_(locked_payouts),
                eligible_recipient,
            )
            .order_by(PayoutRecipient.payout_id, PayoutRecipient.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        snapshot = payment_profile_snapshot(profile)
        for recipient in recipients:
            confirms_active = (
                recipient.id == active_recipient_id and recipient.status in PAYMENT_RECEIPT_RECIPIENT_STATUSES
            )
            if confirms_active:
                recipient.status = RecipientStatus.payment_received.value
                recipient.replied_at = now
                payout_ids.add(recipient.payout_id)
            elif locked_payouts[recipient.payout_id].status not in ACTIVATED_PAYOUT_STATUSES:
                continue
            if recipient.payment_profile_snapshot != snapshot:
                recipient.payment_profile_snapshot = snapshot
                recipient.payment_snapshot_version += 1
                recipient.payment_snapshot_updated_at = now
                payout_ids.add(recipient.payout_id)

    await session.flush()
    for payout_id in sorted(payout_ids):
        await queue_payout_ready(session, payout_id)
    events: list[tuple[str, dict[str, object]]] = [
        (ADMIN_EVENT_USERS_CHANGED, {"user_id": user.id, "telegram_user_id": user.telegram_id})
    ]
    events.extend(
        (ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED, {"payout_id": payout_id, "reason": "save_profile_and_snapshot"})
        for payout_id in sorted(payout_ids)
    )
    queue_admin_events(session, events)
    return profile


class ProfileConfirmationStatus(StrEnum):
    confirmed = "confirmed"
    already_confirmed = "already_confirmed"
    stale = "stale"
    invalid = "invalid"


@dataclass(frozen=True)
class ProfileConfirmation:
    status: ProfileConfirmationStatus
    payout: Payout | None = None
    profile: PaymentProfile | None = None


async def confirm_saved_profile(
    session: AsyncSession,
    *,
    recipient_id: int,
    user_id: int,
    token: str | None,
) -> ProfileConfirmation:
    await session.scalar(select(User).where(User.id == user_id).with_for_update())
    recipient_payout_id = await session.scalar(
        select(PayoutRecipient.payout_id).where(
            PayoutRecipient.id == recipient_id,
            PayoutRecipient.user_id == user_id,
        )
    )
    payout = (
        await session.scalar(
            select(Payout)
            .where(Payout.id == recipient_payout_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if recipient_payout_id is not None
        else None
    )
    if (
        payout is None
        or payout.deleted_at is not None
        or payout.status
        in {
            PayoutStatus.cancelled.value,
            PayoutStatus.completed.value,
        }
    ):
        return ProfileConfirmation(ProfileConfirmationStatus.invalid)
    recipient = await session.scalar(
        select(PayoutRecipient)
        .where(PayoutRecipient.id == recipient_id, PayoutRecipient.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if recipient is not None and recipient.status == RecipientStatus.payment_received.value:
        return ProfileConfirmation(ProfileConfirmationStatus.already_confirmed)
    if recipient is None or recipient.status not in PAYMENT_RECEIPT_RECIPIENT_STATUSES:
        return ProfileConfirmation(ProfileConfirmationStatus.invalid)

    profile = await get_payment_profile(session, user_id, for_update=True)
    if profile is None or token is None or not hmac.compare_digest(
        token, profile_confirmation_token(recipient_id, profile)
    ):
        return ProfileConfirmation(ProfileConfirmationStatus.stale, payout, profile)
    recipient.payment_profile_snapshot = payment_profile_snapshot(profile)
    recipient.payment_snapshot_version += 1
    recipient.payment_snapshot_updated_at = utcnow()
    recipient.status = RecipientStatus.payment_received.value
    recipient.replied_at = utcnow()
    await session.flush()
    await queue_payout_ready(session, recipient.payout_id)
    queue_admin_event(
        session,
        ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
        {"payout_id": recipient.payout_id, "reason": "confirm_saved_profile"},
    )
    return ProfileConfirmation(ProfileConfirmationStatus.confirmed)


async def recover_stale_sending(session: AsyncSession, *, stale_after_minutes: int = 10) -> int:
    threshold = utcnow() - timedelta(minutes=stale_after_minutes)
    impacted_payout_ids = list(
        await session.scalars(
            select(PayoutRecipient.payout_id)
            .join(Payout)
            .where(
                PayoutRecipient.status == RecipientStatus.sending.value,
                PayoutRecipient.updated_at < threshold,
                Payout.status == PayoutStatus.sending.value,
                Payout.deleted_at.is_(None),
            )
            .distinct()
        )
    )
    recovered = 0
    for payout_id in impacted_payout_ids:
        async with payout_send_lock(payout_id, session):
            result = await session.execute(
                update(PayoutRecipient)
                .where(
                    PayoutRecipient.status == RecipientStatus.sending.value,
                    PayoutRecipient.updated_at < threshold,
                    PayoutRecipient.payout_id == payout_id,
                )
                .values(
                    status=RecipientStatus.failed.value,
                    failed_at=utcnow(),
                    failure_reason=PayoutDeliveryFailure.outcome_unknown.message,
                    failure_code=PayoutDeliveryFailure.outcome_unknown.value,
                    retry_not_before=None,
                )
            )
            count = int(getattr(result, "rowcount", 0) or 0)
            recovered += count
            if count:
                payout = await session.get(Payout, payout_id)
                if payout is not None:
                    await finalize_payout_after_worker(session, payout)
                queue_admin_event(
                    session, ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
                    {"payout_id": payout_id, "reason": "recover_stale_sending"},
                )
    return recovered


def _session_dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind()
    return bind.dialect.name


async def claim_pending_recipients(session: AsyncSession, *, limit: int) -> list[PayoutRecipient]:
    if limit < 1:
        return []
    dialect_name = _session_dialect_name(session)
    stmt = (
        select(PayoutRecipient.id)
        .join(Payout)
        .where(
            PayoutRecipient.status == RecipientStatus.pending.value,
            Payout.status == PayoutStatus.sending.value,
            Payout.deleted_at.is_(None),
        )
        .order_by(PayoutRecipient.id.asc())
        .limit(limit)
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update(skip_locked=True)
    ids = [row[0] for row in (await session.execute(stmt)).all()]
    if not ids:
        return []
    await session.execute(
        update(PayoutRecipient)
        .where(PayoutRecipient.id.in_(ids), PayoutRecipient.status == RecipientStatus.pending.value)
        .values(status=RecipientStatus.sending.value)
    )
    rows = await session.scalars(
        select(PayoutRecipient)
        .options(selectinload(PayoutRecipient.user))
        .options(selectinload(PayoutRecipient.payout))
        .where(PayoutRecipient.id.in_(ids))
        .order_by(PayoutRecipient.id.asc())
    )
    return list(rows)


async def finalize_settled_payouts(session: AsyncSession) -> None:
    active_delivery = exists(
        select(1).where(
            PayoutRecipient.payout_id == Payout.id,
            PayoutRecipient.status.in_([RecipientStatus.pending.value, RecipientStatus.sending.value]),
        )
    )
    payouts = list(await session.scalars(
        select(Payout)
        .where(Payout.status == PayoutStatus.sending.value, Payout.deleted_at.is_(None), ~active_delivery)
        .order_by(Payout.id)
    ))
    for payout in payouts:
        await finalize_payout_after_worker(session, payout)


async def finalize_payout_after_worker(session: AsyncSession, payout: Payout) -> Payout | None:
    locked_payout = await session.scalar(
        select(Payout).where(Payout.id == payout.id).with_for_update().execution_options(populate_existing=True)
    )
    if (
        locked_payout is None
        or locked_payout.deleted_at is not None
        or locked_payout.status != PayoutStatus.sending.value
    ):
        return None
    payout = locked_payout
    statuses = list(await session.scalars(select(PayoutRecipient.status).where(PayoutRecipient.payout_id == payout.id)))
    if not statuses:
        return None
    if any(status in {RecipientStatus.pending.value, RecipientStatus.sending.value} for status in statuses):
        return None
    next_status = (
        PayoutStatus.partially_failed.value
        if any(status == RecipientStatus.failed.value for status in statuses)
        else PayoutStatus.sent.value
    )
    if payout.status != next_status:
        payout.status = next_status
        await session.flush()
        await queue_payout_ready(session, payout.id)
        queue_admin_events(
            session,
            [
                (ADMIN_EVENT_PAYOUT_CHANGED, {"payout_id": payout.id, "reason": "finalize_payout_after_worker"}),
                (ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": payout.id, "reason": "finalize_payout_after_worker"}),
            ],
        )
    return payout


async def delete_payout(
    session: AsyncSession, payout: Payout, *, actor_telegram_id: int, expected_status: PayoutStatus
) -> None:
    locked_payout = await session.scalar(
        select(Payout).where(Payout.id == payout.id).with_for_update().execution_options(populate_existing=True)
    )
    if locked_payout is None or locked_payout.deleted_at is not None:
        raise ValueError("payout not found")
    payout = locked_payout
    if payout.status == PayoutStatus.sending.value:
        raise PayoutLifecycleConflict("payout_sending")
    if payout.status != expected_status:
        raise PayoutLifecycleConflict("payout_status_changed")
    previous = payout.status
    if payout.status not in {PayoutStatus.draft.value, PayoutStatus.completed.value}:
        payout.status = PayoutStatus.cancelled.value
    payout.deleted_at = utcnow()
    await session.flush()
    await log_audit(
        session,
        actor_telegram_id=actor_telegram_id,
        action="delete_payout",
        entity_type="payout",
        entity_id=str(payout.id),
        metadata={"previous_status": previous},
    )
    queue_admin_events(
        session,
        [
            (ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": payout.id, "reason": "delete_payout"}),
            (ADMIN_EVENT_PAYOUT_CHANGED, {"payout_id": payout.id, "reason": "delete_payout"}),
        ],
    )


async def queue_payout_ready(session: AsyncSession, payout_id: int) -> bool:
    payout = await session.get(Payout, payout_id)
    if (
        payout is None
        or payout.deleted_at is not None
        or payout.status
        not in {
            PayoutStatus.sent.value,
            PayoutStatus.partially_failed.value,
        }
    ):
        return False
    statuses = list(await session.scalars(select(PayoutRecipient.status).where(PayoutRecipient.payout_id == payout_id)))
    active = [status for status in statuses if status != RecipientStatus.cancelled.value]
    if not active or RecipientStatus.payment_received.value not in active:
        return False
    if any(status not in {RecipientStatus.payment_received.value, RecipientStatus.paid.value} for status in active):
        return False
    if await session.scalar(select(PayoutReadyNotification.id).where(PayoutReadyNotification.payout_id == payout_id)):
        return False
    period = format_payout_period_label(
        payout.period_start_day, payout.period_start_month, payout.period_end_day, payout.period_end_month
    )
    session.add(
        PayoutReadyNotification(
            payout_id=payout_id,
            telegram_id=payout.created_by_telegram_id,
            message=(
                f"Выплата #{payout_id} за период {period} готова к оплате.\n"
                f"Все {len(active)} получателей подтвердили реквизиты."
            ),
        )
    )
    await session.flush()
    return True


async def claim_ready_notifications(session: AsyncSession, limit: int = 5) -> list[PayoutReadyNotification]:
    now = utcnow()
    stmt = (
        select(PayoutReadyNotification)
        .join(Payout)
        .where(
            PayoutReadyNotification.delivered_at.is_(None),
            PayoutReadyNotification.discarded_at.is_(None),
            or_(
                PayoutReadyNotification.next_attempt_at.is_(None),
                PayoutReadyNotification.next_attempt_at <= now,
            ),
            or_(PayoutReadyNotification.claimed_until.is_(None), PayoutReadyNotification.claimed_until <= now),
        )
        .order_by(PayoutReadyNotification.id.asc())
        .limit(limit)
    )
    if _session_dialect_name(session) != "sqlite":
        stmt = stmt.with_for_update(skip_locked=True, of=PayoutReadyNotification)
    rows = list(await session.scalars(stmt))
    for row in rows:
        row.claimed_until = now + timedelta(minutes=2)
    await session.flush()
    return rows


async def settle_ready_notification(
    session: AsyncSession,
    message_id: int,
    error: Exception | None = None,
    *,
    discard: bool = False,
) -> None:
    row = await session.get(PayoutReadyNotification, message_id)
    if row is None or row.delivered_at is not None:
        return
    row.claimed_until = None
    if discard:
        row.discarded_at = utcnow()
        row.last_error = "Payout is no longer ready for payment."
        await session.flush()
        return
    row.attempts += 1
    if error is None:
        row.delivered_at = utcnow()
        row.last_error = None
    else:
        row.last_error = f"{type(error).__name__}: {str(error)[:200]}"
        row.next_attempt_at = utcnow() + timedelta(seconds=min(21600, 30 * 2 ** min(row.attempts, 9)))
    await session.flush()


async def get_latest_replies_for_recipients(
    session: AsyncSession, recipient_ids: Sequence[int]
) -> dict[int, PaymentReply]:
    replies: dict[int, PaymentReply] = {}
    for batch in batched(recipient_ids, 500):
        latest = (
            select(func.max(PaymentReply.id).label("reply_id"))
            .where(PaymentReply.payout_recipient_id.in_(batch))
            .group_by(PaymentReply.payout_recipient_id)
            .subquery()
        )
        rows = await session.scalars(select(PaymentReply).join(latest, PaymentReply.id == latest.c.reply_id))
        replies.update((reply.payout_recipient_id, reply) for reply in rows)
    return replies
