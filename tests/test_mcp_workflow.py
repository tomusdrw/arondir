"""Tests for extensible Workflow dispatch, MCP implementation/attachments/clarifications, and MCP reviews."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from arondir.cli import process_job
from arondir.coordination import Store
from arondir.github import GitHubError
from arondir.inbox import InboxClient
from arondir.targetgit import TargetGit, TargetGitError
from arondir.telemetry import Alerts, Trace
from arondir.workflow import Workflow, WorkflowError


def _git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=directory,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


def _shell(directory: Path, command: str) -> str:
    return subprocess.run(
        ["bash", "-c", command],
        cwd=directory,
        capture_output=True,
        check=True,
        text=True,
    ).stdout


def _make_bare_repo(workspace: Path, *, branches: tuple[str, ...] = ("main",)) -> tuple[Path, Path]:
    remote = workspace / "remote.git"
    _git(workspace, "init", "--bare", "--initial-branch=main", str(remote))
    seed = workspace / "seed"
    _git(workspace, "init", "--initial-branch=main", str(seed))
    (seed / "README.md").write_text("Project fixture.\n", encoding="utf-8")
    _git(seed, "add", "--all")
    _git(seed, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Initial")
    _git(seed, "push", str(remote), "main")
    for branch in branches:
        if branch == "main":
            continue
        _git(seed, "checkout", "-B", branch, "main")
        (seed / f"{branch.replace('/', '_')}.txt").write_text(f"Base branch {branch}\n", encoding="utf-8")
        _git(seed, "add", "--all")
        _git(seed, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", f"Init {branch}")
        _git(seed, "push", str(remote), branch)
    wrapper = workspace / "git"
    real = shutil.which("git")
    wrapper.write_text(f'#!/bin/sh\nexec "{real}" -c protocol.file.allow=always "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return remote, wrapper


def _make_store_and_client(tmp_path: Path, **extra_config) -> tuple[Store, InboxClient, dict]:
    data_dir = tmp_path / "state"
    mcp_cfg = {"enabled": True}
    if "mcp" in extra_config:
        mcp_cfg.update(extra_config.pop("mcp"))
    config = {
        "data_dir": str(data_dir),
        "owner": "worker",
        "allowed_repos": ["example/project"],
        "checks": {"*": ["true"]},
        "mcp": mcp_cfg,
        **extra_config,
    }
    store = Store(config, lambda *args, **kwargs: None)
    client = InboxClient(data_dir / "inbox", data_dir / "public-state", data_dir / "logs")
    return store, client, config


@pytest.mark.parametrize(("stderr", "status", "reason"), [
    ("gh: Bad credentials (HTTP 401)", 401, "authentication failed"),
    ("gh: Forbidden (HTTP 403)", 403, "access denied"),
    ("HTTP/2 403 API rate limit exceeded", 403, "rate limit exceeded"),
    ("unknown flag: --slurp", None, "unsupported gh flag"),
    ("unexpected CLI failure", None, "gh exit 1"),
])
def test_source_issue_comment_failure_is_diagnostic_and_retryable(tmp_path, monkeypatch, capsys,
                                                                 stderr, status, reason):
    store, client, config = _make_store_and_client(tmp_path)
    job_id = "mcp-comments-111122223333"
    client.enqueue_command(
        "submit", job_id=job_id, session_id="sess-1", granted_scopes=["jobs:submit"], session_repos=None,
        payload={"job_type": "implementation", "target_repo": "example/project", "base_branch": "main",
                 "source_issue_url": "https://github.com/example/project/issues/42", "spec": "Fix the issue."},
    )
    trace = Trace(Path(config["data_dir"]), "run")
    worker = Workflow(config, None, trace.emit)

    def gh(argv, **kwargs):
        if argv[4] == "user":
            return subprocess.CompletedProcess(argv, 0, '{"login":"worker"}', "")
        if argv[4] == "repos/example/project/issues/42":
            return subprocess.CompletedProcess(argv, 0, '{"state":"open","comments":0}', "")
        assert argv[4] == "repos/example/project/issues/42/comments?per_page=100"
        # A failed read can leave partial output, even for an apparently empty issue.
        return subprocess.CompletedProcess(argv, 1, "[]", f"{stderr}\nprivate-detail Bearer ghp_1234567890")

    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setattr("arondir.coordination.time", lambda: 1000)
    job = store.next_job(inbox_only=True, eligible=worker.eligible)
    assert not process_job(job, worker.run, trace, Alerts(tmp_path, {}, trace))
    logs = client.get_job_logs(job_id, run_id=trace.run_id)
    failed = next(entry for entry in logs if entry["event"] == "job.failed")
    assert failed["error_type"] == "GitHubError" and reason in failed["error"]
    event = next(entry for entry in logs if entry["event"] == "github" and entry["exit_status"] == 1)
    assert event["operation"] == "GET" and event["endpoint"] == "issue_comments"
    assert event.get("http_status") == status and reason in event["reason"]
    if status:
        assert f"HTTP {status}" in failed["error"]
    diagnostic = json.dumps(logs) + capsys.readouterr().err
    assert "private-detail" not in diagnostic and "ghp_1234567890" not in diagnostic

    projection = client.get_job(job_id)
    assert (projection["status"], projection["stage"]) == ("in_progress", "blocked")
    monkeypatch.setattr("arondir.coordination.time", lambda: 1899)
    assert store.next_job(inbox_only=True, eligible=worker.eligible) is None
    monkeypatch.setattr("arondir.coordination.time", lambda: 1900)
    assert store.next_job(inbox_only=True, eligible=worker.eligible).mcp_id == job_id


class _FakeImplGitHub:
    def __init__(self, remote: Path, *, issue_assignees: list[dict] | None = None):
        self.remote = remote
        self.issue_assignees = issue_assignees if issue_assignees is not None else []
        self.comments_posted: list[tuple[str, int, str]] = []
        self.created_pulls: list[dict] = []
        self.response: dict | None = None

    def login(self):
        return "worker"

    def repository(self, repo):
        return {"default_branch": "main", "visibility": "public", "private": False}

    def issue(self, repo, number):
        return {
            "state": "open",
            "title": "Add landing page",
            "body": "Build the landing page from the provided prototype.",
            "assignees": list(self.issue_assignees),
        }

    def comments(self, repo, number):
        return []

    def comment(self, repo, number, body):
        self.comments_posted.append((repo, number, body))
        return {"id": len(self.comments_posted), "body": body}

    def closing_pulls(self, repo, number):
        return []

    def open_pull(self, repo, branch, base):
        return self.response

    def create_pull(self, repo, payload):
        self.created_pulls.append(payload)
        branch, base = payload["head"], payload["base"]
        self.response = {
            "html_url": f"https://github.com/{repo}/pull/1",
            "state": "open",
            "user": {"login": "worker"},
            "head": {
                "ref": branch,
                "sha": _git(self.remote, "rev-parse", f"refs/heads/{branch}"),
                "repo": {"full_name": repo},
            },
            "base": {
                "ref": base,
                "sha": _git(self.remote, "rev-parse", f"refs/heads/{base}"),
                "repo": {"full_name": repo},
            },
        }
        return self.response


def test_mcp_implementation_with_attachments_base_branch_and_unassigned_issue(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "develop"))
    store, client, config = _make_store_and_client(
        tmp_path,
        checks={"*": ['test -f index.html && grep -q "Landing Prototype" index.html']},
    )

    prototype_html = (
        "<!doctype html>\n"
        "<html><body><h1>Landing Prototype</h1>"
        "<p>This prototype paragraph contains more than ten words and exceeds seventy characters to verify attachment prose exemption.</p>"
        "</body></html>\n"
    )
    job_id = "mcp-impl-attach-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "implementation",
            "target_repo": "example/project",
            "base_branch": "develop",
            "source_issue_url": "https://github.com/example/project/issues/42",
            "spec": "Implement the landing page using the attached prototype HTML.",
        },
        attachments=[
            {
                "path": "prototype/index.html",
                "content": prototype_html,
                "description": "Approved HTML landing page prototype",
            }
        ],
    )

    github = _FakeImplGitHub(remote, issue_assignees=[])
    recorded_asks: list[dict] = []

    class AttachmentHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            recorded_asks.append({
                "stage": stage,
                "prompt": prompt,
                "attachments": attachments,
            })
            if stage == "planning":
                plan = checkout / "docs" / "plans" / "landing.md"
                plan.parent.mkdir(parents=True, exist_ok=True)
                plan.write_text("# Plan\nCreate index.html from prototype.\n", encoding="utf-8")
                return json.dumps({"plan_path": "docs/plans/landing.md", "public_title": "Add landing page"})
            if stage == "implementing":
                assert attachments is not None
                proto = (Path(attachments) / "prototype" / "index.html").read_text(encoding="utf-8")
                (checkout / "index.html").write_text(proto, encoding="utf-8")
                return json.dumps({"public_summary": "Add landing page based on prototype markup."})
            raise AssertionError(stage)

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(config, AttachmentHarness(), lambda *a, **k: None, github=github, git_factory=git_factory)
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None
    assert workflow.eligible(job) is True

    # _private_content allows attachment markup but still rejects secret tokens
    workflow._private_content(job, prototype_html)
    with pytest.raises(WorkflowError, match="private"):
        workflow._private_content(job, f"{prototype_html}\nTOKEN=ghp_1234567890abcdef")

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.run(job)

    assert len(recorded_asks) == 2
    expected_att_dir = Path(job.record["mcp"]["attachments_dir"])
    for call in recorded_asks:
        assert call["attachments"] == expected_att_dir
        assert "/attachments/prototype/index.html" in call["prompt"]

    assert len(github.created_pulls) == 1
    pr_payload = github.created_pulls[0]
    assert pr_payload["base"] == "develop"
    assert "Closes https://github.com/example/project/issues/42" in pr_payload["body"]
    assert job.meta["implementation_pr"] == "https://github.com/example/project/pull/1"


def test_mcp_implementation_clarification_never_posts_to_github(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path)
    store, client, config = _make_store_and_client(
        tmp_path,
        checks={"*": ['test -f format.txt']},
    )

    job_id = "mcp-clarify-1111222233334444"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "implementation",
            "target_repo": "example/project",
            "source_issue_url": "https://github.com/example/project/issues/55",
            "spec": "Export report in the requested format.",
        },
    )

    github = _FakeImplGitHub(remote, issue_assignees=[])
    prompts: list[str] = []

    class ClarifyHarness:
        def __init__(self):
            self.asked_question = False

        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            prompts.append(prompt)
            if stage == "planning" and not self.asked_question:
                self.asked_question = True
                return json.dumps({"question": "Which format?"})
            if stage == "planning":
                plan = checkout / "docs" / "plans" / "export.md"
                plan.parent.mkdir(parents=True, exist_ok=True)
                plan.write_text("# Plan\nWrite JSON format marker.\n", encoding="utf-8")
                return json.dumps({"plan_path": "docs/plans/export.md", "public_title": "Add JSON export"})
            if stage == "implementing":
                (checkout / "format.txt").write_text("json\n", encoding="utf-8")
                return json.dumps({"public_summary": "Add JSON export format."})
            raise AssertionError(stage)

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(config, ClarifyHarness(), lambda *a, **k: None, github=github, git_factory=git_factory)
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.run(job)

    assert github.comments_posted == []
    assert job.meta["status"] == "needs_clarification"
    assert job.meta["implementation_status"] == "blocked"
    assert job.meta["blocker"] == "Which format?"
    assert workflow.eligible(job) is False

    # Answer clarification via MCP inbox
    client.enqueue_command(
        "clarify",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"answer": "Use JSON format."},
    )
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None
    assert workflow.eligible(job) is True

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.run(job)

    assert github.comments_posted == []
    assert any("Use JSON format." in prompt for prompt in prompts[1:])
    assert job.meta["implementation_pr"] == "https://github.com/example/project/pull/1"
    assert job.meta["implementation_status"] == "pr_open"


class _FakeReviewGitHub:
    def __init__(self, *, pr_author: str, requested_reviewers: list[dict] | None = None):
        self.pr_author = pr_author
        self.requested_reviewers = requested_reviewers if requested_reviewers is not None else []
        self.sha = "1" * 40
        self.base_sha = "3" * 40
        self.submissions: list[dict] = []

    def login(self):
        return "worker"

    def pull(self, repo, number):
        return {
            "head": {"sha": self.sha},
            "base": {"sha": self.base_sha, "ref": "main"},
            "state": "open",
            "title": "Improve greeting",
            "body": "Updates hello.txt",
            "user": {"login": self.pr_author},
            "requested_reviewers": list(self.requested_reviewers),
        }

    def reviews(self, repo, number):
        return list(self.submissions)

    def comments(self, repo, number):
        return []

    def review_comments(self, repo, number):
        return []

    def review_threads(self, repo, number):
        return []

    def checks(self, repo, head):
        return [{"name": "test", "status": "completed", "conclusion": "success"}]

    def required_checks(self, repo, number):
        return ["test"]

    def review(self, repo, number, payload):
        index = len(self.submissions) + 1
        submitted = {
            "id": index,
            "user": {"login": "worker"},
            "body": payload["body"],
            "commit_id": payload["commit_id"],
            "html_url": f"https://github.com/{repo}/pull/{number}#pullrequestreview-{index}",
            "submitted_at": "2026-12-11T10:00:00Z",
            "state": {
                "APPROVE": "APPROVED",
                "REQUEST_CHANGES": "CHANGES_REQUESTED",
                "COMMENT": "COMMENTED",
            }[payload["event"]],
        }
        self.submissions.append(submitted)
        return submitted


class _ReviewChecks:
    def project_checks(self, checkout, runtime, commands, run):
        assert runtime is None and commands == ["true"]
        run(1, commands[0], lambda: "private check output")


class _FakeReviewGit:
    def fetch_pull(self, number, sha):
        pass

    def fetch_branch(self, branch):
        return "3" * 40

    def prepare(self, sha, *, fresh):
        return Path("review-fixture")

    def text(self, *args):
        if "--name-only" in args:
            return "hello.txt"
        return "diff --git a/hello.txt b/hello.txt\n@@ -1 +1 @@\n-bye\n+hello"


def test_mcp_private_review_returns_findings_without_posting_to_github(tmp_path: Path):
    store, client, config = _make_store_and_client(tmp_path)
    config.setdefault("reviews", {})["max_passes"] = 1
    job_id = "mcp-priv-review-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "pr_review",
            "target_repo": "example/project",
            "pr_url": "https://github.com/example/project/pull/7",
            "publish_review": False,
        },
    )

    # PR authored by owner ("worker") with no requested_reviewers
    github = _FakeReviewGitHub(pr_author="worker", requested_reviewers=[])

    class PrivateReviewHarness(_ReviewChecks):
        def ask(self, stage, checkout, prompt):
            assert stage == "reviewing"
            assert "1 passed" in prompt and "private check output" not in prompt
            return json.dumps({
                "verdict": "REQUEST_CHANGES",
                "body": "Greeting needs punctuation.",
                "findings": [{"path": "hello.txt", "line": 1, "body": "Add an exclamation mark."}],
            })

    workflow = Workflow(
        config,
        PrivateReviewHarness(),
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: _FakeReviewGit(),
    )
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None
    assert workflow.eligible(job) is True

    workflow.run(job)

    assert github.submissions == []
    assert job.meta["status"] == "completed"
    assert job.meta["implementation_status"] == "reviewed"
    review_result = job.local["review_result"]
    assert review_result["verdict"] == "REQUEST_CHANGES"
    assert review_result["body"].startswith("## 🔴 Changes requested") and review_result["body"].endswith("Greeting needs punctuation.")
    assert review_result["head_sha"] == github.sha
    assert isinstance(review_result["reviewed_at"], str) and review_result["reviewed_at"]
    assert review_result["findings"] == [
        {"path": "hello.txt", "line": 1, "side": "RIGHT", "body": "Add an exclamation mark."}
    ]

    proj = json.loads((tmp_path / "state" / "public-state" / "jobs" / f"{job_id}.json").read_text(encoding="utf-8"))
    assert proj["status"] == "completed"
    assert proj["stage"] == "reviewed"
    assert proj["review_result"] == review_result


def test_mcp_published_review_bypasses_requested_reviewers_and_posts(tmp_path: Path):
    store, client, config = _make_store_and_client(tmp_path)
    config.setdefault("reviews", {})["max_passes"] = 1
    job_id = "mcp-pub-review-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "pr_review",
            "target_repo": "example/project",
            "pr_url": "https://github.com/example/project/pull/9",
            "publish_review": True,
        },
    )

    # Another author's PR with NO requested_reviewers
    github = _FakeReviewGitHub(pr_author="contributor", requested_reviewers=[])

    class PublishedReviewHarness(_ReviewChecks):
        def ask(self, stage, checkout, prompt):
            assert stage == "reviewing"
            assert "1 passed" in prompt and "private check output" not in prompt
            return json.dumps({
                "verdict": "APPROVE",
                "body": "The greeting includes the requested punctuation.",
            })

    workflow = Workflow(
        config,
        PublishedReviewHarness(),
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: _FakeReviewGit(),
    )
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None
    assert workflow.eligible(job) is True

    workflow.run(job)

    assert len(github.submissions) == 1
    assert github.submissions[0]["state"] == "APPROVED"
    assert job.meta["status"] == "completed"
    assert job.meta["implementation_status"] == "reviewed"
    assert job.meta["review_url"] == "https://github.com/example/project/pull/9#pullrequestreview-1"


def test_custom_job_handler_registration(tmp_path: Path):
    class DummyGitHub:
        def login(self):
            return "worker"

    workflow = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": ["example/project"]},
        None,
        lambda *a, **k: None,
        github=DummyGitHub(),
    )

    calls: list[tuple[str, str]] = []
    workflow.register_handler(
        "autoresearch",
        run_fn=lambda job: calls.append(("run", job.key)),
        monitor_fn=lambda job: calls.append(("monitor", job.key)),
        eligible_fn=lambda job: job.meta.get("ready", True),
    )

    class CustomJob:
        key = "b" * 64
        body = "Run experiment."
        meta = {"target_repo": "example/project", "work_type": "autoresearch", "ready": True}
        local = {}

    job = CustomJob()
    assert workflow.eligible(job) is True
    workflow.run(job)
    workflow.monitor(job)
    assert calls == [("run", job.key), ("monitor", job.key)]

    job.meta["ready"] = False
    assert workflow.eligible(job) is False


def test_mcp_private_content_blocks_clarification_and_steering_prose(tmp_path: Path):
    store, client, config = _make_store_and_client(tmp_path)
    job_id = "mcp-priv-prose-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "implementation",
            "target_repo": "example/project",
            "spec": "Short spec.",
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None
    secret_clarification = (
        "Internal private clarification explaining how our proprietary billing reconciliation pipeline works end to end."
    )
    secret_steering = (
        "Internal private steering instruction describing confidential rollout criteria across partner tenants today."
    )
    job.record["mcp"]["clarifications"].append({"command_id": "c1", "answer": secret_clarification})
    job.record["mcp"]["steering"].append({"command_id": "s1", "instruction": secret_steering, "status": "pending"})

    workflow = Workflow(config, None, lambda *a, **k: None, github=object())
    with pytest.raises(WorkflowError, match="private assignment prose"):
        workflow._private_content(job, f"Summary: {secret_clarification}")
    with pytest.raises(WorkflowError, match="private assignment prose"):
        workflow._private_content(job, f"Reply: {secret_steering}")


def test_mcp_review_fingerprint_changes_after_clarification_answer(tmp_path: Path):
    store, client, config = _make_store_and_client(tmp_path)
    config.setdefault("reviews", {})["max_passes"] = 1
    job_id = "mcp-rev-clarify-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "pr_review",
            "target_repo": "example/project",
            "pr_url": "https://github.com/example/project/pull/9",
            "publish_review": False,
        },
    )
    github = _FakeReviewGitHub(pr_author="worker", requested_reviewers=[])
    responses = iter([
        json.dumps({"question": "Should backwards compatibility with v1 payloads be preserved?"}),
        json.dumps({"verdict": "APPROVE", "body": "The greeting uses the requested punctuation."}),
    ])

    class ClarifyReviewHarness(_ReviewChecks):
        def ask(self, stage, checkout, prompt):
            return next(responses)

    workflow = Workflow(
        config,
        ClarifyReviewHarness(),
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: _FakeReviewGit(),
    )
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None
    workflow.run(job)
    assert job.meta["status"] == "needs_clarification"

    client.enqueue_command(
        "clarify",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"answer": "Yes, preserve v1 compatibility."},
    )
    resumed = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert resumed is not None
    workflow.run(resumed)
    assert resumed.meta["status"] == "completed"
    assert resumed.local["review_result"]["verdict"] == "APPROVE"


class _FakeMaintainGitHub:
    def __init__(
        self,
        remote: Path,
        *,
        repo: str = "example/project",
        number: int = 12,
        branch: str = "feature/demo",
        base: str = "main",
        pr_author: str = "alice",
        head_repo: str | None = None,
        draft: bool = False,
        checks: list[dict] | None = None,
        required_checks: list[str] | None = None,
        decision: dict | None = None,
        discussion: list[dict] | None = None,
        inline_comments: list[dict] | None = None,
        review_threads: list[dict] | None = None,
        reviews: list[dict] | None = None,
    ):
        self.remote = remote
        self.repo = repo
        self.number = number
        self.branch = branch
        self.base = base
        self.pr_author = pr_author
        self.head_repo = head_repo or repo
        self.draft = draft
        self.state = "open"
        self.merged_at: str | None = None
        self.checks_list = (
            list(checks)
            if checks is not None
            else [{"name": "test", "status": "completed", "conclusion": "success"}]
        )
        self.required_checks_list = (
            list(required_checks) if required_checks is not None else ["test"]
        )
        self.decision_payload = (
            dict(decision)
            if decision is not None
            else {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
        )
        self.discussion_list = list(discussion or [])
        self.inline_list = list(inline_comments or [])
        self.threads_list = list(review_threads or [])
        self.reviews_list = list(reviews or [])
        self.comments_posted: list[dict] = []
        self.replies: list[tuple[str, int, int, str]] = []
        self.resolved_threads: list[str] = []
        self.merge_calls: list[dict] = []
        self.on_merge = None
        self.head_sha_override: str | None = None

    def login(self):
        return "worker"

    def _current_head_sha(self) -> str:
        if self.head_sha_override is not None:
            return self.head_sha_override
        return _git(self.remote, "rev-parse", f"refs/heads/{self.branch}")

    def pull(self, repo, number):
        return {
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "state": self.state,
            "draft": self.draft,
            "merged": bool(self.merged_at),
            "merged_at": self.merged_at,
            "mergeable": True,
            "user": {"login": self.pr_author},
            "labels": [],
            "head": {
                "ref": self.branch,
                "sha": self._current_head_sha(),
                "repo": {"full_name": self.head_repo},
            },
            "base": {
                "ref": self.base,
                "sha": _git(self.remote, "rev-parse", f"refs/heads/{self.base}"),
                "repo": {"full_name": repo},
            },
        }

    def checks(self, repo, head):
        return list(self.checks_list)

    def required_checks(self, repo, number):
        return list(self.required_checks_list)

    def decision(self, repo, number):
        return dict(self.decision_payload)

    def reviews(self, repo, number):
        return list(self.reviews_list)

    def review_comments(self, repo, number):
        return list(self.inline_list)

    def review_threads(self, repo, number):
        return list(self.threads_list)

    def comments(self, repo, number):
        return list(self.discussion_list)

    def comment(self, repo, number, body):
        entry = {"id": 5000 + len(self.comments_posted), "user": {"login": "worker"}, "body": body}
        self.comments_posted.append(entry)
        self.discussion_list.append(entry)
        return entry

    def retry_failed(self, repo, failed):
        return []

    def failed_logs(self, repo, failed):
        return ""

    def reply(self, repo, number, comment_id, body):
        self.replies.append((repo, number, comment_id, body))
        self.inline_list.append({
            "id": 9000 + len(self.replies),
            "in_reply_to_id": comment_id,
            "user": {"login": "worker"},
            "body": body,
            "author_association": "COLLABORATOR",
        })
        return {"id": 9000 + len(self.replies), "body": body}

    def resolve_thread(self, thread_id, *, repo=None):
        self.resolved_threads.append(thread_id)
        for thread in self.threads_list:
            if thread["id"] == thread_id:
                thread["isResolved"] = True

    def merge_pull(self, repo, number, *, sha, method="squash"):
        self.merge_calls.append({"repo": repo, "number": number, "sha": sha, "method": method})
        if self.on_merge is not None:
            return self.on_merge(repo, number, sha, method)
        self.state = "closed"
        self.merged_at = "2026-12-11T12:00:00Z"
        return {"sha": sha, "merged": True, "message": "Pull Request successfully merged"}


def _push_commit_to_branch(workspace: Path, remote: Path, branch: str, filename: str, content: str, message: str) -> str:
    clone_dir = workspace / f"push-{branch.replace('/', '_')}-{len(list(workspace.glob('push-*')))}"
    _git(workspace, "clone", "--branch", branch, str(remote), str(clone_dir))
    (clone_dir / filename).write_text(content, encoding="utf-8")
    _git(clone_dir, "add", "--all")
    _git(clone_dir, "-c", "user.name=Alice", "-c", "user.email=alice@example.invalid", "commit", "-m", message)
    _git(clone_dir, "push", "origin", branch)
    return _git(remote, "rev-parse", f"refs/heads/{branch}")


def test_pr_maintenance_user_authored_pr_ignores_preexisting_discussion_but_fixes_inline_thread(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/alice-pr"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={"allow_pr_maintenance": True, "allow_auto_merge": False},
    )
    job_id = "mcp-maint-alice-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/12",
            "context": "Keep API backwards-compatible.",
        },
    )

    github = _FakeMaintainGitHub(
        remote,
        branch="feature/alice-pr",
        pr_author="alice",
        discussion=[
            {
                "id": 101,
                "user": {"login": "alice"},
                "author_association": "OWNER",
                "body": "Old pre-handoff chatter from PR author.",
            }
        ],
        inline_comments=[
            {
                "id": 201,
                "user": {"login": "bob"},
                "author_association": "COLLABORATOR",
                "body": "Please fix the typo in README.md.",
            }
        ],
        review_threads=[
            {
                "id": "T_201",
                "isResolved": False,
                "comments": {"nodes": [{"databaseId": 201}]},
            }
        ],
    )

    prompts: list[str] = []

    class MaintHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            prompts.append(prompt)
            if "Please fix the typo in README.md." in prompt:
                (checkout / "README.md").write_text("Project fixture fixed.\n", encoding="utf-8")
                return json.dumps({
                    "changed": True,
                    "addressed": [201],
                    "replies": [{"id": 201, "body": "Fixed the typo in README.md."}],
                })
            if "Post-handoff follow-up request." in prompt:
                (checkout / "README.md").write_text("Project fixture updated again.\n", encoding="utf-8")
                return json.dumps({"changed": True, "addressed": [102], "replies": []})
            raise AssertionError(f"Unexpected prompt: {prompt}")

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(config, MaintHarness(), lambda *a, **k: None, github=github, git_factory=git_factory)
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.run(job)

    assert len(prompts) == 1
    assert "Old pre-handoff chatter from PR author." not in prompts[0]
    assert "Please fix the typo in README.md." in prompts[0]
    assert 101 in job.local["addressed"]
    assert 201 in job.local["addressed"]
    assert job.local.get("pr_maintenance_seeded") is True
    assert len(github.replies) == 1
    assert github.replies[0][2] == 201
    assert "Fixed the typo in README.md." in github.replies[0][3]
    assert github.resolved_threads == ["T_201"]
    assert job.meta["implementation_status"] == "pr_open"

    # A NEW top-level comment posted AFTER handoff MUST be addressed (seeding happens only once).
    github.discussion_list.append({
        "id": 102,
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "body": "Post-handoff follow-up request.",
    })
    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.monitor(job)
    assert len(prompts) == 2
    assert "Post-handoff follow-up request." in prompts[1]
    assert 102 in job.local["addressed"]

    # Fork PRs are rejected with a clear blocker.
    fork_job_id = "mcp-maint-fork-111122223333"
    client.enqueue_command(
        "submit",
        job_id=fork_job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/99",
        },
    )
    fork_github = _FakeMaintainGitHub(
        remote,
        number=99,
        branch="feature/alice-pr",
        pr_author="alice",
        head_repo="alice/project",
    )
    fork_workflow = Workflow(config, MaintHarness(), lambda *a, **k: None, github=fork_github, git_factory=git_factory)
    fork_job = store.next_job(inbox_only=True, eligible=fork_workflow.eligible)
    assert fork_job is not None
    fork_workflow.run(fork_job)
    assert fork_job.meta["status"] == "blocked"
    assert fork_job.meta["implementation_status"] == "blocked"
    assert "fork" in fork_job.meta["blocker"].lower()

    # Push permission denied blocks cleanly.
    perm_job_id = "mcp-maint-perm-111122223333"
    client.enqueue_command(
        "submit",
        job_id=perm_job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/100",
            "initial_instruction": "Fix formatting in README.md.",
        },
    )
    perm_github = _FakeMaintainGitHub(remote, number=100, branch="feature/alice-pr", pr_author="alice")

    class DeniedPushGit(TargetGit):
        def push(self, branch, sha, expected):
            raise TargetGitError("Git push exited with status 1: remote: Permission to example/project.git denied (403)")

    def denied_git_factory(path, repo, owner, timeout):
        instance = DeniedPushGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    class SimpleHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            (checkout / "README.md").write_text("Formatted.\n", encoding="utf-8")
            return json.dumps({"changed": True, "addressed": [], "replies": []})

        def check(self, checkout, command):
            return _shell(checkout, command)

    perm_workflow = Workflow(config, SimpleHarness(), lambda *a, **k: None, github=perm_github, git_factory=denied_git_factory)
    perm_job = store.next_job(inbox_only=True, eligible=perm_workflow.eligible)
    assert perm_job is not None
    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        perm_workflow.run(perm_job)
    assert perm_job.meta["status"] == "blocked"
    assert perm_job.meta["implementation_status"] == "blocked"
    assert "permission" in perm_job.meta["blocker"].lower()
    assert "pending" not in perm_job.local

    # Disabling config["mcp"]["allow_pr_maintenance"] blocks cleanly without touching GitHub.
    disabled_job_id = "mcp-maint-off-111122223333"
    client.enqueue_command(
        "submit",
        job_id=disabled_job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/101",
        },
    )
    disabled_job = store.next_job(inbox_only=True)
    assert disabled_job is not None
    disabled_cfg = {**config, "mcp": {**config["mcp"], "allow_pr_maintenance": False}}
    disabled_wf = Workflow(disabled_cfg, None, lambda *a, **k: None, github=fork_github)
    assert disabled_wf.eligible(disabled_job) is False
    disabled_wf.run(disabled_job)
    assert disabled_job.meta["status"] == "blocked"
    assert disabled_job.meta["implementation_status"] == "blocked"
    assert "disabled" in disabled_job.meta["blocker"].lower()


def test_handoff_pr_passive_context_vs_active_initial_instruction(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/passive", "feature/active"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={
            "allow_pr_maintenance": True,
            "allow_auto_merge": True,
            "auto_merge_require_checks": True,
            "merge_check_settle_seconds": 60,
        },
    )

    # 1. Passive context only on a green CLEAN PR -> OpenCode must NOT run.
    passive_id = "mcp-passive-pr-111122223333"
    client.enqueue_command(
        "submit",
        job_id=passive_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/20",
            "context": "Only passive design invariants for reference.",
            "auto_merge": False,
        },
    )
    passive_gh = _FakeMaintainGitHub(remote, number=20, branch="feature/passive", pr_author="alice")
    ask_calls: list[str] = []

    class PassiveRejectHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            ask_calls.append(prompt)
            raise AssertionError("OpenCode must not run for passive context on a green PR")

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    events: list[tuple[str, dict]] = []
    workflow = Workflow(
        config,
        PassiveRejectHarness(),
        lambda name, **kw: events.append((name, kw)),
        github=passive_gh,
        git_factory=git_factory,
    )
    passive_job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert passive_job is not None
    workflow.run(passive_job)
    assert ask_calls == []
    assert passive_gh.merge_calls == []
    assert passive_job.meta["implementation_status"] == "pr_open"
    assert any(kw.get("stage") == "merge_ready" for _, kw in events)

    # 2. Active initial_instruction + auto_merge=True -> OpenCode MUST run first,
    #    push the fix, mark steering applied with new SHA, and ONLY THEN auto-merge.
    active_id = "mcp-active-pr-111122223333"
    client.enqueue_command(
        "submit",
        job_id=active_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer", "jobs:merge"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/21",
            "context": "Preserve public exports.",
            "initial_instruction": "Add docs/notes.txt documenting the rollout.",
            "auto_merge": True,
            "merge_method": "squash",
        },
    )
    active_gh = _FakeMaintainGitHub(remote, number=21, branch="feature/active", pr_author="alice")
    active_prompts: list[str] = []

    class ActiveHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            active_prompts.append(prompt)
            notes = checkout / "docs" / "notes.txt"
            notes.parent.mkdir(parents=True, exist_ok=True)
            notes.write_text("Rollout documented.\n", encoding="utf-8")
            return json.dumps({"changed": True, "addressed": [], "replies": []})

        def check(self, checkout, command):
            return _shell(checkout, command)

    active_workflow = Workflow(
        config,
        ActiveHarness(),
        lambda *a, **k: None,
        github=active_gh,
        git_factory=git_factory,
    )
    active_job = store.next_job(inbox_only=True, eligible=active_workflow.eligible)
    assert active_job is not None

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        active_workflow.run(active_job)

    assert len(active_prompts) == 1
    assert "Add docs/notes.txt documenting the rollout." in active_prompts[0]
    assert active_gh.merge_calls == []  # Must NOT merge before the pushed fix is evaluated!
    new_sha = _git(remote, "rev-parse", "refs/heads/feature/active")
    steering = active_job.record["mcp"]["steering"]
    assert len(steering) == 1
    assert steering[0]["status"] == "applied"
    assert steering[0]["applied"] is True
    assert steering[0]["applied_sha"] == new_sha
    assert isinstance(steering[0]["applied_at"], str) and steering[0]["applied_at"]

    # Second pass: new SHA is green and steering is applied -> now eligible for auto_merge!
    active_workflow.monitor(active_job)
    assert len(active_gh.merge_calls) == 1
    assert active_gh.merge_calls[0]["sha"] == new_sha
    assert active_gh.merge_calls[0]["method"] == "squash"
    assert active_job.meta["status"] == "completed"
    assert active_job.meta["implementation_status"] == "merged"


def test_post_pr_steer_job_triggers_maintenance_on_green_pr(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "arondir/steer-branch"))
    store, client, config = _make_store_and_client(tmp_path)
    job_id = "mcp-steer-open-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "implementation",
            "target_repo": "example/project",
            "spec": "Build feature X.",
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None
    # Simulate the PR already being open and green.
    job.local["branch"] = "arondir/steer-branch"
    job.local["head"] = _git(remote, "rev-parse", "refs/heads/arondir/steer-branch")
    job.update(
        status="in_progress",
        implementation_status="pr_open",
        implementation_pr="https://github.com/example/project/pull/30",
    )

    private_instruction = (
        "Private operator steering directive explaining internal rollout threshold requirements for enterprise partners today."
    )
    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"instruction": private_instruction},
    )

    github = _FakeMaintainGitHub(
        remote,
        number=30,
        branch="arondir/steer-branch",
        pr_author="worker",
    )
    seen_prompts: list[str] = []

    class SteerHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            seen_prompts.append(prompt)
            (checkout / "steered.txt").write_text("Applied.\n", encoding="utf-8")
            return json.dumps({"changed": True, "addressed": [], "replies": []})

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(config, SteerHarness(), lambda *a, **k: None, github=github, git_factory=git_factory)
    monitored = list(store.monitor_jobs(mcp_only=True))
    assert len(monitored) == 1
    job = monitored[0]

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.monitor(job)

    assert len(seen_prompts) == 1
    assert private_instruction in seen_prompts[0]
    new_sha = _git(remote, "rev-parse", "refs/heads/arondir/steer-branch")
    assert _git(remote, "show", f"{new_sha}:steered.txt") == "Applied."
    steering = job.record["mcp"]["steering"]
    assert len(steering) == 1
    assert steering[0]["status"] == "applied"
    assert steering[0]["applied"] is True
    assert steering[0]["applied_sha"] == new_sha
    assert steering[0]["applied_at"]

    proj = json.loads((tmp_path / "state" / "public-state" / "jobs" / f"{job_id}.json").read_text(encoding="utf-8"))
    assert proj["pending_steering_count"] == 0

    # Private steering text must still be rejected from public replies.
    with pytest.raises(WorkflowError, match="private assignment prose"):
        workflow._private_content(job, f"Fixed per: {private_instruction}")


def test_pr_maintenance_aborts_cleanly_on_concurrent_human_push(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/human-race"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={"allow_pr_maintenance": True},
    )
    job_id = "mcp-race-push-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/40",
            "initial_instruction": "Add helper.txt.",
        },
    )
    github = _FakeMaintainGitHub(remote, number=40, branch="feature/human-race", pr_author="alice")
    human_sha_holder: list[str] = []

    class RacingHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            (checkout / "helper.txt").write_text("worker edit\n", encoding="utf-8")
            # Simulate human pushing a new commit while OpenCode is working!
            human_sha = _push_commit_to_branch(
                tmp_path,
                remote,
                "feature/human-race",
                "human.txt",
                "human commit\n",
                "Human concurrent commit",
            )
            human_sha_holder.append(human_sha)
            return json.dumps({"changed": True, "addressed": [], "replies": []})

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(config, RacingHarness(), lambda *a, **k: None, github=github, git_factory=git_factory)
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.run(job)

    assert len(human_sha_holder) == 1
    human_sha = human_sha_holder[0]
    # Remote branch MUST still point at the human's commit (worker did not push over it).
    assert _git(remote, "rev-parse", "refs/heads/feature/human-race") == human_sha
    assert job.meta["status"] == "in_progress"
    assert job.meta["implementation_status"] == "pr_open"
    assert job.meta.get("blocker") is None
    assert "pending" not in job.local
    # Steering remains pending so the next cycle re-evaluates on top of the human commit.
    assert job.record["mcp"]["steering"][0]["applied"] is False


def test_auto_merge_settle_window_and_require_checks(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/no-ci"))
    clock = [1000.0]
    events: list[tuple[str, dict]] = []

    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={
            "allow_pr_maintenance": True,
            "allow_auto_merge": True,
            "auto_merge_require_checks": True,
            "merge_check_settle_seconds": 60,
        },
    )
    job_id = "mcp-settle-1111222233334444"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:merge"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/50",
            "auto_merge": True,
        },
    )
    github = _FakeMaintainGitHub(
        remote,
        number=50,
        branch="feature/no-ci",
        pr_author="alice",
        checks=[],
        required_checks=[],
        decision={"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"},
    )
    workflow = Workflow(
        config,
        None,
        lambda name, **kw: events.append((name, kw)),
        github=github,
        now=lambda: clock[0],
    )
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None

    # t=1000: first sighting -> must wait for settle window
    workflow.run(job)
    assert github.merge_calls == []
    assert events[-1][1]["next_condition"] == "check settle window"

    # t=1059: still inside settle window
    clock[0] = 1059.0
    workflow.monitor(job)
    assert github.merge_calls == []
    assert events[-1][1]["next_condition"] == "check settle window"

    # t=1061: settle window elapsed, but auto_merge_require_checks=True -> STILL must not merge
    clock[0] = 1061.0
    workflow.monitor(job)
    assert github.merge_calls == []
    assert events[-1][1]["next_condition"] == "passing checks"

    # Now flip auto_merge_require_checks=False and test a fresh head observation!
    config["mcp"]["auto_merge_require_checks"] = False
    job.local.pop("head_observed", None)
    clock[0] = 2000.0
    workflow.monitor(job)
    assert github.merge_calls == []
    assert events[-1][1]["next_condition"] == "check settle window"

    clock[0] = 2059.0
    workflow.monitor(job)
    assert github.merge_calls == []
    assert events[-1][1]["next_condition"] == "check settle window"

    # After settle window elapses with auto_merge_require_checks=False -> merges!
    clock[0] = 2060.0
    workflow.monitor(job)
    assert len(github.merge_calls) == 1
    assert job.meta["status"] == "completed"
    assert job.meta["implementation_status"] == "merged"


def test_auto_merge_blocks_when_config_scope_revoked_or_disarmed(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/guarded"))

    def make_setup(
        subdir: str,
        *,
        allow_auto_merge: bool = True,
        granted_scopes: list[str] | None = None,
        draft: bool = False,
        revoked_in_file: bool = False,
        revocation_check=None,
        pending_disarm: bool = False,
    ):
        root = tmp_path / subdir
        root.mkdir()
        store, client, config = _make_store_and_client(
            root,
            mcp={
                "allow_pr_maintenance": True,
                "allow_auto_merge": True,  # enabled during submit so job can be created
                "auto_merge_require_checks": True,
                "merge_check_settle_seconds": 0,
            },
        )
        job_id = f"mcp-guard-{subdir}-11112222"
        client.enqueue_command(
            "submit",
            job_id=job_id,
            session_id="sess-guard",
            granted_scopes=["jobs:submit", "jobs:steer", "jobs:merge"],
            session_repos=None,
            payload={
                "job_type": "handoff_pr",
                "pr_url": "https://github.com/example/project/pull/60",
                "auto_merge": True,
            },
        )
        job = store.next_job(inbox_only=True)
        assert job is not None
        config["mcp"]["allow_auto_merge"] = allow_auto_merge
        if granted_scopes is not None:
            job.record["mcp"]["granted_scopes"] = granted_scopes
            job.record["mcp"]["merge_granted_scopes"] = granted_scopes
            job.save_local()
        if revoked_in_file:
            auth_dir = root / "state" / "mcp-auth"
            auth_dir.mkdir(parents=True, exist_ok=True)
            (auth_dir / "revoked.json").write_text(
                json.dumps({"revoked_sessions": ["sess-guard"]}),
                encoding="utf-8",
            )
        if pending_disarm:
            client.enqueue_command(
                "steer",
                job_id=job_id,
                session_id="sess-guard",
                granted_scopes=["jobs:steer"],
                session_repos=None,
                payload={"auto_merge": False},
            )
        github = _FakeMaintainGitHub(remote, number=60, branch="feature/guarded", pr_author="alice", draft=draft)
        workflow = Workflow(
            config,
            None,
            lambda *a, **k: None,
            github=github,
            revocation_check=revocation_check,
        )
        return workflow, job, github

    # (a) config mcp.allow_auto_merge = False
    wf, job, gh = make_setup("cfg-off", allow_auto_merge=False)
    wf.run(job)
    assert gh.merge_calls == []
    assert job.meta["implementation_status"] == "pr_open"

    # (b) jobs:merge missing from granted_scopes
    wf, job, gh = make_setup("no-scope", granted_scopes=["jobs:submit", "jobs:steer"])
    wf.run(job)
    assert gh.merge_calls == []

    # (c1) session revoked via mcp-auth/revoked.json
    wf, job, gh = make_setup("revoked-file", revoked_in_file=True)
    wf.run(job)
    assert gh.merge_calls == []

    # (c2) session revoked via injected revocation_check
    wf, job, gh = make_setup("revoked-cb", revocation_check=lambda sid: sid == "sess-guard")
    wf.run(job)
    assert gh.merge_calls == []

    # (d) pending steer(auto_merge=False) in inbox/pending/
    wf, job, gh = make_setup("disarmed", pending_disarm=True)
    wf.run(job)
    assert gh.merge_calls == []

    # (e) PR is draft
    wf, job, gh = make_setup("draft", draft=True)
    wf.run(job)
    assert gh.merge_calls == []

    # (f) merge_method not in allowed_merge_methods
    wf, job, gh = make_setup("bad-method")
    wf.config["mcp"]["allowed_merge_methods"] = ["rebase"]
    wf.run(job)
    assert gh.merge_calls == []

    # (g) pending cancel in inbox/pending/
    wf, job, gh = make_setup("pending-cancel")
    cancel_client = InboxClient(
        tmp_path / "pending-cancel" / "state" / "inbox",
        tmp_path / "pending-cancel" / "state" / "public-state",
        tmp_path / "pending-cancel" / "state" / "logs",
    )
    cancel_client.enqueue_command(
        "cancel",
        job_id=job.mcp_id,
        session_id="sess-guard",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"reason": "Stop before merge"},
    )
    wf.run(job)
    assert gh.merge_calls == []

    # (h) checks still in_progress -> never merges, emits passing checks
    events_pending: list[tuple[str, dict]] = []
    wf, job, gh = make_setup("pending-check")
    gh.checks_list = [{"name": "test", "status": "in_progress", "conclusion": None}]
    wf.emit = lambda name, **kw: events_pending.append((name, kw))
    wf.run(job)
    assert gh.merge_calls == []
    assert events_pending[-1][1]["next_condition"] == "passing checks"


def test_auto_merge_succeeds_and_recovers_idempotently_after_crash(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/merge-recover"))

    def make_job(subdir: str, number: int):
        root = tmp_path / subdir
        root.mkdir()
        store, client, config = _make_store_and_client(
            root,
            mcp={
                "allow_pr_maintenance": True,
                "allow_auto_merge": True,
                "auto_merge_require_checks": True,
                "merge_check_settle_seconds": 0,
            },
        )
        job_id = f"mcp-merge-{subdir}-11112222"
        client.enqueue_command(
            "submit",
            job_id=job_id,
            session_id="sess-merge",
            granted_scopes=["jobs:submit", "jobs:merge"],
            session_repos=None,
            payload={
                "job_type": "handoff_pr",
                "pr_url": f"https://github.com/example/project/pull/{number}",
                "auto_merge": True,
                "merge_method": "squash",
            },
        )
        job = store.next_job(inbox_only=True)
        assert job is not None
        return store, config, job

    # 1. HTTP 409 clears merge intent and stays pr_open.
    _, cfg_409, job_409 = make_job("http409", 70)
    gh_409 = _FakeMaintainGitHub(remote, number=70, branch="feature/merge-recover", pr_author="alice")
    intent_seen_409: list[dict] = []

    def fail_409(repo, number, sha, method):
        intent_seen_409.append(dict(job_409.local.get("pending") or {}))
        raise GitHubError("GitHub PUT failed (HTTP 409)")

    gh_409.on_merge = fail_409
    wf_409 = Workflow(cfg_409, None, lambda *a, **k: None, github=gh_409)
    wf_409.run(job_409)
    assert intent_seen_409 and intent_seen_409[0]["kind"] == "merge"
    assert "pending" not in job_409.local
    assert job_409.meta["status"] == "in_progress"
    assert job_409.meta["implementation_status"] == "pr_open"

    # 2. HTTP 403 clears merge intent and blocks cleanly.
    _, cfg_403, job_403 = make_job("http403", 71)
    gh_403 = _FakeMaintainGitHub(remote, number=71, branch="feature/merge-recover", pr_author="alice")

    def fail_403(repo, number, sha, method):
        raise GitHubError("GitHub PUT failed (HTTP 403)")

    gh_403.on_merge = fail_403
    wf_403 = Workflow(cfg_403, None, lambda *a, **k: None, github=gh_403)
    wf_403.run(job_403)
    assert "pending" not in job_403.local
    assert job_403.meta["status"] == "blocked"
    assert job_403.meta["implementation_status"] == "blocked"
    assert "permission" in job_403.meta["blocker"].lower()
    # Subsequent monitor pass preserves the blocked state and does NOT retry merge_pull.
    wf_403.monitor(job_403)
    assert len(gh_403.merge_calls) == 1
    assert job_403.meta["status"] == "blocked"
    assert job_403.meta["implementation_status"] == "blocked"
    assert "permission" in job_403.meta["blocker"].lower()

    # 2b. Unanswered needs_clarification stays blocked across monitor passes even if checks change.
    _, cfg_clar, job_clar = make_job("clar", 73)
    gh_clar = _FakeMaintainGitHub(remote, number=73, branch="feature/merge-recover", pr_author="alice")
    job_clar.update(status="needs_clarification", implementation_status="blocked", blocker="Confirm API contract?")
    job_clar.local["waiting"] = "stale-fingerprint-before-checks-changed"
    job_clar.save_local()
    wf_clar = Workflow(cfg_clar, None, lambda *a, **k: None, github=gh_clar)
    wf_clar.monitor(job_clar)
    wf_clar.monitor(job_clar)
    assert gh_clar.merge_calls == []
    assert job_clar.meta["status"] == "needs_clarification"
    assert job_clar.meta["blocker"] == "Confirm API contract?"

    # 3. Intent persisted before merge_pull + idempotent crash recovery after GitHub merged.
    _, cfg_ok, job_ok = make_job("crash", 72)
    gh_ok = _FakeMaintainGitHub(remote, number=72, branch="feature/merge-recover", pr_author="alice")
    intent_before_merge: list[dict] = []

    def crash_after_github_merge(repo, number, sha, method):
        intent_before_merge.append(dict(job_ok.local.get("pending") or {}))
        gh_ok.state = "closed"
        gh_ok.merged_at = "2026-12-11T12:34:56Z"
        raise ConnectionError("response lost after merge")

    gh_ok.on_merge = crash_after_github_merge
    wf_ok = Workflow(cfg_ok, None, lambda *a, **k: None, github=gh_ok)
    with pytest.raises(ConnectionError, match="response lost after merge"):
        wf_ok.run(job_ok)

    assert len(intent_before_merge) == 1
    assert intent_before_merge[0]["kind"] == "merge"
    assert intent_before_merge[0]["method"] == "squash"
    assert job_ok.local["pending"]["kind"] == "merge"
    assert len(gh_ok.merge_calls) == 1

    # Restart: transitions directly to completed/merged without calling merge_pull a second time!
    wf_restart = Workflow(cfg_ok, None, lambda *a, **k: None, github=gh_ok)
    wf_restart.monitor(job_ok)
    assert len(gh_ok.merge_calls) == 1
    assert "pending" not in job_ok.local
    assert job_ok.meta["status"] == "completed"
    assert job_ok.meta["implementation_status"] == "merged"
    assert job_ok.meta["merged_at"] == "2026-12-11T12:34:56Z"


def test_closed_without_merge_is_terminal_and_asks_for_feedback_once(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/closed-pr"))
    store, client, config = _make_store_and_client(
        tmp_path, mcp={"allow_pr_maintenance": True, "allow_auto_merge": False},
    )
    job_id = "mcp-closed-pr-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/42",
            "context": "Keep API backwards-compatible.",
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None

    gh = _FakeMaintainGitHub(remote, number=42, branch="feature/closed-pr", pr_author="alice")
    gh.state = "closed"
    gh.merged_at = None
    wf = Workflow(config, None, lambda *a, **k: None, github=gh)
    wf.monitor(job)

    assert job.meta["status"] == "completed"
    assert job.meta["implementation_status"] == "pr_closed"
    assert job.meta.get("blocker") is None
    assert store._is_terminal(job) is True
    assert store._monitorable(job) is False
    assert len(gh.comments_posted) == 1
    assert "closed without being merged" in gh.comments_posted[0]["body"]
    assert "arondir-pr-closed" in gh.comments_posted[0]["body"]

    # A second pass (e.g. a stale caller) must not ask again.
    wf.monitor(job)
    assert len(gh.comments_posted) == 1


def test_closed_without_merge_does_not_ask_when_feedback_exists(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/closed-pr"))
    store, client, config = _make_store_and_client(
        tmp_path, mcp={"allow_pr_maintenance": True, "allow_auto_merge": False},
    )
    job_id = "mcp-closed-feedback-111122223333"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/43",
            "context": "Keep API backwards-compatible.",
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None

    gh = _FakeMaintainGitHub(
        remote, number=43, branch="feature/closed-pr", pr_author="alice",
        discussion=[{"id": 1, "user": {"login": "alice"}, "body": "Closing: superseded by #40."}],
    )
    gh.state = "closed"
    gh.merged_at = None
    Workflow(config, None, lambda *a, **k: None, github=gh).monitor(job)

    assert job.meta["status"] == "completed"
    assert job.meta["implementation_status"] == "pr_closed"
    assert gh.comments_posted == []


def test_cross_session_steer_auto_merge_revocation_and_scope_enforcement(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/cross-session"))

    # (a) Session A submits auto_merge=False; Session B (with jobs:merge) enables auto_merge=True.
    #     Revoking Session B MUST block merge (and revoking Session A also blocks merge).
    root_a = tmp_path / "case-revoke-b"
    root_a.mkdir()
    store_a, client_a, cfg_a = _make_store_and_client(
        root_a,
        mcp={"allow_auto_merge": True, "auto_merge_require_checks": True, "allow_pr_maintenance": True},
    )
    job_a_id = "mcp-cross-revb-11112222"
    client_a.enqueue_command(
        "submit",
        job_id=job_a_id,
        session_id="sess-A",
        granted_scopes=["jobs:submit", "jobs:steer", "jobs:merge"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/81",
            "auto_merge": False,
        },
    )
    assert store_a.ingest_inbox() == 1
    client_a.enqueue_command(
        "steer",
        job_id=job_a_id,
        session_id="sess-B",
        granted_scopes=["jobs:steer", "jobs:merge"],
        session_repos=None,
        payload={"auto_merge": True},
    )
    assert store_a.ingest_inbox() == 1
    job_a = store_a._find_mcp_job(job_a_id)
    assert job_a is not None
    assert job_a.record["mcp"]["session_id"] == "sess-A"
    assert job_a.record["mcp"]["merge_session_id"] == "sess-B"
    assert "jobs:merge" in job_a.record["mcp"]["merge_granted_scopes"]

    # Revoke Session B -> merge blocked
    gh_rev_b = _FakeMaintainGitHub(remote, number=81, branch="feature/cross-session", pr_author="alice")
    wf_rev_b = Workflow(
        cfg_a, None, lambda *a, **k: None, github=gh_rev_b,
        revocation_check=lambda sid: sid == "sess-B",
    )
    wf_rev_b.run(job_a)
    assert gh_rev_b.merge_calls == []
    assert job_a.meta["implementation_status"] == "pr_open"

    # Revoke original submitting Session A -> merge also blocked
    gh_rev_a = _FakeMaintainGitHub(remote, number=81, branch="feature/cross-session", pr_author="alice")
    wf_rev_a = Workflow(
        cfg_a, None, lambda *a, **k: None, github=gh_rev_a,
        revocation_check=lambda sid: sid == "sess-A",
    )
    wf_rev_a.run(job_a)
    assert gh_rev_a.merge_calls == []

    # (b) Session A (NO jobs:merge) submits; Session B (WITH jobs:merge) enables auto_merge=True.
    #     Merge MUST succeed when both Session A and Session B are active and not revoked.
    root_b = tmp_path / "case-elevate-b"
    root_b.mkdir()
    store_b, client_b, cfg_b = _make_store_and_client(
        root_b,
        mcp={"allow_auto_merge": True, "auto_merge_require_checks": True, "allow_pr_maintenance": True},
    )
    job_b_id = "mcp-cross-ok-1111222233"
    client_b.enqueue_command(
        "submit",
        job_id=job_b_id,
        session_id="sess-A-nomerge",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/82",
            "auto_merge": False,
        },
    )
    assert store_b.ingest_inbox() == 1
    client_b.enqueue_command(
        "steer",
        job_id=job_b_id,
        session_id="sess-B-merge",
        granted_scopes=["jobs:steer", "jobs:merge"],
        session_repos=None,
        payload={"auto_merge": True},
    )
    assert store_b.ingest_inbox() == 1
    job_b = store_b._find_mcp_job(job_b_id)
    assert job_b is not None
    assert "jobs:merge" not in job_b.record["mcp"]["granted_scopes"]
    assert "jobs:merge" in job_b.record["mcp"]["merge_granted_scopes"]
    assert job_b.record["mcp"]["merge_session_id"] == "sess-B-merge"

    gh_ok = _FakeMaintainGitHub(remote, number=82, branch="feature/cross-session", pr_author="alice")
    wf_ok = Workflow(cfg_b, None, lambda *a, **k: None, github=gh_ok, revocation_check=lambda _sid: False)
    wf_ok.run(job_b)
    assert len(gh_ok.merge_calls) == 1
    assert job_b.meta["status"] == "completed"
    assert job_b.meta["implementation_status"] == "merged"

    # Disabling auto_merge via steer clears merge_session_id and merge_granted_scopes
    client_a.enqueue_command(
        "steer",
        job_id=job_a_id,
        session_id="sess-A",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"auto_merge": False},
    )
    assert store_a.ingest_inbox() == 1
    refreshed_a = store_a._find_mcp_job(job_a_id)
    assert refreshed_a is not None
    assert refreshed_a.record["mcp"]["merge_session_id"] is None
    assert refreshed_a.record["mcp"]["merge_granted_scopes"] is None


def test_get_job_projection_updates_spec_fields_progress_summary_and_events(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/proj-fields"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={"allow_auto_merge": False, "allow_pr_maintenance": True},
    )
    job_id = "mcp-proj11112222333344"
    secret_instruction = "PRIVATE_STEER_TOKEN_XYZ: rename helper to internal_x"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-proj",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/95",
            "initial_instruction": secret_instruction,
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None

    gh = _FakeMaintainGitHub(
        remote,
        number=95,
        branch="feature/proj-fields",
        pr_author="alice",
        checks=[{"name": "ci/test", "status": "completed", "conclusion": "success"}],
        required_checks=["ci/test"],
        decision={"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"},
    )

    class SteerApplyHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            assert secret_instruction in prompt
            (checkout / "README.md").write_text("Updated per steer.\n", encoding="utf-8")
            return json.dumps({"changed": True, "addressed": [], "replies": []})

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    wf = Workflow(config, SteerApplyHarness(), lambda *a, **k: None, github=gh, git_factory=git_factory)
    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        wf.run(job)
        # Second monitor pass observes checks + review_decision and updates progress_summary to merge_ready
        wf.monitor(job)

    projected = client.get_job(job_id, include_events=True, include_artifacts=True)
    assert projected is not None
    assert projected["branch"] == "feature/proj-fields"
    assert projected["head_sha"] == gh._current_head_sha()
    assert projected["checks"] == [["ci/test", "completed", "success"]]
    assert projected["review_decision"] == "APPROVED"
    assert projected["verification"] == {"passed_count": 1}
    assert "merge_ready" in projected["progress_summary"]
    assert len(projected["steering"]) == 1
    assert projected["steering"][0]["status"] == "applied"
    assert projected["steering"][0]["applied_sha"] == gh._current_head_sha()
    assert projected["steering"][0]["applied_at"] is not None
    assert "instruction" not in projected["steering"][0]
    assert secret_instruction not in json.dumps(projected)
    assert any(ev.get("stage") == "merge_ready" for ev in projected["events"])

    # Verify events list stays bounded to last 50 entries
    for idx in range(60):
        wf._event(job, "pr_open", next_condition=f"poll-{idx}")
    projected_after = client.get_job(job_id, include_events=True)
    assert projected_after is not None
    assert len(projected_after["events"]) == 50
    assert projected_after["events"][-1]["next_condition"] == "poll-59"


def test_pre_pr_steering_included_in_implement_and_marked_applied(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main",))
    store, client, config = _make_store_and_client(
        tmp_path,
        checks={"*": ['test -f feature.txt && grep -q "steered-ok" feature.txt']},
    )
    job_id = "mcp-preprsteer11223344"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-pre",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "implementation",
            "target_repo": "example/project",
            "spec": "Create feature.txt.",
        },
    )
    assert store.ingest_inbox() == 1
    # Steer BEFORE _implement() runs (pre-PR)
    steer_instruction = "Ensure feature.txt contains steered-ok"
    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-pre",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"instruction": steer_instruction},
    )
    job = store.next_job(inbox_only=True)
    assert job is not None

    prompts: list[tuple[str, str]] = []

    class PrePrSteerHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            prompts.append((stage, prompt))
            if stage == "planning":
                plan = checkout / "docs" / "plans" / "feat.md"
                plan.parent.mkdir(parents=True, exist_ok=True)
                plan.write_text("# Plan\nAdd feature.txt\n", encoding="utf-8")
                return json.dumps({"plan_path": "docs/plans/feat.md", "public_title": "Add feature"})
            if stage == "implementing":
                (checkout / "feature.txt").write_text("steered-ok\n", encoding="utf-8")
                return json.dumps({"public_summary": "Added feature file."})
            raise AssertionError(stage)

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    github = _FakeImplGitHub(remote)
    wf = Workflow(config, PrePrSteerHarness(), lambda *a, **k: None, github=github, git_factory=git_factory)

    # _issue_fingerprint must change when pending steering is present vs empty
    fp_with_steer = wf._issue_fingerprint(job, {})
    saved_steer = list(job.record["mcp"]["steering"])
    job.record["mcp"]["steering"] = []
    fp_without_steer = wf._issue_fingerprint(job, {})
    job.record["mcp"]["steering"] = saved_steer
    assert fp_with_steer != fp_without_steer

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        wf.run(job)

    assert len(prompts) == 2
    assert all(steer_instruction in prompt for _, prompt in prompts)

    # Pre-PR steering must be marked applied with pushed commit SHA
    pushed_sha = _git(remote, "rev-parse", f"refs/heads/{job.local['branch']}")
    entry = job.record["mcp"]["steering"][0]
    assert entry["applied"] is True
    assert entry["status"] == "applied"
    assert entry["applied_sha"] == pushed_sha
    assert entry["applied_at"] is not None

    projected = client.get_job(job_id)
    assert projected is not None
    assert projected["pending_steering_count"] == 0
    assert projected["steering"][0]["status"] == "applied"
    assert projected["steering"][0]["applied_sha"] == pushed_sha
    assert "instruction" not in projected["steering"][0]


def test_maintain_caches_required_checks_across_auto_merge(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/cache-req"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={"allow_auto_merge": True, "auto_merge_require_checks": True, "allow_pr_maintenance": True},
    )
    job_id = "mcp-reqcache1122334455"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-cache",
        granted_scopes=["jobs:submit", "jobs:merge"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/99",
            "auto_merge": True,
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None

    req_calls = []

    class CountingGitHub(_FakeMaintainGitHub):
        def required_checks(self, repo, number):
            req_calls.append((repo, number))
            return super().required_checks(repo, number)

    gh = CountingGitHub(remote, number=99, branch="feature/cache-req", pr_author="alice")
    wf = Workflow(config, None, lambda *a, **k: None, github=gh)
    wf.run(job)
    assert len(gh.merge_calls) == 1
    assert len(req_calls) == 1


def test_mcp_revoked_session_blocks_eligibility_and_actions_across_job_types(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/revoke-check"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={"enabled": True, "allow_auto_merge": True, "allow_pr_maintenance": True},
    )

    # 1. Implementation job referencing a public GitHub issue not assigned to worker-bot:
    #    eligible while session is active, ineligible once session is revoked.
    impl_id = "mcp-revimpl1122334455"
    client.enqueue_command(
        "submit",
        job_id=impl_id,
        session_id="sess-impl",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "implementation",
            "target_repo": "example/project",
            "source_issue_url": "https://github.com/example/project/issues/12",
            "spec": "Implement feature.",
        },
    )
    # 2. PR maintenance job
    maint_id = "mcp-revmaint112233445"
    client.enqueue_command(
        "submit",
        job_id=maint_id,
        session_id="sess-maint",
        granted_scopes=["jobs:submit", "jobs:merge"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/101",
            "auto_merge": True,
        },
    )
    # 3. PR review job
    rev_id = "mcp-revreview11223344"
    client.enqueue_command(
        "submit",
        job_id=rev_id,
        session_id="sess-rev",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "review",
            "pr_url": "https://github.com/example/project/pull/101",
            "scope": "Audit auth.",
            "publish_review": False,
        },
    )
    assert store.ingest_inbox() == 3
    impl_job = store._find_mcp_job(impl_id)
    maint_job = store._find_mcp_job(maint_id)
    rev_job = store._find_mcp_job(rev_id)
    assert impl_job is not None and maint_job is not None and rev_job is not None

    class _IssueAndPrGitHub(_FakeMaintainGitHub):
        def issue(self, repo, number):
            return {
                "state": "open",
                "title": "Unassigned issue",
                "body": "Public issue body",
                "assignees": [],
                "user": {"login": "alice"},
                "author_association": "OWNER",
            }

        def comments(self, repo, number):
            return []

    gh = _IssueAndPrGitHub(remote, number=101, branch="feature/revoke-check", pr_author="alice")
    revoked: set[str] = set()
    wf = Workflow(config, None, lambda *a, **k: None, github=gh, revocation_check=lambda sid: sid in revoked)

    # All three are eligible while their sessions are active.
    assert wf.eligible(impl_job) is True
    assert wf.eligible(maint_job) is True
    assert wf.eligible(rev_job) is True

    # Revoking each session immediately revokes eligibility and blocks execution without touching GitHub merges.
    revoked.update({"sess-impl", "sess-maint", "sess-rev"})
    assert wf.eligible(impl_job) is False
    assert wf.eligible(maint_job) is False
    assert wf.eligible(rev_job) is False

    wf.run(maint_job)
    assert gh.merge_calls == []
    assert wf._review_permission(rev_job, "example/project", 101, gh.pull("example/project", 101)) == "MCP session is no longer authorized"


def test_pr_maintenance_trusted_review_bot_inline_fixed_and_summary_ignored(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/kodus-pr"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={"allow_pr_maintenance": True, "allow_auto_merge": False},
    )
    config["pr_maintenance"] = {"auto_merge_assigned_prs": [], "trusted_review_bots": ["wp-kodus[bot]"]}
    job_id = "mcp-kodus-inline-11112222"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/869",
            "context": "Maintain dashboard grid.",
        },
    )
    gh = _FakeMaintainGitHub(
        remote,
        number=869,
        branch="feature/kodus-pr",
        pr_author="alice",
        inline_comments=[
            {
                "id": 301,
                "user": {"login": "wp-kodus[bot]", "type": "Bot"},
                "author_association": "NONE",
                "body": "Update the toggle button label.",
            }
        ],
        review_threads=[
            {
                "id": "T_301",
                "isResolved": False,
                "comments": {"nodes": [{"databaseId": 301}]},
            }
        ],
    )
    prompts: list[str] = []

    class BotReviewHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            prompts.append(prompt)
            (checkout / "README.md").write_text("Updated toggle label.\n", encoding="utf-8")
            return json.dumps({
                "changed": True,
                "addressed": [301],
                "replies": [{"id": 301, "body": "Updated the toggle label to match the next column state."}],
            })

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(config, BotReviewHarness(), lambda *a, **k: None, github=gh, git_factory=git_factory)
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.run(job)

    assert len(prompts) == 1
    assert "Update the toggle button label." in prompts[0]
    assert len(gh.replies) == 1
    assert gh.replies[0][2] == 301
    assert gh.resolved_threads == ["T_301"]
    assert 301 in job.local["addressed"]

    # Post-handoff summary banner from the same trusted bot must NOT trigger maintenance.
    gh.discussion_list.append({
        "id": 401,
        "user": {"login": "wp-kodus[bot]", "type": "Bot"},
        "author_association": "NONE",
        "body": "Code Review Completed! 0 suggested fixes.",
    })
    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.monitor(job)
    assert len(prompts) == 1


def test_pr_maintenance_noop_steering_clears_without_blocking(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/noop-steer"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={
            "allow_pr_maintenance": True,
            "allow_auto_merge": True,
            "auto_merge_require_checks": True,
            "merge_check_settle_seconds": 0,
        },
    )
    job_id = "mcp-noop-steer-11112222"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer", "jobs:merge"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/870",
            "initial_instruction": "Demo video is waived; verify description already notes it.",
            "auto_merge": True,
        },
    )
    gh = _FakeMaintainGitHub(remote, number=870, branch="feature/noop-steer", pr_author="alice")
    head_sha = gh._current_head_sha()
    events: list[tuple[str, dict]] = []

    class NoopHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            return json.dumps({
                "changed": False,
                "blocked": False,
                "reason": "The PR description already notes the demo video waiver.",
            })

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(
        config,
        NoopHarness(),
        lambda name, **kw: events.append((name, kw)),
        github=gh,
        git_factory=git_factory,
    )
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.run(job)

    assert job.meta["status"] == "in_progress"
    assert job.meta["implementation_status"] == "pr_open"
    assert job.meta.get("blocker") is None
    assert "steering_evaluated" not in job.local
    steering = job.record["mcp"]["steering"]
    assert steering[0]["status"] == "applied"
    assert steering[0]["applied"] is True
    assert steering[0]["applied_sha"] == head_sha
    assert store._mcp_has_urgent_update(job) is False
    proj = json.loads((tmp_path / "state" / "public-state" / "jobs" / f"{job_id}.json").read_text(encoding="utf-8"))
    assert proj["pending_steering_count"] == 0
    assert gh.merge_calls == []

    # Next monitor pass can evaluate merge_ready / auto-merge cleanly.
    workflow.monitor(job)
    assert len(gh.merge_calls) == 1
    assert job.meta["status"] == "completed"
    assert job.meta["implementation_status"] == "merged"


def test_pr_maintenance_blocked_steering_does_not_rerun_on_green_ci_progress_or_spin_urgent(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/blocked-steer"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={"allow_pr_maintenance": True, "allow_auto_merge": False},
    )
    job_id = "mcp-blk-steer-11112222"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/871",
            "initial_instruction": "Apply required refactor.",
        },
    )
    gh = _FakeMaintainGitHub(
        remote,
        number=871,
        branch="feature/blocked-steer",
        pr_author="alice",
        checks=[{"name": "ci", "status": "queued", "conclusion": None}],
    )
    ask_calls: list[str] = []
    events: list[tuple[str, dict]] = []

    class BlockedHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            ask_calls.append(prompt)
            return json.dumps({
                "changed": False,
                "blocked": True,
                "reason": "Missing target contract detail for the refactor.",
            })

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(
        config,
        BlockedHarness(),
        lambda name, **kw: events.append((name, kw)),
        github=gh,
        git_factory=git_factory,
    )
    job = store.next_job(inbox_only=True, eligible=workflow.eligible)
    assert job is not None

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.run(job)

    assert len(ask_calls) == 1
    assert job.meta["implementation_status"] == "blocked"
    assert job.meta["blocker"] == "Missing target contract detail for the refactor."
    assert store._mcp_has_urgent_update(job) is False
    assert events[-1][1]["stage"] == "blocked"

    # Transitioning checks queued -> in_progress -> completed/success must NOT rerun sandbox.
    for new_checks in (
        [{"name": "ci", "status": "in_progress", "conclusion": None}],
        [{"name": "ci", "status": "completed", "conclusion": "success"}],
    ):
        gh.checks_list = new_checks
        workflow.monitor(job)
        assert len(ask_calls) == 1
        assert job.meta["implementation_status"] == "blocked"
        assert events[-1][1]["stage"] == "blocked"
        assert job.record["mcp"]["progress_summary"].startswith("blocked")
        assert store._mcp_has_urgent_update(job) is False

    # A NEW failing check changes the fingerprint and triggers maintenance.
    gh.checks_list = [{"name": "ci", "status": "completed", "conclusion": "failure"}]
    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.monitor(job)
    assert len(ask_calls) == 2

    # A NEW steer_job instruction wakes urgent monitoring immediately.
    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"instruction": "Use the legacy contract instead."},
    )
    assert store.ingest_inbox() == 1
    refreshed = store._find_mcp_job(job_id)
    assert refreshed is not None
    assert store._mcp_has_urgent_update(refreshed) is True


def test_steer_job_passive_context_updates_body_without_triggering_sandbox_or_blocking_auto_merge(tmp_path: Path):
    remote, _ = _make_bare_repo(tmp_path, branches=("main", "feature/passive-steer"))
    store, client, config = _make_store_and_client(
        tmp_path,
        mcp={
            "allow_pr_maintenance": True,
            "allow_auto_merge": False,
            "auto_merge_require_checks": True,
            "merge_check_settle_seconds": 0,
        },
    )
    job_id = "mcp-ctx-steer-11112222"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer"],
        session_repos=None,
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/project/pull/872",
            "context": "Initial passive context.",
        },
    )
    assert store.ingest_inbox() == 1
    private_waiver = (
        "Private waiver note explaining why internal stakeholder teams approved skipping demo recording on this PR."
    )
    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"context": private_waiver},
    )
    assert store.ingest_inbox() == 1
    job = store._find_mcp_job(job_id)
    assert job is not None
    assert "Initial passive context." in job.record["body"]
    assert private_waiver in job.record["body"]
    assert store._mcp_has_urgent_update(job) is False
    proj = json.loads((tmp_path / "state" / "public-state" / "jobs" / f"{job_id}.json").read_text(encoding="utf-8"))
    assert proj["pending_steering_count"] == 0

    gh = _FakeMaintainGitHub(remote, number=872, branch="feature/passive-steer", pr_author="alice")
    seen_prompts: list[str] = []

    class ContextHarness:
        def ask(self, stage, checkout, prompt, *, runtime=None, attachments=None):
            seen_prompts.append(prompt)
            (checkout / "README.md").write_text("Fixed CI.\n", encoding="utf-8")
            return json.dumps({"changed": True, "addressed": [], "replies": []})

        def check(self, checkout, command):
            return _shell(checkout, command)

    def git_factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    workflow = Workflow(config, ContextHarness(), lambda *a, **k: None, github=gh, git_factory=git_factory)
    # Clean PR: passive context must NOT run OpenCode.
    workflow.run(job)
    assert seen_prompts == []

    # When a CI failure later triggers maintenance, passive context is present and kept private.
    gh.checks_list = [{"name": "ci", "status": "completed", "conclusion": "failure"}]
    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        workflow.monitor(job)
    assert len(seen_prompts) == 1
    assert private_waiver in seen_prompts[0]
    with pytest.raises(WorkflowError, match="private assignment prose"):
        workflow._private_content(job, f"Skipped because: {private_waiver}")

