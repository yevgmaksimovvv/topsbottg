from __future__ import annotations

import asyncio

import pytest
from aiogram.types import InlineKeyboardMarkup

from topsbottg.constants import MAX_PAYOUT_MESSAGE_LENGTH
from topsbottg.models import PaymentProfile, PayoutRecipient, PayoutStatus, RecipientStatus
from topsbottg.payout_notice import MAX_TELEGRAM_MESSAGE_LENGTH, build_payout_notice
from topsbottg.services import (
    add_recipients,
    create_payout,
    get_admin_events_broadcaster,
    get_or_create_user,
    upsert_payment_profile,
)
from topsbottg.worker import process_recipient, run_worker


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
        assert "unknown_field" in failed.failure_reason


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
        assert "4096-character limit" in failed.failure_reason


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
