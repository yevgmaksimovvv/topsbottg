"""Конфликты изменения реквизитов при работе с PostgreSQL."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import topsbottg.api as api_module
from topsbottg.api import create_app
from topsbottg.models import AuditLog, Base, Payout, PayoutRecipient, PayoutStatus, RecipientStatus
from topsbottg.services import add_recipients, create_payout, get_or_create_user


@pytest.fixture
async def postgres_api_client(settings):
    database_url = os.getenv("POSTGRES_TEST_URL")
    if not database_url:
        pytest.skip("POSTGRES_TEST_URL is required for real PostgreSQL API tests")

    schema = f"ci_api_{uuid4().hex}"
    admin_engine = create_async_engine(database_url)
    tenant_engine = None
    try:
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        tenant_engine = create_async_engine(
            database_url,
            connect_args={"server_settings": {"search_path": schema}},
        )
        async with tenant_engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(tenant_engine, expire_on_commit=False, class_=AsyncSession)
        app = create_app(settings.model_copy(update={"database_url": database_url}), factory)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory
    finally:
        if tenant_engine is not None:
            await tenant_engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin_engine.dispose()


@pytest.mark.postgres
async def test_pg_api_mark_paid_rejects_stale_snapshot_without_mutating_record(
    postgres_api_client, admin_init_data, non_admin_init_data
):
    client, factory = postgres_api_client
    async with factory() as session:
        user = await get_or_create_user(session, 987654, "Postgres User")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload={
                "period_start_day": 1,
                "period_start_month": 11,
                "period_end_day": 7,
                "period_end_month": 11,
                "message_before_period": "Test ",
                "message_after_period": "",
            },
        )
        recipient = (await add_recipients(session, payout, [user.id]))[0]
        recipient.status = RecipientStatus.payment_received.value
        recipient.payment_snapshot_version = 2
        recipient.payment_profile_snapshot = {"raw_payment_details": "new account"}
        await session.commit()
        payout_id, recipient_id = payout.id, recipient.id

    path = f"/api/admin/payouts/{payout_id}/recipients/{recipient_id}/mark-paid"

    forbidden = await client.post(
        path, headers={"X-Telegram-Init-Data": non_admin_init_data},
        json={"expected_snapshot_version": 2},
    )
    assert forbidden.status_code == 403

    stale = await client.post(
        path, headers={"X-Telegram-Init-Data": admin_init_data},
        json={"expected_snapshot_version": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"] == "payment_details_changed"
    async with factory() as session:
        saved = await session.get(PayoutRecipient, recipient_id)
        assert saved is not None
        assert saved.status == RecipientStatus.payment_received.value
        assert saved.payment_snapshot_version == 2
        assert saved.payment_profile_snapshot == {"raw_payment_details": "new account"}
        assert saved.paid_at is None

    accepted = await client.post(
        path, headers={"X-Telegram-Init-Data": admin_init_data},
        json={"expected_snapshot_version": 2},
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == RecipientStatus.paid.value
    async with factory() as session:
        saved = await session.get(PayoutRecipient, recipient_id)
        assert saved is not None
        assert saved.paid_by_admin_id == 123
        assert saved.payment_snapshot_version == 2
        assert saved.payment_profile_snapshot == {"raw_payment_details": "new account"}



@pytest.mark.postgres
async def test_pg_concurrent_payout_retry_queues_only_one_attempt(postgres_api_client, admin_init_data):
    client, factory = postgres_api_client
    async with factory() as session:
        user = await get_or_create_user(session, 987654, "Synthetic recipient")
        payout = await create_payout(
            session, actor_telegram_id=123,
            payload={
                "period_start_day": 1, "period_start_month": 11,
                "period_end_day": 7, "period_end_month": 11, "message_template": None,
            },
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.partially_failed.value
        recipient.status = RecipientStatus.failed.value
        recipient.failure_code = "rate_limited"
        recipient.retry_not_before = datetime.now(UTC) - timedelta(minutes=1)
        await session.commit()

    path = f"/api/admin/payouts/{payout.id}/recipients/{recipient.id}/retry"
    headers = {"X-Telegram-Init-Data": admin_init_data}
    first, second = await asyncio.gather(client.post(path, headers=headers), client.post(path, headers=headers))
    assert sorted([first.status_code, second.status_code]) == [200, 400]

    async with factory() as session:
        saved = await session.get(PayoutRecipient, recipient.id)
        assert saved.status == "pending"
        assert saved.failure_code is None
        assert saved.retry_not_before is None
        assert (await session.get(Payout, payout.id)).status == "sending"
        audit_count = await session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "retry_failed_recipient")
        )
        assert audit_count == 1


@pytest.mark.postgres
@pytest.mark.parametrize("first_commits", [True, False])
async def test_pg_concurrent_create_payout_serializes_same_key(
    postgres_api_client, admin_init_data, monkeypatch, first_commits
):
    client, factory = postgres_api_client
    first_inserted = asyncio.Event()
    release_first = asyncio.Event()
    contender_connected = asyncio.Event()
    payout_ids = []
    pids = []
    original = api_module.create_payout

    async def hold_first_transaction(session, **kwargs):
        pids.append(await session.scalar(text("SELECT pg_backend_pid()")))
        first = len(pids) == 1
        if not first:
            contender_connected.set()
        payout = await original(session, **kwargs)
        payout_ids.append(payout.id)
        if first:
            first_inserted.set()
            await release_first.wait()
            if not first_commits:
                raise RuntimeError("Simulated failure before commit")
        return payout

    monkeypatch.setattr(api_module, "create_payout", hold_first_transaction)
    path = "/api/admin/payouts"
    headers = {"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "synthetic-concurrent"}
    payload = {"period_start_day": 1, "period_start_month": 11, "period_end_day": 7, "period_end_month": 11}

    async with asyncio.timeout(10):
        first = asyncio.create_task(client.post(path, headers=headers, json=payload))
        second = None
        try:
            await first_inserted.wait()
            second = asyncio.create_task(client.post(path, headers=headers, json=payload))
            await contender_connected.wait()
            assert pids[0] != pids[1]
            async with factory() as observer:
                while pids[0] not in await observer.scalar(
                    text("SELECT pg_blocking_pids(:pid)"), {"pid": pids[1]},
                ):
                    await asyncio.sleep(0.01)
            assert len(payout_ids) == 1
        finally:
            release_first.set()
            pending = [first] if second is None else [first, second]
            responses = await asyncio.gather(*pending, return_exceptions=True)

    first_response, second_response = responses
    assert second_response.status_code == 200
    committed_id = second_response.json()["id"]
    if first_commits:
        assert first_response.status_code == 200
        assert first_response.json()["id"] == committed_id == payout_ids[0]
    else:
        assert isinstance(first_response, RuntimeError)
        assert str(first_response) == "Simulated failure before commit"
        assert payout_ids[0] != committed_id

    async with factory() as session:
        assert (await session.scalars(select(Payout.id))).all() == [committed_id]
        audits = (await session.scalars(select(AuditLog.entity_id).where(AuditLog.action == "create_payout"))).all()
        assert audits == [str(committed_id)]
