"""Collect a read-only health snapshot or run the isolated heartbeat receiver."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
ROLES = ("topology", "route", "http", "web", "polling", "worker")
QUEUES = ("payout_delivery", "chat_delivery", "payout_notifications", "admin_invitations")
CHECKS = (*ROLES, *QUEUES, "backup")
STATUSES = ("ok", "starting", "failed", "unknown")
QUEUE_MAX_AGE = 600
HEARTBEAT_MAX_AGE = 180
MAX_JSON_BYTES = 4096
BACKUP_STATUS = re.compile(r"Backup status: (ok|stale or invalid timestamp); age=(\d+)s")

# Match the worker's claim predicates. Dates prior to a retry or lease expiry
# are not time spent ready; a payout starts when both its recipient and it are ready.
QUEUE_SQL = """
WITH oldest_ready (queue, ready_since) AS (
    SELECT 'payout_delivery', min(greatest(r.updated_at, p.updated_at))
      FROM payout_recipients r JOIN payouts p ON p.id = r.payout_id
     WHERE r.status = 'pending' AND p.status = 'sending' AND p.deleted_at IS NULL
    UNION ALL
    SELECT 'chat_delivery', min(greatest(updated_at,
                                    CASE WHEN status = 'queued' THEN retry_at ELSE claimed_until END))
      FROM chat_message_outbox
     WHERE (status = 'queued' AND (retry_at IS NULL OR retry_at <= now()))
        OR (status = 'sending' AND claimed_until <= now())
    UNION ALL
    SELECT 'payout_notifications', min(greatest(n.updated_at, n.next_attempt_at, n.claimed_until))
      FROM payout_ready_notifications n JOIN payouts p ON p.id = n.payout_id
     WHERE n.delivered_at IS NULL AND n.discarded_at IS NULL
       AND (n.next_attempt_at IS NULL OR n.next_attempt_at <= now())
       AND (n.claimed_until IS NULL OR n.claimed_until <= now())
    UNION ALL
    SELECT 'admin_invitations', min(updated_at)
      FROM admin_invitations
     WHERE status = 'pending' AND delivery_state = 'queued' AND expires_at > now()
)
SELECT json_object_agg(queue, floor(extract(epoch FROM now() - ready_since))::bigint)
  FROM oldest_ready;
"""


def probe(*command, timeout, sql=None, env=None):
    try:
        return subprocess.run(command, input=sql, capture_output=True, text=True,
                              errors="replace", timeout=timeout, check=False, cwd=ROOT.parent, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def measure(status="unknown", age=None):
    return {"status": status, "age_seconds": age}


def parse_json(raw):
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def runtime_checks(report):
    checks = report.get("checks")
    if not isinstance(checks, dict):
        checks = {}
    result = {}
    for name in ROLES:
        check = checks.get(name)
        status = check.get("status") if isinstance(check, dict) else None
        result[name] = measure(status if status in STATUSES else "unknown")
    return result


def queue_checks(ages):
    result = {}
    for name in QUEUES:
        age = ages.get(name)
        check = measure()
        if name in ages and age is None:
            check = measure("ok")
        elif type(age) is int and age >= 0:
            check = measure("failed" if age >= QUEUE_MAX_AGE else "ok", age)
        result[name] = check
    return result


def backup_check(report):
    if report is None:
        return measure()
    output = report.stdout.strip()
    match = BACKUP_STATUS.fullmatch(output) if len(output) < 100 else None
    if report.returncode == 0 and match and match[1] == "ok":
        return measure("ok", int(match[2]))
    if report.returncode == 1:
        if match and match[1] == "stale or invalid timestamp":
            return measure("failed", int(match[2]))
        if output == "Backup status: missing":
            return measure("failed")
    # An invalid archive and an unavailable pg_restore can have the same exit status.
    return measure()


def collect(project):
    runtime = probe(sys.executable, str(ROOT / "check-runtime.py"), project, timeout=40)
    backup = probe(str(ROOT / "backup.sh"), "--check", timeout=25,
                   env={**os.environ, "COMPOSE_PROJECT_NAME": project})
    queues = probe(
        "docker", "compose", "-p", project, "exec", "-T", "postgres", "sh", "-c",
        'exec env PGPASSWORD="$POSTGRES_PASSWORD" psql -X -qAt -v ON_ERROR_STOP=1'
        ' -U "$POSTGRES_USER" -d "$POSTGRES_DB"', timeout=10,
        sql=f"BEGIN READ ONLY;\nSET LOCAL statement_timeout = '4s';\n{QUEUE_SQL}ROLLBACK;\n",
    )
    report = parse_json(runtime.stdout) if runtime is not None and runtime.returncode in (0, 1, 2) else {}
    ages = parse_json(queues.stdout) if queues is not None and queues.returncode == 0 else {}
    return {**runtime_checks(report), **queue_checks(ages), "backup": backup_check(backup)}


def receiver_url(value):
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise argparse.ArgumentTypeError("invalid heartbeat receiver URL") from None
    local = url.scheme == "http" and url.hostname == "127.0.0.1" and port is not None
    if (
        not (local or url.scheme == "https") or not url.hostname or url.username is not None
        or url.path not in ("", "/") or any(char.isspace() or char in "?#" for char in value)
        or port == 0
    ):
        raise argparse.ArgumentTypeError("use an HTTPS origin or an explicit HTTP loopback port")
    return url


def publish(receiver, snapshot):
    connection_class = HTTPSConnection if receiver.scheme == "https" else HTTPConnection
    connection = connection_class(receiver.hostname, receiver.port, timeout=5)
    try:
        connection.request("POST", "/heartbeat", body=json.dumps(snapshot).encode("ascii"),
                           headers={"Content-Type": "application/json"})
        return 200 <= connection.getresponse().status < 300
    except (OSError, ValueError, HTTPException):
        return False
    finally:
        connection.close()


def valid_snapshot(snapshot):
    if set(snapshot) != set(CHECKS):
        return False
    for name, check in snapshot.items():
        if not isinstance(check, dict) or set(check) != {"status", "age_seconds"}:
            return False
        if check["status"] not in STATUSES:
            return False
        age = check["age_seconds"]
        if age is not None and (name in ROLES or type(age) is not int or age < 0):
            return False
    return True


def log_event(check, event):
    print(json.dumps({"check": check, "event": event}), flush=True)


class Observer:
    def __init__(self, *, clock=time.monotonic, emit=log_event):
        self.clock = clock
        self.emit = emit
        self.last_heartbeat = clock()
        self.missing = False
        self.failed = set()
        self.unavailable = set()

    def expire(self):
        if not self.missing and self.clock() - self.last_heartbeat >= HEARTBEAT_MAX_AGE:
            self.missing = True
            self.emit("heartbeat", "missing")

    def receive(self, snapshot):
        self.expire()
        self.last_heartbeat = self.clock()
        if self.missing:
            self.missing = False
            self.emit("heartbeat", "recovered")
        for check in CHECKS:
            status = snapshot[check]["status"]
            if status == "starting":
                continue
            if status == "unknown":
                if check not in self.unavailable:
                    self.unavailable.add(check)
                    self.emit(check, "source_unavailable")
                continue
            if status == "ok" and (check in self.failed or check in self.unavailable):
                self.failed.discard(check)
                self.emit(check, "recovered")
            if status == "failed" and check not in self.failed:
                self.failed.add(check)
                self.emit(check, "failed")
            self.unavailable.discard(check)


class ReceiverHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def log_message(self, fmt, *args):
        pass  # The test receiver logs fixed check names and events only.

    def do_POST(self):
        length = self.headers.get("Content-Length", "")
        if self.path != "/heartbeat":
            self.send_error(404)
            return
        if not re.fullmatch(r"[1-9][0-9]{0,3}", length) or int(length) > MAX_JSON_BYTES:
            self.send_error(400)
            return
        try:
            body = self.rfile.read(int(length))
        except TimeoutError:
            return
        snapshot = parse_json(body)
        if len(body) != int(length) or not valid_snapshot(snapshot):
            self.send_error(400)
            return
        self.server.observer.receive(snapshot)
        self.send_response(204)
        self.end_headers()


class TestReceiver(HTTPServer):
    def __init__(self, port, observer):
        self.observer = observer
        super().__init__(("127.0.0.1", port), ReceiverHandler)

    def service_actions(self):
        self.observer.expire()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sample = commands.add_parser("sample", help="Run from the deployment checkout; no push by default.")
    sample.add_argument("project", help="Name of the Compose project used by this checkout.")
    sample.add_argument("--receiver", type=receiver_url)
    listen = commands.add_parser("listen-test", help="Print test events on loopback only.")
    listen.add_argument("port", type=int)
    args = parser.parse_args()
    if args.command == "listen-test":
        if not 1 <= args.port <= 65535:
            listen.error("port must be between 1 and 65535")
        with TestReceiver(args.port, Observer()) as server:
            server.serve_forever()
        return 0
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
        sample.error("invalid Compose project name")
    snapshot = collect(args.project)
    print(json.dumps(snapshot, sort_keys=True))
    if args.receiver is not None and not publish(args.receiver, snapshot):
        print("heartbeat receiver unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
