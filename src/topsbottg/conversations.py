"""Persistent storage operations for individual administrator conversations."""

from __future__ import annotations

from sqlalchemy import case, func, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from topsbottg.models import ChatMessage, Conversation, ConversationRead
from topsbottg.services import queue_admin_event


def _insert(session: AsyncSession, table):
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return pg_insert(table)
    if dialect == "sqlite":
        return sqlite_insert(table)
    raise NotImplementedError(f"Conversation storage requires PostgreSQL or SQLite, got {dialect}")


async def get_or_create_conversation_with_status(
    session: AsyncSession, *, user_id: int
) -> tuple[Conversation, bool]:
    """Atomically create a conversation and report whether this transaction inserted it."""
    if user_id <= 0:
        raise ValueError("user_id must be positive")

    statement = (
        _insert(session, Conversation)
        .values(user_id=user_id)
        .on_conflict_do_nothing(index_elements=[Conversation.user_id])
        .returning(Conversation.id)
    )
    inserted_id = (await session.execute(statement)).scalar_one_or_none()
    conversation = await session.scalar(select(Conversation).where(Conversation.user_id == user_id))
    if conversation is None:
        raise RuntimeError("Conversation insert did not produce a row")
    return conversation, inserted_id is not None


async def get_or_create_conversation(session: AsyncSession, *, user_id: int) -> Conversation:
    """Return the user's sole conversation without committing the caller's transaction."""
    conversation, _ = await get_or_create_conversation_with_status(session, user_id=user_id)
    return conversation


async def lock_conversation_for_message(session: AsyncSession, *, conversation_id: int) -> None:
    """Acquire the per-conversation transaction lock before allocating any message ID.

    Incoming and outgoing writers must use this lock before inserting a ChatMessage.
    The PostgreSQL row lock is held until the enclosing transaction commits or rolls back.
    """
    if conversation_id <= 0:
        raise ValueError("conversation_id must be positive")
    with session.no_autoflush:
        locked_id = await session.scalar(
            select(Conversation.id).where(Conversation.id == conversation_id).with_for_update(key_share=True)
        )
    if locked_id is None:
        raise ValueError("Conversation does not exist")


async def provision_campaign_conversations(session: AsyncSession, user_ids: list[int]) -> None:
    """Resolve unique-key conflicts before taking any message write locks."""
    await session.execute(
        _insert(session, Conversation)
        .values([{"user_id": user_id} for user_id in user_ids])
        .on_conflict_do_nothing(index_elements=[Conversation.user_id])
    )


async def lock_campaign_conversations(
    session: AsyncSession, user_ids: list[int],
) -> dict[int, int]:
    """Take the same locks as a personal message writer, in user order."""
    rows = (await session.execute(
        select(Conversation.user_id, Conversation.id)
        .where(Conversation.user_id.in_(user_ids))
        .order_by(Conversation.user_id)
        .with_for_update(key_share=True)
    )).all()
    if len(rows) != len(user_ids):
        raise RuntimeError("Not all campaign conversations were locked")
    return dict(rows)


async def record_incoming_message(
    session: AsyncSession,
    *,
    conversation_id: int,
    telegram_chat_id: int,
    telegram_message_id: int,
    text: str | None,
    kind: str = "text",
    reply_to_telegram_message_id: int | None = None,
    source: str = "telegram",
) -> tuple[ChatMessage, bool]:
    """Return (message, created); retries never change an existing message."""
    if conversation_id <= 0 or telegram_chat_id == 0 or telegram_message_id <= 0:
        raise ValueError("Invalid conversation or Telegram message identity")

    await lock_conversation_for_message(session, conversation_id=conversation_id)

    statement = _insert(session, ChatMessage).values(
        conversation_id=conversation_id,
        direction="incoming",
        kind=kind,
        text=text,
        telegram_chat_id=telegram_chat_id,
        telegram_message_id=telegram_message_id,
        reply_to_telegram_message_id=reply_to_telegram_message_id,
        source=source,
    )
    statement = statement.on_conflict_do_nothing(
        index_elements=[
            ChatMessage.direction,
            ChatMessage.telegram_chat_id,
            ChatMessage.telegram_message_id,
        ],
        index_where=(
            ChatMessage.telegram_chat_id.is_not(None) & ChatMessage.telegram_message_id.is_not(None)
        ),
    ).returning(ChatMessage.id)
    inserted_id = (await session.execute(statement)).scalar_one_or_none()
    created = inserted_id is not None

    if created:
        now = func.now()
        await session.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(
                last_message_at=case(
                    (Conversation.last_message_at.is_(None), now),
                    (Conversation.last_message_at < now, now),
                    else_=Conversation.last_message_at,
                ),
                updated_at=now,
            )
        )
        message = await session.get(ChatMessage, inserted_id)
        queue_admin_event(session, "chat.changed", {"conversation_id": conversation_id})
    else:
        message = await session.scalar(
            select(ChatMessage).where(
                ChatMessage.direction == "incoming",
                ChatMessage.telegram_chat_id == telegram_chat_id,
                ChatMessage.telegram_message_id == telegram_message_id,
            )
        )

    if message is None:
        raise RuntimeError("Telegram message could not be retrieved")
    if message.conversation_id != conversation_id:
        raise ValueError("Telegram message belongs to a different conversation")
    return message, created


async def list_conversation_messages(
    session: AsyncSession, *, conversation_id: int, admin_telegram_id: int,
    before_id: int | None = None, limit: int = 50,
) -> tuple[list[ChatMessage], int | None, int | None, int | None]:
    """Page backward by ID with the reader's marker and first unread incoming ID."""
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if before_id is not None and before_id <= 0:
        raise ValueError("before_id must be positive")

    query = select(ChatMessage).where(ChatMessage.conversation_id == conversation_id)
    if before_id is not None:
        query = query.where(ChatMessage.id < before_id)
    page = query.order_by(ChatMessage.id.desc()).limit(limit + 1).subquery()
    message = aliased(ChatMessage, page)
    marker = _read_marker(conversation_id, admin_telegram_id)
    first_unread = (
        select(func.min(ChatMessage.id))
        .where(
            ChatMessage.conversation_id == conversation_id,
            ChatMessage.direction == "incoming",
            ChatMessage.id > func.coalesce(marker, 0),
        )
        .scalar_subquery()
    )
    # PostgreSQL READ COMMITTED gives each statement its own snapshot. Keep the
    # page and the read boundary in one statement, even when the page is empty.
    boundary = select(
        marker.label("last_read_message_id"),
        first_unread.label("first_unread_message_id"),
    ).subquery()
    rows = (await session.execute(
        select(message, boundary.c.last_read_message_id, boundary.c.first_unread_message_id)
        .select_from(boundary)
        .outerjoin(message, true())
        .order_by(message.id.desc())
    )).all()
    _, last_read_id, first_unread_id = rows[0]
    messages = [row[0] for row in reversed(rows[:limit]) if row[0] is not None]
    next_id = messages[0].id if len(rows) > limit else None
    return messages, next_id, last_read_id, first_unread_id


def _read_marker(conversation_id: int, admin_telegram_id: int):
    return (
        select(ConversationRead.last_read_message_id)
        .where(
            ConversationRead.conversation_id == conversation_id,
            ConversationRead.admin_telegram_id == admin_telegram_id,
        )
        .scalar_subquery()
    )


async def get_unread_count(session: AsyncSession, *, conversation_id: int, admin_telegram_id: int) -> int:
    """Count only incoming messages newer than this administrator's read marker."""
    marker = _read_marker(conversation_id, admin_telegram_id)
    count = await session.scalar(
        select(func.count(ChatMessage.id)).where(
            ChatMessage.conversation_id == conversation_id,
            ChatMessage.direction == "incoming",
            ChatMessage.id > func.coalesce(marker, 0),
        )
    )
    return int(count or 0)


async def advance_read_marker(
    session: AsyncSession, *, conversation_id: int, admin_telegram_id: int, message_id: int
) -> int:
    """Atomically advance one admin's marker to an existing message in this conversation."""
    if conversation_id <= 0 or admin_telegram_id <= 0 or message_id <= 0:
        raise ValueError("Read marker identifiers must be positive")
    existing = await session.scalar(
        select(ChatMessage.id).where(
            ChatMessage.id == message_id, ChatMessage.conversation_id == conversation_id
        )
    )
    if existing is None:
        raise ValueError("Read marker must point to an existing message in this conversation")

    statement = _insert(session, ConversationRead).values(
        conversation_id=conversation_id,
        admin_telegram_id=admin_telegram_id,
        last_read_message_id=message_id,
    )
    next_id = statement.excluded.last_read_message_id
    statement = statement.on_conflict_do_update(
        index_elements=[ConversationRead.conversation_id, ConversationRead.admin_telegram_id],
        set_={
            "last_read_message_id": case(
                (ConversationRead.last_read_message_id.is_(None), next_id),
                (ConversationRead.last_read_message_id < next_id, next_id),
                else_=ConversationRead.last_read_message_id,
            )
        },
    )
    await session.execute(statement)
    stored = await session.scalar(
        select(ConversationRead.last_read_message_id).where(
            ConversationRead.conversation_id == conversation_id,
            ConversationRead.admin_telegram_id == admin_telegram_id,
        )
    )
    if stored is None:
        raise RuntimeError("Read marker was not saved")
    return stored
