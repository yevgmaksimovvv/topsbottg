import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from topsbottg.models import AuditLog, PayoutReadyNotification, User
from topsbottg.services import (
    add_recipients,
    claim_pending_recipients,
    claim_ready_notifications,
    create_payout,
    finalize_settled_payouts,
    get_admin_events_broadcaster,
    get_payout_recipients,
    queue_payout_ready,
    send_additional_payout,
    settle_ready_notification,
    update_payout,
)
from topsbottg.worker import deliver_ready_notification, process_recipient, run_worker

pytestmark = pytest.mark.asyncio

PERIOD = {"period_start_day": 1, "period_start_month": 3, "period_end_day": 14, "period_end_month": 3}
NOW = datetime(2026, 3, 14, tzinfo=UTC)


class FakeTelegram:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, **_):
        self.messages.append((chat_id, text))


async def make_payout(
    sessions, status="partially_failed", recipient_statuses=("paid", "payment_received", "failed", "cancelled")
):
    async with sessions() as session:
        users = [
            User(telegram_id=80_000 + i, full_name=name, registration_completed_at=registered)
            for i, (name, registered) in enumerate(
                [(f"Тестовый получатель {i}", NOW) for i in range(7)]
                + [("Без ФИО", NOW), ("   ", NOW), ("Тестовый без регистрации", None)]
            )
        ]
        session.add_all(users)
        await session.flush()
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload={**PERIOD, "message_before_period": "Тестовая выплата ", "message_after_period": ". Сообщение."},
        )
        old = await add_recipients(session, payout, [user.id for user in users[: len(recipient_statuses)]])
        for recipient, recipient_status in zip(old, recipient_statuses, strict=True):
            recipient.status = recipient_status
            if recipient_status in {"paid", "payment_received"}:
                recipient.payment_profile_snapshot = {"raw_payment_details": "Синтетический снимок"}
                recipient.payment_snapshot_version = 3
                recipient.payment_snapshot_updated_at = NOW
            if recipient_status == "paid":
                recipient.paid_at = NOW
                recipient.paid_by_admin_id = 123
        payout.status = status
        await session.commit()
        return payout, users, old


async def test_additional_api_permissions_and_invalid_users(
    client,
    session_factory,
    admin_init_data,
    non_admin_init_data,
):
    payout, users, old = await make_payout(session_factory)
    path = f"/api/admin/payouts/{payout.id}/send-additional"
    json = {"user_ids": [users[4].id]}
    assert (await client.post(path, json=json)).status_code == 401
    assert (
        await client.post(path, json=json, headers={"X-Telegram-Init-Data": non_admin_init_data})
    ).status_code == 403
    headers = {"X-Telegram-Init-Data": admin_init_data}
    assert (await client.post("/api/admin/payouts/999/send-additional", json=json, headers=headers)).status_code == 404
    for ids in ([], [True], [False], [0], [-4], [1.0], ["1"], [None], [10**30], "123"):
        response = await client.post(path, json={"user_ids": ids}, headers=headers)
        assert response.status_code == 422, (ids, response.json())
    for invalid_id in [users[7].id, users[8].id, users[9].id, users[5].telegram_id]:
        response = await client.post(path, json={"user_ids": [users[4].id, invalid_id]}, headers=headers)
        assert response.status_code == 422
    async with session_factory() as session:
        assert [row.id for row in await get_payout_recipients(session, payout.id)] == [row.id for row in old]
        assert await session.scalar(select(AuditLog.id).where(AuditLog.action == "send_additional_payout")) is None
    assert (await client.delete(
        f"/api/admin/payouts/{payout.id}", headers=headers, params={"expected_status": "partially_failed"}
    )).status_code == 204
    assert (await client.post(path, json=json, headers=headers)).status_code == 404


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("draft", "payout_not_sent"),
        ("completed", "payout_closed"),
        ("cancelled", "payout_cancelled"),
        ("sending", "payout_sending"),
    ],
)
async def test_additional_api_statuses(client, session_factory, admin_init_data, status, reason):
    payout, users, old = await make_payout(session_factory, status)
    path = f"/api/admin/payouts/{payout.id}/send-additional"
    headers = {"X-Telegram-Init-Data": admin_init_data}
    response = await client.post(path, json={"user_ids": [users[4].id]}, headers=headers)
    assert response.status_code == 409
    assert response.json()["detail"] == reason
    repeat = await client.post(path, json={"user_ids": [users[0].id]}, headers=headers)
    if status == "sending":
        assert repeat.status_code == 200
        assert repeat.json()["added_count"] == 0
    else:
        assert repeat.status_code == 409
    async with session_factory() as session:
        assert [row.id for row in await get_payout_recipients(session, payout.id)] == [row.id for row in old]


async def test_additional_api_preserves_payment_history_and_only_queues_new_people(
    client,
    session_factory,
    admin_init_data,
    settings,
):
    payout, users, old = await make_payout(session_factory)
    path = f"/api/admin/payouts/{payout.id}/send-additional"
    headers = {"X-Telegram-Init-Data": admin_init_data}
    before = (await client.get(f"/api/admin/payouts/{payout.id}", headers=headers)).json()
    broadcaster = get_admin_events_broadcaster()
    events = broadcaster.subscribe()
    try:
        response = await client.post(
            path, json={"user_ids": [user.id for user in users[:5]] + [users[4].id]}, headers=headers
        )
        repeat = await client.post(path, json={"user_ids": [users[4].id]}, headers=headers)
        assert [events.get_nowait()["event"] for _ in range(3)] == [
            "payout_changed",
            "payouts_changed",
            "payout_recipients_changed",
        ]
        assert events.empty()
    finally:
        broadcaster.unsubscribe(events)
    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot["added_count"] == 1
    assert snapshot["added_user_ids"] == [users[4].id]
    assert snapshot["already_present_user_ids"] == [user.id for user in users[:4]]
    assert snapshot["detail"]["payout"] == snapshot["payout"]
    assert snapshot["payout"]["status"] == "sending"
    for field in [*PERIOD, "message_template", "message_before_period", "message_after_period"]:
        assert snapshot["payout"][field] == before["payout"][field]
    assert snapshot["recipients"][:4] == before["recipients"]
    assert repeat.status_code == 200
    assert repeat.json()["added_count"] == 0
    assert repeat.json()["already_present_user_ids"] == [users[4].id]
    async with session_factory() as session:
        [audit] = list(await session.scalars(select(AuditLog).where(AuditLog.action == "send_additional_payout")))
        assert audit.entity_id == str(payout.id)
        assert audit.meta == {"added_count": 1}
        [claimed] = await claim_pending_recipients(session, limit=20)
        assert claimed.user_id == users[4].id
        await session.commit()
    bot = FakeTelegram()
    await process_recipient(bot, session_factory, settings, claimed.id)
    assert len(bot.messages) == 1
    assert bot.messages[0][0] == users[4].telegram_id
    assert bot.messages[0][1].startswith("Тестовая выплата ")
    stop = asyncio.Event()
    await asyncio.wait_for(run_worker(bot, session_factory, settings, stop, heartbeat=lambda _: stop.set()), timeout=5)
    assert len(bot.messages) == 1
    after = (await client.get(f"/api/admin/payouts/{payout.id}", headers=headers)).json()
    assert after["payout"]["status"] == "partially_failed"
    assert after["recipients"][:4] == before["recipients"]
    assert after["recipients"][4]["status"] == "payment_required"
    async with session_factory() as session:
        assert await claim_pending_recipients(session, limit=20) == []


@pytest.mark.parametrize("old_state", ["claimed", "discarded", "delivered"])
async def test_additional_ready_notification_expires_only_undelivered_claims(session_factory, settings, old_state):
    payout, users, _ = await make_payout(session_factory, "sent", ("payment_received",))
    async with session_factory() as session:
        assert await queue_payout_ready(session, payout.id)
        [old] = await claim_ready_notifications(session)
        if old_state == "delivered":
            await settle_ready_notification(session, old.id)
        elif old_state == "discarded":
            await settle_ready_notification(session, old.id, discard=True)
        await session.commit()
    async with session_factory() as session:
        await send_additional_payout(session, payout.id, actor_telegram_id=123, user_ids=[users[1].id])
        rows = await get_payout_recipients(session, payout.id)
        rows[1].status = "payment_received"
        await session.flush()
        await finalize_settled_payouts(session)
        await session.commit()
        [current] = list(await session.scalars(select(PayoutReadyNotification)))
    bot = FakeTelegram()
    await deliver_ready_notification(bot, session_factory, old.id, old.telegram_id, old.message, settings)
    assert bot.messages == []
    if old_state == "delivered":
        assert current.id == old.id
        assert current.delivered_at is not None
    else:
        assert current.id != old.id
        assert "Все 2 получателей" in current.message
        await deliver_ready_notification(
            bot, session_factory, current.id, current.telegram_id, current.message, settings
        )
        assert bot.messages == [(123, current.message)]


async def test_update_audit_keeps_names_of_changed_fields_only(session_factory):
    payout, _, _ = await make_payout(session_factory, "draft", ())
    async with session_factory() as session:
        await update_payout(
            session,
            payout,
            actor_telegram_id=123,
            payload={"message_before_period": "Синтетический текст", "message_after_period": "."},
        )
        await session.commit()
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == "update_payout"))
        assert audit.meta == {"changed_fields": ["message_after_period", "message_before_period"]}
