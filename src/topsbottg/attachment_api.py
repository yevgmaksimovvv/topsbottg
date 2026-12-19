"""Authorized Telegram file proxy with bounded downloads and no URL disclosure."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from tempfile import SpooledTemporaryFile
from typing import BinaryIO
from urllib.parse import quote

from aiogram.exceptions import TelegramBadRequest
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from topsbottg.access import get_principal
from topsbottg.attachments import MAX_ATTACHMENT_BYTES, allowed_type
from topsbottg.config import Settings
from topsbottg.db import get_session
from topsbottg.models import ChatAttachment, ChatMessage, DocumentDownloadTicket
from topsbottg.schemas import DocumentDownloadTicketOut

CHUNK_SIZE = 65536
DOCUMENT_TICKET_TTL_SECONDS = 60
DOCUMENT_TICKET_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


def _filename(value: str | None, kind: str) -> str:
    fallback = {"photo": "photo.jpg", "voice": "voice.ogg", "document": "document"}[kind]
    clean = (value or "").replace("\\", "/").split("/")[-1]
    clean = "".join(ch for ch in clean if ord(ch) >= 32 and ord(ch) != 127).strip(" .")
    return clean[:180] or fallback


async def _download(bot, attachment: ChatAttachment) -> tuple[BinaryIO, int]:
    try:
        info = await bot.get_file(attachment.telegram_file_id)
    except TelegramBadRequest:
        raise HTTPException(status_code=404, detail="attachment unavailable") from None
    except Exception:
        raise HTTPException(status_code=502, detail="attachment unavailable") from None

    path = info.file_path
    if not isinstance(path, str) or not path or path.startswith("/") or "://" in path or ".." in path.split("/"):
        raise HTTPException(status_code=502, detail="attachment unavailable")
    if info.file_size is not None and info.file_size > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="attachment too large")

    # Download into a bounded spool before sending headers, so truncated files and
    # oversized streams return an error rather than an apparently successful 200.
    buffer = SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")  # noqa: SIM115
    total = 0
    try:
        url = bot.session.api.file_url(bot.token, path)
        async for chunk in bot.session.stream_content(url, timeout=30, chunk_size=CHUNK_SIZE):
            total += len(chunk)
            if total > MAX_ATTACHMENT_BYTES:
                raise HTTPException(status_code=413, detail="attachment too large")
            buffer.write(chunk)
        expected_size = info.file_size if info.file_size is not None else attachment.size
        if expected_size is not None and total != expected_size:
            raise HTTPException(status_code=502, detail="attachment download incomplete")
        buffer.seek(0)
        return buffer, total
    except (HTTPException, asyncio.CancelledError):
        buffer.close()
        raise
    except Exception:
        buffer.close()
        raise HTTPException(status_code=502, detail="attachment unavailable") from None


async def _get_downloadable_attachment(
    session: AsyncSession, message_id: int, *, document_only: bool = False,
) -> ChatAttachment:
    if message_id <= 0:
        raise HTTPException(status_code=404, detail="attachment not found")
    found = await session.execute(
        select(ChatAttachment)
        .join(ChatMessage, ChatMessage.id == ChatAttachment.chat_message_id)
        .where(ChatMessage.id == message_id)
    )
    attachment = found.scalar_one_or_none()
    if attachment is None:
        raise HTTPException(status_code=404, detail="attachment not found")
    if (document_only and attachment.kind != "document") or not allowed_type(attachment.kind, attachment.mime_type):
        raise HTTPException(status_code=415, detail="unsupported attachment type")
    if attachment.size is not None and attachment.size > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="attachment too large")
    if not attachment.available or (document_only and not attachment.telegram_file_id):
        raise HTTPException(status_code=404, detail="attachment unavailable")
    return attachment


async def _serve_attachment(
    request: Request, session: AsyncSession, attachment: ChatAttachment,
) -> StreamingResponse:
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="attachment service unavailable")
    try:
        buffer, length = await _download(bot, attachment)
    except HTTPException as exc:
        if exc.status_code in (404, 413):
            attachment.available = False
            await session.commit()
        raise

    async def chunks():
        try:
            while block := buffer.read(CHUNK_SIZE):
                yield block
        finally:
            buffer.close()

    content_type = (
        "image/jpeg" if attachment.kind == "photo"
        else "audio/ogg" if attachment.kind == "voice"
        else "application/octet-stream"
    )
    filename = quote(_filename(attachment.filename, attachment.kind), safe="")
    return StreamingResponse(
        chunks(),
        media_type=content_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "Cache-Control": "private, no-store",
            "Pragma": "no-cache",
            "Content-Security-Policy": "sandbox",
            "X-Content-Type-Options": "nosniff",
            "Content-Length": str(length),
        },
    )


def _ticket_clock(session: AsyncSession):
    if session.get_bind().dialect.name == "postgresql":
        return func.clock_timestamp()
    return datetime.now(UTC)


def _ticket_denied() -> HTTPException:
    return HTTPException(status_code=403, detail="invalid download ticket")


def register_attachment_routes(
    app: FastAPI,
    settings: Settings,
    require_admin: Callable[[str | None, Settings, AsyncSession], Awaitable[int]],
) -> None:
    @app.get("/api/admin/chat-messages/{message_id}/attachment")
    async def download_chat_attachment(
        message_id: int,
        request: Request,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> StreamingResponse:
        await require_admin(x_telegram_init_data, settings, session)
        attachment = await _get_downloadable_attachment(session, message_id)
        return await _serve_attachment(request, session, attachment)

    @app.post("/api/admin/chat-messages/{message_id}/download-ticket")
    async def issue_document_download_ticket(
        message_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> DocumentDownloadTicketOut:
        telegram_id = await require_admin(x_telegram_init_data, settings, session)
        if message_id > 2**31 - 1:
            raise HTTPException(status_code=404, detail="attachment not found")
        await _get_downloadable_attachment(session, message_id, document_only=True)

        token = secrets.token_urlsafe(32)
        now = _ticket_clock(session)
        await session.execute(delete(DocumentDownloadTicket).where(DocumentDownloadTicket.expires_at <= now))
        await session.execute(
            insert(DocumentDownloadTicket).values(
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                telegram_id=telegram_id,
                message_id=message_id,
                expires_at=now + timedelta(seconds=DOCUMENT_TICKET_TTL_SECONDS),
            )
        )
        await session.commit()
        return DocumentDownloadTicketOut(ticket=token, expires_in=DOCUMENT_TICKET_TTL_SECONDS)

    @app.post("/api/admin/document-download")
    async def redeem_document_download_ticket(
        request: Request,
        session: AsyncSession = Depends(get_session),
        x_download_ticket: str | None = Header(default=None, alias="X-Download-Ticket"),
    ) -> StreamingResponse:
        if x_download_ticket is None or DOCUMENT_TICKET_PATTERN.fullmatch(x_download_ticket) is None:
            raise _ticket_denied()

        consumed = await session.execute(
            delete(DocumentDownloadTicket)
            .where(
                DocumentDownloadTicket.token_hash == hashlib.sha256(x_download_ticket.encode()).hexdigest(),
                DocumentDownloadTicket.expires_at > _ticket_clock(session),
            )
            .returning(DocumentDownloadTicket.telegram_id, DocumentDownloadTicket.message_id)
        )
        ticket = consumed.one_or_none()
        # Persist redemption before independent authorization and delivery can fail.
        await session.commit()
        if ticket is None:
            raise _ticket_denied()
        telegram_id, message_id = ticket
        if await get_principal(session, telegram_id, settings.admin_ids_set) is None:
            raise _ticket_denied()
        try:
            attachment = await _get_downloadable_attachment(session, message_id, document_only=True)
        except HTTPException:
            raise _ticket_denied() from None
        await session.commit()
        return await _serve_attachment(request, session, attachment)
