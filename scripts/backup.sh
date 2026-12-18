#!/usr/bin/env bash
set -euo pipefail
umask 077

fail() { printf 'Backup failed: %s\n' "$*" >&2; exit 1; }
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

mode="${1:-}"
[[ $# -le 1 && ( -z "$mode" || "$mode" == --check ) ]] || fail "Usage: backup.sh [--check]"
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env >/dev/null 2>&1 || fail "Unable to load project environment."
  set +a
fi
BACKUP_DIR="${BACKUP_DIR:-$PROJECT_ROOT/backups}"
[[ "$BACKUP_DIR" = /* ]] || BACKUP_DIR="$PROJECT_ROOT/$BACKUP_DIR"

source "$SCRIPT_DIR/backup-archive.sh"

check_freshness() {
  local listing newest modified age
  [[ -d "$BACKUP_DIR" ]] || { echo 'Backup status: missing'; return 1; }
  listing="$(archive_list 2>/dev/null)" || { echo 'Backup status: unavailable'; return 1; }
  [[ -n "$listing" ]] || { echo 'Backup status: missing'; return 1; }
  newest="${listing%%$'\n'*}"
  newest="$BACKUP_DIR/${newest#* }"
  modified="$(stat -c '%Y' -- "$newest" 2>/dev/null)" || { echo 'Backup status: unavailable'; return 1; }
  age="$(archive_age "$modified")" || { echo 'Backup status: unavailable'; return 1; }
  if ! archive_is_fresh "$age"; then
    printf 'Backup status: stale or invalid timestamp; age=%ss\n' "$age"
    return 1
  fi
  if ! archive_valid "$newest"; then
    printf 'Backup status: invalid; age=%ss\n' "$age"
    return 1
  fi
  printf 'Backup status: ok; age=%ss\n' "$age"
}

if [[ "$mode" == --check ]]; then
  check_freshness
  exit
fi

[[ ! -L "$BACKUP_DIR" ]] || fail "Backup directory must not be a symlink."
mkdir -p -- "$BACKUP_DIR" || fail "Unable to create backup directory."
chmod 700 -- "$BACKUP_DIR" || fail "Unable to secure backup directory."
[[ ! -L "$BACKUP_DIR/.backup.lock" ]] || fail "Invalid backup lock."
exec 9>>"$BACKUP_DIR/.backup.lock"
flock -w 30 9 || fail "Another backup is active or the lock is unavailable."

temporary=""
cleanup() {
  if [[ -n "$temporary" ]]; then
    rm -f -- "$temporary"
  fi
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
temporary="$(mktemp "$BACKUP_DIR/.topsbottg-$stamp-XXXXXXXXXX")"
filename="${temporary##*/}"
final="$BACKUP_DIR/${filename#.}"
final="$final.dump"
# The container-side deadline also bounds work if the Compose client disconnects.
# Together with the lock and validation deadlines this fits the 120s deploy budget.
# shellcheck disable=SC2016
if ! timeout --kill-after=2s 65s docker compose exec -T postgres \
  timeout -k 2 60 sh -c 'exec env PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-acl' \
  > "$temporary" 2>/dev/null; then
  fail "pg_dump failed or exceeded its deadline."
fi
chmod 600 -- "$temporary" || fail "Unable to secure archive."
archive_valid "$temporary" || fail "Archive is empty, unreadable or has invalid permissions."
# Never replace a previous completed archive, even on a name collision.
mv -T -n -- "$temporary" "$final" || fail "Unable to publish archive."
[[ ! -e "$temporary" ]] || fail "Archive name collision."
temporary=""

prune_archives() {
  local listing name modified count=0 now failed=0
  listing="$(archive_list)" || return 1
  now="$(date +%s)" || return 1
  while IFS=' ' read -r modified name; do
    [[ -n "$name" ]] || continue
    count=$((count + 1))
    # Keep the seven newest by mtime, plus the just-published file.
    if (( count > 7 && now - ${modified%%.*} > 30 * 86400 )) && [[ "$BACKUP_DIR/$name" != "$final" ]]; then
      rm -- "$BACKUP_DIR/$name" || failed=1
    fi
  done <<< "$listing"
  return "$failed"
}
if ! prune_archives; then
  echo 'Backup warning: retention cleanup failed.' >&2
fi
printf 'Backup completed: %s\n' "$final"
