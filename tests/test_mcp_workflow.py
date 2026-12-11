"""Tests for extensible Workflow dispatch, MCP implementation/attachments/clarifications, and MCP reviews."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from arondir.coordination import Store
from arondir.inbox import InboxClient
from arondir.targetgit import TargetGit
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
        _git(seed, "checkout", "-b", branch)
        (seed / f"{branch}.txt").write_text(f"Base branch {branch}\n", encoding="utf-8")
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
    config = {
        "data_dir": str(data_dir),
        "owner": "worker",
        "allowed_repos": ["example/project"],
        "checks": {"*": ["true"]},
        **extra_config,
    }
    store = Store(config, lambda *args, **kwargs: None)
    client = InboxClient(data_dir / "inbox", data_dir / "public-state", data_dir / "logs")
    return store, client, config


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

    class PrivateReviewHarness:
        def ask(self, stage, checkout, prompt):
            assert stage == "reviewing"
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
    assert review_result["body"] == "Greeting needs punctuation."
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

    class PublishedReviewHarness:
        def ask(self, stage, checkout, prompt):
            assert stage == "reviewing"
            return json.dumps({
                "verdict": "APPROVE",
                "body": "Looks good to merge.",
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
        json.dumps({"verdict": "APPROVE", "body": "Looks good after clarification."}),
    ])

    class ClarifyReviewHarness:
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
