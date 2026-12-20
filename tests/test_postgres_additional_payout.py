import asyncio
import os
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from test_payout_additional import FakeTelegram, make_payout

import topsbottg.services as services
from topsbottg.access import grant_admin
from topsbottg.api import create_app
from topsbottg.models import AuditLog, Base, Payout, PayoutReadyNotification, PayoutSendReceipt, User
from topsbottg.services import (
    add_recipients,
    claim_pending_recipients,
    claim_ready_notifications,
    finalize_payout_after_worker,
    finalize_settled_payouts,
    get_payout_recipients,
    queue_payout_ready,
    send_additional_payout,
)
from topsbottg.worker import deliver_ready_notification, process_recipient

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]


@pytest.fixture
async def pg_payouts():
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL is not configured")
    schema = f"additional_{uuid4().hex}"
    observer = create_async_engine(url)
    engines = [
        create_async_engine(
            url, connect_args={"server_settings": {"search_path": schema, "application_name": f"{schema}_{index}"}}
        )
        for index in range(2)
    ]
    try:
        async with observer.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engines[0].begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        first, second = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]

        async def wait_for_second_transaction_lock():
            async with observer.connect() as conn:
                async with asyncio.timeout(5):
                    while not await conn.scalar(
                        text(
                            "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE application_name = :name "
                            "AND wait_event_type = 'Lock')"
                        ),
                        {"name": f"{schema}_1"},
                    ):
                        await conn.commit()
                        await asyncio.sleep(0.01)

        yield first, second, wait_for_second_transaction_lock
    finally:
        for engine in engines:
            await engine.dispose()
        async with observer.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await observer.dispose()


@asynccontextmanager
async def pause_transaction(monkeypatch, action, operation):
    reached = asyncio.Event()
    release = asyncio.Event()
    log_audit = services.log_audit

    async def gated_audit(session, **kwargs):
        await log_audit(session, **kwargs)
        if kwargs["action"] == action and not reached.is_set():
            reached.set()
            await release.wait()

    with monkeypatch.context() as patch:
        patch.setattr(services, "log_audit", gated_audit)
        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(operation)
            try:
                await asyncio.wait_for(reached.wait(), timeout=5)
                # The second session models a different process and must use PostgreSQL to serialize.
                services._send_locks.clear()
                yield first, release, tasks
            finally:
                release.set()


@pytest.fixture
def admin_headers(admin_init_data):
    return {"X-Telegram-Init-Data": admin_init_data}


def api_client(settings, sessions, headers):
    return AsyncClient(
        transport=ASGITransport(app=create_app(settings, sessions)), base_url="http://test", headers=headers
    )


async def test_two_overlapping_additional_requests_and_worker(pg_payouts, settings, admin_headers, monkeypatch):
    first, second, wait_locked = pg_payouts
    payout, users, old = await make_payout(first)
    path = f"/api/admin/payouts/{payout.id}/send-additional"
    async with api_client(settings, first, admin_headers) as left, api_client(settings, second, admin_headers) as right:
        async with pause_transaction(
            monkeypatch, "send_additional_payout", left.post(path, json={"user_ids": [users[4].id, users[5].id]})
        ) as (winner, release, tasks):
            competing = tasks.create_task(right.post(path, json={"user_ids": [users[5].id, users[6].id]}))
            await wait_locked()
            release.set()
        assert winner.result().json()["added_user_ids"] == [users[4].id, users[5].id]
        assert competing.result().status_code == 409
        assert competing.result().json()["detail"] == "payout_sending"
        repeat = await right.post(path, json={"user_ids": [users[5].id, users[4].id]})
        assert repeat.json()["added_count"] == 0
        assert repeat.json()["already_present_user_ids"] == [users[5].id, users[4].id]

        async with second() as session:
            claimed = await claim_pending_recipients(session, limit=20)
            await session.commit()
        bot = FakeTelegram()
        for row in claimed:
            await process_recipient(bot, first, settings, row.id)
        # Restart through the existing recovery path before any per-batch finalization.
        async with second() as session:
            await finalize_settled_payouts(session)
            await session.commit()
        assert [chat_id for chat_id, _ in bot.messages] == [users[4].telegram_id, users[5].telegram_id]
        retry = await right.post(path, json={"user_ids": [users[5].id, users[6].id]})
        assert retry.json()["added_user_ids"] == [users[6].id]
        assert retry.json()["already_present_user_ids"] == [users[5].id]
    async with second() as session:
        recipients = await get_payout_recipients(session, payout.id)
        assert [row.user_id for row in recipients] == [user.id for user in users[:7]]
        assert [row.status for row in recipients[:4]] == [row.status for row in old]
        assert [row.id for row in recipients[:4]] == [row.id for row in old]


@pytest.mark.parametrize(
    ("operation", "action", "rejection"),
    [
        ("close", "complete_payout", "payout_closed"),
        ("cancel", "cancel_payout", "payout_cancelled"),
        ("delete", "delete_payout", "payout not found"),
    ],
)
@pytest.mark.parametrize("additional_first", [False, True])
async def test_additional_races_lifecycle_actions(
    pg_payouts, settings, admin_headers, monkeypatch, operation, action, rejection, additional_first
):
    first, second, wait_locked = pg_payouts
    payout, users, old = await make_payout(first, "sent", ("payment_received",))
    path = f"/api/admin/payouts/{payout.id}"

    def lifecycle(client):
        if operation == "delete":
            return client.delete(path, params={"expected_status": "sent"})
        return client.post(f"{path}/{operation}")

    def additional(client):
        return client.post(f"{path}/send-additional", json={"user_ids": [users[1].id]})

    async with api_client(settings, first, admin_headers) as left, api_client(settings, second, admin_headers) as right:
        if additional_first:
            first_op, second_op = additional(left), lifecycle(right)
        else:
            first_op, second_op = lifecycle(left), additional(right)
        async with pause_transaction(
            monkeypatch, "send_additional_payout" if additional_first else action, first_op
        ) as (winner, release, tasks):
            contender = tasks.create_task(second_op)
            await wait_locked()
            release.set()
        assert winner.result().status_code in {200, 204}
        response = contender.result()
        if additional_first:
            assert response.status_code == {"close": 400, "cancel": 200, "delete": 409}[operation]
        else:
            assert response.status_code == (404 if operation == "delete" else 409)
            assert response.json()["detail"] == rejection
    async with second() as session:
        rows = await get_payout_recipients(session, payout.id)
        expected_ids = [users[0].id, users[1].id] if additional_first else [users[0].id]
        assert [row.user_id for row in rows] == expected_ids
        assert rows[0].id == old[0].id
        if additional_first and operation == "cancel":
            assert await claim_pending_recipients(session, limit=20) == []


@pytest.mark.parametrize("additional_first", [False, True])
async def test_additional_races_mark_paid(pg_payouts, settings, admin_headers, monkeypatch, additional_first):
    first, second, wait_locked = pg_payouts
    payout, users, [recipient] = await make_payout(first, "sent", ("payment_received",))
    path = f"/api/admin/payouts/{payout.id}"

    def additional(client):
        return client.post(f"{path}/send-additional", json={"user_ids": [users[0].id, users[1].id]})

    def pay(client):
        return client.post(f"{path}/recipients/{recipient.id}/mark-paid", json={"expected_snapshot_version": 3})

    async with api_client(settings, first, admin_headers) as left, api_client(settings, second, admin_headers) as right:
        if additional_first:
            first_op, second_op = additional(left), pay(right)
        else:
            first_op, second_op = pay(left), additional(right)
        async with pause_transaction(
            monkeypatch, "send_additional_payout" if additional_first else "recipient_marked_paid", first_op
        ) as (winner, release, tasks):
            contender = tasks.create_task(second_op)
            await wait_locked()
            release.set()
        assert winner.result().status_code == contender.result().status_code == 200
    async with second() as session:
        paid, pending = await get_payout_recipients(session, payout.id)
        assert paid.status == "paid"
        assert paid.paid_at is not None
        assert paid.paid_by_admin_id == 123
        assert paid.payment_profile_snapshot == recipient.payment_profile_snapshot
        assert paid.payment_snapshot_version == recipient.payment_snapshot_version
        assert pending.status == "pending"


async def test_claim_and_finalize_respect_an_in_flight_addition(pg_payouts, settings, admin_headers, monkeypatch):
    first, second, wait_locked = pg_payouts
    payout, users, _ = await make_payout(first, "sent", ("payment_received",))

    async def worker_finalize():
        async with second() as session:
            stale = await session.get(Payout, payout.id)
            assert stale.status == "sent"
            result = await finalize_payout_after_worker(session, stale)
            await session.commit()
            return result

    async with api_client(settings, first, admin_headers) as client:
        async with pause_transaction(
            monkeypatch,
            "send_additional_payout",
            client.post(f"/api/admin/payouts/{payout.id}/send-additional", json={"user_ids": [users[1].id]}),
        ) as (winner, release, tasks):
            async with second() as session:
                assert await claim_pending_recipients(session, limit=20) == []
            worker = tasks.create_task(worker_finalize())
            await wait_locked()
            release.set()
        assert winner.result().status_code == 200
        assert worker.result() is None
    async with second() as session:
        [new] = await claim_pending_recipients(session, limit=20)
        assert new.user_id == users[1].id


@pytest.mark.parametrize("additional_first", [False, True])
async def test_ready_delivery_serializes_with_additional(pg_payouts, settings, monkeypatch, additional_first):
    first, second, wait_locked = pg_payouts
    payout, users, _ = await make_payout(first, "sent", ("payment_received",))
    async with first() as session:
        assert await queue_payout_ready(session, payout.id)
        [notice] = await claim_ready_notifications(session)
        await session.commit()

    async def add(sessions):
        async with sessions() as session:
            await send_additional_payout(session, payout.id, actor_telegram_id=123, user_ids=[users[1].id])

    if additional_first:
        bot = FakeTelegram()
        async with pause_transaction(monkeypatch, "send_additional_payout", add(first)) as (_, release, tasks):
            tasks.create_task(deliver_ready_notification(bot, second, notice.id, 123, notice.message, settings))
            await wait_locked()
            release.set()
        assert bot.messages == []
    else:
        started = asyncio.Event()
        release = asyncio.Event()

        class SlowBot(FakeTelegram):
            async def send_message(self, chat_id, message):
                await super().send_message(chat_id, message)
                started.set()
                await release.wait()

        bot = SlowBot()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(deliver_ready_notification(bot, first, notice.id, 123, notice.message, settings))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                services._send_locks.clear()
                tasks.create_task(add(second))
                await wait_locked()
            finally:
                release.set()
        assert bot.messages == [(123, notice.message)]

    async with second() as session:
        old = await session.scalar(select(PayoutReadyNotification).where(PayoutReadyNotification.id == notice.id))
        if additional_first:
            assert old is None
        else:
            assert old.delivered_at is not None


async def test_hide_checks_status_after_acquiring_payout_row_lock(pg_payouts, settings, admin_headers):
    first, second, wait_locked = pg_payouts
    payout, _, _ = await make_payout(first, "sent", ("payment_received",))
    path = f"/api/admin/payouts/{payout.id}"

    async with first() as session, api_client(settings, second, admin_headers) as client:
        changed = await session.get(Payout, payout.id)
        changed.status = "completed"
        await session.flush()
        async with asyncio.TaskGroup() as tasks:
            response = tasks.create_task(client.delete(path, params={"expected_status": "sent"}))
            try:
                await wait_locked()
            finally:
                await session.commit()
        assert response.result().status_code == 409
        assert response.result().json()["detail"] == "payout_status_changed"

    async with second() as session:
        current = await session.get(Payout, payout.id)
        assert current.status == "completed"
        assert current.deleted_at is None
        assert await session.scalar(select(AuditLog.id).where(AuditLog.action == "delete_payout")) is None


@pytest.mark.parametrize("operation", ["add_recipient", "revoke_registration"])
async def test_initial_send_rechecks_after_concurrent_edit(pg_payouts, settings, admin_headers, operation):
    first, second, wait_locked = pg_payouts
    payout, users, old = await make_payout(first, "draft", ("pending",))
    path = f"/api/admin/payouts/{payout.id}"
    a, b, c = [user.id for user in users[:3]]
    selection = {"user_ids": [b]}
    async with api_client(settings, second, admin_headers) as client:
        preview = await client.post(path + "/send-preview", json=selection)
        assert preview.status_code == 200
        assert [row["user_id"] for row in preview.json()["recipients"]] == [a, b]
        confirmed = selection | {"confirmed_user_ids": [a, b]}
        async with asyncio.TaskGroup() as tasks, first() as editor:
            if operation == "add_recipient":
                await add_recipients(editor, await editor.get(Payout, payout.id), [c])
                conflict = "payout_recipient_set_changed"
            else:
                (await editor.get(User, a)).registration_completed_at = None
                await editor.flush()
                conflict = "payout_recipients_unregistered"
            launch = tasks.create_task(client.post(path + "/send-selected", json=confirmed))
            await wait_locked()
            await editor.commit()
        assert launch.result().status_code == 409
        detail = launch.result().json()["detail"]
        assert detail["code"] == conflict
        expected = [a, b, c] if operation == "add_recipient" else [a, b]
        assert [row["user_id"] for row in detail["preview"]["recipients"]] == expected

        async with second() as session:
            assert not await claim_pending_recipients(session, limit=20)
            rows = await get_payout_recipients(session, payout.id)
            assert [row.user_id for row in rows] == ([a, c] if operation == "add_recipient" else [a])
            assert rows[0].id == old[0].id and rows[0].status == "pending"
            if operation == "revoke_registration":
                (await session.get(User, a)).registration_completed_at = users[0].registration_completed_at
                await session.commit()

        confirmed["confirmed_user_ids"] = expected
        sent = await client.post(path + "/send-selected", json=confirmed)
        assert sent.status_code == 200
        assert (await client.post(path + "/send-selected", json=confirmed)).status_code == 400
        async with second() as session:
            claimed = await claim_pending_recipients(session, limit=20)
            assert sorted(row.user_id for row in claimed) == expected


@pytest.mark.parametrize("operation", ["close", "cancel", "archive"])
async def test_lifecycle_rechecks_unfinished_count_after_overlapping_payment(
    pg_payouts, settings, admin_headers, monkeypatch, operation
):
    first, second, wait_locked = pg_payouts
    payout, _, [recipient] = await make_payout(first, "sent", ("payment_received",))
    path = f"/api/admin/payouts/{payout.id}"
    async with api_client(settings, first, admin_headers) as left, api_client(settings, second, admin_headers) as right:
        async with pause_transaction(
            monkeypatch, "recipient_marked_paid",
            left.post(f"{path}/recipients/{recipient.id}/mark-paid", json={"expected_snapshot_version": 3}),
        ) as (payment, release, tasks):
            contender = tasks.create_task(right.post(f"{path}/lifecycle/{operation}", json={
                "status": "sent", "period_label": "01.03 – 14.03", "unfinished_recipient_count": 1,
            }))
            await wait_locked()
            release.set()
        assert payment.result().status_code == 200
        response = contender.result()
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "payout_confirmation_changed"
        snapshot = (await right.get(path)).json()
        assert snapshot["payout"]["status"] == "sent"
        assert snapshot["recipients"][0]["status"] == "paid"


@pytest.mark.parametrize(("operation", "status"), [("close", "sent"), ("cancel", "sending"), ("archive", "sent")])
async def test_lifecycle_rejects_admin_revoked_while_waiting_for_payout(
    pg_payouts, settings, admin_headers, dynamic_admin_init_data, operation, status
):
    first, second, wait_locked = pg_payouts
    payout, _, _ = await make_payout(first, status, ("pending",))
    path = f"/api/admin/payouts/{payout.id}"
    async with first() as session:
        await grant_admin(session, actor_telegram_id=123, target_telegram_id=555, owner_ids=settings.admin_ids_set)
        await session.commit()
    dynamic_headers = {"X-Telegram-Init-Data": dynamic_admin_init_data}
    async with (
        api_client(settings, first, admin_headers) as owner,
        api_client(settings, second, dynamic_headers) as admin,
    ):
        async with asyncio.TaskGroup() as tasks, first() as blocker:
            sending_lock = services.payout_send_lock(payout.id, blocker) if status == "sending" else nullcontext()
            async with sending_lock:
                if status == "sending":
                    # Model a sender in another process holding the advisory lock.
                    services._send_locks.clear()
                else:
                    await blocker.scalar(select(Payout).where(Payout.id == payout.id).with_for_update())
                contender = tasks.create_task(admin.post(f"{path}/lifecycle/{operation}", json={
                    "status": status, "period_label": "01.03 – 14.03", "unfinished_recipient_count": 1,
                }))
                await wait_locked()
                async with asyncio.timeout(5):
                    assert (await owner.delete("/api/admin/admin-grants/555")).status_code == 204
        assert contender.result().status_code == 403
        snapshot = (await owner.get(path)).json()
        assert snapshot["payout"]["status"] == status
        assert snapshot["recipients"][0]["status"] == "pending"


async def test_lifecycle_holds_grant_until_commit(
    pg_payouts, settings, admin_headers, dynamic_admin_init_data, monkeypatch
):
    first, second, wait_locked = pg_payouts
    payout, _, _ = await make_payout(first, "sent", ("pending",))
    async with first() as session:
        await grant_admin(session, actor_telegram_id=123, target_telegram_id=555, owner_ids=settings.admin_ids_set)
        await session.commit()
    dynamic_headers = {"X-Telegram-Init-Data": dynamic_admin_init_data}
    async with (
        api_client(settings, first, dynamic_headers) as admin,
        api_client(settings, second, admin_headers) as owner,
    ):
        async with pause_transaction(
            monkeypatch, "complete_payout", admin.post(f"/api/admin/payouts/{payout.id}/lifecycle/close", json={
                "status": "sent", "period_label": "01.03 – 14.03", "unfinished_recipient_count": 1,
            }),
        ) as (closing, release, tasks):
            revocation = tasks.create_task(owner.delete("/api/admin/admin-grants/555"))
            await wait_locked()
            release.set()
        assert closing.result().status_code == 200
        assert revocation.result().status_code == 204


async def test_keyed_first_send_replays_across_routes_and_worker(pg_payouts, settings, admin_headers, monkeypatch):
    first, second, wait_locked = pg_payouts
    payout, users, old = await make_payout(first, "draft", ("pending",))
    a, b, c = [user.id for user in users[:3]]
    path = f"/api/admin/payouts/{payout.id}/send-selected"
    headers = {"Idempotency-Key": "first-send"}
    request = {"user_ids": [b], "confirmed_user_ids": [a, b]}
    canonical_repeat = {"user_ids": [b, b], "confirmed_user_ids": [b, a, a]}
    async with api_client(settings, first, admin_headers) as left, api_client(settings, second, admin_headers) as right:
        assert (await left.post(path + "-v2", json=request)).status_code == 400
        assert (await left.post(path + "-v2", json={"user_ids": [b]}, headers=headers)).status_code == 422
        mismatch = await left.post(path + "-v2", json={**request, "confirmed_user_ids": [b]}, headers=headers)
        assert mismatch.status_code == 409
        assert mismatch.json()["detail"]["code"] == "payout_recipient_set_changed"
        async with pause_transaction(
            monkeypatch, "send_payout", left.post(path + "-v2", json=request, headers=headers)
        ) as (winner, release, tasks):
            competing = tasks.create_task(right.post(path, json=canonical_repeat, headers=headers))
            try:
                await wait_locked()
            finally:
                release.set()
        receipt = {"payout_id": payout.id, "status": "queued", "recipient_count": 2}
        assert winner.result().status_code == competing.result().status_code == 200
        assert winner.result().json() == competing.result().json() == receipt

        async with second() as session:
            claimed = await claim_pending_recipients(session, limit=20)
            await session.commit()
        assert {row.user_id for row in claimed} == {a, b}
        assert next(row.id for row in claimed if row.user_id == a) == old[0].id
        assert (await right.post(path + "-v2", json=canonical_repeat, headers=headers)).json() == receipt

        for changed in [{"user_ids": [c]}, {"confirmed_user_ids": [a, b, c]}]:
            response = await right.post(path + "-v2", json=request | changed, headers=headers)
            assert response.status_code == 409
            assert response.json()["detail"] == "payout_send_key_conflict"
        assert (await right.post(path, json=request)).status_code == 400
        assert (await right.post(path + "-v2", json=request, headers={"Idempotency-Key": "other"})).status_code == 400

        bot = FakeTelegram()
        for row in claimed:
            await process_recipient(bot, first, settings, row.id)
        async with second() as session:
            await finalize_settled_payouts(session)
            await session.commit()
        additional = await right.post(path.removesuffix("/send-selected") + "/send-additional", json={"user_ids": [c]})
        assert additional.status_code == 200
        assert additional.json()["added_user_ids"] == [c]
        assert (await right.post(path + "-v2", json=request, headers=headers)).json() == receipt
        assert sorted(chat_id for chat_id, _ in bot.messages) == sorted(user.telegram_id for user in users[:2])

    async with second() as session:
        assert await session.scalar(select(func.count()).select_from(PayoutSendReceipt)) == 1
        send_count = select(func.count()).select_from(AuditLog).where(AuditLog.action == "send_payout")
        assert await session.scalar(send_count) == 1
        assert [row.user_id for row in await get_payout_recipients(session, payout.id)] == [a, b, c]


async def test_rolled_back_first_send_does_not_spend_key(pg_payouts, settings, admin_headers, monkeypatch):
    first, second, _ = pg_payouts
    payout, users, _ = await make_payout(first, "draft", ())
    a, b = [user.id for user in users[:2]]
    path = f"/api/admin/payouts/{payout.id}/send-selected-v2"
    headers = {"Idempotency-Key": "roll-back"}

    async def fail_commit(session):
        await session.flush()
        assert (await session.get(PayoutSendReceipt, payout.id)).recipient_count == 1
        raise RuntimeError("synthetic commit failure")

    async with api_client(settings, first, admin_headers) as client:
        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "commit", fail_commit)
            with pytest.raises(RuntimeError, match="synthetic commit failure"):
                await client.post(path, json={"user_ids": [a], "confirmed_user_ids": [a]}, headers=headers)
        async with second() as session:
            assert await session.get(PayoutSendReceipt, payout.id) is None
            assert (await session.get(Payout, payout.id)).status == "draft"
            assert not await get_payout_recipients(session, payout.id)
            assert not await claim_pending_recipients(session, limit=20)
        repeat = await client.post(path, json={"user_ids": [b], "confirmed_user_ids": [b]}, headers=headers)
        assert repeat.status_code == 200
        assert repeat.json()["recipient_count"] == 1


async def test_first_send_replay_requires_same_admin_and_live_access(
    pg_payouts, settings, admin_headers, dynamic_admin_init_data
):
    first, second, wait_locked = pg_payouts
    payout, users, _ = await make_payout(first, "draft", ())
    user = users[0].id
    path = f"/api/admin/payouts/{payout.id}/send-selected-v2"
    body = {"user_ids": [user], "confirmed_user_ids": [user]}
    key = {"Idempotency-Key": "same-admin"}
    async with first() as session:
        await grant_admin(session, actor_telegram_id=123, target_telegram_id=555, owner_ids=settings.admin_ids_set)
        await session.commit()

    dynamic_headers = {"X-Telegram-Init-Data": dynamic_admin_init_data}
    async with (
        api_client(settings, first, admin_headers) as owner,
        api_client(settings, second, dynamic_headers) as admin,
    ):
        accepted = await admin.post(path, json=body, headers=key)
        assert accepted.status_code == 200
        assert (await owner.post(path, json=body, headers=key)).status_code == 400
        assert (await admin.post(path, json=body, headers=key)).json() == accepted.json()
        async with asyncio.TaskGroup() as tasks, first() as blocker:
            await blocker.scalar(select(Payout).where(Payout.id == payout.id).with_for_update())
            replay = tasks.create_task(admin.post(path, json=body, headers=key))
            try:
                await wait_locked()
                async with asyncio.timeout(5):
                    assert (await owner.delete("/api/admin/admin-grants/555")).status_code == 204
            finally:
                await blocker.commit()
        assert replay.result().status_code == 403
        assert (await admin.post(path, json=body, headers=key)).status_code == 403
        async with first() as session:
            await grant_admin(session, actor_telegram_id=123, target_telegram_id=555, owner_ids=settings.admin_ids_set)
            (await session.get(Payout, payout.id)).deleted_at = datetime.now(UTC)
            await session.commit()
        assert (await admin.post(path, json=body, headers=key)).status_code == 404


async def test_keyed_first_send_checks_notice_only_before_queue(pg_payouts, settings, admin_headers, monkeypatch):
    first, second, _ = pg_payouts
    payout, users, old = await make_payout(first, "draft", ("pending",))
    saved, selected = users[:2]
    base = services.render_message_template(payout)
    available = 4096 - len(base + "\n\nПлатёжные данные:\n")
    fits = "я" * available
    too_long = fits + "я"
    payload = {"user_ids": [selected.id], "confirmed_user_ids": [saved.id, selected.id]}
    path = f"/api/admin/payouts/{payout.id}/send-selected-v2"
    headers = {"Idempotency-Key": "notice-length"}

    preflight = services._validate_payout_notices
    checked = []

    async def record_preflight(session, current_payout, user_ids):
        checked.append(sorted(user_ids))
        await preflight(session, current_payout, user_ids)

    monkeypatch.setattr(services, "_validate_payout_notices", record_preflight)
    async with first() as session:
        for user in (saved, selected):
            await services.upsert_payment_profile(session, user, too_long)
        await session.commit()

    async with api_client(settings, second, admin_headers) as client:
        response = await client.post(path, headers=headers, json=payload)
        assert response.status_code == 400
        assert response.json() == {
            "detail": "Итоговое уведомление превышает 4096 символов. Проблемных получателей — 2."
        }
        async with first() as session:
            assert (await session.get(Payout, payout.id)).status == "draft"
            assert await session.get(PayoutSendReceipt, payout.id) is None
            assert [row.id for row in await get_payout_recipients(session, payout.id)] == [old[0].id]
            for user in (saved, selected):
                await services.upsert_payment_profile(session, user, fits)
            await session.commit()

        accepted = await client.post(path, headers=headers, json=payload)
        assert accepted.status_code == 200
        assert accepted.json() == {"payout_id": payout.id, "status": "queued", "recipient_count": 2}
        async with first() as session:
            await services.upsert_payment_profile(session, selected, too_long)
            await session.commit()

        replay = await client.post(path, headers=headers, json=payload)
        assert replay.status_code == 200
        assert replay.json() == accepted.json()
        assert checked == [sorted(payload["confirmed_user_ids"])] * 2

    async with first() as session:
        assert (await session.get(Payout, payout.id)).status == "sending"
        assert sorted(row.user_id for row in await get_payout_recipients(session, payout.id)) == sorted(
            payload["confirmed_user_ids"]
        )
        send_count = select(func.count()).select_from(AuditLog).where(AuditLog.action == "send_payout")
        assert await session.scalar(send_count) == 1


@pytest.mark.parametrize("contender", ["payment", "archive"])
async def test_archive_serializes_with_payment_and_retry(
    pg_payouts, settings, admin_headers, monkeypatch, contender,
):
    first, second, wait_locked = pg_payouts
    payout, _, [recipient] = await make_payout(first, "sent", ("payment_received",))
    path = f"/api/admin/payouts/{payout.id}"
    body = {"status": "sent", "period_label": "01.03 – 14.03", "unfinished_recipient_count": 1}
    async with api_client(settings, first, admin_headers) as left, api_client(settings, second, admin_headers) as right:
        async with pause_transaction(
            monkeypatch, "archive_payout", left.post(f"{path}/lifecycle/archive", json=body),
        ) as (archive, release, tasks):
            competing = tasks.create_task(
                right.post(f"{path}/recipients/{recipient.id}/mark-paid", json={"expected_snapshot_version": 3})
                if contender == "payment" else right.post(f"{path}/lifecycle/archive", json=body)
            )
            await wait_locked()
            release.set()
        assert archive.result().status_code == 200
        result = competing.result()
        if contender == "payment":
            assert result.status_code == 409, result.text
            assert result.json()["detail"] == "payout_closed"
        else:
            assert result.status_code == 200, result.text
            assert result.json() == archive.result().json()
        snapshot = (await right.get(path)).json()
        assert snapshot["payout"]["status"] == "completed"
        assert snapshot["payout"]["archived_at"]
        assert snapshot["recipients"][0]["status"] == "payment_received"
        async with second() as session:
            count = await session.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.action == "archive_payout", AuditLog.entity_id == str(payout.id),
            ))
        assert count == 1


async def test_archive_rolls_back_status_timestamp_and_audit(
    pg_payouts, settings, admin_headers, monkeypatch,
):
    first, second, _ = pg_payouts
    payout, _, _ = await make_payout(first, "sent", ("payment_received",))
    path = f"/api/admin/payouts/{payout.id}"
    body = {"status": "sent", "period_label": "01.03 – 14.03", "unfinished_recipient_count": 1}
    log_audit = services.log_audit

    async def fail_after_audit(session, **kwargs):
        await log_audit(session, **kwargs)
        if kwargs["action"] == "archive_payout":
            raise RuntimeError("synthetic transaction failure")

    async with api_client(settings, first, admin_headers) as left, api_client(settings, second, admin_headers) as right:
        with monkeypatch.context() as patch:
            patch.setattr(services, "log_audit", fail_after_audit)
            with pytest.raises(RuntimeError, match="synthetic transaction failure"):
                await left.post(f"{path}/lifecycle/archive", json=body)
        snapshot = (await right.get(path)).json()
        assert snapshot["payout"]["status"] == "sent"
        assert snapshot["payout"]["archived_at"] is None
        async with second() as session:
            assert await session.scalar(select(AuditLog.id).where(AuditLog.action == "archive_payout")) is None
        assert (await left.post(f"{path}/lifecycle/archive", json=body)).status_code == 200


async def test_old_release_cannot_hide_or_reopen_archived_payout(pg_payouts):
    first, _, _ = pg_payouts
    payout, _, _ = await make_payout(first, "completed", ("payment_received",))
    async with first() as session:
        record = await session.get(Payout, payout.id)
        record.archived_at = datetime.now(UTC)
        await session.commit()
    for change in ({"deleted_at": datetime.now(UTC)}, {"status": "sent"}):
        async with first() as session:
            record = await session.get(Payout, payout.id)
            for key, value in change.items():
                setattr(record, key, value)
            with pytest.raises(IntegrityError, match="ck_payouts_archive_final_visible"):
                await session.commit()
            await session.rollback()
