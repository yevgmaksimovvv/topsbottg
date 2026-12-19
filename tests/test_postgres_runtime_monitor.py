import os
import runpy
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from topsbottg.models import (
    AdminInvitation,
    Base,
    ChatMessage,
    ChatMessageOutbox,
    Conversation,
    Payout,
    PayoutReadyNotification,
    PayoutRecipient,
    User,
)

MONITOR = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "monitor-runtime.py"))

pytestmark = pytest.mark.postgres


@pytest.fixture
async def monitor_session():
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL is required")
    schema = f"monitor_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as session:
            yield session
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def test_queue_ready_age_uses_the_same_eligibility_as_the_four_workers(monitor_session):
    session = monitor_session
    now = await session.scalar(select(func.now()))
    old = now - timedelta(days=1)
    future = now + timedelta(hours=1)

    async def read_ages():
        return await session.scalar(text(MONITOR["QUEUE_SQL"]))

    def payout(**values):
        return Payout(period_start_day=1, period_start_month=1, period_end_day=30, period_end_month=1,
                      message_template="PRIVATE_MESSAGE", created_by_telegram_id=8181, **values)

    def invitation(ident, **values):
        return AdminInvitation(target_telegram_id=ident, created_by_owner_id=8181, updated_at=old, **values)

    users = [User(telegram_id=9000 + i, full_name="PRIVATE_NAME") for i in range(3)]
    draft, deleted, active = (
        payout(status="draft", updated_at=old),
        payout(status="sending", deleted_at=old, updated_at=old),
        payout(status="sending", updated_at=now),
    )
    conversation = Conversation(user=users[0])
    session.add_all([*users, draft, deleted, active, conversation])
    assert await read_ages() == dict.fromkeys(MONITOR["QUEUES"])
    await session.flush()

    async def chat_outbox(ident, **values):
        message = ChatMessage(conversation_id=conversation.id, direction="outgoing", kind="text",
                              text="PRIVATE_REQUISITES")
        session.add(message)
        await session.flush()
        outbox = ChatMessageOutbox(message_id=message.id, conversation_id=conversation.id,
                                  admin_telegram_id=8181, idempotency_key=str(ident),
                                  payload_fingerprint="e" * 64, updated_at=old, **values)
        session.add(outbox)
        return outbox

    queued = await chat_outbox(1, status="queued", retry_at=future)
    leased = await chat_outbox(2, status="sending", claimed_until=future)
    await chat_outbox(3, status="sending")
    await chat_outbox(4, status="sent")
    recipients = [
        PayoutRecipient(user_id=user.id, payout_id=row.id, status="pending", updated_at=old)
        for user, row in zip(users, (draft, deleted, active), strict=True)
    ]
    retry = PayoutReadyNotification(payout_id=draft.id, telegram_id=8181, message="PRIVATE_MESSAGE",
                                    updated_at=old, next_attempt_at=future, claimed_until=future)
    delivered = PayoutReadyNotification(payout_id=deleted.id, telegram_id=8181, message="PRIVATE_MESSAGE",
                                        updated_at=old, delivered_at=old)
    discarded = PayoutReadyNotification(payout_id=active.id, telegram_id=8181, message="PRIVATE_MESSAGE",
                                        updated_at=old, discarded_at=old)
    expired = invitation(9001, status="pending", delivery_state="queued", expires_at=now)
    unknown = invitation(9002, status="pending", delivery_state="unknown", expires_at=future)
    sending = invitation(9003, status="pending", delivery_state="sending", expires_at=future)
    finished = invitation(9004, status="accepted", delivery_state="queued", expires_at=future)
    session.add_all([*recipients, retry, delivered, discarded, expired, unknown, sending, finished])
    await session.flush()
    assert await read_ages() == {
        "payout_delivery": 0, "chat_delivery": None, "payout_notifications": None, "admin_invitations": None,
    }

    queued.retry_at = now
    queued.updated_at = old
    leased.claimed_until = now
    leased.updated_at = old
    retry.next_attempt_at = now
    retry.updated_at = old
    await session.flush()
    assert (await read_ages())["payout_notifications"] is None
    retry.claimed_until = now
    retry.updated_at = old + timedelta(seconds=1)
    expired.expires_at = future
    expired.updated_at = now
    await session.flush()
    assert await read_ages() == dict.fromkeys(MONITOR["QUEUES"], 0)

    age = now - timedelta(seconds=600)
    active.updated_at = age
    queued.retry_at = age
    queued.updated_at = old
    leased.claimed_until = now - timedelta(seconds=599)
    leased.updated_at = old
    retry.next_attempt_at = old
    retry.claimed_until = age
    retry.updated_at = old
    expired.updated_at = age
    await session.flush()
    assert await read_ages() == dict.fromkeys(MONITOR["QUEUES"], 600)
    assert set(check["status"] for check in MONITOR["queue_checks"](await read_ages()).values()) == {"failed"}
