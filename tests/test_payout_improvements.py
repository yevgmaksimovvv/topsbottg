from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from topsbottg.models import AuditLog, Payout, PayoutReadyNotification, PayoutRecipient, PayoutStatus, RecipientStatus
from topsbottg.services import (
    add_recipients,
    claim_ready_notifications,
    create_payout,
    delete_payout,
    get_or_create_user,
    get_payout,
    list_payouts,
    queue_payout_ready,
    retry_failed_recipient,
    settle_ready_notification,
)
from topsbottg.worker import deliver_ready_notification, deliver_ready_notifications


def payload():
    return {"period_start_day": 1, "period_start_month": 11, "period_end_day": 7, "period_end_month": 11}


@pytest.mark.asyncio
async def test_delete_hides_payout_but_keeps_financial_and_audit_records(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Получатель")
        payout = await create_payout(session, actor_telegram_id=123, payload=payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.completed.value
        recipient.status = RecipientStatus.paid.value
        await session.commit()
        payout_id, recipient_id = payout.id, recipient.id
    async with session_factory() as session:
        payout = await session.get(Payout, payout_id)
        await delete_payout(session, payout, actor_telegram_id=123, expected_status=PayoutStatus.completed)
        await session.commit()
        assert await get_payout(session, payout_id) is None
        assert all(item.id != payout_id for item in await list_payouts(session))
        assert (await session.get(PayoutRecipient, recipient_id)).status == RecipientStatus.paid.value
        assert await session.scalar(select(AuditLog.id).where(AuditLog.action == "delete_payout")) is not None


@pytest.mark.asyncio
async def test_payout_history_cursor_keeps_pages_stable(session_factory):
    async with session_factory() as session:
        payouts = [await create_payout(session, actor_telegram_id=123, payload=payload()) for _ in range(3)]
        await session.commit()
        first_page = await list_payouts(session, limit=2)
        second_page = await list_payouts(session, limit=2, before_id=first_page[-1].id)
        assert [payout.id for payout in first_page] == [payouts[2].id, payouts[1].id]
        assert [payout.id for payout in second_page] == [payouts[0].id]


@pytest.mark.asyncio
async def test_ready_notification_is_persisted_once_and_retried(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Получатель")
        payout = await create_payout(session, actor_telegram_id=123, payload=payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        payout.status = PayoutStatus.sent.value
        await session.flush()
        assert await queue_payout_ready(session, payout.id) is True
        assert await queue_payout_ready(session, payout.id) is False
        await session.commit()
    async with session_factory() as session:
        [notice] = await claim_ready_notifications(session)
        assert notice.telegram_id == 123
        assert "подтвердили реквизиты" in notice.message
        await session.commit()
    async with session_factory() as session:
        await settle_ready_notification(session, notice.id)
        await session.commit()
        assert (await session.get(PayoutReadyNotification, notice.id)).delivered_at is not None
        assert await claim_ready_notifications(session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_state", ["cancelled", "deleted"])
async def test_stale_ready_notification_is_discarded_without_sending(session_factory, settings, stale_state):
    async with session_factory() as session:
        user = await get_or_create_user(session, 112, "Notification recipient")
        payout = await create_payout(session, actor_telegram_id=123, payload=payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        payout.status = PayoutStatus.sent.value
        await session.flush()
        await queue_payout_ready(session, payout.id)
        payout_id = payout.id
        await session.commit()
        [notice] = await claim_ready_notifications(session)
        notice_id = notice.id
        await session.commit()
        payout = await session.get(Payout, payout_id)
        assert payout is not None
        if stale_state == "cancelled":
            payout.status = PayoutStatus.cancelled.value
        else:
            payout.deleted_at = datetime.now(UTC)
        await session.commit()

    class NeverSend:
        sent = False

        async def send_message(self, *args, **kwargs):
            self.sent = True

    bot = NeverSend()
    await deliver_ready_notification(bot, session_factory, notice_id, 123, "ready", settings)
    assert bot.sent is False
    async with session_factory() as session:
        notice = await session.scalar(select(PayoutReadyNotification))
        assert notice is not None and notice.discarded_at is not None
        assert notice.delivered_at is None
        assert await claim_ready_notifications(session) == []


@pytest.mark.asyncio
async def test_cancelled_payout_before_notification_claim_is_terminally_discarded(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 114, "Notification recipient")
        payout = await create_payout(session, actor_telegram_id=123, payload=payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        payout.status = PayoutStatus.sent.value
        await session.flush()
        await queue_payout_ready(session, payout.id)
        payout.status = PayoutStatus.cancelled.value
        await session.commit()

    class NeverSend:
        sent = False

        async def send_message(self, *args, **kwargs):
            self.sent = True

    bot = NeverSend()
    await deliver_ready_notifications(bot, session_factory, settings)
    assert bot.sent is False
    async with session_factory() as session:
        notice = await session.scalar(select(PayoutReadyNotification))
        assert notice is not None and notice.discarded_at is not None


@pytest.mark.asyncio
async def test_ready_notification_telegram_error_retries_and_restart_recovers(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 113, "Notification recipient")
        payout = await create_payout(session, actor_telegram_id=123, payload=payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        payout.status = PayoutStatus.sent.value
        await session.flush()
        await queue_payout_ready(session, payout.id)
        await session.commit()
        [notice] = await claim_ready_notifications(session)
        notice.claimed_until = datetime.now(UTC)
        await session.commit()

    class FailingBot:
        async def send_message(self, *args, **kwargs):
            raise RuntimeError("Telegram unavailable")

    await deliver_ready_notifications(FailingBot(), session_factory, settings)
    async with session_factory() as session:
        notice = await session.get(PayoutReadyNotification, notice.id)
        assert notice is not None and notice.attempts == 1
        assert notice.last_error == "RuntimeError: Telegram unavailable"
        assert notice.next_attempt_at is not None
        # Simulate backoff expiry and a worker restart after its lease expired.
        notice.next_attempt_at = datetime.now(UTC)
        notice.claimed_until = None
        await session.commit()

    class WorkingBot:
        sent = 0

        async def send_message(self, *args, **kwargs):
            self.sent += 1

    bot = WorkingBot()
    await deliver_ready_notifications(bot, session_factory, settings)
    assert bot.sent == 1
    async with session_factory() as session:
        notice = await session.get(PayoutReadyNotification, notice.id)
        assert notice is not None and notice.delivered_at is not None
        assert notice.attempts == 2


@pytest.mark.asyncio
async def test_retry_reopens_partially_failed_payout(session_factory):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Получатель")
        payout = await create_payout(session, actor_telegram_id=123, payload=payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.failed.value
        recipient.failure_code = "local_error"
        payout.status = PayoutStatus.partially_failed.value
        await session.commit()
        await retry_failed_recipient(session, recipient, actor_telegram_id=123)
        await session.commit()
        assert recipient.status == RecipientStatus.pending.value
        assert payout.status == PayoutStatus.sending.value

@pytest.mark.asyncio
async def test_add_recipients_rejected_after_payout_sent(client, session_factory, admin_init_data):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Получатель")
        payout = await create_payout(session, actor_telegram_id=123, payload=payload())
        payout.status = PayoutStatus.sent.value
        await session.commit()
        payout_id, user_id = payout.id, user.id
    response = await client.post(
        f"/api/admin/payouts/{payout_id}/recipients",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"user_ids": [user_id]},
    )
    assert response.status_code == 409
    async with session_factory() as session:
        assert await session.scalar(select(PayoutRecipient.id).where(PayoutRecipient.payout_id == payout_id)) is None


def test_hide_payout_openapi_requires_expected_status(app):
    document = app.openapi()
    parameters = document["paths"]["/api/admin/payouts/{payout_id}"]["delete"]["parameters"]
    expected_status = next(parameter for parameter in parameters if parameter["name"] == "expected_status")
    assert expected_status["in"] == "query"
    assert expected_status["required"] is True
    assert expected_status["schema"]["$ref"] == "#/components/schemas/PayoutStatus"
    status_schema = document["components"]["schemas"]["PayoutStatus"]
    assert status_schema["type"] == "string"
    assert set(status_schema["enum"]) == {status.value for status in PayoutStatus}


@pytest.mark.parametrize(
    ("reviewed", "current", "result", "conflict"),
    [
        ("draft", "draft", "draft", None),
        ("sent", "sent", "cancelled", None),
        ("partially_failed", "partially_failed", "cancelled", None),
        ("completed", "completed", "completed", None),
        ("cancelled", "cancelled", "cancelled", None),
        ("sending", "sending", "sending", "payout_sending"),
        ("draft", "sent", "sent", "payout_status_changed"),
        ("sent", "completed", "completed", "payout_status_changed"),
        ("sent", "sending", "sending", "payout_sending"),
    ],
)
@pytest.mark.asyncio
async def test_hide_payout_effect_and_preserved_snapshot(
    client, session_factory, admin_init_data, non_admin_init_data, reviewed, current, result, conflict
):
    snapshot = {"raw_payment_details": "Синтетический снимок"}
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload={"period_start_day": 1, "period_start_month": 3, "period_end_day": 14, "period_end_month": 3},
        )
        user = await get_or_create_user(session, 10001, "Тестовый получатель")
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = current
        recipient.payment_profile_snapshot = snapshot
        recipient.payment_snapshot_version = 3
        await session.commit()
        payout_id, recipient_id = payout.id, recipient.id

    headers = {"X-Telegram-Init-Data": admin_init_data}
    path = f"/api/admin/payouts/{payout_id}"
    for params in ({}, {"expected_status": "unknown"}):
        assert (await client.delete(path, headers=headers, params=params)).status_code == 422
    params = {"expected_status": reviewed}
    assert (await client.delete(path, params=params)).status_code == 401
    assert (await client.delete(
        path, headers={"X-Telegram-Init-Data": non_admin_init_data}, params=params
    )).status_code == 403
    response = await client.delete(path, headers=headers, params=params)
    if conflict:
        assert response.status_code == 409
        assert response.json()["detail"] == conflict
    else:
        assert response.status_code == 204

    async with session_factory() as session:
        payout = await session.get(Payout, payout_id)
        recipient = await session.get(PayoutRecipient, recipient_id)
        assert payout.status == result
        assert (payout.deleted_at is None) == bool(conflict)
        assert recipient.payment_profile_snapshot == snapshot
        assert recipient.payment_snapshot_version == 3
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "delete_payout"))
        assert (audit is None) == bool(conflict)
    assert (await client.get(path, headers=headers)).status_code == (200 if conflict else 404)
