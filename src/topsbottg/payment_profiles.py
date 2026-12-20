"""Maintain payment profiles and recipient snapshots in the caller's transaction."""

from __future__ import annotations

import hmac
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from topsbottg.admin_events import ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED, ADMIN_EVENT_USERS_CHANGED
from topsbottg.logging_utils import log_event
from topsbottg.models import PaymentProfile, Payout, PayoutRecipient, PayoutStatus, RecipientStatus, User

# Preserve the existing logging category for payment-profile updates.
logger = logging.getLogger("topsbottg.services")

QueueAdminEvent = Callable[[AsyncSession, str, dict[str, object]], None]
QueuePayoutReady = Callable[[AsyncSession, int], Awaitable[bool]]

ACTIVATED_PAYOUT_STATUSES = {
    PayoutStatus.sending.value,
    PayoutStatus.sent.value,
    PayoutStatus.partially_failed.value,
}

PAYMENT_RECEIPT_RECIPIENT_STATUSES = {
    RecipientStatus.sent.value,
    RecipientStatus.payment_required.value,
}


def payment_profile_snapshot(profile: PaymentProfile) -> dict[str, str | None]:
    return {
        "raw_payment_details": profile.raw_payment_details,
    }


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


def has_payment_details(profile: PaymentProfile | None) -> bool:
    return bool(
        profile and profile.deleted_at is None and profile.raw_payment_details and profile.raw_payment_details.strip()
    )


async def get_payment_profile(
    session: AsyncSession, user_id: int, *, for_update: bool = False
) -> PaymentProfile | None:
    stmt = select(PaymentProfile).where(PaymentProfile.user_id == user_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    profile = await session.scalar(stmt)
    if not has_payment_details(profile):
        return None
    return profile


async def upsert_payment_profile(
    session: AsyncSession,
    user: User,
    payload: dict | str,
    *,
    queue_admin_event: QueueAdminEvent,
) -> PaymentProfile:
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


async def soft_delete_payment_profile(
    session: AsyncSession,
    user: User,
    *,
    queue_admin_event: QueueAdminEvent,
) -> None:
    profile = await session.scalar(select(PaymentProfile).where(PaymentProfile.user_id == user.id))
    if profile and profile.deleted_at is None:
        profile.deleted_at = datetime.now(UTC)
        profile.details_revision = uuid4().hex
        await session.flush()
        queue_admin_event(
            session,
            ADMIN_EVENT_USERS_CHANGED,
            {"user_id": user.id, "telegram_user_id": user.telegram_id},
        )


async def save_profile_and_snapshot(
    session: AsyncSession,
    *,
    user: User,
    payload: dict | str,
    active_recipient: PayoutRecipient | None,
    queue_admin_event: QueueAdminEvent,
    queue_payout_ready: QueuePayoutReady,
) -> PaymentProfile:
    # Match mark_paid's lock order: User -> Payout -> PayoutRecipient.
    await session.scalar(select(User).where(User.id == user.id).with_for_update())
    old_profile = await session.scalar(
        select(PaymentProfile).where(PaymentProfile.user_id == user.id).execution_options(populate_existing=True)
    )
    old_details = (
        old_profile.raw_payment_details if old_profile is not None and has_payment_details(old_profile) else None
    )
    profile = await upsert_payment_profile(session, user, payload, queue_admin_event=queue_admin_event)
    details_changed = old_details != profile.raw_payment_details
    active_recipient_id = active_recipient.id if active_recipient is not None else None
    now = datetime.now(UTC)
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
    for event_type, payload in events:
        queue_admin_event(session, event_type, payload)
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


def profile_confirmation_token(recipient_id: int, profile: PaymentProfile) -> str:
    # The revision is random and remains server-side. The token binds it to this user and recipient.
    message = f"confirm_profile:{profile.user_id}:{recipient_id}".encode()
    return hmac.digest(bytes.fromhex(profile.details_revision), message, "sha256")[:16].hex()


async def confirm_saved_profile(
    session: AsyncSession,
    *,
    recipient_id: int,
    user_id: int,
    token: str | None,
    queue_admin_event: QueueAdminEvent,
    queue_payout_ready: QueuePayoutReady,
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
    recipient.payment_snapshot_updated_at = datetime.now(UTC)
    recipient.status = RecipientStatus.payment_received.value
    recipient.replied_at = datetime.now(UTC)
    await session.flush()
    await queue_payout_ready(session, recipient.payout_id)
    queue_admin_event(
        session,
        ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED,
        {"payout_id": recipient.payout_id, "reason": "confirm_saved_profile"},
    )
    return ProfileConfirmation(ProfileConfirmationStatus.confirmed)
