"""Exercise the release recovery workflow without contacting GitHub."""

import os
from pathlib import Path
import subprocess

import pytest
import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _workflow(name):
    # Keep trigger names such as "on" as strings.
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def test_retry_only_trusts_the_first_failed_push_to_the_default_branch():
    ci = _workflow("test.yml")
    retry = _workflow("retry-release.yml")
    assert retry["on"]["workflow_run"] == {
        "workflows": [ci["name"]],
        "types": ["completed"],
        "branches": ci["on"]["push"]["branches"],
    }
    job = retry["jobs"]["retry"]
    assert set(job["if"].strip().split(" && ")) == {
        "github.event.workflow_run.event == 'push'",
        "github.event.workflow_run.head_repository.full_name == github.repository",
        "github.event.workflow_run.head_branch == github.event.repository.default_branch",
        "github.event.workflow_run.conclusion == 'failure'",
        "github.event.workflow_run.run_attempt == 1",
    }
    assert job["permissions"] == {"actions": "write", "contents": "read"}
    assert job["concurrency"]["group"] == "retry-release-${{ github.event.workflow_run.id }}"
    assert job["concurrency"]["cancel-in-progress"] == "false"
    assert all("uses" not in step for step in job["steps"])
    assert ci["jobs"]["publish"]["needs"] == "required"


@pytest.fixture
def release_env(tmp_path):
    (tmp_path / "head").write_text("current\n")
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/bash
set -eu
case "$*" in
    'api repos/example/repo/actions/runs/42 --jq '*)
        echo "$LIVE_STATE"
        if [[ "$PUSH" == after_run_read ]]; then echo newer > head; fi ;;
    'api repos/example/repo/git/ref/heads/master --jq .object.sha')
        cat head
        if [[ "$PUSH" == after_ref_read ]]; then echo newer > head; fi ;;
    'api --method POST repos/example/repo/actions/runs/42/rerun-failed-jobs')
        cat head >> requests ;;
    'api repos/example/repo/commits/master --jq .sha') cat head ;;
    *) exit 1 ;;
esac
""")
    gh.chmod(0o700)
    return {
        "PATH": f"{tmp_path}:{os.defpath}", "GITHUB_REPOSITORY": "example/repo",
        "DEFAULT_BRANCH": "master", "RUN_ID": "42", "GITHUB_SHA": "current",
        "LIVE_STATE": "1 completed failure current", "PUSH": "",
    }


def _run_retry(tmp_path, env):
    (step,) = _workflow("retry-release.yml")["jobs"]["retry"]["steps"]
    subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, check=True, env=env)


@pytest.mark.parametrize(("live_state", "push"), [
    ("1 completed failure superseded", ""),
    ("2 in_progress  current", ""),
    ("2 completed failure current", ""),
    ("1 completed success current", ""),
    ("1 completed failure current", "after_run_read"),
])
def test_retry_skips_observable_changes(tmp_path, release_env, live_state, push):
    _run_retry(tmp_path, dict(release_env, LIVE_STATE=live_state, PUSH=push))
    assert not (tmp_path / "requests").exists()


@pytest.mark.parametrize(("push", "head_at_post"), [("", "current"), ("after_ref_read", "newer")])
def test_publish_rechecks_head_even_if_the_push_races_the_retry_post(
    tmp_path, release_env, push, head_at_post,
):
    _run_retry(tmp_path, dict(release_env, PUSH=push))
    assert (tmp_path / "requests").read_text().splitlines() == [head_at_post]

    # A successful retry still has to run the original publication step.
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/bash
set -eu
case "$1" in
    login) cat >/dev/null ;;
    push) echo "$2" >> pushes ;;
    load|tag) ;;
    *) exit 1 ;;
esac
""")
    docker.chmod(0o700)
    step = _workflow("test.yml")["jobs"]["publish"]["steps"][-1]
    subprocess.run(
        ["bash", "-c", step["run"]], cwd=tmp_path, check=True,
        env=dict(release_env, RUNNER_TEMP=str(tmp_path), GITHUB_ACTOR="ci", GH_TOKEN="test"),
    )
    expected = ["ghcr.io/example/repo:sha-current"]
    if head_at_post == "current":
        expected.append("ghcr.io/example/repo:latest")
    assert (tmp_path / "pushes").read_text().splitlines() == expected
