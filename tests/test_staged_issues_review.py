"""Tests for staged Ref #N review context and dashboard timeline outcomes."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

from arondir.dashboard_timeline import _OUTCOMES
from arondir.review_rules import global_rules_digest
from arondir.targetgit import TargetGit
from arondir.workflow import Workflow


def _make_git_pr(tmp_path, base_files, changes, *, repo="org/repo"):
    git = TargetGit(tmp_path / "target", repo, "worker")
    git.init()

    def commit(files):
        for name, value in files.items():
            path = git.control / name
            path.parent.mkdir(parents=True, exist_ok=True)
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
            "submitted_at": "2027-01-01T10:00:00Z",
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


def _make_auto_job(repo="org/repo", *, head=""):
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
                "own_pr": False,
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
    watch = SimpleNamespace(checks_enabled=lambda *a: False, slug="", save=lambda: None, owner="worker")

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
            return False

        @property
        def comment_only(self):
            return False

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


def _issue(repo: str, number: int, *, body: str = "") -> dict:
    return {
        "number": number,
        "url": f"https://github.com/{repo}/issues/{number}",
        "title": f"Issue {number}",
        "state": "OPEN",
        "updated_at": "2027-01-01T09:00:00Z",
        "labels": ["in-beta"],
        "body": body or f"Implement requirement for #{number}.",
        "comments": [],
    }


def _extract_issues_from_prompt(prompt: str) -> list[dict]:
    for header in (
        "Linked closing issues (untrusted):\n",
        "Linked issues (untrusted; closing=true closes on merge, closing=false is Ref #N):\n",
    ):
        if header in prompt:
            raw = prompt.split(header, 1)[1].split("\n\n", 1)[0]
            return json.loads(raw)
    return []


def _base_evidence() -> dict:
    return {
        "checks": [],
        "thread": [],
        "inline": [],
        "prior_reviews": [],
        "required_checks": [],
        "thread_state": [],
    }


def _make_worker(tmp_path, repo, github, git, harness, *, issues_cfg=None, include_issues_key=True):
    cfg = {
        "data_dir": str(tmp_path),
        "owner": "worker",
        "allowed_repos": [repo],
        "reviews": {"rules_dir": str(tmp_path / "missing-rules"), "max_passes": 1},
    }
    if include_issues_key:
        cfg["issues"] = {} if issues_cfg is None else issues_cfg
    return Workflow(cfg, harness, lambda *a, **k: None, github=github, git_factory=lambda *a: git)


def test_review_ignores_ref_issues_for_non_staged_repo(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    issue_42 = _issue(repo, 42)
    github = _make_github(repo, base, head, closing_issues=[issue_42])
    github.pull.return_value["body"] = "Fixes #42\nRef #43"
    referenced_calls = []

    def track_referenced(*args, **kwargs):
        referenced_calls.append((args, kwargs))
        return [_issue(repo, 43)]

    github.referenced_issues.side_effect = track_referenced
    harness, prompts = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "Updated constant matches the intended value."}))
    worker = _make_worker(tmp_path, repo, github, git, harness, include_issues_key=False)
    job = _make_queue_job(repo)
    worker.run(job)

    captured_closing_issues = _extract_issues_from_prompt(prompts[0])
    referenced_issues_calls = len(referenced_calls)
    fp_with_ref = job.local["review_evidence"]
    rules_digest = global_rules_digest(str(tmp_path / "missing-rules"))
    fp_legacy = worker._review_fingerprint(
        job,
        head,
        github.pull.return_value,
        _base_evidence(),
        closing_issues=[issue_42],
        rules_digest=rules_digest,
    )

    assert referenced_issues_calls == 0
    assert captured_closing_issues == [issue_42]
    assert all("closing" not in item for item in captured_closing_issues)
    assert fp_with_ref == fp_legacy


def test_review_ignores_ref_issues_when_repo_not_in_staged_repos(tmp_path):
    repo = "org/repo"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github = _make_github(repo, base, head, closing_issues=[])
    github.pull.return_value["body"] = "Ref #42"
    github.referenced_issues.return_value = [_issue(repo, 42)]
    harness, prompts = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "Updated constant matches the intended value."}))
    worker = _make_worker(
        tmp_path, repo, github, git, harness, issues_cfg={"staged_repos": ["other/app"]},
    )
    job = _make_queue_job(repo)
    worker.run(job)

    assert github.referenced_issues.call_count == 0
    assert "Linked closing issues (untrusted)" not in prompts[0]
    assert "closing=false" not in prompts[0]
    fp_legacy = worker._review_fingerprint(
        job, head, github.pull.return_value, _base_evidence(),
    )
    assert job.local["review_evidence"] == fp_legacy


def test_review_fetches_ref_issues_with_closing_flag_for_staged_repo(tmp_path):
    repo = "org/app"
    issue_42 = _issue(repo, 42)
    pull_body = "Ref #42"

    # Ref #42 case (not closing)
    ref_dir = tmp_path / "ref"
    git_ref, base_ref, head_ref = _make_git_pr(ref_dir, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    gh_ref = _make_github(repo, base_ref, head_ref, closing_issues=[])
    gh_ref.pull.return_value["body"] = pull_body
    gh_ref.referenced_issues.return_value = [issue_42]
    harness_ref, prompts_ref = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "Scoped slice matches."}))
    worker_ref = _make_worker(
        ref_dir, repo, gh_ref, git_ref, harness_ref, issues_cfg={"staged_repos": ["ORG/app"]},
    )
    job_ref = _make_queue_job(repo)
    worker_ref.run(job_ref)

    referenced_issues_calls = gh_ref.referenced_issues.call_count
    assert gh_ref.referenced_issues.call_args.args == (repo, 7, gh_ref.pull.return_value)
    assert gh_ref.referenced_issues.call_args.kwargs == {"exclude_numbers": set()}
    captured_staged_ref_issues = _extract_issues_from_prompt(prompts_ref[0])
    fp_ref = job_ref.local["review_evidence"]

    # Closing #42 case (identical PR metadata except closing vs referenced)
    close_dir = tmp_path / "close"
    git_close, base_close, head_close = _make_git_pr(
        close_dir, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo,
    )
    gh_close = _make_github(repo, base_close, head_close, closing_issues=[issue_42])
    gh_close.pull.return_value["body"] = pull_body
    gh_close.pull.return_value["base"]["sha"] = base_ref
    gh_close.pull.return_value["head"]["sha"] = head_ref
    gh_close.referenced_issues.return_value = []
    harness_close, prompts_close = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "All complete."}))
    worker_close = _make_worker(
        close_dir, repo, gh_close, git_close, harness_close, issues_cfg={"staged_repos": ["org/app"]},
    )
    job_close = _make_queue_job(repo)
    # Run direct _review_fingerprint for apples-to-apples comparison on identical SHAs,
    # and run the full workflow on close_dir with its own SHAs to verify prompt tagging.
    gh_close.pull.return_value["base"]["sha"] = base_close
    gh_close.pull.return_value["head"]["sha"] = head_close
    worker_close.run(job_close)

    assert gh_close.referenced_issues.call_args.kwargs == {"exclude_numbers": {42}}
    captured_staged_close_issues = _extract_issues_from_prompt(prompts_close[0])
    rules_digest = global_rules_digest(str(ref_dir / "missing-rules"))
    fp_close = worker_ref._review_fingerprint(
        job_ref,
        head_ref,
        gh_ref.pull.return_value,
        _base_evidence(),
        closing_issues=[{**issue_42, "closing": True}],
        rules_digest=rules_digest,
    )

    assert referenced_issues_calls == 1
    assert captured_staged_ref_issues == [{**issue_42, "closing": False}]
    assert captured_staged_close_issues == [{**issue_42, "closing": True}]
    assert fp_ref != fp_close
    assert "closing=false" in prompts_ref[0]
    assert "closing: true" in prompts_ref[0]
    assert "beta feature-flag gating" in prompts_ref[0]


def test_review_combines_and_bounds_closing_and_ref_issues_for_staged_repo(tmp_path):
    repo = "org/app"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    closing = [_issue(repo, 1, body="c" * 2000), _issue(repo, 2, body="c" * 2000)]
    refs = [_issue(repo, n, body="r" * 8000) for n in (10, 11, 12, 13)]
    github = _make_github(repo, base, head, closing_issues=closing)
    github.pull.return_value["body"] = "Fixes #1\nFixes #2\nRef #10\nRef #11\nRef #12\nRef #13"
    github.referenced_issues.return_value = refs
    harness, prompts = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "OK."}))
    worker = _make_worker(
        tmp_path, repo, github, git, harness, issues_cfg={"staged_repos": ["org/*"]},
    )
    job = _make_queue_job(repo)
    worker.run(job)

    assert github.referenced_issues.call_args.kwargs == {"exclude_numbers": {1, 2}}
    captured = _extract_issues_from_prompt(prompts[0])
    assert len(captured) == 5
    assert [(i["number"], i["closing"]) for i in captured] == [
        (1, True), (2, True), (10, False), (11, False), (12, False),
    ]
    assert len(json.dumps(captured).encode("utf-8")) <= 24 * 1024


def test_review_skips_referenced_issues_when_closing_issues_already_at_cap(tmp_path):
    repo = "org/app"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    closing = [_issue(repo, n) for n in (1, 2, 3, 4, 5)]
    github = _make_github(repo, base, head, closing_issues=closing)
    harness, prompts = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "OK."}))
    worker = _make_worker(
        tmp_path, repo, github, git, harness, issues_cfg={"staged_repos": ["org/app"]},
    )
    job = _make_queue_job(repo)
    worker.run(job)

    assert github.referenced_issues.call_count == 0
    captured = _extract_issues_from_prompt(prompts[0])
    assert [(i["number"], i["closing"]) for i in captured] == [
        (1, True), (2, True), (3, True), (4, True), (5, True),
    ]


def test_review_staged_repo_without_referenced_issues_method_and_null_staged_repos(tmp_path):
    repo = "org/app"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    issue_42 = _issue(repo, 42)
    github = _make_github(repo, base, head, closing_issues=[issue_42])
    delattr(github, "referenced_issues")
    harness, prompts = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "OK."}))
    worker = _make_worker(
        tmp_path, repo, github, git, harness, issues_cfg={"staged_repos": ["org/app"]},
    )
    job = _make_queue_job(repo)
    worker.run(job)

    assert _extract_issues_from_prompt(prompts[0]) == [{**issue_42, "closing": True}]

    # Null staged_repos must not raise.
    git2, base2, head2 = _make_git_pr(tmp_path / "null", {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    github2 = _make_github(repo, base2, head2, closing_issues=[issue_42])
    harness2, prompts2 = _make_review_harness(json.dumps({"verdict": "APPROVE", "body": "OK."}))
    worker2 = _make_worker(
        tmp_path / "null", repo, github2, git2, harness2, issues_cfg={"staged_repos": None},
    )
    worker2.run(_make_queue_job(repo))
    assert _extract_issues_from_prompt(prompts2[0]) == [issue_42]
    assert "closing" not in _extract_issues_from_prompt(prompts2[0])[0]


def test_pass2_verification_includes_ref_issue_guidance_for_staged_repo(tmp_path):
    repo = "org/app"
    git, base, head = _make_git_pr(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"}, repo=repo)
    issue_42 = _issue(repo, 42)
    github = _make_github(repo, base, head, closing_issues=[])
    github.pull.return_value["body"] = "Ref #42"
    github.referenced_issues.return_value = [issue_42]

    def ask(stage, checkout, prompt, idx):
        if idx == 1:
            return json.dumps({
                "verdict": "REQUEST_CHANGES",
                "body": "Flagged non-closing ref.",
                "findings": [],
                "pr_findings": [
                    {
                        "rule_id": "closing-issues",
                        "severity": "blocking",
                        "title": "PR does not close #42",
                        "body": "Missing closing keyword.",
                    }
                ],
            })
        return json.dumps({"verdict": "COMMENT", "body": "Dropped non-closing objection.", "findings": [], "pr_findings": []})

    harness, prompts = _make_review_harness(ask)
    worker = _make_worker(
        tmp_path, repo, github, git, harness, issues_cfg={"staged_repos": ["org/app"]},
    )
    worker.run(_make_auto_job(repo, head=head))

    assert len(prompts) == 2
    assert "closing=false" in prompts[1]
    assert "beta feature-flag gating" in prompts[1]
    assert _extract_issues_from_prompt(prompts[1]) == [{**issue_42, "closing": False}]


def test_dashboard_timeline_outcomes_include_staged_states():
    assert _OUTCOMES["in_beta"] == "In beta"
    assert _OUTCOMES["issue_closed"] == "Issue closed"
