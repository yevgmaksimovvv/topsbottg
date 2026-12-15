from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backup-offsite.sh"
REAL_RESTIC = shutil.which("restic")
pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux offsite backup harness")


@pytest.fixture
def project(tmp_path: Path):
    root = tmp_path / "project"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(SCRIPT, scripts / "backup-offsite.sh")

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


def create_archive(project, name="topsbottg-20261212T030000Z-abcdefghij.dump", content=None):
    if content is None:
        content = b"TOPSBOT_SYNTHETIC_DUMP\n" + b"SYNTHETIC_ONLY_PAYLOAD\n"
    path = project["backup_dir"] / name
    path.write_bytes(content)
    path.chmod(0o600)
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


def list_snapshots(project, repository: Path):
    result = subprocess.run(
        [REAL_RESTIC, "snapshots", "--json", "--tag", "topsbottg-postgres"],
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


def test_changed_archive_with_same_path_and_size_is_uploaded(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    first_content = b"TOPSBOT_SYNTHETIC_DUMP\n" + b"A" * 128
    second_content = b"TOPSBOT_SYNTHETIC_DUMP\n" + b"B" * 128
    assert len(first_content) == len(second_content)
    archive = create_archive(project, content=first_content)

    first = run_offsite(project)
    assert first.returncode == 0, first.stderr
    old_stat = archive.stat()
    archive.write_bytes(second_content)
    archive.chmod(0o600)
    os.utime(archive, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))

    second = run_offsite(project)
    assert second.returncode == 0, second.stderr
    snapshots = list_snapshots(project, repository)
    assert len(snapshots) == 2  # Restic keeps both the oldest and newest snapshot.
    latest = max(snapshots, key=lambda item: item["time"])
    restored = subprocess.run(
        [REAL_RESTIC, "dump", latest["id"], str(project["backup_dir"] / ".offsite-staging" / archive.name)],
        env=restic_env(project, repository),
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert hashlib.sha256(restored.stdout).digest() == hashlib.sha256(second_content).digest()
    assert archive.exists()


def test_retention_groups_different_archive_paths_and_keeps_local_files(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)

    history_dir = project["root"] / "historical archives"
    history_dir.mkdir()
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
    for snapshot_time in history:
        history_archive = history_dir / snapshot_time.strftime("historical-%Y%m%dT%H%M%SZ.dump")
        history_paths[snapshot_time] = history_archive
        history_archive.write_bytes(
            b"TOPSBOT_SYNTHETIC_DUMP\n" + history_archive.name.encode()
        )
        history_archive.chmod(0o600)
        old_mtime = snapshot_time.timestamp() - 1
        os.utime(history_archive, (old_mtime, old_mtime))
        subprocess.run(
            [
                REAL_RESTIC,
                "backup",
                "--time",
                snapshot_time.strftime("%Y-%m-%d %H:%M:%S"),
                "--group-by",
                "host,tags",
                "--tag",
                "topsbottg-postgres",
                "--force",
                "--",
                str(history_archive),
            ],
            env=restic_env(project, repository),
            check=True,
            capture_output=True,
            timeout=30,
        )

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


def test_stale_local_archive_is_rejected(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    archive = create_archive(project)
    old = time.time() - 27 * 3600
    os.utime(archive, (old, old))

    result = run_offsite(project)
    assert result.returncode != 0
    assert "older than 26 hours" in result.stderr
    assert archive.exists()


@pytest.mark.skipif(REAL_RESTIC is None, reason="restic is not installed")
def test_remote_freshness_check_rejects_snapshot_older_than_26_hours(project):
    repository = project["root"] / "restic repository"
    init_repository(project, repository)
    archive = create_archive(project)
    snapshot_time = datetime.now(UTC) - timedelta(hours=27)
    old_time = snapshot_time.strftime("%Y-%m-%d %H:%M:%S")
    old_mtime = snapshot_time.timestamp() - 1
    os.utime(archive, (old_mtime, old_mtime))
    subprocess.run(
        [
            REAL_RESTIC,
            "backup",
            "--time",
            old_time,
            "--tag",
            "topsbottg-postgres",
            "--",
            str(archive),
        ],
        env=restic_env(project, repository),
        check=True,
        capture_output=True,
        timeout=30,
    )

    result = run_offsite(project, "--check")
    assert result.returncode != 0
    assert "stale or future snapshot" in result.stderr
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


def test_sftp_command_enforces_private_identity_and_host_verification(project):
    archive = create_archive(project)
    config_dir = project["config_dir"]
    write_config(project, "sftp://backup-user@backup.example.invalid//srv/restic/topsbottg")
    identity = config_dir / "id_ed25519"
    identity.write_text("synthetic-private-key\n", encoding="utf-8")
    identity.chmod(0o600)
    known_hosts = config_dir / "known_hosts"
    known_hosts.write_text("backup.example.invalid ssh-ed25519 AAAATESTKEY\n", encoding="utf-8")
    known_hosts.chmod(0o600)

    calls = project["root"] / "sftp-restic-calls"
    wrapper = project["bin_dir"] / "restic"
    wrapper.write_text(
        """#!/usr/bin/env bash
set -eu
printf '%s\n' "$*" >> "$RESTIC_CALLS"
exit 1
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    result = run_offsite(project, RESTIC_CALLS=str(calls))
    assert result.returncode != 0
    command = calls.read_text(encoding="utf-8")
    assert "sftp.command=ssh" in command
    assert "-i" in command and "id_ed25519" in command
    assert "UserKnownHostsFile=" in command and "known_hosts" in command
    assert "BatchMode=yes" in command
    assert "StrictHostKeyChecking=yes" in command
    assert "GlobalKnownHostsFile=/dev/null" in command
    assert "ServerAliveInterval=60" in command
    assert "ServerAliveCountMax=5" in command
    assert "backup-user@backup.example.invalid" in command
    assert "-s sftp" in command
    assert archive.exists()
