#!/usr/bin/env bash
set -euo pipefail

coverage=(uv run --locked --with coverage==7.18.0 python -m coverage)
for group in app deploy backup; do
  file="coverage-data/coverage-$group"
  # combine can ignore unreadable inputs. Require branch data from every job.
  uv run --locked --with coverage==7.18.0 python - "$file" <<'PY'
import sys
from coverage import CoverageData

data = CoverageData(basename=sys.argv[1])
data.read()
if not data.has_arcs() or not data.measured_files():
    sys.exit(f"Missing branch coverage in {sys.argv[1]}")
PY
  mv "$file" "coverage-data/.coverage.$group"
done
"${coverage[@]}" combine coverage-data
"${coverage[@]}" report -m
"${coverage[@]}" xml -o coverage.xml
