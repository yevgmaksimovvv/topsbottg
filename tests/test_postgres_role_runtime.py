from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetMe, GetUpdates, SendMessage
from aiogram.types import Message
from aiogram.types import User as TelegramUser
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

import topsbottg.api as api
import topsbottg.main as runtime
import topsbottg.worker as delivery_worker
from topsbottg.admin_events import PostgresAdminEvents
from topsbottg.chat_outbox import create_outgoing_message
from topsbottg.db import make_session_factory
from topsbottg.models import (
    AdminEventsCredential,
    Base,
    ChatMessageOutbox,
    Conversation,
    Payout,
    PayoutRecipient,
    User,
)
from topsbottg.services import queue_admin_event

pytestmark = pytest.mark.postgres


class FakeTelegram(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.polling = asyncio.Event()
        self.sending = asyncio.Event()
        self.release = asyncio.Event()
        self.sent = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("unexpected stream")
        yield

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return TelegramUser(id=bot.id, is_bot=True, first_name="Synthetic")
        if isinstance(method, GetUpdates):
            self.polling.set()
            await asyncio.sleep(0.01)
            return []
        if isinstance(method, SendMessage):
            self.sending.set()
            await self.release.wait()
            self.sent.append(method.chat_id)
            return Message.model_validate({
                "message_id": 1, "date": 1, "chat": {"id": method.chat_id, "type": "private"},
            })
        raise AssertionError(f"unexpected method: {type(method).__name__}")


@pytest.fixture
async def production_like(settings, monkeypatch, tmp_path):
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL required")
    schema = f"ci_runtime_{uuid4().hex}"
    admin_engine = create_async_engine(url)
    async with admin_engine.begin() as conn:
        assert int(await conn.scalar(text("SHOW server_version_num"))) // 10000 == 16
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))

    def make_engine(_settings, *, dedicated=False):
        kwargs = {"poolclass": NullPool} if dedicated else {}
        return create_async_engine(url, connect_args={"server_settings": {"search_path": schema}}, **kwargs)

    transports = []

    def make_bot(_settings):
        transport = FakeTelegram()
        transports.append(transport)
        return Bot("91822:synthetic", session=transport)

    async def fake_ready(*args, **kwargs):
        return True

    monkeypatch.setattr(runtime, "make_engine", make_engine)
    monkeypatch.setattr(runtime, "build_bot", make_bot)
    monkeypatch.setattr(api, "check_telegram_ready", fake_ready)
    effective = settings.model_copy(update={"database_url": url, "chat_staging_dir": str(tmp_path)})
    engine = make_engine(effective)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield effective, engine, transports
    finally:
        for transport in transports:
            transport.release.set()
        await engine.dispose()
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()


def role_app(settings, role):
    return runtime.create_runtime(settings.model_copy(update={"topsbot_role": role}))


async def managed_client(app, stack):
    await stack.enter_async_context(app.router.lifespan_context(app))
    return await stack.enter_async_context(AsyncClient(transport=ASGITransport(app=app), base_url="https://test"))


def stream_endpoint(app):
    return next(route.endpoint for route in app.routes if getattr(route, "path", None) == "/api/admin/events")


async def test_events_credentials_and_committed_signals_cross_web_slots(
    production_like, admin_init_data, monkeypatch,
):
    settings, engine, transports = production_like

    async def telegram_forbidden(*args, **kwargs):
        raise AssertionError("web readiness attempted to call Telegram")

    monkeypatch.setattr(api, "check_telegram_ready", telegram_forbidden)
    async with AsyncExitStack() as stack:
        blue = role_app(settings, "web")
        green = role_app(settings, "web")
        blue_http = await managed_client(blue, stack)
        green_http = await managed_client(green, stack)
        checks = {"database": "ok", "events": "ok"}
        assert (await blue_http.get("/healthz")).json()["checks"] == checks
        assert (await green_http.get("/healthz")).json()["checks"] == checks
        assert not any(bot.polling.is_set() for bot in transports)
        headers = {"X-Telegram-Init-Data": admin_init_data}

        async def issue(client):
            response = await client.post("/api/admin/events-token", headers=headers)
            assert response.status_code == 200
            assert response.json() == {"expires_in": 300}
            return response.cookies["topsbottg_events"]

        token = await issue(blue_http)
        async with engine.connect() as conn:
            stored_hash = await conn.scalar(select(AdminEventsCredential.token_hash))
            assert stored_hash != token and len(stored_hash) == 64

        response = await stream_endpoint(green)(token=token)
        with pytest.raises(api.HTTPException) as replay:
            await stream_endpoint(blue)(token=token)
        assert replay.value.status_code == 403

        racing = await issue(green_http)
        outcomes = await asyncio.gather(
            stream_endpoint(green)(token=racing), stream_endpoint(blue)(token=racing), return_exceptions=True,
        )
        responses = [outcome for outcome in outcomes if not isinstance(outcome, Exception)]
        assert len(responses) == 1
        assert [outcome.status_code for outcome in outcomes if isinstance(outcome, Exception)] == [403]
        stream = response.body_iterator
        try:
            assert "event: ping" in await anext(stream)
            listener = asyncio.create_task(anext(stream))
            async with blue.state.session_factory() as session:
                await session.execute(text("SELECT 1"))
                queue_admin_event(session, "chat.changed", {"conversation_id": 1, "text": "PRIVATE"})
                await session.rollback()

                await session.execute(text("SELECT 1"))
                nested = await session.begin_nested()
                queue_admin_event(session, "chat.changed", {"conversation_id": 2})
                await nested.commit()
                await session.rollback()

                await session.execute(text("SELECT 1"))
                nested = await session.begin_nested()
                queue_admin_event(session, "chat.changed", {"conversation_id": 3})
                await nested.rollback()
                queue_admin_event(
                    session, "chat.changed", {"conversation_id": 88, "text": "PRIVATE", "profile": "PRIVATE"},
                )
                done, _ = await asyncio.wait([listener], timeout=0.1)
                assert not done
                await session.commit()
            received = await asyncio.wait_for(listener, timeout=2)
            assert received == 'event: chat.changed\ndata: {"conversation_id":88}\n\n'
            async with blue.state.session_factory() as session:
                await session.execute(text("SELECT 1"))
                queue_admin_event(session, "directory_changed", {"telegram_id": 88, "name": "PRIVATE"})
                await session.commit()
            assert await asyncio.wait_for(anext(stream), timeout=2) == "event: directory_changed\ndata: {}\n\n"
        finally:
            await stream.aclose()

        expired = await issue(green_http)
        async with engine.begin() as conn:
            await conn.execute(update(AdminEventsCredential).values(expires_at=text("now() - interval '1 second'")))
        with pytest.raises(api.HTTPException) as error:
            await stream_endpoint(blue)(token=expired)
        assert error.value.status_code == 403
        await issue(blue_http)
        async with engine.connect() as conn:
            assert len((await conn.execute(select(AdminEventsCredential))).all()) == 1


async def test_listener_closes_sse_on_disconnect_and_restores_readiness(production_like, admin_init_data):
    settings, engine, _ = production_like
    app = role_app(settings, "web")
    async with AsyncExitStack() as stack:
        client = await managed_client(app, stack)
        issued = await client.post("/api/admin/events-token", headers={"X-Telegram-Init-Data": admin_init_data})
        response = await stream_endpoint(app)(token=issued.cookies["topsbottg_events"])
        stream = response.body_iterator
        assert "event: ping" in await anext(stream)

        bus = app.state.admin_events_broadcaster
        assert isinstance(bus, PostgresAdminEvents)
        async with engine.connect() as conn:
            await conn.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND query LIKE 'LISTEN %topsbottg_admin_events_v1%'"
            ))
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), timeout=2)
        assert (await client.get("/healthz")).status_code == 503
        await asyncio.wait_for(bus.ready.wait(), timeout=5)
        assert (await client.get("/healthz")).status_code == 200


async def test_duplicate_polling_cannot_start_and_lock_passes_on_shutdown(production_like):
    settings, _, transports = production_like
    first = role_app(settings, "polling")
    second = role_app(settings, "polling")
    async with AsyncExitStack() as stack:
        client = await managed_client(first, stack)
        await asyncio.wait_for(transports[0].polling.wait(), timeout=2)
        async with asyncio.timeout(2):
            while (await client.get("/healthz")).status_code != 200:
                await asyncio.sleep(0.01)

        assert (await client.get("/api/admin/me")).status_code == 404
        with pytest.raises(RuntimeError, match="already running"):
            async with second.router.lifespan_context(second):
                pytest.fail("duplicate polling entered lifespan")
        assert not transports[1].polling.is_set()

    async with second.router.lifespan_context(second):
        await asyncio.wait_for(transports[2].polling.wait(), timeout=2)


async def terminate_role_lock(engine, key):
    async with engine.connect() as conn:
        terminated = await conn.scalar(
            text(
                "SELECT pg_terminate_backend(pid, 2000) FROM pg_locks "
                "WHERE locktype = 'advisory' AND granted AND objsubid = 1 "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "AND classid = :high AND objid = :low"
            ),
            {"high": (key >> 32) & 0xFFFFFFFF, "low": key & 0xFFFFFFFF},
        )
        assert terminated is True


async def test_polling_lock_loss_cancels_active_request_before_old_lifespan_ends(production_like, monkeypatch):
    settings, engine, transports = production_like
    first = role_app(settings, "polling")
    replacement = role_app(settings, "polling")
    signals = []
    active_polls = set()
    started_polls = []
    make_request = FakeTelegram.make_request

    async def hold_poll(self, bot, method, timeout=None):
        if not isinstance(method, GetUpdates):
            return await make_request(self, bot, method, timeout)
        started_polls.append((self, set(active_polls)))
        active_polls.add(self)
        self.polling.set()
        try:
            await asyncio.Future()
        finally:
            active_polls.remove(self)

    monkeypatch.setattr(FakeTelegram, "make_request", hold_poll)
    # Delay the old lifespan shutdown, like a server still draining HTTP.
    monkeypatch.setattr(runtime, "os", SimpleNamespace(getpid=os.getpid, kill=lambda *args: signals.append(args)))
    async with AsyncExitStack() as stack:
        old_client = await managed_client(first, stack)
        await asyncio.wait_for(transports[0].polling.wait(), timeout=2)

        await terminate_role_lock(engine, 91822)
        await managed_client(replacement, stack)
        await asyncio.wait_for(transports[1].polling.wait(), timeout=2)
        assert started_polls == [(transports[0], set()), (transports[1], set())]
        assert first.state.stop_event.is_set()
        assert len(signals) == 1
        assert first.state.bot_task.done()
        assert (await old_client.get("/healthz")).status_code == 503


async def test_role_does_not_start_if_lock_is_lost_during_preflight(production_like, monkeypatch):
    settings, engine, transports = production_like
    app = role_app(settings, "polling")
    signals = []

    async def lose_lock(*args):
        await terminate_role_lock(engine, 91822)

    monkeypatch.setattr(runtime, "run_startup_preflight", lose_lock)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(getpid=os.getpid, kill=lambda *args: signals.append(args)))
    with pytest.raises(RuntimeError, match="lost database lock"):
        async with app.router.lifespan_context(app):
            pytest.fail("polling reached readiness without its lock")
    assert not transports[0].polling.is_set()
    assert signals == []


async def test_worker_lock_loss_blocks_new_claims_before_lifespan_ends(production_like, monkeypatch):
    settings, engine, _ = production_like
    first = role_app(settings, "worker")
    replacement = role_app(settings, "worker")
    cleaning = asyncio.Event()
    release_cleanup = asyncio.Event()
    claims = []
    claim_pending = delivery_worker.claim_pending_recipients

    async def hold_cleanup(*args):
        cleaning.set()
        await release_cleanup.wait()

    async def record_claim(*args, **kwargs):
        claims.append(asyncio.current_task())
        return await claim_pending(*args, **kwargs)

    monkeypatch.setattr(delivery_worker, "cleanup_staging", hold_cleanup)
    monkeypatch.setattr(delivery_worker, "claim_pending_recipients", record_claim)
    monkeypatch.setattr(runtime, "os", SimpleNamespace(getpid=os.getpid, kill=lambda *args: None))

    async with AsyncExitStack() as stack:
        await managed_client(first, stack)
        try:
            await asyncio.wait_for(cleaning.wait(), timeout=2)
            await terminate_role_lock(engine, -428)
            await asyncio.wait_for(first.state.stop_event.wait(), timeout=2)
            assert not first.state.worker_task.done()
        finally:
            release_cleanup.set()
        await asyncio.wait_for(first.state.worker_task, timeout=2)
        assert claims == []

        client = await managed_client(replacement, stack)
        async with asyncio.timeout(2):
            while (await client.get("/healthz")).status_code != 200:
                await asyncio.sleep(0.01)
        assert claims == [replacement.state.worker_task]


@pytest.mark.parametrize("delivery", ["payout", "chat"])
async def test_worker_replacement_waits_for_inflight_delivery_and_does_not_repeat(production_like, delivery):
    settings, engine, transports = production_like
    first = role_app(settings, "worker")
    next_worker = role_app(settings, "worker")
    async with make_session_factory(engine)() as session:
        user = User(telegram_id=991, full_name="Synthetic recipient")
        session.add(user)
        await session.flush()
        if delivery == "payout":
            payout = Payout(
                period_start_day=1, period_start_month=1, period_end_day=15, period_end_month=1,
                message_template="Тест уведомления", created_by_telegram_id=123, status="sending",
            )
            session.add(payout)
            await session.flush()
            session.add(PayoutRecipient(user_id=user.id, payout_id=payout.id))
        else:
            conversation = Conversation(user_id=user.id)
            session.add(conversation)
            await session.flush()
            await create_outgoing_message(
                session, conversation_id=conversation.id, admin_telegram_id=123,
                idempotency_key="test-key", text="Тест уведомления",
            )
        await session.commit()

    lifespan = first.router.lifespan_context(first)
    await lifespan.__aenter__()
    stopping = None
    try:
        await asyncio.wait_for(transports[0].sending.wait(), timeout=2)
        stopping = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await first.state.stop_event.wait()
        with pytest.raises(RuntimeError, match="already running"):
            async with next_worker.router.lifespan_context(next_worker):
                pytest.fail("duplicate worker entered lifespan")
        assert not stopping.done()
    finally:
        transports[0].release.set()
        if stopping is None:
            await lifespan.__aexit__(None, None, None)
        else:
            await asyncio.wait_for(stopping, timeout=3)

    async with AsyncExitStack() as stack:
        client = await managed_client(next_worker, stack)
        async with asyncio.timeout(3):
            while (await client.get("/healthz")).status_code != 200:
                await asyncio.sleep(0.01)
        assert not transports[2].sending.is_set()
    async with engine.connect() as conn:
        if delivery == "payout":
            assert await conn.scalar(select(PayoutRecipient.status)) == "payment_required"
        else:
            result = await conn.execute(select(ChatMessageOutbox.status, ChatMessageOutbox.attempts))
            assert result.one() == ("sent", 1)
    assert transports[0].sent == [991]
