"""Opt-in web release under deploy-production.sh's lock. Never read or print the host .env."""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from urllib.parse import urljoin, urlsplit

SHA = re.compile(r"[0-9a-f]{40}")
REVISION = "org.opencontainers.image.revision"
SLOTS = ("web-blue", "web-green")
BACKGROUND = ("polling", "worker")
MOUNT = "/srv/top"
EVENTS_PATH = "/api/admin/events"
RELEASE_PREFIX = "/miniapp/releases/"
RELEASE_ASSET = rf"{SHA.pattern}/.+\.(?:js|css)"
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
WORKER_SHUTDOWN = 125
DRAIN_LIMIT = WORKER_SHUTDOWN + 5


class ReleaseError(Exception):
    """Fixed diagnostic only: subprocess and HTTP output may contain private data."""


class PhaseBudgetExceeded(ReleaseError):
    """Stop at a phase boundary and preserve completed operations."""


def run(*args, timeout=60):
    # docker may launch a Compose plugin. Reap the whole command group if its own timeout expires.
    with subprocess.Popen(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as process:
        try:
            stdout, _ = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit):
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, args)
    return stdout.strip()


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def write(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        file.write(data)
    os.replace(file.name, path)


def verify_main(sha):
    run("git", "fetch", "--quiet", "origin", "main")
    require(run("git", "rev-parse", "refs/remotes/origin/main") == sha, "Stale release.")


def needs_code(paths, service):
    # Only files exclusive to a single background process are safe to omit from the other builds.
    exclusive = {"src/topsbottg/bot.py": "polling", "src/topsbottg/worker.py": "worker"}
    for path in paths:
        if path in exclusive:
            if service == exclusive[path]:
                return True
        elif path.startswith(("src/", "migrations/")) or path in {
            "docker-compose.yml", "docker-compose.bluegreen.yml", "Dockerfile", ".dockerignore",
            "pyproject.toml", "uv.lock", "alembic.ini",
        }:
            return True
    return False


def prepare_assets(release, dest):
    # Absolute entry URLs pin relative module imports for clients spanning a reload.
    source = release / "frontend"
    require(not source.is_symlink() and not any(p.is_symlink() for p in source.rglob("*")), "Unsafe asset link.")
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            tree = Path(tmp) / "assets"
            shutil.copytree(source, tree)
            html = tree / "index.html"
            html.write_text(html.read_text().replace('"/miniapp/', f'"/miniapp/releases/{release.name}/'))
            for path in (tree, *tree.rglob("*")):
                path.chmod(0o755 if path.is_dir() else 0o644)
            os.replace(tree, dest)


def nginx_config(release, slot):
    sha = release.name
    require(SHA.fullmatch(sha) and slot in SLOTS, "Invalid release route.")
    base = (release / "nginx/nginx.conf").read_text()
    template = (release / "nginx/templates/default.conf.template").read_text()
    headers = (release / "nginx/snippets/security-headers.conf").read_text()
    require(base.count("include /etc/nginx/conf.d/*.conf;") == 1
            and template.count("    location /miniapp/ {") == 1
            and template.count("http://app:8000") == 3, "Unsupported gateway template.")
    assets = f"{MOUNT}/assets"
    asset_cache = f"""
    map $status $release_asset_cache {{
        default no-store;
        200 "{IMMUTABLE_CACHE}";
        304 "{IMMUTABLE_CACHE}";
    }}
"""
    versioned = f"""
    location ~ "^{RELEASE_PREFIX}(?<release_file>{RELEASE_ASSET})$" {{
        {headers}
        # Serve complete JS/CSS; the range filter runs after add_header and can change status to 416.
        max_ranges 0;
        add_header Cache-Control $release_asset_cache always;
        alias {assets}/$release_file;
    }}
    location {RELEASE_PREFIX} {{
        {headers}
        add_header Cache-Control "no-store" always;
        alias {assets}/;
    }}
"""
    template = template.replace("${APP_DOMAIN}", "_").replace("http://app:8000", f"http://{slot}:8000")
    template = template.replace("include /etc/nginx/snippets/security-headers.conf;", headers)
    template = template.replace("/usr/share/nginx/html/miniapp/", f"{assets}/{sha}/")
    template = template.replace("    location /miniapp/ {", versioned + "    location /miniapp/ {")
    # Read the route from the serving workers, even after an interrupted rename or reload.
    status = f'server {{ listen 127.0.0.1:8089; location = / {{ return 200 "{slot} {sha}"; }} }}'
    return f"worker_shutdown_timeout {WORKER_SHUTDOWN}s;\n" + base.replace(
        "include /etc/nginx/conf.d/*.conf;", asset_cache + status + "\n" + template
    )


def request(port, path, status, mime, *, allow_legacy_cache=False):
    if isinstance(port, str):
        connection = HTTPSConnection(port, timeout=5)
    else:
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        require(response.status == status, "Endpoint check failed.")
        require(mime in response.getheader("Content-Type", ""), "MIME mismatch.")
        if path.startswith(("/miniapp/", "/api/")):
            require(response.getheader("X-Content-Type-Options") == "nosniff", "Missing nosniff.")
            require("default-src 'self'" in response.getheader("Content-Security-Policy", ""), "Missing CSP.")
            require(response.getheader("Referrer-Policy") == "no-referrer", "Missing Referrer-Policy.")
            directives = {item.strip() for item in response.getheader("Cache-Control", "").lower().split(",")}
            if status == 200 and re.fullmatch(RELEASE_PREFIX + RELEASE_ASSET, urlsplit(path).path):
                immutable = set(IMMUTABLE_CACHE.split(", "))
                require(directives == immutable or (allow_legacy_cache and directives == {"no-store"}),
                        "Unexpected release asset cache policy.")
            else:
                cache = "no-cache" if path == EVENTS_PATH else "no-store"
                require(cache in directives and "immutable" not in directives, f"Expected {cache}.")
            # A TLS proxy may consume this upstream control header.
            if path == EVENTS_PATH and isinstance(port, int):
                require(response.getheader("X-Accel-Buffering") == "no", "Unexpected SSE buffering header.")
        data = response.read()
        require(data, "Endpoint check failed.")
        return data
    finally:
        connection.close()


def probe(port, sha, previous, *, check_sse=False, allow_legacy_cache=False):
    request(port, "/healthz", 200, "json")
    request(port, "/api/admin/me", 401, "json")
    if check_sse:
        request(port, EVENTS_PATH, 401, "json")
    html = request(port, "/miniapp/", 200, "html")
    for filename in ("app.js", "styles.css"):
        require(f"/miniapp/releases/{sha}/{filename}".encode() in html, "Wrong release HTML.")
    for version in {sha, previous} - {None}:
        prefix = f"/miniapp/releases/{version}/"
        request(port, prefix + "styles.css", 200, "text/css", allow_legacy_cache=allow_legacy_cache)
        pending = [prefix + "app.js"]
        visited = set()
        while pending:
            path = pending.pop()
            if path in visited:
                continue
            require(path.startswith(prefix) and len(visited) < 256, "Unexpected module path.")
            visited.add(path)
            source = request(port, path, 200, "javascript", allow_legacy_cache=allow_legacy_cache).decode()
            imports = re.findall(
                r"""(?:\bfrom\s*|^\s*import\s*|\bimport\s*\(\s*)["']([^"']+)["']""", source, re.MULTILINE,
            )
            pending.extend(urljoin(path, item) for item in imports)


def require_running(container, service):
    state = container and container["State"]
    require(state and state.get("Running") is True
            and state.get("Paused") is False and state.get("Restarting") is False,
            f"{service} is not running normally.")


class Deployment:
    def __init__(self, project, release):
        self.release = release
        self.sha = release.name
        self.project = project
        self.phase = None
        self.phase_started = time.monotonic()
        self.stop_at = int(os.environ.get("DEPLOY_STOP_AT", "0"))
        self.root = Path.cwd() / ".deploy" / "bluegreen"
        require(self.root.resolve() == self.root, "Unsafe gateway directory.")
        self.root.mkdir(parents=True, exist_ok=True)
        self.root.chmod(0o755)
        (self.root / "assets").mkdir(mode=0o755, exist_ok=True)
        (self.root / "assets").chmod(0o755)
        self.verified = self.root / "verified-route"
        self.current = self.root / "current.conf"
        self.drain = self.root / "worker-drain.json"
        self.candidate = self.root / "candidate.conf"
        self.image = f"{project}-roles:{self.sha}"
        os.environ.update(BG_DIR=str(self.root), BG_SHA=self.sha, BG_IMAGE=self.image)
        self.compose = (
            "docker", "compose", "--project-name", project, "--project-directory", str(release),
            "--env-file", str(Path.cwd() / ".env"), "-f", str(release / "docker-compose.yml"),
            "-f", str(release / "docker-compose.bluegreen.yml"),
        )

    def start_phase(self, name):
        now = time.monotonic()
        if self.phase:
            print(f"[deploy] blue-green phase={self.phase} elapsed_s={now - self.phase_started:.2f}", flush=True)
        if name and self.stop_at and time.time() >= self.stop_at:
            self.phase = None
            raise PhaseBudgetExceeded(f"Time budget exhausted before {name}.")
        self.phase, self.phase_started = name, now
        if name:
            print(f"[deploy] blue-green phase={name} started", flush=True)

    def container(self, service):
        ids = run(
            "docker", "ps", "-q", "--no-trunc", "--filter", f"label=com.docker.compose.project={self.project}",
            "--filter", f"label=com.docker.compose.service={service}",
        ).splitlines()
        containers = [json.loads(run("docker", "inspect", cid))[0] for cid in ids]
        regular = [c for c in containers if c["Config"]["Labels"]["com.docker.compose.oneoff"].lower() == "false"]
        require(len(regular) <= 1 and (service == "edge" or len(regular) == len(containers)),
                "Duplicate or unexpected active service.")
        return regular[0] if regular else None

    def revision(self, service, *, replacing=False, expect_unhealthy=False):
        container = self.container(service)
        if not container:
            return None
        return self.role_revision(container, service, replacing=replacing, expect_unhealthy=expect_unhealthy)

    def role_revision(self, container, service, *, replacing=False, expect_unhealthy=False):
        require_running(container, service)
        sha = container["Config"]["Labels"].get(REVISION, "")
        require(SHA.fullmatch(sha), "Missing service revision.")

        labels = container["Config"]["Labels"]
        require(labels["com.docker.compose.project.working_dir"] == str(self.release.parent / sha),
                "Unexpected role working directory.")
        mounts = [m for m in container["Mounts"] if m["Destination"] == "/var/lib/topsbottg/chat-staging"]
        require(len(mounts) == 1 and mounts[0]["Name"] == f"{self.project}_chat_staging" and mounts[0]["RW"],
                "Unexpected staging volume.")
        configured = self.services[service]["environment"]
        actual = dict(item.split("=", 1) for item in container["Config"]["Env"])
        require(all(actual.get(key) == value for key, value in configured.items()),
                "Role environment changed. Reconcile all roles in a separate maintenance window.")
        status = container["State"]["Health"]["Status"]
        if expect_unhealthy:
            require(status == "unhealthy", "API recovery requires an unhealthy active API.")
            return sha
        if status != "healthy":
            # Never interrupt a normal restart for a UI or host-only update.
            require(status == "unhealthy" and replacing and needs_code(self.changes(sha), service),
                    "Unhealthy or starting service. Check readiness before retrying.")
            return None
        return sha

    def changes(self, sha):
        require(SHA.fullmatch(sha), "Invalid installed revision.")
        return run("git", "diff", "--name-only", "--no-renames", "-z", sha, self.sha, "--").split("\0")

    def live(self):
        raw = run(*self.compose, "exec", "-T", "edge", "wget", "-qO-", "http://127.0.0.1:8089/", timeout=8)
        slot, revision = raw.split()
        require(slot in SLOTS and SHA.fullmatch(revision), "Unknown live route.")
        return slot, revision

    def wait_live(self, expected):
        for _ in range(30):
            try:
                if self.live() == expected:
                    return
            except subprocess.SubprocessError:
                pass
            time.sleep(0.3)
        raise ReleaseError("Nginx did not load expected route.")

    def edge_instance(self):
        edge = self.container("edge")
        require_running(edge, "edge")
        return [edge["Id"], edge["State"]["StartedAt"]]

    def edge_workers(self):
        rows = run(*self.compose, "exec", "-T", "edge", "ps", "-o", "pid,ppid,args", timeout=5).splitlines()
        processes = [row.split(maxsplit=2) for row in rows[1:]]
        require(rows and any(pid == "1" and args.startswith("nginx: master process ")
                             for pid, _, args in processes), "Unknown gateway master.")
        workers = {pid: args for pid, ppid, args in processes if ppid == "1"}
        require(workers and all(pid.isdecimal() and args in (
            "nginx: worker process", "nginx: worker process is shutting down"
        ) for pid, args in workers.items()), "Unknown gateway workers.")
        return workers

    def reload(self, config, route):
        # Record the old generation before writing a config that a pending HUP could load.
        instance = self.edge_instance()
        drain = {"edge": instance, "route": route, "pids": list(self.edge_workers()), "confirmed": None}
        write(self.drain, json.dumps(drain))
        write(self.current, config)
        run(*self.compose, "exec", "-T", "edge", "nginx", "-t", "-c", f"{MOUNT}/current.conf")
        run(*self.compose, "exec", "-T", "edge", "nginx", "-s", "reload", "-c", f"{MOUNT}/current.conf")
        self.wait_live(route)
        require(self.edge_instance() == instance, "Gateway restarted during reload.")
        drain["confirmed"] = time.monotonic()
        write(self.drain, json.dumps(drain))

    def wait_reusable(self, route):
        now = time.monotonic()
        drain = json.loads(self.drain.read_text()) if self.drain.exists() else {}
        instance = self.edge_instance()
        if drain.get("edge") != instance:
            drain = {}
        require(drain.get("route", list(route)) == list(route), "Unknown gateway drain route.")
        confirmed = drain.get("confirmed")
        previous = set(drain.get("pids", ()))
        require(self.live() == route, "Gateway route changed while draining workers.")
        deadline = now + DRAIN_LIMIT
        waiting = False
        # A confirmed snapshot can prove that the preceding generation has exited.
        # With no usable snapshot, wait the whole graceful shutdown window.
        if not previous or confirmed is None or not 0 <= confirmed <= now:
            print("[deploy] Waiting for old Nginx workers before reusing the web slot.", flush=True)
            waiting = True
            time.sleep(max(0, now + WORKER_SHUTDOWN - time.monotonic()))
        while time.monotonic() < deadline:
            workers = self.edge_workers()
            if previous.isdisjoint(workers) and all(args == "nginx: worker process" for args in workers.values()):
                require(self.live() == route, "Gateway route changed while draining workers.")
                require(self.edge_instance() == instance, "Gateway restarted while draining workers.")
                return
            if not waiting:
                print("[deploy] Waiting for old Nginx workers before reusing the web slot.", flush=True)
                waiting = True
            time.sleep(1)
        raise ReleaseError("Old Nginx workers did not drain. The web slot was preserved.")

    def test_candidate(self, previous, *, check_sse=False):
        candidate_id = run(
            *self.compose, "run", "--rm", "-d", "--no-deps", "-p", "127.0.0.1::80",
            "edge", "timeout", "180", "nginx", "-c", f"{MOUNT}/candidate.conf", "-g", "daemon off;",
        )
        require(re.fullmatch(r"[a-f0-9]{64}", candidate_id), "Unknown test container.")
        try:
            run("docker", "exec", candidate_id, "nginx", "-t", "-c", f"{MOUNT}/candidate.conf")
            address = run("docker", "port", candidate_id, "80/tcp")
            require(address.startswith("127.0.0.1:"), "Invalid candidate endpoint.")
            probe(int(address.split(":")[-1]), self.sha, previous, check_sse=check_sse)
        finally:
            if run("docker", "ps", "-q", "--filter", f"id={candidate_id}"):
                run("docker", "stop", candidate_id)

    def up(self, service):
        run(*self.compose, "up", "-d", "--no-build", "--no-deps", "--force-recreate",
            "--wait", "--wait-timeout", "180", service,
            timeout=570)

    def public_probe(self, slot, sha, previous, *, check_sse=False, allow_legacy_cache=False):
        container = self.container(slot)
        require_running(container, slot)
        env = dict(item.split("=", 1) for item in container["Config"]["Env"])
        domain = env["APP_DOMAIN"]
        if domain != "localhost":
            probe(domain, sha, previous, check_sse=check_sse, allow_legacy_cache=allow_legacy_cache)

    def check_gateway(self, edge):
        require(any(m["Destination"] == MOUNT and m["Source"] == str(self.root) and not m["RW"]
                    for m in edge["Mounts"]), "Unexpected gateway mount.")
        wanted = run(*self.compose, "config", "--hash", "edge").split()
        require(wanted == ["edge", edge["Config"]["Labels"]["com.docker.compose.config-hash"]],
                "Gateway configuration changed. Recreate it in a separate maintenance window.")

    def recovery_database(self):
        postgres = self.container("postgres")
        require_running(postgres, "postgres")
        require(postgres["State"]["Health"]["Status"] == "healthy",
                "API recovery requires healthy PostgreSQL.")
        run(*self.compose, "exec", "-T", "postgres", "sh", "-c",
            'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"', timeout=20)
        return postgres["Id"], postgres["State"]["StartedAt"]

    def recovery_roles(self):
        roles = {}
        for role in BACKGROUND:
            container = self.container(role)
            require(container, "API recovery requires healthy polling and worker.")
            revision = self.role_revision(container, role)
            roles[role] = (revision, container["Id"], container["State"]["StartedAt"])
        return roles

    def recover_api(self):
        edge = self.container("edge")
        require(edge and self.verified.is_file(), "API recovery requires a live gateway and verified route.")
        require_running(edge, "edge")
        self.check_gateway(edge)
        active, previous, api_sha = self.verified.read_text().split()
        require(active in SLOTS and SHA.fullmatch(previous) and SHA.fullmatch(api_sha), "Invalid verified route.")
        require(self.sha != previous, "API recovery requires a candidate distinct from the verified route.")
        old = (active, previous)
        known_config = (self.root / f"{previous}.conf").read_text()
        edge_instance = self.edge_instance()

        def check_route():
            require(self.edge_instance() == edge_instance and self.live() == old
                    and self.current.read_text() == known_config
                    and self.verified.read_text().split() == [active, previous, api_sha],
                    "Conflicting gateway state. Preserve both slots and reconcile the route.")
            require(not self.drain.exists() or json.loads(self.drain.read_text())["confirmed"] is not None,
                    "Unconfirmed gateway reload. Preserve both slots and reconcile the route.")
            require(self.revision(active, expect_unhealthy=True) == api_sha, "Unexpected active API revision.")

        check_route()
        db = self.recovery_database()
        roles = self.recovery_roles()
        changes = {revision: self.changes(revision) for revision in {api_sha, *(state[0] for state in roles.values())}}
        require(not any(path.startswith("migrations/") or path == "alembic.ini"
                        for paths in changes.values() for path in paths),
                "Migration files differ. Reconcile schema in a separate maintenance window.")
        for role, (revision, _, _) in roles.items():
            require(not needs_code(changes[revision], role),
                    "Candidate requires changes to background roles. Arrange a separate deployment.")
        slot = "web-green" if active == "web-blue" else "web-blue"
        if self.container(slot):
            self.start_phase("slot-drain")
            self.wait_reusable(old)

        self.start_phase("build-and-schema-check")
        print("[deploy] Preparing recovery candidate without applying migrations.", flush=True)
        run(*self.compose, "build", slot, timeout=300)
        verify_main(self.sha)
        try:
            run(*self.compose, "run", "--rm", "--no-deps", slot, "alembic", "current", "--check-heads")
        except subprocess.SubprocessError:
            raise ReleaseError("Could not verify the candidate against the current database schema.") from None
        self.start_phase("web-readiness")
        self.up(slot)
        require(self.revision(slot) == self.sha, "Wrong recovery API revision.")
        self.start_phase("candidate-checks")
        prepare_assets(self.release, self.root / "assets" / self.sha)
        config = nginx_config(self.release, slot)
        write(self.candidate, config)
        self.test_candidate(previous, check_sse=True)
        check_route()
        require(self.recovery_database() == db and self.recovery_roles() == roles,
                "PostgreSQL or background roles changed during API recovery.")
        require(self.revision(slot) == self.sha, "Recovery API became unavailable before switch.")
        verify_main(self.sha)
        write(self.root / f"{self.sha}.conf", config)
        self.start_phase("route-switch-and-verification")
        try:
            self.reload(config, (slot, self.sha))
            probe(18080, self.sha, previous, check_sse=True)
            self.public_probe(slot, self.sha, previous, check_sse=True)
            require(self.edge_instance() == edge_instance and self.live() == (slot, self.sha)
                    and self.revision(slot) == self.sha
                    and self.recovery_database() == db and self.recovery_roles() == roles,
                    "Runtime changed during API recovery.")
            write(self.verified, f"{slot} {self.sha} {self.sha}")
        except Exception:
            # Restore routing state only. The previously verified API already failed readiness.
            print("[deploy] Restoring the previous route after failed API recovery; HTTP may remain unavailable.",
                  flush=True)
            require(self.edge_instance() == edge_instance, "Gateway changed. Reconcile the route before retrying.")
            self.reload(known_config, old)
            raise
        print(f"[deploy] Verified recovery on {slot}, revision {self.sha}.")

    def deploy(self, *, recover_api=False):
        self.start_phase("runtime-reconciliation")
        require(not self.container("app") and not self.container("nginx"), "Stop legacy services before opt-in.")
        self.services = json.loads(run(*self.compose, "config", "--format", "json"))["services"]
        if recover_api:
            self.recover_api()
            return
        edge = self.container("edge")
        old = None
        if edge:
            self.check_gateway(edge)
            serving = self.live()
            if self.verified.exists():
                slot, sha, api_sha = self.verified.read_text().split()
                require(slot in SLOTS and SHA.fullmatch(sha) and SHA.fullmatch(api_sha), "Invalid verified route.")
                old = (slot, sha)
                require(self.revision(slot) == api_sha, "Verified slot is no longer available.")
                known_config = (self.root / f"{sha}.conf").read_text()
                # HUP may have succeeded before the previous runner died. Never reuse
                # the last verified slot until we have restored the verified route.
                pending_reload = self.drain.exists() and json.loads(self.drain.read_text())["confirmed"] is None
                if serving != old or pending_reload:
                    self.reload(known_config, old)
                    probe(18080, sha, None, allow_legacy_cache=True)
                    self.public_probe(slot, sha, None, allow_legacy_cache=True)
                else:
                    write(self.current, known_config)
            else:
                # The first switch has no predecessor. Verify this route before continuing.
                slot, sha = serving
                api_sha = self.revision(slot)
                require(api_sha, "No verified route.")
                known_config = (self.root / f"{sha}.conf").read_text()
                probe(18080, sha, None, allow_legacy_cache=True)
                self.public_probe(slot, sha, None, allow_legacy_cache=True)
                write(self.verified, f"{slot} {sha} {api_sha}")
                old = serving
        else:
            require(not self.current.exists() and not self.verified.exists(),
                    "Existing gateway unavailable. Check it before resuming.")
        active, previous = old or (None, None)
        web_sha = self.revision(active) if active else None
        if active:
            require(web_sha, "Missing active API.")
        update_web = not web_sha or needs_code(self.changes(web_sha), active)
        slot = ("web-green" if active == "web-blue" else "web-blue") if update_web else active
        if update_web and edge and self.container(slot):
            self.start_phase("slot-drain")
            self.wait_reusable(old)
        self.start_phase("background-planning")
        background = {}
        expected = {}
        for role in BACKGROUND:
            actual = self.revision(role, replacing=True)
            if not actual or needs_code(self.changes(actual), role):
                background[role] = actual
            expected[role] = self.sha if role in background else actual
        if update_web or background:
            self.start_phase("build-and-migrate")
            print("[deploy] Building the release image and checking migrations.", flush=True)
            run(*self.compose, "build", slot, timeout=300)
            verify_main(self.sha)
            run(*self.compose, "run", "--rm", "--no-deps", slot, "alembic", "upgrade", "head", timeout=180)
            heads = run(*self.compose, "run", "--rm", "--no-deps", slot, "alembic", "current")
            require("(head)" in heads, "Database migration did not reach head.")
        if update_web:
            self.start_phase("web-readiness")
            self.up(slot)
        require(self.revision(slot) == (self.sha if update_web else web_sha), "Wrong API revision.")
        self.start_phase("candidate-checks")
        prepare_assets(self.release, self.root / "assets" / self.sha)
        config = nginx_config(self.release, slot)
        write(self.candidate, config)
        self.test_candidate(previous)
        verify_main(self.sha)
        for role in background:
            self.start_phase(f"replace-{role}")
            self.up(role)
            require(self.revision(role) == self.sha, "Wrong background revision.")
        verify_main(self.sha)
        if old and old[1] == self.sha:
            require(config == known_config, "Cannot overwrite verified configuration.")
        else:
            write(self.root / f"{self.sha}.conf", config)
        self.start_phase("route-switch-and-verification")
        try:
            if edge:
                self.reload(config, (slot, self.sha))
            else:
                write(self.current, config)
                self.up("edge")
                self.wait_live((slot, self.sha))
            probe(18080, self.sha, previous)
            self.public_probe(slot, self.sha, previous)
            require(self.live() == (slot, self.sha), "Gateway changed unexpectedly.")
            for role, revision in expected.items():
                require(self.revision(role) == revision, "Background role changed unexpectedly.")
            confirmed_api = self.revision(slot)
            require(confirmed_api == (self.sha if update_web else web_sha), "Active API changed unexpectedly.")
            write(self.verified, f"{slot} {self.sha} {confirmed_api}")
        except Exception:
            if old:
                print("[deploy] Restoring previous HTTP route.", flush=True)
                self.reload(known_config, old)
                probe(18080, old[1], None, allow_legacy_cache=True)
                self.public_probe(old[0], old[1], None, allow_legacy_cache=True)
            raise
        print(f"[deploy] Verified {slot}, revision {self.sha}.")


def terminate(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    try:
        require(len(sys.argv) == 3 or sys.argv[3:] == ["--recover-blue-green"], "Invalid Blue-Green arguments.")
        deployment = Deployment(sys.argv[1], Path(sys.argv[2]))
        try:
            deployment.deploy(recover_api=len(sys.argv) == 4)
        finally:
            deployment.start_phase(None)
    except PhaseBudgetExceeded as exc:
        print(f"[deploy] {exc}", file=sys.stderr)
        sys.exit(76)
    except ReleaseError as exc:
        sys.exit(f"[deploy] {exc}")
    except Exception:
        sys.exit("[deploy] Could not verify blue-green release. Check live services before resuming.")
