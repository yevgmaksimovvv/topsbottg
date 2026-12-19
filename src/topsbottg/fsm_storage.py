"""PostgreSQL-backed aiogram FSM state, shared by successive bot processes."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, DefaultKeyBuilder, StateType, StorageKey
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from topsbottg.models import BotFSMState, BotPaymentCallback


class DatabaseFSMStorage(BaseStorage):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._key_builder = DefaultKeyBuilder(
            prefix="botfsm", with_bot_id=True,
            with_business_connection_id=True, with_destiny=True,
        )

    def _storage_key(self, key: StorageKey) -> str:
        return self._key_builder.build(key)

    @staticmethod
    def _insert(session: AsyncSession):
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            return pg_insert(BotFSMState)
        if dialect == "sqlite":
            return sqlite_insert(BotFSMState)
        raise NotImplementedError(f"Unsupported FSM storage dialect: {dialect}")

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if isinstance(state, State) else state
        async with self._session_factory() as session:
            statement = self._insert(session).values(
                storage_key=self._storage_key(key), state=value, data={}
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[BotFSMState.storage_key],
                    set_={"state": value},
                )
            )
            await session.commit()

    async def set_state_and_data(
        self, key: StorageKey, state: StateType, data: Mapping[str, Any]
    ) -> None:
        value = state.state if isinstance(state, State) else state
        values = dict(data)
        async with self._session_factory() as session:
            statement = self._insert(session).values(
                storage_key=self._storage_key(key), state=value, data=values
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[BotFSMState.storage_key],
                    set_={"state": value, "data": values},
                )
            )
            await session.commit()

    async def lock_state(self, session: AsyncSession, key: StorageKey) -> BotFSMState | None:
        return await session.scalar(
            select(BotFSMState).where(BotFSMState.storage_key == self._storage_key(key)).with_for_update()
        )

    async def lock_or_create_state(self, session: AsyncSession, key: StorageKey) -> BotFSMState:
        existing = await self.lock_state(session, key)
        if existing is not None:
            return existing
        await session.execute(
            self._insert(session)
            .values(storage_key=self._storage_key(key), state=None, data={})
            .on_conflict_do_nothing(index_elements=[BotFSMState.storage_key])
        )
        return await self.lock_state(session, key)

    @staticmethod
    def is_fresh_transition(row: BotFSMState, update_id: int, message_id: int | None) -> bool:
        if message_id is not None and message_id <= max(
            row.payment_message_floor or 0, row.data.get("opened_by_message_id") or 0
        ):
            return False
        if row.last_payment_update_id is None or update_id > row.last_payment_update_id:
            return True
        # The week of Telegram inactivity starts at generation. Our timestamp records
        # processing, which may be up to 24 hours later because Telegram queues updates.
        previous_at = row.last_payment_update_at
        reset_gap = timedelta(days=7) - timedelta(hours=24)
        return previous_at is not None and datetime.now(UTC) - previous_at.replace(tzinfo=UTC) >= reset_gap

    @staticmethod
    def record_transition(row: BotFSMState, update_id: int, message_id: int | None) -> None:
        row.last_payment_update_id = update_id
        row.last_payment_update_at = datetime.now(UTC)
        if message_id is not None:
            row.payment_message_floor = message_id

    async def replace_state_for_update(
        self, key: StorageKey, state: StateType, data: Mapping[str, Any], *,
        update_id: int, message_id: int | None = None, callback_query_id: str | None = None,
    ) -> bool:
        async with self._session_factory() as session:
            row = await self.lock_or_create_state(session, key)
            if callback_query_id is not None:
                if await session.get(BotPaymentCallback, (row.storage_key, callback_query_id)) is not None:
                    return False
                # A repeat remains harmless after Telegram resets its update sequence.
                session.add(BotPaymentCallback(storage_key=row.storage_key, callback_query_id=callback_query_id))
            accepted = self.is_fresh_transition(row, update_id, message_id)
            if accepted:
                self.record_transition(row, update_id, message_id)
                row.state = state.state if isinstance(state, State) else state
                row.data = dict(data)
            await session.commit()
            return accepted

    async def accepts_inbox_input(self, session: AsyncSession, key: StorageKey, message_id: int) -> bool:
        # Legacy MemoryStorage has no recoverable state. A new /start must precede chat capture.
        row = await self.lock_state(session, key)
        return bool(
            row is not None
            and row.inbox_trusted_after_start
            and row.state is None
            and message_id > (row.payment_message_floor or 0)
        )

    async def get_state(self, key: StorageKey) -> str | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(BotFSMState.state).where(BotFSMState.storage_key == self._storage_key(key))
            )

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        values = dict(data)
        async with self._session_factory() as session:
            statement = self._insert(session).values(
                storage_key=self._storage_key(key), state=None, data=values
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[BotFSMState.storage_key],
                    set_={"data": values},
                )
            )
            await session.commit()

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with self._session_factory() as session:
            value = await session.scalar(
                select(BotFSMState.data).where(BotFSMState.storage_key == self._storage_key(key))
            )
            return dict(value or {})

    async def close(self) -> None:
        pass
