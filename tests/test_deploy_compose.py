"""Opt-in real Compose integration. Use an isolated Linux Docker host with loopback port 18080 free."""

import os
import shutil
import subprocess
from uuid import uuid4

import pytest
from test_deploy_script import DEPLOY_SCRIPT, DEPLOY_STATE, ROOT, _git, _production_checkout, _release_root

COMPOSE = """services:
  postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_DB: deploy_test
      POSTGRES_USER: deploy_test
      POSTGRES_PASSWORD: synthetic
    volumes: [postgres_data:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD", "pg_isready", "-U", "deploy_test", "-d", "deploy_test"]
      interval: 1s
      timeout: 1s
      retries: 20
  app:
    build: .
    healthcheck:
      test: ["CMD", "wget", "-qO", "/dev/null", "http://127.0.0.1/healthz"]
      interval: 1s
      timeout: 1s
      retries: 3
  nginx:
    image: nginx:1.27-alpine
    ports: ["127.0.0.1:18080:80"]
    volumes:
      - ./nginx.conf:/etc/nginx/conf.d/default.conf:ro
      - ./frontend:/usr/share/nginx/html/miniapp:ro
volumes:
  postgres_data:
"""


@pytest.mark.skipif(os.environ.get("TOPSBOT_DEPLOY_COMPOSE_TEST") != "1", reason="requires isolated Linux Docker")
def test_real_compose_deploy_recovery_and_postgres_guard(tmp_path):
    project, _, fake_bin = _production_checkout(tmp_path)
    # Keep only the git fetch harness for synthetic main; Docker, curl and backup are real.
    (fake_bin / "docker").unlink()
    (fake_bin / "curl").unlink()
    name = "topsbot74-" + uuid4().hex[:12]
    (project / ".env").write_text(f"APP_DOMAIN=deploy.example.invalid\nCOMPOSE_PROJECT_NAME={name}\n")
    (project / "docker-compose.yml").write_text(COMPOSE)
    (project / "Dockerfile").write_text(
        "FROM nginx:1.27-alpine\n"
        "RUN echo ok > /usr/share/nginx/html/healthz && "
        "printf '#!/bin/sh\\necho synthetic_migration_head \\(head\\)\\n' > /usr/local/bin/alembic && "
        "chmod +x /usr/local/bin/alembic\n"
    )
    (project / "nginx.conf").write_text(
        "server { listen 80; root /usr/share/nginx/html;\n"
        "add_header X-Content-Type-Options nosniff always;\n"
        "location = /healthz { proxy_pass http://app/healthz; }\n}\n"
    )
    frontend = project / "frontend"
    (frontend / "index.html").write_text('<script type="module" src="/miniapp/app.js"></script>\n')
    (frontend / "styles.css").write_text("body {}\n")
    backup_scripts = []
    for script in sorted((ROOT / "scripts").glob("backup*.sh")):
        target = project / "scripts" / script.name
        shutil.copy2(script, target)
        backup_scripts.append(str(target.relative_to(project)))
    _git(project, "add", "Dockerfile", "docker-compose.yml", "nginx.conf", "frontend", *backup_scripts)
    _git(project, "commit", "-m", "Legacy synthetic Compose checkout")
    old_sha = _git(project, "rev-parse", "HEAD")
    (project / ".deployed-sha").write_text(old_sha + "\n")

    def compose(*args, **kwargs):
        return subprocess.run(
            ["docker", "compose", "--project-name", name, *args],
            cwd=project, check=True, capture_output=True, timeout=100, **kwargs,
        ).stdout

    def commit(*files):
        _git(project, "add", *files)
        _git(project, "commit", "-m", "Synthetic release")
        return _git(project, "rev-parse", "HEAD")

    def deploy(sha):
        _git(project, "update-ref", "refs/remotes/origin/main", sha)
        return subprocess.run(
            ["bash", str(DEPLOY_SCRIPT), sha], timeout=160, capture_output=True, text=True,
            env=os.environ | {
                "PROJECT_DIR": str(project),
                "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                "WORKTREE_MODE_LOG": str(tmp_path / "worktree-modes.log"),
                "DOCKER_CALL_LOG": str(tmp_path / "docker.log"),
                "HEALTH_TIMEOUT_SECONDS": "25",
            },
        )

    def psql(query, database="deploy_test"):
        return compose(
            "exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
            "-U", "deploy_test", "-d", database, "-c", query,
        )

    try:
        # Keep app startup ordered so the legacy Nginx can resolve its upstream.
        compose("up", "-d", "--wait", "--wait-timeout", "45", "postgres", "app")
        compose("up", "-d", "--no-deps", "--wait", "nginx")
        postgres_id = compose("ps", "-q", "postgres")
        pg_config_hash = compose("config", "--hash", "postgres").split()[1]
        assert pg_config_hash == subprocess.check_output([
            "docker", "inspect", "--format", '{{ index .Config.Labels "com.docker.compose.config-hash" }}',
            postgres_id.decode().strip(),
        ]).strip()
        psql("CREATE TABLE fixture (id integer primary key); INSERT INTO fixture VALUES (74);")

        shutil.copyfile(DEPLOY_STATE, project / "scripts" / "deploy-state.py")
        broken = frontend / "index.html"
        broken.write_text("<p>Missing script reference</p>\n")
        broken_sha = commit("scripts/deploy-state.py", "frontend/index.html")
        broken.write_text('<script type="module" src="/miniapp/app.js"></script>\n')
        recovered_sha = commit("frontend/index.html")
        (project / "docker-compose.yml").write_text(
            COMPOSE.replace("POSTGRES_PASSWORD: synthetic", "POSTGRES_PASSWORD: changed")
        )
        postgres_sha = commit("docker-compose.yml")
        _git(project, "checkout", "--detach", recovered_sha)
        postgres_resource_config = COMPOSE.replace(
            "  postgres_data:\n",
            f"  postgres_data:\n    name: {name}_migrated_data\n    labels: {{deployment-test: migrated}}\n"
            f"networks:\n  default:\n    name: {name}_migrated_network\n    attachable: true\n",
        )
        (project / "docker-compose.yml").write_text(postgres_resource_config)
        resources_sha = commit("docker-compose.yml")
        _git(project, "checkout", "--detach", old_sha)

        failed = deploy(broken_sha)
        assert failed.returncode != 0
        assert "Mini App HTML did not reference" in failed.stderr, failed.stdout + failed.stderr
        assert (project / ".deployed-sha").read_text().strip() == old_sha
        assert _git(project, "rev-parse", "HEAD") == old_sha
        assert _release_root(project).joinpath(broken_sha).is_dir()

        recovered = deploy(recovered_sha)
        assert recovered.returncode == 0, recovered.stdout + recovered.stderr
        assert "A previous deployment did not finish" in recovered.stdout
        assert (project / ".deployed-sha").read_text().strip() == recovered_sha
        assert _git(project, "rev-parse", "HEAD") == recovered_sha
        assert list(_release_root(project).iterdir()) == [_release_root(project) / recovered_sha]
        assert compose("ps", "-q", "postgres") == postgres_id
        assert len(compose("ps", "-q", "app").split()) == 1
        assert psql("SELECT id FROM fixture;") == b"74\n"

        backups = sorted((project / "backups").glob("*.dump"))
        assert len(backups) == 2
        psql("CREATE DATABASE restore_test;")
        compose(
            "exec", "-T", "postgres", "pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
            "-U", "deploy_test", "-d", "restore_test", input=backups[-1].read_bytes(),
        )
        assert psql("SELECT id FROM fixture;", "restore_test") == b"74\n"

        refused = deploy(postgres_sha)
        assert refused.returncode != 0
        assert "Manual PostgreSQL operation required" in refused.stderr
        assert "changed" not in refused.stderr
        assert compose("ps", "-q", "postgres") == postgres_id
        assert (project / ".deployed-sha").read_text().strip() == recovered_sha
        assert sorted((project / "backups").glob("*.dump")) == backups

        refused = deploy(resources_sha)
        assert refused.returncode != 0
        assert "Manual PostgreSQL operation required" in refused.stderr
        assert (project / ".deployed-sha").read_text().strip() == recovered_sha
        assert sorted((project / "backups").glob("*.dump")) == backups

        # Simulate the separately authorized resource change on a new named volume in this test project.
        operator_config = tmp_path / "postgres-maintenance.yml"
        operator_config.write_text(postgres_resource_config)
        compose(
            "--file", str(operator_config), "--project-directory", str(project), "up", "-d",
            "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "45", "postgres",
        )
        migrated_postgres_id = compose("ps", "-q", "postgres")
        assert migrated_postgres_id != postgres_id
        compose(
            "exec", "-T", "postgres", "pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
            "-U", "deploy_test", "-d", "deploy_test", input=backups[-1].read_bytes(),
        )
        assert psql("SELECT id FROM fixture;") == b"74\n"
        assert _git(project, "rev-parse", "HEAD") == recovered_sha
        assert (project / ".deployed-sha").read_text().strip() == recovered_sha

        applied = deploy(resources_sha)
        assert applied.returncode == 0, applied.stdout + applied.stderr
        assert (project / ".deployed-sha").read_text().strip() == resources_sha
        assert compose("ps", "-q", "postgres") == migrated_postgres_id
        assert psql("SELECT id FROM fixture;") == b"74\n"
    finally:
        compose("down", "--timeout", "5")
