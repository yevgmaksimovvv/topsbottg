from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backup-offsite.sh"
REAL_RESTIC = shutil.which("restic")
pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux offsite backup harness")
READY = "topsbottg-postgres,topsbottg-postgres-verified"
PENDING = "topsbottg-postgres-pending"


@pytest.fixture
def project(tmp_path: Path):
    root = tmp_path / "project"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for name in (SCRIPT.name, "backup-archive.sh", "backup-offsite-snapshots.py"):
        shutil.copy2(SCRIPT.with_name(name), scripts / name)

    backup_dir = tmp_path / "backups with spaces"
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o700)

    config_dir = tmp_path / "offsite config"
    config_dir.mkdir(mode=0o700)
    config_dir.chmod(0o700)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -eu
[[ "$*" == *"pg_restore --list"* ]] || exit 90
[[ "${DOCKER_MODE:-ok}" != "restore_fail" ]] || exit 1
grep -q '^TOPSBOT_SYNTHETIC_DUMP' || exit 1
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)

    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "BACKUP_DIR": str(backup_dir),
        "OFFSITE_CONFIG_DIR": str(config_dir),
        "OFFSITE_TIMEOUT_SECONDS": "120",
        "TOPSBOT_OFFSITE_TESTING": "1",
        "TZ": "UTC",
    }
    env.pop("RESTIC_PASSWORD", None)
    env.pop("RESTIC_PASSWORD_COMMAND", None)
    return {
        "root": root,
        "backup_dir": backup_dir,
        "config_dir": config_dir,
        "bin_dir": bin_dir,
        "env": env,
    }


def write_config(project, repository: str, password: str = "synthetic-restic-password"):
    config_dir = project["config_dir"]
    config = config_dir / "config"
    config.write_text(f"RESTIC_REPOSITORY={shlex.quote(repository)}\n", encoding="utf-8")
    config.chmod(0o600)
    password_file = config_dir / "restic-password"
    password_file.write_text(password + "\n", encoding="utf-8")
    password_file.chmod(0o600)
    return password_file


def create_archive(project, name=None, content=None, *, source_time=None, write_delay=5):
    if source_time is None:
        source_time = datetime.now(UTC) - timedelta(seconds=10)
    if name is None:
        name = f"topsbottg-{source_time:%Y%m%dT%H%M%SZ}-abcdefghij.dump"
    if content is None:
        content = b"TOPSBOT_SYNTHETIC_DUMP\n" + b"SYNTHETIC_ONLY_PAYLOAD\n"
    path = project["backup_dir"] / name
    path.write_bytes(content)
    path.chmod(0o600)
    mtime = int(source_time.timestamp()) + write_delay
    os.utime(path, (mtime, mtime))
    return path


def restic_env(project, repository: Path):
    env = project["env"] | {
        "RESTIC_REPOSITORY": str(repository),
        "RESTIC_PASSWORD_FILE": str(project["config_dir"] / "restic-password"),
    }
    env.pop("RESTIC_PASSWORD", None)
    env.pop("RESTIC_PASSWORD_COMMAND", None)
    return env


def init_repository(project, repository: Path):
    if REAL_RESTIC is None:
        pytest.skip("restic is not installed")
    write_config(project, str(repository))
    subprocess.run(
        [REAL_RESTIC, "init"],
        env=restic_env(project, repository),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def run_offsite(project, *args, **changes):
    return subprocess.run(
        ["bash", str(project["root"] / "scripts" / "backup-offsite.sh"), *args],
        env=project["env"] | changes,
        capture_output=True,
        text=True,
        timeout=130,
    )


def list_snapshots(project, repository: Path, tag=READY):
    result = subprocess.run(
        [REAL_RESTIC, "snapshots", "--json", *(["--tag", tag] if tag else [])],
        env=restic_env(project, repository),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return json.loads(result.stdout)


def test_offsite_unit_uses_service_user_home():
    unit = SCRIPT.with_name("topsbottg-backup-offsite.service.in").read_text()
    assert "User=@DEPLOY_USER@" in unit.splitlines()
    assert "%h" not in unit
    assert "OFFSITE_CONFIG_DIR" not in unit
    assert "HOME=" not in unit
    assert "SetLoginEnvironment=no" not in unit


@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") != "true",
    reason="Requires an isolated GitHub-hosted systemd system manager",
)
def test_system_service_receives_login_home():
    username = subprocess.check_output(["id", "-un"], text=True).strip()
    expected_home = subprocess.check_output(
        ["getent", "passwd", username], text=True
    ).split(":")[5]
    result = subprocess.run(
        [
            "sudo", "-n", "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
            f"--property=User={username}", "/usr/bin/printenv", "HOME",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.stdout.strip() == expected_home


def test_default_config_is_resolved_from_service_user_home(project):
    home = project["root"] / "service home"
    config_dir = home / ".config" / "topsbottg" / "offsite"
    config_dir.mkdir(parents=True, mode=0o700)
    project["config_dir"] = config_dir
    project["env"]["HOME"] = str(home)
    project["env"].pop("OFFSITE_CONFIG_DIR")
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    archive = create_archive(project)

    result = run_offsite(project)
    assert result.returncode == 0, result.stderr
    assert "Offsite backup created:" in result.stdout
    check = run_offsite(project, "--check")
    assert check.returncode == 0, check.stderr
    assert "Offsite backup status: ok;" in check.stdout
    assert archive.exists()


def test_encrypted_backup_restore_and_idempotent_repeat(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    marker = b"TOPSBOT_SYNTHETIC_SECRET_MARKER_NOT_FOR_PRODUCTION"
    archive = create_archive(project, content=b"TOPSBOT_SYNTHETIC_DUMP\n" + marker + b"\n")

    first = run_offsite(project)
    assert first.returncode == 0, first.stderr
    assert "Offsite backup created:" in first.stdout
    snapshots = list_snapshots(project, repository)
    assert len(snapshots) == 1

    restore_dir = project["root"] / "restored"
    restore_dir.mkdir(mode=0o700)
    subprocess.run(
        [REAL_RESTIC, "restore", snapshots[0]["id"], "--target", str(restore_dir)],
        env=restic_env(project, repository),
        check=True,
        capture_output=True,
        timeout=30,
    )
    restored = next(restore_dir.rglob(archive.name))
    assert hashlib.sha256(restored.read_bytes()).digest() == hashlib.sha256(archive.read_bytes()).digest()

    repository_files = [path for path in repository.rglob("*") if path.is_file()]
    assert repository_files
    assert all(marker not in path.read_bytes() for path in repository_files)
    assert archive.exists()

    second = run_offsite(project)
    assert second.returncode == 0, second.stderr
    assert "Offsite backup already verified:" in second.stdout
    assert len(list_snapshots(project, repository)) == 1
    assert archive.exists()

    check = run_offsite(project, "--check")
    assert check.returncode == 0, check.stderr
    assert "Offsite backup status: ok;" in check.stdout
    assert len(list_snapshots(project, repository)) == 1


def test_retention_keeps_the_current_version_in_an_occupied_calendar_slot(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    source_time = (datetime.now(UTC) - timedelta(minutes=10)).replace(second=30, microsecond=0)
    history_dir = project["root"] / "history" / ".offsite-staging"
    history_dir.mkdir(parents=True)
    for seconds in (-1, 1):
        stamp = source_time + timedelta(seconds=seconds)
        history_archive = history_dir / f"topsbottg-{stamp:%Y%m%dT%H%M%SZ}-abcdefghij.dump"
        history_archive.write_bytes(b"synthetic history")
        subprocess.run(
            [
                REAL_RESTIC, "backup", "--time", stamp.strftime("%F %T"),
                "--tag", READY, "--", str(history_archive),
            ],
            env=restic_env(project, repository), check=True, capture_output=True, timeout=30,
        )
    history_ids = {item["id"] for item in list_snapshots(project, repository)}

    old_snapshot_ids = set()
    for version in range(5):
        content = b"TOPSBOT_SYNTHETIC_DUMP\n" + bytes([ord("A") + version]) * 128
        archive = create_archive(project, content=content, source_time=source_time)

        result = run_offsite(project)
        assert result.returncode == 0, result.stderr
        assert "Offsite backup created:" in result.stdout
        prefix = result.stdout.split()[-1]
        snapshots = list_snapshots(project, repository)
        matches = [item for item in snapshots if item["id"].startswith(prefix)]
        assert len(matches) == 1, f"Reported snapshot disappeared during retention: {prefix}"
        (snapshot,) = matches
        snapshot_id = snapshot["id"]
        assert datetime.fromisoformat(snapshot["time"]) == source_time
        assert {item["id"] for item in snapshots} == history_ids | {snapshot_id}
        assert snapshot_id not in old_snapshot_ids
        old_snapshot_ids.add(snapshot_id)

    repeat = run_offsite(project)
    assert repeat.returncode == 0, repeat.stderr
    assert "Offsite backup already verified:" in repeat.stdout
    assert repeat.stdout.split()[-1] == snapshot_id[:12]
    restored = subprocess.run(
        [REAL_RESTIC, "dump", snapshot_id, str(project["backup_dir"] / ".offsite-staging" / archive.name)],
        env=restic_env(project, repository), check=True, capture_output=True, timeout=30,
    )
    assert hashlib.sha256(restored.stdout).digest() == hashlib.sha256(content).digest()
    assert archive.read_bytes() == content


def test_retention_groups_different_archive_paths_and_keeps_local_files(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)

    history_dir = project["root"] / "historical archives" / ".offsite-staging"
    history_dir.mkdir(parents=True)
    # Fixed UTC history makes calendar boundaries independent of the test date.
    # The current upload occupies one daily, weekly and monthly slot.
    daily = [
        datetime(2025, 5, 25, 12, tzinfo=UTC) - timedelta(days=index)
        for index in range(16)
    ]
    weekly = [
        datetime(2025, 5, 4, 12, tzinfo=UTC) - timedelta(weeks=index)
        for index in range(10)
    ]
    monthly = []
    for index in range(14):
        year, month = divmod(2025 * 12 - index, 12)
        monthly.append(datetime(year, month + 1, 15, 12, tzinfo=UTC))
    history = daily + weekly + monthly + [daily[0] - timedelta(hours=1)]
    history_paths = {}
    for index, snapshot_time in enumerate(history):
        history_archive = history_dir / f"topsbottg-{snapshot_time:%Y%m%dT%H%M%SZ}-{index:010d}.dump"
        history_paths[snapshot_time] = history_archive
        history_archive.write_bytes(
            b"TOPSBOT_SYNTHETIC_DUMP\n" + history_archive.name.encode()
        )
        history_archive.chmod(0o600)
        old_mtime = snapshot_time.timestamp() + 1
        os.utime(history_archive, (old_mtime, old_mtime))
        subprocess.run(
            [
                REAL_RESTIC,
                "backup",
                "--time",
                snapshot_time.strftime("%Y-%m-%d %H:%M:%S"),
                "--tag",
                f"{READY},topsbottg-sha256-{hashlib.sha256(history_archive.read_bytes()).hexdigest()}",
                "--force",
                "--",
                str(history_archive),
            ],
            env=restic_env(project, repository),
            check=True,
            capture_output=True,
            timeout=30,
        )

    legacy = history_dir / "topsbottg-20200101T010000Z-legacy2020.dump"
    legacy.write_bytes(b"synthetic legacy bytes")
    pending = history_dir / "topsbottg-20200101T010000Z-pending123.dump"
    pending.write_bytes(b"synthetic pending bytes")
    for tag, path in (("topsbottg-postgres", legacy), (PENDING, pending)):
        subprocess.run(
            [REAL_RESTIC, "backup", "--time", "2020-01-01 01:00:00", "--tag", tag, "--", str(path)],
            env=restic_env(project, repository), check=True, capture_output=True, timeout=30,
        )
    protected = {item["id"] for item in list_snapshots(project, repository, None)} - {
        item["id"] for item in list_snapshots(project, repository)
    }

    current_archive = create_archive(project)
    result = run_offsite(project)
    assert result.returncode == 0, result.stderr

    # 14 daily = current + 13 historical days.
    # 8 weekly = current + three recent weeks + four older weeks.
    # 12 monthly = current + May, April, March + eight earlier months.
    # Representatives overlap: compare the union, not the sum of the limits.
    expected_history = set(daily[:13] + [daily[14]] + weekly[:4] + [weekly[5]] + monthly[:8])
    expected = {history_paths[stamp].name for stamp in expected_history}
    expected.add(current_archive.name)
    snapshots = list_snapshots(project, repository)
    actual = [Path(item["paths"][0]).name for item in snapshots]
    assert len(actual) == len(expected)
    assert set(actual) == expected
    assert current_archive.exists()
    assert all(path.exists() for path in history_paths.values())
    assert protected <= {item["id"] for item in list_snapshots(project, repository, None)}
    assert legacy.exists() and pending.exists()


@pytest.mark.skipif(REAL_RESTIC is None, reason="restic is not installed")
def test_staged_hard_link_allows_local_retention_during_remote_upload(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    archive = create_archive(project)
    wrapper = project["bin_dir"] / "restic"
    wrapper.write_text(
        """#!/usr/bin/env bash
set -eu
if [[ "${1:-}" == "backup" ]]; then
  staged="$BACKUP_DIR/.offsite-staging/$EXPECTED_ARCHIVE_NAME"
  [[ -f "$staged" && ! -L "$staged" ]]
  [[ "$(stat -c '%i' -- "$staged")" == "$(stat -c '%i' -- "$BACKUP_DIR/$EXPECTED_ARCHIVE_NAME")" ]]
  flock -n "$BACKUP_DIR/.backup.lock" -c true
  rm -- "$BACKUP_DIR/$EXPECTED_ARCHIVE_NAME"
fi
if [[ "${1:-}" == "forget" ]]; then
  flock -n "$BACKUP_DIR/.backup.lock" -c true
fi
exec "$REAL_RESTIC" "$@"
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    result = run_offsite(
        project,
        REAL_RESTIC=REAL_RESTIC,
        EXPECTED_ARCHIVE_NAME=archive.name,
    )
    assert result.returncode == 0, result.stderr
    assert "Offsite backup created:" in result.stdout
    assert not archive.exists()  # Simulated local retention after the inode was pinned.
    assert not (project["backup_dir"] / ".offsite-staging" / archive.name).exists()


@pytest.mark.skipif(REAL_RESTIC is None, reason="restic is not installed")
def test_wrong_repository_password_fails_without_removing_local_archive(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    archive = create_archive(project)
    password_file = project["config_dir"] / "restic-password"
    password_file.write_text("wrong-password\n", encoding="utf-8")
    password_file.chmod(0o600)

    result = run_offsite(project)
    assert result.returncode != 0
    assert "repository password" in result.stderr
    assert "wrong-password" not in result.stdout + result.stderr
    assert archive.exists()


@pytest.mark.skipif(REAL_RESTIC is None, reason="restic is not installed")
def test_network_failure_does_not_run_retention_or_remove_local_archive(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    archive = create_archive(project)
    calls = project["root"] / "restic-calls"
    wrapper = project["bin_dir"] / "restic"
    wrapper.write_text(
        """#!/usr/bin/env bash
set -eu
printf '%s\n' "$*" >> "$RESTIC_CALLS"
if [[ "${1:-}" == "backup" ]]; then
  echo "synthetic-network-failure" >&2
  exit 1
fi
exec "$REAL_RESTIC" "$@"
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    result = run_offsite(
        project,
        REAL_RESTIC=REAL_RESTIC,
        RESTIC_CALLS=str(calls),
    )
    assert result.returncode != 0
    assert "synthetic-network-failure" not in result.stdout + result.stderr
    recorded = calls.read_text(encoding="utf-8")
    assert "backup" in recorded
    assert "forget" not in recorded
    assert "prune" not in recorded
    assert archive.exists()


def test_invalid_or_missing_local_archive_is_rejected(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)

    missing = run_offsite(project)
    assert missing.returncode != 0
    assert "No completed" in missing.stderr

    empty = create_archive(project, content=b"")
    empty_result = run_offsite(project)
    assert empty_result.returncode != 0
    assert empty.exists()

    empty.unlink()
    invalid = create_archive(project)
    invalid.chmod(0o644)
    invalid_result = run_offsite(project)
    assert invalid_result.returncode != 0
    assert invalid.exists()

    invalid.chmod(0o600)
    restore_failure = run_offsite(project, DOCKER_MODE="restore_fail")
    assert restore_failure.returncode != 0
    assert invalid.exists()
    assert list_snapshots(project, repository) == []


@pytest.mark.parametrize(
    ("stamp_seconds_ago", "write_delay", "name", "error"),
    [
        (27 * 3600, 5, None, "older than 26 hours"),
        (-600, 5, None, "future timestamp"),
        (600, -1, None, "mtime does not agree"),
        (600, 121, None, "mtime does not agree"),
        (600, 601, None, "mtime does not agree"),
        (600, 5, "topsbottg-20260230T030000Z-abcdefghij.dump", "invalid timestamp"),
    ],
)
def test_invalid_local_archive_timestamp_is_rejected(
    project, stamp_seconds_ago, write_delay, name, error,
):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    source_time = datetime.now(UTC) - timedelta(seconds=stamp_seconds_ago)
    archive = create_archive(project, name, source_time=source_time, write_delay=write_delay)

    result = run_offsite(project)
    assert result.returncode != 0
    assert error in result.stderr
    assert list_snapshots(project, repository, None) == []
    assert archive.exists()


def test_recently_uploaded_archive_uses_source_time_and_utc(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    source_time = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=25)
    archive = create_archive(project, source_time=source_time, write_delay=23)

    result = run_offsite(project, TZ="America/New_York")
    assert result.returncode == 0, result.stderr
    (snapshot,) = list_snapshots(project, repository)
    assert datetime.fromisoformat(snapshot["time"]) == source_time
    result = run_offsite(project, "--check", TZ="America/New_York")
    assert result.returncode == 0, result.stderr
    assert 25 * 3600 <= int(result.stdout.split("age=")[1].strip().removesuffix("s")) < 26 * 3600
    assert archive.exists()


def test_legacy_and_invalid_snapshot_formats_are_untrusted(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    source_time = datetime.now(UTC) - timedelta(hours=27)
    archive = create_archive(project, source_time=source_time)
    staging = project["backup_dir"] / ".offsite-staging"
    staging.mkdir()
    old = staging / archive.name
    os.link(archive, old)
    unknown = staging / "unknown-format.dump"
    unknown.write_bytes(b"synthetic unknown path")

    for path, tag in ((old, "topsbottg-postgres"), (old, READY), (unknown, READY)):
        subprocess.run(
            [REAL_RESTIC, "backup", "--tag", tag, "--", str(path)],
            env=restic_env(project, repository), check=True, capture_output=True, timeout=30,
        )

    result = run_offsite(project, "--check")
    assert result.returncode != 0
    assert "missing or invalid verified snapshot" in result.stderr
    assert len(list_snapshots(project, repository, None)) == 3
    assert archive.exists()


@pytest.mark.parametrize("failure", ["exit 1", "printf 'synthetic wrong content'"])
def test_failed_readback_stays_pending_and_retries_without_duplicate(project, failure):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    archive = create_archive(project)
    wrapper = project["bin_dir"] / "restic"
    wrapper.write_text(
        f'''#!/usr/bin/env bash
set -eu
if [[ "$1" == "dump" ]]; then
  {failure}
  exit 0
fi
exec "$REAL_RESTIC" "$@"
''',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    pending_id = None
    for _ in range(2):
        result = run_offsite(project, REAL_RESTIC=REAL_RESTIC)
        assert result.returncode != 0
        assert "could not be read back" in result.stderr
        assert run_offsite(project, "--check", REAL_RESTIC=REAL_RESTIC).returncode != 0
        (snapshot,) = list_snapshots(project, repository, None)
        assert PENDING in snapshot["tags"]
        assert pending_id is None or snapshot["id"] == pending_id
        pending_id = snapshot["id"]

    wrapper.unlink()
    result = run_offsite(project)
    assert result.returncode == 0, result.stderr
    assert "Offsite backup verified pending:" in result.stdout
    (snapshot,) = list_snapshots(project, repository, None)
    assert snapshot["original"] == pending_id
    assert PENDING not in snapshot["tags"]
    assert run_offsite(project, "--check").returncode == 0
    assert archive.exists()


@pytest.mark.skipif(REAL_RESTIC is None, reason="restic is not installed")
def test_remote_freshness_check_rejects_snapshot_older_than_26_hours(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    snapshot_time = datetime.now(UTC) - timedelta(hours=27)
    archive = create_archive(project, source_time=snapshot_time)
    staging = project["backup_dir"] / ".offsite-staging"
    staging.mkdir()
    staged = staging / archive.name
    os.link(archive, staged)
    old_time = snapshot_time.strftime("%Y-%m-%d %H:%M:%S")
    old_mtime = snapshot_time.timestamp() + 1
    os.utime(archive, (old_mtime, old_mtime))
    subprocess.run(
        [
            REAL_RESTIC,
            "backup",
            "--time",
            old_time,
            "--tag",
            READY,
            "--",
            str(staged),
        ],
        env=restic_env(project, repository),
        check=True,
        capture_output=True,
        timeout=30,
    )

    result = run_offsite(project, "--check")
    assert result.returncode != 0
    assert "stale snapshot" in result.stderr
    assert archive.exists()


@pytest.mark.skipif(REAL_RESTIC is None, reason="restic is not installed")
def test_timeout_stops_remote_operation_without_removing_local_archive(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    archive = create_archive(project)
    wrapper = project["bin_dir"] / "restic"
    wrapper.write_text(
        """#!/usr/bin/env bash
set -eu
sleep 5
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    started = time.monotonic()
    result = run_offsite(project, OFFSITE_TIMEOUT_SECONDS="1")
    elapsed = time.monotonic() - started
    assert result.returncode != 0
    assert elapsed < 4
    assert archive.exists()
    assert not list(project["config_dir"].glob(".snapshots.*"))
    staging_dir = project["backup_dir"] / ".offsite-staging"
    assert not list(staging_dir.glob("topsbottg-*.dump"))


def test_sftp_nondefault_port_pinned_host_key_and_network_failure(project):
    sshd = shutil.which("sshd") or "/usr/sbin/sshd"
    if REAL_RESTIC is None or not Path(sshd).is_file() or not shutil.which("ssh-keygen"):
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail("The runner must provide restic and OpenSSH client/server")
        pytest.skip("restic and OpenSSH client/server are required")

    config_dir = project["config_dir"]
    server_dir = project["root"] / "sshd"
    server_dir.mkdir(mode=0o700)
    host_key = server_dir / "host_key"
    identity = config_dir / "id_ed25519"
    for key in (host_key, identity):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)

    authorized = server_dir / "authorized_keys"
    shutil.copyfile(identity.with_suffix(".pub"), authorized)
    authorized.chmod(0o600)
    user = subprocess.check_output(["id", "-un"], text=True).strip()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 22
    server_config = server_dir / "sshd_config"
    server_config.write_text(
        f'''ListenAddress 127.0.0.1
Port {port}
HostKey "{host_key}"
AuthorizedKeysFile "{authorized}"
PidFile "{server_dir / "sshd.pid"}"
AllowUsers {user}
# This disposable daemon reads authorized_keys from a private test directory under /tmp.
StrictModes no
PasswordAuthentication no
KbdInteractiveAuthentication no
Subsystem sftp internal-sftp
''',
        encoding="utf-8",
    )
    client_config = config_dir / "ssh_config"
    known_hosts = config_dir / "known_hosts"
    host_public_key = " ".join(host_key.with_suffix(".pub").read_text().split()[:2])
    wrong_public_key = " ".join(identity.with_suffix(".pub").read_text().split()[:2])
    client_config.write_text(
        f'''Host topsbottg-offsite
    HostName 127.0.0.1
    Port {port}
    User {user}
    IdentityFile "{identity}"
    UserKnownHostsFile "{known_hosts}"
    GlobalKnownHostsFile /dev/null
    BatchMode yes
    StrictHostKeyChecking yes
    IdentitiesOnly yes
''',
        encoding="utf-8",
    )
    pinned_key = f"[127.0.0.1]:{port} {host_public_key}\n"
    known_hosts.write_text(pinned_key, encoding="utf-8")
    client_config.chmod(0o600)
    known_hosts.chmod(0o600)

    uri = f"sftp:topsbottg-offsite:{project['root'] / 'remote repository'}"
    write_config(project, uri)
    restic = [REAL_RESTIC, "-o", f'"sftp.args=-F ""{client_config}"""']
    server_log = server_dir / "sshd.log"
    with server_log.open("wb") as log, subprocess.Popen(
        [sshd, "-D", "-e", "-f", server_config], stderr=log,
    ) as server:
        try:
            deadline = time.monotonic() + 5
            while server.poll() is None and time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                pytest.fail(server_log.read_text())

            initialized = subprocess.run(
                [*restic, "init"], env=restic_env(project, uri),
                capture_output=True, timeout=30, text=True,
            )
            assert initialized.returncode == 0, initialized.stderr + server_log.read_text()
            archive = create_archive(project)
            result = run_offsite(project, TOPSBOT_OFFSITE_TESTING="0")
            assert result.returncode == 0, result.stderr + server_log.read_text()
            assert run_offsite(project, "--check", TOPSBOT_OFFSITE_TESTING="0").returncode == 0

            known_hosts.write_text(f"[127.0.0.1]:{port} {wrong_public_key}\n", encoding="utf-8")
            mismatch = subprocess.run(
                ["ssh", "-F", client_config, "-s", "topsbottg-offsite", "sftp"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
            )
            assert mismatch.returncode != 0
            assert "REMOTE HOST IDENTIFICATION HAS CHANGED" in mismatch.stderr
            rejected = run_offsite(project, "--check", TOPSBOT_OFFSITE_TESTING="0")
            assert rejected.returncode != 0
            assert "unavailable" in rejected.stderr
            known_hosts.write_text(pinned_key, encoding="utf-8")
        finally:
            server.terminate()
            server.wait(timeout=10)

    disconnected = run_offsite(project, TOPSBOT_OFFSITE_TESTING="0")
    assert disconnected.returncode != 0
    assert "Unable to access the offsite repository" in disconnected.stderr
    assert archive.exists()
