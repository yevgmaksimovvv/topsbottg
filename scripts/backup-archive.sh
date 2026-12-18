# Shared checks for completed PostgreSQL archives on the backup host.
archive_list() {
  LC_ALL=C find "$BACKUP_DIR" -maxdepth 1 -regextype posix-extended -type f \
    -regex '.*/topsbottg-[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9]{10}\.dump' \
    -printf '%T@ %f\n' | LC_ALL=C sort -k1,1nr -k2,2r
}

archive_age() {
  local now
  now="$(date +%s)" || return 1
  printf '%s\n' "$(( now - $1 ))"
}

archive_is_fresh() {
  (( $1 >= 0 && $1 <= 26 * 3600 ))
}

archive_valid() {
  [[ -f "$1" && ! -L "$1" && -s "$1" && -r "$1" ]] || return 1
  [[ "$(stat -c '%a' -- "$1" 2>/dev/null)" == 600 ]] || return 1
  timeout --kill-after=2s 15s docker compose exec -T postgres \
    timeout -k 2 10 pg_restore --list < "$1" >/dev/null 2>&1
}
