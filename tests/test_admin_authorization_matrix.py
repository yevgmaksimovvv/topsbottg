"""Regression matrix: every sensitive admin route must enforce Telegram identity.

This also acts as a guard against accidentally introducing an unprotected
admin endpoint: the test compares the declared routes with this inventory.
"""
from __future__ import annotations

import pytest
from fastapi.routing import APIRoute

from topsbottg.access import grant_admin, revoke_admin

ADMIN_ROUTES = [
    ("GET", "/api/admin/me", None),
    ("POST", "/api/admin/events-token", None),
    ("GET", "/api/admin/admin-directory", None),
    ("GET", "/api/admin/admin-grants", None),
    ("DELETE", "/api/admin/admin-grants/10", None),
    ("GET", "/api/admin/admin-candidates", None),
    ("GET", "/api/admin/admin-invitations", None),
    ("POST", "/api/admin/admin-invitations", {"target_telegram_id": 10}),
    ("POST", "/api/admin/admin-invitations/10/cancel", None),
    ("POST", "/api/admin/conversations", {"user_id": 10}),
    ("GET", "/api/admin/conversations", None),
    ("GET", "/api/admin/conversations/summary", None),
    ("GET", "/api/admin/conversations/10/messages", None),
    ("GET", "/api/admin/chat-messages/10/attachment", None),
    ("POST", "/api/admin/chat-messages/10/download-ticket", None),
    ("POST", "/api/admin/conversations/10/messages", {"text": "Привет"}),
    ("POST", "/api/admin/conversations/10/attachments", None),
    ("POST", "/api/admin/conversations/10/read", {"last_read_message_id": 1}),
    ("POST", "/api/admin/message-campaigns/preview", {"user_ids": [], "study_group_ids": []}),
    ("POST", "/api/admin/message-campaigns", {"user_ids": [], "study_group_ids": [], "text": "Привет"}),
    ("GET", "/api/admin/message-campaigns", None),
    ("GET", "/api/admin/message-campaigns/10", None),
    ("POST", "/api/admin/message-campaigns/10/retry-failed", None),
    ("GET", "/api/admin/study-groups", None),
    ("GET", "/api/admin/users", None),
    ("GET", "/api/admin/users/10", None),
    ("GET", "/api/admin/users/10/payment-details", None),
    ("GET", "/api/admin/payouts", None),
    ("POST", "/api/admin/payouts", {
        "period_start_day": 1, "period_start_month": 11,
        "period_end_day": 7, "period_end_month": 11,
    }),
    ("GET", "/api/admin/payouts/10", None),
    ("GET", "/api/admin/payouts/10/summary", None),
    ("DELETE", "/api/admin/payouts/10", None),
    ("DELETE", "/api/admin/payouts/10?expected_status=sent", None),
    ("DELETE", "/api/admin/payouts/10?expected_status=invalid", None),
    ("PATCH", "/api/admin/payouts/10", {"message_before_period": "updated"}),
    ("POST", "/api/admin/payouts/10/recipients", {"user_ids": [10]}),
    ("DELETE", "/api/admin/payouts/10/recipients/20", None),
    ("POST", "/api/admin/payouts/10/send", None),
    ("POST", "/api/admin/payouts/10/send-preview", {"user_ids": [1]}),
    ("POST", "/api/admin/payouts/10/send-selected", {"user_ids": [1], "confirmed_user_ids": [1]}),
    ("POST", "/api/admin/payouts/10/send-selected", {"user_ids": [10]}),
    ("POST", "/api/admin/payouts/10/send-selected-v2", {"user_ids": [1], "confirmed_user_ids": [1]}),
    ("POST", "/api/admin/payouts/10/send-additional", {"user_ids": [10]}),
    ("POST", "/api/admin/payouts/10/close", None),
    ("POST", "/api/admin/payouts/10/cancel", None),
    ("POST", "/api/admin/payouts/10/lifecycle/archive", {
        "status": "sent", "period_label": "01.11 – 07.11", "unfinished_recipient_count": 0,
    }),
    ("POST", "/api/admin/payouts/10/lifecycle/close", {
        "status": "sent", "period_label": "01.11 – 07.11", "unfinished_recipient_count": 0,
    }),
    ("POST", "/api/admin/payouts/10/lifecycle/cancel", {
        "status": "draft", "period_label": "01.11 – 07.11", "unfinished_recipient_count": 0,
    }),
    ("POST", "/api/admin/payouts/10/recipients/20/retry", None),
    ("POST", "/api/admin/payouts/10/recipients/20/retry-delivery", {"expected_retry_count": 0}),
    ("GET", "/api/admin/payouts/10/recipients", None),
    ("POST", "/api/admin/payouts/10/recipients/20/mark-paid", {
        "expected_snapshot_version": 1,
    }),
]


def test_admin_route_inventory_is_complete(app):
    """A new admin endpoint requires an explicit access-control regression."""
    declared = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/admin/")
        for method in route.methods
    }
    covered = {
        (method, _route_template(path))
        for method, path, _body in ADMIN_ROUTES
    }
    # These routes use single-use credentials and have dedicated authorization tests.
    ticket_routes = {("GET", "/api/admin/events"), ("POST", "/api/admin/document-download")}
    assert declared == covered | ticket_routes


def _route_template(path: str) -> str:
    parts = path.split("?", 1)[0].split("/")
    return "/".join("{user_id}" if value == "10" and parts[index - 1] == "users"
                    else "{telegram_id}" if value == "10" and parts[index - 1] == "admin-grants"
                    else "{invitation_id}" if value == "10" and parts[index - 1] == "admin-invitations"
                    else "{conversation_id}" if value == "10" and parts[index - 1] == "conversations"
                    else "{message_id}" if value == "10" and parts[index - 1] == "chat-messages"
                    else "{campaign_id}" if value == "10" and parts[index - 1] == "message-campaigns"
                    else "{payout_id}" if value == "10" and parts[index - 1] == "payouts"
                    else "{recipient_id}" if value == "20" and parts[index - 1] == "recipients"
                    else "{operation}" if parts[index - 1] == "lifecycle" and value != "archive"
                    else value for index, value in enumerate(parts))


@pytest.mark.parametrize(
    "method,path,body",
    ADMIN_ROUTES,
    ids=[f"{method} {path}" for method, path, _ in ADMIN_ROUTES],
)
@pytest.mark.parametrize("authenticated,expected_status", [(False, 401), (True, 403)],
                         ids=["missing-init-data", "non-admin"])
async def test_admin_route_rejects_unauthorized_user(
    client, non_admin_init_data, method, path, body, authenticated, expected_status
):
    headers = {"X-Telegram-Init-Data": non_admin_init_data} if authenticated else {}
    response = await client.request(method, path, headers=headers, json=body)
    assert response.status_code == expected_status, (
        f"{method} {path}: expected {expected_status}, got "
        f"{response.status_code}: {response.text}"
    )


OWNER_ONLY_ROUTES = {
    ("GET", "/api/admin/admin-directory"),
    ("GET", "/api/admin/admin-grants"),
    ("DELETE", "/api/admin/admin-grants/10"),
    ("GET", "/api/admin/admin-candidates"),
    ("GET", "/api/admin/admin-invitations"),
    ("POST", "/api/admin/admin-invitations"),
    ("POST", "/api/admin/admin-invitations/10/cancel"),
}


@pytest.mark.parametrize("method,path,body", ADMIN_ROUTES)
async def test_active_database_admin_can_use_non_owner_routes(
    client, session_factory, settings, dynamic_admin_init_data, method, path, body
):

    async with session_factory() as session:
        await grant_admin(
            session, actor_telegram_id=123, target_telegram_id=555,
            owner_ids=settings.admin_ids_set
        )
        await session.commit()
    init_data = dynamic_admin_init_data
    response = await client.request(
        method, path, headers={"X-Telegram-Init-Data": init_data}, json=body
    )
    if (method, path) in OWNER_ONLY_ROUTES:
        assert response.status_code == 403, (method, path, response.text)
    elif method == "DELETE" and _route_template(path) == "/api/admin/payouts/{payout_id}":
        assert response.status_code == (404 if path.endswith("?expected_status=sent") else 422), response.text
    else:
        assert response.status_code not in (401, 403), (method, path, response.text)


@pytest.mark.parametrize("method,path,body", ADMIN_ROUTES)
async def test_revoked_database_admin_has_no_admin_api_access(
    client, session_factory, settings, dynamic_admin_init_data, method, path, body
):

    async with session_factory() as session:
        await grant_admin(
            session, actor_telegram_id=123, target_telegram_id=555,
            owner_ids=settings.admin_ids_set
        )
        await revoke_admin(
            session, actor_telegram_id=123, target_telegram_id=555,
            owner_ids=settings.admin_ids_set
        )
        await session.commit()
    init_data = dynamic_admin_init_data
    response = await client.request(
        method, path, headers={"X-Telegram-Init-Data": init_data}, json=body
    )
    assert response.status_code == 403, (method, path, response.text)
