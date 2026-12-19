"""Diagnostic acceptance on an isolated Linux Docker host with loopback 18080 free."""

import asyncio
import json
import os
import runpy
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from test_bluegreen_deploy import FAKE_RUNTIME
from test_deploy_script import ROOT

from topsbottg import api
from topsbottg.models import AdminInvitation
from topsbottg.worker import WORKER_SEND_HEALTH_WINDOW, WorkerProgress, run_worker

SCRIPT = ROOT / "scripts/check-runtime.py"
SHA = "a" * 40
SECOND_SHA = "b" * 40


def test_runtime_inventory_unavailable(tmp_path, monkeypatch, capsys):
    namespace = runpy.run_path(str(SCRIPT))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "synthetic"])

    def unavailable(*args):
        raise subprocess.CalledProcessError(1, args, stderr="private text")

    monkeypatch.setitem(namespace["main"].__globals__, "docker", unavailable)
    monkeypatch.chdir(tmp_path)
    assert namespace["main"]() == 2
    output = capsys.readouterr()
    assert not output.err and "private text" not in output.out
    report = json.loads(output.out)
    assert report["status"] == "unknown"
    assert all(check["reason"] == "inventory_unavailable" for check in report["checks"].values())


@pytest.mark.parametrize(("health", "probe", "status", "reason"), [
    ("starting", '{"polling": "heartbeat_missing"}', "starting", "heartbeat_missing"),
    ("healthy", '{"polling": "heartbeat_stale"}', "failed", "heartbeat_stale"),
    ("healthy", "invalid", "unknown", "heartbeat_source_unavailable"),
])
def test_role_signal(health, probe, status, reason, monkeypatch):
    namespace = runpy.run_path(str(SCRIPT))
    evaluate = namespace["background_health"]
    monkeypatch.setitem(evaluate.__globals__, "inspect", lambda _: ((SHA, health, None), None))
    monkeypatch.setitem(evaluate.__globals__, "docker", lambda *_: probe)
    assert evaluate(["a" * 64], ("polling",))["polling"] == {
        "status": status, "reason": reason, "revision": SHA,
    }


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize(("health", "http_status", "worker_signal", "expected"), [
    ("starting", 503, "ok", 2),
    ("starting", 503, "heartbeat_stale", 1),
    ("starting", 502, "ok", 1),
    ("healthy", 503, "ok", 1),
])
def test_http_startup_status(split, health, http_status, worker_signal, expected, tmp_path, monkeypatch, capsys):
    namespace = runpy.run_path(str(SCRIPT))
    main = namespace["main"]
    scope = main.__globals__
    active = "web-blue" if split else "app"
    gateway = "edge" if split else "nginx"
    services = (active, gateway, "polling", "worker") if split else (active, gateway)
    containers = {service: [service] if service in services else [] for service in namespace["SERVICES"]}
    monkeypatch.setitem(scope, "inventory", lambda *_: containers)
    monkeypatch.setitem(scope, "inspect", lambda ids: (
        (SHA, health if ids[0] == active else "healthy", [{"HostIp": "127.0.0.1", "HostPort": "18080"}]), None,
    ))
    monkeypatch.setitem(scope, "local_route", lambda *_: (active, SHA))
    monkeypatch.setitem(scope, "verified_route", lambda *_: (active, SHA, SHA))

    def docker_probe(*args):
        checks = {"polling": "ok", "worker": worker_signal}
        return json.dumps({args[1]: checks[args[1]]} if split else checks)

    monkeypatch.setitem(scope, "docker", docker_probe)
    monkeypatch.setitem(scope, "HTTPConnection", lambda *_a, **_kw: SimpleNamespace(
        request=lambda *_: None, close=lambda: None, getresponse=lambda: SimpleNamespace(status=http_status),
    ))
    (tmp_path / ".deployed-sha").write_text(SHA)
    if split:
        (tmp_path / ".deploy").mkdir()
        (tmp_path / ".deploy/bluegreen.enabled").write_text("enabled")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "synthetic"])

    assert main() == expected
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert checks["http"]["status"] == ("starting" if health == "starting" and http_status == 503 else "failed")
    if worker_signal == "heartbeat_stale":
        assert checks["worker"]["status"] == "failed"


@pytest.mark.asyncio
async def test_worker_health_allows_each_bounded_send(session_factory, settings, monkeypatch):
    async with session_factory() as session:
        invites = [
            AdminInvitation(target_telegram_id=target, created_by_owner_id=123,
                            expires_at=datetime.now(UTC) + timedelta(hours=1))
            for target in (1001, 1002)
        ]
        session.add_all(invites)
        await session.commit()

    progress = WorkerProgress()
    sends = asyncio.Queue()
    stop = asyncio.Event()
    release = [asyncio.Event(), asyncio.Event()]

    class NetworkStub:
        async def send_message(self, chat_id, text, reply_markup=None):
            index = chat_id - 1001
            sends.put_nowait(index)
            await release[index].wait()
            if index == 1:
                stop.set()

    app = api.create_app(settings, session_factory)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        api, "asyncio", SimpleNamespace(get_running_loop=lambda: SimpleNamespace(time=lambda: clock.now)),
    )
    app.state.telegram_health_checked_until = float("inf")
    app.state.telegram_health_ok = True
    task = asyncio.create_task(run_worker(NetworkStub(), session_factory, settings, stop, progress=progress))
    app.state.bot_task = app.state.worker_task = task
    app.state.worker_progress = progress

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for index in range(2):
                assert await asyncio.wait_for(sends.get(), 3) == index
                deadline = progress.send_deadline
                assert deadline is not None
                clock.now = deadline - WORKER_SEND_HEALTH_WINDOW + 32
                app.state.worker_heartbeat = clock.now - 32
                healthy = await client.get("/healthz")
                assert healthy.status_code == 200 and healthy.json()["checks"]["worker"] == "ok"

                clock.now = deadline + .01
                stale = await client.get("/healthz")
                assert stale.status_code == 503 and stale.json()["checks"]["worker"] == "failed"
                release[index].set()
        await asyncio.wait_for(task, 3)
    finally:
        stop.set()
        for event in release:
            event.set()
        await asyncio.wait_for(task, 3)

    assert progress.send_deadline is None and progress.last_send_finished is not None
    async with session_factory() as session:
        for invite in invites:
            settled = await session.get(AdminInvitation, invite.id)
            assert settled.delivery_state == "delivered"


@pytest.mark.skipif(os.getenv("TOPSBOT_RUNTIME_TEST") != "1", reason="requires isolated Linux Docker")
def test_runtime_diagnostics(tmp_path):
    project = "test122-" + uuid4().hex[:12]
    for name in (".dockerignore", "Dockerfile", "docker-compose.yml", "docker-compose.bluegreen.yml",
                 "alembic.ini", "pyproject.toml", "uv.lock"):
        shutil.copy2(ROOT / name, tmp_path / name)
    for name in ("src", "nginx", "frontend", "migrations"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    fake_runtime = FAKE_RUNTIME.replace("main.main()", """
from pathlib import Path
worker = main.run_worker

async def controlled_worker(*args, heartbeat, **kwargs):
    def controlled(stamp):
        if not Path("/tmp/freeze-heartbeat").exists():
            heartbeat(stamp)
    return await worker(*args, heartbeat=controlled, **kwargs)

main.run_worker = controlled_worker
main.main()
""")
    (tmp_path / "fake_runtime.py").write_text(fake_runtime)
    with (tmp_path / "Dockerfile").open("a") as out:
        out.write("\nCOPY fake_runtime.py /app/\n")
    base = tmp_path / "docker-compose.yml"
    base.write_text(base.read_text().replace(
        "    build: .", f"    image: {project}-roles:synthetic\n    build: .\n"
        '    labels:\n      org.opencontainers.image.revision: "${BG_SHA}"',
    ).replace("&& python -m topsbottg", "&& python /app/fake_runtime.py").replace(
        "  nginx:\n", '  nginx:\n    labels:\n      org.opencontainers.image.revision: "${BG_SHA}"\n',
    ))
    overlay = tmp_path / "docker-compose.bluegreen.yml"
    overlay.write_text(overlay.read_text().replace('"-m", "topsbottg"', '"/app/fake_runtime.py"'))
    config = (ROOT / ".env.example").read_text().replace("CHANGE_ME_TELEGRAM_BOT_TOKEN", "123456:synthetic")
    (tmp_path / ".env").write_text(config.replace("CHANGE_ME_NUMERIC_TELEGRAM_IDS", "123"))
    state = tmp_path / ".deploy"
    assets = state / "bluegreen"
    assets.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT")}
    env.update(BG_DIR=str(assets), BG_IMAGE=f"{project}-roles:synthetic", BG_SHA=SHA)

    def compose(*args, split=True):
        files = ("-f", base.name, "-f", overlay.name) if split else ("-f", base.name)
        return subprocess.check_output(
            ("docker", "compose", "-p", project, *files, *args),
            cwd=tmp_path, env=env, text=True, timeout=180, stderr=subprocess.PIPE,
        ).strip()

    def report(code=None):
        output = subprocess.run(
            (sys.executable, SCRIPT, project), cwd=tmp_path, env=env, capture_output=True, text=True, timeout=75,
        )
        assert not output.stderr, output.stderr
        data = json.loads(output.stdout)
        if code is not None:
            assert output.returncode == code, data
        return output.returncode, data

    def wait_ok():
        # Allow Docker's startup healthcheck window on a loaded CI host.
        deadline = time.monotonic() + 100
        while True:
            code, data = report()
            if code == 0:
                return data
            assert time.monotonic() < deadline, data
            time.sleep(.5)

    def record(label, data):
        print(f"{label} {json.dumps(data, sort_keys=True)}", flush=True)

    def public(path="/healthz"):
        try:
            return httpx.get(f"http://127.0.0.1:18080{path}", timeout=5, trust_env=False).status_code
        except httpx.TimeoutException:
            return None

    def select(slot, revision):
        release = tmp_path / revision
        release.mkdir(exist_ok=True)
        if not (release / "nginx").exists():
            shutil.copytree(tmp_path / "nginx", release / "nginx")
        make_config = runpy.run_path(str(ROOT / "scripts/deploy-bluegreen.py"))["nginx_config"]
        (assets / "current.conf").write_text(make_config(release, slot))
        (assets / "verified-route").write_text(f"{slot} {revision} {SHA}")

    try:
        (tmp_path / ".deployed-sha").write_text(SHA)
        compose("up", "-d", "--build", "--wait", "nginx", split=False)
        data = wait_ok()
        assert data["mode"] == "combined"
        record("combined idle", data)
        assert public("/_internal/background-health") == 404
        compose("stop", "nginx", "app", split=False)
        (state / "bluegreen.enabled").write_text("enabled\n")
        select("web-blue", SHA)
        compose("up", "-d", "--no-build", "--wait", "web-blue", "polling", "worker")
        compose("up", "-d", "--wait", "edge")
        data = wait_ok()
        assert data["mode"] == "bluegreen" and data["checks"]["route"]["slot"] == "web-blue"
        record("blue idle", data)

        for service, key in (("polling", "polling"), ("worker", "worker"), ("web-blue", "web")):
            compose("stop", "-t", "8", service)
            _, data = report(1)
            assert data["checks"][key]["reason"] == "container_missing"
            if key != "web":
                assert public() == 200 and data["checks"]["http"]["status"] == "ok"
            else:
                assert public() in (None, 502, 504) and data["checks"]["http"]["status"] == "failed"
            record(f"{service} stopped", data)
            compose("start", service)
            record(f"{service} recovered", wait_ok())

        compose("exec", "-T", "worker", "touch", "/tmp/freeze-heartbeat")
        time.sleep(31)
        _, data = report(1)
        assert data["checks"]["worker"]["reason"] == "heartbeat_stale" and public() == 200
        record("worker heartbeat frozen", data)
        compose("exec", "-T", "worker", "rm", "/tmp/freeze-heartbeat")
        record("worker heartbeat recovered", wait_ok())

        route_path = assets / "verified-route"
        route_ref = route_path.read_text()
        route_path.unlink()
        _, data = report(2)
        assert data["checks"]["route"]["reason"] == "revision_reference_unavailable"
        record("revision source unavailable", data)
        route_path.write_text(route_ref)

        compose("up", "-d", "--no-build", "--wait", "web-green")
        select("web-green", SECOND_SHA)
        _, data = report(1)
        assert data["checks"]["route"]["slot"] == "web-blue"
        assert data["checks"]["route"]["reason"] == "route_revision_mismatch"
        record("route before reload", data)
        compose("exec", "-T", "edge", "nginx", "-s", "reload", "-c", "/srv/top/current.conf")
        data = wait_ok()
        assert data["checks"]["route"]["slot"] == "web-green"
        assert data["checks"]["route"]["revision"] == SECOND_SHA
        assert data["checks"]["web"]["revision"] == SHA
        assert len(compose("ps", "-q", "polling", "worker").splitlines()) == 2
        record("green active with blue standby", data)

        compose("up", "-d", "--no-deps", "--no-build", "app")
        _, data = report(1)
        assert data["checks"]["topology"]["reason"] == "combined_and_split_running"
        record("combined and split overlap", data)
        compose("stop", "-t", "8", "app")
        record("split topology recovered", wait_ok())

        compose("up", "-d", "--no-deps", "--no-build", "--scale", "polling=2", "polling")
        _, data = report(1)
        assert data["checks"]["topology"]["reason"] == "duplicate_containers"
        assert data["checks"]["polling"]["reason"] == "duplicate_containers"
        record("duplicate polling", data)
        compose("up", "-d", "--no-deps", "--no-build", "--scale", "polling=1", "polling")
        record("singleton restored", wait_ok())
    finally:
        try:
            compose("--profile", "legacy", "down", "--volumes", "--timeout", "8")
        finally:
            subprocess.run(
                ("docker", "image", "rm", f"{project}-roles:synthetic"), env=env, capture_output=True, timeout=30,
            )
