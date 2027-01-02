"""Tests for staged-issues.json worker projection and Dashboard In beta panel."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from arondir import dashboard, dashboard_queue
from arondir.coordination import Store
from arondir.dashboard_runs import RunIndex
from arondir.inbox import InboxClient, InboxWorker


def _init_specs_repo(tmp_path: Path) -> str:
    remote = tmp_path / "specs.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("specs\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed), "push", "origin", "HEAD:refs/heads/main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(remote), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True)
    return str(remote)


def _push_spec(specs_url: str, tmp_path: Path, rel: str, content: str, *, name: str) -> None:
    work = tmp_path / f"push-{name}"
    subprocess.run(["git", "clone", specs_url, str(work)], check=True, capture_output=True)
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", rel], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-m", f"add {rel}"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/main"], check=True, capture_output=True)


def test_store_projects_in_beta_specs_and_removes_on_completion(tmp_path: Path):
    specs_url = _init_specs_repo(tmp_path)
    state_dir = tmp_path / "state"
    spec_text = (
        "---\n"
        "work_type: implementation\n"
        "target_repo: org/app\n"
        "source_issue_url: https://github.com/org/app/issues/42\n"
        "status: in_progress\n"
        "claimed_by: mikemagix\n"
        "implementation_status: in_beta\n"
        "delivery_mode: staged\n"
        "delivery_stage: beta\n"
        "stage_round: 2\n"
        "merged_prs:\n"
        "  - round: 1\n"
        "    url: https://github.com/org/app/pull/10\n"
        "    number: 10\n"
        f"    head_sha: {'a' * 40}\n"
        f"    merge_commit_sha: {'b' * 40}\n"
        "    merged_at: '2027-01-01T10:00:00Z'\n"
        "    title: Add search behind beta flag\n"
        "  - round: 2\n"
        "    url: https://github.com/org/app/pull/11\n"
        "    number: 11\n"
        f"    head_sha: {'c' * 40}\n"
        f"    merge_commit_sha: {'d' * 40}\n"
        "    merged_at: '2027-01-02T10:00:00Z'\n"
        "    title: Refine beta search empty state\n"
        "---\n"
        "PRIVATE SPEC BODY MUST NEVER LEAK\n"
    )
    _push_spec(specs_url, tmp_path, "org--app/requirements/issue-42.md", spec_text, name="beta")
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "specs_url": specs_url,
        "specs_branch": "main",
        "data_dir": str(state_dir),
    }
    store = Store(cfg, lambda *a, **kw: None)
    jobs = list(store.monitor_jobs())
    assert len(jobs) == 1

    projection_path = state_dir / "public-state" / "staged-issues.json"
    assert projection_path.is_file()
    raw = projection_path.read_text(encoding="utf-8")
    assert "PRIVATE SPEC BODY MUST NEVER LEAK" not in raw
    data = json.loads(raw)
    assert len(data["issues"]) == 1
    row = data["issues"][0]
    assert row["repo"] == "org/app"
    assert row["stage_round"] == 2
    assert row["title"] == "Refine beta search empty state"
    assert [pr["number"] for pr in row["merged_prs"]] == [10, 11]

    # Updating the spec out of in_beta immediately removes it from staged-issues.json.
    jobs[0].update(status="completed", implementation_status="merged", merged_at="2027-01-02T12:00:00Z")
    updated = json.loads(projection_path.read_text(encoding="utf-8"))
    assert updated["issues"] == []


def test_dashboard_overview_renders_in_beta_panel_and_filters_disallowed_repos(tmp_path: Path):
    state_dir = tmp_path / "state"
    worker_inbox = InboxWorker(state_dir)
    worker_inbox.ensure_dirs()
    worker_inbox.write_capabilities(
        {"owner": "mikemagix", "allowed_repos": ["org/app"], "workers": 1, "specs_url": "/tmp/specs.git", "mcp": {"enabled": False}},
        ["implementation"],
        worker_busy=False,
    )
    (worker_inbox.public_state_dir / "staged-issues.json").write_text(
        json.dumps({
            "issues": [
                {
                    "key": "a" * 64,
                    "repo": "org/app",
                    "issue_url": "https://github.com/org/app/issues/42",
                    "title": "Refine beta search empty state",
                    "stage_round": 2,
                    "updated_at": "2027-01-02T10:00:00Z",
                    "merged_prs": [
                        {"round": 1, "number": 10, "url": "https://github.com/org/app/pull/10"},
                        {"round": 2, "number": 11, "url": "https://github.com/org/app/pull/11"},
                    ],
                },
                {
                    "key": "b" * 64,
                    "repo": "secret/other",
                    "issue_url": "https://github.com/secret/other/issues/99",
                    "title": "Should be hidden",
                    "stage_round": 1,
                    "updated_at": "2027-01-02T10:00:00Z",
                    "merged_prs": [],
                },
            ]
        }),
        encoding="utf-8",
    )

    logs = tmp_path / "logs"
    logs.mkdir()
    client = InboxClient(worker_inbox.inbox_dir, worker_inbox.public_state_dir, logs)
    items = dashboard_queue.staged_beta_issues(client, ["org/app"])
    assert len(items) == 1
    assert items[0]["repo"] == "org/app"

    title, body = dashboard.overview(logs, "/", RunIndex(), {}, inbox=client, state_dir=state_dir)
    assert title == "Tasks"
    assert 'id="in-beta"' in body
    assert "In beta" in body
    assert "Refine beta search empty state" in body
    assert "https://github.com/org/app/issues/42" in body
    assert "https://github.com/org/app/pull/10" in body
    assert "https://github.com/org/app/pull/11" in body
    assert "Should be hidden" not in body
    assert 'style="' not in body

    # Monitoring route must not include the In beta section.
    _, mon_body = dashboard.overview(logs, "/monitoring", RunIndex(), {}, inbox=client, state_dir=state_dir)
    assert 'id="in-beta"' not in mon_body
