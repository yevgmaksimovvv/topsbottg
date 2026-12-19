"""Cross-component chat rollout tests on PostgreSQL with no Telegram network calls."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramRetryAfter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, GetFile, SendDocument, SendMessage, SendPhoto, SendVoice
from aiogram.types import File, Message, Update
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from topsbottg import bot as bot_module
from topsbottg.admin_events import PostgresAdminEvents
from topsbottg.api import create_app
from topsbottg.bot import (
    CHANGE_GROUP_BUTTON_TEXT,
    CHANGE_NAME_BUTTON_TEXT,
    CHANGE_PAYMENT_DETAILS_BUTTON_TEXT,
    CHAT_ENTRYPOINT_TEXT,
    MY_DATA_BUTTON_TEXT,
    build_router,
)
from topsbottg.chat_outbox import claim_chat_outbox
from topsbottg.fsm_storage import DatabaseFSMStorage
from topsbottg.main import create_bot_dispatcher
from topsbottg.models import (
    AdminGrant,
    Base,
    BotFSMState,
    BotSensitiveMessage,
    ChatAttachment,
    ChatMessage,
    ChatMessageOutbox,
    Conversation,
    ConversationRead,
    PaymentProfile,
    PayoutRecipient,
    PayoutStatus,
    RecipientStatus,
    User,
)
from topsbottg.services import (
    add_recipients,
    create_payout,
    get_or_create_user,
    save_payment_reply,
    upsert_payment_profile,
)
from topsbottg.worker import deliver_chat_outbox

PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 32 + b"\xff\xd9"
VOICE = b"OggS" + b"\x00" * 28 + b"OpusHead" + b"\x00" * 40
TOKEN = "123:FAKE-NO-REAL-TELEGRAM-API"


class FakeTelegramSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.api = SimpleNamespace(file_url=lambda token, path: f"https://fake.invalid/{path}")
        self.methods = []
        self.next_id = 5000
        self.fail_next_send: Exception | None = None
        self.download_calls = []
        self.get_file_calls = []

    async def make_request(self, bot: Bot, method, timeout=None):
        self.methods.append(method)
        if isinstance(method, GetFile):
            self.get_file_calls.append(method.file_id)
            return File(
                file_id=method.file_id, file_unique_id="unique-sandbox",
                file_path="documents/report.pdf", file_size=len(PDF),
            )
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, SendMessage) and self.fail_next_send is not None:
            error, self.fail_next_send = self.fail_next_send, None
            raise error

        self.next_id += 1
        payload = {
            "message_id": self.next_id,
            "date": int(datetime.now(UTC).timestamp()),
            "chat": {"id": int(getattr(method, "chat_id", 0)), "type": "private"},
            "from": {"id": 9000, "is_bot": True, "first_name": "Sandbox bot"},
        }
        if isinstance(method, SendMessage):
            payload["text"] = method.text
        elif isinstance(method, SendPhoto):
            assert Path(method.photo.path).is_file()
            payload["photo"] = [{
                "file_id": f"out-photo-{self.next_id}",
                "file_unique_id": f"unique-{self.next_id}",
                "width": 100, "height": 100, "file_size": 100,
            }]
        elif isinstance(method, SendDocument):
            assert Path(method.document.path).is_file()
            payload["document"] = {
                "file_id": f"out-document-{self.next_id}",
                "file_unique_id": f"unique-{self.next_id}",
                "file_name": "report.pdf",
                "mime_type": "application/pdf", "file_size": len(PDF),
            }
        elif isinstance(method, SendVoice):
            assert Path(method.voice.path).is_file()
            payload["voice"] = {
                "file_id": f"out-voice-{self.next_id}",
                "file_unique_id": f"unique-{self.next_id}",
                "duration": 3, "mime_type": "audio/ogg", "file_size": len(VOICE),
            }
        return Message.model_validate(payload, context={"bot": bot})

    async def stream_content(self, url, *args, **kwargs):
        self.download_calls.append(url)
        for fragment in (PDF[:9], PDF[9:]):
            yield fragment

    async def close(self):
        return None


@dataclass
class ChatStack:
    factory: async_sessionmaker
    settings: object
    app: object
    client: AsyncClient
    bot: Bot
    telegram: FakeTelegramSession

    def dispatcher(self, *, inbox: bool = True, entrypoint: bool = True):
        effective = self.settings.model_copy(update={
            "chat_inbox_enabled": inbox, "chat_entrypoint_enabled": entrypoint,
        })
        return create_bot_dispatcher(self.factory, effective)


@pytest.fixture
async def chat_stack(settings):
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL required")
    schema = f"ci_chat_rollout_{uuid4().hex}"
    admin_engine = create_async_engine(url)
    engine = None
    bot = None
    listener = None
    try:
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(
            url, connect_args={"server_settings": {"search_path": schema}},
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        enabled = settings.model_copy(update={
            "database_url": url, "chat_inbox_enabled": True, "chat_entrypoint_enabled": True,
        })
        broadcaster = PostgresAdminEvents(admin_engine)
        listener = asyncio.create_task(broadcaster.run())
        await asyncio.wait_for(broadcaster.ready.wait(), timeout=5)
        app = create_app(enabled, factory, broadcaster=broadcaster)
        fake = FakeTelegramSession()
        bot = Bot(TOKEN, session=fake)
        app.state.bot = bot
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield ChatStack(factory, enabled, app, client, bot, fake)
    finally:
        if listener is not None:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        if bot is not None:
            await bot.session.close()
        if engine is not None:
            await engine.dispose()
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin_engine.dispose()


async def register(stack: ChatStack, telegram_id: int) -> int:
    async with stack.factory() as session:
        user = await get_or_create_user(session, telegram_id, "Пользователь для чата")
        await session.commit()
        return user.id


async def grant(stack: ChatStack, telegram_id=555) -> None:
    async with stack.factory() as session:
        session.add(AdminGrant(
            telegram_id=telegram_id, granted_by_telegram_id=123,
            granted_at=datetime.now(UTC),
        ))
        await session.commit()


def headers(init_data: str, key: str | None = None) -> dict[str, str]:
    result = {"X-Telegram-Init-Data": init_data}
    if key is not None:
        result["Idempotency-Key"] = key
    return result


def update(
    bot: Bot, telegram_id: int, text_value: str | None, number: int,
    *, kind: str = "text", chat_type: str = "private", reply_to: int | None = None,
) -> Update:
    message = {
        "message_id": number,
        "date": int(datetime.now(UTC).timestamp()),
        "chat": {
            "id": telegram_id if chat_type == "private" else -100999,
            "type": chat_type,
        },
        "from": {"id": telegram_id, "is_bot": False, "first_name": "Sandbox"},
    }
    if kind == "text":
        message["text"] = text_value
    elif kind == "photo":
        message["photo"] = [
            {"file_id": "in-photo-low", "file_unique_id": "photo-low",
             "width": 20, "height": 20, "file_size": 20},
            {"file_id": "in-photo-hi", "file_unique_id": "photo-hi",
             "width": 100, "height": 100, "file_size": 150},
        ]
    elif kind == "document":
        message["document"] = {
            "file_id": "in-private-pdf", "file_unique_id": "private-pdf",
            "file_name": "report.pdf", "mime_type": "application/pdf", "file_size": len(PDF),
        }
    elif kind == "voice":
        message["voice"] = {
            "file_id": "in-private-voice", "file_unique_id": "voice-unique",
            "mime_type": "audio/ogg", "duration": 3, "file_size": len(VOICE),
        }
    if kind != "text" and text_value is not None:
        message["caption"] = text_value
    if reply_to is not None:
        message["reply_to_message"] = {
            "message_id": reply_to, "date": message["date"],
            "chat": message["chat"], "text": "Ранее",
        }
    return Update.model_validate(
        {"update_id": number, "message": message}, context={"bot": bot},
    )


async def _next_chat_event(events, timeout: float = 2):
    async with asyncio.timeout(timeout):
        while (item := await events.get())["event"] != "chat.changed":
            continue
        return item


def message_methods(stack: ChatStack, name: type = SendMessage) -> list:
    return [method for method in stack.telegram.methods if isinstance(method, name)]


async def feed(stack: ChatStack, dispatcher: Dispatcher, telegram_id: int, text_value: str | None,
               number: int, **kwargs) -> None:
    await dispatcher.feed_update(stack.bot, update(stack.bot, telegram_id, text_value, number, **kwargs))


@pytest.mark.postgres
async def test_pg_end_to_end_text_dispatcher_api_read_markers_and_worker_restart(
    chat_stack, admin_init_data, dynamic_admin_init_data,
):
    stack = chat_stack
    user_id = await register(stack, 71001)
    await grant(stack)
    events = stack.app.state.admin_events_broadcaster.subscribe()
    try:
        first = stack.dispatcher()
        await feed(stack, first, 71001, "/start", 1001)
        async with stack.factory() as session:
            assert (await session.scalar(select(BotFSMState))).inbox_trusted_after_start is True
        await feed(stack, first, 71001, "Первый вопрос", 1002)
        assert (await _next_chat_event(events))["event"] == "chat.changed"
        with pytest.raises(TimeoutError):
            await _next_chat_event(events, timeout=0.1)

        conversations = await stack.client.get(
            "/api/admin/conversations", headers=headers(admin_init_data),
        )
        assert conversations.status_code == 200, conversations.text
        conversations_data = conversations.json()
        assert len(conversations_data["items"]) == 1
        cid = conversations_data["items"][0]["id"]
        assert conversations_data["items"][0]["user"]["id"] == user_id
        assert conversations_data["items"][0]["unread_count"] == 1
        history_path = f"/api/admin/conversations/{cid}/messages"
        first_history = (await stack.client.get(history_path, headers=headers(admin_init_data))).json()
        assert len(first_history["items"]) == 1
        received_id = first_history["items"][0]["id"]
        assert first_history["items"][0]["text"] == "Первый вопрос"
        assert (await stack.client.get(
            f"/api/admin/conversations/{cid}/read",
            headers=headers(admin_init_data),
        )).status_code == 405

        own_read = await stack.client.post(
            f"/api/admin/conversations/{cid}/read",
            json={"last_read_message_id": received_id},
            headers=headers(admin_init_data),
        )
        assert own_read.status_code == 200 and own_read.json()["unread_count"] == 0
        other_summary = await stack.client.get(
            "/api/admin/conversations/summary", headers=headers(dynamic_admin_init_data),
        )
        assert other_summary.status_code == 200
        assert other_summary.json()["unread_count"] == 1
        other_read = await stack.client.post(
            f"/api/admin/conversations/{cid}/read",
            json={"last_read_message_id": received_id},
            headers=headers(dynamic_admin_init_data),
        )
        assert other_read.status_code == 200
        assert other_read.json()["unread_count"] == 0

        # Recreating the dispatcher must preserve persisted trust and read history.
        restarted = stack.dispatcher()
        await feed(stack, restarted, 71001, "Второй вопрос", 1003)
        await feed(stack, restarted, 71001, "Второй вопрос", 1003)
        assert (await _next_chat_event(events))["event"] == "chat.changed"
        with pytest.raises(TimeoutError):
            await _next_chat_event(events, timeout=0.1)
        other_unread = await stack.client.get(
            "/api/admin/conversations/summary", headers=headers(dynamic_admin_init_data),
        )
        assert other_unread.json()["unread_count"] == 1
        assert (await stack.client.get(
            "/api/admin/conversations/summary", headers=headers(admin_init_data),
        )).json()["unread_count"] == 1

        path = f"/api/admin/conversations/{cid}/messages"
        post = await stack.client.post(
            path, json={"text": "Ответ администратора", "reply_to_message_id": received_id},
            headers=headers(admin_init_data, "outgoing-once"),
        )
        assert post.status_code == 202, post.text
        outgoing_id = post.json()["message"]["id"]
        assert post.json()["message"]["delivery_status"] == "queued"
        repeated = await stack.client.post(
            path, json={"text": "Ответ администратора", "reply_to_message_id": received_id},
            headers=headers(admin_init_data, "outgoing-once"),
        )
        assert repeated.status_code == 202 and repeated.json()["message"]["id"] == outgoing_id
        conflict = await stack.client.post(
            path, json={"text": "Другое содержание", "reply_to_message_id": received_id},
            headers=headers(admin_init_data, "outgoing-once"),
        )
        assert conflict.status_code == 409
        await deliver_chat_outbox(stack.bot, stack.factory, stack.settings.chat_staging_dir)
        reply = message_methods(stack)[-1]
        assert reply.chat_id == 71001
        assert reply.text == "Ответ администратора"
        assert reply.reply_parameters.message_id == 1002
        await feed(stack, stack.dispatcher(), 71001, "Спасибо", 1004, reply_to=stack.telegram.next_id)
        messages = (await stack.client.get(path, headers=headers(dynamic_admin_init_data))).json()["items"]
        assert [m["direction"] for m in messages] == ["incoming", "incoming", "outgoing", "incoming"]
        assert messages[2]["id"] == outgoing_id and messages[2]["delivery_status"] == "sent"
        assert messages[3]["reply_to_telegram_message_id"] == stack.telegram.next_id
        async with stack.factory() as session:
            assert await session.scalar(select(func.count(Conversation.id))) == 1
            assert await session.scalar(select(func.count(ChatMessage.id))) == 4
            assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 1
            assert await session.scalar(select(func.count(ConversationRead.id))) == 2
            reply_row = await session.get(ChatMessage, messages[3]["id"])
            assert reply_row.source == "telegram_reply"
    finally:
        stack.app.state.admin_events_broadcaster.unsubscribe(events)


@pytest.mark.postgres
async def test_pg_media_history_download_and_upload_idempotency(
    chat_stack, admin_init_data, dynamic_admin_init_data,
):
    stack = chat_stack
    await register(stack, 71002)
    await grant(stack)
    dispatcher = stack.dispatcher()
    await feed(stack, dispatcher, 71002, "/start", 2001)
    for i, kind in enumerate(("photo", "document", "voice"), start=2002):
        await feed(stack, dispatcher, 71002, f"{kind} caption", i, kind=kind)
    async with stack.factory() as session:
        messages = (await session.scalars(select(ChatMessage).order_by(ChatMessage.id))).all()
        assert len(messages) == 3
        assert [m.kind for m in messages] == ["photo", "document", "voice"]
        assert all(m.conversation_id == messages[0].conversation_id for m in messages)
        cid = messages[0].conversation_id
        document_id = messages[1].id
        assert messages[1].attachment.telegram_file_id == "in-private-pdf"

    history_path = f"/api/admin/conversations/{cid}/messages"
    history = await stack.client.get(history_path, headers=headers(admin_init_data))
    assert history.status_code == 200
    assert [m["kind"] for m in history.json()["items"]] == ["photo", "document", "voice"]
    assert "in-private-pdf" not in history.text
    assert TOKEN not in history.text
    download = f"/api/admin/chat-messages/{document_id}/attachment"
    assert (await stack.client.get(download)).status_code == 401
    assert (await stack.client.get(download, headers=headers(dynamic_admin_init_data))).status_code == 200
    received = await stack.client.get(download, headers=headers(admin_init_data))
    assert received.status_code == 200 and received.content == PDF
    assert received.headers["cache-control"] == "no-store"
    assert received.headers["x-content-type-options"] == "nosniff"
    assert received.headers["content-type"] == "application/octet-stream"
    assert TOKEN not in str(received.headers)
    assert "fake.invalid" not in received.text
    assert stack.telegram.get_file_calls == ["in-private-pdf", "in-private-pdf"]

    uploads = [
        ("photo", "photo.jpg", JPEG, "image/jpeg"),
        ("document", "report.pdf", PDF, "application/pdf"),
        ("voice", "recording.ogg", VOICE, "audio/ogg"),
    ]
    outbound_ids = []
    for kind, filename, content, mime in uploads:
        key = f"upload-{kind}"
        route = f"/api/admin/conversations/{cid}/attachments"
        form = {"kind": kind, "caption": f"Reply {kind}"}
        files = {"file": (filename, content, mime)}
        response = await stack.client.post(
            route, data=form, files=files, headers=headers(admin_init_data, key),
        )
        assert response.status_code == 202, response.text
        message_id = response.json()["message"]["id"]
        outbound_ids.append(message_id)
        repeat = await stack.client.post(
            route, data=form, files=files, headers=headers(admin_init_data, key),
        )
        assert repeat.status_code == 202
        assert repeat.json()["message"]["id"] == message_id
        await deliver_chat_outbox(stack.bot, stack.factory, stack.settings.chat_staging_dir)

    assert len(message_methods(stack, SendPhoto)) == 1
    assert len(message_methods(stack, SendDocument)) == 1
    assert len(message_methods(stack, SendVoice)) == 1
    after = (await stack.client.get(history_path, headers=headers(admin_init_data))).json()
    assert len(after["items"]) == 6
    assert [m["delivery_status"] for m in after["items"][-3:]] == ["sent"] * 3
    assert "out-document-" not in str(after)
    async with stack.factory() as session:
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 3
        assert await session.scalar(select(func.count(ChatMessage.id))) == 6
        for mid in outbound_ids:
            attachment = await session.get(ChatAttachment, mid)
            assert attachment.available and attachment.staging_key is None
            assert attachment.telegram_file_id.startswith("out-")
    # Active database administrators may send; the same principal loses access after revocation.
    assert (await stack.client.get(
        history_path, headers=headers(dynamic_admin_init_data),
    )).status_code == 200
    admin_send = await stack.client.post(
        f"/api/admin/conversations/{cid}/messages",
        json={"text": "Ответ второго администратора"},
        headers=headers(dynamic_admin_init_data, "dynamic-admin-reply"),
    )
    assert admin_send.status_code == 202
    await deliver_chat_outbox(stack.bot, stack.factory, stack.settings.chat_staging_dir)
    assert (await stack.client.get(
        history_path, headers=headers(admin_init_data),
    )).json()["items"][-1]["delivery_status"] == "sent"

    async with stack.factory() as session:
        grant_row = await session.scalar(select(AdminGrant).where(AdminGrant.telegram_id == 555))
        grant_row.revoked_at = datetime.now(UTC)
        await session.commit()
    assert (await stack.client.get(history_path, headers=headers(dynamic_admin_init_data))).status_code == 403
    previous_downloads = len(stack.telegram.get_file_calls)
    assert (await stack.client.get(download, headers=headers(dynamic_admin_init_data))).status_code == 403
    assert len(stack.telegram.get_file_calls) == previous_downloads
    assert (await stack.client.post(
        f"/api/admin/conversations/{cid}/messages",
        json={"text": "Нельзя отправлять"},
        headers=headers(dynamic_admin_init_data, "revoked"),
    )).status_code == 403
    assert (await stack.client.post(
        f"/api/admin/conversations/{cid}/attachments",
        data={"kind": "document"},
        files={"file": ("report.pdf", PDF, "application/pdf")},
        headers=headers(dynamic_admin_init_data, "revoked-upload"),
    )).status_code == 403
    assert (await stack.client.get(download, headers=headers(admin_init_data))).status_code == 200

    # A new HTTP application instance sees the same committed messages and attachment bytes.
    reopened = create_app(stack.settings, stack.factory)
    reopened.state.bot = stack.bot
    async with AsyncClient(
        transport=ASGITransport(app=reopened), base_url="http://restarted",
    ) as fresh_client:
        saved = await fresh_client.get(history_path, headers=headers(admin_init_data))
        assert saved.status_code == 200
        assert len(saved.json()["items"]) == 7
        again = await fresh_client.get(download, headers=headers(admin_init_data))
        assert again.status_code == 200 and again.content == PDF


@pytest.mark.postgres
async def test_pg_legacy_memory_fsm_never_trusts_input_without_new_start(
    chat_stack, caplog,
):
    stack = chat_stack
    caplog.set_level(logging.INFO)
    await register(stack, 71003)
    old = Dispatcher(storage=MemoryStorage())
    old.include_router(build_router(stack.factory, stack.settings))
    await feed(stack, old, 71003, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3001)
    old_context = old.fsm.get_context(bot=stack.bot, chat_id=71003, user_id=71003)
    assert await old_context.get_state() == "RegistrationFSM:payment_details"
    async with stack.factory() as session:
        assert await session.scalar(select(func.count(BotFSMState.storage_key))) == 0

    new = stack.dispatcher()
    secret = "PRIVATE-PAYMENT-DETAIL-DO-NOT-LOG-51"
    events = stack.app.state.admin_events_broadcaster.subscribe()
    try:
        await feed(stack, new, 71003, secret, 3002)
        assert events.empty()
        async with stack.factory() as session:
            assert await session.scalar(select(func.count(ChatMessage.id))) == 0
            assert await session.scalar(select(func.count(BotFSMState.storage_key))) == 0

        # A post-migration FSM row from a button does not authorize chat capture.
        await feed(stack, new, 71003, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3003)
        async with stack.factory() as session:
            context = await session.scalar(select(BotFSMState))
            assert context is not None
            assert context.state == "RegistrationFSM:payment_details"
            assert context.inbox_trusted_after_start is False
        await feed(stack, new, 71003, secret, 3004)
        await feed(stack, stack.dispatcher(), 71003, "Текст без /start", 3005)
        async with stack.factory() as session:
            context = await session.scalar(select(BotFSMState))
            assert context is not None and context.state is None
            assert context.inbox_trusted_after_start is False
            assert await session.scalar(select(func.count(ChatMessage.id))) == 0
            assert await session.scalar(select(func.count(Conversation.id))) == 0
            assert await session.scalar(select(func.count(BotSensitiveMessage.telegram_message_id))) == 1
            profile = await session.scalar(select(PaymentProfile))
            assert profile.raw_payment_details == secret
        with pytest.raises(TimeoutError):
            await _next_chat_event(events, timeout=0.1)

        fresh = stack.dispatcher()
        await feed(stack, fresh, 71003, "/start", 3006)
        async with stack.factory() as session:
            context = await session.scalar(select(BotFSMState))
            assert context.inbox_trusted_after_start is True
        # Replayed payment update is rejected by the sensitive message marker.
        await feed(stack, stack.dispatcher(), 71003, secret, 3004)
        with pytest.raises(TimeoutError):
            await _next_chat_event(events, timeout=0.1)
        await feed(stack, fresh, 71003, "Безопасный вопрос", 3007)
        assert (await _next_chat_event(events))["event"] == "chat.changed"
        with pytest.raises(TimeoutError):
            await _next_chat_event(events, timeout=0.1)
        async with stack.factory() as session:
            rows = (await session.scalars(select(ChatMessage))).all()
            assert len(rows) == 1 and rows[0].text == "Безопасный вопрос"
    finally:
        stack.app.state.admin_events_broadcaster.unsubscribe(events)
    assert secret not in caplog.text


@pytest.mark.postgres
@pytest.mark.parametrize("inbox", [False, True])
async def test_pg_payment_commit_and_restart(chat_stack, inbox, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    stack = chat_stack
    telegram_id = 71007
    await register(stack, telegram_id)
    dispatcher = stack.dispatcher(inbox=inbox)
    await feed(stack, dispatcher, telegram_id, "/start", 3100)
    await feed(stack, dispatcher, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3101)
    assert "/cancel" in message_methods(stack)[-1].text
    await feed(stack, dispatcher, telegram_id, "/admin", 3102)
    await feed(stack, dispatcher, telegram_id, "/unknown_command", 3103)
    await feed(stack, dispatcher, telegram_id, CHAT_ENTRYPOINT_TEXT, 3104)
    assert "/cancel" in message_methods(stack)[-1].text

    commit = AsyncSession.commit
    save = bot_module.save_profile_and_snapshot

    async def mark_save_session(session, **kwargs):
        result = await save(session, **kwargs)
        session.info["test_profile_save"] = True
        return result

    monkeypatch.setattr(bot_module, "save_profile_and_snapshot", mark_save_session)

    async def interrupted_before_commit(session):
        if session.info.get("test_profile_save"):
            await session.flush()
            raise RuntimeError("interrupted before commit")
        await commit(session)

    async def interrupted_after_commit(session):
        await commit(session)
        if session.info.get("test_profile_save"):
            raise RuntimeError("interrupted after commit")

    sensitive_text = "SYNTHETIC-PAYMENT-DETAILS-3105"
    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", interrupted_before_commit)
        with pytest.raises(RuntimeError, match="interrupted before commit"):
            await feed(stack, dispatcher, telegram_id, sensitive_text, 3105)
    async with stack.factory() as session:
        assert await session.scalar(select(PaymentProfile)) is None
        assert await session.get(BotSensitiveMessage, (telegram_id, 3105)) is not None
        context = await session.scalar(select(BotFSMState))
        assert context.state == "RegistrationFSM:payment_details"
        assert context.data["pending_message_id"] == 3105
        assert context.data["opened_by_message_id"] == 3101

    restarted = stack.dispatcher(inbox=inbox)
    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", interrupted_after_commit)
        with pytest.raises(RuntimeError, match="interrupted after commit"):
            await feed(stack, restarted, telegram_id, sensitive_text, 3105)
    async with stack.factory() as session:
        profile = await session.scalar(select(PaymentProfile))
        revision = profile.details_revision
        assert profile.raw_payment_details == sensitive_text
        assert await session.get(BotSensitiveMessage, (telegram_id, 3105)) is not None
        context = await session.scalar(select(BotFSMState))
        assert context.state is None
        assert context.data == {}
        assert context.inbox_trusted_after_start is True

    restarted = stack.dispatcher(inbox=inbox)
    await feed(stack, restarted, telegram_id, sensitive_text, 3105)
    await feed(stack, restarted, telegram_id, "Сохранилось?", 3106)
    await feed(stack, restarted, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3107)
    await feed(stack, restarted, telegram_id, sensitive_text, 3105)
    async with stack.factory() as session:
        assert (await session.scalar(select(BotFSMState))).state == "RegistrationFSM:payment_details"
    await feed(stack, restarted, telegram_id, "/cancel", 3108)
    assert message_methods(stack)[-1].text == "Ввод платёжных данных отменён."
    await feed(stack, restarted, telegram_id, "Вопрос после отмены", 3109)
    await feed(stack, restarted, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3110)
    await feed(stack, restarted, telegram_id, "/start", 3111)
    await feed(stack, restarted, telegram_id, "Вопрос после /start", 3112)

    async with stack.factory() as session:
        profile = await session.scalar(select(PaymentProfile))
        assert profile.raw_payment_details == sensitive_text
        assert profile.details_revision == revision
        assert await session.scalar(select(func.count(BotSensitiveMessage.telegram_message_id))) == 1
        context = await session.scalar(select(BotFSMState))
        assert context.state is None
        assert context.data == {}
        messages = (await session.scalars(select(ChatMessage).order_by(ChatMessage.id))).all()
        assert [message.text for message in messages] == (
            ["Сохранилось?", "Вопрос после отмены", "Вопрос после /start"] if inbox else []
        )

    await feed(stack, restarted, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3113)
    await feed(stack, restarted, telegram_id, "SYNTHETIC-NEW-PAYMENT-DETAILS-3114", 3114)
    async with stack.factory() as session:
        profile = await session.scalar(select(PaymentProfile))
        assert profile.details_revision != revision
        assert profile.raw_payment_details == "SYNTHETIC-NEW-PAYMENT-DETAILS-3114"
        assert (await session.scalar(select(BotFSMState))).state is None
        assert await session.scalar(select(func.count(BotSensitiveMessage.telegram_message_id))) == 2
    assert sensitive_text not in caplog.text


@pytest.mark.postgres
@pytest.mark.parametrize("interrupt_with", ["/cancel", "/start"])
async def test_pg_rolled_back_input_stays_sensitive_after_interruption(chat_stack, monkeypatch, interrupt_with):
    stack = chat_stack
    telegram_id = 71008
    await register(stack, telegram_id)
    dispatcher = stack.dispatcher()
    await feed(stack, dispatcher, telegram_id, "/start", 3200)
    await feed(stack, dispatcher, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3201)
    sensitive_text = "SYNTHETIC-ROLLED-BACK-INPUT"
    save = bot_module.save_profile_and_snapshot

    async def interrupted_save(session, **kwargs):
        await save(session, **kwargs)
        await session.flush()
        raise RuntimeError("save rolled back")

    with monkeypatch.context() as patch:
        patch.setattr(bot_module, "save_profile_and_snapshot", interrupted_save)
        with pytest.raises(RuntimeError, match="save rolled back"):
            await feed(stack, dispatcher, telegram_id, sensitive_text, 3202)

    await feed(stack, dispatcher, telegram_id, interrupt_with, 3203)
    restarted = stack.dispatcher()
    await feed(stack, restarted, telegram_id, sensitive_text, 3202)
    await feed(stack, restarted, telegram_id, "Вопрос после отмены", 3204)
    await feed(stack, restarted, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3205)
    if interrupt_with == "/cancel":
        await feed(stack, restarted, telegram_id, "/cancel", 3203)
    await feed(stack, restarted, telegram_id, sensitive_text, 3202)

    async with stack.factory() as session:
        assert await session.scalar(select(PaymentProfile)) is None
        assert await session.get(BotSensitiveMessage, (telegram_id, 3202)) is not None
        context = await session.scalar(select(BotFSMState))
        assert context.state == "RegistrationFSM:payment_details"
        assert context.data["opened_by_message_id"] == 3205
        messages = (await session.scalars(select(ChatMessage))).all()
        assert [message.text for message in messages] == ["Вопрос после отмены"]


@pytest.mark.postgres
@pytest.mark.parametrize("stale_id", [3302, 3305])
async def test_pg_inflight_payment_cannot_close_replacement_step(chat_stack, monkeypatch, stale_id):
    stack = chat_stack
    telegram_id = 71009
    await register(stack, telegram_id)
    first, second = stack.dispatcher(), stack.dispatcher()
    await feed(stack, first, telegram_id, "/start", 3300)
    await feed(stack, first, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3301)
    sensitive_text = "SYNTHETIC-STALE-FORM-INPUT"
    paused = asyncio.Event()
    release = asyncio.Event()
    lock = DatabaseFSMStorage.lock_state

    async def pause_before_old_storage_lock(storage, session, key):
        if storage is first.storage and not paused.is_set():
            paused.set()
            await release.wait()
        return await lock(storage, session, key)

    monkeypatch.setattr(DatabaseFSMStorage, "lock_state", pause_before_old_storage_lock)

    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        tasks.create_task(feed(stack, first, telegram_id, sensitive_text, stale_id))
        await paused.wait()
        await feed(stack, second, telegram_id, "/cancel", 3303)
        # The marker is absent until the old handler gets the lock. A replay older than
        # the cancel command is already rejected by the persisted message boundary.
        if stale_id < 3303:
            await feed(stack, second, telegram_id, sensitive_text, stale_id)
        await feed(stack, second, telegram_id, "Платёжные данные", 3304)
        release.set()

    async with stack.factory() as session:
        assert await session.scalar(select(PaymentProfile)) is None
        assert await session.scalar(select(ChatMessage)) is None
        context = await session.scalar(select(BotFSMState))
        assert context.state == "RegistrationFSM:payment_details"
        assert context.data["opened_by_message_id"] == 3304
        assert "confirm_active_recipient" not in context.data

    await feed(stack, second, telegram_id, "SYNTHETIC-CURRENT-FORM-INPUT", 3306)
    async with stack.factory() as session:
        assert (await session.scalar(select(PaymentProfile))).raw_payment_details == "SYNTHETIC-CURRENT-FORM-INPUT"


@pytest.mark.postgres
@pytest.mark.parametrize("inbox,entrypoint", [
    (False, False), (False, True), (True, False), (True, True),
])
async def test_pg_flag_matrix_requires_start_for_inbox_and_both_flags_for_button(
    chat_stack, inbox, entrypoint,
):
    stack = chat_stack
    await register(stack, 71004)
    dispatcher = stack.dispatcher(inbox=inbox, entrypoint=entrypoint)
    await feed(stack, dispatcher, 71004, "До /start", 4001)
    async with stack.factory() as session:
        assert await session.scalar(select(func.count(ChatMessage.id))) == 0
    await feed(stack, dispatcher, 71004, "/start", 4002)
    markup = message_methods(stack)[-1].reply_markup
    button_texts = [button.text for row in markup.keyboard for button in row]
    assert (CHAT_ENTRYPOINT_TEXT in button_texts) is (inbox and entrypoint)
    if inbox and entrypoint:
        await feed(stack, dispatcher, 71004, CHAT_ENTRYPOINT_TEXT, 4003)
        assert message_methods(stack)[-1].text == "Напишите сообщение администратору."
        async with stack.factory() as session:
            assert await session.scalar(select(func.count(ChatMessage.id))) == 0

    await feed(stack, dispatcher, 71004, "Тестовый вопрос", 4004)
    async with stack.factory() as session:
        messages = (await session.scalars(select(ChatMessage))).all()
        assert len(messages) == int(inbox)
        if inbox:
            assert messages[0].text == "Тестовый вопрос"
        context = await session.scalar(select(BotFSMState))
        assert context.inbox_trusted_after_start is True


def callback_update(
    bot: Bot, telegram_id: int, recipient_id: int, number: int, *, message_id: int | None = None,
) -> Update:
    return Update.model_validate({
        "update_id": number,
        "callback_query": {
            "id": f"callback-{number}",
            "from": {"id": telegram_id, "first_name": "Sandbox", "is_bot": False},
            "chat_instance": "sandbox",
            "message": {
                "message_id": message_id if message_id is not None else 8000 + number,
                "date": int(datetime.now(UTC).timestamp()),
                "chat": {"id": telegram_id, "type": "private"},
                "from": {"id": 9000, "first_name": "Bot", "is_bot": True},
                "text": "Заполнить платёжные данные",
            },
            "data": f"fill_payment:{recipient_id}",
        },
    }, context={"bot": bot})


@pytest.mark.postgres
@pytest.mark.parametrize(
    "old_action", ["/start", "Платёжные данные", CHANGE_NAME_BUTTON_TEXT, CHANGE_GROUP_BUTTON_TEXT],
)
async def test_pg_stale_message_action_cannot_replace_payment_step(chat_stack, old_action):
    stack = chat_stack
    telegram_id = 71010
    await register(stack, telegram_id)
    dispatcher = stack.dispatcher()
    await feed(stack, dispatcher, telegram_id, "/start", 3400)
    old_update = update(stack.bot, telegram_id, old_action, 3401)
    await dispatcher.feed_update(stack.bot, old_update)
    if old_action == "Платёжные данные":
        await feed(stack, dispatcher, telegram_id, "/cancel", 3402)
    elif old_action in (CHANGE_NAME_BUTTON_TEXT, CHANGE_GROUP_BUTTON_TEXT):
        await feed(stack, dispatcher, telegram_id, "/start", 3402)
    await feed(stack, dispatcher, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3403)
    async with stack.factory() as session:
        data = (await session.scalar(select(BotFSMState))).data

    restarted = stack.dispatcher()
    await restarted.feed_update(stack.bot, old_update)
    async with stack.factory() as session:
        row = await session.scalar(select(BotFSMState))
        assert row.state == "RegistrationFSM:payment_details"
        assert row.data == data
        assert row.data["confirm_active_recipient"] is False
    await feed(stack, restarted, telegram_id, "SYNTHETIC-CURRENT-FORM-3404", 3404)
    async with stack.factory() as session:
        assert (await session.scalar(select(PaymentProfile))).raw_payment_details == "SYNTHETIC-CURRENT-FORM-3404"
        assert await session.scalar(select(ChatMessage)) is None

    await feed(stack, restarted, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3405)
    await feed(stack, restarted, telegram_id, "/start", 3406)
    async with stack.factory() as session:
        assert (await session.scalar(select(BotFSMState))).state is None


@pytest.mark.postgres
@pytest.mark.parametrize(
    "local_gap, accepted",
    [
        (timedelta(days=6, microseconds=-1), False),
        (timedelta(days=6), True),
        (timedelta(days=6, hours=4), True),
    ],
)
async def test_pg_fresh_start_at_update_counter_reset_boundary(chat_stack, monkeypatch, local_gap, accepted):
    from topsbottg import fsm_storage

    frozen_now = datetime(2026, 12, 19, 12, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_now if tz is not None else frozen_now.replace(tzinfo=None)

    monkeypatch.setattr(fsm_storage, "datetime", FrozenDateTime)
    stack = chat_stack
    telegram_id = 71012
    await register(stack, telegram_id)
    dispatcher = stack.dispatcher()
    old_start = update(stack.bot, telegram_id, "/start", 3600)
    await dispatcher.feed_update(stack.bot, old_start)
    await feed(stack, dispatcher, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3601)
    async with stack.factory() as session:
        row = await session.scalar(select(BotFSMState))
        row.last_payment_update_at = frozen_now - local_gap
        await session.commit()

    restarted = stack.dispatcher()
    await restarted.feed_update(stack.bot, old_start)
    new_start = update(stack.bot, telegram_id, "/start", 3602).model_copy(update={"update_id": 5})
    await restarted.feed_update(stack.bot, new_start)
    async with stack.factory() as session:
        row = await session.scalar(select(BotFSMState))
        assert row.state == (None if accepted else "RegistrationFSM:payment_details")
        assert row.payment_message_floor == (3602 if accepted else 3601)
        assert row.last_payment_update_id == (5 if accepted else 3601)


@pytest.mark.postgres
async def test_pg_callback_replay_cannot_confirm_payment_from_profile_form(chat_stack):
    stack = chat_stack
    telegram_id = 71011
    user_id = await register(stack, telegram_id)
    async with stack.factory() as session:
        payout = await create_payout(session, actor_telegram_id=123, payload={
            "period_start_day": 1, "period_start_month": 11,
            "period_end_day": 30, "period_end_month": 11,
            "message_template": None,
        })
        payout.status = PayoutStatus.sending.value
        [recipient] = await add_recipients(session, payout, [user_id])
        recipient.status = RecipientStatus.sent.value
        await session.commit()
        recipient_id = recipient.id

    dispatcher = stack.dispatcher()
    await feed(stack, dispatcher, telegram_id, "/start", 3500)
    old_callback = callback_update(stack.bot, telegram_id, recipient_id, 3501, message_id=30)
    await dispatcher.feed_update(stack.bot, old_callback)
    await feed(stack, dispatcher, telegram_id, "/cancel", 3502)
    await feed(stack, dispatcher, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3504)
    async with stack.factory() as session:
        general_form = (await session.scalar(select(BotFSMState))).data

    restarted = stack.dispatcher()
    await restarted.feed_update(stack.bot, old_callback)
    late_callback = callback_update(stack.bot, telegram_id, recipient_id, 3503, message_id=30)
    await restarted.feed_update(stack.bot, late_callback)
    async with stack.factory() as session:
        row = await session.scalar(select(BotFSMState))
        assert row.data == general_form
        assert row.data["confirm_active_recipient"] is False

    await feed(stack, restarted, telegram_id, "SYNTHETIC-PROFILE-ONLY-3505", 3505)
    async with stack.factory() as session:
        recipient = await session.get(PayoutRecipient, recipient_id)
        assert recipient.status == RecipientStatus.sent.value
        assert recipient.payment_profile_snapshot is None
        row = await session.scalar(select(BotFSMState))
        row.last_payment_update_at -= timedelta(days=6)
        await session.commit()

    # Telegram may restart update numbering after a week without updates.
    new_start = update(stack.bot, telegram_id, "/start", 3506).model_copy(update={"update_id": 5})
    await restarted.feed_update(stack.bot, new_start)
    async with stack.factory() as session:
        assert (await session.scalar(select(BotFSMState))).last_payment_update_id == 5

    await restarted.feed_update(stack.bot, old_callback)
    await restarted.feed_update(stack.bot, late_callback)
    async with stack.factory() as session:
        assert (await session.scalar(select(BotFSMState))).state is None

    new_callback = callback_update(stack.bot, telegram_id, recipient_id, 6, message_id=30)
    await restarted.feed_update(stack.bot, new_callback)
    new_details = update(stack.bot, telegram_id, "SYNTHETIC-PAYOUT-DETAILS-3507", 3507)
    await restarted.feed_update(stack.bot, new_details.model_copy(update={"update_id": 7}))
    async with stack.factory() as session:
        recipient = await session.get(PayoutRecipient, recipient_id)
        assert recipient.status == RecipientStatus.payment_received.value
        assert recipient.payment_profile_snapshot["raw_payment_details"] == "SYNTHETIC-PAYOUT-DETAILS-3507"


@pytest.mark.postgres
@pytest.mark.parametrize("payout_form", [False, True], ids=["profile-form", "payout-form"])
async def test_pg_payment_details_refresh_open_snapshots_and_preserve_history(chat_stack, admin_init_data, payout_form):
    stack = chat_stack
    telegram_id = 71013
    user_id = await register(stack, telegram_id)
    old_details = "synthetic original profile"
    new_details = "synthetic updated profile"
    old_timestamp = datetime(2026, 9, 1, tzinfo=UTC)
    payouts = {}
    async with stack.factory.begin() as session:
        user = await session.get(User, user_id)
        assert user is not None
        await upsert_payment_profile(session, user, old_details)
        for month, status, recipient_status in [
            (9, PayoutStatus.sent, RecipientStatus.payment_received),
            (10, PayoutStatus.partially_failed, RecipientStatus.payment_received),
            (11, PayoutStatus.sending, RecipientStatus.payment_required),
            (12, PayoutStatus.sent, RecipientStatus.sent),
            (5, PayoutStatus.sent, RecipientStatus.paid),
            (6, PayoutStatus.cancelled, RecipientStatus.payment_received),
            (7, PayoutStatus.completed, RecipientStatus.payment_received),
        ]:
            payout = await create_payout(session, actor_telegram_id=123, payload={
                "period_start_day": 1, "period_start_month": month,
                "period_end_day": 7, "period_end_month": month,
            })
            [recipient] = await add_recipients(session, payout, [user_id])
            payout.status = status.value
            recipient.status = recipient_status.value
            if recipient_status in {RecipientStatus.payment_received, RecipientStatus.paid}:
                await save_payment_reply(session, recipient, old_details)
                recipient.payment_profile_snapshot = {"raw_payment_details": old_details}
                recipient.payment_snapshot_version = 1
                recipient.payment_snapshot_updated_at = old_timestamp
            if recipient_status == RecipientStatus.paid:
                recipient.paid_at = old_timestamp
                recipient.paid_by_admin_id = 123
            payouts[month] = (payout.id, recipient.id)

    async def read_history():
        result = {}
        for month, (payout_id, _) in payouts.items():
            response = await stack.client.get(
                f"/api/admin/payouts/{payout_id}/recipients", headers=headers(admin_init_data),
            )
            assert response.status_code == 200
            [result[month]] = response.json()
        return result

    async def open_form(dispatcher, number):
        if payout_form:
            await dispatcher.feed_update(stack.bot, callback_update(stack.bot, telegram_id, payouts[11][1], number))
        else:
            await feed(stack, dispatcher, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, number)

    before = await read_history()
    dispatcher = stack.dispatcher()
    await feed(stack, dispatcher, telegram_id, "/start", 3700)
    await open_form(dispatcher, 3701)
    await feed(stack, dispatcher, telegram_id, "/cancel", 3702)
    assert message_methods(stack)[-1].text == "Ввод платёжных данных отменён."
    assert await read_history() == before
    async with stack.factory() as session:
        assert (await session.scalar(select(PaymentProfile))).raw_payment_details == old_details

    await open_form(dispatcher, 3703)
    details_update = update(stack.bot, telegram_id, new_details, 3704)
    messages = len(message_methods(stack))
    await dispatcher.feed_update(stack.bot, details_update)
    assert [method.text for method in message_methods(stack)[messages:]] == ["Платёжные данные сохранены."]
    saved = await read_history()
    for month in (5, 6, 7, 12):
        assert saved[month] == before[month]
    for month in (9, 10):
        refreshed = saved[month]
        assert refreshed["payment_snapshot_updated_at"] != before[month]["payment_snapshot_updated_at"]
        assert refreshed == {
            **before[month],
            "payment_profile_snapshot": {"raw_payment_details": new_details},
            "payment_snapshot_version": 2,
            "payment_snapshot_updated_at": refreshed["payment_snapshot_updated_at"],
        }
    if payout_form:
        assert saved[11]["status"] == RecipientStatus.payment_received.value
        assert saved[11]["payment_profile_snapshot"] == {"raw_payment_details": new_details}
        assert saved[11]["payment_snapshot_version"] == 1
        assert saved[11]["replied_at"] is not None
    else:
        assert saved[11] == before[11]

    restarted = stack.dispatcher()
    messages = len(message_methods(stack))
    await restarted.feed_update(stack.bot, details_update)
    assert len(message_methods(stack)) == messages
    await feed(stack, restarted, telegram_id, CHANGE_PAYMENT_DETAILS_BUTTON_TEXT, 3705)
    await feed(stack, restarted, telegram_id, new_details, 3706)
    assert await read_history() == saved
    async with stack.factory() as session:
        assert (await session.scalar(select(PaymentProfile))).raw_payment_details == new_details
        assert await session.scalar(select(func.count(BotSensitiveMessage.telegram_message_id))) == 2
        assert await session.scalar(select(ChatMessage)) is None


@pytest.mark.postgres
async def test_pg_registration_edit_payout_callback_and_commands_never_enter_inbox(
    chat_stack, caplog,
):
    stack = chat_stack
    caplog.set_level(logging.INFO)
    dispatcher = stack.dispatcher()
    await feed(stack, dispatcher, 71005, "/start", 5001)
    await feed(stack, dispatcher, 71005, "Иванов Иван Иванович", 5002)
    await feed(stack, dispatcher, 71005, "М3О-207СВ-25", 5003)
    await feed(stack, dispatcher, 71005, "Заполнить позже", 5004)
    await feed(stack, dispatcher, 71005, CHANGE_NAME_BUTTON_TEXT, 5005)
    await feed(stack, dispatcher, 71005, "Петров Пётр Петрович", 5006)
    await feed(stack, dispatcher, 71005, CHANGE_GROUP_BUTTON_TEXT, 5007)
    await feed(stack, dispatcher, 71005, "М3О-107СВ-26", 5008)
    await feed(stack, dispatcher, 71005, "/admin", 5009)
    await feed(stack, dispatcher, 71005, "/unknown_command", 5010)
    await feed(stack, dispatcher, 71005, MY_DATA_BUTTON_TEXT, 5011)
    await feed(stack, dispatcher, 71005, "Текст группы", 5012, chat_type="supergroup")
    async with stack.factory() as session:
        user = await session.scalar(select(User).where(User.telegram_id == 71005))
        assert user.full_name == "Петров Пётр Петрович"
        assert user.registration_completed_at is not None
        assert await session.scalar(select(func.count(ChatMessage.id))) == 0
        payout = await create_payout(session, actor_telegram_id=123, payload={
            "period_start_day": 1, "period_start_month": 11,
            "period_end_day": 30, "period_end_month": 11,
            "message_template": None,
        })
        payout.status = PayoutStatus.sending.value
        [recipient] = await add_recipients(session, payout, [user.id])
        recipient.status = RecipientStatus.sent.value
        await session.commit()
        recipient_id = recipient.id

    await dispatcher.feed_update(stack.bot, callback_update(stack.bot, 71005, recipient_id, 5013))
    assert any(isinstance(method, AnswerCallbackQuery) for method in stack.telegram.methods)
    payment_secret = "REDACT-BANK-DETAILS-TEST-51"
    await feed(stack, dispatcher, 71005, payment_secret, 5014)
    await feed(stack, dispatcher, 71005, "Обычный вопрос после платежа", 5015)
    async with stack.factory() as session:
        profile = await session.scalar(select(PaymentProfile))
        assert profile.raw_payment_details == payment_secret
        recipient = await session.get(PayoutRecipient, recipient_id)
        assert recipient.status == RecipientStatus.payment_received.value
        messages = (await session.scalars(select(ChatMessage))).all()
        assert len(messages) == 1
        assert messages[0].text == "Обычный вопрос после платежа"
        assert await session.scalar(select(func.count(BotSensitiveMessage.telegram_message_id))) == 1
    assert payment_secret not in caplog.text


@pytest.mark.postgres
async def test_pg_worker_retries_429_and_recovers_lease_after_restart(
    chat_stack, admin_init_data,
):
    stack = chat_stack
    await register(stack, 71006)
    dispatcher = stack.dispatcher()
    await feed(stack, dispatcher, 71006, "/start", 6001)
    await feed(stack, dispatcher, 71006, "Обращение", 6002)
    async with stack.factory() as session:
        cid = (await session.scalar(select(Conversation))).id
    path = f"/api/admin/conversations/{cid}/messages"
    payload = {"text": "Ответ после ограничений"}
    result = await stack.client.post(
        path, json=payload, headers=headers(admin_init_data, "retry-429"),
    )
    assert result.status_code == 202
    outgoing_id = result.json()["message"]["id"]
    stack.telegram.fail_next_send = TelegramRetryAfter(
        method=SendMessage(chat_id=71006, text=payload["text"]),
        message="Too Many Requests", retry_after=3,
    )
    await deliver_chat_outbox(stack.bot, stack.factory, stack.settings.chat_staging_dir)
    async with stack.factory() as session:
        job = await session.scalar(select(ChatMessageOutbox))
        assert job.status == "queued" and job.error_code == "rate_limited"
        assert job.attempts == 1
        assert job.retry_at is not None
        assert job.retry_at.replace(tzinfo=UTC) > datetime.now(UTC)

    # Restart with a different Bot/session object but the same PostgreSQL schema.
    next_session = FakeTelegramSession()
    next_bot = Bot(TOKEN, session=next_session)
    try:
        await deliver_chat_outbox(next_bot, stack.factory, stack.settings.chat_staging_dir)
        assert not any(isinstance(method, SendMessage) for method in next_session.methods)
        async with stack.factory() as session:
            job = await session.scalar(select(ChatMessageOutbox))
            job.retry_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        await deliver_chat_outbox(next_bot, stack.factory, stack.settings.chat_staging_dir)
        assert len([method for method in next_session.methods if isinstance(method, SendMessage)]) == 1
    finally:
        await next_bot.session.close()
    async with stack.factory() as session:
        job = await session.scalar(select(ChatMessageOutbox))
        assert job.status == "sent" and job.attempts == 2
        assert job.message_id == outgoing_id
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 1
        assert await session.scalar(select(func.count(ChatMessage.id))) == 2

    # Telegram accepted a separate message, but the worker died before settlement.
    another = await stack.client.post(
        path, json={"text": "Неоднозначная доставка"},
        headers=headers(admin_init_data, "ambiguous"),
    )
    assert another.status_code == 202
    async with stack.factory() as session:
        [claim] = await claim_chat_outbox(session)
        await session.commit()
    await stack.bot.send_message(71006, "Неоднозначная доставка")
    async with stack.factory() as session:
        row = await session.get(ChatMessageOutbox, claim.id)
        row.claimed_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    await deliver_chat_outbox(stack.bot, stack.factory, stack.settings.chat_staging_dir)
    async with stack.factory() as session:
        row = await session.get(ChatMessageOutbox, claim.id)
        assert row.status == "sent" and row.attempts == 2
        assert row.message_id == another.json()["message"]["id"]
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 2
    assert len([
        method for method in stack.telegram.methods
        if isinstance(method, SendMessage) and method.text == "Неоднозначная доставка"
    ]) == 2
