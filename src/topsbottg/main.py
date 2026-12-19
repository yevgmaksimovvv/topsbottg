from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import AsyncExitStack, asynccontextmanager, suppress

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import GetUpdates
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from topsbottg.admin_events import PostgresAdminEvents
from topsbottg.api import check_database_ready, create_app, get_readiness_checks
from topsbottg.bot import build_router
from topsbottg.config import Settings, get_settings
from topsbottg.db import make_engine, make_session_factory
from topsbottg.fsm_storage import DatabaseFSMStorage
from topsbottg.logging_utils import log_event
from topsbottg.worker import WorkerProgress, run_worker, worker_heartbeat_status

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ROLE_LOCK_CHECK_INTERVAL = 3
ROLE_LOCK_CHECK_TIMEOUT = 3
POLLING_HEARTBEAT_MAX_AGE = 60
# Let the former owner detect a broken connection and cancel its long poll.
POLLING_HANDOVER_SECONDS = ROLE_LOCK_CHECK_INTERVAL + ROLE_LOCK_CHECK_TIMEOUT + 0.25


class HealthzAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, (tuple, list)) or len(args) < 5:
            return True
        _client_addr, method, path, _http_version, status_code = args[:5]
        return not (
            (method == "GET" and path == "/healthz" and status_code == 200)
            or (method == "GET" and path.split("?", 1)[0] == "/api/admin/events")
        )


def install_access_log_filters() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(log_filter, HealthzAccessLogFilter) for log_filter in access_logger.filters):
        access_logger.addFilter(HealthzAccessLogFilter())


async def run_startup_preflight(settings: Settings, session_factory) -> None:
    checks = await get_readiness_checks(settings, session_factory)
    failed_checks = [name for name, status in checks.items() if status != "ok"]
    if failed_checks:
        log_event(
            logger,
            "ERROR",
            "app_startup_failed",
            "Проверка запуска не пройдена",
            reason=",".join(failed_checks),
            db_ready=checks.get("database") == "ok",
            telegram_ready=checks.get("telegram") == "ok",
        )
        logger.error("startup readiness failed: %s", ", ".join(failed_checks))
        raise RuntimeError("startup readiness failed")
    log_event(
        logger,
        "INFO",
        "app_startup_ready",
        "Проверки запуска успешно пройдены",
        db_ready=True,
        telegram_ready=True,
    )


class PollingDispatcher(Dispatcher):
    async def drain_updates(self) -> None:
        # aiogram stops getUpdates before its shutdown callbacks, but still owns
        # any update tasks it started. Keep the bot session and lock until they finish.
        await asyncio.gather(*self._handle_update_tasks, return_exceptions=True)


def create_bot_dispatcher(session_factory, settings: Settings) -> PollingDispatcher:
    dispatcher = PollingDispatcher(
        storage=DatabaseFSMStorage(session_factory),
        events_isolation=SimpleEventIsolation(),
    )
    dispatcher.include_router(build_router(session_factory, settings))
    return dispatcher


def build_bot(settings: Settings) -> Bot:
    return Bot(token=settings.bot_token)


@asynccontextmanager
async def lock_background_roles(engine, keys: list[int], on_loss):
    # NULL pool: closing this connection releases the session locks. A normal
    # pooled connection would keep them when returned to the pool.
    async with engine.connect() as dedicated:
        connection = (await dedicated.get_raw_connection()).driver_connection
        for key in keys:
            acquired = await connection.fetchval("SELECT pg_try_advisory_lock($1::bigint)", key, timeout=5)
            if not acquired:
                raise RuntimeError("background role is already running")
        probe_lock = asyncio.Lock()

        def disconnected(_connection) -> None:
            on_loss()

        async def verify_lock() -> None:
            try:
                async with probe_lock:
                    await connection.execute("SELECT 1", timeout=ROLE_LOCK_CHECK_TIMEOUT)
            except Exception as exc:
                on_loss()
                raise RuntimeError("background role lost database lock") from exc

        async def monitor() -> None:
            with suppress(RuntimeError):
                while True:
                    await asyncio.sleep(ROLE_LOCK_CHECK_INTERVAL)
                    await verify_lock()

        connection.add_termination_listener(disconnected)
        monitor_task = asyncio.create_task(monitor(), name="role-lock")
        try:
            yield verify_lock
        finally:
            connection.remove_termination_listener(disconnected)
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)


def create_runtime(settings: Settings) -> FastAPI:
    role = settings.topsbot_role
    polling = role in ("combined", "polling")
    worker = role in ("combined", "worker")
    web = role in ("combined", "web")
    engine = make_engine(settings)
    session_factory = make_session_factory(engine)
    postgres = engine.dialect.name == "postgresql"
    dedicated = make_engine(settings, dedicated=True) if postgres else None
    broadcaster = PostgresAdminEvents(dedicated) if web and dedicated is not None else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            stack.push_async_callback(engine.dispose)
            if dedicated is not None:
                stack.push_async_callback(dedicated.dispose)
            if role != "combined" and not postgres:
                raise RuntimeError("split roles require PostgreSQL")
            log_event(
                logger,
                "INFO",
                "app_startup_started",
                "Приложение запускается",
                mini_app_url_present=bool(settings.mini_app_url),
                bot_token_present=bool(settings.bot_token),
                admin_ids_count=len(settings.admin_ids_set),
            )
            stop_event = app.state.stop_event = asyncio.Event()
            active_get_updates = None
            started = False
            bot = build_bot(settings)
            stack.push_async_callback(bot.session.close)
            if web:
                app.state.bot = bot  # HTTP attachment endpoints use the Bot API on demand.

            def restart_if_background_task_stops(task: asyncio.Task) -> None:
                if stop_event.is_set():
                    return
                error = None if task.cancelled() else task.exception()
                logger.error(
                    "Background task %s stopped unexpectedly: %s",
                    task.get_name(), type(error).__name__ if error else "normal exit",
                )
                os.kill(os.getpid(), signal.SIGTERM)

            def role_lock_lost() -> None:
                if stop_event.is_set():
                    return
                stop_event.set()
                if active_get_updates is not None:
                    active_get_updates.cancel()
                logger.error("Background role lost database lock")
                if started:
                    os.kill(os.getpid(), signal.SIGTERM)

            verify_lock = None
            if dedicated is not None and (polling or worker):
                keys = []
                if polling:
                    keys.append(bot.id)
                if worker:
                    keys.append(-428)
                verify_lock = await stack.enter_async_context(lock_background_roles(dedicated, keys, role_lock_lost))
                polling_start_at = asyncio.get_running_loop().time() + POLLING_HANDOVER_SECONDS
            if polling or worker:
                await run_startup_preflight(settings, session_factory)

            listener_task = None
            try:
                if broadcaster is not None:
                    listener_task = asyncio.create_task(broadcaster.run(), name="admin-events-listener")
                    async with asyncio.timeout(10):
                        await broadcaster.ready.wait()

                if verify_lock is not None:
                    if polling:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(
                                stop_event.wait(), timeout=polling_start_at - asyncio.get_running_loop().time(),
                            )
                    if stop_event.is_set():
                        raise RuntimeError("background role lost database lock")
                    await verify_lock()
                    if stop_event.is_set():
                        raise RuntimeError("background role lost database lock")

                async def track_polling(make_request, bot, method):
                    nonlocal active_get_updates
                    if not isinstance(method, GetUpdates):
                        return await make_request(bot, method)
                    if stop_event.is_set():
                        raise asyncio.CancelledError
                    active_get_updates = asyncio.current_task()
                    try:
                        result = await make_request(bot, method)
                        if stop_event.is_set():
                            raise asyncio.CancelledError
                        app.state.polling_heartbeat = asyncio.get_running_loop().time()
                        return result
                    finally:
                        active_get_updates = None

                if polling:
                    dispatcher = create_bot_dispatcher(session_factory, settings)
                    dispatcher.shutdown.register(dispatcher.drain_updates)
                    bot.session.middleware.register(track_polling)
                    app.state.dispatcher = dispatcher
                    app.state.bot_task = asyncio.create_task(
                        dispatcher.start_polling(bot, handle_signals=False, close_bot_session=False),
                        name="telegram-polling",
                    )
                    app.state.bot_task.add_done_callback(restart_if_background_task_stops)
                if worker:
                    app.state.worker_progress = WorkerProgress()
                    app.state.worker_task = asyncio.create_task(
                        run_worker(
                            bot, session_factory, settings, stop_event,
                            heartbeat=lambda stamp: setattr(app.state, "worker_heartbeat", stamp),
                            progress=app.state.worker_progress,
                        ),
                        name="delivery-worker",
                    )
                    app.state.worker_task.add_done_callback(restart_if_background_task_stops)

                started = True
                yield
            finally:
                stop_event.set()
                if listener_task is not None:
                    listener_task.cancel()
                    await asyncio.gather(listener_task, return_exceptions=True)
                bot_task = getattr(app.state, "bot_task", None)
                if bot_task is not None:
                    if not bot_task.done():
                        try:
                            await app.state.dispatcher.stop_polling()
                        except RuntimeError:
                            bot_task.cancel()
                    await asyncio.gather(bot_task, return_exceptions=True)
                worker_task = getattr(app.state, "worker_task", None)
                if worker_task is not None:
                    await asyncio.gather(worker_task, return_exceptions=True)

    def background_status(name: str) -> str:
        task = getattr(app.state, "bot_task" if name == "polling" else "worker_task", None)
        if app.state.stop_event.is_set():
            return "stopping"
        if task is None or task.done():
            return "task_stopped"
        stamp = getattr(app.state, f"{name}_heartbeat", None)
        now = asyncio.get_running_loop().time()
        if name == "worker":
            return worker_heartbeat_status(stamp, now, app.state.worker_progress)
        if stamp is None:
            return "heartbeat_missing"
        if now - stamp > POLLING_HEARTBEAT_MAX_AGE:
            return "heartbeat_stale"
        return "ok"

    async def background_health(request: Request) -> JSONResponse:
        if request.client is None or request.client.host != "127.0.0.1":
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return JSONResponse({
            name: background_status(name)
            for name, enabled in (("polling", polling), ("worker", worker)) if enabled
        })

    async def split_healthz() -> JSONResponse:
        try:
            async with asyncio.timeout(5):
                database_ready = await check_database_ready(session_factory)
        except TimeoutError:
            database_ready = False
        checks = {"database": database_ready}
        if role == "web":
            checks["events"] = broadcaster is not None and broadcaster.ready.is_set()
        else:
            checks[role] = background_status(role) == "ok"
        ready = all(checks.values()) and not app.state.stop_event.is_set()
        return JSONResponse(
            {"status": "ok" if ready else "error", "checks": {
                name: "ok" if healthy else "failed" for name, healthy in checks.items()
            }},
            status_code=200 if ready else 503,
        )

    if web:
        app = create_app(settings, session_factory, broadcaster=broadcaster, lifespan=lifespan)
    else:
        app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    if polling or worker:
        app.add_api_route("/_internal/background-health", background_health, methods=["GET"], include_in_schema=False)
    if role != "combined":
        if web:
            # The web role does not depend on the Bot API health probe.
            app.state.role_healthz = split_healthz
        else:
            app.add_api_route("/healthz", split_healthz, methods=["GET"])
    return app


def main() -> None:
    settings = get_settings()
    install_access_log_filters()
    uvicorn.run(
        create_runtime(settings), host=settings.app_host, port=settings.app_port,
        timeout_graceful_shutdown=20,
    )


if __name__ == "__main__":
    main()
