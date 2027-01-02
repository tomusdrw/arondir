"""Tests for spec auto-merge review gating, staged in_beta transitions, and closed-PR recovery."""
from unittest.mock import Mock

import pytest

from arondir import maintenance
from arondir.github import GitHubError
from arondir.workflow import Workflow, WorkflowError

HEAD = "a" * 40
MERGE_SHA = "b" * 40
STALE_SHA = "c" * 40
REPO = "org/app"
ISSUE_URL = f"https://github.com/{REPO}/issues/42"
PR_URL = f"https://github.com/{REPO}/pull/12"
BOT_LOGIN = "arondir-bot[bot]"


class _FakeJob:
    def __init__(self, meta=None, local=None, *, key=None, body="Implement feature X."):
        self.key = key or ("d" * 64)
        self.body = body
        self.meta = dict(meta or {})
        self.local = dict(local or {})
        self.is_mcp = False
        self.saved = 0

    def save_local(self):
        self.saved += 1

    def update(self, **fields):
        for key, value in fields.items():
            if value is None:
                self.meta.pop(key, None)
            else:
                self.meta[key] = value


class _FakeApp:
    def __init__(self, login=BOT_LOGIN):
        self._login = login

    def login(self):
        return self._login


def _make_worker(tmp_path, github, *, issues=None, reviews=None, github_cfg=None, events=None, now=None):
    config = {
        "data_dir": str(tmp_path),
        "owner": "worker",
        "allowed_repos": ["org/*"],
    }
    if issues is not None:
        config["issues"] = issues
    if reviews is not None:
        config["reviews"] = reviews
    if github_cfg is not None:
        config["github"] = github_cfg
    recorded = events if events is not None else []
    emit = lambda kind, **fields: recorded.append({"kind": kind, **fields})
    return Workflow(config, None, emit, github=github, now=now), recorded


def _make_github(*, issue_state="open", assignees=("worker",), pull_overrides=None,
                 checks=None, required=None, decision=None, reviews=None, threads=None,
                 comments=None, merge_response=None):
    gh = Mock()
    gh.login.return_value = "worker"
    gh.issue.return_value = {
        "number": 42,
        "state": issue_state,
        "title": "Feature X",
        "body": "Add feature X.",
        "assignees": [{"login": login} for login in assignees],
    }
    pull = {
        "number": 12,
        "html_url": PR_URL,
        "title": "Add feature X behind beta flag",
        "state": "open",
        "draft": False,
        "merged": False,
        "merged_at": None,
        "merge_commit_sha": None,
        "mergeable": True,
        "user": {"login": "worker"},
        "labels": [],
        "head": {"ref": "arondir/test-branch", "sha": HEAD, "repo": {"full_name": REPO}},
        "base": {"ref": "main", "sha": "e" * 40, "repo": {"full_name": REPO}},
    }
    if pull_overrides:
        pull.update(pull_overrides)
    gh.pull.return_value = pull
    gh.checks.return_value = (
        [{"name": "ci", "status": "completed", "conclusion": "success"}] if checks is None else list(checks)
    )
    gh.required_checks.return_value = ["ci"] if required is None else list(required)
    gh.decision.return_value = (
        {"mergeStateStatus": "CLEAN", "reviewDecision": None} if decision is None else dict(decision)
    )
    gh.reviews.return_value = [] if reviews is None else list(reviews)
    gh.review_comments.return_value = []
    gh.review_threads.return_value = [] if threads is None else list(threads)
    gh.comments.return_value = [] if comments is None else list(comments)
    gh.comment.return_value = {"id": 901, "user": {"login": "worker"}, "body": ""}
    gh.retry_failed.return_value = []
    gh.merge_pull.return_value = (
        {"merged": True, "sha": MERGE_SHA} if merge_response is None else dict(merge_response)
    )
    gh.add_label.return_value = None
    gh.remove_label.return_value = None
    return gh


def _round_local():
    return {
        "branch": "arondir/old-branch",
        "base": "main",
        "head": HEAD,
        "start": "e" * 40,
        "plan_input": "fp",
        "plan_path": "plan.md",
        "private_plan": "secret plan",
        "public_title": "Title",
        "public_summary": "Summary",
        "head_observed": {"sha": HEAD, "at": 100.0},
        "addressed": [1, 2],
        "waiting": "fp",
        "pending": {"kind": "merge", "sha": HEAD, "method": "squash"},
        "verification": [{"command": "pytest", "output": "ok"}],
        "verification_failure": "boom",
        "awaiting_environment": {"input": "fp"},
        "maintenance_actions": {"head": HEAD},
        "refresh_preparation_base": True,
        "preparation_base": "e" * 40,
        "auto_merge_newly_enabled": True,
        "private_sources": ["org/private"],
        "stage_feedback": "adjust button",
        "triaged_fingerprint": "abc123",
    }


def _assert_round_local_cleared(local):
    for key in (
        "branch", "base", "head", "start", "plan_input", "plan_path", "private_plan",
        "public_title", "public_summary", "head_observed", "addressed", "waiting",
        "pending", "verification", "verification_failure", "awaiting_environment",
        "maintenance_actions", "refresh_preparation_base", "preparation_base",
        "auto_merge_newly_enabled",
    ):
        assert key not in local, f"expected {key} to be cleared"
    assert local["private_sources"] == ["org/private"]
    assert local["stage_feedback"] == "adjust button"
    assert local["triaged_fingerprint"] == "abc123"


def test_spec_auto_merge_requires_live_config_and_assigned_issue(tmp_path):
    gh = _make_github()
    worker, _ = _make_worker(
        tmp_path, gh,
        issues={"auto_merge_repos": [REPO], "default_merge_method": "squash"},
    )
    allowed_job = _FakeJob({"work_type": "implementation", "target_repo": REPO, "source_issue_url": ISSUE_URL})
    unlisted_repo_job = _FakeJob({"work_type": "implementation", "target_repo": "org/other", "source_issue_url": "https://github.com/org/other/issues/1"})
    opted_out_spec_job = _FakeJob({"work_type": "implementation", "target_repo": REPO, "source_issue_url": ISSUE_URL, "auto_merge": False})
    pr_maintenance_job = _FakeJob({"work_type": "pr_maintenance", "target_repo": REPO, "source_pr_url": PR_URL})

    assert worker._authorized_merge_method(allowed_job) == "squash"
    assert worker._authorized_merge_method(unlisted_repo_job) is None
    assert worker._authorized_merge_method(opted_out_spec_job) is None
    assert worker._authorized_merge_method(pr_maintenance_job) is None

    gh.issue.return_value = {"number": 42, "state": "open", "assignees": [{"login": "someone-else"}]}
    unassigned_issue_job = _FakeJob({"work_type": "implementation", "target_repo": REPO, "source_issue_url": ISSUE_URL})
    assert worker._authorized_merge_method(unassigned_issue_job) is None

    gh.issue.return_value = {"number": 42, "state": "closed", "assignees": [{"login": "worker"}]}
    assert worker._authorized_merge_method(allowed_job) is None

    # Defensive when config lacks "issues" entirely (legacy tests/configs).
    legacy_worker, _ = _make_worker(tmp_path, gh)
    assert legacy_worker._authorized_merge_method(allowed_job) is None


def test_spec_auto_merge_requires_app_approval_on_current_head(tmp_path, monkeypatch):
    gh = _make_github(
        checks=[{"name": "ci", "status": "completed", "conclusion": "success"}],
        required=["ci"],
        decision={"mergeStateStatus": "CLEAN", "reviewDecision": None},
    )
    monkeypatch.setattr(maintenance, "app_for", lambda config, task: _FakeApp(BOT_LOGIN) if task == "pr_review" else None)
    worker, _ = _make_worker(
        tmp_path, gh,
        issues={"auto_merge_repos": [REPO], "default_merge_method": "squash"},
        reviews={"enabled": True, "auto_review_repos": [REPO]},
        github_cfg={"pr_review": "app"},
    )
    job = _FakeJob({
        "work_type": "implementation",
        "target_repo": REPO,
        "source_issue_url": ISSUE_URL,
        "implementation_pr": PR_URL,
    })

    # No reviews at all.
    gh.reviews.return_value = []
    result_without_review = worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, gh.checks.return_value, gh.decision.return_value, required=["ci"],
    )
    assert result_without_review == "app review approval"

    # Approval on stale SHA.
    gh.reviews.return_value = [
        {"id": 1, "user": {"login": BOT_LOGIN}, "state": "APPROVED", "commit_id": STALE_SHA},
    ]
    result_approved_on_stale_sha = worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, gh.checks.return_value, gh.decision.return_value, required=["ci"],
    )
    assert result_approved_on_stale_sha == "app review approval"

    # Approval followed by CHANGES_REQUESTED on current head.
    gh.reviews.return_value = [
        {"id": 2, "user": {"login": BOT_LOGIN}, "state": "APPROVED", "commit_id": HEAD},
        {"id": 3, "user": {"login": BOT_LOGIN}, "state": "CHANGES_REQUESTED", "commit_id": HEAD},
    ]
    assert worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, gh.checks.return_value, gh.decision.return_value, required=["ci"],
    ) == "app review approval"

    # Approval on current head, but unresolved review thread.
    gh.reviews.return_value = [
        {"id": 4, "user": {"login": BOT_LOGIN}, "state": "APPROVED", "commit_id": HEAD},
    ]
    gh.review_threads.return_value = [{"id": "T1", "isResolved": False, "comments": {"nodes": []}}]
    assert worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, gh.checks.return_value, gh.decision.return_value, required=["ci"],
    ) == "review thread resolution"
    gh.merge_pull.assert_not_called()

    # Approval revoked between pre-login check and post-login recheck.
    gh.review_threads.return_value = []
    gh.reviews.side_effect = [
        [{"id": 5, "user": {"login": BOT_LOGIN}, "state": "APPROVED", "commit_id": HEAD}],
        [{"id": 5, "user": {"login": BOT_LOGIN}, "state": "APPROVED", "commit_id": HEAD},
         {"id": 6, "user": {"login": BOT_LOGIN}, "state": "CHANGES_REQUESTED", "commit_id": HEAD}],
    ]
    assert worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, gh.checks.return_value, gh.decision.return_value, required=["ci"],
    ) == "app review approval"
    gh.merge_pull.assert_not_called()

    # Approved on current head, no unresolved threads -> merges!
    gh.reviews.side_effect = None
    gh.reviews.return_value = [
        {"id": 7, "user": {"login": BOT_LOGIN}, "state": "APPROVED", "commit_id": HEAD},
        {"id": 8, "user": {"login": BOT_LOGIN}, "state": "COMMENTED", "commit_id": HEAD},
    ]
    result_approved_on_current_head = worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, gh.checks.return_value, gh.decision.return_value, required=["ci"],
    )
    assert result_approved_on_current_head == "merged"
    gh.merge_pull.assert_called_once_with(REPO, 12, sha=HEAD, method="squash")


def test_spec_auto_merge_uses_issues_settle_window_and_require_checks(tmp_path):
    now = [1000.0]
    gh = _make_github(checks=[], required=[])
    worker, _ = _make_worker(
        tmp_path, gh,
        issues={
            "auto_merge_repos": [REPO],
            "default_merge_method": "rebase",
            "merge_check_settle_seconds": 30,
            "auto_merge_require_checks": True,
        },
        now=lambda: now[0],
    )
    job = _FakeJob({
        "work_type": "implementation",
        "target_repo": REPO,
        "source_issue_url": ISSUE_URL,
        "implementation_pr": PR_URL,
    })

    assert worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, [], gh.decision.return_value, required=[],
    ) == "check settle window"
    now[0] = 1031.0
    assert worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, [], gh.decision.return_value, required=[],
    ) == "passing checks"
    worker.config["issues"]["auto_merge_require_checks"] = False
    assert worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, [], gh.decision.return_value, required=[],
    ) == "merged"
    gh.merge_pull.assert_called_once_with(REPO, 12, sha=HEAD, method="rebase")


def test_beta_merge_transitions_to_in_beta_posts_comment_and_adds_label(tmp_path):
    posted_comments = []
    added_labels = []
    gh = _make_github()
    gh.comment.side_effect = lambda repo, number, body: (
        posted_comments.append({"id": 501 + len(posted_comments), "repo": repo, "number": number, "body": body})
        or posted_comments[-1]
    )
    gh.add_label.side_effect = lambda repo, number, label: added_labels.append((repo, number, label))

    def on_merge(repo, number, *, sha, method):
        gh.pull.return_value = {
            **gh.pull.return_value,
            "state": "closed",
            "merged": True,
            "merged_at": "2027-01-02T10:00:00Z",
            "merge_commit_sha": MERGE_SHA,
        }
        return {"merged": True, "sha": MERGE_SHA}

    gh.merge_pull.side_effect = on_merge
    worker, events = _make_worker(
        tmp_path, gh,
        issues={"auto_merge_repos": [REPO], "default_merge_method": "squash", "beta_label": "in-beta"},
    )
    job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": ISSUE_URL,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "beta",
            "stage_round": 1,
        },
        _round_local(),
    )

    assert worker._try_auto_merge(
        job, REPO, 12, gh.pull.return_value, HEAD, gh.checks.return_value, gh.decision.return_value, required=["ci"],
    ) == "merged"

    assert job.meta["implementation_status"] == "in_beta"
    assert job.meta["status"] == "in_progress"
    assert job.meta.get("implementation_pr") is None
    assert len(job.meta["merged_prs"]) == 1
    assert job.meta["merged_prs"][0]["merge_commit_sha"] == MERGE_SHA
    assert job.meta["merged_prs"][0]["head_sha"] == HEAD
    assert job.meta["merged_prs"][0]["round"] == 1
    assert job.meta["merged_prs"][0]["number"] == 12
    assert "<!-- arondir-beta-round:1 -->" in posted_comments[0]["body"]
    assert added_labels == [(REPO, 42, "in-beta")]
    assert job.meta["beta_comment_id"] == job.meta["last_seen_comment_id"] == posted_comments[0]["id"]
    _assert_round_local_cleared(job.local)
    assert any(ev.get("stage") == "in_beta" for ev in events)


def test_beta_transition_recovers_without_double_posting_comment(tmp_path):
    newly_posted_comments = []
    gh = _make_github(
        pull_overrides={
            "state": "closed",
            "merged": True,
            "merged_at": "2027-01-02T10:00:00Z",
            "merge_commit_sha": MERGE_SHA,
        },
        comments=[
            {
                "id": 777,
                "user": {"login": "worker"},
                "body": "Implemented behind the beta flag in #12.\n\n<!-- arondir-beta-round:1 -->",
            }
        ],
    )
    gh.comment.side_effect = lambda repo, number, body: newly_posted_comments.append(body)
    worker, _ = _make_worker(
        tmp_path, gh,
        issues={"auto_merge_repos": [REPO], "beta_label": "in-beta"},
    )
    job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": ISSUE_URL,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "beta",
            "stage_round": 1,
            "merged_prs": [
                {
                    "round": 1,
                    "url": PR_URL,
                    "number": 12,
                    "head_sha": HEAD,
                    "merge_commit_sha": None,
                    "merged_at": "2027-01-02T10:00:00Z",
                    "title": "Add feature X behind beta flag",
                }
            ],
        },
        _round_local(),
    )

    worker._maintain(job)

    assert len(newly_posted_comments) == 0
    assert job.meta["beta_comment_id"] == 777
    assert job.meta["last_seen_comment_id"] == 777
    assert job.meta["implementation_status"] == "in_beta"
    assert job.meta.get("implementation_pr") is None
    assert len(job.meta["merged_prs"]) == 1
    assert job.meta["merged_prs"][0]["merge_commit_sha"] == MERGE_SHA
    _assert_round_local_cleared(job.local)


def test_beta_recover_merge_transitions_without_double_posting(tmp_path):
    newly_posted = []
    gh = _make_github(
        pull_overrides={
            "state": "closed",
            "merged": True,
            "merged_at": "2027-01-02T11:00:00Z",
            "merge_commit_sha": MERGE_SHA,
        },
        comments=[
            {
                "id": 888,
                "user": {"login": "worker"},
                "body": "Updated in #12.\n\n<!-- arondir-beta-round:2 -->",
            }
        ],
    )
    gh.comment.side_effect = lambda repo, number, body: newly_posted.append(body)
    worker, _ = _make_worker(tmp_path, gh, issues={"auto_merge_repos": [REPO], "beta_label": "in-beta"})
    job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": ISSUE_URL,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "beta",
            "stage_round": 2,
        },
        _round_local(),
    )

    assert worker._recover_merge(job, REPO, 12, gh.pull.return_value) is True
    assert newly_posted == []
    assert job.meta["beta_comment_id"] == 888
    assert job.meta["implementation_status"] == "in_beta"
    assert job.meta.get("implementation_pr") is None


@pytest.mark.parametrize("status_code", [403, 404, 422])
def test_beta_label_errors_emit_warning_and_do_not_block_transition(tmp_path, status_code):
    gh = _make_github(
        pull_overrides={
            "state": "closed",
            "merged": True,
            "merged_at": "2027-01-02T10:00:00Z",
            "merge_commit_sha": MERGE_SHA,
        }
    )
    gh.add_label.side_effect = GitHubError(f"GitHub POST failed (issue_labels, HTTP {status_code})")
    worker, events = _make_worker(tmp_path, gh, issues={"auto_merge_repos": [REPO], "beta_label": "in-beta"})
    job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": ISSUE_URL,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "beta",
            "stage_round": 1,
        },
        _round_local(),
    )

    worker._maintain(job)
    assert job.meta["implementation_status"] == "in_beta"
    assert any(ev.get("stage") == "warning" and ev.get("label") == "in-beta" for ev in events)


def test_release_merge_removes_beta_label_and_completes_spec(tmp_path):
    removed_labels = []
    gh = _make_github(
        pull_overrides={
            "state": "closed",
            "merged": True,
            "merged_at": "2027-01-02T12:00:00Z",
            "merge_commit_sha": MERGE_SHA,
        }
    )
    gh.remove_label.side_effect = lambda repo, number, label: removed_labels.append((repo, number, label))
    worker, events = _make_worker(tmp_path, gh, issues={"auto_merge_repos": [REPO], "beta_label": "in-beta"})
    job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": ISSUE_URL,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "release",
            "stage_round": 2,
            "merged_prs": [
                {
                    "round": 1,
                    "url": f"https://github.com/{REPO}/pull/10",
                    "number": 10,
                    "head_sha": STALE_SHA,
                    "merge_commit_sha": MERGE_SHA,
                    "merged_at": "2027-01-01T12:00:00Z",
                    "title": "Beta implementation",
                }
            ],
        },
        _round_local(),
    )

    worker._maintain(job)

    assert removed_labels == [(REPO, 42, "in-beta")]
    assert job.meta["status"] == "completed"
    assert job.meta["implementation_status"] == "merged"
    assert job.meta["merged_at"] == "2027-01-02T12:00:00Z"
    assert any(ev.get("stage") == "merged" for ev in events)


def test_closed_unmerged_pr_returns_to_in_beta_in_round_two_and_terminates_in_round_one(tmp_path):
    gh = _make_github(pull_overrides={"state": "closed", "merged": False, "merged_at": None})
    worker, events = _make_worker(tmp_path, gh, issues={"auto_merge_repos": [REPO], "beta_label": "in-beta"})

    round1_job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": ISSUE_URL,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "beta",
            "stage_round": 1,
        },
        _round_local(),
    )
    worker._maintain(round1_job)
    assert round1_job.meta["status"] == "completed"
    assert round1_job.meta["implementation_status"] == "pr_closed"

    prior_merged = [
        {
            "round": 1,
            "url": f"https://github.com/{REPO}/pull/10",
            "number": 10,
            "head_sha": STALE_SHA,
            "merge_commit_sha": MERGE_SHA,
            "merged_at": "2027-01-01T12:00:00Z",
            "title": "Beta implementation",
        }
    ]
    round2_job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": ISSUE_URL,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "release",
            "stage_round": 2,
            "merged_prs": prior_merged,
        },
        _round_local(),
    )
    worker._maintain(round2_job)
    assert round2_job.meta["status"] == "in_progress"
    assert round2_job.meta["implementation_status"] == "in_beta"
    assert round2_job.meta["delivery_stage"] == "beta"
    assert round2_job.meta.get("implementation_pr") is None
    assert round2_job.meta["merged_prs"] == prior_merged
    _assert_round_local_cleared(round2_job.local)
    assert any(ev.get("stage") == "in_beta" for ev in events)


@pytest.mark.parametrize(
    "head_value",
    ["__missing__", None, "not-a-dict", {"sha": None}, {"sha": ""}, {"sha": "not-a-sha"}],
)
def test_beta_complete_merged_pull_validates_head_sha_before_side_effects(tmp_path, head_value):
    gh = _make_github(
        pull_overrides={
            "state": "closed",
            "merged": True,
            "merged_at": "2027-01-02T10:00:00Z",
            "merge_commit_sha": MERGE_SHA,
        }
    )
    if head_value == "__missing__":
        gh.pull.return_value.pop("head", None)
    else:
        gh.pull.return_value["head"] = head_value

    worker, _ = _make_worker(
        tmp_path, gh, issues={"auto_merge_repos": [REPO], "beta_label": "in-beta"},
    )
    initial_local = _round_local()
    job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": ISSUE_URL,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "beta",
            "stage_round": 1,
        },
        dict(initial_local),
    )
    initial_meta = dict(job.meta)

    with pytest.raises(WorkflowError, match=r"org/app#12"):
        worker._complete_merged_pull(job, REPO, 12, gh.pull.return_value)

    gh.comments.assert_not_called()
    gh.comment.assert_not_called()
    gh.add_label.assert_not_called()
    gh.remove_label.assert_not_called()
    assert job.saved == 0
    assert job.local == initial_local
    assert job.meta == initial_meta


@pytest.mark.parametrize(
    ("issue_url", "stage_round", "expected_ref", "unexpected_ref"),
    [
        ("https://github.com/org/tracker/issues/42", 1, "org/app#12", "in #12."),
        ("https://github.com/org/tracker/issues/42", 2, "org/app#12", "in #12 "),
        ("https://github.com/ORG/APP/issues/42", 1, "in #12.", "org/app#12"),
    ],
)
def test_beta_comment_qualifies_cross_repo_pr_reference(
    tmp_path, issue_url, stage_round, expected_ref, unexpected_ref,
):
    posted = []
    gh = _make_github(
        pull_overrides={
            "state": "closed",
            "merged": True,
            "merged_at": "2027-01-02T10:00:00Z",
            "merge_commit_sha": MERGE_SHA,
        }
    )
    gh.comment.side_effect = lambda repo, number, body: posted.append(body) or {"id": 601}
    worker, _ = _make_worker(
        tmp_path, gh, issues={"auto_merge_repos": [REPO], "beta_label": "in-beta"},
    )
    job = _FakeJob(
        {
            "work_type": "implementation",
            "target_repo": REPO,
            "source_issue_url": issue_url,
            "implementation_pr": PR_URL,
            "delivery_mode": "staged",
            "delivery_stage": "beta",
            "stage_round": stage_round,
        },
        _round_local(),
    )

    worker._complete_merged_pull(job, REPO, 12, gh.pull.return_value)

    assert len(posted) == 1
    assert expected_ref in posted[0]
    assert unexpected_ref not in posted[0]


def test_app_review_approved_on_head_handles_explicit_none_user_login(tmp_path, monkeypatch):
    gh = _make_github()
    monkeypatch.setattr(maintenance, "app_for", lambda config, task: _FakeApp(BOT_LOGIN) if task == "pr_review" else None)
    worker, _ = _make_worker(
        tmp_path,
        gh,
        reviews={"enabled": True, "auto_review_repos": [REPO]},
        github_cfg={"pr_review": "app"},
    )
    reviews = [
        {"user": None, "state": "CHANGES_REQUESTED", "commit_id": HEAD},
        {"user": {"login": None}, "state": "CHANGES_REQUESTED", "commit_id": HEAD},
        {"user": {"login": BOT_LOGIN}, "state": "APPROVED", "commit_id": HEAD},
    ]
    assert worker._app_review_approved_on_head(REPO, 12, HEAD, reviews) is True
