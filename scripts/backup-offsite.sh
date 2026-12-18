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

restic_options=()
ssh_alias=topsbottg-offsite
case "$RESTIC_REPOSITORY" in
  "sftp:$ssh_alias:/"?*)
    ssh_config="$OFFSITE_CONFIG_DIR/ssh_config"
    ssh_identity="$OFFSITE_CONFIG_DIR/id_ed25519"
    ssh_known_hosts="$OFFSITE_CONFIG_DIR/known_hosts"
    private_file "$ssh_config" || fail "Missing or insecure offsite ssh_config (expected mode 0600)."
    private_file "$ssh_identity" || fail "Missing or insecure SSH identity (expected mode 0600)."
    private_file "$ssh_known_hosts" || fail "Missing or insecure known_hosts file (expected mode 0600)."
    [[ "$ssh_config" != *'"'* && "$ssh_config" != *$'\n'* && "$ssh_config" != *$'\r'* ]] \
      || fail "Invalid SSH config path."
    ssh_settings="$(ssh -G -F "$ssh_config" "$ssh_alias" 2>/dev/null)" \
      || fail "Unable to load the private OpenSSH configuration."
    for required in 'batchmode yes' 'stricthostkeychecking true' 'identitiesonly yes' \
      'globalknownhostsfile /dev/null' "userknownhostsfile $ssh_known_hosts" \
      "identityfile $ssh_identity"; do
      grep -Fxq -- "$required" <<<"$ssh_settings" || fail "Unsafe offsite OpenSSH configuration."
    done
    # Restic parses option values as CSV, then splits the SSH argument string.
    restic_options+=(-o "$(printf '"sftp.args=-F ""%s"""' "$ssh_config")")
    ;;
  /*)
    [[ "${TOPSBOT_OFFSITE_TESTING:-0}" == "1" ]] \
      || fail "Production RESTIC_REPOSITORY must use the offsite SFTP alias."
    ;;
  *)
    fail "Use sftp:topsbottg-offsite:/absolute/path in the private offsite config."
    ;;
esac

restic_run() {
  TZ=UTC command restic "${restic_options[@]}" "$@"
}

ready_tags=topsbottg-postgres,topsbottg-postgres-verified
pending_tag=topsbottg-postgres-pending
snapshot_metadata() {
  python3 "$SCRIPT_DIR/backup-offsite-snapshots.py" "$@"
}
source "$SCRIPT_DIR/backup-archive.sh"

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
  restic_run snapshots --json "$@" >"$snapshots_file" 2>/dev/null
}

check_remote_freshness() {
  local age
  if ! fetch_snapshots --tag "$ready_tags"; then
    printf 'Offsite backup status: unavailable\n' >&2
    return 1
  fi
  if ! age="$(snapshot_metadata age <"$snapshots_file")"; then
    printf 'Offsite backup status: missing or invalid verified snapshot\n' >&2
    return 1
  fi
  if ! archive_is_fresh "$age"; then
    printf 'Offsite backup status: stale snapshot; age=%ss\n' "$age" >&2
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

archive_listing="$(archive_list)" || fail "Unable to list completed local archives."
[[ -n "$archive_listing" ]] || fail "No completed topsbottg PostgreSQL archive was found."
newest_entry="${archive_listing%%$'\n'*}"
archive="$BACKUP_DIR/${newest_entry#* }"

source_epoch="$(snapshot_metadata source-time "${archive##*/}")" \
  || fail "The newest local archive has an invalid timestamp in its name."
archive_mtime="$(stat -c '%Y' -- "$archive" 2>/dev/null)" \
  || fail "Unable to read local archive timestamp."
age="$(archive_age "$source_epoch")" || fail "Unable to read current time."
archive_is_fresh "$age" \
  || fail "The newest local archive is older than 26 hours or has a future timestamp."
# backup.sh timestamps the name before pg_dump, and mtime marks its last write.
(( archive_mtime >= source_epoch && archive_mtime - source_epoch <= 120 \
    && archive_mtime - source_epoch <= age )) \
  || fail "The archive mtime does not agree with the UTC timestamp in its name."
archive_valid "$archive" || fail "The newest local archive failed the permissions or PostgreSQL archive check."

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

verify_snapshot() {
  local restored_sha
  restored_sha="$(restic_run dump "$1" "$spool_archive" 2>/dev/null | sha256sum | awk '{print $1}')" \
    || return 1
  [[ "$restored_sha" == "$spool_sha" ]]
}

sha_tag="topsbottg-sha256-$spool_sha"
find_snapshot() {
  snapshot_metadata match "$spool_archive" "$sha_tag" "${1:-}" <"$snapshots_file"
}

if ! fetch_snapshots --tag "$pending_tag" --tag "$ready_tags"; then
  fail "Unable to access the offsite repository (network, credentials or repository password)."
fi
matching="$(find_snapshot)" || fail "Unable to inspect offsite snapshot metadata."
backup_state="already verified"
if [[ -z "$matching" ]]; then
  source_time="$(date -u -d "@$source_epoch" '+%F %T')" || fail "Unable to format archive timestamp."
  if ! uploaded_id="$(
    restic_run backup --json --time "$source_time" --tag "$pending_tag,$sha_tag" \
      --force -- "$spool_archive" 2>/dev/null | snapshot_metadata backup-id
  )"; then
    fail "restic backup failed or did not return a snapshot ID."
  fi
  fetch_snapshots "$uploaded_id" || fail "Unable to inspect the uploaded snapshot."
  matching="$(find_snapshot "$uploaded_id")" || fail "Unable to inspect the uploaded snapshot metadata."
  [[ "$matching" == "pending $uploaded_id" ]] || fail "Unable to confirm the uploaded pending snapshot."
  backup_state="created"
fi
read -r snapshot_state snapshot_id <<<"$matching"
verify_snapshot "$snapshot_id" || fail "Snapshot could not be read back and matched to the source SHA-256."

[[ "$(stat -c '%s:%Y:%i' -- "$spool_archive" 2>/dev/null)" == "$spool_identity" ]] \
  || fail "The staged archive changed while it was being copied."
spool_sha_after="$(sha256sum -- "$spool_archive" | awk '{print $1}')" \
  || fail "Unable to recheck staged archive SHA-256."
[[ "$spool_sha_after" == "$spool_sha" ]] \
  || fail "The staged archive content changed while it was being copied."

if [[ "$snapshot_state" == "pending" ]]; then
  if ! verified_id="$(
    restic_run tag --json --set "$ready_tags,$sha_tag" "$snapshot_id" 2>/dev/null \
      | snapshot_metadata tag-id "$snapshot_id"
  )"; then
    fail "Unable to promote the verified snapshot."
  fi
  fetch_snapshots "$verified_id" || fail "Unable to inspect the promoted snapshot."
  matching="$(find_snapshot "$verified_id")" || fail "Unable to inspect the promoted snapshot metadata."
  [[ "$matching" == "ready $verified_id" ]] || fail "Unable to confirm the promoted snapshot."
  snapshot_id="$verified_id"
  [[ "$backup_state" == "created" ]] || backup_state="verified pending"
fi

# An occupied calendar slot can otherwise discard the snapshot verified by this run.
if ! restic_run forget --tag "$ready_tags" --group-by host --keep-tag "$sha_tag" \
  --keep-daily 14 --keep-weekly 8 --keep-monthly 12 >/dev/null 2>&1; then
  fail "The archive is verified, but offsite retention forget failed."
fi
if ! restic_run prune >/dev/null 2>&1; then
  fail "The archive is verified, but offsite repository prune failed."
fi

fetch_snapshots "$snapshot_id" || fail "Unable to inspect the verified snapshot after retention."
matching="$(find_snapshot "$snapshot_id")" || fail "Unable to read the verified snapshot metadata after retention."
[[ "$matching" == "ready $snapshot_id" ]] || fail "The verified snapshot is missing after retention."

printf 'Offsite backup %s: snapshot %.12s\n' "$backup_state" "$snapshot_id"
