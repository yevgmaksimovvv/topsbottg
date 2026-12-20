#!/usr/bin/env bash
set -euo pipefail

group=${1:?Expected a CI test group}
deploy=(tests/test_deploy_script.py tests/test_deploy_worktree.py)
backup=tests/test_offsite_backup.py
bluegreen=tests/test_bluegreen_deploy.py
switch="$bluegreen::test_switch[switch]"

# Use the same selectors for collection checks and execution.
case "$group" in
  app) files=("--ignore=$backup" "${deploy[@]/#/--ignore=}") ;;
  deploy) files=("${deploy[@]}") ;;
  backup) files=("$backup") ;;
  package) files=("$bluegreen" "--deselect=$switch") ;;
  switch) files=("$switch") ;;
  *) echo "Unknown CI test group: $group" >&2; exit 2 ;;
esac

args=(-q --durations=20 --durations-min=1)
if [[ $group == package || $group == switch ]]; then
  export TOPSBOT_BLUEGREEN_TEST=1
  exec uv run --locked python -m pytest "${args[@]}" -s "${files[@]}" "${@:2}"
fi

args+=(-m 'not postgres' "${files[@]}" "${@:2}")
if [[ ${2:-} == --collect-only ]]; then
  exec uv run --locked python -m pytest "${args[@]}"
fi

python=(uv run --locked --with pytest-cov==6.3.0 --with coverage==7.18.0 python)
status=0
if [[ $group == deploy ]]; then
  # The Docker stubs and release helpers run outside topsbottg. Avoid tracing each subprocess.
  "${python[@]}" -m coverage run --source=topsbottg --branch -m pytest "${args[@]}" || status=$?
else
  "${python[@]}" -m pytest "${args[@]}" --cov=topsbottg --cov-branch --cov-report= || status=$?
fi
mv .coverage "coverage-$group"
exit "$status"
