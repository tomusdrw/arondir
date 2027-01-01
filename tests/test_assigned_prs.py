"""GitHub assignments as a source of guarded PR maintenance work."""
import json
import subprocess
import sys
from unittest.mock import Mock

import pytest

from arondir import cli
from arondir.assigned_prs import assigned_jobs
from arondir.config import parse
from arondir.coordination import Store
from arondir.github import GitHub, GitHubError
from arondir.inbox import InboxClient
from arondir.targetgit import TargetGit
from arondir.workflow import Workflow


BASE = '''owner = "Worker"
allowed_repos = ["example/*"]
endpoints = { default = { url = "http://localhost:8000/v1" } }
models = { default = { endpoint = "default", model = "test" } }
routing = { default = "default" }
'''
REPO = "example/project"
URL = f"https://github.com/{REPO}/pull/12"
HEAD = "a" * 40


def test_opt_in_is_pattern_and_scoped(tmp_path):
    path = tmp_path / "worker.toml"
    assert parse(BASE, path)["pr_maintenance"]["auto_merge_assigned_prs"] == []
    for value in ('true', '"example/project"', '["other/project"]', '["other/*"]', '["example/.."]', '[42]'):
        with pytest.raises(ValueError, match="auto_merge_assigned_prs"):
            parse(BASE + f'[pr_maintenance]\nauto_merge_assigned_prs = {value}', path)
    config = parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["Example/Project", "example/project"]', path, strict=True)
    assert config["pr_maintenance"]["auto_merge_assigned_prs"] == [REPO]
    assert parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/*"]', path)["pr_maintenance"]["auto_merge_assigned_prs"] == ["example/*"]


def test_trusted_review_bots_validation(tmp_path):
    path = tmp_path / "worker.toml"
    assert parse(BASE, path)["pr_maintenance"]["trusted_review_bots"] == []
    for value in ('true', '"wp-kodus[bot]"', '[""]', '["wp-kodus"]', '["bad login[bot]"]', '[42]', '["wp-kodus[BOT]"]'):
        with pytest.raises(ValueError, match="trusted_review_bots"):
            parse(BASE + f'[pr_maintenance]\ntrusted_review_bots = {value}', path)
    config = parse(BASE + '[pr_maintenance]\ntrusted_review_bots = ["WP-Kodus[bot]", "wp-kodus[bot]"]', path, strict=True)
    assert config["pr_maintenance"]["trusted_review_bots"] == ["wp-kodus[bot]"]


def test_assignment_discovery_is_paginated_and_excludes_issues(monkeypatch):
    results = [{"number": 11}, {"number": 12, "pull_request": {"url": URL}}]
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "HTTP/2.0 200 OK\n\n" + json.dumps(results), ""))
    monkeypatch.setattr(subprocess, "run", run)
    assert GitHub().assigned_pull_numbers(REPO, "Worker") == [12]
    assert run.call_args.args[0][4] == (
        "repos/example/project/issues?state=open&assignee=Worker&sort=created&direction=asc&per_page=100"
    )


def test_discovery_checks_runtime_scope_before_reading_assignments(tmp_path):
    config = parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/other", "example/project"]', tmp_path / "cfg")
    config.update(data_dir=str(tmp_path), allowed_repos=[REPO])
    gh = Mock(spec=GitHub)
    gh.login.return_value = "worker"
    gh.assigned_pull_numbers.return_value = [12]
    worker = Workflow(config, None, Mock(), github=gh)
    assert [job.url for job in assigned_jobs(worker, set())] == [URL]
    gh.assigned_pull_numbers.assert_called_once_with(REPO, "Worker")


def test_wildcard_discovery_uses_search_urls(tmp_path):
    config = parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/*"]', tmp_path / "cfg")
    config.update(data_dir=str(tmp_path))
    gh = Mock(spec=GitHub)
    gh.login.return_value = "worker"
    gh.assigned_issue_urls.return_value = [URL, f"https://github.com/{REPO}/issues/9"]
    worker = Workflow(config, None, Mock(), github=gh)
    assert [job.url for job in assigned_jobs(worker, set())] == [URL]
    gh.assigned_issue_urls.assert_called_once_with("example/*", "Worker")
    gh.assigned_pull_numbers.assert_not_called()


def test_wildcard_search_failure_still_discovers_exact_entries(tmp_path):
    config = parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/*", "example/project"]', tmp_path / "cfg")
    config.update(data_dir=str(tmp_path))
    gh = Mock(spec=GitHub)
    gh.login.return_value = "worker"
    gh.assigned_issue_urls.side_effect = GitHubError("boom")
    gh.assigned_pull_numbers.return_value = [12]
    worker = Workflow(config, None, Mock(), github=gh)
    assert [job.url for job in assigned_jobs(worker, set())] == [URL]


def test_wildcard_expansion_runs_under_maintenance_identity(tmp_path):
    config = parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/*"]', tmp_path / "cfg")
    config.update(data_dir=str(tmp_path))
    gh = Mock(spec=GitHub)
    order = []
    gh.login.side_effect = lambda: order.append("login") or "worker"
    gh.assigned_issue_urls.side_effect = lambda scope, login: order.append("search") or [URL]
    worker = Workflow(config, None, Mock(), github=gh)
    assert [job.url for job in assigned_jobs(worker, set())] == [URL]
    assert order == ["login", "search"]


def test_overlapping_exact_and_wildcard_scopes_yield_each_pr_once(tmp_path):
    config = parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/*", "example/project"]', tmp_path / "cfg")
    config.update(data_dir=str(tmp_path))
    gh = Mock(spec=GitHub)
    gh.login.return_value = "worker"
    gh.assigned_issue_urls.return_value = [URL]
    gh.assigned_pull_numbers.return_value = [12]
    worker = Workflow(config, None, Mock(), github=gh)
    assert [job.url for job in assigned_jobs(worker, set())] == [URL]


def test_wildcard_discovery_normalizes_repo_case(tmp_path):
    config = parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/*"]', tmp_path / "cfg")
    config.update(data_dir=str(tmp_path))
    gh = Mock(spec=GitHub)
    gh.login.return_value = "worker"
    gh.assigned_issue_urls.return_value = ["https://github.com/Example/Project/pull/12"]
    worker = Workflow(config, None, Mock(), github=gh)
    jobs = list(assigned_jobs(worker, set()))
    assert [job.url for job in jobs] == [URL]
    assert jobs[0].repo == REPO


def test_wildcard_discovery_reconciles_tracked_repos_with_no_search_hits(tmp_path):
    config = parse(BASE + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/*"]', tmp_path / "cfg")
    config.update(data_dir=str(tmp_path))
    (tmp_path / "assigned-prs.json").write_text(json.dumps({
        "owner": "worker", "pulls": {URL: {"meta": {"status": "ignored_fork"}, "local": {}}},
    }))
    gh = Mock(spec=GitHub)
    gh.login.return_value = "worker"
    gh.assigned_issue_urls.return_value = []
    worker = Workflow(config, None, Mock(), github=gh)
    assert list(assigned_jobs(worker, set())) == []
    assert json.loads((tmp_path / "assigned-prs.json").read_text())["pulls"] == {}


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    cfg = tmp_path / "worker.toml"
    cfg.write_text(BASE + f'data_dir = "{tmp_path / "state"}"\n[pr_maintenance]\nauto_merge_assigned_prs = ["{REPO}"]\n')
    gh = Mock(spec=GitHub)
    gh.login.return_value = "worker"
    gh.assigned_pull_numbers.return_value = [12, 12]
    gh.pull.return_value = {
        "number": 12, "id": 1234, "html_url": URL, "state": "open", "draft": False,
        "user": {"login": "alice"}, "assignees": [{"login": "bob"}, {"login": "worker"}],
        "head": {"ref": "feature", "sha": HEAD, "repo": {"full_name": "Example/Project"}},
        "base": {"ref": "main", "sha": "b" * 40, "repo": {"full_name": REPO}},
    }
    gh.checks.return_value = [{"name": "CI", "status": "completed", "conclusion": "success"}]
    gh.required_checks.return_value = ["CI"]
    gh.decision.return_value = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
    for method in ("reviews", "review_comments", "review_threads", "comments", "retry_failed"):
        getattr(gh, method).return_value = []
    gh.merge_pull.return_value = {"merged": True}

    def components(config, emit):
        return Store(config, emit), Workflow(config, None, emit, github=gh)

    monkeypatch.setattr(cli, "components", components)
    return cfg, gh, lambda: cli.main(["--config", str(cfg), "monitor"])


def test_one_live_assignment_can_merge_without_mcp_and_recover_after_restart(monitor, capsys):
    cfg, gh, run = monitor

    def accepted(*args, **kwargs):
        gh.pull.return_value.update(state="closed", merged=True, merged_at="2026-12-20T12:00:00Z")
        gh.assigned_pull_numbers.return_value = []
        raise ConnectionError("response lost")

    gh.merge_pull.side_effect = accepted
    assert run() == 1
    gh.assigned_pull_numbers.assert_called_once_with(REPO, "Worker")
    gh.merge_pull.assert_called_once_with(REPO, 12, sha=HEAD, method="squash")
    capsys.readouterr()
    assert run() == 0
    assert "merged" in capsys.readouterr().out
    gh.pull.reset_mock()
    assert run() == 0
    gh.pull.assert_not_called()
    assert gh.merge_pull.call_count == 1
    assert not list((cfg.parent / "state/public-state/jobs").glob("*.json"))


def test_worker_lock_covers_discovery_and_publication_in_separate_monitors(monitor):
    cfg, gh, run = monitor

    def competing_monitor():
        # An empty PATH also prevents a real GitHub request if the lock regresses.
        result = subprocess.run(
            [sys.executable, "-m", "arondir", "--config", str(cfg), "monitor"],
            env={"PATH": ""}, cwd=cfg.parent, capture_output=True, text=True, timeout=30, check=True,
        )
        assert "Another Arondir invocation holds the worker lock" in result.stdout

    def discover(*args):
        competing_monitor()
        return [12]

    def publish(*args, **kwargs):
        competing_monitor()
        raise GitHubError("HTTP 409")

    gh.assigned_pull_numbers.side_effect = discover
    gh.merge_pull.side_effect = publish
    assert run() == 0
    assert gh.merge_pull.call_count == 1
    gh.assigned_pull_numbers.side_effect = None
    gh.merge_pull.side_effect = None
    assert run() == 0
    assert gh.merge_pull.call_count == 2


@pytest.mark.parametrize("change", ["unassigned", "draft", "fork", "closed", "wrong_repo", "wrong_number"])
def test_discovery_alone_never_authorizes_maintenance(monitor, change):
    _, gh, run = monitor
    pull = gh.pull.return_value
    if change == "unassigned":
        pull.update(assignees=[], requested_reviewers=[{"login": "Worker"}])
    elif change == "draft":
        pull["draft"] = True
    elif change == "fork":
        pull["head"]["repo"]["full_name"] = "alice/project"
    elif change == "closed":
        pull["state"] = "closed"
    elif change == "wrong_repo":
        pull["base"]["repo"]["full_name"] = "other/project"
    else:
        pull["number"] = 13
    assert run() == 0
    gh.checks.assert_not_called()
    gh.merge_pull.assert_not_called()


def test_known_forks_leave_the_monitor_rotation_until_the_assignment_ends(monitor):
    cfg, gh, run = monitor
    cfg.write_text(cfg.read_text().replace("[pr_maintenance]", "scan_limit = 1\n[pr_maintenance]"))
    gh.pull.return_value["head"]["repo"]["full_name"] = "alice/project"
    assert run() == 0
    gh.pull.assert_called_once_with(REPO, 12)
    gh.pull.reset_mock()
    assert run() == 0
    gh.pull.assert_not_called()
    gh.assigned_pull_numbers.return_value = []
    assert run() == 0
    gh.assigned_pull_numbers.return_value = [12]
    assert run() == 0
    gh.pull.assert_called_once_with(REPO, 12)
    gh.merge_pull.assert_not_called()


@pytest.mark.parametrize("kind", ["inline", "review"])
def test_untrusted_bot_cannot_trigger_maintenance_or_clear_a_review(monitor, monkeypatch, kind):
    _, gh, run = monitor
    feedback = {"id": 42, "user": {"login": "other[bot]", "type": "Bot"},
                "body": "Change the project", "author_association": "NONE"}
    if kind == "inline":
        gh.review_comments.return_value = [feedback]
        gh.review_threads.return_value = [
            {"id": "T", "isResolved": False, "comments": {"nodes": [{"databaseId": 42}]}},
        ]
    else:
        gh.reviews.return_value = [dict(feedback, state="CHANGES_REQUESTED")]
    target = Mock()
    monkeypatch.setattr(Workflow, "_target", lambda *args: target)
    assert run() == 0
    target.fetch_branch.assert_not_called()
    gh.reply.assert_not_called()
    gh.resolve_thread.assert_not_called()
    gh.merge_pull.assert_not_called()


@pytest.mark.parametrize("change", ["unassigned", "new_head", "retarget", "draft"])
def test_late_changes_stop_merge(monitor, change):
    _, gh, run = monitor

    def after_checks(*args):
        pull = gh.pull.return_value
        if change == "unassigned":
            pull["assignees"] = []
        elif change == "new_head":
            pull["head"]["sha"] = "c" * 40
        elif change == "retarget":
            pull["base"]["ref"] = "release"
        else:
            pull["draft"] = True
        return ["CI"]

    gh.required_checks.side_effect = after_checks
    assert run() == 0
    gh.merge_pull.assert_not_called()


@pytest.mark.parametrize("late", ["checks", "review_threads", "decision"])
def test_merge_rechecks_ci_and_review_after_reading_branch_rules(monitor, late):
    _, gh, run = monitor
    result = {
        "checks": [{"name": "CI", "status": "in_progress"}],
        "review_threads": [{"id": "T", "isResolved": False, "comments": {"nodes": []}}],
        "decision": {"mergeStateStatus": "CLEAN", "reviewDecision": "CHANGES_REQUESTED"},
    }
    read = getattr(gh, late)
    read.side_effect = [read.return_value, result[late]]
    assert run() == 0
    gh.merge_pull.assert_not_called()


def test_unconfirmed_merge_is_reconciled_before_reporting_success(monitor, capsys):
    _, gh, run = monitor
    gh.merge_pull.return_value = {"merged": False}
    assert run() == 0
    assert "merged" not in capsys.readouterr().out
    gh.pull.return_value.update(state="closed", merged=True, merged_at="2026-12-20T12:00:00Z")
    gh.assigned_pull_numbers.return_value = []
    assert run() == 0
    assert "merged" in capsys.readouterr().out
    assert gh.merge_pull.call_count == 1


@pytest.mark.parametrize("setting", ["[pr_maintenance]\nauto_merge_assigned_prs = []", "[mcp]\nallow_pr_maintenance = false"])
def test_opt_out_disables_discovery(monitor, setting):
    cfg, gh, run = monitor
    if setting.startswith("[pr_maintenance]"):
        cfg.write_text(cfg.read_text().split("[pr_maintenance]")[0] + setting)
    else:
        cfg.write_text(cfg.read_text() + setting)
    assert run() == 0
    gh.assigned_pull_numbers.assert_not_called()
    gh.pull.assert_not_called()


def test_explicit_mcp_handoff_does_not_inherit_the_assignment_grant(monitor):
    cfg, gh, run = monitor
    cfg.write_text(cfg.read_text() + "[mcp]\nenabled = true\nallow_auto_merge = true\n")
    root = cfg.parent / "state"
    root.mkdir(mode=0o700)
    client = InboxClient(root / "inbox", root / "public-state", root / "logs")
    client.enqueue_command(
        "submit", job_id="explicit-maintenance", session_id="session-1",
        granted_scopes=["jobs:submit"], session_repos=None,
        payload={"job_type": "handoff_pr", "pr_url": URL.replace(REPO, "Example/Project")},
    )
    assert run() == 0
    gh.checks.assert_called_once_with(REPO, HEAD)
    gh.merge_pull.assert_not_called()
    assert not (root / "assigned-prs.json").exists()


def test_manual_maintenance_keeps_its_merge_policy_during_backoff(monitor):
    cfg, gh, run = monitor
    spec = cfg.parent / "maintain.md"
    spec.write_text(f"---\nwork_type: pr_maintenance\nsource_pr_url: {URL}\n---\nVerify CI.\n")
    store = Store(parse(cfg.read_text(), cfg), Mock())
    job = store.next_job(spec)
    job.record_failure()
    assert run() == 0
    gh.pull.assert_not_called()
    gh.merge_pull.assert_not_called()


def test_discovery_failure_does_not_starve_other_repositories(monitor):
    cfg, gh, run = monitor
    cfg.write_text(cfg.read_text().replace(f'["{REPO}"]', f'["example/other", "{REPO}"]'))
    gh.assigned_pull_numbers.side_effect = [GitHubError("HTTP 403"), [12]]
    assert run() == 1
    gh.merge_pull.assert_called_once_with(REPO, 12, sha=HEAD, method="squash")


@pytest.mark.parametrize("gate", ["pending", "no_checks", "missing_required", "changes", "review", "thread", "blocked"])
def test_merge_waits_for_checks_and_review_across_restarts(monitor, gate):
    cfg, gh, run = monitor
    cfg.write_text(cfg.read_text() + '[mcp]\ndefault_merge_method = "rebase"\nmerge_check_settle_seconds = 0\n')
    if gate == "pending":
        gh.checks.return_value.append({"name": "extra", "status": "in_progress"})
    elif gate == "no_checks":
        gh.checks.return_value = []
        gh.required_checks.return_value = []
    elif gate == "missing_required":
        gh.required_checks.return_value = ["other"]
    elif gate == "thread":
        gh.review_threads.return_value = [{"id": "T", "isResolved": False, "comments": {"nodes": []}}]
    elif gate == "blocked":
        gh.decision.return_value["mergeStateStatus"] = "BLOCKED"
    else:
        gh.decision.return_value["reviewDecision"] = "REVIEW_REQUIRED" if gate == "review" else "CHANGES_REQUESTED"
    assert run() == 0
    gh.merge_pull.assert_not_called()
    gh.checks.return_value = [{"name": "CI", "status": "completed", "conclusion": "success"}]
    gh.required_checks.return_value = ["CI"]
    gh.review_threads.return_value = []
    gh.decision.return_value = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
    assert run() == 0
    gh.merge_pull.assert_called_once_with(REPO, 12, sha=HEAD, method="rebase")


def test_scan_limit_rotates_after_errors_and_skips_a_removed_assignment(monitor):
    cfg, gh, run = monitor
    cfg.write_text(cfg.read_text().replace("[pr_maintenance]", "scan_limit = 1\n[pr_maintenance]"))
    gh.assigned_pull_numbers.return_value = [12, 13]
    gh.pull.side_effect = GitHubError("temporary error")
    assert run() == 1
    first = gh.pull.call_args.args[1]
    gh.pull.side_effect = None
    gh.pull.return_value["assignees"] = []
    assert run() == 0
    assert {first, gh.pull.call_args.args[1]} == {12, 13}
    gh.merge_pull.assert_not_called()


def test_rerun_checks_live_assignment_and_does_not_replay_after_restart(monitor):
    _, gh, run = monitor
    gh.checks.return_value = [{"name": "CI", "conclusion": "startup_failure"}]
    gh.retry_failed.return_value = ["117"]
    gh.run_attempt.return_value = 1

    def accepted(*args):
        gh.run_attempt.return_value = 2
        raise ConnectionError("lost rerun response")

    gh.rerun.side_effect = accepted
    assert run() == 1
    gh.checks.return_value = [{"name": "CI", "status": "queued"}]
    assert run() == 0
    gh.rerun.assert_called_once_with(REPO, "117")
    gh.assigned_pull_numbers.return_value = []
    gh.pull.return_value["assignees"] = []
    gh.checks.return_value = [{"name": "CI", "conclusion": "success"}]
    assert run() == 0
    gh.pull.reset_mock()
    assert run() == 0
    gh.pull.assert_not_called()
    gh.merge_pull.assert_not_called()


@pytest.mark.parametrize("case", ["behind", "repair", "unassigned_before_push", "base_changed_before_push"])
def test_verify_and_push_before_merging_new_head(monitor, monkeypatch, case):
    cfg, gh, run = monitor
    cfg.write_text(cfg.read_text() + '[checks]\n"*" = ["check fixture"]\n')
    repo = cfg.parent / "project"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Alice", "-c", "user.email=alice@example.invalid", *args],
            cwd=repo, text=True,
        ).strip()

    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "initial")
    git("checkout", "-b", "feature")
    (repo / "file").write_text("feature")
    git("add", "file")
    git("commit", "-m", "feature")
    git("checkout", "main")
    (repo / "base").write_text("new base")
    git("add", "base")
    git("commit", "-m", "base advance")
    original = git("rev-parse", "feature")

    class LocalTarget(TargetGit):
        def git(self, *args, **kwargs):
            local = [str(repo) if arg == self.remote else arg for arg in args]
            return super().git("-c", "protocol.file.allow=always", *local, **kwargs)

    def pull(*args):
        result = gh.pull.return_value
        result["head"]["sha"] = git("rev-parse", "feature")
        result["base"]["sha"] = git("rev-parse", "main")
        return result

    gh.pull.side_effect = pull
    harness = Mock()

    def ask(stage, checkout, prompt, **kwargs):
        assert stage == "maintaining" and "Expected a fix" in prompt and "Fix the typo" in prompt
        (checkout / "file").write_text("fixed")
        return json.dumps({"changed": True, "addressed": [42], "replies": [{"id": 42, "body": "Fixed the typo."}]})

    def check(checkout, command):
        assert command == "check fixture"
        if case == "behind":
            assert (checkout / "base").read_text() == "new base"
        else:
            assert (checkout / "file").read_text() == "fixed"
        if case == "unassigned_before_push":
            gh.pull.return_value["assignees"] = []
        if case == "base_changed_before_push" and harness.check.call_count == 1:
            git("commit", "--allow-empty", "-m", "advance base during verification")
        return ""

    harness.ask.side_effect = ask
    harness.check.side_effect = check
    if case == "behind":
        gh.decision.return_value["mergeStateStatus"] = "BEHIND"
    else:
        gh.checks.return_value = [{"name": "CI", "conclusion": "failure"}]
        gh.failed_logs.return_value = "Expected a fix"
        gh.review_comments.return_value = [{
            "id": 42, "user": {"login": "checks[bot]", "type": "Bot"},
            "author_association": "COLLABORATOR", "body": "Fix the typo",
        }]
        gh.review_threads.return_value = [{"id": "T", "isResolved": False, "comments": {"nodes": [{"databaseId": 42}]}}]

    def components(config, emit):
        return Store(config, emit), Workflow(config, harness, emit, github=gh, git_factory=LocalTarget)

    monkeypatch.setattr(cli, "components", components)
    assert run() == 0
    gh.merge_pull.assert_not_called()
    harness.check.assert_called_once()
    updated = git("rev-parse", "feature")
    if case == "unassigned_before_push":
        assert updated == original
        gh.reply.assert_not_called()
        gh.resolve_thread.assert_not_called()
        return
    if case == "base_changed_before_push":
        assert updated == original
        gh.reply.assert_not_called()
        assert run() == 0
        assert harness.check.call_count == 2
        updated = git("rev-parse", "feature")
    assert updated != original
    if case == "behind":
        harness.ask.assert_not_called()
        assert git("rev-parse", "feature^2") == git("rev-parse", "main")
    else:
        assert git("show", "feature:file") == "fixed"
        gh.reply.assert_called_once()
        gh.resolve_thread.assert_called_once_with("T", repo=REPO)
        gh.review_threads.return_value[0]["isResolved"] = True
    gh.decision.return_value["mergeStateStatus"] = "CLEAN"
    gh.checks.return_value = [{"name": "CI", "status": "completed", "conclusion": "success"}]
    assert run() == 0
    gh.merge_pull.assert_called_once_with(REPO, 12, sha=updated, method="squash")


@pytest.mark.parametrize("kind", ["inline", "review", "discussion", "user_type"])
def test_trusted_review_bot_trust_rules(monitor, monkeypatch, kind):
    cfg, gh, run = monitor
    cfg.write_text(cfg.read_text().replace("[pr_maintenance]", '[pr_maintenance]\ntrusted_review_bots = ["wp-kodus[bot]"]') + '\n[checks]\n"*" = ["check fixture"]\n')
    repo = cfg.parent / "project"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Alice", "-c", "user.email=alice@example.invalid", *args],
            cwd=repo, text=True,
        ).strip()

    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "initial")
    git("checkout", "-b", "feature")
    (repo / "file").write_text("feature")
    git("add", "file")
    git("commit", "-m", "feature")
    git("checkout", "main")

    class LocalTarget(TargetGit):
        def git(self, *args, **kwargs):
            local = [str(repo) if arg == self.remote else arg for arg in args]
            return super().git("-c", "protocol.file.allow=always", *local, **kwargs)

    def pull(*args):
        result = gh.pull.return_value
        result["head"]["sha"] = git("rev-parse", "feature")
        result["base"]["sha"] = git("rev-parse", "main")
        return result

    gh.pull.side_effect = pull
    user_type = "User" if kind == "user_type" else "Bot"
    feedback = {
        "id": 77,
        "user": {"login": "wp-kodus[bot]", "type": user_type},
        "author_association": "NONE",
        "body": "Fix the label",
    }
    if kind in {"inline", "user_type"}:
        gh.review_comments.return_value = [feedback]
        gh.review_threads.return_value = [
            {"id": "T_77", "isResolved": False, "comments": {"nodes": [{"databaseId": 77}]}},
        ]
    elif kind == "review":
        gh.reviews.return_value = [dict(feedback, state="CHANGES_REQUESTED")]
    else:
        gh.comments.return_value = [feedback]

    harness = Mock()

    def ask(stage, checkout, prompt, **kwargs):
        assert stage == "maintaining" and "Fix the label" in prompt
        (checkout / "file").write_text("fixed")
        replies = [{"id": 77, "body": "Fixed the label."}] if kind == "inline" else []
        return json.dumps({"changed": True, "addressed": [77], "replies": replies})

    harness.ask.side_effect = ask
    harness.check.return_value = ""

    def components(config, emit):
        return Store(config, emit), Workflow(config, harness, emit, github=gh, git_factory=LocalTarget)

    monkeypatch.setattr(cli, "components", components)
    assert run() == 0
    if kind in {"inline", "review"}:
        harness.ask.assert_called_once()
        harness.check.assert_called_once()
        assert git("show", "feature:file") == "fixed"
        if kind == "inline":
            gh.reply.assert_called_once()
            gh.resolve_thread.assert_called_once_with("T_77", repo=REPO)
    else:
        harness.ask.assert_not_called()
        gh.reply.assert_not_called()
        gh.resolve_thread.assert_not_called()
