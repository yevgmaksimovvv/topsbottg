from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SCRIPT = ROOT / "scripts" / "deploy-production.sh"
CI_DEPLOY_SCRIPT = ROOT / "scripts" / "ci-deploy.sh"
DEPLOY_STATE = ROOT / "scripts" / "deploy-state.py"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="Deployment integration harness runs on Linux CI.")


FAKE_DOCKER = r"""#!/usr/bin/env python3
import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
real = os.environ["REAL_DOCKER"]
directory = Path(os.environ["DOCKER_CALL_LOG"]).parent
with (directory / "docker.log").open("a") as logfile:
    print(" ".join(args), file=logfile)
state_file = directory / "docker-state.json"
containers = json.loads(state_file.read_text()) if state_file.exists() else {}
project = "custom-topsbottg"
if not state_file.exists():
    pg_hash = subprocess.check_output(
        [real, "compose", "--project-directory", os.environ["PROJECT_DIR"], "config", "--hash", "postgres"],
        text=True,
    ).split()[1]
    containers["postgres"] = {
        "Id": "postgres", "State": {"Status": "running", "Running": True}, "Mounts": [],
        "Config": {"Labels": {
            "com.docker.compose.project": project,
            "com.docker.compose.service": "postgres",
            "com.docker.compose.config-hash": pg_hash,
            "com.docker.compose.project.working_dir": os.environ["PROJECT_DIR"],
            "com.docker.compose.project.config_files": os.environ["PROJECT_DIR"] + "/docker-compose.yml",
        }},
    }
    state_file.write_text(json.dumps(containers))
network = json.loads(os.getenv("POSTGRES_NETWORK_INSPECT", "null"))
if network:
    containers["postgres"]["NetworkSettings"] = {"Networks": {network["Name"]: {"NetworkID": network["Id"]}}}
if args[0] == "ps":
    project_path = Path(os.environ["PROJECT_DIR"])
    marker = project_path / ".deployed-sha"
    if (
        os.getenv("FAIL_CLEANUP_SHA")
        and marker.is_file()
        and marker.read_text().strip() == os.environ["FAIL_CLEANUP_SHA"]
        and not (project_path / ".deploy-in-progress").exists()
    ):
        sys.exit(1)
    print("\n".join(c["Id"] for c in containers.values()))
elif args[0] == "inspect":
    print(json.dumps([containers[id_] for id_ in args[3:]]))
elif args[:2] == ["network", "inspect"]:
    assert args[-1] == network["Id"]
    print(json.dumps([network]))
elif "config" in args:
    if (
        "--hash" in args and os.getenv("NEXT_MAIN_DURING_POSTGRES")
        and " build app" in (directory / "docker.log").read_text()
    ):
        subprocess.run(["git", "-C", os.environ["PROJECT_DIR"], "update-ref",
                        "refs/remotes/origin/main", os.environ["NEXT_MAIN_DURING_POSTGRES"]], check=True)
    result = subprocess.run([real, *args], capture_output=True)
    if "--format" in args and "--project-name" in args and result.returncode == 0:
        (directory / "compose-resolved.json").write_bytes(result.stdout)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    sys.exit(result.returncode)
elif "up" in args:
    service = args[-1]
    model = json.loads(subprocess.check_output([real, *args[:args.index("up")], "config", "--format", "json"]))
    service_model = model["services"][service]
    workdir = args[args.index("--project-directory") + 1]
    files = [args[i + 1] for i, arg in enumerate(args) if arg == "--file"]
    labels = service_model["labels"]
    if os.getenv("BAD_REVISION") == service:
        labels["org.opencontainers.image.revision"] = "0" * 40
    labels |= {
        "com.docker.compose.project": project,
        "com.docker.compose.service": service,
        "com.docker.compose.project.working_dir": workdir,
        "com.docker.compose.project.config_files": ",".join(files),
    }
    mounts = [
        {"Type": "bind", "Source": v["source"], "Destination": v["target"], "RW": not v.get("read_only", False)}
        for v in service_model.get("volumes", []) if v["type"] == "bind"
    ]
    if os.getenv("BAD_MOUNT") == service:
        mounts[0]["Source"] = os.environ["PROJECT_DIR"] + "/frontend"
    fail = os.getenv("FAIL_" + service.upper() + "_START") == "1"
    containers[service] = {
        "Id": service, "State": {"Status": "running", "Running": True,
                                "Health": {"Status": "unhealthy" if fail else "healthy"}},
        "Config": {"Labels": labels}, "Mounts": mounts,
    }
    state_file.write_text(json.dumps(containers))
    if fail:
        print("SECRET_PRODUCTION_LOG_LINE_DO_NOT_EMIT", file=sys.stderr)
        sys.exit(1)
elif "alembic" in args:
    print("abc123 (head)")
"""


def _production_checkout(tmp_path: Path, *, backup_fails: bool = False) -> tuple[Path, str, Path]:
    project = tmp_path / "apps" / "topsbottg"
    project.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(project), "config", "user.email", "deploy@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(project), "config", "user.name", "Deploy test"], check=True)
    (project / "tracked.txt").write_text("old backend\n", encoding="utf-8")
    frontend = project / "frontend"
    frontend.mkdir()
    (frontend / "index.html").write_text("old frontend\n", encoding="utf-8")
    (frontend / "app.js").write_text("old frontend js\n", encoding="utf-8")
    frontend_js = frontend / "js"
    frontend_js.mkdir()
    (frontend_js / "module.js").write_text("old module\n", encoding="utf-8")
    compose = """services:
  postgres:
    image: postgres:16
    volumes: [postgres_data:/var/lib/postgresql/data]
  app:
    build: .
  nginx:
    image: nginx:alpine
    volumes: [./frontend:/usr/share/nginx/html/miniapp:ro]
volumes:
  postgres_data:
"""
    (project / "docker-compose.yml").write_text(
        compose.replace("build: .", "image: example.invalid/old-app"), encoding="utf-8"
    )
    subprocess.run(
        [
            "git", "-C", str(project), "add", "tracked.txt", "frontend/index.html", "frontend/app.js",
            "frontend/js/module.js", "docker-compose.yml",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(project), "commit", "-m", "deployed version"], check=True, capture_output=True)

    (project / "tracked.txt").write_text("new backend\n", encoding="utf-8")
    (frontend / "index.html").write_text("new frontend\n", encoding="utf-8")
    (frontend / "app.js").write_text("new frontend js\n", encoding="utf-8")
    (frontend_js / "module.js").write_text("new module\n", encoding="utf-8")
    (project / "docker-compose.yml").write_text(compose, encoding="utf-8")
    (project / "scripts").mkdir()
    shutil.copyfile(DEPLOY_STATE, project / "scripts" / "deploy-state.py")
    subprocess.run(
        [
            "git", "-C", str(project), "add", "tracked.txt", "frontend/index.html", "frontend/app.js",
            "frontend/js/module.js", "docker-compose.yml", "scripts/deploy-state.py",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(project), "commit", "-m", "release candidate"], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(
        ["git", "-C", str(project), "remote", "add", "origin", "https://github.com/yevgmaksimovvv/topsbottg.git"],
        check=True,
    )
    subprocess.run(["git", "-C", str(project), "update-ref", "refs/remotes/origin/main", sha], check=True)
    subprocess.run(["git", "-C", str(project), "checkout", "HEAD^"], check=True, capture_output=True)
    (project / ".env").write_text("APP_DOMAIN=example.com\nCOMPOSE_PROJECT_NAME=custom-topsbottg\n", encoding="utf-8")
    backup_dir = project / "scripts"
    backup_dir.mkdir(exist_ok=True)
    backup_script = "#!/usr/bin/env bash\nset -e\n"
    if backup_fails:
        backup_script += "exit 1\n"
    else:
        backup_script += (
            "mkdir -p backups; printf 'SQL\\n' > backups/backup.sql; "
            "echo 'Backup completed: backups/backup.sql'\n"
        )
    backup_file = backup_dir / "backup.sh"
    backup_file.write_text(backup_script, encoding="utf-8")
    backup_file.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_git = subprocess.check_output(["which", "git"], text=True).strip()
    (bin_dir / "git").write_text(
        "#!/usr/bin/env bash\n"
        "if [[ $1 == fetch ]]; then exit 0; fi\n"
        f"if [[ $1 == worktree && $2 == add ]]; then {real_git} \"$@\" || exit $?; "
        "find \"$4/frontend\" -printf '%m %y\\n' | sort > \"$WORKTREE_MODE_LOG\"; exit $?; fi\n"
        f"exec {real_git} \"$@\"\n",
        encoding="utf-8",
    )
    (bin_dir / "docker").write_text(FAKE_DOCKER, encoding="utf-8")
    (bin_dir / "curl").write_text(
        "#!/usr/bin/env bash\n"
        "echo \"$*\" >> \"$CURL_CALL_LOG\"\n"
        "url=; body_file=; header_file=; write_format=\n"
        "while (($#)); do\n"
        "  case $1 in\n"
        "    -o) body_file=$2; shift 2 ;;\n"
        "    -D) header_file=$2; shift 2 ;;\n"
        "    -w) write_format=$2; shift 2 ;;\n"
        "    http://*) url=$1; shift ;;\n"
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        "key=$(printf '%s' \"$url\" | sed 's/[^A-Za-z0-9]/_/g')\n"
        "mkdir -p \"$CURL_STATE_DIR\"\n"
        "count_file=\"$CURL_STATE_DIR/$key\"; count=0\n"
        "[[ ! -f $count_file ]] || count=$(cat \"$count_file\")\n"
        "count=$((count + 1)); printf '%s' \"$count\" > \"$count_file\"\n"
        "status=${CURL_STATUS:-200}\n"
        "if [[ $url == *\"${CURL_FAIL_MATCH:-__never__}\"* ]]; then\n"
        "  [[ $count -ne 1 || -z ${CURL_FIRST_STATUS:-} ]] || status=$CURL_FIRST_STATUS\n"
        "  [[ -z ${CURL_PERMANENT_STATUS:-} ]] || status=$CURL_PERMANENT_STATUS\n"
        "  if [[ ${CURL_FIRST_EXIT:-0} != 0 && $count == 1 ]]; then\n"
        "    echo SECRET_IN_CURL_DIAGNOSTIC >&2; exit $CURL_FIRST_EXIT\n"
        "  fi\n"
        "  if [[ ${CURL_PERMANENT_EXIT:-0} != 0 ]]; then\n"
        "    echo SECRET_IN_CURL_DIAGNOSTIC >&2; exit $CURL_PERMANENT_EXIT\n"
        "  fi\n"
        "fi\n"
        "if [[ $url == *'/miniapp/' && $url != *'styles.css'* && $url != *'.js'* ]]; then\n"
        "  printf '%s' '<link rel=stylesheet href=\"/miniapp/styles.css\">' > \"$body_file\"\n"
        "  printf '%s' '<script type=module src=\"/miniapp/app.js?v=1\"></script>' >> \"$body_file\"\n"
        "fi\n"
        "if [[ -n $header_file ]]; then\n"
        "  mime='application/javascript; charset=utf-8'; nosniff='X-Content-Type-Options: nosniff'\n"
        "  [[ ${CURL_BAD_MIME:-0} != 1 || $url != *'.js'* ]] || mime='text/plain'\n"
        "  [[ ${CURL_MISSING_NOSNIFF:-0} != 1 || $url != *'.js'* ]] || nosniff=''\n"
        "  printf 'Content-Type: %s\\n' \"$mime\" > \"$header_file\"\n"
        "  [[ -z $nosniff ]] || printf '%s\\n' \"$nosniff\" >> \"$header_file\"\n"
        "fi\n"
        "if [[ -n $write_format ]]; then printf '%s' \"$status\"; fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    for executable in (bin_dir / "git", bin_dir / "docker", bin_dir / "curl"):
        executable.chmod(0o755)
    return project, sha, bin_dir


def _run_deploy(
    tmp_path: Path, project: Path, sha: str, bin_dir: Path, *, phase_clock: Path | None = None, **extra_env: str
) -> subprocess.CompletedProcess[str]:
    real_docker = shutil.which("docker")
    env = os.environ | extra_env | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PROJECT_DIR": str(project),
        "DOCKER_CALL_LOG": str(tmp_path / "docker.log"),
        "REAL_DOCKER": real_docker or "docker",
        "CURL_CALL_LOG": str(tmp_path / "curl.log"),
        "CURL_STATE_DIR": str(tmp_path / "curl-state"),
        "WORKTREE_MODE_LOG": str(tmp_path / "worktree-modes.log"),
    }
    command = ["bash", str(DEPLOY_SCRIPT), sha]
    if phase_clock is not None:
        env["DEPLOY_TEST_CLOCK"] = str(phase_clock)
        # Freeze Bash's clock until a real child command advances it at the tested phase.
        command = [
            "bash", "-T", "-c",
            'unset EPOCHSECONDS; trap \'read -r EPOCHSECONDS < "$DEPLOY_TEST_CLOCK"\' DEBUG; source "$@"',
            "_", str(DEPLOY_SCRIPT), sha,
        ]
    return subprocess.run(command, env=env, text=True, capture_output=True, timeout=30)


def _release_root(project: Path) -> Path:
    return project.parent / ".topsbottg-deploy" / "releases"


def _git(project: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(project), *args], text=True, stderr=subprocess.PIPE).strip()


def _next_release(project: Path, parent: str, *, postgres_change: bool = False) -> str:
    old_head = _git(project, "rev-parse", "HEAD")
    _git(project, "checkout", "--detach", parent)
    if postgres_change:
        compose_path = project / "docker-compose.yml"
        compose_path.write_text(
            compose_path.read_text().replace(
                "    image: postgres:16",
                "    image: postgres:16\n    environment: {POSTGRES_PASSWORD: SYNTHETIC_SECRET_MUST_NOT_LEAK}",
            )
        )
        _git(project, "add", "docker-compose.yml")
    _git(project, "commit", "--allow-empty", "-m", "Follow-up release")
    sha = _git(project, "rev-parse", "HEAD")
    _git(project, "update-ref", "refs/remotes/origin/main", sha)
    _git(project, "checkout", "--detach", old_head)
    return sha


def test_deploy_rejects_invalid_sha_before_touching_project() -> None:
    result = subprocess.run(["bash", str(DEPLOY_SCRIPT), "not-a-sha"], text=True, capture_output=True, timeout=5)
    assert result.returncode != 0
    assert "40-character" in result.stderr


def test_deploy_rejects_valid_but_stale_sha(tmp_path: Path) -> None:
    project, _, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(tmp_path, project, "0" * 40, bin_dir)
    assert result.returncode != 0
    assert "Refusing stale deploy" in result.stderr
    assert not (tmp_path / "docker.log").exists()
    assert not (project / "backups").exists()


def test_deploy_rejects_tracked_local_changes(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    (project / "tracked.txt").write_text("local edit\n", encoding="utf-8")
    result = _run_deploy(tmp_path, project, sha, bin_dir)
    assert result.returncode != 0
    assert "Tracked production files" in result.stderr
    assert not (tmp_path / "docker.log").exists()


def test_vps_flock_rejects_concurrent_deploy_before_compose_changes(tmp_path: Path) -> None:
    import fcntl

    project, sha, bin_dir = _production_checkout(tmp_path)
    lock_path = project / ".deploy.lock"
    with lock_path.open("w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        result = _run_deploy(tmp_path, project, sha, bin_dir)
    assert result.returncode == 75
    assert "Another production deployment is active" in result.stderr
    assert not (tmp_path / "docker.log").exists()


@pytest.fixture
def phase_clock(tmp_path: Path) -> Path:
    clock = tmp_path / "clock"
    clock.write_text("1000\n")
    return clock


def test_phase_budget_keeps_lock_through_nested_timeout_and_journals(tmp_path: Path, phase_clock: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    backup = project / "scripts/backup.sh"
    backup.write_text(
        """#!/usr/bin/env bash
set -eu
exec 9>&-
timeout -k .2s 6s bash -c '
  echo "$$" > child-pid
  echo "$DEPLOY_STOP_AT" > "$DEPLOY_TEST_CLOCK"
  flock -n -E 75 .deploy.lock true || echo "$?" > lock-status
  touch phase-finished
'
mkdir -p backups
printf 'SQL\n' > backups/backup.sql
echo 'Backup completed: backups/backup.sql'
""",
        encoding="utf-8",
    )
    result = _run_deploy(tmp_path, project, sha, bin_dir, phase_clock=phase_clock, DEPLOY_PHASE_BUDGET_SECONDS="4")
    assert result.returncode == 76, result.stdout + result.stderr
    assert (project / "phase-finished").exists()
    assert (project / "lock-status").read_text().strip() == "75"
    assert not Path("/proc", (project / "child-pid").read_text().strip()).exists()
    assert not (project / ".deployed-sha").exists()
    assert "SUCCESS" not in result.stdout
    assert "build app" not in (tmp_path / "docker.log").read_text()
    assert "phase=backup exit=76" in (project / ".deploy-failures.log").read_text()
    assert subprocess.run(["flock", "-n", str(project / ".deploy.lock"), "true"]).returncode == 0


def test_nested_backup_timeout_kills_its_child_and_keeps_deploy_journal(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    (project / "scripts/backup.sh").write_text(
        """#!/usr/bin/env bash
exec 9>&-
timeout -k .2s .5s bash -c 'trap "" TERM; echo "$$" > child-pid; exec sleep 60'
status=$?
echo "$status" > timeout-status
exit "$status"
""",
        encoding="utf-8",
    )
    result = _run_deploy(tmp_path, project, sha, bin_dir)
    assert result.returncode == 1
    assert (project / "timeout-status").read_text().strip() == "137"
    assert not Path("/proc", (project / "child-pid").read_text().strip()).exists()
    assert not (project / ".deployed-sha").exists()
    assert "phase=backup exit=1" in (project / ".deploy-failures.log").read_text()
    assert subprocess.run(["flock", "-n", str(project / ".deploy.lock"), "true"]).returncode == 0


def test_phase_budget_expiring_during_final_publication_preserves_success(tmp_path: Path, phase_clock: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    previous = _git(project, "rev-parse", "HEAD")
    (project / ".deployed-sha").write_text(previous + "\n")
    git = bin_dir / "git"
    shim = git.read_text()
    git.write_text(
        shim.replace(
            "#!/usr/bin/env bash\n",
            """#!/usr/bin/env bash
if [[ $1 == merge ]]; then
  echo "$DEPLOY_STOP_AT" > "$DEPLOY_TEST_CLOCK"
  flock -n -E 75 .deploy.lock true || echo "$?" > lock-status
fi
""",
            1,
        )
    )
    result = _run_deploy(tmp_path, project, sha, bin_dir, phase_clock=phase_clock, DEPLOY_PHASE_BUDGET_SECONDS="4")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (project / "lock-status").read_text().strip() == "75"
    assert (project / ".deployed-sha").read_text().strip() == sha
    assert _git(project, "rev-parse", "HEAD") == sha
    assert not (project / ".deploy-in-progress").exists()
    assert "skipping release cleanup" in result.stderr
    assert f"SUCCESS: deployed {sha}" in result.stdout


def test_backup_failure_stops_before_build_or_migration(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path, backup_fails=True)
    result = _run_deploy(tmp_path, project, sha, bin_dir)
    assert result.returncode != 0
    assert "Backup script failed" in result.stderr
    calls = (tmp_path / "docker.log").read_text(encoding="utf-8")
    assert "pg_isready" in calls
    assert "build app" not in calls
    assert "alembic current" not in calls


def test_app_health_failure_stops_before_frontend_switch_without_leaking_logs(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(tmp_path, project, sha, bin_dir, FAIL_APP_START="1")
    assert result.returncode != 0
    assert "SECRET_PRODUCTION_LOG_LINE_DO_NOT_EMIT" not in result.stdout + result.stderr
    failure_log = project / ".deploy-failures.log"
    assert failure_log.exists()
    journal = failure_log.read_text(encoding="utf-8")
    assert "SECRET_PRODUCTION_LOG_LINE_DO_NOT_EMIT" not in journal
    assert "phase=app-replacement-and-health exit=1" in journal
    assert f"runtime app count=1 revision={sha} status=running" in journal
    assert (project / ".deploy-in-progress").read_text().strip() == sha
    assert _release_root(project).joinpath(sha).is_dir()
    assert failure_log.stat().st_mode & 0o777 == 0o600
    assert (project / "frontend/index.html").read_text(encoding="utf-8") == "old frontend\n"
    assert subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], text=True).strip() != sha
    calls = (tmp_path / "docker.log").read_text(encoding="utf-8")
    assert " app" in calls
    assert not [line for line in calls.splitlines() if "up -d" in line and line.endswith("nginx")]
    assert not (project / ".deployed-sha").exists()
    assert len([line for line in calls.splitlines() if "up -d" in line and line.endswith("app")]) == 1


def test_endpoint_health_failure_fails_release_after_nginx_check(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(
        tmp_path, project, sha, bin_dir, CURL_FAIL_MATCH="/healthz", CURL_PERMANENT_STATUS="403"
    )
    assert result.returncode != 0
    assert "endpoint-verification" in result.stderr
    assert "URL=http://127.0.0.1:18080/healthz HTTP=403 curl_exit=0" in result.stderr
    assert not (project / ".deployed-sha").exists()
    assert (project / "frontend/index.html").read_text(encoding="utf-8") == "old frontend\n"
    docker_calls = (tmp_path / "docker.log").read_text(encoding="utf-8")
    nginx_calls = [line for line in docker_calls.splitlines() if "up -d" in line and line.endswith("nginx")]
    assert len(nginx_calls) == 1
    assert "--no-deps --force-recreate" in nginx_calls[0]


@pytest.mark.parametrize(
    ("env", "expected_calls"),
    [
        ({}, 4),
        ({"CURL_FAIL_MATCH": "/healthz", "CURL_FIRST_EXIT": "56"}, 5),
        ({"CURL_FAIL_MATCH": "/healthz", "CURL_FIRST_STATUS": "502"}, 5),
    ],
)
def test_endpoint_verification_retries_only_transient_failures(
    tmp_path: Path, env: dict[str, str], expected_calls: int
) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(tmp_path, project, sha, bin_dir, **env)
    assert result.returncode == 0, result.stderr + result.stdout
    assert len((tmp_path / "curl.log").read_text(encoding="utf-8").splitlines()) == expected_calls
    docker_calls = (tmp_path / "docker.log").read_text(encoding="utf-8").splitlines()
    assert sum(" build app" in call for call in docker_calls) == 1
    assert sum("alembic current" in call for call in docker_calls) == 1
    assert sum("up -d" in call for call in docker_calls) == 2


@pytest.mark.parametrize("status", ["403", "404"])
def test_permanent_endpoint_status_is_not_retried(tmp_path: Path, status: str) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(
        tmp_path, project, sha, bin_dir, CURL_FAIL_MATCH="/healthz", CURL_PERMANENT_STATUS=status
    )
    assert result.returncode != 0
    assert f"URL=http://127.0.0.1:18080/healthz HTTP={status} curl_exit=0" in result.stderr
    assert len((tmp_path / "curl.log").read_text(encoding="utf-8").splitlines()) == 1


def test_persistent_tcp_reset_fails_after_bounded_attempts_without_secret_output(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(
        tmp_path, project, sha, bin_dir, CURL_FAIL_MATCH="/healthz", CURL_PERMANENT_EXIT="56"
    )
    assert result.returncode != 0
    assert "URL=http://127.0.0.1:18080/healthz HTTP=000 curl_exit=56" in result.stderr
    assert len((tmp_path / "curl.log").read_text(encoding="utf-8").splitlines()) == 5
    assert "SECRET_IN_CURL_DIAGNOSTIC" not in result.stdout + result.stderr


@pytest.mark.parametrize("env", [{"CURL_BAD_MIME": "1"}, {"CURL_MISSING_NOSNIFF": "1"}])
def test_javascript_requires_valid_mime_and_nosniff(tmp_path: Path, env: dict[str, str]) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(tmp_path, project, sha, bin_dir, **env)
    assert result.returncode != 0
    assert "/miniapp/app.js?v=1" in result.stderr
    assert not (project / ".deployed-sha").exists()


def test_each_required_endpoint_is_checked_independently(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(
        tmp_path, project, sha, bin_dir, CURL_FAIL_MATCH="/miniapp/styles.css", CURL_PERMANENT_STATUS="404"
    )
    assert result.returncode != 0
    assert "URL=http://127.0.0.1:18080/miniapp/styles.css HTTP=404 curl_exit=0" in result.stderr
    calls = (tmp_path / "curl.log").read_text(encoding="utf-8")
    assert "/healthz" in calls
    assert "/miniapp/" in calls
    assert "/miniapp/styles.css" in calls
    assert "/miniapp/app.js" not in calls


def test_deploy_happy_path_records_sha_and_recreates_only_nginx(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(tmp_path, project, sha, bin_dir)
    assert result.returncode == 0, result.stderr + result.stdout
    assert (project / ".deployed-sha").read_text(encoding="utf-8").strip() == sha
    assert (project / "frontend/index.html").read_text(encoding="utf-8") == "new frontend\n"

    docker_calls = (tmp_path / "docker.log").read_text(encoding="utf-8")
    release_file = f"--file {tmp_path}/apps/.topsbottg-deploy/releases/{sha}/docker-compose.yml"
    for line in docker_calls.splitlines():
        if any(token in line for token in (" config --format json", " build app", "up -d", "alembic current")):
            if "config --format json" in line and "--project-name" not in line:
                continue
            assert release_file in line
            assert "--project-name custom-topsbottg" in line
    assert f"--file {project}/docker-compose.yml config --format json" in docker_calls
    assert "--force-recreate" in docker_calls
    assert "--no-deps --force-recreate" in docker_calls
    app_up_calls = [line for line in docker_calls.splitlines() if "up -d" in line and line.endswith("app")]
    assert len(app_up_calls) == 1
    assert "--wait-timeout 180 app" in app_up_calls[0]
    nginx_up_calls = [line for line in docker_calls.splitlines() if "up -d" in line and line.endswith("nginx")]
    assert "--wait-timeout 180 nginx" in nginx_up_calls[0]
    assert len(nginx_up_calls) == 1
    assert "--no-deps --force-recreate" in nginx_up_calls[0]
    assert " postgres" not in nginx_up_calls[0]
    assert " app" not in nginx_up_calls[0]
    compose_up_calls = [line for line in docker_calls.splitlines() if "up -d" in line]
    assert len(compose_up_calls) == 2
    assert any(line.endswith(" app") for line in compose_up_calls)

    curl_calls = (tmp_path / "curl.log").read_text(encoding="utf-8")
    assert "http://127.0.0.1:18080/healthz" in curl_calls
    assert "http://127.0.0.1:18080/miniapp/" in curl_calls
    assert "http://127.0.0.1:18080/miniapp/styles.css" in curl_calls
    assert "http://127.0.0.1:18080/miniapp/app.js?v=1" in curl_calls
    resolved = json.loads((tmp_path / "compose-resolved.json").read_text(encoding="utf-8"))
    release_dir = tmp_path / "apps" / ".topsbottg-deploy" / "releases" / sha
    assert resolved["services"]["app"]["build"]["context"] == str(release_dir)
    assert resolved["services"]["nginx"]["volumes"][0]["source"] == str(release_dir / "frontend")
    assert resolved["volumes"]["postgres_data"]["name"] == "custom-topsbottg_postgres_data"
    assert resolved["networks"]["default"]["name"] == "custom-topsbottg_default"


def test_frontend_created_under_restrictive_umask_is_readable_by_nginx(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    env_mode_before = (project / ".env").stat().st_mode
    result = _run_deploy(tmp_path, project, sha, bin_dir)
    assert result.returncode == 0, result.stderr + result.stdout

    original_modes = (tmp_path / "worktree-modes.log").read_text(encoding="utf-8").splitlines()
    assert "700 d" in original_modes
    assert original_modes.count("600 f") >= 2

    release_frontend = tmp_path / "apps" / ".topsbottg-deploy" / "releases" / sha / "frontend"
    release_dir = release_frontend.parent
    assert (release_frontend / "index.html").stat().st_mode & 0o004
    assert (release_frontend / "app.js").stat().st_mode & 0o004
    assert (release_frontend / "js/module.js").stat().st_mode & 0o004
    for directory in (release_frontend, release_frontend / "js"):
        assert directory.stat().st_mode & 0o005 == 0o005
    assert release_dir.joinpath("tracked.txt").stat().st_mode & 0o077 == 0
    assert (project / ".env").stat().st_mode == env_mode_before
    assert result.stdout.index("Making only the release frontend readable") < result.stdout.index(
        "Recreating only the Compose nginx service"
    )


def test_sha_changes_during_second_postgres_check(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    next_sha = _next_release(project, sha)
    _git(project, "update-ref", "refs/remotes/origin/main", sha)
    result = _run_deploy(tmp_path, project, sha, bin_dir, NEXT_MAIN_DURING_POSTGRES=next_sha)
    assert result.returncode != 0
    assert "phase=sha-revalidation Refusing stale deploy" in result.stderr
    assert (project / "backups/backup.sql").is_file()
    assert "up -d" not in (tmp_path / "docker.log").read_text()
    assert not (project / ".deploy-in-progress").exists()


@pytest.mark.parametrize("failure", ["FAIL_APP_START", "FAIL_NGINX_START"])
def test_failed_release_resumes_latest_main(tmp_path: Path, failure: str) -> None:
    project, base_sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(tmp_path, project, base_sha, bin_dir)
    assert result.returncode == 0, result.stderr + result.stdout
    bad_sha = _next_release(project, base_sha)
    result = _run_deploy(tmp_path, project, bad_sha, bin_dir, **{failure: "1"})
    assert result.returncode != 0
    assert (project / ".deployed-sha").read_text().strip() == base_sha
    assert _git(project, "rev-parse", "HEAD") == base_sha
    assert _release_root(project).joinpath(bad_sha).is_dir()
    next_sha = _next_release(project, bad_sha)
    result = _run_deploy(tmp_path, project, next_sha, bin_dir)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "A previous deployment did not finish" in result.stdout
    assert f"runtime app count=1 revision={bad_sha}" in result.stdout
    assert (project / ".deployed-sha").read_text().strip() == next_sha
    assert (project / ".previous-deployed-sha").read_text().strip() == base_sha
    assert _git(project, "rev-parse", "HEAD") == next_sha
    assert not (project / ".deploy-in-progress").exists()
    assert set(p.name for p in _release_root(project).iterdir()) == {base_sha, next_sha}


@pytest.mark.parametrize("fault", [{"BAD_REVISION": "app"}, {"BAD_MOUNT": "nginx"}])
def test_runtime_labels_and_mounts_are_verified(tmp_path: Path, fault: dict[str, str]) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    result = _run_deploy(tmp_path, project, sha, bin_dir, **fault)
    assert result.returncode != 0
    assert "Runtime project, revision, health or bind mounts do not match" in result.stderr
    assert _release_root(project).joinpath(sha).is_dir()
    assert not (project / ".deployed-sha").exists()


@pytest.mark.parametrize("reference", ["mount", "config", "unknown"])
def test_release_cleanup_accounts_for_stopped_container_references(tmp_path: Path, reference: str) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    assert _run_deploy(tmp_path, project, sha, bin_dir).returncode == 0
    prev_sha = _next_release(project, sha)
    assert _run_deploy(tmp_path, project, prev_sha, bin_dir).returncode == 0
    next_sha = _next_release(project, prev_sha)
    root = _release_root(project)
    state_path = tmp_path / "docker-state.json"
    containers = json.loads(state_path.read_text())
    labels = {
        "com.docker.compose.project": "custom-topsbottg",
        "com.docker.compose.service": "oneoff",
        "com.docker.compose.project.working_dir": str(project),
        "com.docker.compose.project.config_files": str(project / "docker-compose.yml"),
    }
    mounts = []
    if reference == "mount":
        mounts.append({"Type": "bind", "Source": str(root / sha / "frontend")})
    elif reference == "config":
        labels["com.docker.compose.project.config_files"] += f",{root / sha / 'docker-compose.yml'}"
    else:
        del labels["com.docker.compose.project.config_files"]
    containers["reference"] = {
        "Id": "reference", "State": {"Status": "exited", "Running": False},
        "Config": {"Labels": labels}, "Mounts": mounts,
    }
    state_path.write_text(json.dumps(containers))
    result = _run_deploy(tmp_path, project, next_sha, bin_dir)
    assert result.returncode == 0, result.stderr + result.stdout
    assert root.joinpath(sha).is_dir()
    assert ("cleanup skipped or stopped" in result.stderr) == (reference == "unknown")

    del containers["reference"]
    state_path.write_text(json.dumps(containers))
    result = _run_deploy(tmp_path, project, next_sha, bin_dir)
    assert result.returncode == 0, result.stderr + result.stdout
    assert set(p.name for p in root.iterdir()) == {prev_sha, next_sha}


def test_cleanup_error_preserves_success_and_unused_worktree(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    old_sha = _git(project, "rev-parse", "HEAD")
    assert _run_deploy(tmp_path, project, sha, bin_dir).returncode == 0
    root = _release_root(project)
    _git(project, "worktree", "add", "--detach", str(root / old_sha), old_sha)
    next_sha = _next_release(project, sha)
    result = _run_deploy(tmp_path, project, next_sha, bin_dir, FAIL_CLEANUP_SHA=next_sha)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "cleanup skipped or stopped" in result.stderr
    assert root.joinpath(old_sha).is_dir()
    assert (project / ".deployed-sha").read_text().strip() == next_sha


def test_postgres_configuration_drift_blocks_deploy_without_leaking_values(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    next_sha = _next_release(project, sha, postgres_change=True)
    result = _run_deploy(tmp_path, project, next_sha, bin_dir)
    assert result.returncode != 0
    assert "Manual PostgreSQL operation required" in result.stderr
    journal = (project / ".deploy-failures.log").read_text()
    assert "SYNTHETIC_SECRET_MUST_NOT_LEAK" not in (result.stdout + result.stderr + journal)
    assert "up -d" not in (tmp_path / "docker.log").read_text()
    assert not (project / "backups").exists()


@pytest.mark.parametrize("removed_option", ["enable_ipv4", "ip_range"])
@pytest.mark.parametrize("rename_network", [False, True])
def test_postgres_rejects_live_network_with_removed_option(tmp_path: Path, removed_option: str, rename_network: bool):
    project, sha, bin_dir = _production_checkout(tmp_path)
    _git(project, "checkout", "--detach", sha)
    compose_file = project / "docker-compose.yml"
    previous_name = "custom-topsbottg_default"
    model = compose_file.read_text() + f"networks:\n  default:\n    name: {previous_name}\n"
    if removed_option == "enable_ipv4":
        model += "    enable_ipv6: true\n"
        removed = "    enable_ipv4: false\n"
        live_pools = [{"Subnet": "fd42:60::/64", "Gateway": "fd42:60::1"}]
    else:
        model += "    ipam:\n      config:\n        - subnet: 172.30.0.0/16\n          gateway: 172.30.0.1\n"
        removed = "          ip_range: 172.30.4.0/24\n"
        live_pools = [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1", "IPRange": "172.30.4.0/24"}]
    compose_file.write_text(model + removed)
    _git(project, "add", "docker-compose.yml")
    _git(project, "commit", "-m", "Active network configuration")
    deployed_sha = _git(project, "rev-parse", "HEAD")

    target_name = f"{previous_name}_new" if rename_network else previous_name
    compose_file.write_text(model.replace(previous_name, target_name))
    _git(project, "add", "docker-compose.yml")
    _git(project, "commit", "-m", "Remove a network option")
    target_sha = _git(project, "rev-parse", "HEAD")
    _git(project, "update-ref", "refs/remotes/origin/main", target_sha)
    _git(project, "checkout", "--detach", deployed_sha)
    marker = project / ".deployed-sha"
    marker.write_text(deployed_sha + "\n")

    live_network = {
        "Name": target_name, "Id": "network-id", "Driver": "bridge", "Options": {},
        "Internal": False, "Attachable": False, "EnableIPv4": removed_option != "enable_ipv4",
        "EnableIPv6": removed_option == "enable_ipv4",
        "Labels": {"com.docker.compose.project": "custom-topsbottg", "com.docker.compose.network": "default"},
        "IPAM": {"Driver": "default", "Options": {}, "Config": live_pools},
    }
    result = _run_deploy(tmp_path, project, target_sha, bin_dir, POSTGRES_NETWORK_INSPECT=json.dumps(live_network))
    assert result.returncode != 0
    assert "Manual PostgreSQL operation required" in result.stderr
    calls = (tmp_path / "docker.log").read_text()
    assert "up -d" not in calls
    assert ("network inspect -- network-id" in calls) is rename_network
    assert marker.read_text().strip() == deployed_sha
    assert _git(project, "rev-parse", "HEAD") == deployed_sha
    assert not (project / "backups").exists()


def test_failure_journal_is_private_bounded_and_replaces_raw_legacy_log(tmp_path: Path) -> None:
    project, _, bin_dir = _production_checkout(tmp_path)
    journal = project / ".deploy-failures.log"
    journal.write_text("SECRET_LEGACY_LOG\n" * 1000)
    assert _run_deploy(tmp_path, project, "0" * 40, bin_dir).returncode != 0
    assert "SECRET_LEGACY_LOG" not in journal.read_text()
    journal.write_text("deploy failure journal v1\n" + "old entry\n" * 1000)
    assert _run_deploy(tmp_path, project, "0" * 40, bin_dir).returncode != 0
    assert "phase=sha-validation exit=1" in journal.read_text()
    assert 8192 <= journal.stat().st_size < 8704
    assert journal.stat().st_mode & 0o777 == 0o600


def test_successful_deploy_replaces_raw_legacy_log(tmp_path: Path) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    journal = project / ".deploy-failures.log"
    journal.write_text("SECRET_LEGACY_LOG\n" * 1000)
    journal.chmod(0o644)
    result = _run_deploy(tmp_path, project, sha, bin_dir)
    assert result.returncode == 0, result.stderr + result.stdout
    assert journal.read_text() == "deploy failure journal v1\n"
    assert journal.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("transport_status", [0, 124, 255, 137, "late255"])
def test_ci_bootstraps_deploy_script_on_first_run_with_strict_host_checking(
    tmp_path: Path, transport_status: int | str,
) -> None:
    project, sha, bin_dir = _production_checkout(tmp_path)
    remote_home = tmp_path / "remote-home"
    remote_home.mkdir()
    remote_script = remote_home / ".topsbottg-deploy-42-1.sh"
    assert not remote_script.exists()

    if transport_status == "late255":
        backup = project / "scripts/backup.sh"
        backup.write_text(
            "#!/usr/bin/env bash\n"
            "touch backup-ready\n"
            "for (( i=0; i<200; i++ )); do [[ ! -e backup-resume ]] || break; sleep .1; done\n"
            "[[ -e backup-resume ]] || exit 1\n"
            "mkdir -p backups; printf sql > backups/backup.sql\n"
            "echo 'Backup completed: backups/backup.sql'\n",
            encoding="utf-8",
        )

    (bin_dir / "scp").write_text(
        "#!/usr/bin/env bash\n"
        "echo \"scp $*\" >> \"$SSH_CALL_LOG\"\n"
        "[[ $* == *'StrictHostKeyChecking=yes'* ]] || exit 81\n"
        "for arg in \"$@\"; do if [[ $arg == UserKnownHostsFile=* ]]; then "
        "grep -Fq '[vps.example.invalid]:2222 ssh-ed25519 AAAATEST' \"${arg#*=}\" || exit 84; fi; done\n"
        "while (($#)); do case $1 in -q) shift;; -i|-o|-P) shift 2;; *) break;; esac; done\n"
        "source_file=$1; target=${2#*:}; cp \"$source_file\" \"$REMOTE_HOME/${target##*/}\"\n",
        encoding="utf-8",
    )
    (bin_dir / "ssh").write_text(
        "#!/usr/bin/env bash\n"
        "echo \"ssh $*\" >> \"$SSH_CALL_LOG\"\n"
        "[[ $* == *'StrictHostKeyChecking=yes'* ]] || exit 82\n"
        "for arg in \"$@\"; do if [[ $arg == UserKnownHostsFile=* ]]; then "
        "grep -Fq '[vps.example.invalid]:2222 ssh-ed25519 AAAATEST' \"${arg#*=}\" || exit 85; fi; done\n"
        "remote_command=${@: -1}\n"
        "[[ $remote_command == *\"$REMOTE_SHA\"* ]] || exit 83\n"
        "cat > \"$REMOTE_HOME/remote-runner.sh\"\n"
        "if [[ $TRANSPORT_STATUS == late255 ]]; then\n"
        "  setsid bash \"$REMOTE_HOME/remote-runner.sh\" \"$REMOTE_HOME/.topsbottg-deploy-42-1.sh\" \"$REMOTE_SHA\" "
        "</dev/null >\"$REMOTE_HOME/host.log\" 2>&1 &\n"
        "  remote_pid=$!\n"
        "  for (( i=0; i<100; i++ )); do [[ ! -e $PROJECT_DIR/backup-ready ]] || break; sleep .1; done\n"
        "  [[ -e $PROJECT_DIR/backup-ready ]] || exit 86\n"
        "  kill -HUP \"$remote_pid\" || exit 87\n"
        "  exit 255\n"
        "fi\n"
        "(( TRANSPORT_STATUS == 0 )) || exit \"$TRANSPORT_STATUS\"\n"
        "bash \"$REMOTE_HOME/remote-runner.sh\" \"$REMOTE_HOME/.topsbottg-deploy-42-1.sh\" \"$REMOTE_SHA\"\n",
        encoding="utf-8",
    )
    (bin_dir / "scp").chmod(0o755)
    (bin_dir / "ssh").chmod(0o755)
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PROJECT_DIR": str(project),
        "DOCKER_CALL_LOG": str(tmp_path / "docker.log"),
        "REAL_DOCKER": shutil.which("docker") or "docker",
        "CURL_CALL_LOG": str(tmp_path / "curl.log"),
        "WORKTREE_MODE_LOG": str(tmp_path / "worktree-modes.log"),
        "SSH_CALL_LOG": str(tmp_path / "ssh.log"),
        "REMOTE_HOME": str(remote_home),
        "REMOTE_SHA": sha,
        "TRANSPORT_STATUS": str(transport_status),
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "DEPLOY_HOST": "vps.example.invalid",
        "DEPLOY_PORT": "2222",
        "DEPLOY_USER": "deploy",
        "DEPLOY_KNOWN_HOSTS": "[vps.example.invalid]:2222 ssh-ed25519 AAAATEST",
        "SSH_PRIVATE_KEY": "test-only-private-key",
    }
    result = subprocess.run(
        ["bash", str(CI_DEPLOY_SCRIPT), sha], env=env, text=True, capture_output=True, timeout=40
    )
    expected_status = 255 if transport_status == "late255" else transport_status
    assert result.returncode == expected_status, result.stderr + result.stdout
    if transport_status == "late255":
        try:
            assert "outcome unknown" in result.stderr
            assert "deploy completed" not in result.stdout
            assert not (project / ".deployed-sha").exists()
            assert _run_deploy(tmp_path, project, sha, bin_dir).returncode == 75
        finally:
            (project / "backup-resume").touch()
        import time

        deadline = time.monotonic() + 15
        while remote_script.exists() and time.monotonic() < deadline:
            time.sleep(.1)
        assert not remote_script.exists()
        assert (project / ".deployed-sha").read_text().strip() == sha
        return
    if transport_status:
        assert "outcome unknown" in result.stderr
        assert "deploy completed" not in result.stdout
        assert not (project / ".deployed-sha").exists()
        return
    assert "deploy completed" in result.stdout
    assert (project / ".deployed-sha").read_text(encoding="utf-8").strip() == sha
    assert not remote_script.exists(), "remote bootstrap script should be removed after execution"
    ssh_calls = (tmp_path / "ssh.log").read_text(encoding="utf-8")
    assert "StrictHostKeyChecking=yes" in ssh_calls
    assert "UserKnownHostsFile=" in ssh_calls
    assert "2222" in ssh_calls
