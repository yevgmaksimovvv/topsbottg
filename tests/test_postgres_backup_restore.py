from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlencode

import pytest

from topsbottg.attachment_staging import staging_path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "backup.sh"
pytestmark = pytest.mark.postgres


@pytest.fixture
def backup_postgres(tmp_path: Path):
    if not os.environ.get("POSTGRES_TEST_URL"):
        pytest.skip("Set POSTGRES_TEST_URL to enable PostgreSQL integration tests")

    # A disposable Compose project, no ports, no production configuration or credentials.
    (tmp_path / "scripts").mkdir()
    shutil.copy2(SCRIPT, tmp_path / "scripts" / "backup.sh")
    shutil.copy2(SCRIPT.with_name("backup-archive.sh"), tmp_path / "scripts" / "backup-archive.sh")
    # The socket lets Alembic run from the Linux test runner without exposing a port.
    with tempfile.TemporaryDirectory(prefix="topsbot-pg-", dir="/tmp") as directory:
        socket = Path(directory) / "socket"
        socket.mkdir()
        socket.chmod(0o777)
        yield from isolated_postgres(tmp_path, socket)


def isolated_postgres(tmp_path: Path, socket: Path):
    (tmp_path / "docker-compose.yml").write_text(
        f"""services:
  postgres:
    image: postgres:16-alpine
    network_mode: none
    command: ["postgres", "-c", "unix_socket_directories=/var/run/postgresql,/qa-socket"]
    volumes:
      - "{socket}:/qa-socket"
    environment:
      POSTGRES_USER: backup_test
      POSTGRES_PASSWORD: synthetic-only
      POSTGRES_DB: source_db
    healthcheck:
      test:
        - CMD-SHELL
        - >-
          test "$$(head -n1 /var/lib/postgresql/data/postmaster.pid)" = 1 &&
          pg_isready -U backup_test -d source_db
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
            "-U", "backup_test", "-d", database, "-qAt", "-c", statement,
        ).decode().strip()

    def dump_and_restore():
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

    try:
        run("docker", "compose", "up", "-d", "--wait", "--wait-timeout", "60", timeout=180)
        assert sql("source_db", "SHOW server_version_num").startswith("16")
        yield sql, dump_and_restore, socket
    finally:
        run("docker", "compose", "down", "-v")


def test_backup_restore_postgres16(backup_postgres):
    sql, dump_and_restore, _ = backup_postgres
    sql(
        "source_db",
        "CREATE TABLE alembic_version(version_num text PRIMARY KEY); "
        "INSERT INTO alembic_version VALUES ('synthetic-revision'); "
        "CREATE TABLE recipients(id integer PRIMARY KEY); "
        "CREATE TABLE payouts(id integer PRIMARY KEY, recipient_id integer REFERENCES recipients(id)); "
        "INSERT INTO recipients VALUES (1), (2); INSERT INTO payouts VALUES (7, 1), (8, 2);",
    )
    dump_and_restore()
    for query, expected in [
        ("SELECT version_num FROM alembic_version", "synthetic-revision"),
        ("SELECT count(*) FROM recipients", "2"),
        ("SELECT count(*) FROM payouts", "2"),
        ("SELECT p.id, r.id FROM payouts p JOIN recipients r ON r.id=p.recipient_id ORDER BY p.id", "7|1\n8|2"),
    ]:
        assert sql("source_db", query) == sql("restored_db", query) == expected
    with pytest.raises(subprocess.CalledProcessError):
        sql("restored_db", "INSERT INTO payouts VALUES (99, 999)")


def test_restore_chat_staging_postgres16(tmp_path: Path, backup_postgres):
    sql, dump_and_restore, socket = backup_postgres
    shutil.copytree(ROOT / "migrations", tmp_path / "migrations")
    shutil.copy2(ROOT / "alembic.ini", tmp_path / "alembic.ini")
    socket_query = urlencode({"host": str(socket)})
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=tmp_path,
        env={
            "PATH": os.defpath,
            "DATABASE_URL": f"postgresql+asyncpg://backup_test@/source_db?{socket_query}",
            "PYTHON_DOTENV_DISABLED": "1",
        },
        check=True, timeout=60,
    )
    sql(
        "source_db",
        """
        INSERT INTO users (id, telegram_id, full_name) VALUES (1, 10001, 'Synthetic user');
        INSERT INTO conversations (id, user_id) VALUES (1, 1);
        INSERT INTO chat_messages (id, conversation_id, direction, kind, source)
        SELECT id, 1, 'outgoing', 'document', 'admin' FROM generate_series(1, 6) AS id;
        UPDATE chat_messages SET telegram_message_id = 501, telegram_chat_id = 10001 WHERE id = 6;
        INSERT INTO chat_attachments (chat_message_id, staging_key, kind, size, available, telegram_file_id)
        SELECT id, CASE WHEN id < 6 THEN repeat(id::text, 48) END, 'document', 9,
               id = 6, CASE WHEN id = 6 THEN 'synthetic-file-id' END
        FROM chat_messages;
        INSERT INTO chat_message_outbox (
            message_id, conversation_id, admin_telegram_id, idempotency_key, payload_fingerprint,
            status, attempts, claimed_until, claim_token, retry_at, error_code, telegram_message_id
        ) VALUES
            (1, 1, 10002, 'present',   repeat('a', 64), 'queued',  0, NULL, NULL, NULL, NULL, NULL),
            (2, 1, 10002, 'lost',      repeat('b', 64), 'queued',  0, NULL, NULL, NULL, NULL, NULL),
            (3, 1, 10002, 'expired',   repeat('c', 64), 'sending', 1,
                now() - interval '1 minute', 'synthetic-expired-claim', NULL, NULL, NULL),
            (4, 1, 10002, 'active',    repeat('d', 64), 'sending', 1,
                now() + interval '1 day', 'synthetic-active-claim', NULL, NULL, NULL),
            (5, 1, 10002, 'unknown',   repeat('e', 64), 'queued',  1, NULL, NULL,
                now() + interval '1 day', 'timeout', NULL),
            (6, 1, 10002, 'confirmed', repeat('f', 64), 'sent',    1, NULL, NULL, NULL, NULL, 501);
        """,
    )
    source_files = tmp_path / "source-staging"
    restored_files = tmp_path / "restored-staging"
    source_files.mkdir()
    restored_files.mkdir()
    for message_id in range(1, 6):
        staging_path(source_files, str(message_id) * 48).write_bytes(b"synthetic")

    dump_and_restore()
    assert not list(restored_files.iterdir())
    # Restore a separate staging copy with one file deliberately lost.
    for file in source_files.iterdir():
        if file.name != "2" * 48:
            shutil.copyfile(file, restored_files / file.name)

    revision_query = "SELECT version_num FROM alembic_version"
    revision = sql("source_db", revision_query)
    assert sql("restored_db", revision_query) == revision
    snapshots = [
        f"SELECT row_to_json(t) FROM {table} AS t ORDER BY {key}"
        for table, key in (
            ("users", "id"),
            ("conversations", "id"),
            ("chat_messages", "id"),
            ("chat_attachments", "chat_message_id"),
            ("chat_message_outbox", "id"),
        )
    ]
    baseline = [sql("source_db", query) for query in snapshots]
    inventory_query = """
        BEGIN READ ONLY;
        SELECT o.idempotency_key, o.status, o.attempts,
               CASE WHEN o.claimed_until <= now() THEN 'expired'
                    WHEN o.claimed_until > now() THEN 'active' ELSE '-' END,
               COALESCE(o.error_code, '-'), a.staging_key,
               (o.telegram_message_id > 0 AND o.telegram_message_id = m.telegram_message_id
                AND m.telegram_chat_id IS NOT NULL AND a.available
                AND a.telegram_file_id IS NOT NULL) IS TRUE
        FROM chat_message_outbox AS o
        JOIN chat_messages AS m ON m.id = o.message_id
        JOIN chat_attachments AS a ON a.chat_message_id = m.id
        ORDER BY m.id;
        COMMIT;
    """
    expected = [
        ("present", "queued", "0", "-", "-", True, "f"),
        ("lost", "queued", "0", "-", "-", False, "f"),
        ("expired", "sending", "1", "expired", "-", True, "f"),
        ("active", "sending", "1", "active", "-", True, "f"),
        ("unknown", "queued", "1", "-", "timeout", True, "f"),
        ("confirmed", "sent", "1", "-", "-", False, "t"),
    ]
    # A repeat inventory must finish with the same evidence and no state changes.
    for _ in range(2):
        actual = []
        for line in sql("restored_db", inventory_query).splitlines():
            case, status, attempts, lease, error, key, confirmed = line.split("|")
            file = staging_path(restored_files, key) if key else None
            present = file is not None and file.is_file() and not file.is_symlink()
            if present:
                assert file.read_bytes() == b"synthetic"
            actual.append((case, status, attempts, lease, error, present, confirmed))
        assert actual == expected
        assert [sql("restored_db", query) for query in snapshots] == baseline
    print(
        f"PG {sql('restored_db', 'SHOW server_version')}, Alembic {revision}: "
        "present, missing, expired lease, active lease, unknown delivery, confirmed delivery; "
        "two matching inventories, unchanged rows, 0 sends"
    )
