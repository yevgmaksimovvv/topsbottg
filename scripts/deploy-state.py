"""Read-only deployment checks and conservative release worktree retention."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
REVISION_LABEL = "org.opencontainers.image.revision"
CONFIG_FILES_LABEL = f"{PROJECT_LABEL}.config_files"
WORKING_DIR_LABEL = f"{PROJECT_LABEL}.working_dir"
CONFIG_HASH_LABEL = "com.docker.compose.config-hash"


def run(*args, timeout=30):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=timeout)


def project_containers(project):
    ids = run("docker", "ps", "-aq", "--no-trunc", "--filter", f"label={PROJECT_LABEL}={project}").split()
    if not ids:
        return []
    containers = json.loads(run("docker", "inspect", "--type", "container", *ids))
    if {container["Id"].encode() for container in containers} != set(ids):
        raise ValueError
    if any(container["Config"]["Labels"][PROJECT_LABEL] != project for container in containers):
        raise ValueError
    return containers


def service_containers(containers, service):
    return [
        container for container in containers
        if container["Config"]["Labels"].get(SERVICE_LABEL) == service
        and container["Config"]["Labels"].get("com.docker.compose.oneoff", "false").lower() != "true"
    ]


def path_reference(value):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError
    return path


def config_files(container):
    labels = container["Config"]["Labels"]
    return [path_reference(path) for path in labels[CONFIG_FILES_LABEL].split(",")]


def mount_sources(container):
    for mount in container["Mounts"]:
        if mount["Type"] == "tmpfs" and not mount.get("Source"):
            continue
        yield path_reference(mount["Source"])


def report(containers, marker, checkout):
    matches = True
    for service in ("app", "nginx"):
        found = service_containers(containers, service)
        revision = state = health = "unknown"
        if len(found) == 1:
            value = found[0]["Config"]["Labels"].get(REVISION_LABEL, "")
            if SHA.fullmatch(value):
                revision = value
            state = found[0]["State"]["Status"]
            if state not in {"created", "running", "paused", "restarting", "removing", "exited", "dead"}:
                state = "unknown"
            value = (found[0]["State"].get("Health") or {}).get("Status", "none")
            if value in {"healthy", "unhealthy", "starting", "none"}:
                health = value
        matches &= len(found) == 1 and revision == marker and state == "running"
        print(f"[deploy] runtime {service} count={len(found)} revision={revision} status={state} health={health}")
    if not matches or (marker and marker != checkout):
        print("[deploy] Runtime and recorded release could not be matched; checking the current main release.")


def verify(containers, model_path, release, revision, services):
    model = json.loads(Path(model_path).read_text())
    for service in services:
        (container,) = service_containers(containers, service)
        labels = container["Config"]["Labels"]
        if (
            labels[REVISION_LABEL] != revision
            or path_reference(labels[WORKING_DIR_LABEL]) != release
            or release / "docker-compose.yml" not in config_files(container)
            or not container["State"]["Running"]
        ):
            raise ValueError
        health = container["State"].get("Health")
        if (service == "app" or health is not None) and (health or {}).get("Status") != "healthy":
            raise ValueError
        expected = {
            v["target"]: (Path(v["source"]), not v.get("read_only", False))
            for v in model["services"][service].get("volumes", []) if v["type"] == "bind"
        }
        actual = {
            m["Destination"]: (path_reference(m["Source"]), m["RW"])
            for m in container["Mounts"] if m["Type"] == "bind"
        }
        if actual != expected:
            raise ValueError


def postgres_resources(model, service):
    resources = {
        "volumes": [volume.get("source") for volume in service.get("volumes", []) if volume["type"] == "volume"],
        "networks": service.get("networks") or [],
        "configs": [config["source"] for config in service.get("configs", [])],
        "secrets": [secret["source"] for secret in service.get("secrets", [])],
    }
    return {
        "resources": {
            kind: {name: model[kind][name] for name in names if name is not None}
            for kind, names in resources.items()
        },
        # Compose's service hash intentionally omits these fields.
        "service": {name: service.get(name) for name in ("build", "pull_policy", "scale", "depends_on", "profiles")},
        "replicas": (service.get("deploy") or {}).get("replicas"),
    }


def postgres(containers, current_path, candidate_path, hash_path):
    current = json.loads(Path(current_path).read_text())
    candidate = json.loads(Path(candidate_path).read_text())
    (container,) = service_containers(containers, "postgres")
    name, expected = Path(hash_path).read_text().split()
    if (
        name != "postgres"
        or not re.fullmatch(r"[a-f0-9]{64}", expected)
        or container["Config"]["Labels"][CONFIG_HASH_LABEL] != expected
        or postgres_resources(current, current["services"]["postgres"])
        != postgres_resources(candidate, candidate["services"]["postgres"])
    ):
        raise ValueError


def worktrees():
    entries = {}
    for entry in run("git", "worktree", "list", "--porcelain", "-z").split(b"\0\0"):
        attributes = dict(os.fsdecode(field).partition(" ")[::2] for field in entry.split(b"\0") if field)
        if attributes:
            entries[Path(attributes["worktree"])] = attributes
    return entries


def clean_detached(path, attributes):
    return (
        attributes is not None
        and not path.is_symlink()
        and path.is_dir()
        and attributes.get("HEAD") == path.name
        and "detached" in attributes
        and "locked" not in attributes
        and "prunable" not in attributes
        and run("git", "-C", str(path), "rev-parse", "--show-toplevel").rstrip(b"\n") == os.fsencode(path)
        and not run("git", "-C", str(path), "status", "--porcelain", "--untracked-files=all", "--ignored=matching")
    )


def overlaps(left, right):
    return left == right or left in right.parents or right in left.parents


def cleanup(project, root, active, previous):
    if not SHA.fullmatch(active) or (previous and not SHA.fullmatch(previous)):
        raise ValueError
    for path, attributes in worktrees().items():
        if path.parent != root or not SHA.fullmatch(path.name) or path.name in {active, previous}:
            continue
        if not clean_detached(path, attributes):
            print(f"[deploy] WARNING: skipping ineligible worktree {path.name}.")
            continue
        # Include stopped containers, one-offs and other services. An ambiguous reference blocks deletion.
        containers = project_containers(project)
        for service in ("app", "nginx"):
            (active_container,) = service_containers(containers, service)
            if (
                active_container["Config"]["Labels"].get(REVISION_LABEL) != active
                or not active_container["State"]["Running"]
            ):
                raise ValueError
        for container in containers:
            labels = container["Config"]["Labels"]
            refs = [path_reference(labels[WORKING_DIR_LABEL]), *config_files(container), *mount_sources(container)]
            if any(overlaps(path, ref) or overlaps(path, ref.resolve()) for ref in refs):
                break
        else:
            run("git", "worktree", "remove", "--", str(path))
            print(f"[deploy] Removed unused release worktree {path.name}.")


def main():
    mode, *args = sys.argv[1:]
    if mode == "worktree":
        path = Path(args[0])
        if not clean_detached(path, worktrees().get(path)):
            raise ValueError
    else:
        project, *args = args
        if mode == "cleanup":
            root, active, previous = args
            cleanup(project, Path(root), active, previous)
        else:
            containers = project_containers(project)
            if mode == "verify":
                model, release, revision, *services = args
                verify(containers, model, Path(release), revision, services)
            elif mode == "report":
                report(containers, *args)
            elif mode == "postgres":
                postgres(containers, *args)
            else:
                raise ValueError


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        # Docker/Compose and Git errors may contain configuration values or file contents.
        sys.exit(1)
