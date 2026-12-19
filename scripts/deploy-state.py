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


SPLIT_SERVICES = ("web-blue", "web-green", "edge", "worker", "polling")


def running_split(containers):
    return [service for service in SPLIT_SERVICES
            if any(c["State"]["Running"] for c in service_containers(containers, service))]


def report(containers, marker, checkout):
    matches = True
    split = running_split(containers)
    for service in split or ("app", "nginx"):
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
    if split:
        edge = [container for container in service_containers(containers, "edge") if container["State"]["Running"]]
        route = "unknown"
        if len(edge) == 1 and re.fullmatch(r"[a-f0-9]{64}", edge[0]["Id"]):
            try:
                raw = run("docker", "exec", edge[0]["Id"], "wget", "-qO-", "http://127.0.0.1:8089/", timeout=8)
                match = re.fullmatch(rb"(web-blue|web-green) ([a-f0-9]{40})\s*", raw)
                if match:
                    route = f"{match[1].decode()} {match[2].decode()}"
            except (OSError, subprocess.SubprocessError):
                pass
        print(f"[deploy] runtime live-route={route}")
    elif not matches or (marker and marker != checkout):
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
    names = {
        "volumes": [volume.get("source") for volume in service.get("volumes", []) if volume["type"] == "volume"],
        "networks": service.get("networks") or [],
        "configs": [config["source"] for config in service.get("configs", [])],
        "secrets": [secret["source"] for secret in service.get("secrets", [])],
    }
    return {
        kind: {name: model[kind][name] for name in resources if name is not None}
        for kind, resources in names.items()
    }


def postgres_unhashed_options(service):
    # Compose's service hash intentionally omits these fields.
    return {
        **{name: service.get(name) for name in ("build", "pull_policy", "scale", "depends_on", "profiles")},
        "replicas": (service.get("deploy") or {}).get("replicas"),
    }


def verify_resource_metadata(kind, key, declared, actual, project):
    if actual["Name"] != declared["name"]:
        raise ValueError
    if declared.get("external", False):
        # For external resources, the Compose contract only specifies the resource's identity.
        if set(declared) - {"name", "external"}:
            raise ValueError
        return
    labels = actual.get("Labels") or {}
    if (
        labels.get(PROJECT_LABEL) != project
        or labels.get(f"com.docker.compose.{kind}") != key
        or {k: v for k, v in labels.items() if not k.startswith("com.docker.compose.")}
        != (declared.get("labels") or {})
        or (actual.get("Options") or {}) != (declared.get("driver_opts") or {})
    ):
        raise ValueError


def verify_postgres_volumes(container, service, volumes, project):
    expected_mounts = {
        v["target"]: (volumes[v["source"]]["name"], not v.get("read_only", False))
        for v in service.get("volumes", []) if v["type"] == "volume" and v.get("source")
    }
    actual_mounts = {
        m["Destination"]: (m["Name"], m["RW"]) for m in container["Mounts"] if m["Type"] == "volume"
    }
    if expected_mounts != actual_mounts:
        raise ValueError
    for key, declared in volumes.items():
        (actual,) = json.loads(run("docker", "volume", "inspect", "--", declared["name"]))
        verify_resource_metadata("volume", key, declared, actual, project)
        if not declared.get("external", False) and (
            set(declared) - {"name", "external", "driver", "driver_opts", "labels"}
            or actual["Driver"] != (declared.get("driver") or "local")
        ):
            raise ValueError


def verify_network_ipam(declared, actual):
    if (
        set(declared) - {"driver", "options", "config"}
        or actual["Driver"] != (declared.get("driver") or "default")
        or (actual.get("Options") or {}) != (declared.get("options") or {})
    ):
        raise ValueError
    live_pools = actual["Config"] or []
    if not declared.get("config"):
        # An automatic pool may have an Engine-assigned subnet and gateway, without custom reservations.
        if any(pool.get("IPRange") or pool.get("AuxiliaryAddresses") for pool in live_pools):
            raise ValueError
        return
    for pool, live_pool in zip(declared["config"], live_pools, strict=True):
        if (
            set(pool) - {"subnet", "gateway", "ip_range", "aux_addresses"}
            or pool["subnet"] != live_pool["Subnet"]
            or pool["gateway"] != live_pool["Gateway"]
            or (pool.get("ip_range") or "") != (live_pool.get("IPRange") or "")
            or (pool.get("aux_addresses") or {}) != (live_pool.get("AuxiliaryAddresses") or {})
        ):
            raise ValueError


def verify_postgres_networks(container, previous, networks, project):
    previous_by_name = {declared["name"]: (key, declared) for key, declared in previous.items()}
    target_names = {declared["name"] for declared in networks.values()}
    connected = container["NetworkSettings"]["Networks"]
    if len(previous_by_name) != len(previous) or len(target_names) != len(networks) or target_names != set(connected):
        raise ValueError
    for key, declared in networks.items():
        if declared["name"] in previous_by_name and previous_by_name[declared["name"]] != (key, declared):
            # Compose can keep or reconcile a network by name, which obscures settings removed from its old definition.
            raise ValueError
        network_id = connected[declared["name"]]["NetworkID"]
        (actual,) = json.loads(run("docker", "network", "inspect", "--", network_id))
        if actual["Id"] != network_id:
            raise ValueError
        verify_resource_metadata("network", key, declared, actual, project)
        if declared.get("external", False):
            continue
        if (
            set(declared) - {"name", "external", "driver", "driver_opts", "labels",
                             "internal", "attachable", "enable_ipv4", "enable_ipv6", "ipam"}
            or actual["Driver"] != (declared.get("driver") or "bridge")
            or actual["Internal"] != declared.get("internal", False)
            or actual["Attachable"] != declared.get("attachable", False)
            or actual["EnableIPv6"] != declared.get("enable_ipv6", False)
            or actual["EnableIPv4"] != declared.get("enable_ipv4", True)
        ):
            raise ValueError
        verify_network_ipam(declared.get("ipam") or {}, actual["IPAM"])


def postgres(containers, project, current_path, candidate_path, hash_path):
    current = json.loads(Path(current_path).read_text())
    candidate = json.loads(Path(candidate_path).read_text())
    previous_service = current["services"]["postgres"]
    target_service = candidate["services"]["postgres"]
    previous = postgres_resources(current, previous_service)
    target = postgres_resources(candidate, target_service)
    (container,) = service_containers(containers, "postgres")
    name, expected = Path(hash_path).read_text().split()
    if (
        name != "postgres"
        or not re.fullmatch(r"[a-f0-9]{64}", expected)
        or container["Config"]["Labels"][CONFIG_HASH_LABEL] != expected
        or postgres_unhashed_options(previous_service) != postgres_unhashed_options(target_service)
        or previous["configs"] != target["configs"]
        or previous["secrets"] != target["secrets"]
    ):
        raise ValueError
    # Match changed resources to what is attached to PostgreSQL, even if the checkout still records the old release.
    if previous["volumes"] != target["volumes"]:
        verify_postgres_volumes(container, target_service, target["volumes"], project)
    if previous["networks"] != target["networks"]:
        verify_postgres_networks(container, previous["networks"], target["networks"], project)


class WorktreeCheckError(ValueError):
    """Fixed diagnostic safe for deployment logs."""


def git_path(*args):
    return Path(os.fsdecode(run("git", *args).removesuffix(b"\n")))


def registry_record(path):
    if path.is_symlink() or not path.is_file():
        return None
    content = path.read_bytes()
    if not content.endswith(b"\n") or b"\0" in content:
        return None
    return content[:-1]


def registry_link_matches(record, expected, *, prefix=b""):
    content = registry_record(record)
    if content is None or not content.startswith(prefix):
        return False
    target = Path(os.fsdecode(content[len(prefix):]))
    if not target.is_absolute():
        # Git writes relative links from the directory containing each record.
        try:
            target = (record.parent / target).resolve(strict=True)
        except FileNotFoundError:
            return False
    return target == expected


def legacy_worktrees():
    # Older Git prints paths unquoted. A newline could introduce a counterfeit porcelain record.
    common_dir = git_path("rev-parse", "--path-format=absolute", "--git-common-dir")
    registry = common_dir / "worktrees"
    if not common_dir.is_absolute() or registry.is_symlink():
        raise WorktreeCheckError("The linked worktree registry is invalid.")
    if not registry.exists():
        return {}
    entries = {}
    for admin in registry.iterdir():
        if admin.is_symlink() or not admin.is_dir():
            continue
        backlink = registry_record(admin / "gitdir")
        if backlink is None:
            continue
        gitfile = Path(os.fsdecode(backlink))
        if not gitfile.is_absolute() or gitfile.name != ".git":
            continue
        path = gitfile.parent
        if path in entries:
            raise WorktreeCheckError("A worktree has duplicate registry records.")
        entries[path] = {"admin": admin, "common_dir": common_dir}
    return entries


def worktrees():
    result = subprocess.run(
        ("git", "worktree", "list", "--porcelain", "-z"),
        capture_output=True, timeout=30, env=os.environ | {"LC_ALL": "C"},
    )
    if result.returncode:
        if result.returncode == 129 and not result.stdout and result.stderr.startswith(b"error: unknown switch `z'\n"):
            print("[deploy] Git lacks NUL-delimited worktree listing; checking the linked worktree registry.")
            return legacy_worktrees()
        raise WorktreeCheckError("Git could not list its worktrees.")
    entries = {}
    for entry in result.stdout.split(b"\0\0"):
        attributes = dict(os.fsdecode(field).partition(" ")[::2] for field in entry.split(b"\0") if field)
        if attributes:
            path = Path(attributes["worktree"])
            if not path.is_absolute() or path in entries:
                raise WorktreeCheckError("Git returned an ambiguous worktree list.")
            entries[path] = attributes
    return entries


def worktree_problem(path, attributes):
    if path.is_symlink() or not path.is_dir() or not SHA.fullmatch(path.name):
        return "The release directory or its name is invalid."
    if attributes is None:
        return "The release directory is missing from this repository's worktree registry."
    if "locked" in attributes or "prunable" in attributes:
        return "The release worktree is locked or prunable."
    legacy_admin = attributes.get("admin")
    if legacy_admin is None and (attributes.get("HEAD") != path.name or "detached" not in attributes):
        return "The release worktree is not detached at the requested SHA."

    git = ("-C", str(path), "rev-parse")
    common_dir = attributes.get("common_dir") or git_path("rev-parse", "--path-format=absolute", "--git-common-dir")
    admin = git_path(*git, "--absolute-git-dir")
    registry = common_dir / "worktrees"
    # Both links must agree so a stale registry record cannot validate a different repository at the release path.
    if (
        admin.parent != registry
        or registry.is_symlink()
        or admin.is_symlink()
        or (legacy_admin is not None and admin != legacy_admin)
        or git_path(*git, "--path-format=absolute", "--git-common-dir") != common_dir
        or not registry_link_matches(admin / "gitdir", path / ".git")
        or not registry_link_matches(path / ".git", admin, prefix=b"gitdir: ")
    ):
        return "The release worktree links do not match this repository."
    try:
        (admin / "locked").lstat()
    except FileNotFoundError:
        pass
    else:
        return "The release worktree is locked."
    if legacy_admin is not None and registry_record(admin / "HEAD") != os.fsencode(path.name):
        return "The release worktree is not detached at the requested SHA."
    if git_path(*git, "--show-toplevel") != path:
        return "Git resolved a different release directory."
    if run("git", "-C", str(path), "status", "--porcelain", "--untracked-files=all", "--ignored=matching"):
        return "The release worktree contains local files or modifications."
    return None


def overlaps(left, right):
    return left == right or left in right.parents or right in left.parents


def verify_split_runtime(containers, active):
    # Check what the serving Nginx workers report before cleaning any worktree.
    (edge,) = service_containers(containers, "edge")
    route = run("docker", "exec", edge["Id"], "wget", "-qO-", "http://127.0.0.1:8089/").decode().split()
    if len(route) != 2 or route[0] not in ("web-blue", "web-green") or route[1] != active:
        raise ValueError
    for service in (route[0], "worker", "polling"):
        (container,) = service_containers(containers, service)
        if (
            not SHA.fullmatch(container["Config"]["Labels"][REVISION_LABEL])
            or not container["State"]["Running"]
            or container["State"]["Health"]["Status"] != "healthy"
        ):
            raise ValueError


def cleanup(project, root, active, previous, split=False):
    if not SHA.fullmatch(active) or (previous and not SHA.fullmatch(previous)):
        raise ValueError
    for path, attributes in worktrees().items():
        if path.parent != root or not SHA.fullmatch(path.name) or path.name in {active, previous}:
            continue
        problem = worktree_problem(path, attributes)
        if problem:
            print(f"[deploy] WARNING: skipping worktree {path.name}. {problem}")
            continue
        # Include stopped containers, one-offs and other services. An ambiguous reference blocks deletion.
        containers = project_containers(project)
        if split:
            verify_split_runtime(containers, active)
        for service in (() if split else ("app", "nginx")):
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
        problem = worktree_problem(path, worktrees().get(path))
        if problem:
            raise WorktreeCheckError(problem)
    else:
        project, *args = args
        if mode in {"cleanup", "cleanup-split"}:
            root, active, previous = args
            cleanup(project, Path(root), active, previous, split=mode == "cleanup-split")
        else:
            containers = project_containers(project)
            if mode == "legacy":
                if running_split(containers):
                    raise ValueError
            elif mode == "verify":
                model, release, revision, *services = args
                verify(containers, model, Path(release), revision, services)
            elif mode == "report":
                report(containers, *args)
            elif mode == "postgres":
                postgres(containers, project, *args)
            else:
                raise ValueError


if __name__ == "__main__":
    try:
        main()
    except WorktreeCheckError as error:
        print(f"[deploy] {error}", file=sys.stderr)
        sys.exit(1)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        if len(sys.argv) > 1 and sys.argv[1] in {"worktree", "cleanup", "cleanup-split"}:
            print("[deploy] Could not verify worktree or cleanup state.", file=sys.stderr)
        # Docker/Compose and Git errors may contain configuration values or file contents.
        sys.exit(1)
