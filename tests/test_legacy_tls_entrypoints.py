import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="requires POSIX pseudoterminals")
@pytest.mark.parametrize(
    "script_name",
    [
        "prod-bootstrap.sh",
        "issue-letsencrypt-cert.sh",
        "renew-letsencrypt-cert.sh",
        "generate-local-certs.sh",
    ],
)
@pytest.mark.parametrize(
    ("terminal_stream", "allow", "expected_status"),
    [
        ("stdin", None, 1),
        ("stdout", None, 1),
        ("stderr", None, 1),
        (None, None, 42),
        ("stdin", "1", 42),
    ],
)
def test_legacy_tls_entrypoint_checks_terminal_before_loading_env(
    tmp_path: Path, script_name: str, terminal_stream: str | None, allow: str | None, expected_status: int
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = shutil.copyfile(SCRIPTS / script_name, scripts / script_name)

    # Stop inside the synthetic .env before any operational commands.
    (tmp_path / ".env").write_text("exit 42\n")
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "dirname").symlink_to("/usr/bin/dirname")
    env = {"PATH": str(tools)}
    if allow is not None:
        env["TOPSBOT_ALLOW_LEGACY_TLS"] = allow

    streams = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    master, slave = os.openpty()
    try:
        if terminal_stream is not None:
            streams[terminal_stream] = slave
        result = subprocess.run(
            ["/bin/bash", str(script)], cwd=tmp_path, env=env, **streams, timeout=5, check=False
        )
    finally:
        os.close(slave)
        os.close(master)

    assert result.returncode == expected_status, result.stderr
    if expected_status == 1 and terminal_stream != "stderr":
        assert b"Legacy entry point blocked in a terminal" in result.stderr
