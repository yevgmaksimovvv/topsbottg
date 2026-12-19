import json
import runpy
import socket
import sys
import threading
import time
from http.client import HTTPConnection
from pathlib import Path
from subprocess import CompletedProcess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "monitor-runtime.py"
MONITOR = runpy.run_path(str(SCRIPT))


def healthy():
    return dict.fromkeys(MONITOR["CHECKS"], MONITOR["measure"]("ok"))


def test_snapshot_contains_only_allowlisted_statuses_and_ages(monkeypatch, capsys):
    def probe(*args, **kwargs):
        if args[0] == sys.executable:
            return CompletedProcess(args, 1, json.dumps({"checks": {
                "worker": {"status": "failed", "reason": "PRIVATE_ID", "revision": "PRIVATE_ID"},
                "polling": {"status": ["PRIVATE_TEXT"]},
                "PRIVATE_ID": {"status": "ok"},
            }}))
        if args[0].endswith("backup.sh"):
            return CompletedProcess(args, 1, "Backup status: stale or invalid timestamp; age=93601s\n")
        return CompletedProcess(args, 0, json.dumps({
            "chat_delivery": 599, "payout_delivery": 600,
            "admin_invitations": None, "payout_notifications": "PRIVATE_ACCOUNT",
            "PRIVATE_DB_URL": "PRIVATE_TOKEN",
        }))

    main = MONITOR["main"]
    monkeypatch.setitem(main.__globals__, "probe", probe)
    monkeypatch.setitem(main.__globals__, "publish", lambda *_: pytest.fail("sender must be disabled by default"))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "sample", "synthetic"])
    assert main() == 0
    captured = capsys.readouterr()
    assert not captured.err and "PRIVATE" not in captured.out
    snapshot = json.loads(captured.out)
    assert MONITOR["valid_snapshot"](snapshot)
    assert snapshot["worker"] == {"status": "failed", "age_seconds": None}
    assert snapshot["polling"] == {"status": "unknown", "age_seconds": None}
    assert snapshot["backup"] == {"status": "failed", "age_seconds": 93601}
    assert snapshot["chat_delivery"] == {"status": "ok", "age_seconds": 599}
    assert snapshot["payout_delivery"] == {"status": "failed", "age_seconds": 600}
    assert snapshot["admin_invitations"] == {"status": "ok", "age_seconds": None}
    assert snapshot["payout_notifications"] == {"status": "unknown", "age_seconds": None}


@pytest.mark.parametrize(("exit_code", "output", "status", "age"), [
    (0, "Backup status: ok; age=93600s", "ok", 93600),
    (1, "Backup status: stale or invalid timestamp; age=93601s", "failed", 93601),
    (1, "Backup status: stale or invalid timestamp; age=-1s", "unknown", None),
    (1, "Backup status: invalid; age=400s", "unknown", None),
    (1, "Backup status: missing", "failed", None),
    (1, "Backup status: unavailable", "unknown", None),
    (1, "PRIVATE_VALUE", "unknown", None),
])
def test_backup_source(exit_code, output, status, age):
    probe = CompletedProcess([], exit_code, output)
    assert MONITOR["backup_check"](probe) == {"status": status, "age_seconds": age}


def test_missing_signal_boundary_and_repeated_incidents():
    events = []
    now = 0

    def emit(check, event):
        events.append((check, event))

    observer = MONITOR["Observer"](clock=lambda: now, emit=emit)
    now = 179.99
    observer.expire()
    assert events == []
    now = 180
    observer.expire()
    observer.expire()
    observer.receive(healthy())
    observer.receive(healthy())
    now = 360
    observer.expire()
    observer.receive(healthy())
    assert events == [("heartbeat", "missing"), ("heartbeat", "recovered")] * 2


def test_source_unknown_never_clears_a_fault_or_duplicates_recovery():
    events = []
    observer = MONITOR["Observer"](emit=lambda *event: events.append(event))
    for status in ("starting", "failed", "failed", "starting", "unknown", "unknown",
                   "failed", "ok", "ok", "unknown", "ok", "failed", "ok"):
        snapshot = healthy()
        snapshot["worker"] = MONITOR["measure"](status)
        observer.receive(snapshot)
    assert events == [
        ("worker", "failed"), ("worker", "source_unavailable"), ("worker", "recovered"),
        ("worker", "source_unavailable"), ("worker", "recovered"), ("worker", "failed"), ("worker", "recovered"),
    ]


def test_listener_receives_faults_and_notices_missing_without_a_request():
    events = []
    missing = threading.Event()
    now = 0

    def emit(check, event):
        events.append((check, event))
        if event == "missing":
            missing.set()

    observer = MONITOR["Observer"](clock=lambda: now, emit=emit)
    with MONITOR["TestReceiver"](0, observer) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        receiver = MONITOR["receiver_url"](f"http://127.0.0.1:{server.server_port}")
        try:
            snapshot = healthy()
            snapshot["worker"] = MONITOR["measure"]("failed")
            snapshot["backup"] = MONITOR["measure"]("failed", 93601)
            snapshot["payout_delivery"] = MONITOR["measure"]("failed", 600)
            assert MONITOR["publish"](receiver, snapshot)
            assert MONITOR["publish"](receiver, snapshot)
            assert events == [("worker", "failed"), ("payout_delivery", "failed"), ("backup", "failed")]
            now = 179
            assert not MONITOR["publish"](receiver, dict(snapshot, token="PRIVATE_TOKEN"))
            with_socket = HTTPConnection("127.0.0.1", server.server_port, timeout=1)
            try:
                with_socket.request("POST", "/heartbeat", body=b"{}", headers={"Content-Length": "9999"})
                assert with_socket.getresponse().status == 400
            finally:
                with_socket.close()
            now = 180
            assert missing.wait(timeout=2)
            assert MONITOR["publish"](receiver, healthy())
            assert MONITOR["publish"](receiver, healthy())
            assert events[-5:] == [
                ("heartbeat", "missing"), ("heartbeat", "recovered"),
                ("worker", "recovered"), ("payout_delivery", "recovered"), ("backup", "recovered"),
            ]
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert not thread.is_alive()


def test_unavailable_receiver_is_bounded_and_only_changes_monitor_exit(monkeypatch, capsys):
    main = MONITOR["main"]
    monkeypatch.setitem(main.__globals__, "collect", lambda _: healthy())
    # Reserve a port without accepting connections.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        monkeypatch.setattr(sys, "argv", [str(SCRIPT), "sample", "synthetic", "--receiver", url])
        start = time.monotonic()
        assert main() == 1
        assert time.monotonic() - start < 6
    capture = capsys.readouterr()
    assert json.loads(capture.out) == healthy()
    assert capture.err == "heartbeat receiver unavailable\n"


@pytest.mark.parametrize("url", [
    "http://example.test:1234", "http://localhost:1234", "http://127.0.0.1",
    "https://example.test/PRIVATE_TOKEN", "https://PRIVATE_TOKEN@example.test",
    "https://example.test?token=PRIVATE_TOKEN", "https://example.test:0",
])
def test_unsuitable_receiver_urls_are_rejected(url):
    from argparse import ArgumentTypeError

    with pytest.raises(ArgumentTypeError, match="use an HTTPS origin or an explicit HTTP loopback port"):
        MONITOR["receiver_url"](url)
