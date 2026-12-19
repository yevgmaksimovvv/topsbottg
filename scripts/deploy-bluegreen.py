"""Opt-in web release under deploy-production.sh's lock. Never read or print the host .env."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
REVISION = "org.opencontainers.image.revision"
SLOTS = ("web-blue", "web-green")
BACKGROUND = ("polling", "worker")
MOUNT = "/srv/top"


class ReleaseError(Exception):
    """Fixed diagnostic only: subprocess and HTTP output may contain private data."""


def run(*args, timeout=60):
    return subprocess.check_output(args, text=True, timeout=timeout, stderr=subprocess.DEVNULL).strip()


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
    versioned = f"""
    location ^~ /miniapp/releases/ {{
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
    return "worker_shutdown_timeout 30s;\n" + base.replace(
        "include /etc/nginx/conf.d/*.conf;", status + "\n" + template
    )


def request(port, path, status, mime):
    if isinstance(port, str):
        connection = HTTPSConnection(port, timeout=5)
    else:
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        data = response.read()
        require(response.status == status and data, "Endpoint check failed.")
        require(mime in response.getheader("Content-Type", ""), "MIME mismatch.")
        if path.startswith(("/miniapp/", "/api/")):
            require(response.getheader("X-Content-Type-Options") == "nosniff", "Missing nosniff.")
            require("default-src 'self'" in response.getheader("Content-Security-Policy", ""), "Missing CSP.")
            require(response.getheader("Referrer-Policy") == "no-referrer", "Missing Referrer-Policy.")
            require("no-store" in response.getheader("Cache-Control", ""), "Missing no-store.")
        return data
    finally:
        connection.close()


def probe(port, sha, previous):
    request(port, "/healthz", 200, "json")
    request(port, "/api/admin/me", 401, "json")
    html = request(port, "/miniapp/", 200, "html")
    for filename, mime in (("app.js", "javascript"), ("styles.css", "text/css")):
        path = f"/miniapp/releases/{sha}/{filename}"
        require(path.encode() in html, "Wrong release HTML.")
        request(port, path, 200, mime)
        if previous:
            request(port, f"/miniapp/releases/{previous}/{filename}", 200, mime)


class Deployment:
    def __init__(self, project, release):
        self.release = release
        self.sha = release.name
        self.project = project
        self.root = Path.cwd() / ".deploy" / "bluegreen"
        require(self.root.resolve() == self.root, "Unsafe gateway directory.")
        self.root.mkdir(parents=True, exist_ok=True)
        self.root.chmod(0o755)
        (self.root / "assets").mkdir(mode=0o755, exist_ok=True)
        (self.root / "assets").chmod(0o755)
        self.current = self.root / "current.conf"
        self.candidate = self.root / "candidate.conf"
        self.image = f"{project}-roles:{self.sha}"
        os.environ.update(BG_DIR=str(self.root), BG_SHA=self.sha, BG_IMAGE=self.image)
        self.compose = (
            "docker", "compose", "--project-name", project, "--project-directory", str(release),
            "--env-file", str(Path.cwd() / ".env"), "-f", str(release / "docker-compose.yml"),
            "-f", str(release / "docker-compose.bluegreen.yml"),
        )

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

    def revision(self, service):
        container = self.container(service)
        if not container:
            return None
        sha = container["Config"]["Labels"].get(REVISION, "")
        require(SHA.fullmatch(sha), "Missing service revision.")
        require(container["State"]["Health"]["Status"] == "healthy", "Unhealthy service.")
        labels = container["Config"]["Labels"]
        require(labels["com.docker.compose.project.working_dir"] == str(self.release.parent / sha),
                "Unexpected role working directory.")
        mounts = [m for m in container["Mounts"] if m["Destination"] == "/var/lib/topsbottg/chat-staging"]
        require(len(mounts) == 1 and mounts[0]["Name"] == f"{self.project}_chat_staging" and mounts[0]["RW"],
                "Unexpected staging volume.")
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

    def reload(self, config, route):
        write(self.current, config)
        run(*self.compose, "exec", "-T", "edge", "nginx", "-t", "-c", f"{MOUNT}/current.conf")
        run(*self.compose, "exec", "-T", "edge", "nginx", "-s", "reload", "-c", f"{MOUNT}/current.conf")
        self.wait_live(route)

    def test_candidate(self, previous):
        candidate_id = run(
            *self.compose, "run", "--rm", "-d", "--no-deps", "-p", "127.0.0.1::80",
            "edge", "nginx", "-c", f"{MOUNT}/candidate.conf", "-g", "daemon off;",
        )
        require(re.fullmatch(r"[a-f0-9]{64}", candidate_id), "Unknown test container.")
        try:
            run("docker", "exec", candidate_id, "nginx", "-t", "-c", f"{MOUNT}/candidate.conf")
            address = run("docker", "port", candidate_id, "80/tcp")
            require(address.startswith("127.0.0.1:"), "Invalid candidate endpoint.")
            probe(int(address.split(":")[-1]), self.sha, previous)
        finally:
            if run("docker", "ps", "-q", "--filter", f"id={candidate_id}"):
                run("docker", "stop", candidate_id)

    def up(self, service):
        run(*self.compose, "up", "-d", "--no-build", "--no-deps", "--wait", "--wait-timeout", "180", service,
            timeout=570)

    def public_probe(self, slot, sha, previous):
        env = dict(item.split("=", 1) for item in self.container(slot)["Config"]["Env"])
        domain = env["APP_DOMAIN"]
        if domain != "localhost":
            probe(domain, sha, previous)

    def deploy(self):
        require(not self.container("app") and not self.container("nginx"), "Stop legacy services before opt-in.")
        edge = self.container("edge")
        old = None
        if edge:
            require(any(m["Destination"] == MOUNT and m["Source"] == str(self.root) and not m["RW"]
                        for m in edge["Mounts"]), "Unexpected gateway mount.")
            old = self.live()
            saved = self.root / f"{old[1]}.conf"
            # Discard an uncommitted on-disk rename when the old workers still serve traffic.
            known_config = saved.read_text()
            write(self.current, known_config)
        else:
            require(not self.current.exists(), "Existing gateway unavailable. Check it before resuming.")
        active, previous = old or (None, None)
        web_sha = self.revision(active) if active else None
        if active:
            require(web_sha, "Missing active API.")
        update_web = not web_sha or needs_code(self.changes(web_sha), active)
        slot = ("web-green" if active == "web-blue" else "web-blue") if update_web else active
        background = {}
        expected = {}
        for role in BACKGROUND:
            actual = self.revision(role)
            if not actual or needs_code(self.changes(actual), role):
                background[role] = actual
            expected[role] = self.sha if role in background else actual
        if update_web or background:
            print("[deploy] Building the release image and checking migrations.", flush=True)
            run(*self.compose, "build", slot, timeout=300)
            verify_main(self.sha)
            run(*self.compose, "run", "--rm", "--no-deps", slot, "alembic", "upgrade", "head", timeout=180)
            heads = run(*self.compose, "run", "--rm", "--no-deps", slot, "alembic", "current")
            require("(head)" in heads, "Database migration did not reach head.")
        if update_web:
            self.up(slot)
        require(self.revision(slot) == (self.sha if update_web else web_sha), "Wrong API revision.")
        prepare_assets(self.release, self.root / "assets" / self.sha)
        config = nginx_config(self.release, slot)
        write(self.candidate, config)
        self.test_candidate(previous)
        verify_main(self.sha)
        for role in background:
            self.up(role)
            require(self.revision(role) == self.sha, "Wrong background revision.")
        verify_main(self.sha)
        write(self.root / f"{self.sha}.conf", config)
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
            require(self.revision(slot) == (self.sha if update_web else web_sha), "Active API changed unexpectedly.")
        except Exception:
            if old:
                print("[deploy] Restoring previous HTTP route.", flush=True)
                self.reload(known_config, old)
                probe(18080, old[1], None)
                self.public_probe(old[0], old[1], None)
            raise
        print(f"[deploy] Verified {slot}, revision {self.sha}.")


if __name__ == "__main__":
    try:
        Deployment(sys.argv[1], Path(sys.argv[2])).deploy()
    except ReleaseError as exc:
        sys.exit(f"[deploy] {exc}")
    except Exception:
        sys.exit("[deploy] Could not verify blue-green release. Check live services before resuming.")
