"""Admin uploads: validation, idempotency and durable media delivery."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from topsbottg.attachment_staging import (
    ORPHAN_TTL,
    cleanup_staging,
    staging_path,
)
from topsbottg.chat_outbox import CHAT_MEDIA_CLAIM_LEASE, CHAT_MEDIA_SEND_TIMEOUT_SECONDS, claim_chat_outbox
from topsbottg.conversations import record_incoming_message
from topsbottg.models import (
    AdminGrant,
    ChatAttachment,
    ChatMessage,
    ChatMessageOutbox,
    Conversation,
    Payout,
    PayoutRecipient,
    PayoutStatus,
    RecipientStatus,
    User,
)
from topsbottg.services import add_recipients, create_payout, get_or_create_user
from topsbottg.worker import deliver_chat_outbox, run_worker

PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 32 + b"\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40
VOICE = (Path(__file__).parent / "fixtures" / "short-silence.ogg").read_bytes()


async def _conversation(factory, telegram_id=84501):
    async with factory() as session:
        user = User(
            telegram_id=telegram_id, full_name="Получатель",
            registration_completed_at=datetime.now(UTC),
        )
        session.add(user)
        await session.flush()
        conversation = Conversation(user_id=user.id)
        session.add(conversation)
        await session.commit()
        return conversation.id, telegram_id


class FakeMediaBot:
    def __init__(self):
        self.calls = []
        self.next_id = 1000

    async def _send(self, kind, chat_id, media, **kwargs):
        assert Path(media.path).is_file()
        self.calls.append((kind, chat_id, media.filename, kwargs))
        self.next_id += 1
        file = SimpleNamespace(file_id=f"private-file-{self.next_id}", file_unique_id=f"unique-{self.next_id}")
        return SimpleNamespace(
            message_id=self.next_id,
            photo=[file] if kind == "photo" else [],
            document=file if kind == "document" else None,
            voice=file if kind == "voice" else None,
        )

    async def send_photo(self, chat_id, photo, **kwargs):
        return await self._send("photo", chat_id, photo, **kwargs)

    async def send_document(self, chat_id, document, **kwargs):
        return await self._send("document", chat_id, document, **kwargs)

    async def send_voice(self, chat_id, voice, **kwargs):
        return await self._send("voice", chat_id, voice, **kwargs)


@pytest.mark.asyncio
async def test_document_upload_reply_and_worker_cleanup(client, settings, session_factory, admin_init_data):
    cid, telegram_id = await _conversation(session_factory)
    async with session_factory() as session:
        reply, _ = await record_incoming_message(
            session, conversation_id=cid, telegram_chat_id=telegram_id,
            telegram_message_id=53, text="Вопрос",
        )
        await session.commit()
        reply_id = reply.id
        payout_count = await session.scalar(select(func.count(Payout.id)))

    url = f"/api/admin/conversations/{cid}/attachments"
    headers = {"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "doc-key"}
    data = {"kind": "document", "caption": "Подпись", "reply_to_message_id": str(reply_id)}
    files = {"file": ("report.pdf", PDF, "application/pdf")}
    response = await client.post(url, headers=headers, data=data, files=files)
    assert response.status_code == 202, response.text
    outgoing = response.json()["message"]
    assert outgoing["direction"] == "outgoing"
    assert outgoing["kind"] == "document"
    assert outgoing["caption"] == "Подпись"
    assert outgoing["text"] is None
    assert outgoing["delivery_status"] == "queued"
    assert outgoing["attachment"] == {
        "kind": "document", "filename": "report.pdf", "size": len(PDF),
        "mime_type": "application/pdf", "duration": None,
        "width": None, "height": None, "available": False,
    }
    async with session_factory() as session:
        attachment = await session.get(ChatAttachment, outgoing["id"])
        assert attachment.staging_key is not None
        stage = staging_path(settings.chat_staging_dir, attachment.staging_key)
        assert stage.read_bytes() == PDF
        assert attachment.telegram_file_id is None

    # The filesystem path survives a new worker instance and database session.
    bot = FakeMediaBot()
    await deliver_chat_outbox(bot, session_factory, settings.chat_staging_dir)
    assert bot.calls == [("document", telegram_id, "report.pdf", {
        "caption": "Подпись",
        "reply_parameters": bot.calls[0][3]["reply_parameters"],
        "request_timeout": 300,
    })]
    assert bot.calls[0][3]["reply_parameters"].message_id == 53
    assert not stage.exists()
    async with session_factory() as session:
        attachment = await session.get(ChatAttachment, outgoing["id"])
        message = await session.get(ChatMessage, outgoing["id"])
        row = await session.scalar(select(ChatMessageOutbox))
        assert attachment.available and attachment.telegram_file_id == "private-file-1001"
        assert message.telegram_message_id == row.telegram_message_id == 1001
        assert row.status == "sent" and row.attempts == 1
        assert attachment.staging_key is None
        assert await session.scalar(select(func.count(Payout.id))) == payout_count
    history = await client.get(f"/api/admin/conversations/{cid}/messages", headers=headers)
    result = history.json()["items"][-1]
    assert result["delivery_status"] == "sent" and result["attachment"]["available"] is True
    assert "private-file-1001" not in history.text

    repeat = await client.post(url, headers=headers, data=data, files=files)
    assert repeat.status_code == 202
    assert repeat.json()["message"]["id"] == outgoing["id"]
    assert (await client.post(url, headers=headers, data=data, files={
        "file": ("report.pdf", PDF + b"modified", "application/pdf"),
    })).status_code == 409
    async with session_factory() as session:
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [19_999_999, 20_000_000, 20_000_001, 20_971_520, 20_971_521])
async def test_document_size_before_queue_and_through_both_downloads(
    size, client, app, session_factory, settings, admin_init_data,
):
    from test_chat_attachments import MockBot

    cid, _ = await _conversation(session_factory)
    headers = {"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "document-boundary"}
    body = PDF + b"x" * (size - len(PDF))
    response = await client.post(
        f"/api/admin/conversations/{cid}/attachments", headers=headers,
        data={"kind": "document"}, files={"file": ("boundary.pdf", body, "application/pdf")},
    )
    root = Path(settings.chat_staging_dir)
    if size > 20_000_000:
        assert response.status_code == 413 and response.json()["detail"] == "file_too_large"
        async with session_factory() as session:
            assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 0
            assert await session.scalar(select(func.count(ChatMessage.id))) == 0
    else:
        assert response.status_code == 202
        message = response.json()["message"]
        assert message["attachment"]["size"] == size
        assert not message["attachment"]["available"]
        await deliver_chat_outbox(FakeMediaBot(), session_factory, root)
        history = await client.get(f"/api/admin/conversations/{cid}/messages", headers=headers)
        assert history.json()["items"][0]["attachment"]["available"] is True

        bot = MockBot()
        bot.file_size = size
        bot.session.downloads = [body[i:i + 65536] for i in range(0, size, 65536)]
        app.state.bot = bot
        base = f"/api/admin/chat-messages/{message['id']}"
        direct = await client.get(f"{base}/attachment", headers=headers)
        issued = await client.post(f"{base}/download-ticket", headers=headers)
        assert issued.status_code == 200
        ticket_headers = {"X-Download-Ticket": issued.json()["ticket"]}
        redeemed = await client.post("/api/admin/document-download", headers=ticket_headers)
        for download in (direct, redeemed):
            assert download.status_code == 200
            assert download.content == body
            assert download.headers["content-length"] == str(size)
        assert (await client.post("/api/admin/document-download", headers=ticket_headers)).status_code == 403
    assert not root.exists() or not any(len(item.name) == 48 for item in root.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(("size_hint", "overflow"), [(None, False), (None, True), (1, True)])
async def test_staging_bounds_the_bytes_read(tmp_path, size_hint, overflow):
    from topsbottg.attachment_staging import UploadRejected, stage_upload

    size = 20_000_001 if overflow else 20_000_000
    read = 0

    async def read_chunk(limit):
        nonlocal read
        count = min(limit, size - read)
        read += count
        return b"x" * count

    upload = SimpleNamespace(
        filename="stream.txt", content_type="text/plain", size=size_hint, read=read_chunk,
    )
    if overflow:
        with pytest.raises(UploadRejected) as exc:
            await stage_upload(upload, kind="document", root=tmp_path)
        assert exc.value.status_code == 413
    else:
        staged = await stage_upload(upload, kind="document", root=tmp_path)
        path = staging_path(tmp_path, staged.key)
        assert staged.size == path.stat().st_size == size
        path.unlink()
    assert [item.name for item in tmp_path.iterdir()] == [".staging.lock"]


@pytest.mark.asyncio
async def test_cancelled_upload_removes_partial_staging_before_queue(
    client, session_factory, settings, admin_init_data, monkeypatch,
):
    from starlette.datastructures import UploadFile

    cid, _ = await _conversation(session_factory)
    read = UploadFile.read
    reads = 0

    async def cancel_after_first_chunk(upload, size=-1):
        nonlocal reads
        reads += 1
        if reads > 1:
            raise asyncio.CancelledError()
        return await read(upload, size)

    with monkeypatch.context() as patch:
        patch.setattr(UploadFile, "read", cancel_after_first_chunk)
        with pytest.raises((asyncio.CancelledError, RuntimeError)) as error:
            await client.post(
                f"/api/admin/conversations/{cid}/attachments",
                headers={"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "cancel-read"},
                data={"kind": "document"},
                files={"file": ("partial.pdf", PDF + b"x" * (2 * 1024 * 1024), "application/pdf")},
            )
    if isinstance(error.value, RuntimeError):
        assert str(error.value).startswith("No response returned")
    assert reads == 2
    async with session_factory() as session:
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 0
        assert await session.scalar(select(func.count(ChatMessage.id))) == 0
    assert not any(len(item.name) == 48 for item in Path(settings.chat_staging_dir).iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "name", "mime", "signature", "limit", "detail"), [
    ("photo", "photo.jpg", "image/jpeg", JPEG, 10 * 1024 * 1024, "telegram_photo_too_large"),
    ("voice", "voice.ogg", "audio/ogg", VOICE, 20_000_000, "file_too_large"),
])
async def test_photo_and_voice_upload_limits(
    kind, name, mime, signature, limit, detail, client, app, session_factory, settings, admin_init_data,
):
    cid, _ = await _conversation(session_factory)
    url = f"/api/admin/conversations/{cid}/attachments"
    headers = {"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": f"{kind}-boundary"}
    payload = signature if kind == "voice" else signature.ljust(limit, b"x")
    accepted = await client.post(url, headers=headers, data={"kind": kind}, files={"file": (name, payload, mime)})
    assert accepted.status_code == 202
    headers["Idempotency-Key"] += "-oversize"
    rejected = await client.post(
        url, headers=headers, data={"kind": kind}, files={"file": (name, payload.ljust(limit + 1, b"x"), mime)},
    )
    assert rejected.status_code == 413 and rejected.json()["detail"] == detail
    bot = FakeMediaBot()
    await deliver_chat_outbox(bot, session_factory, settings.chat_staging_dir)
    assert [call[0] for call in bot.calls] == [kind]
    assert not any(len(path.name) == 48 for path in Path(settings.chat_staging_dir).iterdir())
    if kind == "voice":
        from test_chat_attachments import MockBot

        telegram = MockBot()
        telegram.file_size = len(payload)
        telegram.session.downloads = [payload]
        app.state.bot = telegram
        msg_id = accepted.json()["message"]["id"]
        download = await client.get(f"/api/admin/chat-messages/{msg_id}/attachment", headers=headers)
        assert download.status_code == 200 and download.content == VOICE
        assert download.headers["content-type"] == "audio/ogg"


@pytest.mark.asyncio
async def test_photo_voice_and_upload_retry(client, session_factory, settings, admin_init_data):
    cid, _ = await _conversation(session_factory)
    bot = FakeMediaBot()
    cases = [
        ("photo", "image.jpg", JPEG, "image/jpeg"),
        ("voice", "voice.ogg", VOICE, "audio/ogg"),
        ("photo", "image.png", PNG, "image/png"),
    ]
    for index, (kind, name, data, mime) in enumerate(cases):
        url = f"/api/admin/conversations/{cid}/attachments"
        headers = {"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": f"media-{index}"}
        response = await client.post(url, headers=headers, data={"kind": kind}, files={"file": (name, data, mime)})
        assert response.status_code == 202, response.text
        assert response.json()["message"]["kind"] == kind
        await deliver_chat_outbox(bot, session_factory, settings.chat_staging_dir)
        assert bot.calls[-1][0] == kind
    assert len(bot.calls) == 3
    async with session_factory() as session:
        assert await session.scalar(select(func.count(ChatMessage.id))) == 3
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 3
        assert await session.scalar(select(func.count(ChatAttachment.chat_message_id))) == 3


@pytest.mark.asyncio
async def test_upload_rejections_authorization_and_revoked_role(
    client, settings, session_factory, admin_init_data, non_admin_init_data, dynamic_admin_init_data
):
    cid, _ = await _conversation(session_factory)
    path = f"/api/admin/conversations/{cid}/attachments"
    headers = {"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "file-a"}
    files = {"file": ("report.pdf", PDF, "application/pdf")}
    assert (await client.post(path, data={"kind": "document"}, files=files)).status_code == 401
    assert (await client.post(path, headers={
        "X-Telegram-Init-Data": non_admin_init_data
    }, data={"kind": "document"}, files=files)).status_code == 403
    assert (await client.post("/api/admin/conversations/999999/attachments",
        headers=headers, data={"kind": "document"}, files=files)).status_code == 404
    assert (await client.post(path, headers={
        "X-Telegram-Init-Data": admin_init_data
    }, data={"kind": "document"}, files=files)).status_code == 422
    cases = [
        ("document", "evil.pdf", b"<html>no</html>", "application/pdf", 415),
        ("document", "evil.svg", b"<svg></svg>", "image/svg+xml", 415),
        ("document", "evil.pdf", PDF, "text/html", 415),
        ("document", "fake.pdf", PDF, "application/zip", 415),
        ("voice", "invalid.ogg", b"OggSwithoutopus", "audio/ogg", 415),
        ("photo", "image.jpg", PDF, "image/jpeg", 415),
        ("document", "report.pdf", b"0" * (20 * 1024 * 1024 + 1), "application/pdf", 413),
    ]
    for kind, name, data, mime, status in cases:
        response = await client.post(path, headers=headers, data={"kind": kind}, files={
            "file": (name, data, mime),
        })
        assert response.status_code == status, (name, response.text)
    async with session_factory() as session:
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 0

    async with session_factory() as session:
        session.add(AdminGrant(telegram_id=555, granted_by_telegram_id=123, granted_at=datetime.now(UTC)))
        await session.commit()
    dynamic = {"X-Telegram-Init-Data": dynamic_admin_init_data, "Idempotency-Key": "dynamic"}
    assert (await client.post(path, headers=dynamic, data={"kind": "document"}, files=files)
            ).status_code == 202
    async with session_factory() as session:
        grant = await session.scalar(select(AdminGrant).where(AdminGrant.telegram_id == 555))
        grant.revoked_at = datetime.now(UTC)
        await session.commit()
    assert (await client.post(path, headers=dynamic, data={"kind": "document"}, files=files)
            ).status_code == 403


@pytest.mark.asyncio
async def test_cleanup_protects_queued_and_cleans_expired_orphans(
    client, session_factory, settings, admin_init_data
):
    cid, _ = await _conversation(session_factory)
    res = await client.post(
        f"/api/admin/conversations/{cid}/attachments",
        headers={"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "keep"},
        data={"kind": "document"}, files={"file": ("report.pdf", PDF, "application/pdf")},
    )
    assert res.status_code == 202
    async with session_factory() as session:
        att = await session.get(ChatAttachment, res.json()["message"]["id"])
        path = staging_path(settings.chat_staging_dir, att.staging_key)
    old = datetime.now(UTC).timestamp() - ORPHAN_TTL.total_seconds() - 3600
    os.utime(path, (old, old))
    assert await cleanup_staging(settings.chat_staging_dir, session_factory) == 0
    assert path.is_file()

    orphan = staging_path(settings.chat_staging_dir, "a" * 48)
    orphan.write_bytes(b"old orphan")
    os.utime(orphan, (old, old))
    assert await cleanup_staging(settings.chat_staging_dir, session_factory) == 1
    assert not orphan.exists()
    assert path.exists()


@pytest.mark.asyncio
async def test_media_failure_removes_staging_and_keeps_failed_status(
    client, session_factory, settings, admin_init_data
):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendDocument

    cid, _ = await _conversation(session_factory)
    result = await client.post(
        f"/api/admin/conversations/{cid}/attachments",
        headers={"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "blocked-media"},
        data={"kind": "document"},
        files={"file": ("report.pdf", PDF, "application/pdf")},
    )
    assert result.status_code == 202
    message_id = result.json()["message"]["id"]
    async with session_factory() as session:
        att = await session.get(ChatAttachment, message_id)
        path = staging_path(settings.chat_staging_dir, att.staging_key)
        assert path.exists()

    class BlockedBot:
        async def send_document(self, chat_id, document, **kwargs):
            raise TelegramForbiddenError(
                method=SendDocument(chat_id=chat_id, document="ignored"),
                message="Forbidden: bot was blocked by the user",
            )

    await deliver_chat_outbox(BlockedBot(), session_factory, settings.chat_staging_dir)
    assert not path.exists()
    async with session_factory() as session:
        att = await session.get(ChatAttachment, message_id)
        row = await session.scalar(select(ChatMessageOutbox))
        assert not att.available and att.telegram_file_id is None
        assert row.status == "failed" and row.error_code == "blocked"


@pytest.mark.asyncio
async def test_staging_quota_rejects_upload_without_database_or_file_leak(
    client, session_factory, settings, admin_init_data, monkeypatch
):
    import topsbottg.attachment_staging as staging

    cid, _ = await _conversation(session_factory)
    monkeypatch.setattr(staging, "STAGING_QUOTA_BYTES", 1)
    result = await client.post(
        f"/api/admin/conversations/{cid}/attachments",
        headers={"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "quota"},
        data={"kind": "document"}, files={"file": ("report.pdf", PDF, "application/pdf")},
    )
    assert result.status_code == 507
    assert result.json()["detail"] == "staging_quota_exceeded"
    async with session_factory() as session:
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 0
        assert await session.scalar(select(func.count(ChatMessage.id))) == 0
    root = Path(settings.chat_staging_dir)
    assert all(len(p.name) != 48 for p in root.iterdir())


@pytest.mark.asyncio
async def test_post_commit_cancellation_preserves_queued_media(
    client, session_factory, settings, admin_init_data, monkeypatch
):
    cid, _ = await _conversation(session_factory)
    original = AsyncSession.commit
    did_raise = False

    async def committed_then_cancel(self):
        nonlocal did_raise
        await original(self)
        if not did_raise:
            did_raise = True
            raise asyncio.CancelledError()

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", committed_then_cancel)
        with pytest.raises((asyncio.CancelledError, RuntimeError)) as error:
            await client.post(
                f"/api/admin/conversations/{cid}/attachments",
                headers={"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "cancel-after-commit"},
                data={"kind": "document"},
                files={"file": ("report.pdf", PDF, "application/pdf")},
            )
    if isinstance(error.value, RuntimeError):
        # Starlette's BaseHTTPMiddleware reports a cancelled response this way.
        assert str(error.value).startswith("No response returned")
    assert did_raise
    async with session_factory() as session:
        job = await session.scalar(select(ChatMessageOutbox))
        assert job.status == "queued"
        attached = await session.get(ChatAttachment, job.message_id)
        path = staging_path(settings.chat_staging_dir, attached.staging_key)
        assert path.read_bytes() == PDF

    bot = FakeMediaBot()
    await deliver_chat_outbox(bot, session_factory, settings.chat_staging_dir)
    assert len(bot.calls) == 1 and not path.exists()


@pytest.mark.asyncio
async def test_cleanup_queries_only_existing_files_and_drops_terminal_staging_keys(
    client, settings, session_factory, admin_init_data
):
    cid, _ = await _conversation(session_factory)
    response = await client.post(
        f"/api/admin/conversations/{cid}/attachments",
        headers={"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "still-active"},
        data={"kind": "document"},
        files={"file": ("report.pdf", PDF, "application/pdf")},
    )
    assert response.status_code == 202
    key = await _key_for_message(session_factory, response.json()["message"]["id"])

    async with session_factory() as session:
        historical = []
        for number in range(120):
            message = ChatMessage(
                conversation_id=cid, direction="outgoing", kind="document",
                author_admin_telegram_id=123, source="admin",
            )
            message.attachment = ChatAttachment(
                telegram_file_id=f"file-{number}", kind="document",
                staging_key=f"{number + 1:048x}", available=True,
            )
            message.outbox = ChatMessageOutbox(
                conversation_id=cid, admin_telegram_id=123,
                idempotency_key=f"archived-{number}", payload_fingerprint="0" * 64,
                status="sent", attempts=1,
            )
            historical.append(message)
        session.add_all(historical)
        await session.commit()

    observed = []

    def track_sql(conn, cursor, statement, parameters, context, executemany):
        if "FROM chat_attachments JOIN chat_message_outbox" in statement:
            observed.append(statement)

    engine = session_factory.kw["bind"]
    event.listen(engine.sync_engine, "before_cursor_execute", track_sql)
    try:
        assert await cleanup_staging(settings.chat_staging_dir, session_factory) == 0
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", track_sql)
    assert len(observed) == 1
    assert "staging_key IN" in observed[0]
    assert staging_path(settings.chat_staging_dir, key).exists()

    async with session_factory() as session:
        # Rows from long-finished deliveries remain history, not minute-scan candidates.
        assert await session.scalar(select(func.count(ChatAttachment.chat_message_id))) == 121

    async with session_factory() as session:
        job = await session.scalar(
            select(ChatMessageOutbox).where(ChatMessageOutbox.idempotency_key == "still-active")
        )
        job.status = "failed"
        await session.commit()
    assert await cleanup_staging(settings.chat_staging_dir, session_factory) == 1
    async with session_factory() as session:
        attached = await session.get(ChatAttachment, response.json()["message"]["id"])
        assert attached.staging_key is None
    assert not staging_path(settings.chat_staging_dir, key).exists()


async def _key_for_message(session_factory, message_id):
    async with session_factory() as session:
        attachment = await session.get(ChatAttachment, message_id)
        return attachment.staging_key


@pytest.mark.asyncio
async def test_media_send_exceeds_text_timeout_without_reclaim(
    client, settings, session_factory, admin_init_data, monkeypatch
):
    import topsbottg.worker as worker

    cid, _ = await _conversation(session_factory)
    response = await client.post(
        f"/api/admin/conversations/{cid}/attachments",
        headers={"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "slow-file"},
        data={"kind": "document"}, files={"file": ("report.pdf", PDF, "application/pdf")},
    )
    assert response.status_code == 202
    monkeypatch.setattr(worker, "CHAT_SEND_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(worker, "CHAT_MEDIA_SEND_TIMEOUT_SECONDS", 0.25)
    entered = asyncio.Event()

    class SlowBot(FakeMediaBot):
        async def send_document(self, chat_id, document, **kwargs):
            entered.set()
            await asyncio.sleep(0.05)
            return await super().send_document(chat_id, document, **kwargs)

    bot = SlowBot()
    task = asyncio.create_task(deliver_chat_outbox(bot, session_factory, settings.chat_staging_dir))
    await asyncio.wait_for(entered.wait(), timeout=3)
    try:
        async with session_factory() as session:
            assert await claim_chat_outbox(
                session, now=datetime.now(UTC) + timedelta(seconds=CHAT_MEDIA_SEND_TIMEOUT_SECONDS)
            ) == []
            job = await session.scalar(select(ChatMessageOutbox))
            assert job.claimed_until is not None
            assert job.attempts == 1
            assert job.claimed_until.replace(tzinfo=UTC) > (
                datetime.now(UTC) + CHAT_MEDIA_CLAIM_LEASE - timedelta(seconds=2)
            )
    finally:
        await asyncio.wait_for(task, timeout=3)
    assert len(bot.calls) == 1
    async with session_factory() as session:
        job = await session.scalar(select(ChatMessageOutbox))
        assert job.status == "sent" and job.attempts == 1


@pytest.mark.asyncio
async def test_slow_media_does_not_stall_healthcheck_or_payout(
    app, client, session_factory, settings, admin_init_data
):
    conversation_id, _ = await _conversation(session_factory, telegram_id=84901)
    uploaded = await client.post(
        f"/api/admin/conversations/{conversation_id}/attachments",
        headers={"X-Telegram-Init-Data": admin_init_data, "Idempotency-Key": "slow-worker-media"},
        data={"kind": "document"}, files={"file": ("report.pdf", PDF, "application/pdf")},
    )
    assert uploaded.status_code == 202
    attachment_id = uploaded.json()["message"]["id"]
    media_started = asyncio.Event()
    media_cancelled = asyncio.Event()
    payout_sent = asyncio.Event()

    class PausedMediaBot:
        async def send_document(self, chat_id, document, **kwargs):
            media_started.set()
            try:
                # Simulate a Telegram upload lasting beyond the healthcheck TTL.
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                media_cancelled.set()
                raise

        async def send_message(self, chat_id, text, reply_markup=None):
            payout_sent.set()
            return SimpleNamespace(message_id=774)

    stop_event = asyncio.Event()
    heartbeat_times = []

    def report_heartbeat(stamp):
        heartbeat_times.append(stamp)
        app.state.worker_heartbeat = stamp

    bot = PausedMediaBot()
    worker_task = asyncio.create_task(
        run_worker(bot, session_factory, settings, stop_event, heartbeat=report_heartbeat)
    )
    # The HTTP health route uses this same worker heartbeat in production.
    fake_polling = asyncio.create_task(asyncio.Event().wait())
    loop = asyncio.get_running_loop()
    app.state.bot_task = fake_polling
    app.state.worker_task = worker_task
    app.state.telegram_health_lock = asyncio.Lock()
    app.state.telegram_health_ok = True
    app.state.telegram_health_checked_until = loop.time() + 3600
    app.state.worker_heartbeat = loop.time() - 31

    try:
        await asyncio.wait_for(media_started.wait(), timeout=5)
        async with session_factory() as session:
            recipient_user = await get_or_create_user(session, 84902, "Получатель выплаты")
            payout = await create_payout(
                session,
                actor_telegram_id=123,
                payload={
                    "period_start_day": 1, "period_start_month": 2,
                    "period_end_day": 28, "period_end_month": 2,
                    "message_template": None,
                },
            )
            payout.status = PayoutStatus.sending.value
            [recipient] = await add_recipients(session, payout, [recipient_user.id])
            recipient_id = recipient.id
            await session.commit()

        # Reset the heartbeat as though the media send had already taken >30s.
        # The worker must refresh it and process the payout while media is pending.
        app.state.worker_heartbeat = loop.time() - 31
        await asyncio.wait_for(payout_sent.wait(), timeout=5)
        # send_message returns before SQLAlchemy commits the recipient status.
        for _ in range(100):
            async with session_factory() as session:
                result = await session.get(PayoutRecipient, recipient_id)
                if result.status == RecipientStatus.payment_required.value:
                    assert result.sent_at is not None
                    break
            await asyncio.sleep(0.03)
        else:
            pytest.fail("payout recipient was not committed while media was pending")
        for _ in range(50):
            if app.state.worker_heartbeat > loop.time() - 30:
                break
            await asyncio.sleep(0.02)
        assert heartbeat_times and loop.time() - heartbeat_times[-1] < 30
        assert (await client.get("/healthz")).status_code == 200
        assert not media_cancelled.is_set()
        async with session_factory() as session:
            job = await session.scalar(
                select(ChatMessageOutbox).where(ChatMessageOutbox.message_id == attachment_id)
            )
            assert job.status == "sending" and job.attempts == 1
    finally:
        stop_event.set()
        try:
            await asyncio.wait_for(worker_task, timeout=5)
        except TimeoutError:
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        fake_polling.cancel()
        await asyncio.gather(fake_polling, return_exceptions=True)

    assert media_cancelled.is_set()
    async with session_factory() as session:
        job = await session.scalar(
            select(ChatMessageOutbox).where(ChatMessageOutbox.message_id == attachment_id)
        )
        # Cancelled Telegram calls are recovered by the existing lease mechanism.
        assert job.status == "sending" and job.claim_token is not None
        attachment = await session.get(ChatAttachment, attachment_id)
        assert staging_path(settings.chat_staging_dir, attachment.staging_key).is_file()
