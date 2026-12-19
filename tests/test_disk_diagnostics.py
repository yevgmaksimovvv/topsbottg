import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check-disk.py"
PROJECT = "synthetic-project"
ACTIVE = "a" * 40
RESERVE = "b" * 40
ACTIVE_CID = "a" * 64
EDGE_CID = "e" * 64


@pytest.fixture
def stand(tmp_path, monkeypatch):
    namespace = runpy.run_path(str(SCRIPT))["main"].__globals__
    root = tmp_path / "checkout"
    backup = root / "backups"
    releases = tmp_path / "releases"
    assets = root / ".deploy/bluegreen/assets"
    data = tmp_path / "docker-data"
    names = namespace["VOLUMES"]
    paths = [backup, releases / ACTIVE, releases / RESERVE, assets, data]
    paths.extend(data / name for name in names)
    payloads = [path / f"synthetic-private-{i}" for i, path in enumerate(paths)]
    for payload in payloads:
        payload.parent.mkdir(parents=True, exist_ok=True)
        payload.write_bytes(b"synthetic\n")
    (root / ".deploy/bluegreen.enabled").write_text("enabled\n")
    (root / ".deployed-sha").write_text(ACTIVE)
    (root / ".previous-deployed-sha").write_text(RESERVE)

    def mount(volume):
        return {"Name": f"{PROJECT}_{volume}", "Type": "volume", "Destination": names[volume]}

    working_dir = str(root)
    config = str(releases / ACTIVE / "docker-compose.yml")
    containers = [
        [EDGE_CID, "running", "edge", "False", working_dir, config, [mount("certbot_www")]],
        [ACTIVE_CID, "running", "web-blue", "False", working_dir, config, [mount("chat_staging")]],
        ["b" * 64, "exited", "web-green", "False", working_dir, str(releases / RESERVE / "docker-compose.yml"),
         [mount("chat_staging")]],
        ["c" * 64, "running", "postgres", "False", working_dir, config, [mount("postgres_data")]],
    ]
    reply = {
        ("system", "df", "--format"): "Images\t120 MB\nContainers\t5MB\nBuild Cache\t0B\nLocal Volumes\t1000 MB",
        ("system", "df", "--verbose"): "\n".join(map(json.dumps, [
            ["image", "80 MB"],
            ["image", "80MB"],
            ["volume", "synthetic-private-docker-volume", "4.2 MB"],
            *[["volume", f"{PROJECT}_{name}", "2.5 MB"] for name in names],
        ])),
        ("ps", "-aq", "--no-trunc"): "\n".join(container[0] for container in containers),
        ("inspect", "--type", "container"): "\n".join(map(json.dumps, containers)),
        ("exec", EDGE_CID, "wget"): f"web-blue {ACTIVE}",
        ("info", "--format", "{{.DockerRootDir}}"): str(data),
    }
    run = namespace["run"]

    def fake_run(*args, **kwargs):
        if args[0] != "docker":
            assert args[:2] == ("du", "-skx")
            return run(*args, **kwargs)
        key = args[1:4]
        if key == ("system", "df", "--verbose"):
            assert args[4] == "--format"
            # Docker expands this escape before Go parses the quoted string.
            if r'"\n"' in args[5]:
                raise subprocess.CalledProcessError(1, args, stderr="unterminated quoted string")
        if key == ("exec", EDGE_CID, "wget"):
            assert args[4:] == ("-qO-", "http://127.0.0.1:8089/")
        response = reply[key]
        if isinstance(response, Exception):
            raise response
        return response

    fs = SimpleNamespace(f_blocks=100 * 1024, f_frsize=1024**2, f_bavail=30 * 1024)
    current_time = [10]
    monkeypatch.setitem(namespace, "run", fake_run)
    monkeypatch.setattr(namespace["os"], "statvfs", lambda _: fs)
    monkeypatch.setitem(namespace, "time", SimpleNamespace(time=lambda: current_time[0]))
    monkeypatch.chdir(root)
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    return SimpleNamespace(
        main=namespace["main"], backup=backup, releases=releases, root=root,
        paths=paths, payloads=payloads, fs=fs, reply=reply, current_time=current_time,
    )


def cli(stand, monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), PROJECT, "--release-root", str(stand.releases), *args])
    code = stand.main()
    streams = capsys.readouterr()
    assert streams.err == ""
    assert "synthetic-private" not in streams.out
    assert str(stand.root) not in streams.out
    assert PROJECT not in streams.out
    return code, json.loads(streams.out)


def test_normal_snapshot_preserves_data_and_release_trees(stand, monkeypatch, capsys):
    before = {path: (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()) for path in stand.payloads}
    code, report = cli(stand, monkeypatch, capsys)
    assert {path: (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()) for path in stand.payloads} == before
    assert code == 0
    assert report["status"] == "ok"
    assert report["signals"] == []
    assert report["deployment"]["active_slot"] == "web-blue"
    assert report["deployment"]["reserve_slot"] == "web-green"
    assert report["deployment"]["web-green"] == "stopped"
    assert report["deployment"]["referenced_release_worktrees"] == [ACTIVE, RESERVE]
    assert report["attached_volumes"] == {
        "certbot_etc": False, "certbot_www": True, "chat_staging": True, "postgres_data": True,
    }
    assert report["categories"]["chat_staging"]["bytes"] == 2_500_000
    assert len(report["filesystems"]) == 1


def test_free_space_boundary(stand, monkeypatch, capsys):
    stand.fs.f_bavail = 5 * 1024
    code, report = cli(stand, monkeypatch, capsys, "--min-free-percent", "5")
    assert code == 1
    assert [signal["reason"] for signal in report["signals"]] == [
        "available_bytes_threshold", "available_percent_threshold",
    ]


def test_reports_growth_in_only_the_changed_category(stand, monkeypatch, capsys):
    _, first = cli(stand, monkeypatch, capsys)
    baseline = stand.root / "prior.json"
    baseline.write_text(json.dumps(first))
    (stand.backup / "synthetic-private-growth").write_bytes(b"abc!" * (1024**2))
    stand.current_time[0] += 60
    code, report = cli(stand, monkeypatch, capsys, "--baseline", str(baseline), "--min-growth-mib", "1")
    assert code == 1
    assert report["baseline_elapsed_seconds"] == 60
    assert report["signals"] == [
        {"level": "warning", "reason": "category_growth_threshold", "category": "backups"},
    ]


def test_unavailable_does_not_expose_details(stand, monkeypatch, capsys):
    stand.reply["system", "df", "--format"] = subprocess.CalledProcessError(
        1, ("docker", "system", "df"), stderr="synthetic-private-error",
    )
    stand.reply["system", "df", "--verbose"] = '["volume","synthetic-project_chat_staging","N/A"]'
    stand.reply["exec", EDGE_CID, "wget"] = "web-blue invalid-route"
    code, report = cli(stand, monkeypatch, capsys)
    assert code == 2
    assert report["deployment"]["active_slot"] is None
    assert report["deployment"]["referenced_release_worktrees"] == [ACTIVE, RESERVE]
    assert report["categories"]["chat_staging"]["bytes"] is None
    assert report["categories"]["docker_images"]["bytes"] is None
    assert report["categories"]["backups"]["bytes"] > 0
    assert "active_slot_unavailable" in {signal["reason"] for signal in report["signals"]}


def test_image_shared_layers_are_separate_from_disk_usage(stand, monkeypatch, capsys):
    _, report = cli(stand, monkeypatch, capsys)
    assert report["categories"]["docker_images"]["bytes"] == 120_000_000
    assert report["docker_image_sharing"] == {
        "images_reporting_shared_layers": 2,
        "largest_per_image_shared_bytes": 80_000_000,
        "images_with_unknown_shared_size": 0,
    }


def test_invalid_baseline_is_reported_without_affecting_current_metrics(stand, monkeypatch, capsys):
    baseline = stand.root / "prior.json"
    baseline.write_text('{"version": 1, "timestamp": NaN, "categories": {}}')
    code, report = cli(stand, monkeypatch, capsys, "--baseline", str(baseline))
    assert code == 2
    assert report["baseline_elapsed_seconds"] is None
    assert report["categories"]["backups"]["bytes"] > 0
    assert report["signals"] == [{"level": "unknown", "reason": "baseline_unavailable"}]


def test_invalid_release_marker_and_unfinished_marker_keep_metrics(stand, monkeypatch, capsys):
    (stand.root / ".deployed-sha").write_text("synthetic-private-invalid-revision")
    (stand.root / ".deploy-in-progress").symlink_to("synthetic-private-missing-transition")
    code, report = cli(stand, monkeypatch, capsys)
    assert code == 2
    assert report["deployment"]["current_release"] is None
    assert report["deployment"]["deployment_in_progress"]
    assert report["deployment"]["active_slot"] == "web-blue"
    assert report["categories"]["chat_staging"]["bytes"] == 2_500_000
    assert report["signals"] == [
        {"level": "unknown", "reason": "release_marker_invalid", "marker": "current_release"},
        {"level": "unknown", "reason": "deployment_in_progress"},
    ]


def test_symlink_to_valid_previous_revision_is_invalid(stand, monkeypatch, capsys):
    marker = stand.root / ".previous-deployed-sha"
    marker.unlink()
    marker.symlink_to(".deployed-sha")
    code, report = cli(stand, monkeypatch, capsys)
    assert code == 2
    assert report["deployment"]["previous_release"] is None
    assert report["signals"] == [
        {"level": "unknown", "reason": "release_marker_invalid", "marker": "previous_release"},
    ]


def test_first_release_can_lack_previous_revision(stand, monkeypatch, capsys):
    (stand.root / ".previous-deployed-sha").unlink()
    code, report = cli(stand, monkeypatch, capsys)
    assert code == 0
    assert report["deployment"]["previous_release"] is None
    assert report["signals"] == []
