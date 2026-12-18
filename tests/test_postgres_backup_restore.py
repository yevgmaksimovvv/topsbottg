from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backup.sh"


@pytest.mark.postgres
def test_backup_restore_postgres16(tmp_path: Path):
    if not os.environ.get("POSTGRES_TEST_URL"):
        pytest.skip("Set POSTGRES_TEST_URL to enable PostgreSQL integration tests")

    # A disposable Compose project, no ports, no production configuration or credentials.
    (tmp_path / "scripts").mkdir()
    shutil.copy2(SCRIPT, tmp_path / "scripts" / "backup.sh")
    shutil.copy2(SCRIPT.with_name("backup-archive.sh"), tmp_path / "scripts" / "backup-archive.sh")
    (tmp_path / "docker-compose.yml").write_text(
        """services:
  postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: backup_test
      POSTGRES_PASSWORD: synthetic-only
      POSTGRES_DB: source_db
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U backup_test -d source_db"]
      interval: 1s
      timeout: 3s
      retries: 30
""",
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSE_")}
    env.update(
        COMPOSE_PROJECT_NAME=f"topsbot-backup-test-{uuid.uuid4().hex}",
        BACKUP_DIR=str(tmp_path / "backups"),
    )

    def run(*command, input_data=None, timeout=90):
        return subprocess.run(
            command, cwd=tmp_path, env=env, input=input_data,
            capture_output=True, check=True, timeout=timeout,
        ).stdout

    def sql(database, statement):
        return run(
            "docker", "compose", "exec", "-T", "postgres", "psql", "-X", "-v", "ON_ERROR_STOP=1",
            "-U", "backup_test", "-d", database, "-At", "-c", statement,
        ).decode().strip()

    try:
        run("docker", "compose", "up", "-d", "--wait", "--wait-timeout", "60", timeout=180)
        assert sql("source_db", "SHOW server_version_num").startswith("16")
        sql(
            "source_db",
            "CREATE TABLE alembic_version(version_num text PRIMARY KEY); "
            "INSERT INTO alembic_version VALUES ('synthetic-revision'); "
            "CREATE TABLE recipients(id integer PRIMARY KEY); "
            "CREATE TABLE payouts(id integer PRIMARY KEY, recipient_id integer REFERENCES recipients(id)); "
            "INSERT INTO recipients VALUES (1), (2); INSERT INTO payouts VALUES (7, 1), (8, 2);",
        )
        output = run("bash", str(tmp_path / "scripts" / "backup.sh")).decode().strip()
        assert output.startswith("Backup completed: ")
        archive = Path(output.removeprefix("Backup completed: "))
        assert archive.read_bytes().startswith(b"PGDMP")
        run("bash", str(tmp_path / "scripts" / "backup.sh"), "--check")
        sql("source_db", "CREATE DATABASE restored_db")
        run(
            "docker", "compose", "exec", "-T", "postgres", "pg_restore", "--exit-on-error",
            "--no-owner", "--no-acl", "-U", "backup_test", "-d", "restored_db",
            input_data=archive.read_bytes(),
        )
        for query, expected in [
            ("SELECT version_num FROM alembic_version", "synthetic-revision"),
            ("SELECT count(*) FROM recipients", "2"),
            ("SELECT count(*) FROM payouts", "2"),
            ("SELECT p.id, r.id FROM payouts p JOIN recipients r ON r.id=p.recipient_id ORDER BY p.id", "7|1\n8|2"),
        ]:
            assert sql("source_db", query) == sql("restored_db", query) == expected
        with pytest.raises(subprocess.CalledProcessError):
            sql("restored_db", "INSERT INTO payouts VALUES (99, 999)")
    finally:
        run("docker", "compose", "down", "-v", "--remove-orphans")
