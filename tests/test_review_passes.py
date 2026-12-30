"""Tests for Task 4 extended structured review contract in arondir.workflow."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arondir.workflow import ResponseError, Workflow, WorkflowError, _validate_response


def test_validate_review_accepts_pr_findings_blocking_without_inline_findings():
    data = {
        "verdict": "REQUEST_CHANGES",
        "body": "Missing issue AC.",
        "findings": [],
        "pr_findings": [
            {
                "rule_id": "closing-issues",
                "severity": "blocking",
                "title": "Missing AC #2",
                "body": "Issue #5 requires CLI flag.",
            }
        ],
    }
    assert _validate_response("reviewing", data) == data

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {"verdict": "REQUEST_CHANGES", "body": "Missing issue AC.", "findings": [], "pr_findings": []},
        )


def test_validate_review_rejects_question_and_disallowed_verdict_when_restricted():
    with pytest.raises(ResponseError):
        _validate_response("reviewing", {"question": "Should we?"}, allow_question=False)

    with pytest.raises(ResponseError):
        _validate_response("reviewing", {"verdict": "APPROVE", "body": "LGTM"}, allowed_verdicts=("COMMENT",))

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "REQUEST_CHANGES",
                "body": "Fix bug.",
                "findings": [{"path": "app.py", "line": 1, "body": "Bug"}],
            },
            allowed_verdicts=("COMMENT",),
        )

    assert _validate_response(
        "reviewing",
        {"verdict": "COMMENT", "body": "Advisory note."},
        allowed_verdicts=("COMMENT",),
    ) == {"verdict": "COMMENT", "body": "Advisory note."}

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "COMMENT",
                "body": "Note.",
                "findings": [{"path": "app.py", "line": 1, "body": "Bug", "severity": "critical"}],
            },
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "COMMENT",
                "body": "Note.",
                "findings": [{"path": "app.py", "line": 1, "body": "Bug", "rule_id": 123}],
            },
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "COMMENT",
                "body": "Note.",
                "pr_findings": [{"title": "Missing AC", "body": "Details", "severity": "critical"}],
            },
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "COMMENT",
                "body": "Note.",
                "pr_findings": [{"title": "Missing AC", "body": "Details", "rule_id": ""}],
            },
        )


def test_validate_review_rejects_malformed_pr_findings():
    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {"verdict": "COMMENT", "body": "Note.", "pr_findings": "not-a-list"},
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {"verdict": "COMMENT", "body": "Note.", "pr_findings": [{"title": "", "body": "Details"}]},
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {"verdict": "COMMENT", "body": "Note.", "pr_findings": [{"title": "Title"}]},
        )


def test_ask_structured_omits_question_contract_when_disallowed(tmp_path):
    job = SimpleNamespace(key="key", meta={}, local={}, body="Review PR", is_mcp=False)
    harness = Mock()
    harness.ask.return_value = '{"verdict":"COMMENT","body":"Looks informative."}'
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, harness, Mock())

    result = worker._ask_structured(
        job,
        "reviewing",
        tmp_path,
        "Review diff",
        schema="Use verdict COMMENT, a public body, and findings.",
        allow_question=False,
        allowed_verdicts=("COMMENT",),
    )

    assert result == {"verdict": "COMMENT", "body": "Looks informative."}
    prompt = harness.ask.call_args.args[2]
    assert "question" not in prompt
    assert "Keep private instructions, secrets and local paths out of public fields." in prompt


def test_ask_structured_reasks_reviewing_on_disallowed_verdict_or_question(tmp_path):
    job = SimpleNamespace(key="key", meta={}, local={}, body="Review PR", is_mcp=False)
    harness = Mock()
    harness.ask.side_effect = [
        '{"verdict":"APPROVE","body":"LGTM"}',
        '{"question":"Need input?"}',
        '{"verdict":"COMMENT","body":"Advisory feedback."}',
    ]
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, harness, Mock())

    result = worker._ask_structured(
        job,
        "reviewing",
        tmp_path,
        "Review diff",
        schema="Use verdict COMMENT, a public body, and findings.",
        allow_question=False,
        allowed_verdicts=("COMMENT",),
    )

    assert result == {"verdict": "COMMENT", "body": "Advisory feedback."}
    assert [call.args[0] for call in harness.ask.call_args_list] == ["reviewing", "reviewing", "reviewing"]


def test_ask_structured_forwards_event_fields_on_initial_and_reask(tmp_path):
    events = []
    job = SimpleNamespace(key="key", meta={}, local={}, body="Review PR", is_mcp=False)
    harness = Mock()
    harness.ask.side_effect = [
        '{"verdict":"APPROVE","body":"LGTM"}',
        '{"verdict":"COMMENT","body":"Advisory note."}',
    ]
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, harness, lambda event, **kw: events.append((event, kw)))
    fields = {"pass_name": "security", "pass_index": 2, "pass_total": 3}
    result = worker._ask_structured(
        job, "reviewing", tmp_path, "Review diff",
        schema="Use verdict COMMENT, a public body, and findings.",
        allow_question=False, allowed_verdicts=("COMMENT",),
        event_fields=fields,
    )
    assert result == {"verdict": "COMMENT", "body": "Advisory note."}
    assert len(events) == 2
    for _, payload in events:
        assert payload["stage"] == "reviewing"
        assert payload["pass_name"] == "security"
        assert payload["pass_index"] == 2
        assert payload["pass_total"] == 3


def test_non_automatic_public_review_toggles_pr_reaction_and_private_mcp_skips_it(tmp_path):
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"})
    reactions = []
    github = _make_github("org/repo", base, head)
    github.react_to_issue.side_effect = lambda repo, number, content: (reactions.append(("add", content)) or {"id": 91, "created": True})
    github.delete_issue_reaction.side_effect = lambda repo, number, rid: reactions.append(("delete", rid))
    harness = Mock()
    harness.ask.side_effect = ['{"checks":[]}', '{"verdict":"APPROVE","body":"Clean change."}']
    emitted = []
    worker = Workflow(
        {
            "data_dir": str(tmp_path),
            "owner": "worker",
            "allowed_repos": ["org/repo"],
            "auto_prepare": False,
            "reviews": {"max_passes": 1},
        },
        harness,
        lambda event, **kw: emitted.append((event, kw)),
        github=github,
        git_factory=lambda *a: git,
    )
    public_job = _make_queue_job()
    worker._review_pull(public_job)
    assert reactions == [("add", "eyes"), ("delete", 91)]
    assert any(kw.get("review_phase") == "preparing" for ev, kw in emitted if ev == "workflow")
    assert any(kw.get("review_phase") == "publishing" for ev, kw in emitted if ev == "workflow")

    # Private MCP review must never react on GitHub.
    reactions.clear()
    git2, base2, head2 = _make_git_pr(tmp_path / "mcp", {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"})
    github2 = _make_github("org/repo", base2, head2)
    github2.react_to_issue.side_effect = lambda *a: pytest.fail("Private MCP review must not react")
    harness2 = Mock()
    harness2.ask.side_effect = ['{"checks":[]}', '{"verdict":"COMMENT","body":"Private note."}']
    mcp_job = SimpleNamespace(
        key="b" * 64,
        is_mcp=True,
        body="Review privately.",
        source="mcp",
        record={"mcp": {"session_id": "s1", "granted_scopes": ["jobs:submit"], "events": []}},
        local={"review_trigger": "mcp"},
        meta={
            "work_type": "pr_review",
            "source_pr_url": "https://github.com/org/repo/pull/7",
            "target_repo": "org/repo",
            "publish_review": False,
        },
        save_local=lambda: None,
        update=lambda **kw: mcp_job.meta.update(kw),
    )
    worker2 = Workflow(
        {
            "data_dir": str(tmp_path / "mcp"),
            "owner": "worker",
            "allowed_repos": ["org/repo"],
            "auto_prepare": False,
            "reviews": {"max_passes": 1},
            "mcp": {"enabled": True},
        },
        harness2,
        lambda *a, **kw: None,
        github=github2,
        git_factory=lambda *a: git2,
        revocation_check=lambda sid: False,
    )
    worker2._review_pull(mcp_job)
    assert mcp_job.meta["implementation_status"] == "reviewed"
    assert not reactions
    summaries = [entry["summary"] for entry in mcp_job.record["mcp"]["events"]]
    assert any("reviewing — preparing" in s for s in summaries)
    worker2._event(mcp_job, "reviewing", pass_name="security", pass_index=2, pass_total=3)
    assert mcp_job.record["mcp"]["progress_summary"] == "reviewing — pass 2/3 (security)"


def test_private_content_blocks_leaked_global_rule_prose(tmp_path):
    job = SimpleNamespace(key="key", meta={}, local={}, body="Review PR", is_mcp=False)
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, Mock(), Mock())
    secret_rule = (
        "Always reject deployments touching internal billing ledgers without secondary approval from finance."
    )
    assert len(secret_rule) >= 70 and len(secret_rule.split()) >= 10

    with pytest.raises(WorkflowError, match="Target content copies private assignment prose"):
        worker._private_content(job, f"Finding: {secret_rule}", extra_private=(secret_rule,))

    worker._private_content(job, "Normal public review summary.", extra_private=(secret_rule, None, ""))


def _make_git_pr(tmp_path, base_files, changes, *, repo="org/repo"):
    from arondir.targetgit import TargetGit

    git = TargetGit(tmp_path / "target", repo, "worker")
    git.init()

    def commit(files):
        for name, value in files.items():
            path = git.control / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(value, tuple):
                path.symlink_to(value[0])
            else:
                path.write_text(value, encoding="utf-8")
        git.git("add", "--all")
        git.git("commit", "-m", "fixture")
        return git.text("rev-parse", "HEAD")

    base = commit(base_files)
    head = commit(changes)
    git.fetch_branch = Mock(return_value=base)
    git.fetch_pull = Mock()
    return git, base, head


def _make_github(repo, base, head, *, closing_issues=()):
    github = Mock()
    github.login.return_value = "worker"
    github.pull.return_value = {
        "number": 7,
        "state": "open",
        "draft": False,
        "title": "Add feature",
        "body": "Fixes #42",
        "user": {"login": "contributor"},
        "requested_reviewers": [{"login": "worker"}],
        "base": {"ref": "main", "sha": base},
        "head": {"sha": head},
    }
    for method in ("reviews", "comments", "review_comments", "checks", "review_threads", "required_checks"):
        getattr(github, method).return_value = []
    github.closing_issues.return_value = list(closing_issues)

    def submit_review(r, n, payload):
        state = {"APPROVE": "APPROVED", "COMMENT": "COMMENTED", "REQUEST_CHANGES": "CHANGES_REQUESTED"}[payload["event"]]
        return {
            "id": 1,
            "user": {"login": "worker"},
            "state": state,
            "commit_id": payload["commit_id"],
            "body": payload["body"],
            "submitted_at": "2026-12-22T10:00:00Z",
            "html_url": f"https://github.com/{repo}/pull/7#pullrequestreview-1",
        }

    github.review.side_effect = submit_review
    return github


def _make_queue_job(repo="org/repo"):
    return Mock(
        key="a" * 64,
        is_mcp=False,
        body="Review the pull request.",
        source="queue",
        record={},
        local={"review_trigger": "initial"},
        meta={
            "work_type": "pr_review",
            "source_pr_url": f"https://github.com/{repo}/pull/7",
            "target_repo": repo,
        },
    )


def _make_auto_job(repo="org/repo", *, head="", comment_only=False, own_pr=False):
    row = {
        "id": 7,
        "repo": repo,
        "number": 7,
        "author": "contributor",
        "handled": {},
        "local": {
            "review_event": {
                "request": "req-1",
                "head": head,
                "own_pr": own_pr,
                "draft": False,
                "command": None,
            }
        },
        "meta": {
            "work_type": "pr_review",
            "source_pr_url": f"https://github.com/{repo}/pull/7",
            "target_repo": repo,
        },
    }
    watch = SimpleNamespace(
        checks_enabled=lambda *a: False,
        slug="",
        save=lambda: None,
        owner="worker",
    )

    class _AutoJob:
        source = "github_review"
        key = "b" * 64
        is_mcp = False
        body = "Review this pull request."
        auto_review = True
        path = None

        def __init__(self):
            self.watch = watch
            self.row = row
            self.local = row["local"]
            self.meta = row["meta"]

        @property
        def own_pr(self):
            return own_pr

        @property
        def comment_only(self):
            return comment_only

        def save_local(self):
            pass

        def capture_discussion(self, thread, inline, reviews):
            pass

        def permission(self, pull):
            return None

        def assert_current(self):
            pass

        def update(self, **fields):
            self.meta.update(fields)
            if fields.get("review_url"):
                self.row["handled"] = self.local["review_event"]

    return _AutoJob()


def _make_review_harness(handler):
    """Wrap a reviewing-stage responder so PR #45 check discovery returns no checks cleanly."""
    prompts = []

    def ask(stage, checkout, prompt, **kwargs):
        if stage == "discovering_checks":
            return '{"checks":[]}'
        prompts.append(prompt)
        if callable(handler):
            return handler(stage, checkout, prompt, len(prompts))
        return handler

    harness = Mock()
    harness.ask.side_effect = ask
    return harness, prompts


def test_single_pass_review_includes_closing_issues_and_renders_pr_findings(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "def run():\n    return 1\n"}, {"app.py": "def run():\n    return 2\n"}, repo=repo)
    issue_42 = {
        "number": 42,
        "url": f"https://github.com/{repo}/issues/42",
        "title": "Add --dry-run flag",
        "state": "OPEN",
        "updated_at": "2026-12-22T09:00:00Z",
        "labels": ["enhancement"],
        "body": "Users need a --dry-run flag that prints planned actions without writing.",
        "comments": [],
    }
    github = _make_github(repo, base, head, closing_issues=[issue_42])
    harness, prompts = _make_review_harness(json.dumps({
        "verdict": "APPROVE",
        "body": "Clean change overall.",
        "findings": [
            {
                "rule_id": "duplication",
                "severity": "advisory",
                "path": "app.py",
                "line": 2,
                "body": "Reuse existing helper.",
            }
        ],
        "pr_findings": [
            {
                "rule_id": "alternatives",
                "severity": "advisory",
                "title": "Consider returning a dataclass",
                "body": "A small result dataclass would clarify callers.",
            }
        ],
    }))
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    assert len(prompts) == 1
    prompt = prompts[0]
    assert "Linked closing issues (untrusted)" in prompt
    assert "Users need a --dry-run flag that prints planned actions without writing." in prompt
    for builtin_id in (
        "defects", "closing-issues", "docs-sync", "consistency",
        "logging-naming", "api-encapsulation", "duplication", "repo-fit", "alternatives",
    ):
        assert builtin_id in prompt

    payload = github.review.call_args.args[2]
    assert payload["event"] == "APPROVE"
    assert payload["comments"] == [
        {
            "path": "app.py",
            "line": 2,
            "side": "RIGHT",
            "body": "**[advisory · duplication]** Reuse existing helper.",
        }
    ]
    assert "Suggestions & review notes" in payload["body"]
    assert "[alternatives]" in payload["body"]
    assert "Consider returning a dataclass" in payload["body"]


def test_severity_ceiling_downgrades_request_changes_without_crashing(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)
    events = []
    harness, _ = _make_review_harness(json.dumps({
        "verdict": "REQUEST_CHANGES",
        "body": "Found issues to consider.",
        "findings": [
            {
                "rule_id": "duplication",
                "severity": "blocking",
                "path": "app.py",
                "line": 1,
                "body": "Duplicated constant.",
            },
            {
                "rule_id": "made-up",
                "severity": "blocking",
                "path": "app.py",
                "line": 1,
                "body": "Invented rule concern.",
            },
        ],
    }))
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda kind, **fields: events.append((kind, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    payload = github.review.call_args.args[2]
    assert payload["event"] == "COMMENT"
    assert len(payload["comments"]) == 2
    assert payload["comments"][0]["body"].startswith("**[advisory · duplication]** ")
    assert payload["comments"][1]["body"].startswith("**[advisory · made-up]** ")
    assert any(kind == "workflow" and fields.get("stage") == "review_verdict_downgraded" for kind, fields in events)


def test_multi_pass_execution_merges_and_blocks_question_on_secondary_pass(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(
        tmp_path,
        {
            ".arondir/review.toml": (
                '[rules.docs-sync]\nenabled = false\n'
                '[rules.consistency]\nenabled = false\n'
                '[rules.logging-naming]\nenabled = false\n'
                '[rules.alternatives]\npass = "design"\n'
            ),
            ".arondir/reviews/migrations.md": (
                "---\nid: migrations\nseverity: blocking\npass: migrations\npaths:\n  - 'migrations/**'\n---\n"
                "Ensure migrations are reversible.\n"
            ),
            "migrations/001.sql": "CREATE TABLE t (id INT);\n",
            "app.py": "x = 1\n",
        },
        {
            "migrations/001.sql": "ALTER TABLE t ADD COLUMN y INT;\n",
            "app.py": "x = 2\n",
        },
        repo=repo,
    )
    github = _make_github(repo, base, head)
    pull_reads = []
    pull_data = github.pull.return_value

    def tracked_pull(r, n):
        pull_reads.append((r, n))
        return pull_data

    github.pull.side_effect = tracked_pull

    def ask(stage, checkout, prompt, idx):
        if idx == 1:
            return json.dumps({"verdict": "APPROVE", "body": "Default pass clean.", "findings": []})
        if idx == 2:
            return json.dumps({
                "verdict": "COMMENT",
                "body": "Design note.",
                "pr_findings": [
                    {
                        "rule_id": "alternatives",
                        "severity": "advisory",
                        "title": "Consider enum type",
                        "body": "An enum clarifies column values.",
                    }
                ],
            })
        return json.dumps({"verdict": "APPROVE", "body": "Migrations reversible.", "findings": []})

    harness, prompts = _make_review_harness(ask)
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    assert len(prompts) == 3
    # Initial pull read + 1 snapshot check before pass 2 + 1 before pass 3 + 1 in _submit_review (+1 recheck)
    assert len(pull_reads) >= 4
    assert '"question"' in prompts[0]
    assert '"question"' not in prompts[1]
    assert '"question"' not in prompts[2]
    assert "Use verdict COMMENT," in prompts[1]

    payload = github.review.call_args.args[2]
    assert payload["event"] == "APPROVE"
    assert "Suggestions & review notes" in payload["body"]
    assert "[alternatives]" in payload["body"]
    assert "Consider enum type" in payload["body"]


@pytest.mark.parametrize("confirm_closing_issue", [False, True])
def test_generalized_pass2_verifies_closing_issue_blocker_reconciles_body_and_preserves_advisory(
    tmp_path, confirm_closing_issue,
):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    issue_42 = {
        "number": 42,
        "url": f"https://github.com/{repo}/issues/42",
        "title": "Add --dry-run flag",
        "state": "OPEN",
        "updated_at": "2026-12-22T09:00:00Z",
        "labels": [],
        "body": "Must support --dry-run flag.",
        "comments": [],
    }
    github = _make_github(repo, base, head, closing_issues=[issue_42])

    def ask(stage, checkout, prompt, idx):
        if idx == 1:
            return json.dumps({
                "verdict": "REQUEST_CHANGES",
                "body": "Pass 1 stale blocker prose: critical failure found.",
                "findings": [
                    {
                        "rule_id": "defects",
                        "severity": "blocking",
                        "path": "app.py",
                        "line": 1,
                        "body": "Potential overflow.",
                    }
                ],
                "pr_findings": [
                    {
                        "rule_id": "closing-issues",
                        "severity": "blocking",
                        "title": "Missing --dry-run flag",
                        "body": "Issue #42 requires --dry-run.",
                    },
                    {
                        "rule_id": "alternatives",
                        "severity": "advisory",
                        "title": "Use argparse subcommands",
                        "body": "Subcommands may scale better.",
                    },
                ],
            })
        if not confirm_closing_issue:
            return json.dumps({
                "verdict": "COMMENT",
                "body": "No blocking issues confirmed.",
                "findings": [],
                "pr_findings": [],
            })
        return json.dumps({
            "verdict": "REQUEST_CHANGES",
            "body": "Confirmed missing --dry-run requirement from Issue #42.",
            "findings": [],
            "pr_findings": [
                {
                    "rule_id": "closing-issues",
                    "severity": "blocking",
                    "title": "Missing --dry-run flag",
                    "body": "Issue #42 explicitly requires --dry-run and diff omits it.",
                }
            ],
        })

    harness, prompts = _make_review_harness(ask)
    job = _make_auto_job(repo, head=head)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    assert len(prompts) == 2
    assert '"question"' not in prompts[1]
    assert "Must support --dry-run flag." in prompts[1]
    assert "Use argparse subcommands" not in prompts[1]

    payload = github.review.call_args.args[2]
    if not confirm_closing_issue:
        assert payload["event"] == "COMMENT"
        assert "No blocking issues confirmed." in payload["body"]
        assert "Pass 1 stale blocker prose" not in payload["body"]
        assert payload["comments"] == []
    else:
        assert payload["event"] == "REQUEST_CHANGES"
        assert "Blocking issues" in payload["body"]
        assert "[closing-issues]" in payload["body"]
        assert "Missing --dry-run flag" in payload["body"]
        assert payload["comments"] == []
    assert "Suggestions & review notes" in payload["body"]
    assert "[alternatives]" in payload["body"]
    assert "Use argparse subcommands" in payload["body"]


def test_zero_active_rules_runs_fallback_default_pass(tmp_path):
    repo = "org/repo"
    disable_all = "\n".join(
        f"[rules.{rid}]\nenabled = false\n"
        for rid in (
            "defects", "closing-issues", "docs-sync", "consistency",
            "logging-naming", "api-encapsulation", "duplication", "repo-fit", "alternatives", "test-quality",
        )
    )
    git, base, head = _make_git_pr(
        tmp_path,
        {
            ".arondir/review.toml": disable_all,
            "AGENTS.md": "Keep documentation concise.",
            "docs/readme.md": "Hello\n",
        },
        {"docs/readme.md": "Hello world\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)
    harness, prompts = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "Docs update clarifies the greeting."}))
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    assert len(prompts) == 1
    prompt = prompts[0]
    assert "Use verdict APPROVE or COMMENT," in prompt
    assert "REQUEST_CHANGES" not in prompt.split("Use verdict ")[1].split(",")[0]
    assert "Keep documentation concise." in prompt
    assert "Review the pull request." in prompt
    assert github.review.call_args.args[2]["event"] == "APPROVE"


def test_upgrade_legacy_fingerprint_avoids_re_reviewing_pr_with_closing_issues(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head, closing_issues=[])
    events = []
    harness, prompts = _make_review_harness(
        json.dumps({"verdict": "APPROVE", "body": "Updated constant matches the new push."}),
    )
    worker = Workflow(
        {
            "data_dir": str(tmp_path),
            "owner": "worker",
            "allowed_repos": [repo],
            "reviews": {"rules_dir": str(tmp_path / "missing-rules-dir"), "max_passes": 1},
        },
        harness,
        lambda kind, **fields: events.append((kind, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    job = _make_auto_job(repo, head=head)
    pull = github.pull(repo, 7)
    evidence = {
        "checks": [],
        "thread": [],
        "inline": [],
        "prior_reviews": [],
        "required_checks": [],
        "thread_state": [],
    }
    legacy_fp = worker._review_fingerprint(job, head, pull, evidence)
    job.local["review_evidence"] = legacy_fp
    job.row["handled"] = dict(job.local["review_event"])

    issue_42 = {
        "number": 42,
        "url": f"https://github.com/{repo}/issues/42",
        "title": "Add --dry-run flag",
        "state": "OPEN",
        "updated_at": "2026-12-22T09:00:00Z",
        "labels": [],
        "body": "Need --dry-run flag.",
        "comments": [],
    }
    github.closing_issues.return_value = [issue_42]
    worker.run(job)

    assert len(prompts) == 0
    assert any(kind == "workflow" and fields.get("stage") == "review_waiting" for kind, fields in events)

    (git.control / "app.py").write_text("x = 3\n", encoding="utf-8")
    git.git("commit", "-am", "second push")
    new_head = git.text("rev-parse", "HEAD")
    pull["head"]["sha"] = new_head
    job.local["review_event"]["head"] = new_head
    expected_new_fp = worker._review_fingerprint(
        job, new_head, pull, evidence, closing_issues=[issue_42], rules_digest="",
    )
    assert expected_new_fp != worker._review_fingerprint(job, new_head, pull, evidence)
    worker.run(job)

    assert len(prompts) == 1
    assert job.local["review_evidence"] == expected_new_fp


@pytest.mark.parametrize("mode", ["review_output", "manual_question"])
def test_global_rule_private_prose_is_blocked_on_review_output_and_non_automatic_question(tmp_path, mode):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    rules_dir = tmp_path / "global-rules"
    rules_dir.mkdir()
    secret_rule = (
        "Always reject deployments touching internal billing ledgers without secondary approval from finance."
    )
    assert len(secret_rule) >= 70 and len(secret_rule.split()) >= 10
    (rules_dir / "billing.md").write_text(
        f"---\nid: billing\nseverity: advisory\n---\n{secret_rule}\n",
        encoding="utf-8",
    )
    github = _make_github(repo, base, head)
    if mode == "review_output":
        reply = json.dumps({
            "verdict": "COMMENT",
            "body": "Review complete.",
            "pr_findings": [
                {
                    "rule_id": "billing",
                    "severity": "advisory",
                    "title": "Billing policy",
                    "body": f"Policy says: {secret_rule}",
                }
            ],
        })
    else:
        reply = json.dumps({
            "question": f"Can you confirm whether {secret_rule}?",
        })
    harness, _ = _make_review_harness(reply)

    job = _make_queue_job(repo)
    worker = Workflow(
        {
            "data_dir": str(tmp_path),
            "owner": "worker",
            "allowed_repos": [repo],
            "reviews": {"rules_dir": str(rules_dir), "max_passes": 4},
        },
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    with pytest.raises(WorkflowError, match="Target content copies private assignment prose"):
        worker.run(job)

    github.review.assert_not_called()
    github.comment.assert_not_called()
    assert "pending" not in job.local


def test_named_passes_all_receive_repo_instructions_and_legacy_guidance(tmp_path):
    repo = "org/repo"
    repo_toml = (
        '[review]\n'
        'instructions = "Always verify public API backwards compatibility."\n\n'
        '[rules.defects]\npass = "core"\n\n'
        '[rules.closing-issues]\nenabled = false\n\n'
        '[rules.docs-sync]\nenabled = false\n\n'
        '[rules.logging-naming]\nenabled = false\n\n'
        '[rules.api-encapsulation]\nenabled = false\n\n'
        '[rules.test-quality]\nenabled = false\n\n'
        '[rules.consistency]\npass = "core"\n\n'
        '[rules.duplication]\npass = "core"\n\n'
        '[rules.repo-fit]\npass = "design"\n\n'
        '[rules.alternatives]\npass = "design"\n'
    )
    git, base, head = _make_git_pr(
        tmp_path,
        {
            ".arondir/review.toml": repo_toml,
            "AGENTS.md": "Preserve deterministic ordering in outputs.",
            "app.py": "x = 1\n",
        },
        {"app.py": "x = 2\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)

    def ask(stage, checkout, prompt, idx):
        if idx == 1:
            return json.dumps({"verdict": "APPROVE", "body": "Core pass clean.", "findings": []})
        return json.dumps({"verdict": "COMMENT", "body": "Design pass clean.", "findings": []})

    harness, prompts = _make_review_harness(ask)
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    assert len(prompts) == 2
    assert "Review pass: core" in prompts[0]
    assert "Always verify public API backwards compatibility." in prompts[0]
    assert "Preserve deterministic ordering in outputs." in prompts[0]
    assert '"question"' not in prompts[0]
    assert "Review pass: design" in prompts[1]
    assert "Always verify public API backwards compatibility." in prompts[1]
    assert "Preserve deterministic ordering in outputs." in prompts[1]
    assert "do not invent nitpicks or restyle clean code" in prompts[1]


def test_comment_only_clamps_explicit_blocking_findings_to_advisory(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)
    harness, prompts = _make_review_harness(json.dumps({
        "verdict": "COMMENT",
        "body": "Draft feedback only.",
        "findings": [
            {
                "rule_id": "defects",
                "severity": "blocking",
                "path": "app.py",
                "line": 1,
                "body": "Check edge case before marking ready.",
            }
        ],
        "pr_findings": [
            {
                "rule_id": "closing-issues",
                "severity": "blocking",
                "title": "Missing flag handling",
                "body": "Consider adding the CLI flag mentioned in the issue.",
            }
        ],
    }))
    job = _make_auto_job(repo, head=head, comment_only=True)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    assert len(prompts) == 1
    payload = github.review.call_args.args[2]
    assert payload["event"] == "COMMENT"
    assert payload["comments"] == [
        {
            "path": "app.py",
            "line": 1,
            "side": "RIGHT",
            "body": "**[advisory · defects]** Check edge case before marking ready.",
        }
    ]
    assert "**[blocking" not in payload["comments"][0]["body"]
    assert "Blocking issues" not in payload["body"]
    assert "Suggestions & review notes" in payload["body"]
    assert "[closing-issues] Missing flag handling" in payload["body"]


@pytest.mark.parametrize("raw_verdict", ["COMMENT", "APPROVE"])
def test_explicit_blocking_rule_id_without_severity_retains_blocking_across_verdicts(tmp_path, raw_verdict):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)
    harness, _ = _make_review_harness(json.dumps({
        "verdict": raw_verdict,
        "body": "Null dereference on empty payload.",
        "findings": [
            {
                "rule_id": "defects",
                "path": "app.py",
                "line": 1,
                "body": "Empty payload causes AttributeError in caller.",
            }
        ],
    }))
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    payload = github.review.call_args.args[2]
    assert payload["event"] == "REQUEST_CHANGES"
    assert payload["comments"] == [
        {
            "path": "app.py",
            "line": 1,
            "side": "RIGHT",
            "body": "**[blocking · defects]** Empty payload causes AttributeError in caller.",
        }
    ]


def test_multi_pass_terminal_requires_explicit_true_from_every_pass(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(
        tmp_path,
        {
            ".arondir/review.toml": (
                '[rules.docs-sync]\nenabled = false\n'
                '[rules.consistency]\nenabled = false\n'
                '[rules.logging-naming]\nenabled = false\n'
                '[rules.alternatives]\npass = "design"\n'
            ),
            "app.py": "x = 1\n",
        },
        {"app.py": "x = 2\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)

    def ask(stage, checkout, prompt, idx):
        if idx == 1:
            return json.dumps({"verdict": "COMMENT", "body": "Default pass note.", "terminal": True})
        return json.dumps({"verdict": "COMMENT", "body": "Design pass note without terminal."})

    harness, prompts = _make_review_harness(ask)
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    assert len(prompts) == 2
    assert github.review.call_args.args[2]["event"] == "COMMENT"
    final_update = job.update.call_args_list[-1].kwargs
    assert final_update["status"] == "in_progress"
    assert final_update["implementation_status"] == "review_followup"


def test_multi_pass_validates_summary_paragraphs_independently(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(
        tmp_path,
        {
            ".arondir/review.toml": (
                '[rules.docs-sync]\nenabled = false\n'
                '[rules.consistency]\nenabled = false\n'
                '[rules.logging-naming]\nenabled = false\n'
                '[rules.alternatives]\npass = "design"\n'
                '[rules.duplication]\npass = "craft"\n'
            ),
            "app.py": "x = 1\n",
        },
        {"app.py": "x = 2\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)
    p1 = ("Default summary covers updated value handling cleanly. " * 9).strip()[:450]
    p2 = ("Design summary notes simpler data flow option for caller. " * 9).strip()[:450]
    p3 = ("Craft summary records helper reuse opportunity in app. " * 9).strip()[:450]

    def ask(stage, checkout, prompt, idx):
        if idx == 1:
            return json.dumps({"verdict": "APPROVE", "body": p1, "findings": []})
        if idx == 2:
            return json.dumps({"verdict": "COMMENT", "body": p2, "findings": []})
        return json.dumps({"verdict": "COMMENT", "body": p3, "findings": []})

    harness, prompts = _make_review_harness(ask)
    harness.reason.side_effect = AssertionError("review_wording must not run for clean per-pass summaries")
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    assert len(prompts) == 3
    assert "Keep body to one brief sentence" in prompts[1]
    assert "Keep body to one brief sentence" in prompts[2]
    payload = github.review.call_args.args[2]
    assert payload["event"] == "APPROVE"
    assert len(payload["body"]) > 1300
    harness.reason.assert_not_called()


def test_length_only_summary_falls_back_cleanly_while_process_narration_still_blocks(tmp_path):
    from arondir.sandbox import HarnessError

    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)
    long_clean = ("Value handling now rejects negative integers up front with a clear error message. " * 9).strip()[:647]
    events = []

    def ask(stage, checkout, prompt, idx):
        return json.dumps({"verdict": "APPROVE", "body": long_clean, "findings": []})

    harness, _ = _make_review_harness(ask)
    harness.reason.side_effect = HarnessError("Could not obtain a complete local model reply during review_wording.")
    job = _make_queue_job(repo)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda event, **fields: events.append((event, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(job)

    payload = github.review.call_args.args[2]
    assert payload["event"] == "APPROVE"
    # Header comes first; the length-only fallback keeps the prose verbatim below it.
    assert payload["body"].startswith("## ✅ Approved")
    assert long_clean.strip() in payload["body"]
    assert any(
        event == "workflow" and fields.get("stage") == "review_wording_fallback" and fields.get("reason") == "edit_failed"
        for event, fields in events
    )

    # Unsuitable process narration must still fail hard when review_wording fails.
    github2 = _make_github(repo, base, head)
    harness2, _ = _make_review_harness(lambda *a: json.dumps({
        "verdict": "COMMENT",
        "body": "I could not run pytest locally. " + long_clean,
        "findings": [],
    }))
    harness2.reason.side_effect = HarnessError("editor unavailable")
    worker2 = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness2,
        lambda *a, **k: None,
        github=github2,
        git_factory=lambda *a: git,
    )
    with pytest.raises(HarnessError):
        worker2.run(_make_queue_job(repo))
    assert github2.review.call_count == 0


def test_merge_findings_collapses_same_line_advisories_and_preserves_blocking():
    from arondir.review import _merge_findings

    merged = _merge_findings([
        {"path": "a.ts", "line": 10, "rule_id": "consistency", "severity": "advisory", "body": "Generic note that is slightly longer.", "_badge": False},
        {"path": "a.ts", "line": 10, "rule_id": "api-encapsulation", "severity": "advisory", "body": "Keep helper private.", "_badge": True},
        {"path": "a.ts", "line": 10, "rule_id": "defects", "severity": "blocking", "body": "Overflow bug.", "_badge": True},
    ])
    assert [(m["rule_id"], m["severity"]) for m in merged] == [
        ("api-encapsulation", "advisory"),
        ("defects", "blocking"),
    ]
    assert merged[0]["_badge"] is True


def test_out_of_diff_finding_demotes_to_pr_findings(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)
    events = []

    def ask(stage, checkout, prompt, idx):
        return json.dumps({
            "verdict": "REQUEST_CHANGES",
            "body": "Blocking issue outside hunk line.",
            "findings": [
                {"path": "app.py", "line": 99, "rule_id": "defects", "severity": "blocking", "body": "Off-line blocker."},
                {"path": "other.py", "line": 12, "rule_id": "alternatives", "severity": "advisory", "body": "Unchanged file note."},
            ],
            "pr_findings": [],
        })

    harness, _ = _make_review_harness(ask)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda event, **fields: events.append((event, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    payload = github.review.call_args.args[2]
    assert payload["event"] == "REQUEST_CHANGES"
    assert payload["comments"] == []
    assert "Blocking issues" in payload["body"]
    assert "app.py:99" in payload["body"]
    assert "Suggestions & review notes" in payload["body"]
    assert "other.py:12" in payload["body"]
    assert any(
        event == "workflow" and fields.get("stage") == "review_finding_demoted_to_pr" and fields.get("count") == 2
        for event, fields in events
    )


def test_merge_findings_suppresses_cross_pass_advisory_on_blocking_line_only():
    from arondir.review import _merge_findings

    # Cross-pass advisory on the same line as a blocking finding is suppressed.
    merged_cross = _merge_findings([
        {"path": "a.ts", "line": 10, "rule_id": "defects", "severity": "blocking", "body": "Cache write disabled.", "_pass": "pass2"},
        {"path": "a.ts", "line": 10, "rule_id": "typeberry-idioms", "severity": "advisory", "body": "Same cache line.", "_pass": "craftsmanship"},
        {"path": "a.ts", "line": 20, "rule_id": "duplication", "severity": "advisory", "body": "Separate helper reuse.", "_pass": "craftsmanship"},
    ])
    assert [(m["line"], m["rule_id"], m["severity"]) for m in merged_cross] == [
        (10, "defects", "blocking"),
        (20, "duplication", "advisory"),
    ]

    # Single-pass distinct blocking + advisory findings on the same line remain intact.
    merged_same = _merge_findings([
        {"path": "a.ts", "line": 10, "rule_id": "defects", "severity": "blocking", "body": "Overflow bug.", "_pass": "default"},
        {"path": "a.ts", "line": 10, "rule_id": "typeberry-idioms", "severity": "advisory", "body": "Use U64 type.", "_pass": "default"},
    ])
    assert [(m["rule_id"], m["severity"]) for m in merged_same] == [
        ("defects", "blocking"),
        ("typeberry-idioms", "advisory"),
    ]


def test_pass2_confirmed_blocker_suppresses_duplicate_advisory_from_other_pass(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(
        tmp_path,
        {
            ".arondir/review.toml": (
                '[rules.docs-sync]\nenabled = false\n'
                '[rules.consistency]\nenabled = false\n'
                '[rules.logging-naming]\nenabled = false\n'
                '[rules.api-encapsulation]\nenabled = false\n'
                '[rules.repo-fit]\nenabled = false\n'
                '[rules.alternatives]\nenabled = false\n'
                '[rules.test-quality]\nenabled = false\n'
                '[rules.duplication]\npass = "craft"\n'
            ),
            "app.py": "a = 1\nb = 2\n",
        },
        {"app.py": "a = 10\nb = 20\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)

    def ask(stage, checkout, prompt, idx):
        if "Review pass: default" in prompt:
            return json.dumps({
                "verdict": "REQUEST_CHANGES",
                "body": "Cache write disabled.",
                "findings": [
                    {"rule_id": "defects", "severity": "blocking", "path": "app.py", "line": 1, "body": "Blocker on line 1."},
                ],
            })
        if "Review pass: craft" in prompt:
            return json.dumps({
                "verdict": "COMMENT",
                "body": "Advisory pass notes.",
                "findings": [
                    {"rule_id": "duplication", "severity": "advisory", "path": "app.py", "line": 1, "body": "Duplicate comment on line 1."},
                    {"rule_id": "duplication", "severity": "advisory", "path": "app.py", "line": 2, "body": "Keep note on line 2."},
                ],
            })
        return json.dumps({
            "verdict": "REQUEST_CHANGES",
            "body": "Confirmed blocker on line 1.",
            "findings": [
                {"rule_id": "defects", "severity": "blocking", "path": "app.py", "line": 1, "body": "Confirmed blocker on line 1."},
            ],
        })

    harness, prompts = _make_review_harness(ask)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    job = _make_auto_job(repo)
    worker.run(job)

    assert len(prompts) == 3
    assert "Return ONLY one raw JSON object starting with '{'" in prompts[0]
    assert "Focus strictly on the active rules for this pass" in prompts[0]
    assert "falsify" in prompts[2]
    assert "package-wide vs per-item" in prompts[2]
    comments = github.review.call_args.args[2]["comments"]
    assert [(c["line"], c["body"]) for c in comments] == [
        (1, "**[blocking · defects]** Confirmed blocker on line 1."),
        (2, "**[advisory · duplication]** Keep note on line 2."),
    ]


def test_merge_findings_preserves_distinct_specific_advisories_and_collapses_overlapping_dupes():
    from arondir.review import _merge_findings

    # Generic note drops while two distinct specific rules on the same line both survive.
    merged_generic = _merge_findings([
        {"path": "a.ts", "line": 10, "rule_id": "consistency", "severity": "advisory", "body": "General style remark.", "_badge": True, "_pass": "conventions"},
        {"path": "a.ts", "line": 10, "rule_id": "logging-naming", "severity": "advisory", "body": "Use trace log level for outgoing packet.", "_badge": False, "_pass": "conventions"},
        {"path": "a.ts", "line": 10, "rule_id": "api-encapsulation", "severity": "advisory", "body": "Keep internal helper unexported.", "_badge": False, "_pass": "design"},
    ])
    assert [(m["rule_id"], m["_badge"]) for m in merged_generic] == [
        ("logging-naming", True),
        ("api-encapsulation", True),
    ]

    # Unrelated cross-pass advisories on the same line stay; textually overlapping cross-pass duplicate collapses.
    merged_overlap = _merge_findings([
        {"path": "a.ts", "line": 12, "rule_id": "typeberry-idioms", "severity": "advisory", "body": "Mark exportedSegments field readonly to prevent mutation.", "_badge": False, "_pass": "conventions"},
        {"path": "a.ts", "line": 12, "rule_id": "api-encapsulation", "severity": "advisory", "body": "Mark exportedSegments field readonly to prevent external mutation.", "_badge": True, "_pass": "design"},
        {"path": "a.ts", "line": 12, "rule_id": "duplication", "severity": "advisory", "body": "Reuse Bytes.fill helper from core bytes package.", "_badge": False, "_pass": "design"},
    ])
    assert [m["rule_id"] for m in merged_overlap] == ["api-encapsulation", "duplication"]
    assert merged_overlap[0]["_badge"] is True


def test_summary_validation_catches_cross_paragraph_narration_and_cleans_section_bullets_as_findings(tmp_path):
    from arondir.review import ReviewMixin

    split_narration = "I\n\nran the tests."
    assert ReviewMixin._summary_needs_edit(split_narration) is True

    # Ensure _review_copy submits cross-paragraph narration as one 'summary' field
    # and submits generated section '- ' bullets as 'finding' (1000-char limit), keeping headings intact.
    captured = []

    class DummyReview(ReviewMixin):
        def _review_texts(self, job, fields, *, stage="reviewing", extra_private=()):
            captured.append(list(fields))
            return [text.replace("I\n\nran the tests.", "Behavior matches spec.") for _, text in fields]

    dummy = DummyReview()
    cleaned_narration = dummy._review_copy(object(), split_narration, [])
    assert captured[-1] == [("summary", split_narration)]
    assert cleaned_narration == "Behavior matches spec."

    long_bullet = "**[defects] file.ts:1**: " + ("x" * 700)
    body = f"Short overview.\n\n### Blocking issues\n- {long_bullet}\n\n### Suggestions & review notes\n- **[duplication] a.ts:2**: Reuse helper."
    assert ReviewMixin._summary_needs_edit(body) is False
    rebuilt = dummy._review_copy(object(), body, [{"body": "Inline finding."}])
    assert captured[-1] == [
        ("summary", "Short overview."),
        ("finding", long_bullet),
        ("finding", "**[duplication] a.ts:2**: Reuse helper."),
        ("finding", "Inline finding."),
    ]
    assert "### Blocking issues\n- " in rebuilt  # legacy body without counts
    assert "### Suggestions & review notes\n- " in rebuilt


def _format_dummy(captured):
    from arondir.review import ReviewMixin

    class FormatDummy(ReviewMixin):
        def _partition_findings(self, target, base, sha, findings):
            return [
                {
                    "path": item["path"],
                    "line": item["line"],
                    "side": "RIGHT",
                    "body": item["body"],
                    "_severity": item.get("severity", "advisory"),
                }
                for item in findings
            ], []

        def _review_texts(self, job, fields, *, stage="reviewing", extra_private=()):
            captured.append(list(fields))
            return [text for _, text in fields]

        def _public(self, job, text):
            return text

        def _private_content(self, job, text, extra_private=()):
            pass

    return FormatDummy()


def test_format_review_output_prepends_triage_header_for_changes_requested():
    captured = []
    dummy = _format_dummy(captured)
    merged = {
        "verdict": "REQUEST_CHANGES",
        "blocking_summaries": ["Blocking prose."],
        "findings": [
            {"path": "app.py", "line": 2, "severity": "blocking", "rule_id": "defects", "body": "Overflow."},
        ],
        "pr_findings": [
            {"title": "Missing flag", "body": "Issue #42 requires it.", "rule_id": "closing-issues", "severity": "blocking"},
            {"title": "Use dataclass", "body": "Clarifies callers.", "rule_id": "alternatives", "severity": "advisory"},
        ],
    }
    summary, comments = dummy._format_review_output(object(), object(), "base", "sha", merged)
    assert summary.startswith(
        "## 🔴 Changes requested\n\n"
        "**Risk:** 🔴 High · **Blocking:** 2 · **Advisory:** 1 · **Inline comments:** 1\n"
        "**Next step:** Fix the blocking issues below before merging. Advisory notes are optional.\n\n"
        "Blocking prose.\n\n"
        "### 🔴 Blocking issues (1)\n"
    )
    assert "### 💡 Suggestions & review notes (1)\n" in summary
    assert len(comments) == 1


def test_format_review_output_header_for_approve_and_advisory_comment():
    dummy = _format_dummy([])
    approve, _ = dummy._format_review_output(object(), object(), "base", "sha", {
        "verdict": "APPROVE", "blocking_summaries": ["Clean."],
        "findings": [], "pr_findings": [],
    })
    assert approve.startswith(
        "## ✅ Approved\n\n"
        "**Risk:** 🟢 Low · **Blocking:** 0 · **Advisory:** 0 · **Inline comments:** 0\n"
        "**Next step:** No issues found in this review."
    )

    comment, _ = dummy._format_review_output(object(), object(), "base", "sha", {
        "verdict": "COMMENT", "advisory_summaries": ["Design note."],
        "findings": [
            {"path": "app.py", "line": 1, "severity": "advisory", "rule_id": "duplication", "body": "Reuse helper."},
        ],
        "pr_findings": [],
    })
    assert "**Risk:** 🟡 Medium · **Blocking:** 0 · **Advisory:** 1 · **Inline comments:** 1" in comment
    assert "**Next step:** Worth a look: advisory notes below, nothing blocking." in comment


def test_review_copy_preserves_triage_header_and_new_section_headings():
    from arondir.review import ReviewMixin, _split_review_body_sections

    captured = []
    dummy = _format_dummy(captured)
    body = (
        "## 🔴 Changes requested\n\n"
        "**Risk:** 🔴 High · **Blocking:** 1 · **Advisory:** 0 · **Inline comments:** 0\n"
        "**Next step:** Fix the blocking issues below before merging. Advisory notes are optional.\n\n"
        "Short overview.\n\n"
        "### 🔴 Blocking issues (1)\n"
        "- **[defects] app.py:1**: Overflow."
    )
    prose, sections = _split_review_body_sections(body)
    assert prose == "Short overview."
    assert sections == [("### 🔴 Blocking issues (1)", ["- **[defects] app.py:1**: Overflow."])]
    assert ReviewMixin._summary_needs_edit(body) is False
    rebuilt = dummy._review_copy(object(), body, [])
    assert rebuilt == body
    assert captured[-1] == [
        ("summary", "Short overview."),
        ("finding", "**[defects] app.py:1**: Overflow."),
    ]

def test_review_routes_passes_and_pass2_to_configured_models(tmp_path):
    from contextlib import contextmanager

    repo = "example/app"
    git, base, head = _make_git_pr(
        tmp_path,
        {
            ".arondir/review.toml": (
                '[rules.docs-sync]\nenabled = false\n'
                '[rules.consistency]\nenabled = false\n'
                '[rules.logging-naming]\nenabled = false\n'
                '[rules.api-encapsulation]\nenabled = false\n'
                '[rules.repo-fit]\nenabled = false\n'
                '[rules.alternatives]\nenabled = false\n'
                '[rules.test-quality]\nenabled = false\n'
                '[rules.defects]\nmodel = "or-smart"\n'
                '[rules.duplication]\npass = "default"\nmodel = "or-fast"\n'
            ),
            "app.py": "a = 1\nb = 2\n",
        },
        {"app.py": "a = 10\nb = 20\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)

    active_models: list[str] = []
    prompts: list[tuple[str, str]] = []
    current_label = ["local-coder"]

    class ModelAwareHarness:
        @contextmanager
        def model_context(self, profile):
            prev = current_label[0]
            current_label[0] = profile.label
            try:
                yield profile
            finally:
                current_label[0] = prev

        def ask(self, stage, checkout, prompt, **kwargs):
            if stage == "discovering_checks":
                return json.dumps({"checks": []})
            label = current_label[0]
            active_models.append(label)
            prompts.append((label, prompt))
            if "Perform a read-only verification pass" in prompt:
                return json.dumps({
                    "verdict": "REQUEST_CHANGES",
                    "body": "Verified defect on line 1.",
                    "findings": [
                        {"rule_id": "defects", "severity": "blocking", "path": "app.py", "line": 1, "body": "Verified defect on line 1."}
                    ],
                })
            if '"id": "defects"' in prompt:
                return json.dumps({
                    "verdict": "REQUEST_CHANGES",
                    "body": "Defect on line 1.",
                    "findings": [
                        {"rule_id": "defects", "severity": "blocking", "path": "app.py", "line": 1, "body": "Defect on line 1."}
                    ],
                })
            return json.dumps({
                "verdict": "COMMENT",
                "body": "Advisory pass on fast model.",
                "findings": [
                    {"rule_id": "duplication", "severity": "advisory", "path": "app.py", "line": 1, "body": "Advisory suppressed by cross-pass blocker."},
                    {"rule_id": "duplication", "severity": "advisory", "path": "app.py", "line": 2, "body": "Keep advisory on line 2."},
                ],
            })

    cfg = {
        "data_dir": str(tmp_path),
        "owner": "worker",
        "allowed_repos": [repo],
        "task_timeout": 900,
        "endpoints": {
            "local": {"url": "http://127.0.0.1:8080/v1"},
            "openrouter": {"url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY"},
        },
        "models": {
            "local-coder": {"endpoint": "local", "model": "qwen3-coder", "reasoning_effort": "high"},
            "or-fast": {"endpoint": "openrouter", "model": "anthropic/claude-haiku-4.5", "reasoning_effort": "low"},
            "or-smart": {"endpoint": "openrouter", "model": "anthropic/claude-sonnet-4.6", "reasoning_effort": "high"},
            "or-verify": {"endpoint": "openrouter", "model": "openai/gpt-5.4", "reasoning_effort": "high"},
        },
        "routing": {
            "default": "local-coder",
            "pr_review": "or-fast",
            "pr_review_verify": "or-verify",
        },
    }
    events = []
    worker = Workflow(
        cfg,
        ModelAwareHarness(),
        lambda event, **fields: events.append((event, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    job = _make_auto_job(repo)
    worker.run(job)

    # Pass 1a: default pass on or-fast (allow_question=True)
    # Pass 1b: default pass split for defects on or-smart (allow_question=False!)
    # Pass 2: verification pass on or-verify
    assert active_models == ["or-fast", "or-smart", "or-verify"]
    assert "product decision is required" in prompts[0][1]
    assert "product decision is required" not in prompts[1][1]
    assert "Perform a read-only verification pass" in prompts[2][1]
    # Cross-pass deduplication recognized default@or-fast vs default@or-smart and suppressed line 1 advisory.
    comments = github.review.call_args.args[2]["comments"]
    assert [(c["line"], c["body"]) for c in comments] == [
        (1, "**[blocking · defects]** Verified defect on line 1."),
        (2, "**[advisory · duplication]** Keep advisory on line 2."),
    ]
    assert any(ev == "workflow" and fields.get("model_label") == "or-smart" for ev, fields in events)
    assert any(ev == "workflow" and fields.get("model_label") == "or-verify" for ev, fields in events)


def test_review_text_allows_html_comment_markers_only_inside_closed_code_and_never_arondir_markers():
    from arondir import review_text

    # Quoted inline code and fenced suggestion blocks containing non-arondir HTML comment markers pass.
    inline_ok = "Update `<!-- example:basic-import -->` matching in `extract-examples.mjs`."
    assert review_text._edit_reasons("finding", inline_ok) == []
    assert review_text.has_unsuitable_content("finding", inline_ok) is False

    fenced_ok = (
        "Add the missing import inside the example block:\n"
        "```suggestion\n"
        "// <!-- example:codec-basic -->\n"
        "import assert from 'node:assert';\n"
        "// <!-- /example:codec-basic -->\n"
        "```"
    )
    assert review_text._edit_reasons("finding", fenced_ok) == []
    assert review_text.has_unsuitable_content("finding", fenced_ok) is False

    double_tick_ok = "Regex `` /<!-- example:(\\w+) -->/ `` misses nested markers."
    assert review_text._edit_reasons("finding", double_tick_ok) == []

    # Raw HTML comments outside code remain rejected with a clear reason.
    assert review_text._edit_reasons("finding", "Marker <!-- example:basic --> is broken.") == [
        "raw_html_comment_outside_code"
    ]
    assert review_text.has_unsuitable_content("finding", "<!-- hidden -->") is True

    # Backslash-escaped backticks and unclosed fences fail closed.
    assert review_text._edit_reasons("finding", r"\`<!-- hidden -->\`") == ["raw_html_comment_outside_code"]
    assert review_text._edit_reasons("finding", "```ts\n// <!-- unclosed fence -->") == [
        "raw_html_comment_outside_code"
    ]
    # Pathological many-unclosed-fences input stays O(N) and still fails closed.
    many_fences = "```x\n" * 1500 + "<!-- hidden -->"
    assert review_text._edit_reasons("finding", many_fences, include_length=False) == [
        "raw_html_comment_outside_code"
    ]
    assert review_text._edit_reasons("finding", "`unclosed\n\n<!-- next paragraph -->`") == [
        "raw_html_comment_outside_code"
    ]
    assert review_text._edit_reasons("finding", "`line1\n# heading\n<!-- hidden -->`") == [
        "raw_html_comment_outside_code"
    ]

    # Forged Arondir markers are rejected everywhere, including inside code spans and fenced blocks.
    assert review_text._edit_reasons("finding", "Do not emit `<!-- arondir-review:abc -->`.") == [
        "reserved_internal_marker"
    ]
    assert review_text._edit_reasons("finding", "```\n<!-- ARONDIR-QUESTION:xyz -->\n```") == [
        "reserved_internal_marker"
    ]
    assert review_text.has_unsuitable_content("summary", "<!-- arondir-review:bogus -->") is True


def test_review_pass_prompt_excludes_automated_tooling_checks(tmp_path):
    repo = "o/r"
    git, base, head = _make_git_pr(
        tmp_path,
        {"app.py": "a = 1\n"},
        {"app.py": "a = 2\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)
    harness, prompts = _make_review_harness(
        lambda stage, checkout, prompt, idx: json.dumps({
            "verdict": "APPROVE",
            "body": "The constant update is clean.",
            "findings": [],
        })
    )
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_auto_job(repo))
    assert prompts
    assert "caught by automated tooling" in prompts[0]
    assert "spelling typos" in prompts[0]


def test_large_pr_diff_is_filtered_and_chunked_cleanly_end_to_end(tmp_path):
    repo = "o/r"
    big_a = "\n".join(f"export const a{i} = '{'x' * 350}';" for i in range(75)) + "\n"
    big_b = "\n".join(f"export const b{i} = '{'y' * 350}';" for i in range(75)) + "\n"
    huge_json = '{"genesis": "' + ("f" * 5000) + '"}\n'
    git, base, head = _make_git_pr(
        tmp_path,
        {
            "packages/core/alpha/a.ts": "export const a0 = '';\n",
            "packages/jam/beta/b.ts": "export const b0 = '';\n",
            "packages/configs/dev-full.json": "{}\n",
        },
        {
            "packages/core/alpha/a.ts": big_a,
            "packages/jam/beta/b.ts": big_b,
            "packages/configs/dev-full.json": huge_json,
        },
        repo=repo,
    )
    github = _make_github(repo, base, head)
    events = []

    def ask(stage, checkout, prompt, idx):
        if "Pull request diff chunk 1/2" in prompt:
            return json.dumps({
                "verdict": "APPROVE",
                "body": "Alpha chunk looks clean.",
                "findings": [],
            })
        if "Pull request diff chunk 2/2" in prompt:
            return json.dumps({
                "verdict": "REQUEST_CHANGES",
                "body": "Beta chunk leaks handle on error.",
                "findings": [{
                    "rule_id": "defects",
                    "severity": "blocking",
                    "path": "packages/jam/beta/b.ts",
                    "line": 1,
                    "body": "Beta leaks handle when initialization fails.",
                }],
            })
        # Pass 2 verification
        return json.dumps({
            "verdict": "REQUEST_CHANGES",
            "body": "Beta leaks handle when initialization fails.",
            "findings": [{
                "rule_id": "defects",
                "severity": "blocking",
                "path": "packages/jam/beta/b.ts",
                "line": 1,
                "body": "Beta leaks handle when initialization fails.",
            }],
        })

    harness, prompts = _make_review_harness(ask)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "reviews": {"max_passes": 1}},
        harness,
        lambda event, **fields: events.append((event, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_auto_job(repo))

    assert len(prompts) == 3
    assert "Pull request diff chunk 1/2" in prompts[0]
    assert "Pull request diff chunk 2/2" in prompts[1]
    assert "dev-full.json" in prompts[0] and ("f" * 5000) not in prompts[0]
    assert "dev-full.json" in prompts[2] and ("f" * 5000) not in prompts[2]
    assert "Alpha chunk looks clean." not in prompts[2]
    assert any(ev == "workflow" and f.get("stage") == "review_diff_filtered" for ev, f in events)
    assert any(ev == "workflow" and f.get("stage") == "review_pass_chunked" and f.get("chunks") == 2 for ev, f in events)
    payload = github.review.call_args.args[2]
    assert payload["event"] == "REQUEST_CHANGES"
    assert len(payload["comments"]) == 1 and payload["comments"][0]["path"] == "packages/jam/beta/b.ts"


def test_merge_pass_results_scopes_chunk_summary_dedup_by_pass_index():
    from arondir.review import _merge_pass_results
    from arondir.review_rules import ReviewRule

    rule_a = ReviewRule(
        id="defects", title="defects", enabled=True, severity="blocking", scope="diff",
        pass_name="default", paths=["**"], exclude=[], locked=False, requires_issues=False,
        body="check", trusted=True, source="builtin",
    )
    merged = _merge_pass_results(
        [
            {
                "pass_index": 0,
                "pass_name": "default",
                "pass_tag": "default",
                "pass_rules": [rule_a],
                "result": {"verdict": "APPROVE", "body": "Pass 0 clean summary.", "terminal": True, "findings": [], "pr_findings": []},
            },
            {
                "pass_index": 1,
                "pass_name": "default",
                "pass_tag": "default",
                "pass_rules": [rule_a],
                "result": {
                    "verdict": "REQUEST_CHANGES",
                    "body": "Pass 1 blocker summary.",
                    "terminal": False,
                    "findings": [{"rule_id": "defects", "severity": "blocking", "path": "a.ts", "line": 1, "body": "Bug."}],
                    "pr_findings": [],
                },
            },
        ],
        comment_only=False,
    )
    assert "Pass 0 clean summary." in merged["body"]
    assert "Pass 1 blocker summary." in merged["body"]


def test_validate_finding_metadata_accepts_and_rejects_confidence():
    ok = {
        "verdict": "COMMENT",
        "body": "Advisory note.",
        "findings": [
            {"path": "app.py", "line": 1, "body": "Check naming.", "confidence": "medium"},
        ],
        "pr_findings": [
            {"title": "Boundary", "body": "Keep helper private.", "confidence": "high"},
        ],
    }
    assert _validate_response("reviewing", ok) == ok

    for bad in ("sure", "", 1, None, True):
        with pytest.raises(ResponseError, match="confidence"):
            _validate_response(
                "reviewing",
                {
                    "verdict": "COMMENT",
                    "body": "Note.",
                    "findings": [{"path": "app.py", "line": 1, "body": "Check.", "confidence": bad}],
                },
            )
        with pytest.raises(ResponseError, match="confidence"):
            _validate_response(
                "reviewing",
                {
                    "verdict": "COMMENT",
                    "body": "Note.",
                    "pr_findings": [{"title": "T", "body": "B", "confidence": bad}],
                },
            )


def test_min_confidence_low_default_skips_confidence_filter(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)
    harness, _ = _make_review_harness(json.dumps({
        "verdict": "COMMENT",
        "body": "Minor naming suggestion.",
        "findings": [
            {"rule_id": "consistency", "severity": "advisory", "path": "app.py", "line": 1, "body": "Rename x.", "confidence": "low"},
        ],
    }))
    harness.reason.side_effect = AssertionError("review_confidence must not run when min_confidence is low")
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    harness.reason.assert_not_called()
    payload = github.review.call_args.args[2]
    assert len(payload["comments"]) == 1


def test_min_confidence_medium_filters_low_advisories_and_preserves_approve(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(
        tmp_path,
        {
            ".arondir/review.toml": '[rules.alternatives]\npass = "design"\n',
            "app.py": "x = 1\n",
        },
        {"app.py": "x = 2\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)
    events = []
    reason_calls = []

    def ask(stage, checkout, prompt, idx):
        if idx == 1:
            return json.dumps({
                "verdict": "APPROVE",
                "body": "The updated constant initializes cleanly.",
                "findings": [],
            })
        return json.dumps({
            "verdict": "COMMENT",
            "body": "Two minor style notes found.",
            "findings": [
                {"rule_id": "alternatives", "severity": "advisory", "path": "app.py", "line": 1, "body": "Pure style nitpick."},
            ],
            "pr_findings": [
                {"rule_id": "alternatives", "severity": "advisory", "title": "Weak note", "body": "Speculative restructure."},
            ],
        })

    harness, _ = _make_review_harness(ask)

    def fake_reason(stage, instructions, data):
        reason_calls.append((stage, data))
        assert stage == "review_confidence"
        assert len(data["findings"]) == 2
        assert data["file_snippets"] and data["file_snippets"][0]["path"] == "app.py"
        assert any(r["id"] == "alternatives" for r in data["active_rules"])
        return {
            "ratings": [
                {"index": 0, "confidence": "low", "reason": "Pure style nitpick."},
                {"index": 1, "confidence": "low", "reason": "Speculative."},
            ]
        }

    harness.reason.side_effect = fake_reason
    worker = Workflow(
        {
            "data_dir": str(tmp_path),
            "owner": "worker",
            "allowed_repos": [repo],
            "reviews": {"min_confidence": "medium"},
        },
        harness,
        lambda ev, **fields: events.append((ev, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    assert len(reason_calls) == 1
    payload = github.review.call_args.args[2]
    assert payload["event"] == "APPROVE"
    assert payload["comments"] == []
    assert "The updated constant initializes cleanly." in payload["body"]
    assert "Two minor style notes found." not in payload["body"]
    assert "Suggestions & review notes" not in payload["body"]
    assert any(
        ev == "workflow"
        and fields.get("stage") == "review_confidence_filtered"
        and fields.get("kept") == 0
        and fields.get("dropped") == 2
        and fields.get("fallback") is False
        for ev, fields in events
    )


def test_min_confidence_downgrades_request_changes_to_comment_never_approve(tmp_path):
    from arondir import review_text

    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)
    events = []

    harness, _ = _make_review_harness(json.dumps({
        "verdict": "REQUEST_CHANGES",
        "body": "Assignment might overflow in some hypothetical caller.",
        "findings": [
            {"rule_id": "defects", "severity": "blocking", "path": "app.py", "line": 1, "body": "Speculative overflow."},
        ],
    }))

    def fake_reason(stage, instructions, data):
        assert stage == "review_confidence"
        return {"ratings": [{"index": 0, "confidence": "low", "reason": "Speculative."}]}

    harness.reason.side_effect = fake_reason
    worker = Workflow(
        {
            "data_dir": str(tmp_path),
            "owner": "worker",
            "allowed_repos": [repo],
            "reviews": {"min_confidence": "medium", "max_passes": 1},
        },
        harness,
        lambda ev, **fields: events.append((ev, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    payload = github.review.call_args.args[2]
    assert payload["event"] == "COMMENT"
    assert payload["comments"] == []
    assert "No material issues were identified in this change." in payload["body"]
    assert "Speculative overflow" not in payload["body"]
    assert not review_text.has_unsuitable_content("summary", "No material issues were identified in this change.")
    assert not review_text.needs_edit("summary", "No material issues were identified in this change.")
    assert not review_text.has_unsuitable_content("summary", "Blocking issues are noted below.")
    assert not review_text.has_unsuitable_content("summary", "Non-blocking suggestions are noted below.")
    assert any(
        ev == "workflow"
        and fields.get("stage") == "review_verdict_downgraded"
        and fields.get("pass_name") == "confidence_filter"
        for ev, fields in events
    )


def test_min_confidence_partial_blocker_drop_replaces_stale_blocking_summary(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(
        tmp_path,
        {"app.py": "a = 1\nb = 2\n"},
        {"app.py": "a = 10\nb = 20\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)
    harness, _ = _make_review_harness(json.dumps({
        "verdict": "REQUEST_CHANGES",
        "body": "Fix both real bug A and speculative bug B.",
        "findings": [
            {"rule_id": "defects", "severity": "blocking", "path": "app.py", "line": 1, "body": "Real bug A."},
            {"rule_id": "defects", "severity": "blocking", "path": "app.py", "line": 2, "body": "Speculative bug B."},
        ],
    }))
    harness.reason.side_effect = lambda stage, instructions, data: {
        "ratings": [
            {"index": 0, "confidence": "high", "reason": "Verified."},
            {"index": 1, "confidence": "low", "reason": "Unverified."},
        ]
    }
    worker = Workflow(
        {
            "data_dir": str(tmp_path),
            "owner": "worker",
            "allowed_repos": [repo],
            "reviews": {"min_confidence": "medium", "max_passes": 1},
        },
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    payload = github.review.call_args.args[2]
    assert payload["event"] == "REQUEST_CHANGES"
    assert len(payload["comments"]) == 1
    assert payload["comments"][0]["line"] == 1
    assert "Blocking issues are noted below." in payload["body"]
    assert "speculative bug B" not in payload["body"]


@pytest.mark.parametrize("failure_mode", ["harness_error", "incomplete", "duplicate", "bool_index", "bad_value"])
def test_confidence_filter_fallback_uses_inline_confidence_on_error_or_malformed(tmp_path, failure_mode):
    from arondir.sandbox import HarnessError

    repo = "org/repo"
    git, base, head = _make_git_pr(
        tmp_path,
        {"app.py": "a = 1\nb = 2\nc = 3\n"},
        {"app.py": "a = 10\nb = 20\nc = 30\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)
    events = []
    harness, _ = _make_review_harness(json.dumps({
        "verdict": "COMMENT",
        "body": "Three observations.",
        "findings": [
            {"rule_id": "consistency", "severity": "advisory", "path": "app.py", "line": 1, "body": "Keep unlabeled."},
            {"rule_id": "consistency", "severity": "advisory", "path": "app.py", "line": 2, "body": "Keep inline medium.", "confidence": "medium"},
            {"rule_id": "consistency", "severity": "advisory", "path": "app.py", "line": 3, "body": "Drop inline low.", "confidence": "low"},
        ],
    }))

    def bad_reason(stage, instructions, data):
        assert stage == "review_confidence"
        if failure_mode == "harness_error":
            raise HarnessError("local model unavailable")
        if failure_mode == "incomplete":
            return {"ratings": [{"index": 0, "confidence": "high"}]}
        if failure_mode == "duplicate":
            return {
                "ratings": [
                    {"index": 0, "confidence": "high"},
                    {"index": 0, "confidence": "medium"},
                    {"index": 1, "confidence": "low"},
                ]
            }
        if failure_mode == "bool_index":
            return {
                "ratings": [
                    {"index": False, "confidence": "high"},
                    {"index": True, "confidence": "medium"},
                    {"index": 2, "confidence": "low"},
                ]
            }
        return {
            "ratings": [
                {"index": 0, "confidence": "high"},
                {"index": 1, "confidence": "certain"},
                {"index": 2, "confidence": "low"},
            ]
        }

    harness.reason.side_effect = bad_reason
    worker = Workflow(
        {
            "data_dir": str(tmp_path),
            "owner": "worker",
            "allowed_repos": [repo],
            "reviews": {"min_confidence": "medium"},
        },
        harness,
        lambda ev, **fields: events.append((ev, fields)),
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    payload = github.review.call_args.args[2]
    assert payload["event"] == "COMMENT"
    kept_lines = [c["line"] for c in payload["comments"]]
    assert kept_lines == [1, 2]
    assert any(ev == "workflow" and fields.get("stage") == "review_confidence_filter_fallback" for ev, fields in events)
    assert any(
        ev == "workflow"
        and fields.get("stage") == "review_confidence_filtered"
        and fields.get("fallback") is True
        and fields.get("kept") == 2
        and fields.get("dropped") == 1
        for ev, fields in events
    )


def test_load_checkout_snippets_blocks_symlinks_and_traversal(tmp_path):
    from arondir.review import _load_checkout_snippets

    checkout = tmp_path / "repo"
    checkout.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET\n", encoding="utf-8")

    (checkout / "src").mkdir()
    (checkout / "src" / "real.ts").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (checkout / "src" / "link.ts").symlink_to(outside)
    (checkout / "dirlink").symlink_to(tmp_path)
    (checkout / ".git").mkdir()
    (checkout / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    snippets = _load_checkout_snippets(
        checkout,
        [
            {"path": "src/real.ts", "line": 2},
            {"path": "src/link.ts", "line": 1},
            {"path": "dirlink/secret.txt", "line": 1},
            {"path": "../secret.txt", "line": 1},
            {"path": ".git/config", "line": 1},
            {"path": str(outside), "line": 1},
        ],
    )
    assert len(snippets) == 1
    assert snippets[0]["path"] == "src/real.ts"
    assert "   2: line2" in snippets[0]["snippet"]
    assert all("TOP_SECRET" not in s["snippet"] for s in snippets)


def test_load_checkout_snippets_skips_over_budget_instead_of_tail_truncating(tmp_path):
    from arondir.review import _load_checkout_snippets

    checkout = tmp_path / "repo"
    checkout.mkdir()
    (checkout / "a.ts").write_text("\n".join(f"const a{i} = '{'x' * 40}';" for i in range(1, 21)) + "\n", encoding="utf-8")
    (checkout / "b.ts").write_text("\n".join(f"const b{i} = '{'y' * 40}';" for i in range(1, 21)) + "\n", encoding="utf-8")
    (checkout / "c.ts").write_text("const c1 = 1;\nconst c2 = 2;\n", encoding="utf-8")

    # Budget fits a.ts (~1080 bytes) + c.ts (~40 bytes), but cannot fit full b.ts (~1080 bytes).
    snippets = _load_checkout_snippets(
        checkout,
        [
            {"path": "a.ts", "line": 10},
            {"path": "b.ts", "line": 18},
            {"path": "c.ts", "line": 2},
        ],
        radius=25,
        max_bytes=1300,
    )
    assert [s["path"] for s in snippets] == ["a.ts", "c.ts"]
    assert "  10: const a10" in snippets[0]["snippet"]
    assert "   2: const c2" in snippets[1]["snippet"]


def test_load_checkout_snippets_extracts_pr_finding_doc_refs_safely(tmp_path):
    from arondir.review import _load_checkout_snippets

    checkout = tmp_path / "repo"
    checkout.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("SECRET_DOC\n", encoding="utf-8")
    (checkout / "docs").mkdir()
    (checkout / "docs" / "guide.md").write_text(
        "\n".join([*(f"line {i}" for i in range(1, 51)), "Default `OTEL_ENABLED` is `true`.", "tail line"]) + "\n",
        encoding="utf-8",
    )
    (checkout / "README.md").write_text("intro 1\nintro 2\nexact line 3\n", encoding="utf-8")
    (checkout / "docs" / "link.md").symlink_to(outside)

    snippets = _load_checkout_snippets(
        checkout,
        [],
        [
            {
                "title": "Stale default in docs/guide.md",
                "body": "docs/guide.md still documents `OTEL_ENABLED` as `true`; also check README.md:3 and docs/link.md.",
            },
            {
                "title": "Traversal attempt ../outside.md",
                "body": "Ignore ../outside.md and nonexistent.md.",
            },
        ],
        radius=2,
    )
    by_path = {s["path"]: s for s in snippets}
    assert set(by_path) == {"docs/guide.md", "README.md"}
    assert by_path["docs/guide.md"]["line"] == 51
    assert "  51: Default `OTEL_ENABLED` is `true`." in by_path["docs/guide.md"]["snippet"]
    assert by_path["README.md"]["line"] == 3
    assert "   3: exact line 3" in by_path["README.md"]["snippet"]


def test_confidence_filter_uses_pr_review_verify_routing_profile(tmp_path):
    from contextlib import contextmanager

    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)
    used_models = []
    active_model = {"label": "default"}

    harness, _ = _make_review_harness(json.dumps({
        "verdict": "COMMENT",
        "body": "Minor note.",
        "findings": [
            {"rule_id": "consistency", "severity": "advisory", "path": "app.py", "line": 1, "body": "Keep note."},
        ],
    }))

    @contextmanager
    def model_context(profile):
        prev = active_model["label"]
        active_model["label"] = profile.label
        try:
            yield
        finally:
            active_model["label"] = prev

    harness.model_context = model_context

    def fake_reason(stage, instructions, data):
        used_models.append((stage, active_model["label"]))
        return {"ratings": [{"index": 0, "confidence": "medium", "reason": "Useful."}]}

    harness.reason.side_effect = fake_reason
    worker = Workflow(
        {
            "data_dir": str(tmp_path),
            "owner": "worker",
            "allowed_repos": [repo],
            "endpoints": {"local": {"url": "http://127.0.0.1:8080/v1"}},
            "models": {
                "default": {"endpoint": "local", "model": "local-review", "reasoning_effort": "high", "timeout": 60},
                "verifier": {"endpoint": "local", "model": "local-verify", "reasoning_effort": "high", "timeout": 60},
            },
            "routing": {
                "default": "default",
                "pr_review": "default",
                "pr_review_verify": "verifier",
            },
            "reviews": {"min_confidence": "medium"},
        },
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    assert used_models == [("review_confidence", "verifier")]


def test_default_builtin_rules_run_four_focused_passes_and_allow_per_repo_opt_out(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(
        tmp_path,
        {"src/app.py": "x = 1\n", "tests/test_app.py": "assert 1 == 1\n"},
        {"src/app.py": "x = 2\n", "tests/test_app.py": "assert 2 == 2\n"},
        repo=repo,
    )
    github = _make_github(repo, base, head)

    def ask(stage, checkout, prompt, idx):
        if "Review pass: default" in prompt:
            return json.dumps({"verdict": "APPROVE", "body": "No blocking issues found."})
        return json.dumps({"verdict": "COMMENT", "body": "Advisory pass clean."})

    harness, prompts = _make_review_harness(ask)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    assert len(prompts) == 4
    assert "Review pass: default" in prompts[0] and '"id": "defects"' in prompts[0]
    assert "Review pass: completeness" in prompts[1] and '"id": "docs-sync"' in prompts[1]
    assert "Review pass: conventions" in prompts[2] and '"id": "logging-naming"' in prompts[2]
    assert "Review pass: design" in prompts[3]
    for rid in ("api-encapsulation", "duplication", "repo-fit", "alternatives", "test-quality"):
        assert f'"id": "{rid}"' in prompts[3]

    # Per-repo opt-out disables individual built-in rules cleanly.
    git2, base2, head2 = _make_git_pr(
        tmp_path / "optout",
        {
            ".arondir/review.toml": "[rules.docs-sync]\nenabled = false\n[rules.logging-naming]\nenabled = false\n",
            "src/app.py": "x = 1\n",
        },
        {"src/app.py": "x = 2\n"},
        repo=repo,
    )
    github2 = _make_github(repo, base2, head2)
    harness2, prompts2 = _make_review_harness(ask)
    worker2 = Workflow(
        {"data_dir": str(tmp_path / "optout"), "owner": "worker", "allowed_repos": [repo]},
        harness2,
        lambda *a, **k: None,
        github=github2,
        git_factory=lambda *a: git2,
    )
    worker2.run(_make_queue_job(repo))

    assert len(prompts2) == 3
    assert all("Review pass: completeness" not in p for p in prompts2)
    assert all('"id": "logging-naming"' not in p for p in prompts2)


def test_merge_pr_findings_deduplicates_cross_pass_and_demoted_advisories(tmp_path):
    from arondir.review import _merge_pr_findings

    # Direct unit test: generic demoted consistency finding collapses into specific docs-sync on same path:line.
    merged = _merge_pr_findings([
        {
            "rule_id": "docs-sync",
            "severity": "advisory",
            "title": "Stale OTEL_ENABLED default in bin/jam/README.md",
            "body": "`bin/jam/README.md:177` still lists the `OTEL_ENABLED` default as `true`.",
            "confidence": "medium",
            "_pass": "completeness",
        },
        {
            "rule_id": "consistency",
            "severity": "advisory",
            "title": "bin/jam/README.md:177",
            "body": "The table still lists the `OTEL_ENABLED` default as `true`.",
            "confidence": "high",
            "_pass": "conventions",
        },
        {
            "rule_id": "docs-sync",
            "severity": "advisory",
            "title": "Packages index lists deleted backend",
            "body": "`packages/README.md:41` still lists `database-lmdb`.",
            "confidence": "medium",
            "_pass": "completeness",
        },
    ])
    assert [m["rule_id"] for m in merged] == ["docs-sync", "docs-sync"]
    assert merged[0]["confidence"] == "high"
    assert len(merged) == 2

    # End-to-end demotion collapses cross-pass duplicate and updates triage header Advisory count accurately.
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head)

    def ask(stage, checkout, prompt, idx):
        if "Review pass: default" in prompt:
            return json.dumps({"verdict": "APPROVE", "body": "Code changes are clean."})
        if "Review pass: completeness" in prompt:
            return json.dumps({
                "verdict": "COMMENT",
                "body": "README default is stale.",
                "pr_findings": [{
                    "rule_id": "docs-sync",
                    "severity": "advisory",
                    "title": "Stale OTEL_ENABLED default in README.md",
                    "body": "`README.md:10` still documents `OTEL_ENABLED` default as `true`.",
                }],
            })
        if "Review pass: conventions" in prompt:
            return json.dumps({
                "verdict": "COMMENT",
                "body": "README default mismatch.",
                "findings": [{
                    "rule_id": "consistency",
                    "severity": "advisory",
                    "path": "README.md",
                    "line": 10,
                    "body": "Table still documents `OTEL_ENABLED` default as `true`.",
                }],
            })
        return json.dumps({"verdict": "COMMENT", "body": "Design pass clean."})

    harness, _ = _make_review_harness(ask)
    worker = Workflow(
        {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo]},
        harness,
        lambda *a, **k: None,
        github=github,
        git_factory=lambda *a: git,
    )
    worker.run(_make_queue_job(repo))

    payload = github.review.call_args.args[2]
    assert "**Blocking:** 0 · **Advisory:** 1 · **Inline comments:** 0" in payload["body"]
    assert "### 💡 Suggestions & review notes (1)" in payload["body"]
    assert "[docs-sync] Stale OTEL_ENABLED default in README.md" in payload["body"]
    assert "[consistency]" not in payload["body"]

    # Distinct files with high textual overlap across passes must NOT collapse.
    distinct_files = _merge_pr_findings([
        {
            "rule_id": "docs-sync",
            "severity": "advisory",
            "title": "Update README.md default option",
            "body": "`README.md:10` still documents the old default option value.",
            "_pass": "completeness",
        },
        {
            "rule_id": "alternatives",
            "severity": "advisory",
            "title": "Update docs/guide.md default option",
            "body": "`docs/guide.md:20` still documents the old default option value.",
            "_pass": "design",
        },
    ])
    assert len(distinct_files) == 2


def test_load_checkout_snippets_stops_reading_after_budget_exhausted(tmp_path, monkeypatch):
    from arondir import review

    checkout = tmp_path / "repo"
    checkout.mkdir()
    (checkout / "a.md").write_text("x" * 200 + "\n", encoding="utf-8")
    (checkout / "b.md").write_text("y" * 200 + "\n", encoding="utf-8")

    reads = []
    orig = review._read_safe_checkout_file

    def tracked_read(root, rel_path, **kwargs):
        reads.append(rel_path)
        return orig(root, rel_path, **kwargs)

    monkeypatch.setattr(review, "_read_safe_checkout_file", tracked_read)
    # Exact budget matches a.md's formatted line ("   1: " + 200 bytes = 206 bytes).
    snippets = review._load_checkout_snippets(
        checkout,
        [],
        [
            {"title": "Check a.md:1", "body": "See a.md:1"},
            {"title": "Check b.md:1", "body": "See b.md:1"},
        ],
        max_bytes=206,
    )
    assert [s["path"] for s in snippets] == ["a.md"]
    assert reads == ["a.md"]
