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
    assert all("uses" not in step for step in job["steps"])
    assert ci["jobs"]["publish"]["needs"] == "required"


@pytest.mark.parametrize(("live_state", "retry"), [
    ("1 completed failure current", True),
    ("1 completed failure superseded", False),
    ("2 in_progress  current", False),
    ("2 completed failure current", False),
    ("1 completed success current", False),
])
def test_retry_rechecks_live_run_and_head(tmp_path, live_state, retry):
    workflow = _workflow("retry-release.yml")
    (step,) = workflow["jobs"]["retry"]["steps"]
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/bash
set -eu
case "$*" in
    'api repos/example/repo/git/ref/heads/master --jq .object.sha') echo current ;;
    'api repos/example/repo/actions/runs/42 --jq '*) echo "$LIVE_STATE" ;;
    *) echo "$*" >> writes ;;
esac
""")
    gh.chmod(0o700)
    subprocess.run(
        ["bash", "-c", step["run"]], cwd=tmp_path, check=True,
        env={"PATH": f"{tmp_path}:{os.defpath}", "GITHUB_REPOSITORY": "example/repo",
             "DEFAULT_BRANCH": "master", "RUN_ID": "42", "LIVE_STATE": live_state},
    )
    writes = tmp_path / "writes"
    if retry:
        assert writes.read_text().splitlines() == [
            "api --method POST repos/example/repo/actions/runs/42/rerun-failed-jobs",
        ]
    else:
        assert not writes.exists()
