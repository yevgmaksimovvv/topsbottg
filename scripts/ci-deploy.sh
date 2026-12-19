#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_SHA="${1:-}"
REMOTE_RUN_ID="${GITHUB_RUN_ID:-}"
REMOTE_RUN_ATTEMPT="${GITHUB_RUN_ATTEMPT:-1}"

[[ "$DEPLOY_SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "A full commit SHA is required." >&2; exit 2; }
[[ "$REMOTE_RUN_ID" =~ ^[0-9]+$ && "$REMOTE_RUN_ATTEMPT" =~ ^[0-9]+$ ]] || {
  echo "GitHub Actions run identifiers are missing or invalid." >&2
  exit 2
}
: "${DEPLOY_HOST:?DEPLOY_HOST is required}"
: "${DEPLOY_PORT:?DEPLOY_PORT is required}"
: "${DEPLOY_USER:?DEPLOY_USER is required}"
: "${DEPLOY_KNOWN_HOSTS:?DEPLOY_KNOWN_HOSTS is required}"
: "${SSH_PRIVATE_KEY:?SSH_PRIVATE_KEY is required}"
if [[ ! "$DEPLOY_PORT" =~ ^[0-9]{1,5}$ ]]; then
  echo "DEPLOY_PORT must be between 1 and 65535." >&2
  exit 2
fi
port_number=$((10#$DEPLOY_PORT))
if (( port_number < 1 || port_number > 65535 )); then
  echo "DEPLOY_PORT must be between 1 and 65535." >&2
  exit 2
fi

key_file="$(mktemp)"
known_hosts_file="$(mktemp)"
remote_script=".topsbottg-deploy-${REMOTE_RUN_ID}-${REMOTE_RUN_ATTEMPT}.sh"
cleanup() { rm -f "$key_file" "$known_hosts_file"; }
trap cleanup EXIT
umask 077
printf '%s\n' "$SSH_PRIVATE_KEY" > "$key_file"
printf '%s\n' "$DEPLOY_KNOWN_HOSTS" > "$known_hosts_file"
chmod 600 "$key_file" "$known_hosts_file"

ssh_options=(
  -i "$key_file"
  -o BatchMode=yes
  -o IdentitiesOnly=yes
  -o StrictHostKeyChecking=yes
  -o "UserKnownHostsFile=$known_hosts_file"
  -o ConnectTimeout=15
  -o ServerAliveInterval=15
  -o ServerAliveCountMax=3
)
target="$DEPLOY_USER@$DEPLOY_HOST"
echo "Transferring deploy script from CI-verified commit $DEPLOY_SHA."
copy_started=$SECONDS
timeout -k 5s 90s scp -q "${ssh_options[@]}" -P "$DEPLOY_PORT" \
  "$SCRIPT_DIR/deploy-production.sh" "$target:$remote_script"
echo "Deploy script transferred in $((SECONDS - copy_started))s."

echo "Starting production deploy for $DEPLOY_SHA (host phase budget 75m; SSH limit 88m)."
deploy_started=$SECONDS
deploy_status=0
timeout -k 5s 88m ssh "${ssh_options[@]}" -p "$DEPLOY_PORT" "$target" \
  "bash -s -- '$remote_script' '$DEPLOY_SHA'" <<'REMOTE_SCRIPT' || deploy_status=$?
set +e
umask 077
# Preserve the host watchdog and deploy journal even if sshd closes the channel.
trap '' HUP
log_file="$(mktemp)" || exit 1
trap 'rm -f -- "$log_file" "$1"' EXIT
chmod 700 -- "$1" || exit 1
DEPLOY_PHASE_BUDGET_SECONDS=4500 bash "$1" "$2" </dev/null >"$log_file" 2>&1
deploy_status=$?
cat -- "$log_file" || exit 255
exit "$deploy_status"
REMOTE_SCRIPT
elapsed=$((SECONDS - deploy_started))
case "$deploy_status" in
  0) echo "Production deploy completed for $DEPLOY_SHA in ${elapsed}s." ;;
  76) echo "Production deploy stopped at a phase boundary after ${elapsed}s; check the host failure journal and live route." >&2 ;;
  75) echo "Production deploy blocked after ${elapsed}s: another host deployment holds the lock." >&2 ;;
  124|137|129|130|141|143|255)
    echo "Production deploy outcome unknown after ${elapsed}s (exit $deploy_status). Check the host lock, release markers and live route before retrying." >&2 ;;
  *) echo "Production deploy failed after ${elapsed}s (exit $deploy_status). Check the host failure journal and live route before retrying." >&2 ;;
esac
exit "$deploy_status"
