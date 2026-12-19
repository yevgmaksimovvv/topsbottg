#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

PROJECT_DIR="${PROJECT_DIR:-/home/deploy/apps/topsbottg}"
DEPLOY_SHA="${1:-}"
DEPLOY_MODE="${2:-}"
COMPOSE_TIMEOUT_SECONDS="${COMPOSE_TIMEOUT_SECONDS:-240}"
HEALTH_TIMEOUT_SECONDS="${HEALTH_TIMEOUT_SECONDS:-180}"
PROJECT_NAME=""
RELEASE_ROOT="${DEPLOY_RELEASE_ROOT:-$(dirname "$PROJECT_DIR")/.topsbottg-deploy/releases}"
DEPLOY_PHASE="preflight"
PHASE_STARTED=$SECONDS
DEPLOY_PHASE_BUDGET_SECONDS="${DEPLOY_PHASE_BUDGET_SECONDS:-0}"
FAILURE_LOG="$PROJECT_DIR/.deploy-failures.log"
DEPLOY_LOCKED=0
STATE_DIR=""
CURRENT_SHA=""
DEPLOYED_SHA=""

log() { printf '[deploy] %s\n' "$*"; }
finish_phase() {
  log "phase=$DEPLOY_PHASE elapsed_s=$((SECONDS - PHASE_STARTED))"
}
start_phase() {
  if [[ "$1" != release-cleanup ]] && (( DEPLOY_STOP_AT && EPOCHSECONDS >= DEPLOY_STOP_AT )); then
    log "ERROR: phase=$DEPLOY_PHASE Time budget exhausted before $1." >&2
    exit 76
  fi
  finish_phase
  DEPLOY_PHASE="$1"
  PHASE_STARTED=$SECONDS
}
fail() {
  log "ERROR: phase=$DEPLOY_PHASE $*" >&2
  exit 1
}
rewrite_failure_journal() (
  local entry="${1:-}" journal_header="deploy failure journal v1" log_tmp
  [[ ! -L "$FAILURE_LOG" && ( ! -e "$FAILURE_LOG" || -f "$FAILURE_LOG" ) ]] || exit 1
  log_tmp="$(mktemp "$PROJECT_DIR/.deploy-failures.XXXXXXXX")" || exit 1
  trap 'rm -f -- "$log_tmp"' EXIT
  {
    printf '%s\n' "$journal_header" || exit 1
    # The old deploy script wrote raw logs. Preserve only the structured journal.
    if [[ -f "$FAILURE_LOG" ]] && [[ "$(head -c "$((${#journal_header} + 1))" "$FAILURE_LOG")" == "$journal_header" ]]; then
      tail -c 8192 "$FAILURE_LOG" | sed '/^deploy failure journal v1$/d' || exit 1
    fi
    if [[ -n "$entry" ]]; then
      printf '%s\n' "$entry" || exit 1
    fi
  } >"$log_tmp" || exit 1
  mv -fT -- "$log_tmp" "$FAILURE_LOG"
)
on_exit() {
  local status=$? report="runtime unavailable" entry
  finish_phase
  if (( status != 0 && DEPLOY_LOCKED == 1 )); then
    if [[ -n "$PROJECT_NAME" && -f "$STATE_DIR/deploy-state.py" ]]; then
      report="$(timeout -k 2s 20s python3 "$STATE_DIR/deploy-state.py" report "$PROJECT_NAME" "$DEPLOYED_SHA" "$CURRENT_SHA" \
        | sed -n '/^\[deploy\] runtime /p')" || report="runtime unavailable"
    fi
    log "FAILED phase=$DEPLOY_PHASE exit=$status" >&2
    printf '%s\n' "$report" >&2
    printf -v entry '%s sha=%s phase=%s exit=%s elapsed_s=%s\n%s' \
      "$(date -u +%FT%TZ)" "$DEPLOY_SHA" "$DEPLOY_PHASE" "$status" "$((SECONDS - PHASE_STARTED))" "$report"
    rewrite_failure_journal "$entry" 2>/dev/null || true
  fi
  [[ -z "$STATE_DIR" ]] || rm -rf -- "$STATE_DIR"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

[[ "$DEPLOY_PHASE_BUDGET_SECONDS" =~ ^(0|[1-9][0-9]{0,4})$ ]] || fail "Invalid deploy phase budget."
DEPLOY_STOP_AT=0
if (( DEPLOY_PHASE_BUDGET_SECONDS )); then
  DEPLOY_STOP_AT=$((EPOCHSECONDS + DEPLOY_PHASE_BUDGET_SECONDS))
fi
export DEPLOY_STOP_AT

[[ $# -le 2 && ( -z "$DEPLOY_MODE" || "$DEPLOY_MODE" == "--recover-blue-green" ) ]] \
  || fail "Expected a release SHA and optional --recover-blue-green."
[[ "$DEPLOY_SHA" =~ ^[0-9a-f]{40}$ ]] || fail "Expected a full 40-character lowercase commit SHA."
[[ -d "$PROJECT_DIR/.git" ]] || fail "Project directory is missing its .git repository: $PROJECT_DIR"
cd "$PROJECT_DIR"
[[ "$(git rev-parse --show-toplevel)" == "$PROJECT_DIR" ]] || fail "Git root does not match the configured production directory."
[[ "$(git remote get-url origin)" == "https://github.com/yevgmaksimovvv/topsbottg.git" ]] || fail "Unexpected origin URL."

start_phase lock
exec 9>"$PROJECT_DIR/.deploy.lock"
flock -n -E 75 9 || {
  lock_status=$?
  (( lock_status == 75 )) || fail "Could not acquire the deployment lock."
  log "ERROR: phase=$DEPLOY_PHASE Another production deployment is active; this attempt made no changes." >&2
  exit "$lock_status"
}
DEPLOY_LOCKED=1
mode_file="$PROJECT_DIR/.deploy/bluegreen.enabled"
if [[ "$DEPLOY_MODE" == "--recover-blue-green" ]]; then
  [[ -f "$mode_file" && ! -L "$mode_file" && "$(<"$mode_file")" == "enabled" ]] \
    || fail "API recovery requires an existing Blue-Green deployment."
fi
if [[ -e "$FAILURE_LOG" || -L "$FAILURE_LOG" ]]; then
  rewrite_failure_journal 2>/dev/null || fail "Could not safely limit the existing failure journal."
fi
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  fail "Tracked production files have local modifications. Resolve them before deploying."
fi

check_latest_main() {
  local latest_main
  timeout -k 5s 60s git fetch --quiet origin main || fail "Could not fetch origin/main."
  latest_main="$(git rev-parse refs/remotes/origin/main)"
  [[ "$latest_main" == "$DEPLOY_SHA" ]] || fail "Refusing stale deploy: requested $DEPLOY_SHA, current origin/main is $latest_main."
}

start_phase sha-validation
log "Checking requested SHA is still the latest main commit."
check_latest_main
git cat-file -e "$DEPLOY_SHA^{commit}" || fail "Requested SHA is not a commit in this repository."
CURRENT_SHA="$(git rev-parse HEAD)"
git merge-base --is-ancestor "$CURRENT_SHA" "$DEPLOY_SHA" || fail "Requested SHA is not a fast-forward from current production HEAD."

start_phase compose-project-discovery
STATE_DIR="$(mktemp -d)"
# CI transfers only this bootstrap; load its helper from the validated commit, never from a mutable path.
git show "$DEPLOY_SHA:scripts/deploy-state.py" >"$STATE_DIR/deploy-state.py"
current_compose=(docker compose --project-directory "$PROJECT_DIR" --env-file "$PROJECT_DIR/.env"
  --file "$PROJECT_DIR/docker-compose.yml")
timeout -k 5s 30s "${current_compose[@]}" config --format json >"$STATE_DIR/current.json" 2>/dev/null \
  || fail "Unable to resolve the existing production Compose project configuration."
PROJECT_NAME="$(python3 -c 'import json, sys; print(json.load(sys.stdin)["name"])' <"$STATE_DIR/current.json" 2>/dev/null)" \
  || fail "Compose did not report the existing production project name."
[[ "$PROJECT_NAME" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail "Invalid existing production Compose project name."

read_revision() {
  local value
  [[ ! -e "$1" && ! -L "$1" ]] && return 0
  [[ -f "$1" && ! -L "$1" ]] || return 1
  value="$(<"$1")"
  [[ "$value" =~ ^[0-9a-f]{40}$ ]] || return 1
  printf '%s\n' "$value"
}
DEPLOYED_SHA="$(read_revision .deployed-sha)" || log "WARNING: invalid deployed SHA marker."
previous_sha="$(read_revision .previous-deployed-sha)" || log "WARNING: invalid previous deployed SHA marker."
[[ -n "$DEPLOYED_SHA" ]] || previous_sha=""
if [[ -e .deploy-in-progress || -L .deploy-in-progress ]]; then
  log "A previous deployment did not finish. Checking actual runtime before continuing from main."
fi
python3 "$STATE_DIR/deploy-state.py" report "$PROJECT_NAME" "$DEPLOYED_SHA" "$CURRENT_SHA" \
  || fail "Unable to inspect the existing production Compose project."

start_phase release-worktree
mkdir -p -- "$RELEASE_ROOT"
RELEASE_ROOT="$(cd -- "$RELEASE_ROOT" && pwd -P)"
RELEASE_DIR="$RELEASE_ROOT/$DEPLOY_SHA"
if [[ ! -e "$RELEASE_DIR" && ! -L "$RELEASE_DIR" ]]; then
  log "Preparing an isolated release worktree for $DEPLOY_SHA."
  git worktree add --detach "$RELEASE_DIR" "$DEPLOY_SHA"
else
  log "Reusing isolated release worktree for $DEPLOY_SHA."
fi
python3 "$STATE_DIR/deploy-state.py" worktree "$RELEASE_DIR" \
  || fail "Release path must be a clean detached worktree at the requested SHA."

override="$STATE_DIR/revision.yml"
cat >"$override" <<EOF
services:
  app:
    labels:
      org.opencontainers.image.revision: "$DEPLOY_SHA"
  nginx:
    labels:
      org.opencontainers.image.revision: "$DEPLOY_SHA"
EOF
release_compose=(docker compose --project-name "$PROJECT_NAME" --project-directory "$RELEASE_DIR"
  --env-file "$PROJECT_DIR/.env" --file "$RELEASE_DIR/docker-compose.yml" --file "$override")

start_phase compose-validation
log "Validating Docker Compose configuration from the isolated release."
timeout -k 5s 30s "${release_compose[@]}" config --format json >"$STATE_DIR/candidate.json" 2>/dev/null \
  || fail "Unable to resolve the release Compose configuration."

check_postgres_config() {
  if ! timeout -k 5s 30s "${release_compose[@]}" config --hash postgres >"$STATE_DIR/postgres.hash" 2>/dev/null \
    || ! python3 "$STATE_DIR/deploy-state.py" postgres "$PROJECT_NAME" "$STATE_DIR/current.json" \
      "$STATE_DIR/candidate.json" "$STATE_DIR/postgres.hash"; then
    fail "PostgreSQL Compose configuration differs or could not be verified. Manual PostgreSQL operation required before deploy."
  fi
}

start_phase postgres-configuration
check_postgres_config
start_phase postgres-readiness
log "Checking PostgreSQL readiness."
# The environment variables are expanded inside the postgres container.
# shellcheck disable=SC2016
timeout -k 5s 20s "${current_compose[@]}" exec -T postgres sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  >/dev/null 2>&1 || fail "PostgreSQL readiness check failed."

start_phase backup
log "Creating a database backup before any code update or migration."
# The installed backup has its own lock, dump and validation deadlines. Let it finish
# under the deploy lock instead of interrupting its shell while a nested timeout runs.
backup_output="$(./scripts/backup.sh 2>/dev/null)" || fail "Backup script failed; migration and deploy were not started."
backup_path="$(printf '%s\n' "$backup_output" | sed -n 's/^Backup completed: //p' | tail -n 1)"
[[ -n "$backup_path" && -s "$backup_path" ]] || fail "Backup script did not produce a non-empty database backup."
log "Verified non-empty database backup."

start_phase frontend-permissions
frontend_dir="$RELEASE_DIR/frontend"
[[ -d "$frontend_dir" ]] || fail "Release frontend directory is missing."
log "Making only the release frontend readable by the Nginx container."
chmod -R a+rX -- "$frontend_dir"
[[ -f "$frontend_dir/index.html" && -r "$frontend_dir/index.html" ]] \
  || fail "Release frontend index.html is missing or unreadable."
js_file="$(find "$frontend_dir" -type f \( -name '*.js' -o -name '*.mjs' \) -print -quit)"
[[ -n "$js_file" && -r "$js_file" ]] || fail "Release frontend has no readable JavaScript module."
unreadable_file="$(find "$frontend_dir" -type f ! -perm -o+r -print -quit)"
unsearchable_dir="$(find "$frontend_dir" -type d ! -perm -o+rx -print -quit)"
[[ -z "$unreadable_file" && -z "$unsearchable_dir" ]] \
  || fail "Release frontend permissions do not allow the Nginx user to read static assets."

write_marker() {
  local target="$1" value="$2" tmp
  tmp="$(mktemp "$PROJECT_DIR/.deploy-marker.XXXXXXXX")"
  if ! printf '%s\n' "$value" >"$tmp" || ! mv -fT -- "$tmp" "$target"; then
    rm -f -- "$tmp"
    return 1
  fi
}

cleanup_mode=cleanup
if [[ -f "$mode_file" && ! -L "$mode_file" && "$(<"$mode_file")" == "enabled" ]]; then
  cleanup_mode=cleanup-split
  start_phase blue-green
  bluegreen_args=("$PROJECT_NAME" "$RELEASE_DIR")
  if [[ "$DEPLOY_MODE" == "--recover-blue-green" ]]; then
    start_phase blue-green-api-recovery
    bluegreen_args+=("$DEPLOY_MODE")
  fi
  check_postgres_config
  check_latest_main
  write_marker .deploy-in-progress "$DEPLOY_SHA"
  python3 -B "$RELEASE_DIR/scripts/deploy-bluegreen.py" "${bluegreen_args[@]}" || {
    status=$?
    (( status != 76 )) || exit 76
    fail "Blue-green deployment failed. Check the serving slot and background services."
  }
elif [[ -n "$DEPLOY_MODE" || -e "$mode_file" || -L "$mode_file" || -e "$PROJECT_DIR/.deploy/bluegreen/current.conf" ]]; then
  fail "Ambiguous deployment mode. Confirm the active route before switching modes."
else
  python3 "$STATE_DIR/deploy-state.py" legacy "$PROJECT_NAME" \
    || fail "Could not exclude running split roles. Check active services before starting app."
  start_phase app-build
  log "Building app image from the isolated release."
  timeout -k 5s "$COMPOSE_TIMEOUT_SECONDS"s "${release_compose[@]}" build app >/dev/null 2>&1 \
    || fail "App build failed."

  start_phase postgres-configuration
  check_postgres_config
  start_phase sha-revalidation
  check_latest_main
  start_phase app-replacement-and-health
  write_marker .deploy-in-progress "$DEPLOY_SHA"
  log "Replacing the app container and waiting for health; this Compose project runs one app/polling instance."
  timeout -k 5s "$COMPOSE_TIMEOUT_SECONDS"s "${release_compose[@]}" \
    up -d --no-deps --no-build --scale app=1 --wait --wait-timeout "$HEALTH_TIMEOUT_SECONDS" app >/dev/null 2>&1 \
    || fail "App replacement or health check failed."
  verify_runtime() {
    python3 "$STATE_DIR/deploy-state.py" verify "$PROJECT_NAME" "$STATE_DIR/candidate.json" \
      "$RELEASE_DIR" "$DEPLOY_SHA" "$@" || fail "Runtime project, revision, health or bind mounts do not match the release ($*)."
  }
  verify_runtime app

  start_phase alembic-verification
  log "Verifying Alembic reached head."
  timeout -k 5s 30s "${release_compose[@]}" exec -T app alembic current 2>/dev/null \
    | grep '(head)' >/dev/null || fail "Alembic is not at head. Do not run downgrade automatically."

  log "Recreating only the Compose nginx service after the new app passed health checks."
  start_phase nginx-recreate
  timeout -k 5s 90s "${release_compose[@]}" up -d --no-deps --force-recreate --wait \
    --wait-timeout "$HEALTH_TIMEOUT_SECONDS" nginx >/dev/null 2>&1 || fail "Nginx replacement or health check failed."

  start_phase endpoint-verification
  app_domain="$(sed -n 's/^APP_DOMAIN=//p' .env | tail -n 1 | tr -d '\r"' | sed "s/^'//; s/'$//")"
  [[ -n "$app_domain" ]] || fail "APP_DOMAIN is missing from production .env."
  base_url="http://127.0.0.1:18080"
  log "Checking app and Mini App through local Nginx."
  endpoint_deadline=$((SECONDS + 60))
  endpoint_body="$STATE_DIR/endpoint-body"
  endpoint_headers="$STATE_DIR/endpoint-headers"
  endpoint_error="$STATE_DIR/endpoint-error"
  check_endpoint() {
    local url="$1" attempt=0 http_code curl_exit request_timeout remaining
    while (( attempt < 5 && SECONDS < endpoint_deadline )); do
      ((attempt += 1))
      remaining=$((endpoint_deadline - SECONDS))
      request_timeout=$((remaining < 5 ? remaining : 5))
      : >"$endpoint_body"
      : >"$endpoint_headers"
      : >"$endpoint_error"
      if http_code="$(curl --noproxy '*' --http1.1 --silent --show-error \
        --connect-timeout 3 --max-time "$request_timeout" -o "$endpoint_body" -D "$endpoint_headers" \
        -w '%{http_code}' -H "Host: $app_domain" "$url" 2>"$endpoint_error")"; then
        curl_exit=0
      else
        curl_exit=$?
      fi

      if (( curl_exit == 0 )) && [[ "$http_code" == 200 ]]; then
        return 0
      fi

      if (( curl_exit != 0 )); then
        case "$curl_exit" in
          7|28|52|56) ;;
          *) fail "Endpoint failed: URL=$url HTTP=${http_code:-000} curl_exit=$curl_exit." ;;
        esac
      elif [[ "$http_code" != 502 && "$http_code" != 503 && "$http_code" != 504 ]]; then
        fail "Endpoint failed: URL=$url HTTP=${http_code:-000} curl_exit=0."
      fi

      log "Transient endpoint failure: URL=$url HTTP=${http_code:-000} curl_exit=$curl_exit attempt=$attempt/5."
      if (( attempt < 5 && SECONDS < endpoint_deadline )); then
        remaining=$((endpoint_deadline - SECONDS))
        sleep "$((remaining < 2 ? remaining : 2))"
      fi
    done
    fail "Endpoint failed after bounded retries: URL=$url HTTP=${http_code:-000} curl_exit=${curl_exit:-0}."
  }

  check_endpoint "$base_url/healthz"
  check_endpoint "$base_url/miniapp/"
  html="$(cat "$endpoint_body")"
  check_endpoint "$base_url/miniapp/styles.css"
  js_path="$(printf '%s' "$html" | grep -Eo 'src="/miniapp/[^" ]+\.js([?][^" ]*)?"' \
    | sed -n '1{s/^src="//; s/"$//; p;}')" || fail "Mini App HTML did not reference a JavaScript module."
  check_endpoint "$base_url$js_path"
  grep -Eiq '^Content-Type: (application|text)/javascript([;[:space:]]|$)' "$endpoint_headers" \
    || fail "Endpoint failed: URL=$base_url$js_path HTTP=200 curl_exit=0; invalid JavaScript MIME type."
  grep -Eiq '^X-Content-Type-Options: nosniff[[:space:]]*$' "$endpoint_headers" \
    || fail "Endpoint failed: URL=$base_url$js_path HTTP=200 curl_exit=0; missing nosniff."

  start_phase runtime-verification
  verify_runtime app nginx

fi

start_phase publish-release
log "Fast-forwarding the production checkout after both services and endpoints passed health checks."
git merge --ff-only "$DEPLOY_SHA"

if [[ -n "$DEPLOYED_SHA" && "$DEPLOYED_SHA" != "$DEPLOY_SHA" ]]; then
  previous_sha="$DEPLOYED_SHA"
  write_marker .previous-deployed-sha "$previous_sha"
fi
write_marker .deployed-sha "$DEPLOY_SHA"
DEPLOYED_SHA="$DEPLOY_SHA"
rm -f -- .deploy-in-progress

# The revision is committed. A depleted budget may skip best-effort retention cleanup.
if (( DEPLOY_STOP_AT && EPOCHSECONDS >= DEPLOY_STOP_AT )); then
  log "WARNING: skipping release cleanup after the deploy phase budget was exhausted." >&2
  log "SUCCESS: deployed $DEPLOY_SHA"
  exit 0
fi
start_phase release-cleanup
if [[ -z "$previous_sha" ]]; then
  log "WARNING: skipping release cleanup until a previous successful release is recorded." >&2
elif ! python3 "$STATE_DIR/deploy-state.py" "$cleanup_mode" "$PROJECT_NAME" "$RELEASE_ROOT" "$DEPLOY_SHA" "$previous_sha"; then
  log "WARNING: release worktree cleanup skipped or stopped; container references or worktree state could not be verified." >&2
fi
log "SUCCESS: deployed $DEPLOY_SHA"
