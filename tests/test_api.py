from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote, urlencode

import pytest
from httpx import ASGITransport, AsyncClient, ReadError
from sqlalchemy import func, select

import topsbottg.api as api_module
import topsbottg.security as security_module
from topsbottg.access import grant_admin, revoke_admin
from topsbottg.constants import MAX_PAYOUT_MESSAGE_LENGTH
from topsbottg.logging_utils import log_event
from topsbottg.models import AuditLog, Payout, PayoutRecipient, PayoutStatus, RecipientStatus, User
from topsbottg.services import add_recipients, create_payout, get_or_create_user, upsert_payment_profile


class _FakeTelegramResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def __enter__(self) -> _FakeTelegramResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> Literal[False]:
        return False

    def read(self) -> bytes:
        return self._body


def _events(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for record in caplog.records:
        try:
            events.append(json.loads(record.getMessage()))
        except json.JSONDecodeError:
            continue
    return events


def _payout_payload(
    *,
    start_day: int = 1,
    start_month: int = 2,
    end_day: int = 28,
    end_month: int = 2,
    message_template: str | None = None,
) -> dict[str, object]:
    return {
        "period_start_day": start_day,
        "period_start_month": start_month,
        "period_end_day": end_day,
        "period_end_month": end_month,
        "message_template": message_template,
    }


def _make_init_data(bot_token: str, user_id: int, auth_date: int) -> str:
    payload = {
        "auth_date": str(auth_date),
        "query_id": "AAE",
        "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(payload.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    payload["hash"] = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(payload, quote_via=quote)


def test_log_event_writes_valid_json_and_scrubs_forbidden_keys(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO)

    log_event(
        logging.getLogger("topsbottg.tests"),
        "INFO",
        "sample_event",
        "Проверка",
        token="secret",
        payment_details="1111 1111 1111 1111",
        custom_object=object(),
        nested={"hash": "nope", "ok": 1},
        present=None,
    )

    payload = json.loads(caplog.records[0].getMessage())
    assert payload["event"] == "sample_event"
    assert payload["message"] == "Проверка"
    assert payload["level"] == "INFO"
    assert "token" not in payload
    assert "payment_details" not in payload
    assert payload["nested"] == {"ok": 1}
    assert isinstance(payload["custom_object"], str)


@pytest.mark.asyncio
async def test_check_telegram_ready_returns_true_for_success_response(monkeypatch: pytest.MonkeyPatch):
    def _urlopen(url, timeout):  # noqa: ANN001
        assert url == "https://api.telegram.org/bottest-token/getMe"
        assert timeout == 3.0
        return _FakeTelegramResponse(200, b'{"ok": true, "result": {"id": 1}}')

    monkeypatch.setattr(api_module.urllib.request, "urlopen", _urlopen)

    assert await api_module.check_telegram_ready("test-token") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (503, b'{"ok": true, "result": {"id": 1}}', False),
        (200, b"not-json", False),
        (200, b'{"ok": false, "result": {"id": 1}}', False),
    ],
)
async def test_check_telegram_ready_returns_false_for_failed_responses(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
    expected: bool,
):
    def _urlopen(url, timeout):  # noqa: ANN001
        assert url == "https://api.telegram.org/bottest-token/getMe"
        assert timeout == 3.0
        return _FakeTelegramResponse(status, body)

    monkeypatch.setattr(api_module.urllib.request, "urlopen", _urlopen)

    assert await api_module.check_telegram_ready("test-token") is expected


@pytest.mark.asyncio
async def test_check_telegram_ready_returns_false_when_urlopen_raises(monkeypatch: pytest.MonkeyPatch):
    def _urlopen(url, timeout):  # noqa: ANN001
        raise OSError("boom")

    monkeypatch.setattr(api_module.urllib.request, "urlopen", _urlopen)

    assert await api_module.check_telegram_ready("test-token") is False


@pytest.mark.asyncio
async def test_healthz_returns_200_when_checks_ok(client, monkeypatch: pytest.MonkeyPatch):
    async def _telegram_ok(bot_token: str, timeout_seconds: float = 3.0) -> bool:
        return True

    async def _database_ok(session_factory) -> bool:  # noqa: ANN001
        return True

    monkeypatch.setattr(api_module, "check_database_ready", _database_ok)
    monkeypatch.setattr(api_module, "check_telegram_ready", _telegram_ok)
    response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"database": "ok", "telegram": "ok"}}


@pytest.mark.asyncio
async def test_healthz_returns_503_when_database_check_fails(client, monkeypatch: pytest.MonkeyPatch):
    async def _database_failed(session_factory) -> bool:  # noqa: ANN001
        return False

    async def _telegram_ok(bot_token: str, timeout_seconds: float = 3.0) -> bool:
        return True

    monkeypatch.setattr(api_module, "check_database_ready", _database_failed)
    monkeypatch.setattr(api_module, "check_telegram_ready", _telegram_ok)
    response = await client.get("/healthz")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "checks": {"database": "failed", "telegram": "ok"}}


@pytest.mark.asyncio
async def test_healthz_returns_503_when_telegram_check_fails(client, monkeypatch: pytest.MonkeyPatch):
    async def _telegram_failed(bot_token: str, timeout_seconds: float = 3.0) -> bool:
        return False

    async def _database_ok(session_factory) -> bool:  # noqa: ANN001
        return True

    monkeypatch.setattr(api_module, "check_database_ready", _database_ok)
    monkeypatch.setattr(api_module, "check_telegram_ready", _telegram_failed)
    response = await client.get("/healthz")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "checks": {"database": "ok", "telegram": "failed"}}


@pytest.mark.asyncio
async def test_healthz_never_exposes_secrets(client, monkeypatch: pytest.MonkeyPatch, settings):
    async def _database_ok(session_factory) -> bool:  # noqa: ANN001
        return True

    async def _telegram_ok(bot_token: str, timeout_seconds: float = 3.0) -> bool:
        return True

    monkeypatch.setattr(api_module, "check_database_ready", _database_ok)
    monkeypatch.setattr(api_module, "check_telegram_ready", _telegram_ok)
    response = await client.get("/healthz")
    body = response.text
    assert settings.bot_token not in body
    assert settings.database_url not in body


@pytest.mark.asyncio
async def test_fresh_valid_init_data_accepted(client, admin_init_data, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO)
    response = await client.get("/api/admin/me", headers={"X-Telegram-Init-Data": admin_init_data})
    assert response.status_code == 200
    assert response.json()["is_admin"] is True
    assert response.json()["telegram_user_id"] == 123
    events = _events(caplog)
    assert any(event.get("event") == "telegram_init_data_validation_ok" for event in events)
    assert any(event.get("event") == "admin_api_access_allowed" for event in events)


@pytest.mark.asyncio
async def test_non_admin_cannot_call_admin_api(client, non_admin_init_data):
    response = await client.get("/api/admin/me", headers={"X-Telegram-Init-Data": non_admin_init_data})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_get_events_token(client, admin_init_data):
    response = await client.post("/api/admin/events-token", headers={"X-Telegram-Init-Data": admin_init_data})
    assert response.status_code == 200
    payload = response.json()
    assert "token" not in payload
    assert "topsbottg_events=" in response.headers["set-cookie"]
    assert payload["expires_in"] == 300


@pytest.mark.asyncio
async def test_non_admin_cannot_get_events_token(client, non_admin_init_data):
    response = await client.post("/api/admin/events-token", headers={"X-Telegram-Init-Data": non_admin_init_data})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_missing_init_data_rejected(client, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO)
    response = await client.get("/api/admin/me")
    assert response.status_code == 401
    events = _events(caplog)
    assert any(
        event.get("event") == "admin_api_access_denied" and event.get("reason") == "missing_init_data"
        for event in events
    )


@pytest.mark.asyncio
async def test_invalid_telegram_init_data_rejected(client, invalid_init_data):
    response = await client.get("/api/admin/me", headers={"X-Telegram-Init-Data": invalid_init_data})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_invalid_or_missing_events_token_rejected(client, admin_init_data):
    missing = await client.get("/api/admin/events")
    assert missing.status_code == 401

    token_response = await client.post("/api/admin/events-token", headers={"X-Telegram-Init-Data": admin_init_data})
    token = token_response.cookies["topsbottg_events"]

    assert "httponly" in token_response.headers["set-cookie"].lower()
    assert "secure" in token_response.headers["set-cookie"].lower()
    invalid = await client.get(
        "/api/admin/events", headers={"Cookie": f"topsbottg_events={token}x"}
    )
    assert invalid.status_code == 403
    query_only = await client.get("/api/admin/events", params={"token": token})
    assert query_only.status_code == 401


@pytest.mark.asyncio
async def test_valid_events_token_opens_sse_response(client, app, admin_init_data):
    token_response = await client.post("/api/admin/events-token", headers={"X-Telegram-Init-Data": admin_init_data})
    token = token_response.cookies["topsbottg_events"]

    route = next(route for route in app.router.routes if getattr(route, "path", None) == "/api/admin/events")
    response = await route.endpoint(token=token)
    assert response.status_code == 200
    assert response.media_type == "text/event-stream"
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"


@pytest.mark.asyncio
async def test_sse_uses_secure_cookie_without_url_token(app, admin_init_data, monkeypatch):
    async def one_ping(**kwargs):
        yield "event: ping\\ndata: {}\\n\\n"

    monkeypatch.setattr(api_module, "_admin_events_stream", one_ping)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as secure_client:
        issued = await secure_client.post(
            "/api/admin/events-token",
            headers={"X-Telegram-Init-Data": admin_init_data},
        )
        assert issued.status_code == 200
        cookie = issued.headers["set-cookie"].lower()
        assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie
        response = await secure_client.get("/api/admin/events")
        assert response.status_code == 200
        assert "event: ping" in response.text
        assert (await secure_client.get("/api/admin/events")).status_code == 403


@pytest.mark.asyncio
async def test_expired_init_data_rejected(client, expired_init_data, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO)
    response = await client.get("/api/admin/me", headers={"X-Telegram-Init-Data": expired_init_data})
    assert response.status_code == 401
    events = _events(caplog)
    failed = next(event for event in events if event.get("event") == "telegram_init_data_validation_failed")
    assert failed["reason"] == "expired_auth_date"
    assert "age_seconds" in failed
    assert "ttl_seconds" in failed


@pytest.mark.asyncio
async def test_init_data_allows_small_future_skew_on_admin_api(client, settings, monkeypatch: pytest.MonkeyPatch):
    fixed_now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    class _FrozenDateTime:
        @staticmethod
        def now(tz=None):  # noqa: ANN001
            return fixed_now

    monkeypatch.setattr(security_module, "datetime", _FrozenDateTime)
    init_data = _make_init_data(settings.bot_token, 123, int(fixed_now.timestamp()) + 2)

    response = await client.get("/api/admin/me", headers={"X-Telegram-Init-Data": init_data})
    assert response.status_code == 200
    assert response.json()["is_admin"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("offset_seconds", [2, 60])
async def test_validate_telegram_init_data_accepts_allowed_future_skew(
    settings,
    monkeypatch: pytest.MonkeyPatch,
    offset_seconds: int,
):
    fixed_now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    class _FrozenDateTime:
        @staticmethod
        def now(tz=None):  # noqa: ANN001
            return fixed_now

    monkeypatch.setattr(security_module, "datetime", _FrozenDateTime)
    init_data = _make_init_data(settings.bot_token, 123, int(fixed_now.timestamp()) + offset_seconds)

    data = security_module.validate_telegram_init_data(init_data, settings.bot_token, max_age_seconds=86400)
    assert data.user_id == 123
    assert data.auth_date == int(fixed_now.timestamp()) + offset_seconds


@pytest.mark.asyncio
async def test_validate_telegram_init_data_rejects_too_future_auth_date(
    settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    fixed_now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    class _FrozenDateTime:
        @staticmethod
        def now(tz=None):  # noqa: ANN001
            return fixed_now

    monkeypatch.setattr(security_module, "datetime", _FrozenDateTime)
    init_data = _make_init_data(settings.bot_token, 123, int(fixed_now.timestamp()) + 61)

    caplog.set_level(logging.INFO)
    with pytest.raises(security_module.InitDataError):
        security_module.validate_telegram_init_data(init_data, settings.bot_token, max_age_seconds=86400)
    failed = next(event for event in _events(caplog) if event.get("event") == "telegram_init_data_validation_failed")
    assert failed["reason"] == "future_auth_date"
    assert failed["age_seconds"] == -61


@pytest.mark.asyncio
async def test_missing_auth_date_rejected(client, missing_auth_date_init_data):
    response = await client.get("/api/admin/me", headers={"X-Telegram-Init-Data": missing_auth_date_init_data})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_admin_users_search_keeps_same_full_names_separate(client, session_factory, admin_init_data):
    async with session_factory() as session:
        user_one = await get_or_create_user(session, 111, "Иван Иванов")
        _user_two = await get_or_create_user(session, 222, "Иван Иванов")
        await session.commit()

    response = await client.get(
        "/api/admin/users",
        params={"search": "Иван Иванов"},
        headers={"X-Telegram-Init-Data": admin_init_data},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert body["has_more"] is False
    assert len(body["items"]) == 2
    assert {row["telegram_user_id"] for row in body["items"]} == {111, 222}
    assert all("raw_payment_details" not in row for row in body["items"])
    assert all("is_active" not in row for row in body["items"])

    detail = await client.get(f"/api/admin/users/{user_one.id}", headers={"X-Telegram-Init-Data": admin_init_data})
    assert detail.status_code == 200
    assert detail.json()["user"]["telegram_user_id"] == 111
    assert detail.json()["user"]["full_name"] == "Иван Иванов"
    assert detail.json()["user"]["telegram_id"] == 111
    assert "is_active" not in detail.json()["user"]


@pytest.mark.asyncio
async def test_admin_users_registered_only_keeps_legacy_list_unchanged(
    client, session_factory, admin_init_data
):
    async with session_factory() as session:
        await get_or_create_user(session, 111, "Анна Петрова")
        session.add(User(telegram_id=222, full_name="Не завершил регистрацию"))
        session.add(User(
            telegram_id=444, full_name="Без ФИО",
            registration_completed_at=datetime.now(UTC),
        ))
        await get_or_create_user(session, 333, "Иван Иванов")
        await session.commit()

    headers = {"X-Telegram-Init-Data": admin_init_data}
    all_users = await client.get("/api/admin/users", headers=headers)
    assert all_users.status_code == 200
    assert {row["telegram_id"] for row in all_users.json()["items"]} == {111, 222, 333, 444}

    filtered = await client.get(
        "/api/admin/users", headers=headers,
        params={"registered_only": "true", "limit": 1, "offset": 0},
    )
    assert filtered.status_code == 200
    assert filtered.json()["has_more"] is True
    assert [row["telegram_id"] for row in filtered.json()["items"]] == [111]

    second = await client.get(
        "/api/admin/users", headers=headers,
        params={"registered_only": "true", "limit": 1, "offset": 1},
    )
    assert [row["telegram_id"] for row in second.json()["items"]] == [333]
    assert second.json()["has_more"] is False


@pytest.mark.asyncio
async def test_admin_users_ignore_is_active_query_param(client, session_factory, admin_init_data):
    async with session_factory() as session:
        await get_or_create_user(session, 111, "Иван Иванов")
        await session.commit()

    response = await client.get(
        "/api/admin/users",
        params={"is_active": "false"},
        headers={"X-Telegram-Init-Data": admin_init_data},
    )
    assert response.status_code == 200
    body = response.json()
    assert [row["telegram_user_id"] for row in body["items"]] == [111]
    assert "is_active" not in body["items"][0]


@pytest.mark.asyncio
async def test_admin_users_sort_by_full_name_then_id(client, session_factory, admin_init_data):
    async with session_factory() as session:
        await get_or_create_user(session, 111, "Иван Иванов")
        await get_or_create_user(session, 222, "Алексей Петров")
        await get_or_create_user(session, 333, "Иван Иванов")
        await session.commit()

    response = await client.get("/api/admin/users", headers={"X-Telegram-Init-Data": admin_init_data})
    assert response.status_code == 200
    rows = response.json()["items"]
    assert [row["full_name"] for row in rows[:3]] == ["Алексей Петров", "Иван Иванов", "Иван Иванов"]
    assert [row["telegram_user_id"] for row in rows[:3]] == [222, 111, 333]
    assert rows[1]["id"] < rows[2]["id"]


@pytest.mark.asyncio
async def test_admin_can_reveal_raw_payment_details(client, session_factory, admin_init_data):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await upsert_payment_profile(
            session,
            user,
            "Сбер\n+7 999 123 45 67\nИван",
        )
        await session.commit()

    response = await client.get(
        f"/api/admin/users/{user.id}/payment-details",
        headers={"X-Telegram-Init-Data": admin_init_data},
    )
    assert response.status_code == 200
    assert response.json()["raw_payment_details"] == "Сбер\n+7 999 123 45 67\nИван"

    async with session_factory() as session:
        rows = await session.scalars(select(AuditLog).where(AuditLog.action == "view_payment_details"))
        log = rows.first()
        assert log is not None
        assert log.meta in (None, {})


@pytest.mark.asyncio
async def test_admin_users_pagination_and_cache_headers(client, session_factory, admin_init_data):
    async with session_factory() as session:
        for telegram_id in (111, 222, 333):
            await get_or_create_user(session, telegram_id, f"User {telegram_id}")
        await session.commit()

    response = await client.get(
        "/api/admin/users",
        params={"limit": 2, "offset": 0},
        headers={"X-Telegram-Init-Data": admin_init_data},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["limit"] == 2
    assert body["offset"] == 0
    assert body["has_more"] is True
    assert len(body["items"]) == 2


@pytest.mark.asyncio
async def test_admin_reveal_payment_details_missing_user_or_profile(client, session_factory, admin_init_data):
    response = await client.get(
        "/api/admin/users/999/payment-details",
        headers={"X-Telegram-Init-Data": admin_init_data},
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "user not found"

    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await session.commit()

    response = await client.get(
        f"/api/admin/users/{user.id}/payment-details",
        headers={"X-Telegram-Init-Data": admin_init_data},
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "payment details not found"


@pytest.mark.asyncio
async def test_admin_reveal_payment_details_requires_admin(client, non_admin_init_data):
    response = await client.get(
        "/api/admin/users/1/payment-details",
        headers={"X-Telegram-Init-Data": non_admin_init_data},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_send_selected_confirms_full_draft_and_rejects_legacy_bypass(
    client, session_factory, admin_init_data, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.INFO)
    async with session_factory() as session:
        users = [await get_or_create_user(session, i, name) for i, name in enumerate(("А", "Б", "В"), 111)]
        for user in users:
            user.registration_completed_at = datetime.now(UTC)
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [saved] = await add_recipients(session, payout, [users[0].id])
        await session.commit()

    first, second, third = [user.id for user in users]
    path = f"/api/admin/payouts/{payout.id}"
    headers = {"X-Telegram-Init-Data": admin_init_data}
    selection = {"user_ids": [second, second]}
    preview = await client.post(path + "/send-preview", headers=headers, json=selection)
    assert preview.status_code == 200
    assert preview.json() == {
        "recipient_count": 2,
        "recipients": [
            {"user_id": first, "full_name": "А", "saved": True, "registered": True},
            {"user_id": second, "full_name": "Б", "saved": False, "registered": True},
        ],
    }
    legacy = await client.post(path + "/send", headers=headers)
    assert legacy.status_code == 409
    for payload in (selection, selection | {"confirmed_user_ids": [first, third]}):
        rejected = await client.post(path + "/send-selected", headers=headers, json=payload)
        assert rejected.status_code == 409
        assert rejected.json()["detail"] == {
            "code": "payout_recipient_set_changed", "preview": preview.json(),
        }

    async with session_factory() as session:
        (await session.get(User, first)).registration_completed_at = None
        await session.commit()

    confirmed = selection | {"confirmed_user_ids": [second, first]}
    rejected = await client.post(path + "/send-selected", headers=headers, json=confirmed)
    assert rejected.status_code == 409
    detail = rejected.json()["detail"]
    assert detail["code"] == "payout_recipients_unregistered"
    assert detail["preview"]["recipients"][0]["registered"] is False
    async with session_factory() as session:
        rows = (await session.scalars(select(PayoutRecipient).where(PayoutRecipient.payout_id == payout.id))).all()
        assert [(row.id, row.user_id, row.status) for row in rows] == [(saved.id, first, "pending")]
        (await session.get(User, first)).registration_completed_at = datetime.now(UTC)
        await session.commit()

    sent = await client.post(path + "/send-selected", headers=headers, json=confirmed)
    assert sent.status_code == 200
    assert sent.json()["detail"]["payout"]["status"] == "sending"
    assert sorted(row["user_id"] for row in sent.json()["recipients"]) == [first, second]
    assert (await client.post(path + "/send-selected", headers=headers, json=confirmed)).status_code == 400
    assert (await client.post(path + "/send-additional", headers=headers, json=selection)).json()["added_count"] == 0
    completed = next(event for event in _events(caplog) if event.get("action") == "send_payout"
                     and event.get("event") == "payout_action_completed")
    assert completed["payout_id"] == payout.id
    assert "raw_payment_details" not in json.dumps(completed, ensure_ascii=False)


@pytest.mark.asyncio
async def test_send_selected_legacy_client_can_send_exact_selection_from_clean_draft(
    client, session_factory, admin_init_data
):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Б")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        user.registration_completed_at = datetime.now(UTC)
        await session.commit()

    sent = await client.post(
        f"/api/admin/payouts/{payout.id}/send-selected",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"user_ids": [user.id]},
    )
    assert sent.status_code == 200
    assert [row["user_id"] for row in sent.json()["recipients"]] == [user.id]


@pytest.mark.asyncio
async def test_send_selected_rejects_empty_payout(client, session_factory, admin_init_data):
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        await session.commit()

    response = await client.post(
        f"/api/admin/payouts/{payout.id}/send-selected",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"user_ids": []},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Нельзя отправить пустую выплату."


@pytest.mark.asyncio
async def test_payout_status_cannot_be_patched_arbitrarily(client, session_factory, admin_init_data):
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        await session.commit()
    response = await client.patch(
        f"/api/admin/payouts/{payout.id}",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"status": "completed"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_mark_paid_rejects_wrong_status(client, session_factory, admin_init_data):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.payment_snapshot_version = 1
        await session.commit()
    response = await client.post(
        f"/api/admin/payouts/{payout.id}/recipients/{recipient.id}/mark-paid",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"expected_snapshot_version": 1},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_mark_paid_endpoint(client, session_factory, admin_init_data):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        recipient.payment_profile_snapshot = {"raw_payment_details": "Reviewed details"}
        recipient.payment_snapshot_version = 1
        await session.commit()
    response = await client.post(
        f"/api/admin/payouts/{payout.id}/recipients/{recipient.id}/mark-paid",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"paid_note": "done", "expected_snapshot_version": 1},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "paid"
    assert payload["paid_by_admin_id"] == 123
    async with session_factory() as session:
        paid = await session.get(type(recipient), recipient.id)
        assert paid.status == RecipientStatus.paid.value
        assert paid.payment_snapshot_version == 1
        assert paid.payment_profile_snapshot == {"raw_payment_details": "Reviewed details"}
    repeated = await client.post(
        f"/api/admin/payouts/{payout.id}/recipients/{recipient.id}/mark-paid",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"expected_snapshot_version": 1},
    )
    assert repeated.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {},
        None,
        {"expected_snapshot_version": None},
        {"expected_snapshot_version": 0},
        {"expected_snapshot_version": -1},
        {"expected_snapshot_version": 1.5},
        {"expected_snapshot_version": "1"},
    ],
)
async def test_mark_paid_rejects_missing_or_invalid_snapshot_version(client, admin_init_data, body):
    response = await client.post(
        "/api/admin/payouts/1/recipients/1/mark-paid",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json=body,
    )
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final_status", "expected_detail"),
    [
        ("completed", "payout_closed"),
        ("cancelled", "payout_cancelled"),
    ],
)
async def test_mark_paid_rejects_closed_payout_with_conflict(
    client, session_factory, admin_init_data, final_status, expected_detail,
):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = final_status
        recipient.status = RecipientStatus.payment_received.value
        recipient.payment_profile_snapshot = {"raw_payment_details": "original account"}
        recipient.payment_snapshot_version = 1
        await session.commit()

    response = await client.post(
        f"/api/admin/payouts/{payout.id}/recipients/{recipient.id}/mark-paid",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"expected_snapshot_version": 1},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == expected_detail
    async with session_factory() as session:
        saved = await session.get(type(recipient), recipient.id)
        assert saved.status == RecipientStatus.payment_received.value
        assert saved.paid_at is None
        assert saved.payment_profile_snapshot == {"raw_payment_details": "original account"}
        assert saved.payment_snapshot_version == 1


@pytest.mark.asyncio
async def test_close_endpoint_disables_payment_of_confirmed_recipient(client, session_factory, admin_init_data):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.sent.value
        recipient.status = RecipientStatus.payment_received.value
        recipient.payment_snapshot_version = 1
        recipient.payment_profile_snapshot = {"raw_payment_details": "account at closure"}
        await session.commit()

    close = await client.post(
        f"/api/admin/payouts/{payout.id}/close",
        headers={"X-Telegram-Init-Data": admin_init_data},
    )
    assert close.status_code == 200
    assert close.json()["workflow_state"] == "closed"
    response = await client.post(
        f"/api/admin/payouts/{payout.id}/recipients/{recipient.id}/mark-paid",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"expected_snapshot_version": 1},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "payout_closed"


@pytest.mark.asyncio
async def test_mark_paid_endpoint_rejects_stale_snapshot_version(client, session_factory, admin_init_data):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        recipient.payment_profile_snapshot = {"raw_payment_details": "current"}
        recipient.payment_snapshot_version = 2
        await session.commit()
    response = await client.post(
        f"/api/admin/payouts/{payout.id}/recipients/{recipient.id}/mark-paid",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"expected_snapshot_version": 1},
    )
    assert response.status_code == 409
    async with session_factory() as session:
        unchanged = await session.get(type(recipient), recipient.id)
        assert unchanged.status == RecipientStatus.payment_received.value
        assert unchanged.payment_snapshot_version == 2


@pytest.mark.asyncio
async def test_payout_api_serializes_active_and_cancelled_recipient_progress(client, session_factory, admin_init_data):
    async with session_factory() as session:
        users = [
            await get_or_create_user(session, telegram_id, f"User {telegram_id}")
            for telegram_id in (201, 202, 203)
        ]
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        payout.status = "sent"
        recipients = await add_recipients(session, payout, [user.id for user in users])
        recipients[0].status = RecipientStatus.paid.value
        recipients[1].status = RecipientStatus.payment_received.value
        recipients[2].status = RecipientStatus.cancelled.value
        await session.commit()
    response = await client.get("/api/admin/payouts", headers={"X-Telegram-Init-Data": admin_init_data})
    assert response.status_code == 200
    item = next(row for row in response.json() if row["id"] == payout.id)
    assert item["workflow_state"] == "ready_for_payment"
    assert item["recipient_count"] == 3
    assert item["active_recipient_count"] == 2
    assert item["paid_recipient_count"] == 1
    assert item["ready_for_payment_count"] == 1
    assert item["awaiting_confirmation_count"] == 0
    assert item["delivery_error_count"] == 0
    assert item["cancelled_recipient_count"] == 1


@pytest.mark.asyncio
async def test_payout_validation_rejects_bad_dates_and_preserves_literal_braces(
    client,
    session_factory,
    admin_init_data,
):
    response = await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={
            "period_start_day": 31,
            "period_start_month": 2,
            "period_end_day": 1,
            "period_end_month": 2,
            "message_before_period": "Before ",
            "message_after_period": " after.",
        },
    )
    assert response.status_code == 400
    assert "невозможная дата" in response.json()["detail"]

    response = await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={
            "period_start_day": 1,
            "period_start_month": 2,
            "period_end_day": 28,
            "period_end_month": 2,
            "message_before_period": "hello {name} ",
            "message_after_period": " literally",
        },
    )
    assert response.status_code == 200
    assert response.json()["message_before_period"] == "hello {name} "
    assert response.json()["message_after_period"] == " literally"


@pytest.mark.asyncio
async def test_create_payout_uses_yearless_period_response(client, admin_init_data):
    response = await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={
            "period_start_day": 5,
            "period_start_month": 6,
            "period_end_day": 5,
            "period_end_month": 6,
            "message_before_period": "Before ",
            "message_after_period": " after.",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert "title" not in payload
    assert "period_from" not in payload
    assert "period_to" not in payload
    assert "period_start_day" in payload
    assert payload["period_label"] == "05.06 \u2013 05.06"
    assert payload["message_before_period"] == "Before "
    assert payload["message_after_period"] == " after."


@pytest.mark.asyncio
async def test_existing_payout_without_new_message_parts_is_readable(
    client,
    session_factory,
    admin_init_data,
):
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload={**_payout_payload(), "message_template": "Payout period {period_label}"},
        )
        payout.message_before_period = None
        payout.message_after_period = None
        payout_id = payout.id
        await session.commit()

    response = await client.get(
        f"/api/admin/payouts/{payout_id}",
        headers={"X-Telegram-Init-Data": admin_init_data},
    )

    assert response.status_code == 200
    assert response.json()["payout"]["message_before_period"] is None
    assert response.json()["payout"]["message_after_period"] is None
    assert response.json()["payout"]["period_label"] == "01.02 \u2013 28.02"


@pytest.mark.asyncio
async def test_payout_message_length_limit_includes_period_on_create_and_update(
    client,
    admin_init_data,
):
    exact_limit_before = "\U0001f600" * 1743
    exact_limit_after = "x" * 1744
    payload = {
        "period_start_day": 1,
        "period_start_month": 2,
        "period_end_day": 28,
        "period_end_month": 2,
        "message_before_period": exact_limit_before,
        "message_after_period": exact_limit_after,
    }
    assert len(exact_limit_before + "01.02 \u2013 28.02" + exact_limit_after) == MAX_PAYOUT_MESSAGE_LENGTH

    response = await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json=payload,
    )
    assert response.status_code == 200
    payout_id = response.json()["id"]

    too_long_before = exact_limit_before + "y"
    too_long_payload = {**payload, "message_before_period": too_long_before}
    response = await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json=too_long_payload,
    )
    assert response.status_code == 400
    assert str(MAX_PAYOUT_MESSAGE_LENGTH) in response.json()["detail"]

    response = await client.patch(
        f"/api/admin/payouts/{payout_id}",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={"message_before_period": too_long_before, "message_after_period": exact_limit_after},
    )
    assert response.status_code == 400
    assert str(MAX_PAYOUT_MESSAGE_LENGTH) in response.json()["detail"]


@pytest.mark.asyncio
async def test_create_payout_rejects_invalid_month_and_day(client, admin_init_data):
    response = await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={
            "period_start_day": 1,
            "period_start_month": 13,
            "period_end_day": 5,
            "period_end_month": 6,
            "message_before_period": "Before ",
            "message_after_period": " after.",
        },
    )
    assert response.status_code == 400
    assert "Месяц начала" in response.json()["detail"]

    response = await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={
            "period_start_day": 0,
            "period_start_month": 6,
            "period_end_day": 5,
            "period_end_month": 6,
            "message_before_period": "Before ",
            "message_after_period": " after.",
        },
    )
    assert response.status_code == 400
    assert "День начала" in response.json()["detail"]


@pytest.mark.asyncio
async def test_create_payout_accepts_29_february(client, admin_init_data):
    response = await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={
            "period_start_day": 29,
            "period_start_month": 2,
            "period_end_day": 29,
            "period_end_month": 2,
            "message_before_period": "Before ",
            "message_after_period": " after.",
        },
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_list_payouts_returns_yearless_labels(client, admin_init_data):
    await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={
            "period_start_day": 5,
            "period_start_month": 6,
            "period_end_day": 5,
            "period_end_month": 6,
            "message_before_period": "Before ",
            "message_after_period": " after.",
        },
    )
    await client.post(
        "/api/admin/payouts",
        headers={"X-Telegram-Init-Data": admin_init_data},
        json={
            "period_start_day": 5,
            "period_start_month": 6,
            "period_end_day": 5,
            "period_end_month": 6,
            "message_before_period": "Before ",
            "message_after_period": " after.",
        },
    )
    response = await client.get("/api/admin/payouts", headers={"X-Telegram-Init-Data": admin_init_data})
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 2
    assert payload[0]["period_label"] == "05.06 \u2013 05.06"
    assert payload[0]["message_before_period"] == "Before "
    assert payload[0]["message_after_period"] == " after."
    assert "title" not in payload[0]


@pytest.mark.asyncio
async def test_admin_cancel_completed_payout_forbidden(client, session_factory, admin_init_data):
    async with session_factory() as session:
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        payout.status = "completed"
        await session.commit()
    response = await client.post(
        f"/api/admin/payouts/{payout.id}/cancel", headers={"X-Telegram-Init-Data": admin_init_data}
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_create_payout_lost_response_and_original_request_replay(
    app, client, admin_init_data, session_factory
):
    path = "/api/admin/payouts"
    headers = {"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "synthetic-attempt"}
    payload = {
        "period_start_day": 1,
        "period_start_month": 11,
        "period_end_day": 7,
        "period_end_month": 11,
        "message_before_period": "Synthetic before ",
        "message_after_period": ".",
    }

    class LostResponse(ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            assert response.status_code == 200
            self.committed_id = json.loads(await response.aread())["id"]
            await response.aclose()
            raise ReadError("Simulated HTTP response loss after commit", request=request)

    transport = LostResponse(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as disconnected:
        with pytest.raises(ReadError, match="after commit"):
            await disconnected.post(path, headers=headers, json=payload)

    payout_id = transport.committed_id
    reordered = dict(reversed(list(payload.items())))
    reordered["require_idempotency"] = True
    repeated = await client.post(path, headers=headers, json=reordered)
    assert repeated.status_code == 200
    assert repeated.json()["id"] == payout_id

    edited_parts = {"message_before_period": "Edited ", "message_after_period": "."}
    updated = await client.patch(f"{path}/{payout_id}", headers=headers, json=edited_parts)
    assert updated.status_code == 200
    original = await client.post(path, headers=headers, json=payload)
    assert original.status_code == 200
    assert original.json()["id"] == payout_id
    assert original.json()["message_before_period"] == "Edited "

    conflict = await client.post(path, headers=headers, json={**payload, "message_before_period": "Edited "})
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "payout_create_key_conflict"}
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Payout)) == 1
        assert await session.scalar(select(func.count()).where(AuditLog.action == "create_payout")) == 1

    hidden = await client.delete(f"{path}/{payout_id}?expected_status=draft", headers=headers)
    assert hidden.status_code == 204
    hidden_replay = await client.post(path, headers=headers, json=payload)
    assert hidden_replay.status_code == 410
    assert hidden_replay.json() == {"detail": "payout_create_hidden"}
    different_key = {**headers, "Idempotency-Key": "another-attempt"}
    second = await client.post(path, headers=different_key, json=payload)
    assert second.status_code == 200
    assert second.json()["id"] != payout_id

    legacy = {"X-Telegram-Init-Data": admin_init_data}
    legacy_first = await client.post(path, headers=legacy, json=payload)
    legacy_second = await client.post(path, headers=legacy, json=payload)
    assert legacy_first.status_code == legacy_second.status_code == 200
    assert len({payout_id, second.json()["id"], legacy_first.json()["id"], legacy_second.json()["id"]}) == 4


@pytest.mark.asyncio
async def test_create_payout_key_is_scoped_to_current_admin(
    client, session_factory, admin_init_data, dynamic_admin_init_data
):
    path = "/api/admin/payouts"
    admin = {"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "same-key"}
    other = {**admin, "X-Telegram-Init-Data": dynamic_admin_init_data}
    payload = {
        "period_start_day": 1, "period_start_month": 11, "period_end_day": 7, "period_end_month": 11,
    }
    missing_key = await client.post(
        path, headers={"X-Telegram-Init-Data": admin_init_data},
        json={**payload, "require_idempotency": True},
    )
    assert missing_key.status_code == 400
    assert missing_key.json() == {"detail": "payout_create_key_required"}
    bad_key = {**admin, "Idempotency-Key": "x" * 129}
    invalid = await client.post(path, headers=bad_key, json=payload)
    assert invalid.status_code == 400
    assert invalid.json() == {"detail": "invalid_payout_create_key"}

    bad_payload = await client.post(path, headers=admin, json={**payload, "period_start_day": 32})
    assert bad_payload.status_code == 400
    first = await client.post(path, headers=admin, json=payload)
    assert first.status_code == 200

    forbidden = await client.post(path, headers=other, json=payload)
    assert forbidden.status_code == 403
    async with session_factory() as session:
        assert await grant_admin(session, actor_telegram_id=123, target_telegram_id=555, owner_ids={123})
        await session.commit()
    second = await client.post(path, headers=other, json=payload)
    assert second.status_code == 200
    assert second.json()["id"] != first.json()["id"]
    assert second.json()["created_by_telegram_id"] == 555

    async with session_factory() as session:
        assert await revoke_admin(session, actor_telegram_id=123, target_telegram_id=555, owner_ids={123})
        await session.commit()
    revoked = await client.post(path, headers=other, json=payload)
    assert revoked.status_code == 403
    assert revoked.json() == {"detail": "admin only"}
