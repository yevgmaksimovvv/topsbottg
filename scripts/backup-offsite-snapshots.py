"""Read restic's JSON without relying on text output or upload time."""

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import PurePosixPath

UTC = timezone.utc  # noqa: UP017 - Support the host Python 3.10.
READY = {"topsbottg-postgres", "topsbottg-postgres-verified"}
PENDING = "topsbottg-postgres-pending"
ARCHIVE_NAME = re.compile(r"topsbottg-([0-9]{8}T[0-9]{6}Z)-[A-Za-z0-9]{10}\.dump")
SNAPSHOT_ID = re.compile(r"[0-9a-f]{64}")


def source_time(name):
    match = ARCHIVE_NAME.fullmatch(name)
    if not match:
        raise ValueError("invalid archive name")
    return datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def source(snapshot):
    try:
        (path,) = snapshot["paths"]
        archive = PurePosixPath(path)
        if not archive.is_absolute() or archive.parent.name != ".offsite-staging":
            return None
        stamp = source_time(archive.name)
        recorded = datetime.fromisoformat(snapshot["time"].replace("Z", "+00:00"))
        if stamp == recorded:
            return stamp
    except (KeyError, TypeError, ValueError):
        pass
    return None


def state(snapshot):
    tags = set(snapshot.get("tags", []))
    if PENDING in tags:
        return "pending" if not tags.intersection(READY) else ""
    return "ready" if READY.issubset(tags) else ""


def main(action, *args):
    if action == "source-time":
        print(int(source_time(args[0]).timestamp()))
        return

    if action in {"backup-id", "tag-id"}:
        messages = [json.loads(line) for line in sys.stdin]
        if action == "backup-id":
            (snapshot_id,) = [
                msg["snapshot_id"] for msg in messages if msg["message_type"] == "summary"
            ]
        else:
            (snapshot_id,) = [
                msg["new_snapshot_id"] for msg in messages
                if msg["message_type"] == "changed" and msg["old_snapshot_id"] == args[0]
            ]
        if not SNAPSHOT_ID.fullmatch(snapshot_id):
            raise ValueError("invalid snapshot id")
        print(snapshot_id)
        return

    snapshots = json.load(sys.stdin)
    if action == "age":
        now = datetime.now(UTC)
        valid = (
            stamp for snapshot in snapshots
            if state(snapshot) == "ready" and (stamp := source(snapshot)) is not None
        )
        newest = max((stamp for stamp in valid if stamp <= now), default=None)
        if newest is None:
            raise ValueError("no valid snapshot")
        print(int(now.timestamp()) - int(newest.timestamp()))
        return

    path, sha_tag, wanted_id = args
    matches = [
        snapshot for snapshot in snapshots
        if snapshot.get("paths") == [path]
        and SNAPSHOT_ID.fullmatch(snapshot["id"])
        and (not wanted_id or wanted_id == snapshot["id"])
        and sha_tag in snapshot.get("tags", [])
        and source(snapshot) is not None
        and state(snapshot)
    ]
    if matches:
        # A previous restic tag may have saved the new object before failing to remove the old one.
        snapshot = min(matches, key=lambda item: (state(item) != "ready", item["id"]))
        print(state(snapshot), snapshot["id"])


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (KeyError, TypeError, ValueError):
        sys.exit(1)
