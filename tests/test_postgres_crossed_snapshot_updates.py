import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from topsbottg import services
from topsbottg.models import (
    AuditLog,
    Base,
    PaymentProfile,
    PayoutReadyNotification,
    PayoutRecipient,
    PayoutStatus,
    RecipientStatus,
    User,
)

pytestmark = pytest.mark.postgres

OLD = {"raw_payment_details": "initial synthetic details"}
CHANGED = ("synthetic details A", "synthetic details B")


@pytest.fixture
async def snapshot_sessions():
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL is not configured")

    schema = f"crossed_snapshots_{uuid4().hex}"
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as connection:
            version = await connection.scalar(text("SHOW server_version_num"))
            assert int(version) // 10000 == 16
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def seed(sessions):
    async with sessions() as session:
        users = [
            await services.get_or_create_user(session, 71001 + index, f"Synthetic user {index}")
            for index in range(3)
        ]
        for user in users:
            await services.upsert_payment_profile(session, user, OLD["raw_payment_details"])
        user_ids = [user.id for user in users]
        payout_rows = []
        for index in range(4):
            payout = await services.create_payout(
                session,
                actor_telegram_id=101,
                payload={
                    "period_start_day": 1,
                    "period_start_month": index + 1,
                    "period_end_day": 7,
                    "period_end_month": index + 1,
                },
            )
            recipients = await services.add_recipients(session, payout, user_ids[:2] if index < 2 else user_ids)
            payout.status = PayoutStatus.completed.value if index == 2 else PayoutStatus.sent.value
            for user_index, recipient in enumerate(recipients):
                if index < 2 and index == user_index:
                    recipient.status = RecipientStatus.sent.value
                else:
                    recipient.status = (
                        RecipientStatus.paid.value if index == 3 else RecipientStatus.payment_received.value
                    )
                    recipient.payment_profile_snapshot = OLD
                    recipient.payment_snapshot_version = 1
            payout_rows.append([recipient.id for recipient in recipients])
        await session.commit()
        return user_ids, payout_rows


async def save(session, user_id, recipient_id, details):
    user = await session.get(User, user_id)
    active = await session.get(PayoutRecipient, recipient_id)
    assert user is not None and active is not None
    return await services.save_profile_and_snapshot(session, user=user, payload=details, active_recipient=active)


async def profile_details(session):
    return list(
        await session.scalars(select(PaymentProfile.raw_payment_details).order_by(PaymentProfile.user_id))
    )


@pytest.mark.asyncio
async def test_crossed_confirmations_lock_all_payouts_before_recipient_rows(snapshot_sessions):
    user_ids, rows = await seed(snapshot_sessions)
    before_payout_lock = asyncio.Barrier(2)

    class CrossedSession(AsyncSession):
        payout_locks = 0

        async def before_lock(self, statement):
            sql = str(statement)
            if "FROM payouts" in sql and "FOR UPDATE" in sql:
                assert "ORDER BY payouts.id" in sql
                self.payout_locks += 1
                if self.payout_locks == 1:
                    await before_payout_lock.wait()

        async def scalar(self, statement, *args, **kwargs):
            await self.before_lock(statement)
            return await super().scalar(statement, *args, **kwargs)

        async def scalars(self, statement, *args, **kwargs):
            await self.before_lock(statement)
            return await super().scalars(statement, *args, **kwargs)

    crossed_sessions = async_sessionmaker(snapshot_sessions.kw["bind"], class_=CrossedSession, expire_on_commit=False)

    async def change(index):
        async with crossed_sessions.begin() as session:
            await save(session, user_ids[index], rows[index][index], CHANGED[index])
            assert session.payout_locks == 1

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        for index in range(2):
            tasks.create_task(change(index))

    async with snapshot_sessions.begin() as session:
        # A repeat with identical details preserves the snapshot version and timestamp.
        recipient = await session.get(PayoutRecipient, rows[0][0])
        updated_at = recipient.payment_snapshot_updated_at
        await save(session, user_ids[0], rows[0][0], CHANGED[0])
        assert recipient.payment_snapshot_updated_at == updated_at

    async with snapshot_sessions() as session:
        assert await profile_details(session) == [*CHANGED, OLD["raw_payment_details"]]
        for payout_index, recipients in enumerate(rows):
            for user_index, recipient_id in enumerate(recipients):
                recipient = await session.get(PayoutRecipient, recipient_id)
                if payout_index < 2:
                    assert recipient.status == RecipientStatus.payment_received.value
                    assert recipient.payment_profile_snapshot == {"raw_payment_details": CHANGED[user_index]}
                    assert recipient.payment_snapshot_version == (1 if payout_index == user_index else 2)
                else:
                    assert recipient.payment_profile_snapshot == OLD
                    assert recipient.payment_snapshot_version == 1
                    assert recipient.payment_snapshot_updated_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_first", [False, True], ids=["save-wins", "payment-wins"])
async def test_crossed_save_and_payment_serialize(snapshot_sessions, payment_first):
    user_ids, rows = await seed(snapshot_sessions)
    active_id, payable_id = rows[0][0], rows[1][0]

    async def pay(session):
        payable = await session.get(PayoutRecipient, payable_id)
        await services.mark_paid(session, payable, actor_telegram_id=102, expected_snapshot_version=1)

    async def update(session):
        await save(session, user_ids[0], active_id, CHANGED[0])

    first_operation, second_operation = (pay, update) if payment_first else (update, pay)

    async with snapshot_sessions.begin() as first:
        await first_operation(first)
        first_pid = await first.scalar(text("SELECT pg_backend_pid()"))

        async def contend():
            try:
                async with snapshot_sessions.begin() as second:
                    await second_operation(second)
            except services.SnapshotVersionConflict:
                return "conflict"
            return "committed"

        # Observe the actual lock wait before allowing the winning transaction to commit.
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks, snapshot_sessions() as observer:
            contender = tasks.create_task(contend())
            while not await observer.scalar(
                text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))"),
                {"pid": first_pid},
            ):
                assert not contender.done()
                await asyncio.sleep(0.02)
            await first.commit()
        assert contender.result() == ("committed" if payment_first else "conflict")

    async with snapshot_sessions() as session:
        active = await session.get(PayoutRecipient, active_id)
        payable = await session.get(PayoutRecipient, payable_id)
        assert active.status == RecipientStatus.payment_received.value
        assert active.payment_profile_snapshot == {"raw_payment_details": CHANGED[0]}
        assert active.payment_snapshot_version == 1
        if payment_first:
            assert payable.status == RecipientStatus.paid.value
            assert payable.paid_by_admin_id == 102
            assert payable.payment_profile_snapshot == OLD
            assert payable.payment_snapshot_version == 1
        else:
            assert payable.status == RecipientStatus.payment_received.value
            assert payable.paid_at is None
            assert payable.paid_by_admin_id is None
            assert payable.payment_profile_snapshot == active.payment_profile_snapshot
            assert payable.payment_snapshot_version == 2
        paid_at = payable.paid_at
        snapshot_at = payable.payment_snapshot_updated_at

    async with snapshot_sessions.begin() as session:
        payable = await session.get(PayoutRecipient, payable_id)
        if payment_first:
            with pytest.raises(ValueError, match="recipient can only be marked paid"):
                await services.mark_paid(session, payable, actor_telegram_id=103, expected_snapshot_version=1)
        else:
            await services.mark_paid(session, payable, actor_telegram_id=103, expected_snapshot_version=2)

    async with snapshot_sessions() as session:
        payable = await session.get(PayoutRecipient, payable_id)
        assert payable.status == RecipientStatus.paid.value
        assert payable.payment_snapshot_version == (1 if payment_first else 2)
        assert payable.payment_profile_snapshot == (OLD if payment_first else {"raw_payment_details": CHANGED[0]})
        assert payable.payment_snapshot_updated_at == snapshot_at
        assert payable.paid_at is not None
        if payment_first:
            assert payable.paid_at == paid_at
        winning_admin = 102 if payment_first else 103
        assert payable.paid_by_admin_id == winning_admin
        assert list(await session.scalars(
            select(AuditLog.actor_telegram_id).where(
                AuditLog.action == "recipient_marked_paid",
                AuditLog.entity_id == str(payable_id),
            )
        )) == [winning_admin]


@pytest.mark.asyncio
async def test_crossed_save_rolls_back_after_snapshot_and_notification_flush(snapshot_sessions, monkeypatch):
    user_ids, rows = await seed(snapshot_sessions)
    original_queue = services.queue_payout_ready

    async def fail_after_notification(session, payout_id):
        assert await original_queue(session, payout_id)
        active = await session.get(PayoutRecipient, rows[0][0])
        other = await session.get(PayoutRecipient, rows[1][0])
        assert active.payment_snapshot_version == 1
        assert other.payment_snapshot_version == 2
        raise RuntimeError("synthetic transaction failure")

    monkeypatch.setattr(services, "queue_payout_ready", fail_after_notification)
    with pytest.raises(RuntimeError, match="synthetic transaction failure"):
        async with snapshot_sessions.begin() as session:
            await save(session, user_ids[0], rows[0][0], CHANGED[0])

    async with snapshot_sessions() as session:
        assert await profile_details(session) == [OLD["raw_payment_details"]] * 3
        assert not list(await session.scalars(select(PayoutReadyNotification)))
        active = await session.get(PayoutRecipient, rows[0][0])
        other = await session.get(PayoutRecipient, rows[1][0])
        assert active.status == RecipientStatus.sent.value
        assert active.payment_profile_snapshot is None
        assert active.payment_snapshot_version == 0
        assert active.replied_at is None
        assert other.payment_profile_snapshot == OLD
        assert other.payment_snapshot_version == 1
        assert other.payment_snapshot_updated_at is None
