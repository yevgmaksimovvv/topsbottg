"""Measure payout finalization and test cross-process cancellation on a disposable PG16 database."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

import pytest
from sqlalchemy import case, event, exists, insert, select, text, update
from sqlalchemy.ext.asyncio import create_async_engine

from topsbottg.db import make_session_factory
from topsbottg.models import Base, Payout, PayoutRecipient, PayoutStatus, RecipientStatus, User
from topsbottg.services import (
    ADMIN_EVENT_PAYOUT_CHANGED,
    ADMIN_EVENT_PAYOUTS_CHANGED,
    cancel_payout,
    claim_pending_recipients,
    finalize_payout_after_worker,
    get_payout,
    payout_send_lock,
    queue_admin_events,
    queue_payout_ready,
)
from topsbottg.worker import process_recipient


def schema_engine(url, schema):
    return create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema, "statement_timeout": "15000"}}
    )


@asynccontextmanager
async def isolated_schema(url):
    schema = f"payout_perf_{uuid4().hex}"
    engine = schema_engine(url, schema)
    try:
        async with engine.begin() as conn:
            version = int((await conn.exec_driver_sql("SHOW server_version_num")).scalar_one())
            assert 160000 <= version < 170000, "PostgreSQL 16 is required"
            await conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
            await conn.run_sync(Base.metadata.create_all)
        yield engine, schema
    finally:
        try:
            async with engine.begin() as conn:
                await conn.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        finally:
            await engine.dispose()


async def seed(factory, statuses):
    async with factory() as session:
        payout = Payout(
            period_start_day=1,
            period_start_month=9,
            period_end_day=30,
            period_end_month=9,
            message_template="Synthetic payout",
            status=PayoutStatus.sending.value,
            created_by_telegram_id=1000,
        )
        session.add(payout)
        await session.flush()
        users = (
            await session.scalars(
                insert(User).returning(User.id, sort_by_parameter_order=True),
                [{"telegram_id": 2000 + i, "full_name": "Synthetic recipient"} for i in range(len(statuses))],
            )
        ).all()
        recipients = (
            await session.scalars(
                insert(PayoutRecipient).returning(PayoutRecipient.id, sort_by_parameter_order=True),
                [
                    {"payout_id": payout.id, "user_id": user_id, "status": status}
                    for user_id, status in zip(users, statuses, strict=True)
                ],
            )
        ).all()
        await session.execute(text("ANALYZE payout_recipients"))
        await session.commit()
        return payout.id, recipients


async def finalize_with_exists(session, payout):
    # Benchmark candidate. The guarded write and notification path match production.
    payout = await session.scalar(
        select(Payout).where(Payout.id == payout.id).with_for_update().execution_options(populate_existing=True)
    )
    if payout is None or payout.deleted_at is not None or payout.status != PayoutStatus.sending.value:
        return None

    recipients = select(PayoutRecipient.id).where(PayoutRecipient.payout_id == payout.id)
    has_active = exists(
        recipients.where(PayoutRecipient.status.in_([RecipientStatus.pending, RecipientStatus.sending]))
    )
    has_failed = exists(recipients.where(PayoutRecipient.status == RecipientStatus.failed))
    decision = case(
        (has_active, PayoutStatus.sending.value),
        (has_failed, PayoutStatus.partially_failed.value),
        (exists(recipients), PayoutStatus.sent.value),
    )
    next_status = await session.scalar(select(decision))
    if next_status is None or next_status == PayoutStatus.sending.value:
        return None

    payout.status = next_status
    await session.flush()
    await queue_payout_ready(session, payout.id)
    queue_admin_events(
        session,
        [
            (ADMIN_EVENT_PAYOUT_CHANGED, {"payout_id": payout.id, "reason": "finalize_payout_after_worker"}),
            (ADMIN_EVENT_PAYOUTS_CHANGED, {"payout_id": payout.id, "reason": "finalize_payout_after_worker"}),
        ],
    )
    return payout


def recipient_scan_rows(plan):
    rows = 0
    if plan.get("Relation Name") == PayoutRecipient.__tablename__:
        rows = (plan["Actual Rows"] + plan.get("Rows Removed by Filter", 0)
                + plan.get("Rows Removed by Index Recheck", 0)) * plan["Actual Loops"]
    return rows + sum(recipient_scan_rows(child) for child in plan.get("Plans", []))


@dataclass
class FinalizerMetrics:
    transactions: int = 0
    transaction_ms: float = 0
    statements: int = 0
    cursor_ms: float = 0
    status_statements: int = 0
    status_rows_returned: int = 0
    status_cursor_ms: float = 0
    explain_execution_ms: float = 0
    explain_rows_scanned: int = 0


class FinalizerProbe:
    def __init__(self, engine, *, explain):
        self.metrics = FinalizerMetrics()
        self.active = False
        self.explain = explain
        self.primary = False
        event.listen(engine.sync_engine, "before_cursor_execute", self.before)
        event.listen(engine.sync_engine, "after_cursor_execute", self.after)

    def before(self, conn, cursor, statement, parameters, context, executemany):
        if self.active and not statement.startswith("EXPLAIN"):
            context.payout_bench_started = perf_counter()

    def after(self, conn, cursor, statement, parameters, context, executemany):
        if not hasattr(context, "payout_bench_started"):
            return
        elapsed = (perf_counter() - context.payout_bench_started) * 1000
        self.metrics.statements += 1
        self.metrics.cursor_ms += elapsed
        if not self.primary or "FROM payout_recipients" not in statement:
            return

        self.primary = False
        self.metrics.status_statements += 1
        assert cursor.rowcount >= 0
        self.metrics.status_rows_returned += cursor.rowcount
        self.metrics.status_cursor_ms += elapsed
        if self.explain:
            result = conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + statement, parameters
            ).scalar_one()
            plan = json.loads(result)[0] if isinstance(result, str) else result[0]
            self.metrics.explain_execution_ms += plan["Execution Time"]
            self.metrics.explain_rows_scanned += recipient_scan_rows(plan["Plan"])


SCENARIOS = {
    "success": PayoutStatus.sent.value,
    "failure": PayoutStatus.partially_failed.value,
    "pending": PayoutStatus.sending.value,
}
FINALIZERS = {"list": finalize_payout_after_worker, "exists": finalize_with_exists}


async def measure_finalizer(url, size, scenario, variant, *, explain=False):
    async with isolated_schema(url) as (engine, _):
        factory = make_session_factory(engine)
        payout_id, ids = await seed(factory, [RecipientStatus.pending.value] * size)
        finalize = FINALIZERS[variant]
        probe = FinalizerProbe(engine, explain=explain)
        settled = size - 1 if scenario == "pending" else size
        for offset, recipient_id in enumerate(ids[:settled]):
            status = (
                RecipientStatus.failed.value
                if scenario == "failure" and offset == size // 2
                else RecipientStatus.payment_required.value
            )
            # Commit settlement before the production finalization transaction.
            async with factory.begin() as session:
                await session.execute(
                    update(PayoutRecipient).where(PayoutRecipient.id == recipient_id).values(status=status)
                )
            async with factory() as session:
                started = perf_counter()
                probe.primary = probe.active = True
                payouts = await session.scalars(
                    select(Payout)
                    .where(Payout.id == payout_id, Payout.deleted_at.is_(None), Payout.status == PayoutStatus.sending)
                    .order_by(Payout.id)
                )
                for payout in payouts:
                    await finalize(session, payout)
                await session.commit()
                probe.active = False
                probe.metrics.transactions += 1
                probe.metrics.transaction_ms += (perf_counter() - started) * 1000
                assert not probe.primary, "Finalization did not execute its status probe"
                assert payout.status == (
                    SCENARIOS[scenario] if offset == settled - 1 else PayoutStatus.sending.value
                )
        async with factory() as session:
            assert (await session.get(Payout, payout_id)).status == SCENARIOS[scenario]
        assert probe.metrics.status_statements == settled
        assert probe.metrics.status_rows_returned == settled * (size if variant == "list" else 1)
        return asdict(probe.metrics)


async def cancel_child(schema, payout_id):
    if re.fullmatch(r"payout_perf_[0-9a-f]{32}", schema) is None:
        raise ValueError("Invalid payout benchmark schema")
    # The second interpreter has an independent in-memory payout lock registry.
    engine = schema_engine(os.environ["POSTGRES_TEST_URL"], schema)
    try:
        async with make_session_factory(engine)() as session:
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            await session.commit()
            print(pid, flush=True)
            assert sys.stdin.readline().strip() == "cancel"
            started = perf_counter()
            async with payout_send_lock(payout_id, session):
                acquired = perf_counter()
                payout = await get_payout(session, payout_id)
                assert payout is not None
                await cancel_payout(session, payout, actor_telegram_id=1000)
            committed = perf_counter()
        print(json.dumps({"started": started, "acquired": acquired, "committed": committed}), flush=True)
    finally:
        await engine.dispose()


class PausedSender:
    def __init__(self):
        self.calls = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.entered_at = 0.0
        self.returned_at = 0.0

    async def send_message(self, chat_id, text, reply_markup=None):
        self.calls.append(chat_id)
        self.entered_at = perf_counter()
        self.started.set()
        await self.release.wait()
        self.returned_at = perf_counter()


async def wait_for_advisory_lock(factory, cancel_pid):
    async with factory() as session:
        while True:
            blockers = await session.scalar(
                text(
                    "SELECT pg_blocking_pids(pid) FROM pg_stat_activity "
                    "WHERE pid = :pid AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
                ),
                {"pid": cancel_pid},
            )
            if blockers:
                return blockers
            # Statistics snapshots are transaction scoped.
            await session.rollback()
            await asyncio.sleep(0.005)


async def measure_cancellation(url, delay, *, size=3):
    async with isolated_schema(url) as (engine, schema):
        factory = make_session_factory(engine)
        payout_id, (first, claimed, pending, *_) = await seed(
            factory, [RecipientStatus.sending] * 2 + [RecipientStatus.pending] * (size - 2)
        )
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            str(Path(__file__).resolve()),
            "--cancel-child",
            schema,
            str(payout_id),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env={**os.environ, "POSTGRES_TEST_URL": url},
        )
        worker = None
        bot = PausedSender()
        try:
            async with asyncio.timeout(15):
                cancel_pid = int(await child.stdout.readline())
                worker_started = perf_counter()
                worker = asyncio.create_task(process_recipient(bot, factory, None, first))
                await bot.started.wait()
                child.stdin.write(b"cancel\n")
                await child.stdin.drain()
                async with asyncio.TaskGroup() as group:
                    wait = group.create_task(wait_for_advisory_lock(factory, cancel_pid))
                    group.create_task(asyncio.sleep(delay))
                assert len(wait.result()) == 1
                assert not worker.done() and child.returncode is None
                bot.release.set()
                await worker
                worker_ms = (perf_counter() - worker_started) * 1000
                timestamps = json.loads(await child.stdout.readline())
                assert await child.wait() == 0
        finally:
            bot.release.set()
            if worker is not None and not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            if child.returncode is None:
                child.kill()
                await child.wait()

        assert bot.entered_at <= timestamps["started"] < bot.returned_at
        assert bot.returned_at <= timestamps["acquired"] < timestamps["committed"]
        # The second recipient had already been claimed before the cancellation.
        await process_recipient(bot, factory, None, claimed)
        async with factory() as session:
            assert await claim_pending_recipients(session, limit=1) == []
            assert (await session.get(Payout, payout_id)).status == PayoutStatus.cancelled
            assert (await session.get(PayoutRecipient, first)).status == RecipientStatus.payment_required
            assert (await session.get(PayoutRecipient, claimed)).status == RecipientStatus.cancelled
            assert (await session.get(PayoutRecipient, pending)).status == RecipientStatus.pending
        assert bot.calls == [2000]
        return {
            "requested_delay_ms": delay * 1000,
            "fake_send_ms": (bot.returned_at - bot.entered_at) * 1000,
            "worker_ms": worker_ms,
            "cancel_lock_ms": (timestamps["acquired"] - timestamps["started"]) * 1000,
            "cancel_total_ms": (timestamps["committed"] - timestamps["started"]) * 1000,
            "sends_after_cancel_commit": len(bot.calls) - 1,
        }


@pytest.mark.parametrize(
    "schema",
    ["outside-benchmark", "payout_perf_" + "a" * 31, "payout_perf_" + "A" * 32, "payout_perf_" + "a" * 32 + "\n"],
)
async def test_cancel_child_rejects_non_benchmark_schema_before_engine_creation(monkeypatch, schema):
    def unexpected_engine(*args):
        pytest.fail("The child tried to create an engine for an invalid schema")

    monkeypatch.setenv("POSTGRES_TEST_URL", "unused-synthetic-dsn")
    monkeypatch.setattr(sys.modules[__name__], "schema_engine", unexpected_engine)
    with pytest.raises(ValueError, match="Invalid payout benchmark schema"):
        await cancel_child(schema, 42)


@pytest.mark.postgres
async def test_payout_cancellation_waits_for_inflight_delivery():
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL required")
    await measure_cancellation(url, 0.02)


@pytest.mark.postgres
@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_payout_finalizer_benchmark_covers_each_outcome(scenario):
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL required")
    for variant in FINALIZERS:
        await measure_finalizer(url, 5, scenario, variant, explain=True)


def medians(samples):
    return {key: round(median(sample[key] for sample in samples), 3) for key in samples[0]}


async def benchmark(url):
    async with isolated_schema(url) as (engine, _), engine.connect() as conn:
        for setting in ("server_version", "shared_buffers", "work_mem", "synchronous_commit"):
            value = (await conn.exec_driver_sql(f"SHOW {setting}")).scalar_one()
            print(f"{setting}={value}", flush=True)
    print(f"python={platform.python_version()}, repeats=3", flush=True)
    for size in (50, 500, 2000):
        for scenario in SCENARIOS:
            timed = {variant: [] for variant in FINALIZERS}
            explained = {variant: [] for variant in FINALIZERS}
            for repeat in range(3):
                order = tuple(FINALIZERS) if repeat % 2 == 0 else tuple(reversed(FINALIZERS))
                for variant in order:
                    timed[variant].append(await measure_finalizer(url, size, scenario, variant))
                    explained[variant].append(await measure_finalizer(url, size, scenario, variant, explain=True))
            for variant in FINALIZERS:
                result = medians(timed[variant])
                plans = medians(explained[variant])
                result.update({k: v for k, v in plans.items() if k.startswith("explain_")})
                print(json.dumps({"size": size, "scenario": scenario, "variant": variant, **result}), flush=True)
    await benchmark_cancellation(url)


async def benchmark_cancellation(url):
    for size in (50, 500, 2000):
        for delay in (0.05, 0.2):
            result = medians([await measure_cancellation(url, delay, size=size) for _ in range(3)])
            print(json.dumps({"size": size, **result}), flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--cancel-child":
        asyncio.run(cancel_child(sys.argv[2], int(sys.argv[3])))
    else:
        asyncio.run(benchmark(os.environ["POSTGRES_TEST_URL"]))
