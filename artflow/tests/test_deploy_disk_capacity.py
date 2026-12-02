import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "project_bytes,docker_bytes,blocked",
    [
        ("10737418239", "21474836480", "project"),
        ("21474836480", "10737418239", "docker"),
        ("unknown", "21474836480", "project"),
        ("10737418240", "10737418240", None),
    ],
)
def test_deploy_checks_capacity_before_git(tmp_path, project_bytes, docker_bytes, blocked):
    repo = tmp_path / "repo"
    app = repo / "artflow"
    app.mkdir(parents=True)
    (repo / ".git").mkdir()
    (app / ".env").touch()
    (app / "docker-compose.yml").touch()
    docker_root = tmp_path / "docker"
    docker_root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scripts = {
        "git": '#!/bin/sh\necho GIT_CALLED\nexit 42\n',
        "docker": '#!/bin/sh\nif [ "$1" = info ]; then printf "%s\\n" "$FAKE_DOCKER_ROOT"; fi\n',
        "df": '#!/bin/sh\ncase "$3" in "$FAKE_DOCKER_ROOT") v=$DOCKER_BYTES;; *) v=$PROJECT_BYTES;; esac\nprintf "Filesystem 1-blocks Used Available Capacity Mounted on\\nmock 999 1 %s 1%% /\\n" "$v"\n',
    }
    for name, content in scripts.items():
        path = bin_dir / name
        path.write_text(content)
        path.chmod(0o755)
    env = {
        "PATH": str(bin_dir) + os.pathsep + os.defpath,
        "HOME": str(tmp_path),
        "DEPLOY_PATH": str(repo),
        "DEPLOY_LOCK_FILE": str(tmp_path / "deploy.lock"),
        "FAKE_DOCKER_ROOT": str(docker_root),
        "PROJECT_BYTES": project_bytes,
        "DOCKER_BYTES": docker_bytes,
    }
    script = Path(__file__).resolve().parents[1] / "scripts/deploy-production.sh"
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=10,
    )
    output = result.stdout + result.stderr
    if blocked:
        assert result.returncode == 1
        assert f"Insufficient or unknown disk space ({blocked})" in output
        assert "GIT_CALLED" not in output
    else:
        assert result.returncode == 42
        assert "GIT_CALLED" in output
