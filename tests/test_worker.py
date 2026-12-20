from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import InlineKeyboardMarkup

from topsbottg.constants import MAX_PAYOUT_MESSAGE_LENGTH
from topsbottg.models import PaymentProfile, Payout, PayoutRecipient, PayoutStatus, RecipientStatus
from topsbottg.payout_notice import MAX_TELEGRAM_MESSAGE_LENGTH, build_payout_notice
from topsbottg.services import (
    add_recipients,
    create_payout,
    finalize_payout_after_worker,
    get_admin_events_broadcaster,
    get_or_create_user,
    recover_stale_sending,
    upsert_payment_profile,
)
from topsbottg.worker import WorkerProgress, process_recipient, run_worker, worker_heartbeat_status


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None):  # noqa: ANN001
        self.sent.append((chat_id, text, reply_markup))


def _payout_payload() -> dict[str, object]:
    return {
        "period_start_day": 1,
        "period_start_month": 2,
        "period_end_day": 28,
        "period_end_month": 2,
        "message_template": None,
    }


@pytest.mark.asyncio
async def test_worker_sends_only_sending_claimed_recipient(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    bot = FakeBot()
    await process_recipient(bot, session_factory, settings, recipient.id)
    assert len(bot.sent) == 1
    assert "01.02 \u2013 28.02" in bot.sent[0][1]
    assert "Платёжные данные:" not in bot.sent[0][1]
    assert isinstance(bot.sent[0][2], InlineKeyboardMarkup)
    assert [[button.text for button in row] for row in bot.sent[0][2].inline_keyboard] == [["Заполнить данные"]]


@pytest.mark.asyncio
async def test_worker_sends_profile_block_and_two_buttons(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await upsert_payment_profile(session, user, "Иван Иванов\n+79990000000\nT-Bank")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    bot = FakeBot()
    await process_recipient(bot, session_factory, settings, recipient.id)
    assert len(bot.sent) == 1
    text = bot.sent[0][1]
    assert "Платёжные данные:" in text
    assert "Иван Иванов\n+79990000000\nT-Bank" in text
    assert isinstance(bot.sent[0][2], InlineKeyboardMarkup)
    assert [[button.text for button in row] for row in bot.sent[0][2].inline_keyboard] == [
        ["Подтвердить данные", "Изменить данные"]
    ]


def test_payout_notice_buttons_fit_telegram_limit_and_exclude_details():
    recipient_id = 2_147_483_647
    profile = PaymentProfile(user_id=99, raw_payment_details="synthetic profile", details_revision="a" * 32)
    _, keyboard = build_payout_notice("Payout", recipient_id, profile)
    confirm, edit = keyboard.inline_keyboard[0]
    assert confirm.url is None and edit.url is None
    assert confirm.callback_data.startswith(f"verify_profile:{recipient_id}:")
    assert edit.callback_data == f"fill_payment:{recipient_id}"
    assert all(1 <= len(button.callback_data.encode()) <= 64 for button in (confirm, edit))
    assert "synthetic profile" not in confirm.callback_data
    assert profile.details_revision not in confirm.callback_data


@pytest.mark.asyncio
async def test_worker_does_not_resend_non_sending(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sent.value
        await session.commit()
    bot = FakeBot()
    await process_recipient(bot, session_factory, settings, recipient.id)
    assert bot.sent == []


@pytest.mark.asyncio
async def test_worker_success_without_profile_sets_payment_required(
    session_factory,
    settings,
    monkeypatch: pytest.MonkeyPatch,
):
    events: list[tuple[str, dict[str, object]]] = []

    def _publish(event_type: str, payload: dict[str, object] | None = None) -> None:
        events.append((event_type, payload or {}))

    monkeypatch.setattr(get_admin_events_broadcaster(), "publish", _publish)
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    events.clear()
    bot = FakeBot()
    await process_recipient(bot, session_factory, settings, recipient.id)
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.payment_required.value
    assert events == [
        (
            "payout_recipients_changed",
            {"payout_id": recipient.payout_id, "reason": "worker_payment_required"},
        )
    ]


@pytest.mark.asyncio
async def test_worker_success_with_profile_sets_sent(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        await upsert_payment_profile(
            session,
            user,
            "Иван Иванов\n+79990000000\nT-Bank",
        )
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    bot = FakeBot()
    await process_recipient(bot, session_factory, settings, recipient.id)
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.sent.value


@pytest.mark.asyncio
async def test_worker_send_failure_sets_failed(session_factory, settings):
    class BrokenBot(FakeBot):
        async def send_message(self, chat_id: int, text: str, reply_markup=None):  # noqa: ANN001
            raise RuntimeError("boom")

    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    await process_recipient(BrokenBot(), session_factory, settings, recipient.id)
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.failed.value


@pytest.mark.asyncio
async def test_worker_does_not_overwrite_paid(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.paid.value
        await session.commit()
    await process_recipient(FakeBot(), session_factory, settings, recipient.id)
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.paid.value


@pytest.mark.asyncio
async def test_worker_does_not_overwrite_payment_received(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session,
            actor_telegram_id=123,
            payload=_payout_payload(),
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.payment_received.value
        await session.commit()
    await process_recipient(FakeBot(), session_factory, settings, recipient.id)
    async with session_factory() as session:
        refreshed = await session.get(PayoutRecipient, recipient.id)
        assert refreshed.status == RecipientStatus.payment_received.value


@pytest.mark.asyncio
async def test_worker_marks_bad_legacy_format_failed_and_continues(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 222, "Broken template")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        payout.message_template = "{unknown_field}"
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    bot = FakeBot()
    await process_recipient(bot, session_factory, settings, recipient.id)
    assert bot.sent == []
    async with session_factory() as session:
        failed = await session.get(PayoutRecipient, recipient.id)
        assert failed.status == RecipientStatus.failed.value
        assert failed.failure_code == "local_error"
        assert "unknown_field" not in failed.failure_reason


@pytest.mark.asyncio
async def test_worker_sends_segmented_message_with_literal_braces(session_factory, settings):
    async with session_factory() as session:
        user = await get_or_create_user(session, 333, "Literal braces")
        payout_data = _payout_payload()
        payout_data.update({
            "message_before_period": "Pay {name} for ",
            "message_after_period": ".",
        })
        payout = await create_payout(session, actor_telegram_id=123, payload=payout_data)
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()
    bot = FakeBot()
    await process_recipient(bot, session_factory, settings, recipient.id)
    assert len(bot.sent) == 1
    assert bot.sent[0][1] == "Pay {name} for 01.02 \u2013 28.02."


@pytest.mark.asyncio
async def test_worker_rejects_message_one_character_over_limit(session_factory, settings):
    period = "01.02 \u2013 28.02"
    async with session_factory() as session:
        user = await get_or_create_user(session, 444, "Long message")
        payout_data = _payout_payload()
        payout_data.update(
            {
                "message_before_period": "x" * (MAX_PAYOUT_MESSAGE_LENGTH - len(period)),
                "message_after_period": "",
            }
        )
        payout = await create_payout(session, actor_telegram_id=123, payload=payout_data)
        payout.message_before_period = "x" * (MAX_TELEGRAM_MESSAGE_LENGTH + 1 - len(period))
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sending.value
        await session.commit()

    bot = FakeBot()
    await process_recipient(bot, session_factory, settings, recipient.id)

    assert bot.sent == []
    async with session_factory() as session:
        failed = await session.get(PayoutRecipient, recipient.id)
        assert failed.status == RecipientStatus.failed.value
        assert failed.failure_code == "local_error"
        assert "4096-character limit" not in failed.failure_reason


@pytest.mark.asyncio
async def test_worker_counts_period_and_payment_details_and_continues_broadcast(
    session_factory,
    settings,
):
    period = "01.02 \u2013 28.02"
    stop_event = asyncio.Event()

    class StopAfterSendBot(FakeBot):
        async def send_message(self, chat_id: int, text: str, reply_markup=None):  # noqa: ANN001
            await super().send_message(chat_id, text, reply_markup)
            stop_event.set()

    async with session_factory() as session:
        long_profile_user = await get_or_create_user(session, 445, "Long profile")
        await upsert_payment_profile(session, long_profile_user, "Account details")
        exact_limit_user = await get_or_create_user(session, 446, "Exact limit")
        payout_data = _payout_payload()
        payout_data.update(
            {
                "message_before_period": "x" * (MAX_PAYOUT_MESSAGE_LENGTH - len(period)),
                "message_after_period": "",
            }
        )
        payout = await create_payout(session, actor_telegram_id=123, payload=payout_data)
        payout.message_before_period = "x" * (MAX_TELEGRAM_MESSAGE_LENGTH - len(period))
        payout.status = PayoutStatus.sending.value
        recipients = await add_recipients(session, payout, [long_profile_user.id, exact_limit_user.id])
        recipient_ids = [recipient.id for recipient in recipients]
        await session.commit()

    bot = StopAfterSendBot()
    await asyncio.wait_for(run_worker(bot, session_factory, settings, stop_event), timeout=3)

    assert len(bot.sent) == 1
    assert len(bot.sent[0][1]) == MAX_TELEGRAM_MESSAGE_LENGTH
    async with session_factory() as session:
        failed, sent_at_limit = [await session.get(PayoutRecipient, recipient_id) for recipient_id in recipient_ids]
        assert failed.status == RecipientStatus.failed.value
        assert sent_at_limit.status == RecipientStatus.payment_required.value


async def _broadcast_payout(session_factory, count):
    async with session_factory() as session:
        users = [await get_or_create_user(session, i, f"Synthetic recipient {i}") for i in range(1001, 1001 + count)]
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        await add_recipients(session, payout, [user.id for user in users])
        payout.status = PayoutStatus.sending.value
        await session.commit()
    return payout.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rate", "send_duration"), [(0.1, 0), (0.5, 0), (1, 0), (1.5, 0), (100, 0), (0.1, 60)]
)
async def test_worker_paces_broadcast_on_monotonic_clock(
    rate, send_duration, session_factory, settings, monkeypatch,
):
    await _broadcast_payout(session_factory, count=3)
    settings.broadcast_rate_per_second = rate
    loop = asyncio.get_running_loop()
    worker_task = asyncio.current_task()
    call_at = loop.call_at
    now = loop.time()
    initial_heartbeat = now
    stop_event = asyncio.Event()
    progress = WorkerProgress()
    attempts = []

    # Keep asyncio timers real, but advance the clock when the worker arms one.
    def advance_worker_timer(when, callback, *args, context=None):
        nonlocal now
        timer = call_at(when, callback, *args, context=context)
        if asyncio.current_task() is worker_task:
            now = max(now, when)
            assert worker_heartbeat_status(initial_heartbeat, now, progress) == "ok"
        return timer

    monkeypatch.setattr(loop, "time", lambda: now)
    monkeypatch.setattr(loop, "call_at", advance_worker_timer)

    class TimedBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            nonlocal now
            attempts.append(now)
            if len(attempts) == 1:
                now += send_duration
                assert worker_heartbeat_status(initial_heartbeat, now, progress) == "ok"
            if len(attempts) == 3:
                stop_event.set()

    await run_worker(TimedBot(), session_factory, settings, stop_event, progress=progress)

    assert len(attempts) == 3
    assert attempts[1] - attempts[0] == pytest.approx(send_duration + 1 / rate, abs=1e-8)
    assert attempts[2] - attempts[1] == pytest.approx(1 / rate, abs=1e-8)


@pytest.mark.asyncio
async def test_worker_stop_interrupts_broadcast_wait_and_finalizes(session_factory, settings):
    settings.broadcast_rate_per_second = 0.1

    class StopDuringWait(asyncio.Event):
        async def wait(self):
            asyncio.get_running_loop().call_soon(self.set)
            return await super().wait()

    payout_id = await _broadcast_payout(session_factory, count=1)
    bot = FakeBot()
    await asyncio.wait_for(run_worker(bot, session_factory, settings, StopDuringWait()), timeout=1)

    assert len(bot.sent) == 1
    async with session_factory() as session:
        payout = await session.get(Payout, payout_id)
        assert payout.status == PayoutStatus.sent.value


@pytest.mark.asyncio
async def test_ready_notification_is_discarded_after_admin_revocation(session_factory, settings):
    from sqlalchemy import select

    from topsbottg.access import grant_admin, revoke_admin
    from topsbottg.models import PayoutReadyNotification
    from topsbottg.services import queue_payout_ready
    from topsbottg.worker import deliver_ready_notifications

    async with session_factory() as session:
        await grant_admin(
            session, actor_telegram_id=123, target_telegram_id=555,
            owner_ids=settings.admin_ids_set
        )
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session, actor_telegram_id=555, payload=_payout_payload()
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.sent.value
        recipient.status = RecipientStatus.payment_received.value
        assert await queue_payout_ready(session, payout.id)
        await session.commit()

    async with session_factory() as session:
        await revoke_admin(
            session, actor_telegram_id=123, target_telegram_id=555,
            owner_ids=settings.admin_ids_set
        )
        await session.commit()

    bot = FakeBot()
    await deliver_ready_notifications(bot, session_factory, settings)
    assert bot.sent == []
    async with session_factory() as session:
        notification = await session.scalar(select(PayoutReadyNotification))
        assert notification.delivered_at is None
        assert notification.discarded_at is not None


@pytest.mark.asyncio
async def test_ready_notification_still_reaches_environment_owner(session_factory, settings):
    from sqlalchemy import select

    from topsbottg.models import PayoutReadyNotification
    from topsbottg.services import queue_payout_ready
    from topsbottg.worker import deliver_ready_notifications

    async with session_factory() as session:
        user = await get_or_create_user(session, 111, "Иван Иванов")
        payout = await create_payout(
            session, actor_telegram_id=123, payload=_payout_payload()
        )
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.sent.value
        recipient.status = RecipientStatus.payment_received.value
        assert await queue_payout_ready(session, payout.id)
        await session.commit()

    bot = FakeBot()
    await deliver_ready_notifications(bot, session_factory, settings)
    assert len(bot.sent) == 1
    assert bot.sent[0][0] == 123
    async with session_factory() as session:
        notification = await session.scalar(select(PayoutReadyNotification))
        assert notification.delivered_at is not None
        assert notification.discarded_at is None


class PayoutTestTelegram(BaseSession):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.accepted = []
        self.requests = 0

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("This test must only send text")
        yield b""  # pragma: no cover

    async def make_request(self, bot, method, timeout=None):
        self.requests += 1
        if self.mode in {"accepted", "lost_response"}:
            self.accepted.append(method.chat_id)
            if self.mode == "lost_response":
                raise TimeoutError("SYNTHETIC_RAW_ERROR")
            status = 200
            payload = {
                "ok": True,
                "result": {
                    "message_id": 1,
                    "date": 1,
                    "chat": {"id": method.chat_id, "type": "private"},
                },
            }
        else:
            retry_delays = {"rate": 15, "rate_deadline_overflow": 2**40, "rate_delta_overflow": 2**100}
            if self.mode in retry_delays:
                status = 429
                payload = {"ok": False, "parameters": {"retry_after": retry_delays[self.mode]}}
            else:
                status = {"refused": 403, "server_error": 500, "unclassified": 418}[self.mode]
                payload = {"ok": False}
            payload.update(error_code=status, description="SYNTHETIC_RAW_ERROR")
        return self.check_response(bot, method, status, json.dumps(payload)).result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "failure_code", "accepted", "can_retry"),
    [
        ("accepted", None, True, False),
        ("local", "local_error", False, True),
        ("refused", "rejected", False, False),
        ("rate", "rate_limited", False, False),
        ("rate_deadline_overflow", "outcome_unknown", False, False),
        ("rate_delta_overflow", "outcome_unknown", False, False),
        ("lost_response", "outcome_unknown", True, False),
        ("server_error", "outcome_unknown", False, False),
        ("unclassified", "outcome_unknown", False, False),
    ],
)
async def test_worker_outcome_visible_and_retry_enforced(
    mode, failure_code, accepted, can_retry, client, session_factory, settings, admin_init_data, monkeypatch,
):
    async with session_factory() as session:
        user = await get_or_create_user(session, 987654, "Synthetic recipient")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.sending.value
        recipient.status = RecipientStatus.sending.value
        if mode == "local":
            payout.message_template = "{SYNTHETIC_RAW_ERROR}"
        await session.commit()

    transport = PayoutTestTelegram(mode)
    bot = Bot("987654:SyntheticTestToken", session=transport)
    before = datetime.now(UTC)
    await process_recipient(bot, session_factory, settings, recipient.id)
    assert bool(transport.accepted) is accepted
    assert transport.requests == (0 if mode == "local" else 1)

    async with session_factory() as session:
        await finalize_payout_after_worker(session, await session.get(Payout, payout.id))
        await session.commit()

    headers = {"X-Telegram-Init-Data": admin_init_data}
    url = f"/api/admin/payouts/{payout.id}/recipients"
    listing = await client.get(url, headers=headers)
    assert listing.status_code == 200
    [view] = listing.json()
    assert view["failure_code"] == failure_code
    assert "SYNTHETIC_RAW_ERROR" not in listing.text
    assert view["status"] == ("failed" if failure_code else "payment_required")
    assert bool(view["sent_at"]) is (mode == "accepted")
    if mode == "rate":
        deadline = datetime.fromisoformat(view["retry_not_before"])
        assert before + timedelta(seconds=15) <= deadline <= datetime.now(UTC) + timedelta(seconds=15)
    else:
        assert view["retry_not_before"] is None

    details = await client.get(f"/api/admin/payouts/{payout.id}", headers=headers)
    assert details.status_code == 200
    assert details.json()["recipients"] == [view]
    summary = details.json()["payout"]
    assert summary["delivery_error_count"] == int(failure_code is not None)
    assert summary["awaiting_confirmation_count"] == int(failure_code is None)
    assert summary["status"] == ("partially_failed" if failure_code else "sent")

    retry = await client.post(f"{url}/{recipient.id}/retry", headers=headers)
    expected_status = 200 if can_retry else (409 if failure_code else 400)
    assert retry.status_code == expected_status
    if mode == "rate":
        # At the boundary the API can enqueue a fresh attempt.
        monkeypatch.setattr("topsbottg.services.utcnow", lambda: deadline)
        retry = await client.post(f"{url}/{recipient.id}/retry", headers=headers)
        assert retry.status_code == 200
    if retry.status_code == 200:
        assert retry.json()["status"] == "pending"
        assert all(retry.json()[field] is None for field in (
            "failed_at", "failure_code", "failure_reason", "retry_not_before",
        ))
    else:
        assert (await client.get(url, headers=headers)).json() == [view]


@pytest.mark.asyncio
async def test_worker_loses_settlement_then_stale_recovery_prevents_retry(
    client, session_factory, settings, admin_init_data, monkeypatch,
):
    async with session_factory() as session:
        user = await get_or_create_user(session, 987654, "Synthetic recipient")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.sending.value
        recipient.status = RecipientStatus.sending.value
        await session.commit()

    def before_settlement_commit(*_args):
        raise RuntimeError("Simulated interruption before commit")

    transport = PayoutTestTelegram("accepted")
    bot = Bot("987654:SyntheticTestToken", session=transport)
    with monkeypatch.context() as patch:
        patch.setattr("topsbottg.worker.queue_admin_event", before_settlement_commit)
        with pytest.raises(RuntimeError, match="Simulated interruption"):
            await process_recipient(bot, session_factory, settings, recipient.id)
    assert len(transport.accepted) == 1

    headers = {"X-Telegram-Init-Data": admin_init_data}
    retry_url = f"/api/admin/payouts/{payout.id}/recipients/{recipient.id}/retry"
    assert (await client.post(retry_url, headers=headers)).status_code == 400
    async with session_factory() as session:
        saved = await session.get(PayoutRecipient, recipient.id)
        assert saved.status == "sending"
        assert saved.sent_at is None
        saved.updated_at = datetime.now(UTC) - timedelta(minutes=11)
        await session.commit()
        assert await recover_stale_sending(session) == 1
        await session.commit()

    assert (await client.post(retry_url, headers=headers)).status_code == 409
    await process_recipient(bot, session_factory, settings, recipient.id)
    assert len(transport.accepted) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("old_code", [None, "rate_limited", "unrecognized"])
async def test_legacy_or_incomplete_failure_is_hidden_and_blocked(
    old_code, client, session_factory, admin_init_data,
):
    async with session_factory() as session:
        user = await get_or_create_user(session, 987654, "Synthetic recipient")
        payout = await create_payout(session, actor_telegram_id=123, payload=_payout_payload())
        [recipient] = await add_recipients(session, payout, [user.id])
        payout.status = PayoutStatus.partially_failed.value
        recipient.status = RecipientStatus.failed.value
        recipient.failure_code = old_code
        recipient.failure_reason = "SYNTHETIC_OLD_ERROR"
        await session.commit()

    headers = {"X-Telegram-Init-Data": admin_init_data}
    url = f"/api/admin/payouts/{payout.id}/recipients"
    listing = await client.get(url, headers=headers)
    assert listing.status_code == 200
    [view] = listing.json()
    assert view["failure_code"] == "outcome_unknown"
    assert view["retry_not_before"] is None
    assert "SYNTHETIC_OLD_ERROR" not in listing.text
    retry = await client.post(f"{url}/{recipient.id}/retry", headers=headers)
    assert retry.status_code == 409
    assert "SYNTHETIC_OLD_ERROR" not in retry.text

    async with session_factory() as session:
        stored = await session.get(PayoutRecipient, recipient.id)
        assert stored.status == "failed"
        assert stored.failure_reason == "SYNTHETIC_OLD_ERROR"
