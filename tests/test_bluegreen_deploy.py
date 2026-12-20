"""Run only on an isolated Linux Docker host with loopback 18080 free."""

import json
import os
import re
import runpy
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from conftest import make_init_data
from test_deploy_script import ROOT, _git, _production_checkout

FAKE_RUNTIME = """
import asyncio
import socket
from pathlib import Path

from fastapi import Request, Response
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import GetMe, GetUpdates
from aiogram.types import User
from topsbottg import api, main

async def ready(*args, **kwargs):
    return True

async def local(self, bot, method, timeout=None):
    if isinstance(method, GetMe):
        return User(id=bot.id, is_bot=True, first_name="Test", username="fake_bot")
    if isinstance(method, GetUpdates):
        await asyncio.sleep(.2)
        return []
    raise RuntimeError("real transport forbidden")

original_create_app = api.create_app
original_worker = main.run_worker

async def slow_worker(*args, **kwargs):
    await original_worker(*args, **kwargs)
    if Path("/tmp/synthetic-slow-stop").exists():
        await asyncio.sleep(8)
        Path("/var/lib/topsbottg/chat-staging/slow-stop").touch()

main.run_worker = slow_worker

def create_app(*args, **kwargs):
    app = original_create_app(*args, **kwargs)

    @app.middleware("http")
    async def fail_readiness(request, call_next):
        if request.url.path == "/healthz" and Path("/tmp/synthetic-unhealthy").exists():
            return Response(status_code=503)
        return await call_next(request)

    @app.post("/api/synthetic/slow")
    async def slow_upload(request: Request):
        return {"container": socket.gethostname(), "body": (await request.body()).decode()}

    return app

api.create_app = create_app
main.create_app = create_app
api.check_telegram_ready = ready
AiohttpSession.make_request = local
main.main()
"""


def test_phase_budget_after_python_subprocess_timeout(tmp_path, monkeypatch):
    namespace = runpy.run_path(str(ROOT / "scripts/deploy-bluegreen.py"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEPLOY_STOP_AT", str(int(time.time()) + 4))
    deploy = namespace["Deployment"]("test", tmp_path / ("a" * 40))
    deploy.start_phase("replace-worker")
    pid_file = tmp_path / "child-pid"
    with pytest.raises(subprocess.TimeoutExpired):
        namespace["run"]("bash", "-c", 'sleep 60 & echo "$!" > child-pid; wait', timeout=4)
    stat = Path("/proc", pid_file.read_text().strip(), "stat")
    deadline = time.monotonic() + 2
    while stat.exists() and time.monotonic() < deadline:
        time.sleep(.05)
    if stat.exists():
        # PID 1 may not have reaped the plugin yet, but it no longer runs.
        assert stat.read_text().split(") ", 1)[1][0] == "Z"
    with pytest.raises(namespace["PhaseBudgetExceeded"], match="before route-switch"):
        deploy.start_phase("route-switch")


def test_role_dependencies():
    needs = runpy.run_path(str(ROOT / "scripts/deploy-bluegreen.py"))["needs_code"]
    for service in ("web-blue", "polling", "worker"):
        assert not needs(["frontend/app.js", "scripts/backup.sh"], service)
        assert needs(["src/topsbottg/services.py"], service)
        assert needs(["migrations/new.py"], service)
        assert needs(["src/topsbottg/worker.py"], service) == (service == "worker")


def test_unhealthy_background_is_replaceable(tmp_path, monkeypatch):
    namespace = runpy.run_path(str(ROOT / "scripts/deploy-bluegreen.py"))
    monkeypatch.chdir(tmp_path)
    sha = "a" * 40
    release = tmp_path / sha
    for key in ("BG_DIR", "BG_SHA", "BG_IMAGE"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv(key, "")
    deployment = namespace["Deployment"]("test", release)
    deployment.services = {"worker": {"environment": {"TOPSBOT_ROLE": "worker"}}}
    deployment.container = lambda _: {
        "Config": {"Env": ["TOPSBOT_ROLE=worker"], "Labels": {
            namespace["REVISION"]: sha, "com.docker.compose.project.working_dir": str(release),
        }},
        "State": {"Running": True, "Paused": False, "Restarting": False, "Health": {"Status": "unhealthy"}},
        "Mounts": [{"Destination": "/var/lib/topsbottg/chat-staging", "Name": "test_chat_staging", "RW": True}],
    }
    container = deployment.container("worker")
    deployment.container = lambda _: container
    deployment.changes = lambda _: ["frontend/app.js"]
    with pytest.raises(namespace["ReleaseError"], match="Unhealthy"):
        deployment.revision("worker", replacing=True)
    deployment.changes = lambda _: ["src/topsbottg/worker.py"]
    container["State"]["Health"]["Status"] = "starting"
    with pytest.raises(namespace["ReleaseError"], match="starting"):
        deployment.revision("worker", replacing=True)
    container["State"]["Health"]["Status"] = "unhealthy"
    assert deployment.revision("worker", replacing=True) is None
    with pytest.raises(namespace["ReleaseError"], match="Unhealthy"):
        deployment.revision("worker")


@pytest.mark.parametrize(("port", "status", "cache", "buffering", "error"), [
    (18080, 503, "no-cache", "no", "Endpoint check failed"),
    (18080, 200, "no-cache", "no", "Endpoint check failed"),
    (18080, 401, "no-store", "no", "Expected no-cache"),
    (18080, 401, "no-cache", None, "Unexpected SSE buffering header"),
    (18080, 401, "no-cache", "no", None),
    ("test.invalid", 401, "no-cache", None, None),
])
def test_recovery_sse_response(monkeypatch, port, status, cache, buffering, error):
    namespace = runpy.run_path(str(ROOT / "scripts/deploy-bluegreen.py"))
    request = namespace["request"]
    headers = {
        "Content-Type": "application/json",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'self'",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": cache,
        "X-Accel-Buffering": buffering,
    }
    connection = Mock()
    response = connection.getresponse.return_value
    response.status = status
    response.getheader.side_effect = headers.get
    response.read.return_value = b'{"detail":"token required"}'
    transport = "HTTPSConnection" if isinstance(port, str) else "HTTPConnection"
    monkeypatch.setitem(request.__globals__, transport, Mock(return_value=connection))
    if error:
        with pytest.raises(namespace["ReleaseError"], match=error):
            request(port, "/api/admin/events", 401, "json")
        response.read.assert_not_called()
    else:
        assert request(port, "/api/admin/events", 401, "json") == response.read.return_value
    connection.request.assert_called_once_with("GET", "/api/admin/events")
    connection.close.assert_called_once()


@pytest.mark.parametrize(("flag", "value"), [("Running", False), ("Paused", True), ("Restarting", True)])
def test_running_check_rejects_stale_health(flag, value):
    namespace = runpy.run_path(str(ROOT / "scripts/deploy-bluegreen.py"))
    state = {"Running": True, "Paused": False, "Restarting": False, "Health": {"Status": "healthy"}}
    state[flag] = value
    with pytest.raises(namespace["ReleaseError"], match="worker is not running normally"):
        namespace["require_running"]({"State": state}, "worker")


def test_reuse_waits_for_old_workers(tmp_path, monkeypatch):
    namespace = runpy.run_path(str(ROOT / "scripts/deploy-bluegreen.py"))
    cls = namespace["Deployment"]
    deployment = cls.__new__(cls)
    deployment.drain = tmp_path / "worker-drain.json"
    route = ("web-blue", "a" * 40)
    deployment.live = lambda: route
    instance = ["container", "started"]
    deployment.edge_instance = lambda: instance
    deployment.drain.write_text(json.dumps({"edge": instance, "route": route, "pids": ["10"], "confirmed": 100}))
    elapsed = 130

    class Clock:
        @staticmethod
        def monotonic():
            return elapsed

        @staticmethod
        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

    monkeypatch.setitem(cls.wait_reusable.__globals__, "time", Clock)
    deployment.edge_workers = lambda: {"10": "nginx: worker process", "11": "nginx: worker process"}
    with pytest.raises(namespace["ReleaseError"], match="slot was preserved"):
        deployment.wait_reusable(route)
    assert elapsed == 130 + namespace["DRAIN_LIMIT"]
    deployment.edge_workers = lambda: {"11": "nginx: worker process is shutting down"}
    with pytest.raises(namespace["ReleaseError"], match="slot was preserved"):
        deployment.wait_reusable(route)
    started = elapsed
    deployment.edge_workers = lambda: (
        {"11": "nginx: worker process is shutting down"} if elapsed < started + 32 else
        {"12": "nginx: worker process"}
    )
    deployment.wait_reusable(route)
    assert elapsed == started + 32
    deployment.wait_reusable(route)
    assert elapsed == started + 32

    deployment.drain.unlink()
    deployment.wait_reusable(route)
    assert elapsed == started + 32 + namespace["WORKER_SHUTDOWN"]


@pytest.mark.skipif(os.getenv("TOPSBOT_BLUEGREEN_TEST") != "1", reason="requires isolated Docker")
def test_release_asset_cache(tmp_path):
    namespace = runpy.run_path(str(ROOT / "scripts/deploy-bluegreen.py"))
    probe, config, prepare = (namespace[name] for name in ("probe", "nginx_config", "prepare_assets"))
    previous, current = "a" * 40, "b" * 40
    root = tmp_path / "edge"
    assets = root / "assets"
    assets.mkdir(parents=True)
    for sha in (previous, current):
        release = tmp_path / sha
        shutil.copytree(ROOT / "frontend", release / "frontend")
        with (release / "frontend/app.js").open("a") as entry:
            entry.write(f"\n// Cache fixture {sha}\n")
        prepare(release, assets / sha)
        shutil.copytree(ROOT / "nginx", release / "nginx")
    # Non-SHA path with an existing JS file distinguishes cache policy from file lookup.
    shutil.copytree(assets / current, assets / "unversioned")
    upstream = """
    server {
        listen 8000;
        default_type application/json;
        location = /healthz { return 200 '{}'; }
        location /api/ { return 401 '{}'; }
    }
"""

    def manifest(sha):
        return config(tmp_path / sha, "web-blue").replace("http {", "http {" + upstream, 1)

    old_manifest = manifest(previous).replace(
        'add_header Cache-Control $release_asset_cache always;', 'add_header Cache-Control "no-store" always;',
    )
    (root / "previous.conf").write_text(old_manifest)
    (root / "current.conf").write_text(manifest(current))
    container = subprocess.check_output(
        ["docker", "create", "-p", "127.0.0.1::80", "--add-host", "web-blue:127.0.0.1", "nginx:1.27-alpine",
         "nginx", "-c", "/srv/top/current.conf", "-g", "daemon off;"], text=True,
    ).strip()
    try:
        subprocess.run(["docker", "cp", str(root), f"{container}:/srv/top"], check=True, timeout=20)
        subprocess.run(["docker", "start", container], check=True, timeout=20)
        address = subprocess.check_output(["docker", "port", container, "80/tcp"], text=True).strip()
        port = int(address.rsplit(":", 1)[1])
        prefix = f"/miniapp/releases/{current}/"
        old_prefix = f"/miniapp/releases/{previous}/"
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                          headers={"Connection": "close"}) as client:
            for _ in range(50):
                try:
                    if client.get("/healthz").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(.1)
            else:
                pytest.fail("Test gateway did not become ready")
            probe(port, current, previous, check_sse=True)
            immutable = "public, max-age=31536000, immutable"

            def check(path, status, cache, headers=None, method="GET"):
                response = client.request(method, path, headers=headers)
                assert response.status_code == status, (path, response.status_code)
                assert response.headers.get_list("Cache-Control") == [cache], path
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert response.headers["Referrer-Policy"] == "no-referrer"
                assert "default-src 'self'" in response.headers["Content-Security-Policy"]
                return response

            old_script = check(old_prefix + "app.js", 200, immutable).content
            script = check(prefix + "app.js", 200, immutable)
            assert current.encode() in script.content and previous.encode() in old_script
            etag = script.headers["ETag"]
            check(prefix + "app.js", 200, immutable, method="HEAD")
            check(prefix + "app.js", 304, immutable, {"If-None-Match": etag})
            assert check(prefix + "app.js", 200, immutable, {"Range": "bytes=0-4"}).content == script.content
            check(prefix + "app.js", 200, immutable, {"Range": "bytes=99999999-"})
            check(prefix + "app.js", 412, "no-store", {"If-Match": '"unknown"'})
            for path in ("/miniapp/", "/miniapp/app.js", "/miniapp/download.html", prefix + "download.html",
                         prefix + "index.html", "/miniapp/releases/unversioned/app.js"):
                check(path, 200, "no-store")
            check(prefix + "missing.js", 404, "no-store")
            check(f"/miniapp/releases/{'c' * 40}/app.js", 404, "no-store")
            check("/api/admin/me", 401, "no-store")
            check("/api/admin/events", 401, "no-cache")

            subprocess.run(
                ["docker", "exec", container, "cp", "/srv/top/previous.conf", "/srv/top/current.conf"],
                check=True, timeout=10,
            )
            for args in (("-t",), ("-s", "reload")):
                subprocess.run(["docker", "exec", container, "nginx", *args, "-c", "/srv/top/current.conf"],
                               check=True, timeout=10)
            for _ in range(50):
                if old_prefix.encode() in client.get("/miniapp/").content:
                    break
                time.sleep(.1)
            else:
                pytest.fail("Previous release did not become active")
            probe(port, previous, current, check_sse=True, allow_legacy_cache=True)
            assert check(old_prefix + "app.js", 200, "no-store").content == old_script
            with pytest.raises(namespace["ReleaseError"], match="Unexpected release asset cache policy"):
                probe(port, previous, current)
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, timeout=20)


@pytest.mark.skipif(os.getenv("TOPSBOT_BLUEGREEN_TEST") != "1", reason="requires isolated Linux Docker")
@pytest.mark.parametrize("scenario", ["switch", "recover_api"])
def test_switch(tmp_path, scenario):
    project, _, fake = _production_checkout(tmp_path)
    for stub in ("docker", "curl"):
        (fake / stub).unlink()
    files = ("Dockerfile", ".dockerignore", ".gitignore", "docker-compose.yml", "docker-compose.bluegreen.yml",
             "pyproject.toml", "uv.lock", "alembic.ini")
    for filename in files:
        shutil.copy2(ROOT / filename, project / filename)
    for directory in ("src", "migrations", "scripts", "frontend", "nginx"):
        shutil.copytree(ROOT / directory, project / directory, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "*.pyc"))
    name = ("test98-" if scenario == "recover_api" else "test82-") + uuid4().hex[:12]
    token = "123456:synthetic"
    config = (ROOT / ".env.example").read_text().replace("CHANGE_ME_TELEGRAM_BOT_TOKEN", token)
    config = config.replace("CHANGE_ME_NUMERIC_TELEGRAM_IDS", "123")
    (project / ".env").write_text(f"COMPOSE_PROJECT_NAME={name}\n" + config)
    (project / "fake_runtime.py").write_text(FAKE_RUNTIME)
    with (project / "Dockerfile").open("a") as out:
        out.write("\nCOPY fake_runtime.py /app/\n")
    overlay = project / "docker-compose.bluegreen.yml"
    overlay.write_text(overlay.read_text().replace('"-m", "topsbottg"', '"/app/fake_runtime.py"'))
    _git(project, "add", *files, "fake_runtime.py", "src", "migrations", "scripts", "frontend", "nginx")
    (project / ".deploy").mkdir()
    (project / ".deploy/bluegreen.enabled").write_text("enabled\n")
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT")}
    env.update(PROJECT_DIR=str(project), PATH=f"{fake}:{env['PATH']}", WORKTREE_MODE_LOG=str(tmp_path / "git.log"),
               DOCKER_CALL_LOG=str(tmp_path / "docker.log"), BG_DIR=str(project / ".deploy/bluegreen"),
               BG_IMAGE=name + "-roles:unused", BG_SHA="0" * 40)

    def compose(*args):
        return subprocess.check_output(
            ["docker", "compose", "-p", name, "-f", "docker-compose.yml", "-f", overlay.name, *args],
            cwd=project, env=env, text=True, timeout=100,
        ).strip()

    def commit(file=None, text=""):
        if file:
            with (project / file).open("a") as target:
                target.write(text)
            _git(project, "add", file)
        _git(project, "commit", "-m", "Synthetic release")
        sha = _git(project, "rev-parse", "HEAD")
        _git(project, "update-ref", "refs/remotes/origin/main", sha)
        return sha

    def deploy(sha, *, success=True, recovery=False):
        started = time.monotonic()
        script = project / "scripts/deploy-production.sh"
        command = ["bash", str(script), sha]
        if recovery:
            command.append("--recover-blue-green")
        result = subprocess.run(command, cwd=project, env=env, capture_output=True, timeout=420, text=True)
        print(f"deploy {sha[:8]} {time.monotonic() - started:.2f}s: {result.returncode}", flush=True)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        if success:
            assert (project / ".deployed-sha").read_text().strip() == sha
            assert not (project / ".deploy-in-progress").exists()
        return result

    def ids():
        services = ("postgres", "web-blue", "polling", "worker", "edge")
        return {service: compose("ps", "-q", service) for service in services}

    def route():
        return compose("exec", "-T", "edge", "wget", "-qO-", "http://127.0.0.1:8089/")

    def get(path):
        response = httpx.get("http://127.0.0.1:18080" + path, timeout=3, trust_env=False,
                             headers={"X-Telegram-Init-Data": make_init_data(token, 123)})
        assert response.status_code == 200 and response.content, (path, response.status_code)
        return response.content

    events_url = "http://127.0.0.1:18080/api/admin/events"

    def ticket():
        response = httpx.post(events_url + "-token", trust_env=False,
                              headers={"X-Telegram-Init-Data": make_init_data(token, 123)})
        assert response.status_code == 200
        return {"Cookie": "topsbottg_events=" + response.cookies["topsbottg_events"]}

    def query(sql):
        return compose("exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                       "-U", "topsbottg_app", "-d", "topsbottg", "-c", sql)

    stop = threading.Event()
    durations = []
    errors = []

    def observe():
        while not stop.wait(.1):
            try:
                started = time.monotonic()
                get("/healthz")
                get("/api/admin/me")
                html = get("/miniapp/")
                for file in ("app.js", "styles.css"):
                    asset = html.split(b'"/miniapp/releases/')[1 if file == "styles.css" else 2].split(b'"')[0]
                    assert file.encode() in asset
                    get("/miniapp/releases/" + asset.decode())
                durations.append(time.monotonic() - started)
            except Exception as exc:
                errors.append(str(exc))

    thread = threading.Thread(target=observe)
    try:
        first = commit()
        compose("up", "-d", "--wait", "postgres")
        deploy(first)
        assert route() == "web-blue " + first
        baseline = ids()
        assert all(baseline.values())
        query("CREATE TABLE release_witness AS SELECT 42 AS value")
        if scenario == "recover_api":
            root = project / ".deploy/bluegreen"
            verified = root / "verified-route"
            old_route = verified.read_bytes()
            current = root / "current.conf"
            config = current.read_text()
            schema = query("SELECT version_num FROM alembic_version")
            initial = time.monotonic()
            stage_file = "/var/lib/topsbottg/chat-staging/recovery-witness"
            compose("exec", "-T", "web-blue", "sh", "-c", f"printf synthetic > {stage_file}")

            def note(message):
                print(f"recovery +{time.monotonic() - initial:.2f}s {message}", flush=True)

            def wait_healthy(service, expected):
                container = compose("ps", "-q", service)
                for _ in range(90):
                    status = subprocess.check_output(
                        ["docker", "inspect", "-f", "{{.State.Health.Status}}", container],
                        cwd=project, env=env, text=True, timeout=5,
                    ).strip()
                    if status == expected:
                        return
                    time.sleep(1)
                pytest.fail(f"{service} did not become {expected}")

            def failed(sha, *, recovery=True, diagnostic):
                result = deploy(sha, recovery=recovery, success=False)
                assert diagnostic in result.stderr
                assert "[deploy] SUCCESS" not in result.stdout
                assert verified.read_bytes() == old_route
                assert (project / ".deployed-sha").read_text().strip() == first

            compose("exec", "-T", "web-blue", "touch", "/tmp/synthetic-unhealthy")
            wait_healthy("web-blue", "unhealthy")
            assert httpx.get("http://127.0.0.1:18080/healthz", trust_env=False).status_code == 503
            target = commit("frontend/app.js", "\n// API recovery fixture\n")
            failed(target, recovery=False, diagnostic="Unhealthy or starting service")
            assert not compose("ps", "-q", "web-green") and route() == "web-blue " + first
            note("standard release halted, blue unhealthy, green absent")
            compose("pause", "edge")
            try:
                failed(target, diagnostic="edge is not running normally.")
                assert not compose("ps", "-q", "web-green")
            finally:
                compose("unpause", "edge")
            note("unavailable edge blocked candidate")
            current.write_text(config + "\n# inconsistent configuration\n")
            failed(target, diagnostic="Conflicting gateway state")
            assert route() == "web-blue " + first and not compose("ps", "-q", "web-green")
            current.write_text(config)
            note("conflicting route file blocked candidate")

            compose("pause", "postgres")
            try:
                failed(target, diagnostic="PostgreSQL readiness check failed")
                assert route() == "web-blue " + first and not compose("ps", "-q", "web-green")
            finally:
                compose("unpause", "postgres")
            note("unavailable PostgreSQL blocked candidate")
            for service in ("postgres", "polling", "worker"):
                wait_healthy(service, "healthy")

            compose("pause", "worker")
            try:
                failed(target, diagnostic="worker is not running normally.")
                assert route() == "web-blue " + first and not compose("ps", "-q", "web-green")
            finally:
                compose("unpause", "worker")
            wait_healthy("worker", "healthy")
            note("paused worker blocked candidate")

            migration = project / "migrations/env.py"
            unchanged = migration.read_text()
            incompatible = commit(str(migration), "\n# changed migrations\n")
            failed(incompatible, diagnostic="Migration files differ")
            assert not compose("ps", "-q", "web-green")
            migration.write_text(unchanged)
            _git(project, "add", str(migration))
            note("migration manifest mismatch blocked candidate")

            worker = project / "src/topsbottg/worker.py"
            unchanged = worker.read_text()
            incompatible = commit(str(worker), "\n# changed background role\n")
            failed(incompatible, diagnostic="Candidate requires changes to background roles.")
            assert not compose("ps", "-q", "web-green")
            worker.write_text(unchanged)
            _git(project, "add", str(worker))
            note("pending worker code blocked candidate and release marker")

            template = project / "nginx/templates/default.conf.template"
            valid = template.read_text()
            template.write_text(valid.replace("location = /api/admin/events {",
                                              "location = /api/admin/events { return 503;"))
            _git(project, "add", str(template))
            broken = commit()
            failed(broken, diagnostic="Endpoint check failed.")
            assert route() == "web-blue " + first
            wait_healthy("web-green", "healthy")
            note("candidate SSE returned 503; route and release markers remained at blue")

            template.write_text(valid)
            _git(project, "add", str(template))
            recovered = commit()
            deploy(recovered, recovery=True)
            assert route() == "web-green " + recovered
            assert verified.read_text().split() == ["web-green", recovered, recovered]
            wait_healthy("web-green", "healthy")
            wait_healthy("web-blue", "unhealthy")
            assert ids() == baseline
            assert get("/healthz") and get("/api/admin/me")
            assert f'/miniapp/releases/{recovered}/app.js'.encode() in get("/miniapp/")
            assert b"API recovery fixture" in get(f"/miniapp/releases/{recovered}/app.js")
            assert get(f"/miniapp/releases/{recovered}/styles.css")
            assert get(f"/miniapp/releases/{first}/app.js")
            unauthenticated = httpx.get(events_url, trust_env=False, timeout=5)
            assert unauthenticated.status_code == 401
            assert unauthenticated.headers["Cache-Control"] == "no-cache"
            assert unauthenticated.headers["X-Accel-Buffering"] == "no"
            with httpx.stream("GET", events_url, headers=ticket(), trust_env=False, timeout=8) as stream:
                assert stream.status_code == 200
                lines = stream.iter_lines()
                assert next(lines) == "event: ping"
                query("""NOTIFY topsbottg_admin_events_v1, '["users_changed",{}]'""")
                assert any(line == "event: users_changed" for _, line in zip(range(9), lines, strict=False))
            note("green healthy, blue unhealthy, HTTP, versioned static assets and new SSE verified")
            assert query("SELECT version_num FROM alembic_version") == schema
            assert query("SELECT value FROM release_witness") == "42"
            assert compose("exec", "-T", "web-green", "cat", stage_file) == "synthetic"
            assert query("SELECT string_agg(objid::text, ',' ORDER BY objid) FROM pg_locks WHERE locktype = 'advisory'"
                         " AND granted AND (classid, objid) IN ((0, 123456), (4294967295, 4294966868))"
                         ) == "123456,4294966868"
            note("schema and staging witness preserved; PostgreSQL and background identities unchanged, one lock each")
            return

        thread.start()
        time.sleep(2)
        assert durations and not errors
        print(f"Before: {len(durations)} cycles, worst {max(durations):.3f}s")
        durations.clear()
        ui = commit("frontend/app.js", "\n// new UI\n")
        deploy(ui)
        assert ids() == baseline
        assert get(f"/miniapp/releases/{ui}/app.js") != get(f"/miniapp/releases/{first}/app.js")
        host = commit("scripts/backup.sh", "\n# host only\n")
        deploy(host)
        assert ids() == baseline
        compose("exec", "-T", "worker", "touch", "/tmp/synthetic-slow-stop")
        worker_release = commit("src/topsbottg/worker.py", "\n# Worker-only release\n")
        worker_result = deploy(worker_release)
        elapsed = re.search(r"phase=replace-worker elapsed_s=(\d+\.\d+)", worker_result.stdout)
        assert elapsed and 8 <= float(elapsed[1]) < 570, worker_result.stdout
        compose("exec", "-T", "worker", "test", "-f", "/var/lib/topsbottg/chat-staging/slow-stop")
        assert ids()["worker"] != baseline["worker"]
        assert all(ids()[service] == baseline[service] for service in baseline if service != "worker")
        print(f"Graceful worker replacement: {elapsed[1]}s, shutdown witness present", flush=True)
        for slot in ("web-green", "web-blue"):
            credential = ticket()
            sha = commit("src/topsbottg/api.py", "\n# API release\n")
            deploy(sha)
            assert route() == slot + " " + sha
            assert compose("ps", "-q", "postgres") == baseline["postgres"]
            assert compose("ps", "-q", "edge") == baseline["edge"]
            assert get(f"/miniapp/releases/{first}/app.js")
            # Establish the stream on a different process than the issuer. Reuse must fail.
            with httpx.stream("GET", events_url, headers=credential, trust_env=False, timeout=8) as stream:
                assert stream.status_code == 200
                lines = stream.iter_lines()
                assert next(lines) == "event: ping"
                query("""NOTIFY topsbottg_admin_events_v1, '["users_changed",{}]'""")
                assert any(line == "event: users_changed" for _, line in zip(range(9), lines, strict=False))
            assert httpx.get(events_url, headers=credential, trust_env=False).status_code == 403
            assert get("/api/admin/me")
        assert query("SELECT value FROM release_witness") == "42"
        good_route = route()
        deploy(first, success=False)  # origin/main advanced
        assert route() == good_route
        template = project / "nginx/templates/default.conf.template"
        valid = template.read_text()
        broken = commit(str(template), "\ninvalid_directive;\n")
        deploy(broken, success=False)
        assert route() == good_route
        template.write_text(valid.replace("location = /healthz {", "location = /healthz { return 503;"))
        _git(project, "add", str(template))
        deploy(commit(), success=False)
        assert route() == good_route
        template.write_text(valid)
        _git(project, "add", str(template))
        # Missing transitive modules must block a switch, even with a valid entry script.
        bootstrap = project / "frontend/js/bootstrap.js"
        module = bootstrap.read_text()
        bootstrap.unlink()
        _git(project, "add", str(bootstrap))
        deploy(commit(), success=False)
        assert route() == good_route
        bootstrap.write_text(module)
        _git(project, "add", str(bootstrap))
        # Terminate the host deploy process group before and after reload.
        controller = project / "scripts/deploy-bluegreen.py"
        original = controller.read_text()
        schema = query("SELECT version_num FROM alembic_version")
        for after_switch in (False, True):
            hook = "            probe(18080, self.sha, previous)" if after_switch else (
                '        self.start_phase("route-switch-and-verification")'
            )
            indent = hook[:len(hook) - len(hook.lstrip())]
            checkpoint = project / ".deploy/interrupt-ready"
            checkpoint.unlink(missing_ok=True)
            normal_deploy = original.index("    def deploy(self,")
            instrumented = original[:normal_deploy] + original[normal_deploy:].replace(
                hook,
                f'{indent}(self.root.parent / "interrupt-ready").touch()\n'
                f'{indent}time.sleep(60)\n' + hook,
                1,
            )
            assert instrumented != original
            controller.write_text(instrumented)
            _git(project, "add", str(controller))
            interrupted = commit("src/topsbottg/api.py", "\n# Interrupted API release\n")
            command = ["bash", str(project / "scripts/deploy-production.sh"), interrupted]
            with subprocess.Popen(command, cwd=project, env=env, text=True, start_new_session=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as runner:
                try:
                    deadline = time.monotonic() + 300
                    while not checkpoint.exists() and runner.poll() is None and time.monotonic() < deadline:
                        time.sleep(.2)
                    assert checkpoint.exists(), "Interrupted release did not reach checkpoint"
                    live = f"web-green {interrupted}" if after_switch else good_route
                    assert route() == live
                    duplicate = deploy(interrupted, success=False)
                    assert duplicate.returncode == 75
                    assert "Another production deployment is active" in duplicate.stderr
                finally:
                    if runner.poll() is None:
                        os.killpg(runner.pid, signal.SIGTERM)
                    stdout, stderr = runner.communicate(timeout=30)
            assert runner.returncode == 143
            assert "[deploy] SUCCESS" not in stdout
            assert (project / ".deploy-in-progress").read_text().strip() == interrupted
            assert (project / ".deployed-sha").read_text().strip() == sha
            journal = (project / ".deploy-failures.log").read_text()
            assert f"sha={interrupted} phase=blue-green exit=143" in journal
            assert f"live-route={live}" in journal
            assert token not in stdout + stderr + journal
            assert query("SELECT version_num FROM alembic_version") == schema
            assert query("SELECT value FROM release_witness") == "42"
            print(f"Interruption after_switch={after_switch}: route verified, lock conflict 75, exit 143",
                  flush=True)
        # Inject a failure only in the post-reload probe of the synthetic release.
        retry_controller = original.replace("            probe(18080, self.sha, previous)",
                                            '            raise ReleaseError("injected post-switch failure")')
        retry_controller = retry_controller.replace(
            "        deadline = now + DRAIN_LIMIT",
            '        (self.root / "test-draining").touch()\n        deadline = now + DRAIN_LIMIT',
        )
        controller.write_text(retry_controller)
        _git(project, "add", str(controller))
        retry = commit()
        old_container = compose("ps", "-q", "web-green")
        assert old_container and route() == "web-green " + interrupted
        # The worker has parsed the POST headers, but has not connected to the upstream yet.
        with socket.create_connection(("127.0.0.1", 18080), timeout=12) as upload:
            upload.sendall(b"POST /api/synthetic/slow HTTP/1.1\r\nHost: localhost\r\n"
                           b"Content-Length: 4\r\nExpect: 100-continue\r\nConnection: close\r\n\r\n")
            with upload.makefile("rb") as response:
                assert response.readline() == b"HTTP/1.1 100 Continue\r\n"
                assert response.readline() == b"\r\n"
                upload.sendall(b"s")
                body_started = time.monotonic()
                retry_result = []
                thread_retry = threading.Thread(target=lambda: retry_result.append(deploy(retry, success=False)))
                thread_retry.start()
                try:
                    draining = project / ".deploy/bluegreen/test-draining"
                    deadline = time.monotonic() + 12
                    while not draining.exists() and time.monotonic() < deadline:
                        time.sleep(.1)
                    assert draining.exists()
                    assert route() == good_route
                    time.sleep(32)  # Exceed the previous worker shutdown timeout after rollback.
                    assert "worker process is shutting down" in compose("exec", "-T", "edge", "ps", "-o", "args")
                    assert compose("ps", "-q", "web-green") == old_container
                    assert time.monotonic() - body_started < 55  # Nginx allows 60 seconds between body reads.
                    upload.sendall(b"low")
                    assert response.readline().startswith(b"HTTP/1.1 200 ")
                    payload = response.read().split(b"\r\n\r\n", 1)[1]
                    assert json.loads(payload) == {"container": old_container[:12], "body": "slow"}
                finally:
                    thread_retry.join(120)
                assert retry_result and "injected post-switch failure" in retry_result[0].stderr
        assert route() == good_route
        assert (project / ".deployed-sha").read_text().strip() == sha
        assert (project / ".deploy-in-progress").exists()
        # Emulate interruption between config rename and HUP; running workers are authoritative.
        current = project / ".deploy/bluegreen/current.conf"
        current.write_text("invalid;")
        controller.write_text(original)
        _git(project, "add", str(controller))
        recovered = commit()
        deploy(recovered)
        deploy(recovered)
        assert route() == "web-green " + recovered
        # A partial release must not leave the former owner authorized unnoticed.
        env_file = project / ".env"
        env_file.write_text(env_file.read_text().replace("ADMIN_TELEGRAM_IDS=123", "ADMIN_TELEGRAM_IDS=456"))
        deploy(recovered, success=False)
        assert route() == "web-green " + recovered
        assert query("SELECT value FROM release_witness") == "42"
        assert compose("ps", "-q", "postgres") == baseline["postgres"]
        stop.set()
        thread.join(15)
        assert durations and not errors, errors[:5]
        print(f"HTTP cycles {len(durations)}, worst {max(durations):.3f}s")
    finally:
        stop.set()
        if thread.is_alive():
            thread.join(15)
        compose("down", "--timeout", "8")
