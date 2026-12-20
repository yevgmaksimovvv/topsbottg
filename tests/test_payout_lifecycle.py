import pytest
from sqlalchemy import select
from test_payout_additional import NOW, make_payout

from topsbottg.models import AdminGrant, AuditLog

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("status", "operation", "expected_code", "result"),
    [
        ("draft", "close", 400, "draft"),
        ("draft", "cancel", 200, "cancelled"),
        ("sending", "close", 400, "sending"),
        ("sending", "cancel", 200, "cancelled"),
        ("sent", "close", 200, "completed"),
        ("sent", "cancel", 200, "cancelled"),
        ("partially_failed", "close", 200, "completed"),
        ("partially_failed", "cancel", 200, "cancelled"),
        ("completed", "close", 200, "completed"),
        ("completed", "cancel", 400, "completed"),
        ("cancelled", "cancel", 200, "cancelled"),
        ("cancelled", "close", 400, "cancelled"),
    ],
)
async def test_confirmed_payout_lifecycle_matrix(
    client, session_factory, admin_init_data, status, operation, expected_code, result
):
    payout, _, old = await make_payout(session_factory, status)
    headers = {"X-Telegram-Init-Data": admin_init_data}
    path = f"/api/admin/payouts/{payout.id}"
    before = (await client.get(path, headers=headers)).json()
    confirmation = {"status": status, "period_label": before["payout"]["period_label"], "unfinished_recipient_count": 2}
    response = await client.post(f"{path}/lifecycle/{operation}", headers=headers, json=confirmation)
    assert response.status_code == expected_code, response.text
    if response.is_success:
        assert response.json()["status"] == result
    after = (await client.get(path, headers=headers)).json()
    assert after["payout"]["status"] == result
    assert after["recipients"] == before["recipients"]
    assert [row["id"] for row in after["recipients"]] == [row.id for row in old]
    history = (await client.get("/api/admin/payouts", headers=headers)).json()
    assert [(row["id"], row["status"], row["paid_recipient_count"]) for row in history] == [(payout.id, result, 1)]


@pytest.mark.parametrize("operation", ["close", "cancel"])
async def test_lifecycle_rejects_stale_confirmation_and_keeps_admin_permissions(
    client, session_factory, dynamic_admin_init_data, non_admin_init_data, operation
):
    payout, _, _ = await make_payout(session_factory, "sent")
    async with session_factory() as session:
        session.add(AdminGrant(telegram_id=555, granted_by_telegram_id=123, granted_at=NOW))
        await session.commit()
    path = f"/api/admin/payouts/{payout.id}/lifecycle/{operation}"
    headers = {"X-Telegram-Init-Data": dynamic_admin_init_data}
    confirmation = {"status": "sent", "period_label": "01.03 – 14.03", "unfinished_recipient_count": 2}
    assert (await client.post(path, json=confirmation)).status_code == 401
    assert (await client.post(path, json=confirmation, headers={
        "X-Telegram-Init-Data": non_admin_init_data,
    })).status_code == 403
    assert (await client.post(path, headers=headers)).status_code == 422
    for changes, detail in [
        ({"status": "partially_failed"}, "payout_status_changed"),
        ({"period_label": "02.03 – 14.03"}, "payout_confirmation_changed"),
        ({"unfinished_recipient_count": 3}, "payout_confirmation_changed"),
    ]:
        response = await client.post(path, headers=headers, json={**confirmation, **changes})
        assert response.status_code == 409
        assert response.json()["detail"] == detail
    action = "complete_payout" if operation == "close" else "cancel_payout"
    async with session_factory() as session:
        assert await session.scalar(select(AuditLog.id).where(AuditLog.action == action)) is None
    assert (await client.post(path, headers=headers, json=confirmation)).status_code == 200
    assert (await client.post(path, headers=headers, json=confirmation)).status_code == 409
    async with session_factory() as session:
        assert len((await session.scalars(select(AuditLog.id).where(AuditLog.action == action))).all()) == 1


@pytest.mark.parametrize(
    ("status", "code", "result"),
    [
        ("draft", 409, "draft"),
        ("sending", 409, "sending"),
        ("sent", 200, "completed"),
        ("partially_failed", 200, "completed"),
        ("completed", 200, "completed"),
        ("cancelled", 200, "cancelled"),
    ],
)
async def test_archive_payout_preserves_payments_and_history(
    client, session_factory, admin_init_data, status, code, result,
):
    payout, _, _ = await make_payout(session_factory, status)
    headers = {"X-Telegram-Init-Data": admin_init_data}
    path = f"/api/admin/payouts/{payout.id}"
    before = (await client.get(path, headers=headers)).json()
    confirmation = {"status": status, "period_label": before["payout"]["period_label"], "unfinished_recipient_count": 2}
    response = await client.post(f"{path}/lifecycle/archive", headers=headers, json=confirmation)
    assert response.status_code == code, response.text
    after = (await client.get(path, headers=headers)).json()
    assert after["payout"]["status"] == result
    assert after["recipients"] == before["recipients"]
    assert bool(after["payout"]["archived_at"]) == (code == 200)
    history = (await client.get("/api/admin/payouts?limit=1", headers=headers)).json()
    assert history == [after["payout"]]
    assert (await client.get(f"{path}/summary", headers=headers)).json() == after["payout"]
    if code == 200:
        assert response.json() == after["payout"]
        replay = await client.post(f"{path}/lifecycle/archive", headers=headers, json=confirmation)
        assert replay.status_code == 200
        assert replay.json() == response.json()
        attempt = await client.delete(f"{path}?expected_status={result}", headers=headers)
        assert attempt.status_code == 409 and attempt.json()["detail"] == "payout_archived"
    async with session_factory() as session:
        actions = await session.scalars(select(AuditLog.id).where(AuditLog.action == "archive_payout"))
        assert len(actions.all()) == int(code == 200)


async def test_single_card_refresh_requires_access_and_falls_back_on_state_change(
    client, session_factory, admin_init_data, non_admin_init_data,
):
    payout, _, rows = await make_payout(session_factory, "sent")
    path = f"/api/admin/payouts/{payout.id}"
    headers = {"X-Telegram-Init-Data": admin_init_data}
    params = {"include_replies": "false", "check_recipient_id": rows[1].id, "check_status": "sent"}
    denied = await client.get(path, params=params, headers={"X-Telegram-Init-Data": non_admin_init_data})
    assert denied.status_code == 403
    result = await client.get(path, params=params, headers=headers)
    assert result.json() == {
        "payout_id": payout.id, "status": "sent", "checked_recipient": {
            "id": rows[1].id, "payment_profile_snapshot": rows[1].payment_profile_snapshot,
            "payment_snapshot_version": 3,
        },
    }
    for change in ({"check_recipient_id": rows[0].id}, {"check_status": "partially_failed"},
                   {"check_recipient_id": 100000}, {"include_replies": "true"}):
        response = await client.get(path, params=params | change, headers=headers)
        assert [row["id"] for row in response.json()["recipients"]] == [row.id for row in rows]
