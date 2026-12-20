from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, insert
from sqlalchemy.ext.asyncio import AsyncSession

from topsbottg.models import AdminEventsCredential

logger = logging.getLogger(__name__)
ADMIN_EVENTS_CHANNEL = "topsbottg_admin_events_v1"
ADMIN_EVENTS_TOKEN_TTL_SECONDS = 300
ADMIN_EVENTS_QUEUE_MAXSIZE = 128

ADMIN_EVENT_USERS_CHANGED = "users_changed"
ADMIN_EVENT_PAYOUTS_CHANGED = "payouts_changed"
ADMIN_EVENT_PAYOUT_CHANGED = "payout_changed"
ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED = "payout_recipients_changed"
ADMIN_EVENT_DIRECTORY_CHANGED = "directory_changed"
ADMIN_EVENT_PING = "ping"

_EVENT_ID_KEYS = {
    ADMIN_EVENT_DIRECTORY_CHANGED: None,
    ADMIN_EVENT_USERS_CHANGED: None,
    ADMIN_EVENT_PAYOUTS_CHANGED: "payout_id",
    ADMIN_EVENT_PAYOUT_CHANGED: "payout_id",
    ADMIN_EVENT_PAYOUT_RECIPIENTS_CHANGED: "payout_id",
    "chat.changed": "conversation_id",
}


def notification(event_type: str, payload: dict[str, object]) -> str | None:
    if event_type not in _EVENT_ID_KEYS:
        return None
    key = _EVENT_ID_KEYS[event_type]
    public = {}
    if key is not None and type(payload.get(key)) is int:
        public[key] = payload[key]
    reason = payload.get("reason")
    if key == "payout_id" and reason in ("delete_payout", "archive_payout"):
        public["reason"] = reason
    return json.dumps([event_type, public], separators=(",", ":"))


@dataclass(slots=True)
class AdminEventsToken:
    token: str
    expires_at: datetime
    telegram_id: int


async def issue_postgres_token(session: AsyncSession, telegram_id: int) -> str:
    token = secrets.token_urlsafe(32)
    await session.execute(
        delete(AdminEventsCredential).where(AdminEventsCredential.expires_at <= func.clock_timestamp())
    )
    await session.execute(
        insert(AdminEventsCredential).values(
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            telegram_id=telegram_id,
            expires_at=func.clock_timestamp() + timedelta(seconds=ADMIN_EVENTS_TOKEN_TTL_SECONDS),
        )
    )
    await session.commit()
    return token


async def consume_postgres_token(session: AsyncSession, token: str) -> int | None:
    telegram_id = await session.scalar(
        delete(AdminEventsCredential)
        .where(
            AdminEventsCredential.token_hash == hashlib.sha256(token.encode()).hexdigest(),
            AdminEventsCredential.expires_at > func.clock_timestamp(),
        )
        .returning(AdminEventsCredential.telegram_id)
    )
    await session.commit()
    return telegram_id


class AdminEventsBroadcaster:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        queue = asyncio.Queue(maxsize=ADMIN_EVENTS_QUEUE_MAXSIZE)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, event_type: str, payload: dict[str, object] | None = None) -> None:
        for queue in tuple(self._subscribers):
            if queue.full():
                self._disconnect(queue)
            else:
                queue.put_nowait({"event": event_type, "payload": payload or {}})

    def disconnect(self) -> None:
        for queue in tuple(self._subscribers):
            self._disconnect(queue)

    def _disconnect(self, queue: asyncio.Queue) -> None:
        self.unsubscribe(queue)
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(None)


class PostgresAdminEvents(AdminEventsBroadcaster):
    def __init__(self, engine) -> None:
        super().__init__()
        self._engine = engine
        self.ready = asyncio.Event()

    def _receive(self, _conn, _pid: int, _channel: str, payload: str) -> None:
        try:
            event_type, data = json.loads(payload)
            if isinstance(event_type, str) and isinstance(data, dict):
                # The database may be shared with another version. Accept only the public fields.
                sanitized = notification(event_type, data)
                if sanitized is not None:
                    _, fields = json.loads(sanitized)
                    self.publish(event_type, fields)
        except (ValueError, TypeError):
            return

    async def run(self) -> None:
        while True:
            try:
                async with self._engine.connect() as conn:
                    driver = (await conn.get_raw_connection()).driver_connection
                    closed = asyncio.Event()
                    driver.add_termination_listener(lambda _, closed=closed: closed.set())
                    async with asyncio.timeout(5):
                        await driver.add_listener(ADMIN_EVENTS_CHANNEL, self._receive)
                    self.ready.set()
                    while not closed.is_set():
                        try:
                            await asyncio.wait_for(closed.wait(), timeout=5)
                        except TimeoutError:
                            await driver.execute("SELECT 1", timeout=5)
            except Exception as exc:
                logger.warning("Admin events listener disconnected: %s", type(exc).__name__)
            finally:
                self.ready.clear()
                self.disconnect()
            await asyncio.sleep(1)
