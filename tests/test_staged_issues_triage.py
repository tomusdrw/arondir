import pytest

from arondir.github_auth import GitHubError
from arondir.local_model import InvalidReply
from arondir.staged_issues import authorized_beta_comments, monitor_beta_job, triage_beta_comments
from arondir.workflow import Workflow, WorkflowError, digest


def _config(tmp_path, *, beta_label="in-beta", chat_model=None):
    models = {
        "local-coder": {"endpoint": "local", "model": "qwen3-coder", "reasoning_effort": "high"},
    }
    routing = {"default": "local-coder"}
    if chat_model is not None:
        models["chat-fast"] = {"endpoint": "local", "model": chat_model, "reasoning_effort": "low"}
        routing["chat"] = "chat-fast"
    return {
        "data_dir": str(tmp_path),
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "endpoints": {"local": {"url": "http://127.0.0.1:8080/v1"}},
        "models": models,
        "routing": routing,
        "issues": {"staged_repos": ["org/app"], "beta_label": beta_label},
    }


class _FakeJob:
    def __init__(self, *, meta=None, local=None, body="Implement beta notifications."):
        self.key = "b" * 64
        self.body = body
        self.meta = {
            "work_type": "implementation",
            "target_repo": "org/app",
            "source_issue_url": "https://github.com/org/app/issues/42",
            "status": "in_progress",
            "delivery_mode": "staged",
            "delivery_stage": "beta",
            "stage_round": 1,
            "implementation_status": "in_beta",
            "implementation_pr": None,
            "merged_prs": [
                {
                    "round": 1,
                    "url": "https://github.com/org/app/pull/12",
                    "number": 12,
                    "head_sha": "1" * 40,
                    "merge_commit_sha": "2" * 40,
                    "merged_at": "2027-01-01T12:00:00Z",
                    "title": "Add beta notifications",
                }
            ],
            "beta_comment_id": 5,
            "last_seen_comment_id": 5,
        }
        if meta:
            self.meta.update(meta)
        self.local = dict(local or {})
        self.saved_locals = []
        self.updates = []

    def save_local(self):
        self.saved_locals.append(dict(self.local))

    def update(self, **fields):
        self.updates.append(dict(fields))
        self.meta.update(fields)


class _FakeGitHub:
    def __init__(self, *, issue=None, comments=None, login="mikemagix", react_error=None):
        self._issue = issue if issue is not None else {
            "number": 42,
            "title": "Beta notifications",
            "body": "Send notifications behind beta flag.",
            "state": "open",
            "assignees": [{"login": "mikemagix"}],
        }
        self._comments = list(comments or [])
        self._login = login
        self.react_error = react_error
        self.posted_comments = []
        self.reactions = []
        self.removed_labels = []
        self._next_id = 100

    def login(self):
        return self._login

    def issue(self, repo, number):
        return dict(self._issue)

    def comments(self, repo, number):
        return list(self._comments)

    def comment(self, repo, number, body):
        self.posted_comments.append((repo, number, body))
        item = {
            "id": self._next_id,
            "body": body,
            "author_association": "OWNER",
            "user": {"login": self._login, "type": "User"},
        }
        self._next_id += 1
        self._comments.append(item)
        return item

    def react_to_comment(self, repo, comment_id, content):
        if self.react_error is not None:
            raise self.react_error
        self.reactions.append((content, comment_id))
        return {"id": 1, "content": content}

    def remove_label(self, repo, number, label):
        self.removed_labels.append((repo, number, label))


def _make_worker(tmp_path, github, *, events=None, beta_label="in-beta", chat_model=None):
    recorded = events if events is not None else []
    cfg = _config(tmp_path, beta_label=beta_label, chat_model=chat_model)
    return Workflow(
        cfg,
        None,
        lambda kind, **fields: recorded.append((kind, fields)),
        github=github,
    )


def test_monitor_beta_ignores_untrusted_and_bot_comments(tmp_path, monkeypatch):
    comments = [
        {"id": 10, "body": "Ship it!", "author_association": "NONE", "user": {"login": "stranger", "type": "User"}},
        {"id": 11, "body": "Ship it!", "author_association": "COLLABORATOR", "user": {"login": "helper[bot]", "type": "Bot"}},
        {"id": 12, "body": "Ship it!", "author_association": "OWNER", "user": {"login": "mikemagix", "type": "User"}},
        {
            "id": 13,
            "body": "Via app",
            "author_association": "OWNER",
            "performed_via_github_app": {"id": 1},
            "user": {"login": "tomusdrw", "type": "User"},
        },
        {"id": 14, "body": "Bot suffix user", "author_association": "OWNER", "user": {"login": "ci[bot]", "type": "User"}},
        {"id": 4, "body": "Old comment", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
        {"id": 15, "body": "Contributor", "author_association": "CONTRIBUTOR", "user": {"login": "dev", "type": "User"}},
    ]
    assert authorized_beta_comments(comments, after_id=5, actor="mikemagix") == []

    llm_calls = 0

    def fail_llm(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError("LLM must not be called for untrusted/bot comments")

    import arondir.staged_issues as staged_issues
    monkeypatch.setattr(staged_issues, "request_json", fail_llm)

    github = _FakeGitHub(comments=comments)
    events = []
    worker = _make_worker(tmp_path, github, events=events)
    job = _FakeJob()

    monitor_beta_job(worker, job)

    assert llm_calls == 0
    assert github.posted_comments == []
    assert job.meta["last_seen_comment_id"] == 5
    assert job.meta["implementation_status"] == "in_beta"
    assert any(fields.get("stage") == "waiting" for _, fields in events)


def test_monitor_beta_wait_advances_cursor_without_comment(tmp_path, monkeypatch):
    import arondir.staged_issues as staged_issues

    comments = [
        {"id": 5, "body": "Implemented behind beta flag.\n\n<!-- arondir-beta-round:1 -->", "author_association": "OWNER", "user": {"login": "mikemagix", "type": "User"}},
        {"id": 20, "body": "Thanks, I will test it tomorrow.", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
    ]
    calls = []

    def fake_request(profile, messages, **kwargs):
        calls.append((profile, messages, kwargs))
        return {"action": "wait", "confidence": "high", "reply_text": "", "change_summary": ""}

    monkeypatch.setattr(staged_issues, "request_json", fake_request)

    github = _FakeGitHub(comments=comments)
    worker = _make_worker(tmp_path, github, chat_model="qwen3-chat")
    job = _FakeJob()

    monitor_beta_job(worker, job)

    assert len(calls) == 1
    assert calls[0][0].model == "qwen3-chat"
    assert calls[0][2] == {"timeout_limit": 120, "max_bytes": 16384, "retry_format": True}
    assert job.meta["last_seen_comment_id"] == 20
    assert job.meta["implementation_status"] == "in_beta"
    assert github.posted_comments == []
    assert github.reactions == []


def test_triage_downgrades_non_high_confidence_release_to_reply(tmp_path):
    cfg = _config(tmp_path, chat_model="qwen3-chat")
    issue = {"number": 42, "title": "Beta notifications", "body": "Details."}
    merged_prs = [{"round": 1, "number": 12, "title": "Add beta notifications", "url": "https://github.com/org/app/pull/12"}]
    new_comments = [{"id": 21, "body": "Looks mostly fine.", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}}]
    captured = {}

    def fake_request(profile, messages, **kwargs):
        captured["profile"] = profile
        captured["kwargs"] = kwargs
        return {"action": "release", "confidence": "medium", "reply_text": "", "change_summary": ""}

    result = triage_beta_comments(cfg, issue, merged_prs, [], new_comments, request_fn=fake_request)

    assert captured["profile"].model == "qwen3-chat"
    assert captured["kwargs"] == {"timeout_limit": 120, "max_bytes": 16384, "retry_format": True}
    assert result["action"] == "reply"
    assert result["reply_text"].strip() != ""

    low_result = triage_beta_comments(
        cfg,
        issue,
        merged_prs,
        [],
        new_comments,
        request_fn=lambda *a, **kw: {
            "action": "release",
            "confidence": "low",
            "reply_text": "Na pewno wypuszczamy to już dla wszystkich?",
            "change_summary": "",
        },
    )
    assert low_result["action"] == "reply"
    assert low_result["reply_text"] == "Na pewno wypuszczamy to już dla wszystkich?"


def test_triage_validates_response_shape(tmp_path):
    cfg = _config(tmp_path)
    issue = {"number": 42, "title": "Beta notifications", "body": "Details."}
    new_comments = [{"id": 22, "body": "Status?", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}}]

    for payload in (
        "not-a-dict",
        {"action": "merge", "confidence": "high", "reply_text": "", "change_summary": ""},
        {"action": "wait", "confidence": "certain", "reply_text": "", "change_summary": ""},
        {"action": "reply", "confidence": "high", "reply_text": "   ", "change_summary": ""},
        {"action": "wait", "confidence": "high", "reply_text": 123, "change_summary": ""},
    ):
        with pytest.raises(InvalidReply):
            triage_beta_comments(cfg, issue, [], [], new_comments, request_fn=lambda *a, **kw: payload)


def test_triage_reply_posts_with_marker_and_recovers_without_double_posting(tmp_path, monkeypatch):
    import arondir.staged_issues as staged_issues

    comments = [
        {"id": 25, "body": "Does this include email digests?", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
    ]
    monkeypatch.setattr(
        staged_issues,
        "request_json",
        lambda *a, **kw: {
            "action": "reply",
            "confidence": "high",
            "reply_text": "Not yet — right now it only covers in-app alerts.",
            "change_summary": "",
        },
    )
    github = _FakeGitHub(comments=comments)
    worker = _make_worker(tmp_path, github)
    job = _FakeJob()

    monitor_beta_job(worker, job)

    assert len(github.posted_comments) == 1
    assert "Not yet" in github.posted_comments[0][2]
    assert "<!-- arondir-beta-reply:25 -->" in github.posted_comments[0][2]
    assert job.meta["last_seen_comment_id"] == 25
    assert job.meta["implementation_status"] == "in_beta"

    # Crash recovery: marker already exists from actor, last_seen_comment_id was not yet persisted.
    llm_calls = 0

    def fail_llm(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError("LLM must not be called when reply marker already exists")

    monkeypatch.setattr(staged_issues, "request_json", fail_llm)
    recovery_github = _FakeGitHub(
        comments=[
            {"id": 25, "body": "Does this include email digests?", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
            {
                "id": 26,
                "body": "Not yet.\n\n<!-- arondir-beta-reply:25 -->",
                "author_association": "OWNER",
                "user": {"login": "mikemagix", "type": "User"},
            },
        ]
    )
    recovery_worker = _make_worker(tmp_path, recovery_github)
    recovery_job = _FakeJob(meta={"last_seen_comment_id": 5})

    monitor_beta_job(recovery_worker, recovery_job)

    assert llm_calls == 0
    assert recovery_github.posted_comments == []
    assert recovery_job.meta["last_seen_comment_id"] == 25
    assert recovery_job.meta["implementation_status"] == "in_beta"


def test_triage_reply_ignores_spoofed_marker_from_non_actor(tmp_path, monkeypatch):
    import arondir.staged_issues as staged_issues

    monkeypatch.setattr(
        staged_issues,
        "request_json",
        lambda *a, **kw: {
            "action": "reply",
            "confidence": "high",
            "reply_text": "Only in-app alerts so far.",
            "change_summary": "",
        },
    )
    github = _FakeGitHub(
        comments=[
            {"id": 25, "body": "Does this include email digests?", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
            {
                "id": 26,
                "body": "Spoofed\n\n<!-- arondir-beta-reply:25 -->",
                "author_association": "NONE",
                "user": {"login": "stranger", "type": "User"},
            },
        ]
    )
    worker = _make_worker(tmp_path, github)
    job = _FakeJob(meta={"last_seen_comment_id": 5})

    monitor_beta_job(worker, job)

    assert len(github.posted_comments) == 1
    assert "<!-- arondir-beta-reply:25 -->" in github.posted_comments[0][2]
    assert job.meta["last_seen_comment_id"] == 25


def test_triage_reply_rejects_private_or_secret_content(tmp_path, monkeypatch):
    import arondir.staged_issues as staged_issues

    monkeypatch.setattr(
        staged_issues,
        "request_json",
        lambda *a, **kw: {
            "action": "reply",
            "confidence": "high",
            "reply_text": f"Here is the token ghp_secret1234567890 from {tmp_path}",
            "change_summary": "",
        },
    )
    github = _FakeGitHub(
        comments=[
            {"id": 27, "body": "Any detail?", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
        ]
    )
    worker = _make_worker(tmp_path, github)
    job = _FakeJob(meta={"last_seen_comment_id": 5})

    with pytest.raises(WorkflowError):
        monitor_beta_job(worker, job)

    assert github.posted_comments == []
    assert job.meta["last_seen_comment_id"] == 5


def test_triage_iterate_and_release_advance_round_and_transition_to_planning(tmp_path, monkeypatch):
    import arondir.staged_issues as staged_issues

    # Iterate case (round 1 -> 2, stays beta)
    monkeypatch.setattr(
        staged_issues,
        "request_json",
        lambda *a, **kw: {
            "action": "iterate",
            "confidence": "high",
            "reply_text": "",
            "change_summary": "Add retry backoff for failed deliveries.",
        },
    )
    iterate_github = _FakeGitHub(
        comments=[
            {"id": 30, "body": "Please add retry backoff for failed deliveries.", "author_association": "COLLABORATOR", "user": {"login": "alice", "type": "User"}},
        ]
    )
    iterate_worker = _make_worker(tmp_path, iterate_github)
    iterate_job = _FakeJob(
        meta={"stage_round": 1, "delivery_stage": "beta", "last_seen_comment_id": 5},
        local={"branch": "arondir/old", "plan_input": "stale", "private_sources": ["private/repo"]},
    )

    monitor_beta_job(iterate_worker, iterate_job)

    assert iterate_job.meta["stage_round"] == 2
    assert iterate_job.meta["delivery_stage"] == "beta"
    assert iterate_job.meta["implementation_status"] == "planning"
    assert iterate_job.meta["implementation_pr"] is None
    assert iterate_job.meta["last_seen_comment_id"] == 30
    assert ("eyes", 30) in iterate_github.reactions
    assert "branch" not in iterate_job.local
    assert "plan_input" not in iterate_job.local
    assert iterate_job.local["private_sources"] == ["private/repo"]
    assert iterate_job.local["stage_feedback"]["summary"] == "Add retry backoff for failed deliveries."
    assert iterate_job.local["triaged_fingerprint"] == digest([[30, "Please add retry backoff for failed deliveries."]])

    # Release case (round 2 -> 3, switches to release, reaction failure is best-effort)
    monkeypatch.setattr(
        staged_issues,
        "request_json",
        lambda *a, **kw: {
            "action": "release",
            "confidence": "high",
            "reply_text": "",
            "change_summary": "Remove beta gate and ship to everyone.",
        },
    )
    release_github = _FakeGitHub(
        comments=[
            {"id": 31, "body": "Looks great, ship it to everyone!", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
        ]
    )
    release_worker = _make_worker(tmp_path, release_github)
    release_job = _FakeJob(
        meta={"stage_round": 2, "delivery_stage": "beta", "last_seen_comment_id": 30},
        local={"branch": "arondir/old-r2", "private_sources": ["private/repo"]},
    )

    monitor_beta_job(release_worker, release_job)

    assert release_job.meta["stage_round"] == 3
    assert release_job.meta["delivery_stage"] == "release"
    assert release_job.meta["implementation_status"] == "planning"
    assert release_job.meta["implementation_pr"] is None
    assert release_job.meta["last_seen_comment_id"] == 31
    assert ("eyes", 31) in release_github.reactions
    assert "branch" not in release_job.local
    assert release_job.local["private_sources"] == ["private/repo"]
    assert release_job.local["stage_feedback"]["action"] == "release"

    # Best-effort reaction failure does not block transition.
    failing_react_github = _FakeGitHub(
        comments=[
            {"id": 32, "body": "Ship it now!", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
        ],
        react_error=GitHubError("HTTP 500"),
    )
    failing_worker = _make_worker(tmp_path, failing_react_github)
    failing_job = _FakeJob(meta={"stage_round": 1, "delivery_stage": "beta", "last_seen_comment_id": 5})

    monitor_beta_job(failing_worker, failing_job)

    assert failing_job.meta["stage_round"] == 2
    assert failing_job.meta["delivery_stage"] == "release"
    assert failing_job.meta["implementation_status"] == "planning"


def test_monitor_beta_skips_llm_when_triaged_fingerprint_matches(tmp_path, monkeypatch):
    import arondir.staged_issues as staged_issues

    comments = [
        {"id": 40, "body": "Maybe adjust spacing.", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
    ]
    llm_calls = 0

    def fail_llm(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError("LLM must not be re-called for already triaged fingerprint")

    monkeypatch.setattr(staged_issues, "request_json", fail_llm)

    github = _FakeGitHub(comments=comments)
    worker = _make_worker(tmp_path, github)
    job = _FakeJob(local={"triaged_fingerprint": digest([[40, "Maybe adjust spacing."]])})

    monitor_beta_job(worker, job)

    assert llm_calls == 0
    assert job.meta["implementation_status"] == "in_beta"
    assert github.posted_comments == []


def test_monitor_beta_handles_closed_issue_and_unassigned_issue(tmp_path, monkeypatch):
    import arondir.staged_issues as staged_issues

    closed_github = _FakeGitHub(
        issue={
            "number": 42,
            "title": "Beta notifications",
            "body": "Details.",
            "state": "closed",
            "assignees": [{"login": "mikemagix"}],
        }
    )
    closed_worker = _make_worker(tmp_path, closed_github)
    closed_job = _FakeJob()

    monitor_beta_job(closed_worker, closed_job)

    assert closed_job.meta["status"] == "completed"
    assert closed_job.meta["implementation_status"] == "issue_closed"
    assert ("org/app", 42, "in-beta") in closed_github.removed_labels

    unassigned_llm_calls = 0

    def fail_llm(*args, **kwargs):
        nonlocal unassigned_llm_calls
        unassigned_llm_calls += 1
        raise AssertionError("LLM must not be called when owner is unassigned")

    monkeypatch.setattr(staged_issues, "request_json", fail_llm)

    unassigned_events = []
    unassigned_github = _FakeGitHub(
        issue={
            "number": 42,
            "title": "Beta notifications",
            "body": "Details.",
            "state": "open",
            "assignees": [],
        },
        comments=[
            {"id": 50, "body": "Ship it!", "author_association": "OWNER", "user": {"login": "tomusdrw", "type": "User"}},
        ],
    )
    unassigned_worker = _make_worker(tmp_path, unassigned_github, events=unassigned_events)
    unassigned_job = _FakeJob()

    monitor_beta_job(unassigned_worker, unassigned_job)

    assert unassigned_llm_calls == 0
    assert unassigned_job.meta["implementation_status"] == "in_beta"
    assert any(fields.get("stage") == "waiting" for _, fields in unassigned_events)


def test_workflow_monitor_implementation_routes_in_beta_to_monitor_beta(tmp_path, monkeypatch):
    github = _FakeGitHub()
    worker = _make_worker(tmp_path, github)
    calls = []
    monkeypatch.setattr(worker, "_monitor_beta", lambda job: calls.append(("beta", job)))
    monkeypatch.setattr(worker, "_maintain", lambda job: calls.append(("maintain", job)))

    in_beta_job = _FakeJob()
    worker.monitor(in_beta_job)
    assert calls == [("beta", in_beta_job)]

    pr_job = _FakeJob(meta={"implementation_pr": "https://github.com/org/app/pull/15"})
    worker.monitor(pr_job)
    assert calls == [("beta", in_beta_job), ("maintain", pr_job)]

    standard_job = _FakeJob(meta={"delivery_mode": "standard", "implementation_status": "in_beta"})
    worker.monitor(standard_job)
    assert calls == [("beta", in_beta_job), ("maintain", pr_job)]
