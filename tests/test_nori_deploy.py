"""Exercise the deployment helpers without an engine or network access."""

import io
import os
import runpy
import subprocess
import urllib.request
from pathlib import Path

import pytest


DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


def test_seccomp_generator_rejects_modified_upstream(monkeypatch, capsys):
    def download(url, timeout):
        return io.BytesIO(b'{"defaultAction":"SCMP_ACT_ALLOW","syscalls":[]}')

    monkeypatch.setattr(urllib.request, "urlopen", download)
    with pytest.raises(SystemExit, match="digest"):
        runpy.run_path(str(DEPLOY / "seccomp.py"), run_name="__main__")
    assert capsys.readouterr().out == ""


def run_deploy(tmp_path, profile, docker_script):
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/bash\n" + docker_script, encoding="utf-8")
    docker.chmod(0o755)
    return subprocess.run(
        ["bash", str(DEPLOY / "nori-deploy.sh")], cwd=tmp_path, text=True, capture_output=True,
        env={
            "PATH": f"{tmp_path}:{os.defpath}",
            "SERVICE": "worker",
            "TARGET_IMAGE": "example.invalid/worker@sha256:" + "a" * 64,
            "ENV_FILE": "worker.env",
            "ARONDIR_CONFIG_PATH": "/srv/worker.toml",
            "ARONDIR_CONTAINER_ENGINE": "docker",
            "ARONDIR_SECCOMP_PROFILE": str(profile),
        },
    )


def test_explicit_missing_nori_profile_stops_before_pull(tmp_path):
    result = run_deploy(tmp_path, f"/config/{tmp_path.name}/missing.json", "exit 99")
    assert result.returncode == 1
    assert "Missing seccomp profile" in result.stderr


def test_worker_keeps_profile_and_restores_running_container_on_failed_start(tmp_path):
    profile = tmp_path / "worker profile.json"
    profile.touch()
    result = run_deploy(tmp_path, profile, """
echo "$@" >> commands
case "$1" in
    container) [[ "$3" == worker ]] ;;
    inspect)
        case "$3" in
            *Labels*) echo worker ;;
            *Running*) echo true ;;
            *Id*) echo previous ;;
            *) exit 99 ;;
        esac ;;
    run|create)
        while (( $# >= 2 )); do
            if [[ "$1" == --security-opt && "$2" == "seccomp=$ARONDIR_SECCOMP_PROFILE" ]]; then
                echo candidate
                exit 0
            fi
            shift
        done
        exit 98 ;;
    start) if [[ "$2" == candidate ]]; then exit 42; fi ;;
    pull|volume|stop|rename|rm) ;;
    *) exit 99 ;;
esac
""")
    assert result.returncode == 42, result.stderr
    commands = (tmp_path / "commands").read_text().splitlines()
    steps = [line.split()[0] for line in commands]
    assert commands[steps.index("run")].endswith(" preflight")
    assert steps.index("run") < steps.index("create") < steps.index("stop")
    assert commands[-4:] == [
        "start candidate", "rm -f candidate", "rename previous worker", "start previous"
    ]


def test_runtime_dockerfile_installs_ripgrep():
    dockerfile = (DEPLOY.parent / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile.split("FROM python:3.15-slim-trixie\n", 1)[1]
    assert "ripgrep" in runtime.split("rm -rf /var/lib/apt/lists/*", 1)[0]
