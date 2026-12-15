#!/usr/bin/env bash
set -euo pipefail
umask 077

fail() { printf 'Offsite backup failed: %s\n' "$*" >&2; exit 1; }

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename -- "${BASH_SOURCE[0]}")"
PROJECT_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

mode="${1:-}"
[[ $# -le 1 && ( -z "$mode" || "$mode" == --check ) ]] || fail "Usage: backup-offsite.sh [--check]"

if [[ "${TOPSBOT_OFFSITE_TIMEOUT_ACTIVE:-0}" != "1" ]]; then
  command -v timeout >/dev/null 2>&1 || fail "GNU timeout is required."
  OFFSITE_TIMEOUT_SECONDS="${OFFSITE_TIMEOUT_SECONDS:-7200}"
  [[ "$OFFSITE_TIMEOUT_SECONDS" =~ ^[1-9][0-9]{0,4}$ ]] \
    && (( OFFSITE_TIMEOUT_SECONDS <= 86400 )) \
    || fail "OFFSITE_TIMEOUT_SECONDS must be between 1 and 86400."
  export OFFSITE_TIMEOUT_SECONDS TOPSBOT_OFFSITE_TIMEOUT_ACTIVE=1
  exec timeout --signal=TERM --kill-after=30s "${OFFSITE_TIMEOUT_SECONDS}s" \
    /bin/bash "$SCRIPT_PATH" "$@"
fi

trap 'exit 143' TERM
trap 'exit 130' INT

command -v restic >/dev/null 2>&1 || fail "restic is not installed."
command -v python3 >/dev/null 2>&1 || fail "python3 is required."
command -v flock >/dev/null 2>&1 || fail "flock is required."
command -v sha256sum >/dev/null 2>&1 || fail "sha256sum is required."

if [[ -z "${HOME:-}" ]]; then
  fail "HOME is not set; run the service as its configured owner."
fi
OFFSITE_CONFIG_DIR="${OFFSITE_CONFIG_DIR:-$HOME/.config/topsbottg/offsite}"
[[ "$OFFSITE_CONFIG_DIR" == /* ]] || fail "OFFSITE_CONFIG_DIR must be an absolute path."
[[ -d "$OFFSITE_CONFIG_DIR" && ! -L "$OFFSITE_CONFIG_DIR" ]] \
  || fail "Private offsite configuration directory is missing or is a symlink."
[[ "$(stat -c '%u' -- "$OFFSITE_CONFIG_DIR" 2>/dev/null)" == "$EUID" ]] \
  || fail "Offsite configuration directory must be owned by the service user."
[[ "$(stat -c '%a' -- "$OFFSITE_CONFIG_DIR" 2>/dev/null)" == "700" ]] \
  || fail "Offsite configuration directory must have mode 0700."

private_file() {
  local path="$1"
  [[ -f "$path" && ! -L "$path" && -s "$path" ]] || return 1
  [[ "$(stat -c '%u' -- "$path" 2>/dev/null)" == "$EUID" ]] || return 1
  [[ "$(stat -c '%a' -- "$path" 2>/dev/null)" == "600" ]] || return 1
}

CONFIG_FILE="$OFFSITE_CONFIG_DIR/config"
PASSWORD_FILE="$OFFSITE_CONFIG_DIR/restic-password"
private_file "$CONFIG_FILE" || fail "Missing or insecure offsite config file (expected owner-only mode 0600)."
private_file "$PASSWORD_FILE" || fail "Missing or insecure restic password file (expected owner-only mode 0600)."

unset RESTIC_REPOSITORY RESTIC_PASSWORD RESTIC_PASSWORD_COMMAND RESTIC_PASSWORD_FILE
if ! source "$CONFIG_FILE" >/dev/null 2>&1; then
  fail "Unable to read offsite configuration."
fi
[[ -n "${RESTIC_REPOSITORY:-}" ]] || fail "RESTIC_REPOSITORY is missing from the private config file."
[[ "$RESTIC_REPOSITORY" != *$'\n'* && "$RESTIC_REPOSITORY" != *$'\r'* ]] \
  || fail "RESTIC_REPOSITORY contains an invalid line break."
RESTIC_PASSWORD_FILE="$PASSWORD_FILE"
export RESTIC_REPOSITORY RESTIC_PASSWORD_FILE
unset RESTIC_PASSWORD RESTIC_PASSWORD_COMMAND RESTIC_DEBUG_LOG

SFTP_COMMAND=""
if [[ "$RESTIC_REPOSITORY" == sftp://* ]]; then
  SSH_IDENTITY_FILE="$OFFSITE_CONFIG_DIR/id_ed25519"
  SSH_KNOWN_HOSTS_FILE="$OFFSITE_CONFIG_DIR/known_hosts"
  private_file "$SSH_IDENTITY_FILE" || fail "Missing or insecure SSH identity (expected owner-only mode 0600)."
  private_file "$SSH_KNOWN_HOSTS_FILE" || fail "Missing or insecure known_hosts file (expected owner-only mode 0600)."
  command -v ssh >/dev/null 2>&1 || fail "OpenSSH client is not installed."

  connection="$(
    python3 - "$RESTIC_REPOSITORY" <<'PY'
import re
import sys
from urllib.parse import urlsplit

try:
    parsed = urlsplit(sys.argv[1])
    username = parsed.username or ""
    host = parsed.hostname or ""
    port = parsed.port
    if (
        parsed.scheme != "sftp"
        or not re.fullmatch(r"[A-Za-z0-9._-]+", username)
        or not re.fullmatch(r"[A-Za-z0-9.:-]+", host)
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("//")
        or len(parsed.path) <= 2
    ):
        raise ValueError
    print(f"{username}\t{host}\t{port or ''}")
except (ValueError, TypeError):
    sys.exit(1)
PY
  )" || fail "RESTIC_REPOSITORY must be an absolute sftp://user@host//path URL without embedded credentials."
  IFS=$'\t' read -r SSH_USER SSH_HOST SSH_PORT <<< "$connection"
  if [[ "$SSH_HOST" == *:* ]]; then
    SSH_HOST="[$SSH_HOST]"
  fi
  SSH_TARGET="$SSH_USER@$SSH_HOST"
  ssh_args=(
    ssh
    -i "$SSH_IDENTITY_FILE"
    -o BatchMode=yes
    -o StrictHostKeyChecking=yes
    -o "UserKnownHostsFile=$SSH_KNOWN_HOSTS_FILE"
    -o GlobalKnownHostsFile=/dev/null
    -o IdentitiesOnly=yes
    -o PasswordAuthentication=no
    -o KbdInteractiveAuthentication=no
    -o ConnectTimeout=15
    -o ServerAliveInterval=60
    -o ServerAliveCountMax=5
  )
  if [[ -n "$SSH_PORT" ]]; then
    ssh_args+=(-p "$SSH_PORT")
  fi
  ssh_args+=("$SSH_TARGET" -s sftp)
  printf -v SFTP_COMMAND '%q ' "${ssh_args[@]}"
elif [[ "${TOPSBOT_OFFSITE_TESTING:-0}" != "1" ]]; then
  fail "Production RESTIC_REPOSITORY must use the SFTP backend."
fi

restic_run() {
  if [[ -n "$SFTP_COMMAND" ]]; then
    command restic -o "sftp.command=$SFTP_COMMAND" "$@"
  else
    command restic "$@"
  fi
}

offsite_lock="$OFFSITE_CONFIG_DIR/.backup-offsite.lock"
[[ ! -L "$offsite_lock" ]] || fail "Invalid offsite lock file."
exec 8>>"$offsite_lock" || fail "Unable to open offsite lock."
chmod 600 -- "$offsite_lock" || fail "Unable to secure offsite lock."
flock -w "$OFFSITE_TIMEOUT_SECONDS" 8 || fail "Another offsite operation is active or its lock is unavailable."

snapshots_file=""
spool_archive=""
cleanup() {
  if [[ -n "$snapshots_file" ]]; then
    rm -f -- "$snapshots_file"
  fi
  if [[ -n "$spool_archive" ]]; then
    rm -f -- "$spool_archive"
  fi
}
trap cleanup EXIT

snapshots_file="$(mktemp "$OFFSITE_CONFIG_DIR/.snapshots.XXXXXXXX")" \
  || fail "Unable to create a private temporary file."

fetch_snapshots() {
  restic_run snapshots --json --tag topsbottg-postgres >"$snapshots_file" 2>/dev/null
}

check_remote_freshness() {
  local age
  if ! fetch_snapshots; then
    printf 'Offsite backup status: unavailable\n' >&2
    return 1
  fi
  if ! age="$(
    python3 - "$snapshots_file" <<'PY'
import json
import sys
from datetime import datetime, timezone

try:
    with open(sys.argv[1], encoding="utf-8") as source:
        snapshots = json.load(source)
    timestamps = [
        datetime.fromisoformat(item["time"].replace("Z", "+00:00")).astimezone(timezone.utc)
        for item in snapshots
        if isinstance(item, dict) and isinstance(item.get("time"), str)
    ]
    if not timestamps:
        raise ValueError
    latest = max(timestamps)
    print(int((datetime.now(timezone.utc) - latest).total_seconds()))
except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
    sys.exit(1)
PY
  )"; then
    printf 'Offsite backup status: missing or invalid snapshot\n' >&2
    return 1
  fi
  if (( age < 0 || age > 26 * 3600 )); then
    printf 'Offsite backup status: stale or future snapshot; age=%ss\n' "$age" >&2
    return 1
  fi
  printf 'Offsite backup status: ok; age=%ss\n' "$age"
}

if [[ "$mode" == "--check" ]]; then
  check_remote_freshness
  exit
fi

BACKUP_DIR="${BACKUP_DIR:-}"
if [[ -z "$BACKUP_DIR" && -f "$PROJECT_ROOT/.env" ]]; then
  BACKUP_DIR="$(
    bash -c 'set -a; source "$1" >/dev/null 2>&1 || exit 1; printf "%s" "${BACKUP_DIR:-}"' \
      _ "$PROJECT_ROOT/.env"
  )" || fail "Unable to read BACKUP_DIR from project environment."
fi
BACKUP_DIR="${BACKUP_DIR:-$PROJECT_ROOT/backups}"
[[ "$BACKUP_DIR" == /* ]] || BACKUP_DIR="$PROJECT_ROOT/$BACKUP_DIR"
[[ "$BACKUP_DIR" != *$'\n'* && -d "$BACKUP_DIR" && ! -L "$BACKUP_DIR" ]] \
  || fail "Local backup directory is missing, invalid or a symlink."
BACKUP_DIR="$(cd -- "$BACKUP_DIR" && pwd -P)" || fail "Unable to resolve local backup directory."

backup_lock="$BACKUP_DIR/.backup.lock"
[[ ! -L "$backup_lock" ]] || fail "Invalid shared backup lock."
exec 9>>"$backup_lock" || fail "Unable to open shared backup lock."
chmod 600 -- "$backup_lock" || fail "Unable to secure shared backup lock."
flock -w "$OFFSITE_TIMEOUT_SECONDS" 9 || fail "A local backup is active or its lock is unavailable."

archive_listing="$(
  LC_ALL=C find "$BACKUP_DIR" -maxdepth 1 -regextype posix-extended -type f \
    -regex '.*/topsbottg-[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9]{10}\.dump' \
    -printf '%T@ %p\n' | LC_ALL=C sort -k1,1nr -k2,2r
)" || fail "Unable to list completed local archives."
[[ -n "$archive_listing" ]] || fail "No completed topsbottg PostgreSQL archive was found."
newest_entry="${archive_listing%%$'\n'*}"
archive="${newest_entry#* }"

[[ -f "$archive" && ! -L "$archive" && -s "$archive" && -r "$archive" ]] \
  || fail "The newest local archive is missing, empty or unreadable."
[[ "$(stat -c '%a' -- "$archive" 2>/dev/null)" == "600" ]] \
  || fail "The newest local archive does not have mode 0600."
archive_mtime="$(stat -c '%Y' -- "$archive" 2>/dev/null)" \
  || fail "Unable to read local archive timestamp."
archive_age=$(( $(date +%s) - archive_mtime ))
(( archive_age >= 0 && archive_age <= 26 * 3600 )) \
  || fail "The newest local archive is older than 26 hours or has a future timestamp."

if ! timeout --kill-after=2s 15s docker compose exec -T postgres \
  timeout -k 2 10 pg_restore --list <"$archive" >/dev/null 2>&1; then
  fail "The newest local archive failed the PostgreSQL 16 archive check."
fi

archive_identity="$(stat -c '%s:%Y:%i' -- "$archive")" \
  || fail "Unable to read local archive metadata."
archive_sha="$(sha256sum -- "$archive" | awk '{print $1}')" \
  || fail "Unable to calculate local archive SHA-256."
[[ "$archive_sha" =~ ^[0-9a-f]{64}$ ]] || fail "Unable to calculate local archive SHA-256."

# Pin the selected inode so local retention can resume before the network transfer.
spool_dir="$BACKUP_DIR/.offsite-staging"
[[ ! -L "$spool_dir" ]] || fail "Invalid offsite staging directory."
mkdir -p -m 700 -- "$spool_dir" || fail "Unable to create offsite staging directory."
chmod 700 -- "$spool_dir" || fail "Unable to secure offsite staging directory."
[[ "$(stat -c '%u' -- "$spool_dir" 2>/dev/null)" == "$EUID" ]] \
  || fail "Offsite staging directory must be owned by the service user."
[[ "$(stat -c '%a' -- "$spool_dir" 2>/dev/null)" == "700" ]] \
  || fail "Offsite staging directory must have mode 0700."
find "$spool_dir" -mindepth 1 -maxdepth 1 -type f -name 'topsbottg-*.dump' -delete \
  || fail "Unable to clean stale offsite staging files."
spool_archive="$spool_dir/${archive##*/}"
[[ ! -L "$spool_archive" ]] || fail "Invalid offsite staging archive."
ln -fT -- "$archive" "$spool_archive" || fail "Unable to pin the local archive for offsite transfer."
[[ -f "$spool_archive" && ! -L "$spool_archive" ]] \
  || fail "Offsite staging archive is missing or invalid."
spool_identity="$(stat -c '%s:%Y:%i' -- "$spool_archive")" \
  || fail "Unable to read staged archive metadata."
[[ "$spool_identity" == "$archive_identity" ]] \
  || fail "The local archive changed while it was being staged."
spool_sha="$(sha256sum -- "$spool_archive" | awk '{print $1}')" \
  || fail "Unable to calculate staged archive SHA-256."
[[ "$spool_sha" == "$archive_sha" ]] \
  || fail "The staged archive does not match the selected local archive."

flock -u 9 || fail "Unable to release shared backup lock."
exec 9>&-

snapshot_ids_for_path() {
  python3 - "$snapshots_file" "$spool_archive" <<'PY'
import json
import sys
from datetime import datetime

try:
    with open(sys.argv[1], encoding="utf-8") as source:
        snapshots = json.load(source)
    matches = [
        item for item in snapshots
        if isinstance(item, dict)
        and sys.argv[2] in item.get("paths", [])
        and isinstance(item.get("id"), str)
    ]
    def snapshot_time(item):
        try:
            return datetime.fromisoformat(item["time"].replace("Z", "+00:00")).timestamp()
        except (KeyError, TypeError, ValueError):
            return 0
    matches.sort(key=snapshot_time, reverse=True)
    for item in matches:
        print(item["id"])
except (OSError, ValueError, TypeError, json.JSONDecodeError):
    sys.exit(1)
PY
}

verify_snapshot() {
  local id="$1" path="$2" expected_sha="$3" restored_sha
  if ! restored_sha="$(
    restic_run dump "$id" "$path" 2>/dev/null | sha256sum | awk '{print $1}'
  )"; then
    return 1
  fi
  [[ "$restored_sha" == "$expected_sha" ]]
}

if ! fetch_snapshots; then
  fail "Unable to access the offsite repository (network, credentials or repository password)."
fi
snapshot_candidates="$(snapshot_ids_for_path)" || fail "Unable to inspect offsite snapshot metadata."
snapshot_id=""
while IFS= read -r candidate; do
  [[ -n "$candidate" ]] || continue
  if verify_snapshot "$candidate" "$spool_archive" "$spool_sha"; then
    snapshot_id="$candidate"
    break
  fi
done <<< "$snapshot_candidates"
backup_state="created"

if [[ -n "$snapshot_id" ]]; then
  backup_state="already verified"
else
  if ! restic_run backup --group-by host,tags --tag topsbottg-postgres --force -- "$spool_archive" >/dev/null 2>&1; then
    fail "restic backup failed (network, repository or credentials error)."
  fi
  if ! fetch_snapshots; then
    fail "Upload returned success but the resulting snapshot could not be confirmed."
  fi
  snapshot_candidates="$(snapshot_ids_for_path)" || fail "Unable to inspect the uploaded snapshot metadata."
  while IFS= read -r candidate; do
    [[ -n "$candidate" ]] || continue
    if verify_snapshot "$candidate" "$spool_archive" "$spool_sha"; then
      snapshot_id="$candidate"
      break
    fi
  done <<< "$snapshot_candidates"
  [[ -n "$snapshot_id" ]] || fail "Uploaded snapshot does not restore to the source archive SHA-256."
fi

[[ "$(stat -c '%s:%Y:%i' -- "$spool_archive" 2>/dev/null)" == "$spool_identity" ]] \
  || fail "The staged archive changed while it was being copied."
spool_sha_after="$(sha256sum -- "$spool_archive" | awk '{print $1}')" \
  || fail "Unable to recheck staged archive SHA-256."
[[ "$spool_sha_after" == "$spool_sha" ]] \
  || fail "The staged archive content changed while it was being copied."

if ! restic_run forget --tag topsbottg-postgres --group-by host,tags \
  --keep-daily 14 --keep-weekly 8 --keep-monthly 12 >/dev/null 2>&1; then
  fail "The archive is verified, but offsite retention forget failed."
fi
if ! restic_run prune >/dev/null 2>&1; then
  fail "The archive is verified, but offsite repository prune failed."
fi

printf 'Offsite backup %s: snapshot %.12s\n' "$backup_state" "$snapshot_id"
