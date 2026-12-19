"""Read-only local TOPSBOT runtime snapshot. Print only validated values and fixed reasons."""

import argparse
import json
import re
import subprocess
from http.client import HTTPConnection, HTTPException
from pathlib import Path

SLOTS = ("web-blue", "web-green")
BACKGROUND = ("polling", "worker")
SERVICES = ("app", "nginx", "edge", *SLOTS, *BACKGROUND)
SHA = re.compile(r"[0-9a-f]{40}")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
REVISION = "org.opencontainers.image.revision"
SOURCE_ERRORS = (OSError, ValueError, subprocess.SubprocessError, HTTPException)
STATE_FORMAT = (
    '{{json (index .Config.Labels "' + REVISION + '")}} '
    '{{.State.Status}} {{with index .State "Health"}}{{.Status}}{{else}}none{{end}} '
    '{{json (index .NetworkSettings.Ports "80/tcp")}}'
)
LOCAL_BACKGROUND_PROBE = """
from http.client import HTTPConnection
c = HTTPConnection("127.0.0.1", 8000, timeout=3)
c.request("GET", "/_internal/background-health")
r = c.getresponse()
if r.status != 200:
    raise SystemExit(1)
print(r.read(1024).decode("utf-8"))
"""


def docker(*args):
    return subprocess.check_output(
        ("docker", *args), timeout=8, text=True, stderr=subprocess.DEVNULL,
    ).strip()


def inventory(project):
    raw = docker(
        "ps", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}",
        "--filter", "label=com.docker.compose.oneoff=False",
        "--format", '{{.ID}} {{.Label "com.docker.compose.service"}}',
    )
    containers = {service: [] for service in SERVICES}
    for line in raw.splitlines():
        cid, service = line.split()
        if not CONTAINER_ID.fullmatch(cid):
            raise ValueError("invalid container ID")
        if service in containers:
            containers[service].append(cid)
    return containers


def result(status, reason, **fields):
    return {"status": status, "reason": reason, **fields}


def inspect(ids):
    if not ids:
        return None, result("failed", "container_missing")
    if len(ids) != 1:
        return None, result("failed", "duplicate_containers")
    try:
        version, state, health, ports = docker("inspect", "--format", STATE_FORMAT, ids[0]).split(maxsplit=3)
        version = json.loads(version) or ""
        version = version if SHA.fullmatch(version) else None
        ports = json.loads(ports)
    except SOURCE_ERRORS:
        return None, result("unknown", "inspect_unavailable")
    if state != "running":
        return None, result("failed", "container_not_running", revision=version)
    return (version, health, ports), None


def local_route(edge):
    slot, version = docker("exec", edge, "wget", "-qO-", "http://127.0.0.1:8089/").split()
    if slot not in SLOTS or not SHA.fullmatch(version):
        raise ValueError("invalid route")
    return slot, version


def verified_route(root):
    slot, version, web = (root / ".deploy/bluegreen/verified-route").read_text().split()
    if slot not in SLOTS or not all(SHA.fullmatch(sha) for sha in (version, web)):
        raise ValueError("invalid verified route")
    return slot, version, web


def gateway(containers, root, split):
    ids = containers["edge" if split else "nginx"]
    state, error = inspect(ids)
    if error:
        return error, None, None, False
    version, _, ports = state
    bound = ports == [{"HostIp": "127.0.0.1", "HostPort": "18080"}]
    if split:
        try:
            slot, version = local_route(ids[0])
        except SOURCE_ERRORS:
            return result("unknown", "route_unavailable"), None, None, bound
    else:
        slot = "app"
    fields = {"slot": slot, "revision": version}
    if not bound:
        return result("failed", "unexpected_listener", **fields), slot, None, bound
    try:
        if split:
            expected_slot, expected_version, expected_web = verified_route(root)
        else:
            expected_slot, expected_version = slot, (root / ".deployed-sha").read_text().strip()
            if not SHA.fullmatch(expected_version):
                raise ValueError("invalid deployment marker")
            expected_web = expected_version
    except SOURCE_ERRORS:
        return result("unknown", "revision_reference_unavailable", **fields), slot, None, bound
    if (slot, version) != (expected_slot, expected_version):
        return result("failed", "route_revision_mismatch", **fields), slot, None, bound
    return result("ok", "verified", **fields), slot, expected_web, bound


def web_health(containers, slot, expected):
    if slot is None:
        return result("unknown", "active_slot_unavailable")
    state, error = inspect(containers[slot])
    if error:
        return error
    version, health, _ = state
    fields = {"revision": version}
    if version is None:
        return result("unknown", "revision_unavailable", **fields)
    if expected is not None and version != expected:
        return result("failed", "web_revision_mismatch", **fields)
    # The combined public health includes background checks. Report them via
    # their own probe, so an unavailable worker cannot be attributed to web.
    if health == "starting":
        return result("starting", "healthcheck_starting", **fields)
    if slot == "app":
        return result("ok", "container_running", **fields)
    if health == "healthy":
        return result("ok", "verified", **fields)
    if health == "unhealthy":
        return result("failed", "web_unready", **fields)
    return result("unknown", "web_health_unavailable", **fields)


def background_health(ids, names):
    state, error = inspect(ids)
    if error:
        return dict.fromkeys(names, error)
    version, health, _ = state
    fields = {"revision": version}
    try:
        checks = json.loads(docker("exec", ids[0], "python", "-c", LOCAL_BACKGROUND_PROBE))
        if not isinstance(checks, dict) or set(checks) != set(names):
            raise ValueError("unexpected roles")
    except SOURCE_ERRORS:
        status = result("starting", "healthcheck_starting", **fields) if health == "starting" else (
            result("unknown", "heartbeat_source_unavailable", **fields)
        )
        return dict.fromkeys(names, status)

    def signal(reason):
        if reason == "ok":
            if version is None:
                return result("unknown", "revision_unavailable", **fields)
            return result("ok", "heartbeat_fresh", **fields)
        if reason == "heartbeat_missing" and health == "starting":
            return result("starting", reason, **fields)
        if reason in ("heartbeat_missing", "heartbeat_stale", "task_stopped", "stopping"):
            return result("failed", reason, **fields)
        return result("unknown", "heartbeat_source_unavailable", **fields)

    return {name: signal(checks[name]) for name in names}


def http_health(bound, *, starting):
    if not bound:
        return result("unknown", "listener_unverified")
    connection = HTTPConnection("127.0.0.1", 18080, timeout=5)
    try:
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        if response.status == 200 and json.loads(response.read(1024))["status"] == "ok":
            return result("ok", "ready")
        if response.status == 503 and starting:
            return result("starting", "http_starting")
        return result("failed", "http_unready")
    except (OSError, HTTPException):
        return result("failed", "http_unreachable")
    except (ValueError, KeyError, TypeError):
        return result("unknown", "http_response_invalid")
    finally:
        connection.close()


def diagnose(project, root):
    checks = {name: result("unknown", "inventory_unavailable") for name in (
        "topology", "route", "http", "web", *BACKGROUND,
    )}
    report = {"mode": "unknown", "checks": checks}
    try:
        containers = inventory(project)
    except SOURCE_ERRORS:
        return report
    marker = root / ".deploy/bluegreen.enabled"
    marker_present = marker.exists() or marker.is_symlink()
    split_services = ("edge", *SLOTS, *BACKGROUND)
    split = marker_present or any(containers[name] for name in split_services)
    report["mode"] = "bluegreen" if split else "combined"

    checks["topology"] = result("ok", "consistent")
    try:
        marker_valid = marker.is_file() and not marker.is_symlink() and marker.read_text().strip() == "enabled"
        if split and not marker_valid:
            checks["topology"] = result("failed", "invalid_mode_marker")
        if split and (containers["app"] or containers["nginx"]):
            checks["topology"] = result("failed", "combined_and_split_running")
        if any(len(ids) > 1 for ids in containers.values()):
            checks["topology"] = result("failed", "duplicate_containers")
        if (root / ".deploy-in-progress").exists() and checks["topology"]["status"] == "ok":
            checks["topology"] = result("unknown", "deployment_in_progress")
    except SOURCE_ERRORS:
        checks["topology"] = result("unknown", "mode_marker_unavailable")

    checks["route"], slot, expected_web, bound = gateway(containers, root, split)
    checks["web"] = web_health(containers, slot, expected_web)
    if split:
        for name in BACKGROUND:
            checks.update(background_health(containers[name], (name,)))
    else:
        checks.update(background_health(containers["app"], BACKGROUND))
    checks["http"] = http_health(bound, starting=checks["web"]["status"] == "starting")
    try:
        if containers != inventory(project) or (
            split and slot and local_route(containers["edge"][0]) != (slot, checks["route"]["revision"])
        ):
            checks["topology"] = result("unknown", "runtime_changed_during_check")
    except SOURCE_ERRORS:
        checks["topology"] = result("unknown", "runtime_changed_during_check")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", help="Compose project name. Run from the deployment checkout.")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
        parser.error("invalid Compose project name")
    report = diagnose(args.project, Path.cwd())
    statuses = {check["status"] for check in report["checks"].values()}
    code = 1 if "failed" in statuses else 2 if statuses != {"ok"} else 0
    report["status"] = {0: "ok", 1: "failed", 2: "unknown"}[code]
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
