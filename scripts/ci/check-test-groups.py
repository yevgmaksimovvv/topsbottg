"""Reject missing or duplicate test IDs before running the split CI suites."""

import subprocess
import sys
from collections import Counter


def collect(*command: str) -> Counter[str]:
    output = subprocess.check_output([*command, "--collect-only"], text=True)
    tests = Counter(line for line in output.splitlines() if line.startswith("tests/") and "::" in line)
    if not tests:
        raise SystemExit(f"No test IDs collected for {command}")
    return tests


def check(suite: str) -> None:
    pytest = ("uv", "run", "--locked", "python", "-m", "pytest", "-q")
    if suite == "python":
        expected = collect(*pytest, "-m", "not postgres")
        groups = ("app", "deploy", "backup")
    elif suite == "package":
        expected = collect(*pytest, "tests/test_bluegreen_deploy.py")
        groups = ("switch", "package")
    else:
        raise SystemExit(f"Unknown suite: {suite}")

    actual: Counter[str] = Counter()
    for group in groups:
        tests = collect("bash", "scripts/ci/test-group.sh", group)
        print(f"{group}: {tests.total()} tests")
        actual.update(tests)
    if expected != actual:
        raise SystemExit(f"Missing: {expected - actual}\nExtra: {actual - expected}")


if __name__ == "__main__":
    check(sys.argv[1])
