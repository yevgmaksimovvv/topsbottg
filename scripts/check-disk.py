"""Report local TOPSBOT disk usage without changing deployment state."""

import argparse
import json
import os
import re
import subprocess
import time
from contextlib import suppress
from decimal import Decimal
from pathlib import Path
from stat import S_ISREG

MIB = 1024**2
SHA = re.compile(r"[0-9a-f]{40}")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
SLOTS = ("web-blue", "web-green")
VOLUMES = {
    "postgres_data": "/var/lib/postgresql/data",
    "chat_staging": "/var/lib/topsbottg/chat-staging",
    "certbot_www": "/var/www/certbot",
    "certbot_etc": "/etc/letsencrypt",
}
DOCKER_CATEGORIES = {
    "Images": "docker_images",
    "Containers": "docker_writable_layers",
    "Build Cache": "docker_build_cache",
}
PROJECT = "com.docker.compose.project"
INSPECT_FORMAT = (
    '[{{json .Id}},{{json .State.Status}},'
    '{{json (index .Config.Labels "com.docker.compose.service")}},'
    '{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '{{json (index .Config.Labels "com.docker.compose.project.working_dir")}},'
    '{{json (index .Config.Labels "com.docker.compose.project.config_files")}},'
    '{{json .Mounts}}]'
)
# Docker expands backslash escapes before parsing the template. Use println
# to delimit records while keeping the projection free of Docker labels.
DETAIL_FORMAT = (
    '{{range .Images}}["image",{{json .SharedSize}}]{{println}}{{end}}'
    '{{range .Volumes}}["volume",{{json .Name}},{{json .Size}}]{{println}}{{end}}'
)
UNAVAILABLE = (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError)


def run(*args, timeout=30):
    return subprocess.check_output(
        args, timeout=timeout, text=True, errors="replace", stderr=subprocess.DEVNULL,
        env={**os.environ, "LC_ALL": "C"},
    ).strip()


def disk_bytes(size):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([kKMGTPEZY]?)B", size)
    if not match:
        return None
    number, unit = match.groups()
    power = " KMGTPEZY".index(unit.upper() or " ")
    return int(Decimal(number) * 1000**power)


def docker_usage():
    amounts = dict.fromkeys(DOCKER_CATEGORIES.values())
    try:
        raw = run("docker", "system", "df", "--format", "{{.Type}}\t{{.Size}}", timeout=60)
        for line in raw.splitlines():
            kind, size = line.split("\t")
            if kind in DOCKER_CATEGORIES:
                amounts[DOCKER_CATEGORIES[kind]] = disk_bytes(size)
    except UNAVAILABLE:
        return dict.fromkeys(amounts)
    return amounts


def docker_details():
    shared_sizes = []
    volume_sizes = {}
    try:
        raw = run("docker", "system", "df", "--verbose", "--format", DETAIL_FORMAT, timeout=60)
        for line in raw.splitlines():
            kind, *values = json.loads(line)
            if kind == "image":
                [size] = values
                shared_sizes.append(disk_bytes(size))
            elif kind == "volume":
                name, size = values
                volume_sizes[name] = disk_bytes(size)
            else:
                raise ValueError
    except UNAVAILABLE:
        return None, {}
    known_sizes = [size for size in shared_sizes if size is not None]
    shared = {
        "images_reporting_shared_layers": sum(size > 0 for size in known_sizes),
        "largest_per_image_shared_bytes": max(known_sizes, default=None),
        "images_with_unknown_shared_size": shared_sizes.count(None),
    }
    return shared, volume_sizes


def project_inventory(project):
    raw = run("docker", "ps", "-aq", "--no-trunc", "--filter", f"label={PROJECT}={project}")
    ids = raw.splitlines()
    if any(not CONTAINER_ID.fullmatch(cid) for cid in ids):
        raise ValueError
    if not ids:
        return []
    raw = run("docker", "inspect", "--type", "container", "--format", INSPECT_FORMAT, *ids)
    containers = [json.loads(line) for line in raw.splitlines()]
    if len(containers) != len(ids) or {container[0] for container in containers if container} != set(ids):
        raise ValueError
    return containers


def release_marker(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unavailable"
    if not S_ISREG(mode):
        return None, "invalid"
    try:
        with path.open("rb") as marker:
            revision = marker.read(4096).rstrip(b"\n").decode("ascii")
            if marker.read(1):
                return None, "invalid"
    except OSError:
        return None, "unavailable"
    except UnicodeError:
        return None, "invalid"
    return (revision, "ok") if SHA.fullmatch(revision) else (None, "invalid")


def deployment_pending(root):
    try:
        (root / ".deploy-in-progress").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


def deployment_inventory(containers, root, release_root):
    slots = {name: [] for name in ("app", "edge", *SLOTS)}
    refs = set()
    checkout_referenced = release_root_referenced = False
    volumes = {name: set() for name in VOLUMES}
    other_volumes = set()
    for cid, status, service, oneoff, working_dir, config_files, mounts in containers:
        if service in slots and str(oneoff).lower() != "true":
            slots[service].append((cid, status))
        paths = [working_dir, *(config_files or "").split(",")]
        for mount in mounts:
            if mount["Type"] == "volume":
                other_volumes.add(mount["Name"])
                for volume, target in VOLUMES.items():
                    if mount["Destination"] == target:
                        volumes[volume].add(mount["Name"])
            elif mount["Type"] == "bind":
                paths.append(mount["Source"])
        for value in filter(None, paths):
            path = Path(value)
            if not path.is_absolute():
                raise ValueError
            for candidate in (path, path.resolve()):
                if candidate == root or root in candidate.parents:
                    checkout_referenced = True
                if candidate == release_root or candidate in release_root.parents:
                    release_root_referenced = True
                if release_root in candidate.parents:
                    revision = candidate.relative_to(release_root).parts[0]
                    if SHA.fullmatch(revision):
                        refs.add(revision)

    state = {
        "checkout_referenced": checkout_referenced,
        "release_root_referenced": release_root_referenced,
        "deployment_in_progress": deployment_pending(root),
        "release_marker_status": {},
        "referenced_release_worktrees": sorted(refs),
        "other_attached_volume_count": len(other_volumes.difference(*volumes.values())),
    }
    for key, marker in (("current_release", ".deployed-sha"), ("previous_release", ".previous-deployed-sha")):
        state[key], state["release_marker_status"][key] = release_marker(root / marker)

    for name in SLOTS:
        matches = slots[name]
        state[name] = (
            "missing" if not matches else "ambiguous" if len(matches) != 1
            else "running" if matches[0][1] == "running" else "stopped"
        )
    state["active_slot"] = state["reserve_slot"] = None
    split = (root / ".deploy/bluegreen.enabled").exists() or any(slots[name] for name in ("edge", *SLOTS))
    if not split:
        if len(slots["app"]) == 1 and slots["app"][0][1] == "running":
            state["active_slot"] = "app"
    elif len(slots["edge"]) == 1 and slots["edge"][0][1] == "running":
        with suppress(*UNAVAILABLE):
            edge = slots["edge"][0][0]
            slot, revision = run("docker", "exec", edge, "wget", "-qO-", "http://127.0.0.1:8089/", timeout=8).split()
            if slot in SLOTS and SHA.fullmatch(revision) and state[slot] == "running":
                state["active_slot"] = slot
                state["reserve_slot"] = next(name for name in SLOTS if name != slot)
                state["serving_assets_revision"] = revision
    return state, volumes


def tree_bytes(path):
    try:
        if not path.is_dir():
            return None
        return int(run("du", "-skx", str(path), timeout=30).split("\t", 1)[0]) * 1024
    except UNAVAILABLE:
        return None


def filesystem_usage(paths):
    devices = {}
    unavailable = []
    for name, path in paths.items():
        try:
            device = path.stat().st_dev
            stat = os.statvfs(path)
            if stat.f_blocks <= 0 or stat.f_frsize <= 0:
                raise ValueError
        except UNAVAILABLE:
            unavailable.append(name)
            continue
        if device not in devices:
            devices[device] = {
                "scopes": [],
                "total_bytes": stat.f_blocks * stat.f_frsize,
                "available_bytes": stat.f_bavail * stat.f_frsize,
            }
        devices[device]["scopes"].append(name)
    return list(devices.values()), unavailable


def sample(project, root, backup, releases):
    assets = root / ".deploy/bluegreen/assets"
    paths = {"checkout": root, "backups": backup, "release_worktrees": releases, "miniapp_assets": assets}
    amounts = {name: tree_bytes(path) for name, path in paths.items() if name != "checkout"}
    amounts.update(docker_usage())
    shared, volume_sizes = docker_details()
    inventory = None
    volumes = {}
    with suppress(*UNAVAILABLE):
        inventory, volumes = deployment_inventory(project_inventory(project), root, releases)

    if inventory and inventory["active_slot"] == "app" and not assets.exists():
        amounts["miniapp_assets"] = 0
        paths.pop("miniapp_assets")
    attached = {name: bool(volumes[name]) if name in volumes else None for name in VOLUMES}
    for name in VOLUMES:
        names = volumes.get(name) or {f"{project}_{name}"}
        sizes = [volume_sizes.get(volume) for volume in names]
        amounts[name] = sum(sizes) if None not in sizes else None

    try:
        docker_root = Path(run("docker", "info", "--format", "{{.DockerRootDir}}"))
        if not docker_root.is_absolute():
            raise ValueError
        paths["docker_data"] = docker_root
    except UNAVAILABLE:
        paths["docker_data"] = None
    filesystems, unavailable = filesystem_usage({name: path for name, path in paths.items() if path is not None})
    if paths["docker_data"] is None:
        unavailable.append("docker_data")
    return amounts, shared, inventory, attached, filesystems, unavailable


def evaluate(current, baseline, min_free_bytes, min_free_percent, min_growth_bytes):
    amounts, shared, inventory, attached, filesystems, unavailable = current
    signals = []

    def signal(level, reason, **fields):
        signals.append({"level": level, "reason": reason, **fields})

    timestamp = int(time.time())
    elapsed = None
    previous = {}
    if baseline is not None:
        try:
            started = baseline["timestamp"]
            previous = baseline["categories"]
            if (baseline["version"] != 1 or type(started) is not int
                    or not 0 <= started < timestamp or not isinstance(previous, dict)):
                raise ValueError
            elapsed = timestamp - started
        except UNAVAILABLE:
            elapsed = None
            previous = {}
            signal("unknown", "baseline_unavailable")

    categories = {}
    for category, size in amounts.items():
        before = previous.get(category)
        before = before.get("bytes") if isinstance(before, dict) else None
        delta = size - before if size is not None and type(before) is int and before >= 0 else None
        categories[category] = {"bytes": size, "delta_bytes": delta}
        if size is None:
            signal("unknown", "category_unavailable", category=category)
        elif elapsed is not None and delta is None:
            signal("unknown", "category_baseline_unavailable", category=category)
        elif delta is not None and delta >= min_growth_bytes:
            signal("warning", "category_growth_threshold", category=category)

    for fs in filesystems:
        available = fs["available_bytes"]
        fs["available_percent"] = round(100 * available / fs["total_bytes"], 2)
        if available <= min_free_bytes:
            signal("warning", "available_bytes_threshold", scopes=fs["scopes"])
        if 100 * available <= min_free_percent * fs["total_bytes"]:
            signal("warning", "available_percent_threshold", scopes=fs["scopes"])

    for name in unavailable:
        signal("unknown", "filesystem_unavailable", scopes=[name])
    if not inventory or inventory["active_slot"] is None:
        signal("unknown", "active_slot_unavailable")
    if inventory:
        for marker, marker_status in inventory["release_marker_status"].items():
            if marker_status != "ok" and (marker != "previous_release" or marker_status != "missing"):
                signal("unknown", f"release_marker_{marker_status}", marker=marker)
        if inventory["deployment_in_progress"] is True:
            signal("unknown", "deployment_in_progress")
        elif inventory["deployment_in_progress"] is None:
            signal("unknown", "deployment_marker_unavailable")
    if shared is None or shared["images_with_unknown_shared_size"]:
        signal("unknown", "image_sharing_unavailable")

    levels = {item["level"] for item in signals}
    status = "warning" if "warning" in levels else "unknown" if levels else "ok"
    return {
        "version": 1,
        "timestamp": timestamp,
        "baseline_elapsed_seconds": elapsed,
        "categories": categories,
        "filesystems": filesystems,
        "docker_image_sharing": shared,
        "deployment": inventory,
        "attached_volumes": attached,
        "thresholds": {
            "min_free_bytes": min_free_bytes,
            "min_free_percent": min_free_percent,
            "min_growth_bytes": min_growth_bytes,
        },
        "signals": signals,
        "status": status,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", help="Compose project name. Run on the Docker host from the deployment checkout.")
    parser.add_argument("--backup-dir", default=os.environ.get("BACKUP_DIR") or "backups")
    parser.add_argument("--release-root", default=os.environ.get("DEPLOY_RELEASE_ROOT"))
    parser.add_argument("--baseline", type=Path, help="Prior JSON snapshot from the same host and paths.")
    parser.add_argument("--min-free-mib", type=int, default=5 * 1024)
    parser.add_argument("--min-free-percent", type=int, default=15)
    parser.add_argument("--min-growth-mib", type=int, default=1024)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
        parser.error("invalid Compose project name")
    if args.min_free_mib < 1 or args.min_growth_mib < 1 or not 1 <= args.min_free_percent <= 100:
        parser.error("thresholds must be positive and the percentage must be at most 100")
    baseline = None
    if args.baseline is not None:
        try:
            baseline = json.loads(args.baseline.read_text())
            if not isinstance(baseline, dict):
                baseline = {}
        except UNAVAILABLE:
            baseline = {}

    root = Path.cwd()
    try:
        backup = (root / args.backup_dir).resolve()
        release_root = root.parent / ".topsbottg-deploy/releases"
        releases = (root / (args.release_root or release_root)).resolve()
        assets = (root / ".deploy/bluegreen/assets").resolve()
    except (OSError, RuntimeError, ValueError):
        parser.error("backup or release path could not be resolved")
    trees = (backup, releases, assets)
    if any(left == right or left in right.parents or right in left.parents
           for i, left in enumerate(trees) for right in trees[i + 1:]):
        parser.error("backup, release and assets trees must not overlap")
    current = sample(args.project, root, backup, releases)
    report = evaluate(current, baseline, args.min_free_mib * MIB, args.min_free_percent, args.min_growth_mib * MIB)
    print(json.dumps(report, sort_keys=True))
    return {"ok": 0, "warning": 1, "unknown": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
