"""Конфликты изменения реквизитов при работе с PostgreSQL."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import topsbottg.payout_api as payout_api
from topsbottg.access import grant_admin, revoke_admin
from topsbottg.api import create_app
from topsbottg.models import AuditLog, Base, Payout, PayoutRecipient, PayoutStatus, RecipientStatus
from topsbottg.services import add_recipients, create_payout, get_or_create_user, payout_send_lock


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



async def payout_retry_fixture(factory):
    async with factory() as session:
        users = [await get_or_create_user(session, 987654 + i, f"Synthetic recipient {i}") for i in range(3)]
        payout = await create_payout(
            session, actor_telegram_id=123,
            payload={
                "period_start_day": 1, "period_start_month": 11,
                "period_end_day": 7, "period_end_month": 11, "message_template": None,
            },
        )
        target, unknown, waiting = await add_recipients(session, payout, [user.id for user in users])
        payout.status = PayoutStatus.partially_failed.value
        for recipient in (target, unknown, waiting):
            recipient.status = RecipientStatus.failed.value
        target.failure_code = "rate_limited"
        target.retry_not_before = datetime.now(UTC) - timedelta(minutes=1)
        unknown.failure_code = "outcome_unknown"
        waiting.failure_code = "rate_limited"
        waiting.retry_not_before = datetime.now(UTC) + timedelta(minutes=5)
        await grant_admin(session, actor_telegram_id=123, target_telegram_id=555, owner_ids={123})
        await session.commit()
        return payout.id, target.id, unknown.id, waiting.id


@pytest.mark.postgres
async def test_pg_concurrent_payout_retry_queues_only_one_attempt(
    postgres_api_client, admin_init_data, dynamic_admin_init_data,
):
    client, factory = postgres_api_client
    payout_id, target_id, unknown_id, waiting_id = await payout_retry_fixture(factory)
    owner = {"X-Telegram-Init-Data": admin_init_data}
    admin = {"X-Telegram-Init-Data": dynamic_admin_init_data}
    base = f"/api/admin/payouts/{payout_id}/recipients"
    path = f"{base}/{target_id}/retry-delivery"
    payload = {"expected_retry_count": 0}
    assert (await client.post(path, headers=owner)).status_code == 422
    assert (await client.post(f"{base}/{unknown_id}/retry-delivery", headers=owner, json=payload)).status_code == 409
    assert (await client.post(f"{base}/{waiting_id}/retry-delivery", headers=owner, json=payload)).status_code == 409
    foreign_path = f"/api/admin/payouts/{payout_id + 1}/recipients/{target_id}/retry-delivery"
    assert (await client.post(foreign_path, headers=owner, json=payload)).status_code == 404

    first, second = await asyncio.gather(
        client.post(path, headers=owner, json=payload),
        client.post(path, headers=admin, json=payload),
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    accepted = first if first.status_code == 200 else second
    assert accepted.json()["delivery_retry_count"] == 1

    async with factory() as session:
        saved = await session.get(PayoutRecipient, target_id)
        assert saved.status == "pending"
        assert saved.failure_code is None
        assert saved.retry_not_before is None
        assert saved.delivery_retry_count == 1
        payout = await session.get(Payout, payout_id)
        assert payout.status == "sending"
        for recipient_id, failure in ((unknown_id, "outcome_unknown"), (waiting_id, "rate_limited")):
            unaffected = await session.get(PayoutRecipient, recipient_id)
            assert unaffected.status == "failed"
            assert unaffected.failure_code == failure
            assert unaffected.delivery_retry_count == 0
        # The worker may settle the first repeat before a stale second confirmation reaches the server.
        payout.status = "partially_failed"
        saved.status = "failed"
        saved.failure_code = "local_error"
        await session.commit()

    assert (await client.post(path, headers=admin, json=payload)).status_code == 409
    async with factory() as session:
        payout = await session.get(Payout, payout_id)
        payout.status = "completed"
        await session.commit()
    assert (await client.post(path, headers=admin, json={"expected_retry_count": 1})).status_code == 400
    async with factory() as session:
        saved = await session.get(PayoutRecipient, target_id)
        assert saved.status == "failed"
        assert saved.delivery_retry_count == 1
        audit_count = await session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "retry_failed_recipient")
        )
        assert audit_count == 1


@pytest.mark.postgres
async def test_pg_payout_retry_rechecks_grant_after_waiting_for_payout_lock(
    postgres_api_client, dynamic_admin_init_data, monkeypatch,
):
    client, factory = postgres_api_client
    payout_id, target_id, _, _ = await payout_retry_fixture(factory)
    waiting_for_lock = asyncio.Event()

    @asynccontextmanager
    async def observe_retry_lock(payout_id, session):
        waiting_for_lock.set()
        async with payout_send_lock(payout_id, session):
            yield

    monkeypatch.setattr(payout_api, "payout_send_lock", observe_retry_lock)
    path = f"/api/admin/payouts/{payout_id}/recipients/{target_id}/retry-delivery"
    async with factory() as blocker, payout_send_lock(payout_id, blocker):
        request = asyncio.create_task(client.post(
            path,
            headers={"X-Telegram-Init-Data": dynamic_admin_init_data},
            json={"expected_retry_count": 0},
        ))
        await asyncio.wait_for(waiting_for_lock.wait(), timeout=5)
        async with factory() as revoker:
            assert await revoke_admin(revoker, actor_telegram_id=123, target_telegram_id=555, owner_ids={123})
            await revoker.commit()

    assert (await asyncio.wait_for(request, timeout=5)).status_code == 403
    async with factory() as session:
        saved = await session.get(PayoutRecipient, target_id)
        assert saved.status == "failed"
        assert saved.delivery_retry_count == 0


@pytest.mark.postgres
@pytest.mark.parametrize("route", ["retry", "retry-delivery"])
async def test_pg_payout_retry_rechecks_grant_after_waiting_for_payout_row(
    postgres_api_client, dynamic_admin_init_data, monkeypatch, route,
):
    client, factory = postgres_api_client
    payout_id, target_id, _, _ = await payout_retry_fixture(factory)
    retry_pid = asyncio.get_running_loop().create_future()

    @asynccontextmanager
    async def observe_retry_lock(payout_id, session):
        async with payout_send_lock(payout_id, session):
            retry_pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            yield

    monkeypatch.setattr(payout_api, "payout_send_lock", observe_retry_lock)
    path = f"/api/admin/payouts/{payout_id}/recipients/{target_id}/{route}"
    payload = {"expected_retry_count": 0} if route == "retry-delivery" else None
    async with asyncio.timeout(10):
        async with factory() as blocker:
            await blocker.scalar(select(Payout.id).where(Payout.id == payout_id).with_for_update())
            blocker_pid = await blocker.scalar(text("SELECT pg_backend_pid()"))
            request = asyncio.create_task(client.post(
                path, headers={"X-Telegram-Init-Data": dynamic_admin_init_data}, json=payload,
            ))
            try:
                pid = await retry_pid
                async with factory() as revoker:
                    while blocker_pid not in await revoker.scalar(
                        text("SELECT pg_blocking_pids(:pid)"), {"pid": pid},
                    ):
                        await asyncio.sleep(0.01)
                    # Retry must still be waiting without holding the grant.
                    await revoker.execute(text("SET LOCAL lock_timeout = '1s'"))
                    assert await revoke_admin(revoker, actor_telegram_id=123, target_telegram_id=555, owner_ids={123})
                    await revoker.commit()
            finally:
                await blocker.commit()
                response = await request

    assert response.status_code == 403
    async with factory() as session:
        saved = await session.get(PayoutRecipient, target_id)
        assert saved.status == "failed"
        assert saved.delivery_retry_count == 0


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
    original = payout_api.create_payout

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

    monkeypatch.setattr(payout_api, "create_payout", hold_first_transaction)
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
