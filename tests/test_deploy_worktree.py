import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_deploy_script import DEPLOY_STATE, _git


@pytest.fixture
def repo_and_release(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-b", "main")
    _git(project, "config", "user.name", "Deploy test")
    _git(project, "config", "user.email", "deploy@example.invalid")
    _git(project, "commit", "--allow-empty", "-m", "Release")
    sha = _git(project, "rev-parse", "HEAD")
    return project, tmp_path / "releases" / sha


@pytest.fixture(params=["native", "force-legacy"])
def git_env(tmp_path, request):
    env = os.environ.copy()
    if request.param == "force-legacy":
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        git = bin_dir / "git"
        native = shutil.which("git")
        git.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "if sys.argv[1:] == ['worktree', 'list', '--porcelain', '-z']:\n"
            "    print(\"error: unknown switch `z'\", file=sys.stderr)\n"
            "    sys.exit(129)\n"
            f"os.execv({native!r}, [{native!r}, *sys.argv[1:]])\n"
        )
        git.chmod(0o755)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    return env


def _check(project, release, env):
    return subprocess.run(
        [sys.executable, str(DEPLOY_STATE), "worktree", str(release)],
        cwd=project, env=env, text=True, capture_output=True, timeout=15,
    )


@pytest.mark.parametrize(
    ("condition", "diagnostic"),
    [("clean", ""), ("dirty", "local files"), ("locked", "locked"), ("attached", "not detached"),
     ("different-head", "not detached")],
)
def test_linked_worktree_verification(repo_and_release, git_env, condition, diagnostic):
    project, release = repo_and_release
    if condition == "attached":
        _git(project, "worktree", "add", "-b", "other", str(release), release.name)
    else:
        _git(project, "worktree", "add", "--detach", str(release), release.name)
    if condition == "dirty":
        (release / "SYNTHETIC_SECRET_FILENAME").touch()
    elif condition == "locked":
        reason = "SYNTHETIC_SECRET_REASON\n\nworktree fake\ndetached"
        _git(project, "worktree", "lock", "--reason", reason, str(release))
    elif condition == "different-head":
        _git(release, "commit", "--allow-empty", "-m", "Different release")

    result = _check(project, release, git_env)
    if diagnostic:
        assert result.returncode == 1
        assert diagnostic in result.stderr
        assert "SYNTHETIC_SECRET_" not in result.stderr + result.stdout
        assert str(release) not in result.stderr + result.stdout
    else:
        assert result.returncode == 0, result.stderr + result.stdout


def test_relative_worktree_links_must_agree(repo_and_release, tmp_path):
    project, release = repo_and_release
    _git(project, "config", "worktree.useRelativePaths", "true")
    _git(project, "worktree", "add", "--detach", str(release), release.name)
    gitfile = release / ".git"
    if Path(gitfile.read_text().removeprefix("gitdir: ").removesuffix("\n")).is_absolute():
        pytest.skip("Git lacks relative worktree paths")
    admin = Path(_git(release, "rev-parse", "--absolute-git-dir"))
    backlink = admin / "gitdir"
    assert not Path(backlink.read_text().removesuffix("\n")).is_absolute()
    result = _check(project, release, os.environ)
    assert result.returncode == 0, result.stderr + result.stdout

    other = tmp_path / "other" / release.name
    _git(project, "worktree", "add", "--detach", str(other), release.name)
    other_admin = Path(_git(other, "rev-parse", "--absolute-git-dir"))
    forward_link = gitfile.read_text()
    gitfile.write_text(f"gitdir: {os.path.relpath(other_admin, release)}\n")
    result = _check(project, release, os.environ)
    assert result.returncode == 1
    assert "links do not match" in result.stderr

    gitfile.write_text(forward_link)
    backlink.write_text(os.path.relpath(other / ".git", admin) + "\n")
    result = _check(project, release, os.environ)
    assert result.returncode == 1
    assert "ambiguous worktree list" in result.stderr


def test_rejects_foreign_checkout_at_registered_path(repo_and_release, git_env, tmp_path):
    project, release = repo_and_release
    _git(project, "worktree", "add", "--detach", str(release), release.name)
    foreign = tmp_path / "foreign"
    _git(project, "clone", "--quiet", str(project), str(foreign))
    _git(foreign, "worktree", "add", "--detach", str(tmp_path / "foreign-release"), release.name)
    foreign_admin = Path(_git(tmp_path / "foreign-release", "rev-parse", "--absolute-git-dir"))
    (release / ".git").write_text(f"gitdir: {foreign_admin}\n")
    # Match the reverse link to expose whether the checker verifies the common Git directory.
    (foreign_admin / "gitdir").write_text(f"{release / '.git'}\n")
    result = _check(project, release, git_env)
    assert result.returncode == 1
    assert "links do not match" in result.stderr
    assert str(release) not in result.stderr + result.stdout


def test_rejects_unregistered_checkout_even_with_injected_porcelain_record(repo_and_release, git_env, tmp_path):
    project, release = repo_and_release
    release.parent.mkdir()
    _git(project, "clone", "--quiet", str(project), str(release))
    _git(release, "checkout", "--detach", release.name)
    injected = tmp_path / f"outer\n\nworktree {release}\nHEAD {release.name}\ndetached\n\ntrailer"
    _git(project, "worktree", "add", "--detach", str(injected), release.name)

    result = _check(project, release, git_env)
    assert result.returncode == 1
    assert "missing from this repository's worktree registry" in result.stderr
    assert str(release) not in result.stderr + result.stdout


def test_release_root_can_contain_newlines(repo_and_release, git_env, tmp_path):
    project, release = repo_and_release
    release = tmp_path / "releases\ncontains spaces" / release.name
    _git(project, "worktree", "add", "--detach", str(release), release.name)
    result = _check(project, release, git_env)
    assert result.returncode == 0, result.stderr + result.stdout


def test_cleanup_removes_only_registered_unlocked_worktree(repo_and_release, git_env, tmp_path):
    project, unused = repo_and_release
    _git(project, "worktree", "add", "--detach", str(unused), unused.name)
    _git(project, "commit", "--allow-empty", "-m", "Locked release")
    locked = unused.parent / _git(project, "rev-parse", "HEAD")
    _git(project, "worktree", "add", "--detach", str(locked), locked.name)
    _git(project, "worktree", "lock", "--reason", "SYNTHETIC_SECRET_LOCK", str(locked))
    unregistered = unused.parent / ("3" * 40)
    unregistered.mkdir()

    active = "1" * 40
    containers = [
        {
            "Id": service, "State": {"Running": True}, "Mounts": [],
            "Config": {"Labels": {
                "com.docker.compose.project": "test", "com.docker.compose.service": service,
                "org.opencontainers.image.revision": active, "com.docker.compose.project.working_dir": str(project),
                "com.docker.compose.project.config_files": str(project / "docker-compose.yml"),
            }},
        }
        for service in ("app", "nginx")
    ]
    bin_dir = tmp_path / "docker-bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"print('app\\nnginx' if sys.argv[1] == 'ps' else json.dumps({containers!r}))\n"
    )
    docker.chmod(0o755)
    result = subprocess.run(
        [sys.executable, str(DEPLOY_STATE), "cleanup", "test", str(unused.parent), active, "2" * 40],
        cwd=project, env=git_env | {"PATH": f"{bin_dir}{os.pathsep}{git_env['PATH']}"},
        text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert not unused.exists()
    assert locked.is_dir()
    assert unregistered.is_dir()
    assert "SYNTHETIC_SECRET_LOCK" not in result.stderr + result.stdout


def test_other_git_failure_does_not_trigger_legacy_fallback(repo_and_release, tmp_path):
    project, release = repo_and_release
    _git(project, "worktree", "add", "--detach", str(release), release.name)
    fake_git = tmp_path / "git"
    fake_git.write_text("#!/bin/sh\necho 'fatal: SYNTHETIC_SECRET_ERROR' >&2\nexit 128\n")
    fake_git.chmod(0o755)
    result = _check(project, release, os.environ | {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"})
    assert result.returncode == 1
    assert "Git could not list its worktrees" in result.stderr
    assert "SYNTHETIC_SECRET_ERROR" not in result.stderr + result.stdout
