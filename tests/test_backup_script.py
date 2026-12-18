from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backup.sh"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux backup harness")


@pytest.fixture
def project(tmp_path: Path):
    root = tmp_path / "project"
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, root / "scripts" / "backup.sh")
    shutil.copy2(SCRIPT.with_name("backup-archive.sh"), root / "scripts" / "backup-archive.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -eu
case "$*" in
  *pg_dump*)
    touch "$CALLS"
    case "${MODE:-ok}" in
      dump_fail) echo SECRET >&2; exit 3;;
      empty) exit 0;;
      corrupt) echo BAD;;
      slow) sleep 1; echo ARCHIVE;;
      *) echo ARCHIVE;;
    esac;;
  *pg_restore*)
    [[ "$*" == *--list* ]]
    [[ "${MODE:-ok}" != restore_fail ]]
    grep -qx ARCHIVE;;
  *) exit 99;;
esac
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "BACKUP_DIR": str(tmp_path / "backups with spaces"),
        "CALLS": str(tmp_path / "calls"),
    }
    return root, bin_dir, env


def run_backup(project, *args, **changes):
    root, _, env = project
    return subprocess.run(
        ["bash", str(root / "scripts" / "backup.sh"), *args],
        env=env | changes, capture_output=True, text=True, timeout=40,
    )


def archives(project):
    return Path(project[2]["BACKUP_DIR"])


def test_dump_and_read_only_freshness(project):
    assert run_backup(project, "--check").returncode != 0
    assert not archives(project).exists()
    result = run_backup(project)
    assert result.returncode == 0, result.stderr
    path = Path(result.stdout.strip().removeprefix("Backup completed: "))
    assert re.fullmatch(r"topsbottg-\d{8}T\d{6}Z-[A-Za-z0-9]{10}\.dump", path.name)
    assert path.read_text().strip() == "ARCHIVE"
    assert path.stat().st_mode & 0o777 == 0o600
    assert archives(project).stat().st_mode & 0o777 == 0o700
    before = sorted(archives(project).iterdir())
    assert "status: ok" in run_backup(project, "--check").stdout
    assert sorted(archives(project).iterdir()) == before
    assert run_backup(project).returncode == 0
    assert len(list(archives(project).glob("*.dump"))) == 2


@pytest.mark.parametrize("mode", ["empty", "corrupt", "dump_fail", "restore_fail"])
def test_failed_backup_preserves_previous_copy(project, mode):
    assert run_backup(project).returncode == 0
    before = sorted(archives(project).iterdir())
    result = run_backup(project, MODE=mode)
    assert result.returncode != 0
    assert "Backup completed:" not in result.stdout
    assert "SECRET" not in result.stderr + result.stdout
    assert sorted(archives(project).iterdir()) == before


def test_timeout_does_not_publish(project):
    _, bin_dir, _ = project
    real = shutil.which("timeout")
    assert real
    stub = bin_dir / "timeout"
    stub.write_text(
        f'#!/bin/bash\n[[ "$*" == *pg_dump* ]] && exit 124\nexec "{real}" "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    result = run_backup(project)
    assert result.returncode != 0
    assert not list(archives(project).glob("*.dump"))
    assert not list(archives(project).glob(".topsbottg-*"))
    assert "deadline" in result.stderr


def test_concurrent_backup_is_rejected(project):
    import fcntl

    directory = archives(project)
    directory.mkdir()
    with (directory / ".backup.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        result = run_backup(project)
    assert result.returncode != 0
    assert "lock" in result.stderr
    assert not Path(project[2]["CALLS"]).exists()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_removes_temporary_file(project, sig):
    root, _, env = project
    with subprocess.Popen(
        ["bash", str(root / "scripts" / "backup.sh")],
        env=env | {"MODE": "slow"}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        deadline = time.monotonic() + 5
        while not Path(env["CALLS"]).exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert Path(env["CALLS"]).exists()
        process.send_signal(sig)
        output, _ = process.communicate(timeout=10)
        assert process.returncode != 0
    assert b"Backup completed:" not in output
    assert not list(archives(project).glob("*.dump"))
    assert not list(archives(project).glob(".topsbottg-*"))


def test_retention_and_legacy_files(project):
    directory = archives(project)
    directory.mkdir()
    old = []
    now = time.time()
    for i in range(10):
        path = directory / f"topsbottg-20260101T000000Z-{i:010d}.dump"
        path.write_text("ARCHIVE\n")
        os.utime(path, (now - (40 + i) * 86400, now - (40 + i) * 86400))
        old.append(path)
    unrelated = [directory / "legacy.sql", directory / "other.dump", directory / ".topsbottg-temp"]
    for path in unrelated:
        path.touch()
        os.utime(path, (now - 90 * 86400, now - 90 * 86400))
    assert run_backup(project).returncode == 0
    assert all(path.exists() for path in old[:6] + unrelated)
    assert not any(path.exists() for path in old[6:])
    assert len(list(directory.glob("topsbottg-*.dump"))) == 7


@pytest.mark.parametrize("problem", ["stale", "future", "mode", "empty", "corrupt"])
def test_freshness_rejects_unusable_latest(project, problem):
    assert run_backup(project).returncode == 0
    path = next(archives(project).glob("*.dump"))
    if problem in {"stale", "future"}:
        stamp = time.time() + (3600 if problem == "future" else -27 * 3600)
        os.utime(path, (stamp, stamp))
    elif problem == "mode":
        path.chmod(0o644)
    else:
        path.write_text("" if problem == "empty" else "BAD")
    result = run_backup(project, "--check")
    assert result.returncode != 0
    assert "status: ok" not in result.stdout
    assert str(path) not in result.stdout + result.stderr
