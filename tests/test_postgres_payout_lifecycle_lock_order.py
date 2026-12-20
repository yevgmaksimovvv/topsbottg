import asyncio

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from test_payout_additional import PERIOD, make_payout
from test_postgres_additional_payout import pg_payouts as pg_payouts

import topsbottg.api as api
from topsbottg.access import grant_admin
from topsbottg.db import get_session
from topsbottg.models import AuditLog, Payout, PayoutDeliveryFailure, PayoutRecipient, User
from topsbottg.services import add_recipients, create_payout, save_profile_and_snapshot

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]


async def wait_for_blocker(sessions, waiter, blocker):
    async with sessions() as observer, asyncio.timeout(5):
        while await observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter}) != [blocker]:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("retry_route", ["retry", "retry-delivery"])
async def test_profile_lifecycle_and_retry_share_payout_before_admin_grant_order(
    pg_payouts, settings, dynamic_admin_init_data, monkeypatch, retry_route,
):
    first, second, _ = pg_payouts
    lower, users, (profile_recipient, failed_recipient) = await make_payout(
        first, "partially_failed", ("payment_received", "failed"),
    )
    profile_user_id = users[0].id
    async with first() as session:
        failed = await session.get(PayoutRecipient, failed_recipient.id)
        failed.failure_code = PayoutDeliveryFailure.local_error.value
        upper = await create_payout(session, actor_telegram_id=123, payload={
            **PERIOD, "message_before_period": "Вторая тестовая выплата ", "message_after_period": ".",
        })
        [upper_recipient] = await add_recipients(session, upper, [profile_user_id])
        upper_recipient.status = "payment_received"
        upper_recipient.payment_snapshot_version = 3
        upper.status = "sent"
        await grant_admin(session, actor_telegram_id=123, target_telegram_id=555, owner_ids=settings.admin_ids_set)
        await session.commit()
    assert lower.id < upper.id

    async def backend_pid(session):
        return await session.scalar(text("SELECT pg_backend_pid()"))

    loop = asyncio.get_running_loop()
    profile_pid, lifecycle_pid, retry_pid = (loop.create_future() for _ in range(3))
    allow_lifecycle_grant = asyncio.Event()
    require_admin = api._require_admin

    async def pause_lifecycle_before_grant(init_data, settings, session, *, lock_grant=False):
        if lock_grant and session.info.get("lifecycle_integration_test"):
            lifecycle_pid.set_result(await backend_pid(session))
            await allow_lifecycle_grant.wait()
        return await require_admin(init_data, settings, session, lock_grant=lock_grant)

    monkeypatch.setattr(api, "_require_admin", pause_lifecycle_before_grant)

    async def lifecycle_sessions():
        async with first() as session:
            session.info["lifecycle_integration_test"] = True
            yield session

    async def retry_sessions():
        async with second() as session:
            retry_pid.set_result(await backend_pid(session))
            yield session

    async def update_profile():
        async with first() as session:
            profile_pid.set_result(await backend_pid(session))
            user = await session.get(User, profile_user_id)
            await save_profile_and_snapshot(
                session, user=user, payload="Новый синтетический профиль", active_recipient=None,
            )
            await session.commit()

    headers = {"X-Telegram-Init-Data": dynamic_admin_init_data}
    def client(sessions, request_session):
        app = api.create_app(settings, sessions)
        app.dependency_overrides[get_session] = request_session
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers)

    async with (
        client(first, lifecycle_sessions) as lifecycle,
        client(second, retry_sessions) as retry,
        asyncio.timeout(15), asyncio.TaskGroup() as tasks,
    ):
        close = tasks.create_task(lifecycle.post(f"/api/admin/payouts/{upper.id}/lifecycle/close", json={
            "status": "sent", "period_label": "01.03 – 14.03", "unfinished_recipient_count": 1,
        }))
        try:
            upper_holder = await lifecycle_pid
            profile = tasks.create_task(update_profile())
            lower_holder = await profile_pid
            await wait_for_blocker(first, lower_holder, upper_holder)
            route = f"/api/admin/payouts/{lower.id}/recipients/{failed_recipient.id}/{retry_route}"
            body = {"expected_retry_count": 0} if retry_route == "retry-delivery" else None
            retry_request = tasks.create_task(retry.post(route, json=body))
            await wait_for_blocker(first, await retry_pid, lower_holder)
        finally:
            allow_lifecycle_grant.set()
        closed = await close
        retried = await retry_request
        await profile
        assert closed.status_code == retried.status_code == 200
        assert closed.json()["status"] == "completed"
        assert retried.json()["status"] == "pending"

    async with first() as session:
        assert (await session.get(Payout, lower.id)).status == "sending"
        assert (await session.get(Payout, upper.id)).status == "completed"
        lower_snapshot = await session.get(PayoutRecipient, profile_recipient.id)
        upper_snapshot = await session.get(PayoutRecipient, upper_recipient.id)
        failed = await session.get(PayoutRecipient, failed_recipient.id)
        assert lower_snapshot.status == upper_snapshot.status == "payment_received"
        assert lower_snapshot.payment_snapshot_version == 4
        assert upper_snapshot.payment_snapshot_version == 3
        assert failed.delivery_retry_count == 1
        actions = await session.scalars(select(AuditLog.action).where(
            AuditLog.actor_telegram_id == 555,
            AuditLog.action.in_(["complete_payout", "retry_failed_recipient"]),
        ))
        assert sorted(actions) == ["complete_payout", "retry_failed_recipient"]
