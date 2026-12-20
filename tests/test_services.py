from __future__ import annotations

import importlib
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from topsbottg.models import AuditLog, Payout, PayoutRecipient, PayoutStatus, RecipientStatus
from topsbottg.services import (
    PayoutClosedConflict,
    ProfileConfirmationStatus,
    SnapshotVersionConflict,
    add_recipients,
    cancel_recipient,
    claim_pending_recipients,
    complete_payout,
    confirm_saved_profile,
    create_payout,
    finalize_payout_after_worker,
    get_admin_events_broadcaster,
    get_or_create_user,
    list_users,
    mark_paid,
    payout_workflow_state,
    profile_confirmation_token,
    recover_stale_sending,
    retry_failed_recipient,
    save_payment_reply,
    save_profile_and_snapshot,
    send_selected_payout,
    soft_delete_payment_profile,
    start_user,
    update_payout,
    upsert_full_name,
    upsert_payment_profile,
    validate_message_template,
)


@pytest.mark.parametrize(
    ("payout_status", "recipient_statuses", "expected"),
    [
        ("draft", ["paid"], "draft"),
        ("sending", ["payment_received"], "sending"),
        ("sent", [], "no_recipients"),
        ("sent", ["failed", "paid"], "delivery_errors"),
        ("sent", ["payment_received", "payment_received"], "ready_for_payment"),
        ("sent", ["payment_received", "paid"], "ready_for_payment"),
        ("sent", ["paid", "paid"], "paid"),
        ("sent", ["paid", "cancelled"], "paid"),
        ("sent", ["payment_received", "cancelled"], "ready_for_payment"),
        ("sent", ["payment_required", "cancelled"], "awaiting_confirmation"),
        ("sent", ["failed", "cancelled"], "delivery_errors"),
        ("sent", ["cancelled", "cancelled"], "no_active_recipients"),
        ("sent", ["paid", "cancelled", "cancelled", "cancelled"], "paid"),
        ("sent", ["payment_received", "paid", "cancelled", "cancelled"], "ready_for_payment"),
        ("sent", ["payment_required", "cancelled", "cancelled"], "awaiting_confirmation"),
        ("sent", ["payment_received", "sent"], "awaiting_confirmation"),
        ("cancelled", ["paid"], "cancelled"),
        ("completed", ["paid", "paid"], "paid"),
        ("completed", ["paid", "cancelled"], "paid"),
        ("completed", ["payment_received"], "closed"),
        ("completed", ["payment_required"], "closed"),
        ("completed", ["paid", "payment_received"], "closed"),
        ("completed", ["cancelled", "cancelled"], "closed"),
        ("completed", [], "closed"),
    ],
)
def test_payout_workflow_state(payout_status, recipient_statuses, expected):
    payout = Payout(status=payout_status)
    recipients = [PayoutRecipient(status=status) for status in recipient_statuses]
    assert payout_workflow_state(payout, recipients) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("final_status", [PayoutStatus.completed.value, PayoutStatus.cancelled.value])
async def test_mark_paid_rejects_closed_payout_and_preserves_snapshot(session_factory, final_status):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = final_status
        recipient.status = RecipientStatus.payment_received.value
        recipient.payment_profile_snapshot = {"raw_payment_details": "original account"}
        recipient.payment_snapshot_version = 1
        recipient_id = recipient.id
        await session.commit()

        with pytest.raises(PayoutClosedConflict, match="payout_closed|payout_cancelled"):
            await mark_paid(session, recipient, actor_telegram_id=123, expected_snapshot_version=1)
        await session.rollback()

        saved = await session.get(PayoutRecipient, recipient_id)
        assert saved.status == RecipientStatus.payment_received.value
        assert saved.payment_profile_snapshot == {"raw_payment_details": "original account"}
        assert saved.payment_snapshot_version == 1
        assert saved.paid_at is None


@pytest.mark.asyncio
async def test_completed_payout_snapshot_remains_frozen_after_profile_edit(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await upsert_payment_profile(session, user, "original account")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.sent.value
        recipient.status = RecipientStatus.payment_received.value
        recipient.payment_profile_snapshot = {"raw_payment_details": "original account"}
        recipient.payment_snapshot_version = 1
        await session.commit()

        await complete_payout(session, payout, actor_telegram_id=123)
        await session.commit()
        await save_profile_and_snapshot(session, user=user, payload="new account", active_recipient=None)
        await session.commit()

        saved = await session.get(PayoutRecipient, recipient.id)
        assert saved.status == RecipientStatus.payment_received.value
        assert saved.payment_profile_snapshot == {"raw_payment_details": "original account"}
        assert saved.payment_snapshot_version == 1
        with pytest.raises(PayoutClosedConflict, match="payout_closed"):
            await mark_paid(session, saved, actor_telegram_id=123, expected_snapshot_version=1)
        await session.rollback()


def test_payout_workflow_state_rejects_unknown_recipient_status():
    payout = Payout(status=PayoutStatus.sent.value)
    with pytest.raises(ValueError, match="unsupported recipient status"):
        payout_workflow_state(payout, [PayoutRecipient(status="unexpected")])


def _events(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for record in caplog.records:
        try:
            events.append(json.loads(record.getMessage()))
        except json.JSONDecodeError:
            continue
    return events


def _capture_admin_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    events: list[tuple[str, dict[str, object]]] = []

    def _publish(event_type: str, payload: dict[str, object] | None = None) -> None:
        events.append((event_type, payload or {}))

    monkeypatch.setattr(get_admin_events_broadcaster(), "publish", _publish)
    return events


async def _create_payout_with_recipient(session_factory, *, with_profile: bool = False):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload={
                "period_start_day": 1,
                "period_start_month": 2,
                "period_end_day": 28,
                "period_end_month": 2,
                "message_template": None,
            },
        )
        if with_profile:
            await upsert_payment_profile(session, user, "Иван Иванов\n+79990000000\nT-Bank\ncomment")
        [recipient] = await add_recipients(session, payout, [user.id])
        await session.commit()
    return payout, recipient, user


def _payout_payload(
    *,
    start_day: int = 1,
    start_month: int = 2,
    end_day: int = 28,
    end_month: int = 2,
    message_template: str | None = None,
) -> dict[str, object]:
    return {
        "period_start_day": start_day,
        "period_start_month": start_month,
        "period_end_day": end_day,
        "period_end_month": end_month,
        "message_template": message_template,
    }


@pytest.mark.asyncio
async def test_registration_new_user(session_factory):
    async with session_factory() as session:
        user, needs_name = await start_user(session, 111)
        await session.commit()
        assert needs_name is True
        assert user.telegram_id == 111


@pytest.mark.asyncio
async def test_registration_repeat_start(session_factory):
    async with session_factory() as session:
        first, needs_name = await start_user(session, 111)
        await session.commit()
    async with session_factory() as session:
        second, needs_name_again = await start_user(session, 111)
        await session.commit()
    assert first.id == second.id
    assert needs_name is True
    assert needs_name_again is True


@pytest.mark.asyncio
async def test_update_full_name(session_factory, monkeypatch: pytest.MonkeyPatch):
    events = _capture_admin_events(monkeypatch)
    async with session_factory() as session:
        user = await upsert_full_name(session, 111, "Иван Иванов")
        await session.commit()
    assert user.full_name == "Иван Иванов"
    assert events == [("users_changed", {"user_id": user.id, "telegram_user_id": 111})]


def test_validate_message_template_accepts_allowed_placeholders():
    validate_message_template("Выплата за {period_label}")
    validate_message_template("Выплата за {period_start} - {period_end}")
    validate_message_template("Escaped braces {{ok}} and text")


@pytest.mark.parametrize(
    "template",
    [
        "Bad {name}",
        "Bad {period_label!r}",
        "Bad {period_label:>10}",
        "Bad {",
    ],
)
def test_validate_message_template_rejects_invalid_templates(template):
    with pytest.raises(ValueError):
        validate_message_template(template)


@pytest.mark.asyncio
async def test_payment_profile_lifecycle(
    session_factory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    caplog.set_level(logging.INFO)
    admin_events = _capture_admin_events(monkeypatch)
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await session.commit()
    async with session_factory() as session:
        user = await session.scalar(select(type(user)).where(type(user).id == user.id))
        profile = await upsert_payment_profile(session, user, "Иван Иванов\n+79990000000\nT-Bank")
        await session.commit()
        assert profile.raw_payment_details == "Иван Иванов\n+79990000000\nT-Bank"
    async with session_factory() as session:
        user = await session.scalar(select(type(user)).where(type(user).id == user.id))
        await soft_delete_payment_profile(session, user)
        await session.commit()
        profile = await session.scalar(select(type(profile)).where(type(profile).user_id == user.id))
        assert profile.deleted_at is not None
    events = _events(caplog)
    assert any(event.get("event") == "payment_details_upsert_requested" for event in events)
    assert any(event.get("event") == "payment_details_upsert_completed" for event in events)
    assert "Иван Иванов\n+79990000000\nT-Bank" not in json.dumps(events, ensure_ascii=False)
    assert admin_events == [
        ("users_changed", {"user_id": user.id, "telegram_user_id": 111}),
        ("users_changed", {"user_id": user.id, "telegram_user_id": 111}),
    ]


@pytest.mark.asyncio
async def test_list_users_sorts_by_full_name_then_id(session_factory):
    async with session_factory() as session:
        first = await get_or_create_user(session, 111, "Иван Иванов")
        second = await get_or_create_user(session, 222, "Алексей Петров")
        third = await get_or_create_user(session, 333, "Иван Иванов")
        await session.commit()

    async with session_factory() as session:
        rows = await list_users(session, limit=10)

    assert [user.full_name for user, _ in rows] == ["Алексей Петров", "Иван Иванов", "Иван Иванов"]
    assert [user.id for user, _ in rows] == [second.id, first.id, third.id]


def test_remove_user_is_active_migration_roundtrip():
    migration_path = Path(__file__).resolve().parents[1] / "migrations/versions/0006_remove_user_is_active.py"
    spec = importlib.util.spec_from_file_location("remove_user_is_active_migration", migration_path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    sa.Table(
        "users",
        metadata,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("full_name", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.UniqueConstraint("telegram_id"),
    )
    metadata.create_all(engine)

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        ops = Operations(context)
        original_op = migration.op
        migration.op = ops
        try:
            migration.upgrade()
            columns = {column["name"]: column for column in sa.inspect(connection).get_columns("users")}
            assert "is_active" not in columns
            migration.downgrade()
            columns = {column["name"]: column for column in sa.inspect(connection).get_columns("users")}
            assert "is_active" in columns
            assert columns["is_active"]["nullable"] is False
        finally:
            migration.op = original_op
    engine.dispose()


@pytest.mark.asyncio
async def test_create_payout_rejects_invalid_period(session_factory):
    async with session_factory() as session:
        with pytest.raises(ValueError):
            await create_payout(
                session,
                actor_telegram_id=123,
                payload={
                    "period_start_day": 31,
                    "period_start_month": 2,
                    "period_end_day": 1,
                    "period_end_month": 2,
                    "message_template": None,
                },
            )


@pytest.mark.asyncio
async def test_create_payout_rejects_invalid_template(session_factory):
    async with session_factory() as session:
        with pytest.raises(ValueError):
            await create_payout(
                session,
                actor_telegram_id=123,
                payload={
                    "period_start_day": 1,
                    "period_start_month": 2,
                    "period_end_day": 28,
                    "period_end_month": 2,
                    "message_template": "Hello {name}",
                },
            )


@pytest.mark.asyncio
async def test_create_payout_accepts_same_start_and_end(session_factory):
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload={
                "period_start_day": 5,
                "period_start_month": 6,
                "period_end_day": 5,
                "period_end_month": 6,
                "message_template": None,
            },
        )
        await session.commit()
    assert payout.period_start_day == 5
    assert payout.period_end_day == 5


@pytest.mark.asyncio
async def test_create_two_payouts_with_same_period(session_factory):
    async with session_factory() as session:
        first = await create_payout(
            session,
            actor_telegram_id=123,
            payload={
                "period_start_day": 5,
                "period_start_month": 6,
                "period_end_day": 5,
                "period_end_month": 6,
                "message_template": None,
            },
        )
        second = await create_payout(
            session,
            actor_telegram_id=123,
            payload={
                "period_start_day": 5,
                "period_start_month": 6,
                "period_end_day": 5,
                "period_end_month": 6,
                "message_template": None,
            },
        )
        await session.commit()
    assert first.id != second.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_fragment"),
    [
        (
            {
                "period_start_day": 1,
                "period_start_month": 13,
                "period_end_day": 5,
                "period_end_month": 6,
                "message_template": None,
            },
            "Месяц начала",
        ),
        (
            {
                "period_start_day": 0,
                "period_start_month": 6,
                "period_end_day": 5,
                "period_end_month": 6,
                "message_template": None,
            },
            "День начала",
        ),
        (
            {
                "period_start_day": 31,
                "period_start_month": 2,
                "period_end_day": 5,
                "period_end_month": 6,
                "message_template": None,
            },
            "невозможная дата",
        ),
    ],
)
async def test_create_payout_rejects_day_month_validation(session_factory, payload, expected_fragment):
    async with session_factory() as session:
        with pytest.raises(ValueError) as exc_info:
            await create_payout(session, actor_telegram_id=123, payload=payload)
    assert expected_fragment in str(exc_info.value)


@pytest.mark.asyncio
async def test_create_payout_accepts_29_february(session_factory):
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload={
                "period_start_day": 29,
                "period_start_month": 2,
                "period_end_day": 29,
                "period_end_month": 2,
                "message_template": None,
            },
        )
        await session.commit()
    assert payout.period_start_day == 29


@pytest.mark.asyncio
async def test_update_payout_validates_dates_and_template(session_factory):
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload={
                "period_start_day": 1,
                "period_start_month": 2,
                "period_end_day": 28,
                "period_end_month": 2,
                "message_template": None,
            },
        )
        await session.commit()

    async with session_factory() as session:
        payout = await session.get(type(payout), payout.id)
        with pytest.raises(ValueError):
            await update_payout(
                session,
                payout,
                actor_telegram_id=123,
                payload={
                    "period_start_day": 31,
                    "period_start_month": 4,
                    "period_end_day": 1,
                    "period_end_month": 4,
                },
            )
        with pytest.raises(ValueError):
            await update_payout(
                session,
                payout,
                actor_telegram_id=123,
                payload={"message_template": "{amount}"},
            )


@pytest.mark.asyncio
async def test_upsert_payment_profile_rejects_whitespace_only(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await session.commit()
    async with session_factory() as session:
        user = await session.scalar(select(type(user)).where(type(user).id == user.id))
        with pytest.raises(ValueError):
            await upsert_payment_profile(session, user, "   ")


@pytest.mark.asyncio
async def test_upsert_payment_profile_rejects_legacy_structured_payload(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await session.commit()
    async with session_factory() as session:
        user = await session.scalar(select(type(user)).where(type(user).id == user.id))
        with pytest.raises(ValueError):
            await upsert_payment_profile(
                session,
                user,
                {
                    "recipient_full_name": "Иван Иванов",
                    "phone": "+79990000000",
                    "bank_name": "T-Bank",
                    "comment": "note",
                },
            )


@pytest.mark.asyncio
async def test_create_recipient_pending_by_default(session_factory):
    async with session_factory() as session:
        payout, recipient, _ = await _create_payout_with_recipient(session_factory)
    async with session_factory() as session:
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        assert db_recipient.status == RecipientStatus.pending.value


@pytest.mark.asyncio
async def test_claim_pending_recipients_moves_to_sending(session_factory):
    payout, recipient, _ = await _create_payout_with_recipient(session_factory)
    async with session_factory() as session:
        payout = await session.get(type(payout), payout.id)
        payout.status = "sending"
        await session.commit()
    async with session_factory() as session:
        claimed = await claim_pending_recipients(session, limit=10)
        await session.commit()
    assert [row.id for row in claimed] == [recipient.id]
    async with session_factory() as session:
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        assert db_recipient.status == RecipientStatus.sending.value


@pytest.mark.asyncio
async def test_repeat_claim_skips_already_claimed(session_factory):
    payout, recipient, _ = await _create_payout_with_recipient(session_factory)
    async with session_factory() as session:
        db_payout = await session.get(type(payout), payout.id)
        db_payout.status = "sending"
        await session.commit()
    async with session_factory() as session:
        first = await claim_pending_recipients(session, limit=10)
        await session.commit()
    async with session_factory() as session:
        second = await claim_pending_recipients(session, limit=10)
        await session.commit()
    assert [row.id for row in first] == [recipient.id]
    assert second == []


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status", [RecipientStatus.cancelled.value, RecipientStatus.paid.value])
async def test_worker_never_claims_cancelled_or_paid(session_factory, initial_status):
    payout, recipient, _ = await _create_payout_with_recipient(session_factory)
    async with session_factory() as session:
        db_payout = await session.get(type(payout), payout.id)
        db_payout.status = "sending"
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        db_recipient.status = initial_status
        await session.commit()
    async with session_factory() as session:
        claimed = await claim_pending_recipients(session, limit=10)
        await session.commit()
    assert claimed == []


@pytest.mark.asyncio
async def test_successful_send_without_profile_sets_payment_required(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=3, end_day=31, end_month=3),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    async with session_factory() as session:
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        db_recipient.status = RecipientStatus.payment_required.value
        db_recipient.sent_at = datetime.now(UTC)
        await session.commit()
    async with session_factory() as session:
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        assert db_recipient.status == RecipientStatus.payment_required.value


@pytest.mark.asyncio
async def test_successful_send_with_profile_sets_sent(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await upsert_payment_profile(session, user, "Иван Иванов\n+79990000000\nT-Bank")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=3, end_day=31, end_month=3),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    async with session_factory() as session:
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        snapshot = {
            "raw_payment_details": "Иван Иванов\n+79990000000\nT-Bank",
        }
        db_recipient.status = RecipientStatus.sent.value
        db_recipient.sent_at = datetime.now(UTC)
        db_recipient.payment_profile_snapshot = snapshot
        await session.commit()
    async with session_factory() as session:
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        assert db_recipient.status == RecipientStatus.sent.value


@pytest.mark.asyncio
async def test_send_failure_sets_failed(session_factory):
    payout, recipient, _ = await _create_payout_with_recipient(session_factory)
    async with session_factory() as session:
        db_payout = await session.get(type(payout), payout.id)
        db_payout.status = "sending"
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        db_recipient.status = RecipientStatus.sending.value
        await session.commit()
    async with session_factory() as session:
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        db_recipient.status = RecipientStatus.failed.value
        db_recipient.failed_at = datetime.now(UTC)
        db_recipient.failure_reason = "boom"
        await session.commit()
    async with session_factory() as session:
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        assert db_recipient.status == RecipientStatus.failed.value


@pytest.mark.asyncio
async def test_stale_sending_has_unknown_outcome_after_interrupted_send(session_factory):
    payout, recipient, _ = await _create_payout_with_recipient(session_factory)
    async with session_factory() as session:
        db_payout = await session.get(Payout, payout.id)
        db_payout.status = PayoutStatus.sending.value
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        db_recipient.status = RecipientStatus.sending.value
        db_recipient.updated_at = datetime.now(UTC) - timedelta(minutes=11)
        await session.commit()
    async with session_factory() as session:
        restored = await recover_stale_sending(session)
        await session.commit()
        assert restored == 1
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.failed.value
        assert refreshed.failure_code == "outcome_unknown"
        assert "Проверьте Telegram" in refreshed.failure_reason
        assert refreshed.failed_at is not None
        payout = await session.get(Payout, recipient.payout_id)
        assert payout.status == PayoutStatus.partially_failed.value


@pytest.mark.asyncio
async def test_payment_required_to_payment_received_after_raw_payment_details(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=3, end_day=31, end_month=3),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_required.value
        await session.commit()
    async with session_factory() as session:
        user = await session.get(type(user), user.id)
        active_recipient = await session.get(PayoutRecipient, recipient.id)
        await save_profile_and_snapshot(
            session,
            user=user,
            payload="Иван Иванов\n+79990000000\nT-Bank",
            active_recipient=active_recipient,
        )
        await session.commit()
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.payment_received.value
        assert refreshed.payment_profile_snapshot["raw_payment_details"] == "Иван Иванов\n+79990000000\nT-Bank"


@pytest.mark.asyncio
async def test_free_text_reply_does_not_auto_mark_payment_received(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=3, end_day=31, end_month=3),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sent.value
        await session.commit()
        await save_payment_reply(session, recipient, "просто текст", parsed={"raw": "просто текст"})
        await session.commit()
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.sent.value
        assert refreshed.replied_at is not None


@pytest.mark.asyncio
async def test_confirm_saved_profile_sets_payment_received(session_factory, monkeypatch: pytest.MonkeyPatch):
    events = _capture_admin_events(monkeypatch)
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        profile = await upsert_payment_profile(session, user, "Иван Иванов\n+79990000000\nT-Bank\ncomment")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=4, end_day=30, end_month=4),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        token = profile_confirmation_token(recipient.id, profile)
        recipient.status = RecipientStatus.sent.value
        await session.commit()
    events.clear()
    async with session_factory() as session:
        saved = await confirm_saved_profile(session, recipient_id=recipient.id, user_id=user.id, token=token)
        await session.commit()
        assert saved.status == ProfileConfirmationStatus.confirmed
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.payment_received.value
        assert refreshed.payment_profile_snapshot["raw_payment_details"] == "Иван Иванов\n+79990000000\nT-Bank\ncomment"
    assert events == [("payout_recipients_changed", {"payout_id": payout.id, "reason": "confirm_saved_profile"})]


@pytest.mark.asyncio
async def test_confirm_saved_profile_idor_rejected(session_factory):
    async with session_factory() as session:
        owner = await get_or_create_user(session, 111, "Иван Иванов")
        attacker = await get_or_create_user(session, 222, "Петр Петров")
        profile = await upsert_payment_profile(session, owner, "Иван Иванов\n+79990000000\nT-Bank")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=4, end_day=30, end_month=4),
        )
        [recipient] = await add_recipients(session, payout, [owner.id])
        token = profile_confirmation_token(recipient.id, profile)
        recipient.status = RecipientStatus.sent.value
        await session.commit()
    async with session_factory() as session:
        result = await confirm_saved_profile(session, recipient_id=recipient.id, user_id=attacker.id, token=token)
        await session.commit()
        assert result.status == ProfileConfirmationStatus.invalid
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.sent.value
        assert refreshed.payment_profile_snapshot is None


@pytest.mark.asyncio
async def test_mark_paid_service(session_factory, monkeypatch: pytest.MonkeyPatch):
    events = _capture_admin_events(monkeypatch)
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=1, end_day=31, end_month=1),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        await session.commit()
    events.clear()
    async with session_factory() as session:
        recipient = await session.get(PayoutRecipient, recipient.id)
        recipient = await mark_paid(
            session,
            recipient,
            actor_telegram_id=123,
            paid_note="ok",
            expected_snapshot_version=recipient.payment_snapshot_version,
        )
        await session.commit()
        assert recipient.status == RecipientStatus.paid.value
        assert recipient.paid_by_admin_id == 123
    assert events == [("payout_recipients_changed", {"payout_id": payout.id, "reason": "mark_paid"})]


@pytest.mark.asyncio
async def test_mark_paid_rejects_stale_snapshot_version_without_mutation(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "user")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        recipient.payment_profile_snapshot = {"raw_payment_details": "new details"}
        recipient.payment_snapshot_version = 2
        await session.commit()
    async with session_factory() as session:
        recipient = await session.get(PayoutRecipient, recipient.id)
        recipient_id = recipient.id
        with pytest.raises(SnapshotVersionConflict):
            await mark_paid(
                session,
                recipient,
                actor_telegram_id=123,
                expected_snapshot_version=1,
            )
        await session.rollback()
    async with session_factory() as session:
        unchanged = await session.get(PayoutRecipient, recipient_id)
        assert unchanged.status == RecipientStatus.payment_received.value
        assert unchanged.payment_snapshot_version == 2
        assert unchanged.payment_profile_snapshot == {"raw_payment_details": "new details"}


@pytest.mark.asyncio
async def test_profile_edit_updates_only_confirmed_unpaid_active_snapshots(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "user")
        await upsert_payment_profile(session, user, "old details")
        active_payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [active] = await add_recipients(session, active_payout, [user.id])
        active_payout.status = PayoutStatus.sent.value
        active.status = RecipientStatus.payment_received.value
        active.payment_profile_snapshot = {"raw_payment_details": "old details"}
        active.payment_snapshot_version = 1
        second_active_payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [second_active] = await add_recipients(session, second_active_payout, [user.id])
        second_active_payout.status = PayoutStatus.partially_failed.value
        second_active.status = RecipientStatus.payment_received.value
        second_active.payment_profile_snapshot = {"raw_payment_details": "old details"}
        second_active.payment_snapshot_version = 1
        paid_payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [paid] = await add_recipients(session, paid_payout, [user.id])
        paid_payout.status = PayoutStatus.sent.value
        paid.status = RecipientStatus.paid.value
        paid.payment_profile_snapshot = {"raw_payment_details": "old details"}
        paid.payment_snapshot_version = 1
        closed_payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [closed] = await add_recipients(session, closed_payout, [user.id])
        closed_payout.status = PayoutStatus.completed.value
        closed.status = RecipientStatus.payment_received.value
        closed.payment_profile_snapshot = {"raw_payment_details": "old details"}
        closed.payment_snapshot_version = 1
        cancelled_payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [cancelled] = await add_recipients(session, cancelled_payout, [user.id])
        cancelled_payout.status = PayoutStatus.cancelled.value
        cancelled.status = RecipientStatus.payment_received.value
        cancelled.payment_profile_snapshot = {"raw_payment_details": "old details"}
        cancelled.payment_snapshot_version = 1
        await session.commit()
    async with session_factory() as session:
        user = await session.get(type(user), user.id)
        await save_profile_and_snapshot(session, user=user, payload="new details", active_recipient=None)
        await session.commit()
    async with session_factory() as session:
        user = await session.get(type(user), user.id)
        await save_profile_and_snapshot(session, user=user, payload="new details", active_recipient=None)
        await session.commit()
    async with session_factory() as session:
        updated = await session.get(PayoutRecipient, active.id)
        updated_second = await session.get(PayoutRecipient, second_active.id)
        unchanged_paid = await session.get(PayoutRecipient, paid.id)
        unchanged_closed = await session.get(PayoutRecipient, closed.id)
        unchanged_cancelled = await session.get(PayoutRecipient, cancelled.id)
        assert updated.payment_profile_snapshot == {"raw_payment_details": "new details"}
        assert updated.payment_snapshot_version == 2
        assert updated.payment_snapshot_updated_at is not None
        assert updated.status == RecipientStatus.payment_received.value
        assert updated_second.payment_profile_snapshot == {"raw_payment_details": "new details"}
        assert updated_second.payment_snapshot_version == 2
        assert unchanged_paid.payment_profile_snapshot == {"raw_payment_details": "old details"}
        assert unchanged_closed.payment_profile_snapshot == {"raw_payment_details": "old details"}
        assert unchanged_cancelled.payment_profile_snapshot == {"raw_payment_details": "old details"}


@pytest.mark.asyncio
async def test_add_recipients_logs_counts_without_details(
    session_factory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    caplog.set_level(logging.INFO)
    admin_events = _capture_admin_events(monkeypatch)
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=2, end_day=28, end_month=2),
        )
        await session.commit()

    admin_events.clear()
    async with session_factory() as session:
        payout = await session.get(type(payout), payout.id)
        created = await add_recipients(session, payout, [user.id])
        await session.commit()
        assert len(created) == 1

    caplog_events = _events(caplog)
    completed = next(
        event
        for event in caplog_events
        if event.get("event") == "payout_action_completed" and event.get("action") == "add_recipients"
    )
    assert completed["payout_id"] == payout.id
    assert completed["result_count"] == 1
    assert "Иван Иванов" not in json.dumps(caplog_events, ensure_ascii=False)
    assert admin_events == [
        ("payout_recipients_changed", {"payout_id": payout.id, "reason": "add_recipients"}),
        ("payouts_changed", {"payout_id": payout.id, "reason": "add_recipients"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial_status",
    [
        RecipientStatus.pending.value,
        RecipientStatus.sent.value,
        RecipientStatus.failed.value,
        RecipientStatus.cancelled.value,
    ],
)
async def test_mark_paid_rejects_wrong_status(session_factory, initial_status):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=1, end_day=31, end_month=1),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = initial_status
        await session.commit()
        with pytest.raises(ValueError):
            await mark_paid(
                session,
                recipient,
                actor_telegram_id=123,
                expected_snapshot_version=recipient.payment_snapshot_version,
            )


@pytest.mark.asyncio
async def test_paid_cannot_be_cancelled(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=1, end_day=31, end_month=1),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.paid.value
        await session.commit()
        with pytest.raises(ValueError):
            await cancel_recipient(session, recipient, actor_telegram_id=123)


@pytest.mark.asyncio
async def test_worker_does_not_overwrite_paid_or_payment_received(session_factory):
    payout, recipient, user = await _create_payout_with_recipient(session_factory)
    async with session_factory() as session:
        db_payout = await session.get(type(payout), payout.id)
        db_payout.status = "sending"
        db_recipient = await session.get(PayoutRecipient, recipient.id)
        db_recipient.status = RecipientStatus.payment_received.value
        await session.commit()
    async with session_factory() as session:
        claimed = await claim_pending_recipients(session, limit=10)
        await session.commit()
    assert claimed == []
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.payment_received.value


@pytest.mark.asyncio
async def test_payout_terminal_state_after_worker(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=2, end_day=28, end_month=2),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.sending.value
        recipient.status = RecipientStatus.failed.value
        await session.commit()
    async with session_factory() as session:
        payout = await session.get(type(payout), payout.id)
        await finalize_payout_after_worker(session, payout)
        await session.commit()
    async with session_factory() as session:
        refreshed = await session.get(type(payout), payout.id)
        assert refreshed.status == "partially_failed"


@pytest.mark.asyncio
async def test_retry_failed_recipient(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=2, end_day=28, end_month=2),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.partially_failed.value
        recipient.status = RecipientStatus.failed.value
        recipient.failed_at = datetime.now(UTC)
        recipient.failure_code = "local_error"
        await session.commit()
        recipient = await retry_failed_recipient(session, recipient, actor_telegram_id=123)
        await session.commit()
        assert recipient.status == RecipientStatus.pending.value


@pytest.mark.asyncio
async def test_audit_log_does_not_store_payment_details(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=1, end_day=31, end_month=1),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        await session.commit()
        await mark_paid(
            session,
            recipient,
            actor_telegram_id=123,
            expected_snapshot_version=recipient.payment_snapshot_version,
        )
        await session.commit()
        rows = await session.scalars(select(AuditLog).where(AuditLog.action == "recipient_marked_paid"))
        log = rows.first()
        assert log is not None
        assert log.meta is None


@pytest.mark.asyncio
async def test_send_selected_requires_draft_status(session_factory):
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(start_day=1, start_month=2, end_day=28, end_month=2),
        )
        payout.status = PayoutStatus.sent.value
        await session.commit()
        with pytest.raises(ValueError, match="payout can only be sent from draft"):
            await send_selected_payout(
                session, payout.id, actor_telegram_id=123, user_ids=[], confirmed_user_ids=[], owner_ids={123}
            )


def test_services_source_has_no_legacy_payment_helper():
    source = (Path(__file__).resolve().parents[1] / "src/topsbottg/services.py").read_text(encoding="utf-8")
    assert "_legacy_payment_details_text" not in source


@pytest.mark.asyncio
async def test_segmented_message_renders_period_and_literal_braces(session_factory):
    from topsbottg.services import render_message_template

    async with session_factory() as session:
        payout = await create_payout(
            session, actor_telegram_id=123, payload={
                "period_start_day": 1, "period_start_month": 1,
                "period_end_day": 15, "period_end_month": 1,
                "message_before_period": "Hello {name}\nPeriod ",
                "message_after_period": "!\n  keep spaces  ",
            }
        )
        assert render_message_template(payout) == "Hello {name}\nPeriod 01.01 \u2013 15.01!\n  keep spaces  "
