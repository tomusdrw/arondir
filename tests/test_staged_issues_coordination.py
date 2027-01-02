from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from arondir import cli
from arondir.coordination import Job, Store
from arondir.github_auth import GitHubError
from arondir.telemetry import Trace


def _init_specs_repo(tmp_path: Path) -> str:
    remote = tmp_path / "specs.git"
    work = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True)
    subprocess.run(["git", "clone", str(remote), str(work)], check=True)
    (work / "README.md").write_text("specs\n")
    subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-m", "init"],
        check=True,
    )
    subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/main"], check=True)
    return str(remote)


def _push_specs_file(remote: str, tmp_path: Path, rel_path: str, content: str, name: str = "other") -> None:
    work = tmp_path / name
    if not work.exists():
        subprocess.run(["git", "clone", "-b", "main", remote, str(work)], check=True)
    else:
        subprocess.run(["git", "-C", str(work), "pull", "--ff-only", "origin", "main"], check=True)
    target = work / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", rel_path], check=True)
    subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=o", "-c", "user.email=o@e", "commit", "-m", f"add {rel_path}"],
        check=True,
    )
    subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/main"], check=True)


def _git_show(remote: str, rel_path: str) -> str:
    return subprocess.check_output(["git", "-C", remote, "show", f"main:{rel_path}"], text=True)


class FakeGitHub:
    def __init__(self, issues, *, assigned_urls=None, fail_scopes=None, fail_issues=None):
        self._issues = issues
        self._assigned_urls = assigned_urls or {}
        self._fail_scopes = fail_scopes or {}
        self._fail_issues = fail_issues or {}
        self.issue_calls = []

    def assigned(self, repo, login):
        if repo in self._fail_scopes:
            raise self._fail_scopes[repo]
        return [i for i in self._issues if i["repo"] == repo]

    def assigned_issue_urls(self, scope, login):
        if scope in self._fail_scopes:
            raise self._fail_scopes[scope]
        return list(self._assigned_urls.get(scope, []))

    def issue(self, repo, number):
        self.issue_calls.append((repo, number))
        if (repo, number) in self._fail_issues:
            raise self._fail_issues[(repo, number)]
        return next(i for i in self._issues if i["repo"] == repo and i["number"] == number)


def test_sync_issue_intake_creates_staged_spec_and_skips_known(tmp_path: Path):
    specs_url = _init_specs_repo(tmp_path)
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "specs_url": specs_url,
        "specs_branch": "main",
        "data_dir": str(tmp_path / "state"),
        "scan_limit": 20,
        "issues": {
            "auto_intake_repos": ["org/app"],
            "staged_repos": ["org/app"],
            "auto_merge_repos": ["org/app"],
        },
    }
    store = Store(cfg, lambda *a, **kw: None)
    gh = FakeGitHub([{
        "repo": "org/app",
        "number": 42,
        "state": "open",
        "title": "Add search\nwith newline",
        "html_url": "https://github.com/org/app/issues/42",
        "assignees": [{"login": "mikemagix"}],
    }])
    created = store.sync_issue_intake(gh)
    assert created == ["org--app/requirements/issue-42.md"]
    # Second sync is a no-op because known_issue_urls includes it.
    assert store.sync_issue_intake(gh) == []

    text = _git_show(specs_url, "org--app/requirements/issue-42.md")
    assert "Implement GitHub issue #42: Add search with newline." in text
    assert "\nwith newline" not in text

    job = store.next_job()
    assert job is not None
    assert job.meta["delivery_mode"] == "staged"
    assert job.meta["delivery_stage"] == "beta"
    assert job.meta["stage_round"] == 1
    assert job.meta["auto_merge"] is True


def test_in_beta_spec_is_monitorable_and_not_terminal(tmp_path: Path):
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "specs_url": "",
        "data_dir": str(tmp_path / "state"),
    }
    store = Store(cfg, lambda *a, **kw: None)
    meta = store._meta({
        "work_type": "implementation",
        "target_repo": "org/app",
        "source_issue_url": "https://github.com/org/app/issues/42",
        "status": "in_progress",
        "claimed_by": "mikemagix",
        "implementation_status": "in_beta",
        "delivery_mode": "staged",
        "delivery_stage": "beta",
        "stage_round": 1,
        "beta_comment_id": 1001,
        "last_seen_comment_id": 1001,
        "merged_prs": [{
            "round": 1,
            "url": "https://github.com/org/app/pull/12",
            "number": 12,
            "head_sha": "a" * 40,
            "merge_commit_sha": "b" * 40,
            "merged_at": "2027-01-01T00:00:00Z",
            "title": "Add search behind beta",
        }],
    })
    job = Job(store, "k" * 64, meta, "Implement #42")
    assert not Store._is_terminal(job)
    assert Store._monitorable(job)
    assert not store._runnable(job)

    # Non-staged in_beta is not monitorable.
    standard_meta = {**meta, "delivery_mode": "standard"}
    standard_meta.pop("delivery_stage")
    standard_job = Job(store, "m" * 64, store._meta(standard_meta), "Implement #42")
    assert not Store._monitorable(standard_job)


def test_invalid_staged_frontmatter_rejected(tmp_path: Path):
    cfg = {"owner": "mikemagix", "allowed_repos": ["org/app"], "specs_url": "", "data_dir": str(tmp_path / "state")}
    store = Store(cfg, lambda *a, **kw: None)
    with pytest.raises(ValueError, match="delivery_mode"):
        store._meta({"target_repo": "org/app", "delivery_mode": "unknown"})
    with pytest.raises(ValueError, match="stage_round"):
        store._meta({"target_repo": "org/app", "delivery_mode": "staged", "stage_round": 0})
    with pytest.raises(ValueError, match="delivery_stage"):
        store._meta({"target_repo": "org/app", "delivery_stage": "beta"})
    with pytest.raises(ValueError, match="delivery_stage"):
        store._meta({"target_repo": "org/app", "delivery_mode": "staged", "delivery_stage": "alpha"})
    with pytest.raises(ValueError, match="beta_comment_id"):
        store._meta({"target_repo": "org/app", "beta_comment_id": 0})
    with pytest.raises(ValueError, match="last_seen_comment_id"):
        store._meta({"target_repo": "org/app", "last_seen_comment_id": True})
    with pytest.raises(ValueError, match="auto_merge"):
        store._meta({"target_repo": "org/app", "auto_merge": "true"})

    valid_pr = {
        "round": 1,
        "url": "https://github.com/org/app/pull/12",
        "number": 12,
        "head_sha": "a" * 40,
        "merged_at": "2027-01-01T00:00:00Z",
        "title": "Beta PR",
    }
    # Omitting merge_commit_sha is valid.
    assert store._meta({"target_repo": "org/app", "merged_prs": [valid_pr]})["merged_prs"] == [valid_pr]

    bad_prs = [
        {**valid_pr, "round": 0},
        {**valid_pr, "url": "https://github.com/other/repo/pull/12"},
        {**valid_pr, "number": 13},
        {**valid_pr, "head_sha": "not-a-sha"},
        {**valid_pr, "merge_commit_sha": "short"},
        {**valid_pr, "merged_at": ""},
        {**valid_pr, "title": 123},
    ]
    for bad in bad_prs:
        with pytest.raises(ValueError):
            store._meta({"target_repo": "org/app", "merged_prs": [bad]})


def test_sync_issue_intake_wildcard_filters_prs_allowed_repos_and_defers_errors(tmp_path: Path):
    specs_url = _init_specs_repo(tmp_path)
    events = []
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/allowed", "good/app", "broken/app"],
        "specs_url": specs_url,
        "specs_branch": "main",
        "data_dir": str(tmp_path / "state"),
        "scan_limit": 10,
        "issues": {
            "auto_intake_repos": ["org/*", "broken/app", "good/app"],
            "staged_repos": [],
            "auto_merge_repos": [],
        },
    }
    store = Store(cfg, lambda event, **fields: events.append((event, fields)))
    issues = [
        {
            "repo": "org/allowed",
            "number": 1,
            "state": "open",
            "title": "Allowed issue",
            "assignees": [{"login": "mikemagix"}],
        },
        {
            "repo": "org/allowed",
            "number": 2,
            "state": "closed",
            "title": "Closed issue",
            "assignees": [{"login": "mikemagix"}],
        },
        {
            "repo": "org/allowed",
            "number": 3,
            "state": "open",
            "title": "Unassigned issue",
            "assignees": [{"login": "someone-else"}],
        },
        {
            "repo": "org/allowed",
            "number": 4,
            "state": "open",
            "title": "Actually a PR",
            "pull_request": {},
            "assignees": [{"login": "mikemagix"}],
        },
        {
            "repo": "good/app",
            "number": 7,
            "state": "open",
            "title": "Good repo PR",
            "pull_request": {},
            "assignees": [{"login": "mikemagix"}],
        },
        {
            "repo": "good/app",
            "number": 8,
            "state": "open",
            "title": "Good repo issue",
            "assignees": [{"login": "mikemagix"}],
        },
        {
            "repo": "good/app",
            "number": 9,
            "state": "open",
            "title": "Transient issue error",
            "assignees": [{"login": "mikemagix"}],
        },
        {
            "repo": "good/app",
            "number": 10,
            "state": "open",
            "title": "Already completed elsewhere",
            "assignees": [{"login": "mikemagix"}],
        },
    ]
    terminal_spec = (
        "---\nwork_type: implementation\ntarget_repo: good/app\n"
        "source_issue_url: https://github.com/good/app/issues/10\nstatus: completed\n---\nDone.\n"
    )
    _push_specs_file(specs_url, tmp_path, "good--app/requirements/issue-10.md", terminal_spec, name="term")
    gh = FakeGitHub(
        issues,
        assigned_urls={
            "org/*": [
                "https://github.com/org/allowed/issues/1",
                "https://github.com/org/allowed/pull/55",
                "https://github.com/org/forbidden/issues/6",
                "https://github.com/org/allowed/issues/2",
                "https://github.com/org/allowed/issues/99",
            ],
        },
        fail_scopes={"broken/app": GitHubError("HTTP 503")},
        fail_issues={("org/allowed", 99): GitHubError("HTTP 502")},
    )
    created = store.sync_issue_intake(gh)
    assert created == [
        "org--allowed/requirements/issue-1.md",
        "good--app/requirements/issue-8.md",
        "good--app/requirements/issue-9.md",
    ]
    assert ("org/forbidden", 6) not in gh.issue_calls
    assert ("org/allowed", 55) not in gh.issue_calls
    assert ("good/app", 7) not in gh.issue_calls
    # Exact-repo issues use batched assigned() dicts with zero redundant github.issue() calls.
    assert ("good/app", 8) not in gh.issue_calls
    assert ("good/app", 9) not in gh.issue_calls

    deferred = [fields for event, fields in events if event == "intake_deferred"]
    assert any(d.get("scope") == "broken/app" for d in deferred)
    assert any(d.get("issue") == "https://github.com/org/allowed/issues/99" for d in deferred)

    # Non-staged and non-auto-merge specs omit staged/auto_merge keys.
    parsed = yaml.safe_load(_git_show(specs_url, "org--allowed/requirements/issue-1.md").split("---")[1])
    assert "delivery_mode" not in parsed
    assert "delivery_stage" not in parsed
    assert "stage_round" not in parsed
    assert "auto_merge" not in parsed

    # Re-syncing does not re-intake already created or terminal specs.
    assert store.sync_issue_intake(gh) == []


def test_sync_issue_intake_retries_push_conflict_and_skips_duplicate(tmp_path: Path, monkeypatch):
    specs_url = _init_specs_repo(tmp_path)
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "specs_url": specs_url,
        "specs_branch": "main",
        "data_dir": str(tmp_path / "state"),
        "scan_limit": 20,
        "issues": {
            "auto_intake_repos": ["org/app"],
            "staged_repos": ["org/app"],
            "auto_merge_repos": [],
        },
    }
    store = Store(cfg, lambda *a, **kw: None)
    gh = FakeGitHub([
        {
            "repo": "org/app",
            "number": 42,
            "state": "open",
            "title": "Race issue 42",
            "assignees": [{"login": "mikemagix"}],
        },
        {
            "repo": "org/app",
            "number": 43,
            "state": "open",
            "title": "Race issue 43",
            "assignees": [{"login": "mikemagix"}],
        },
    ])

    from arondir.coordination import _Git

    real_write = _Git.write
    injected = []

    def conflicting_write(self, path, content, *, message="Update assignment state", create=False):
        if path.endswith("issue-42.md") and "42" not in injected:
            injected.append("42")
            _push_specs_file(
                specs_url,
                tmp_path,
                "org--app/requirements/existing-42.md",
                "---\nwork_type: implementation\ntarget_repo: org/app\n"
                "source_issue_url: https://github.com/org/app/issues/42\n"
                "status: ready_for_implementation\n---\nExternal intake.\n",
                name="racer1",
            )
        if path.endswith("issue-43.md") and "43" not in injected:
            injected.append("43")
            _push_specs_file(specs_url, tmp_path, "OTHER.md", "concurrent change\n", name="racer2")
        return real_write(self, path, content, message=message, create=create)

    monkeypatch.setattr(_Git, "write", conflicting_write)
    created = store.sync_issue_intake(gh)
    assert created == ["org--app/requirements/issue-43.md"]
    assert "org--app/requirements/issue-42.md" not in subprocess.check_output(
        ["git", "-C", specs_url, "ls-tree", "-r", "--name-only", "main"], text=True
    )


def test_update_removes_none_fields_from_meta_and_frontmatter(tmp_path: Path):
    specs_url = _init_specs_repo(tmp_path)
    spec_path = "org--app/requirements/issue-42.md"
    _push_specs_file(
        specs_url,
        tmp_path,
        spec_path,
        "---\nwork_type: implementation\ntarget_repo: org/app\n"
        "source_issue_url: https://github.com/org/app/issues/42\n"
        "status: in_progress\nclaimed_by: mikemagix\n"
        "implementation_status: pr_open\n"
        "implementation_pr: https://github.com/org/app/pull/12\n"
        "delivery_mode: staged\ndelivery_stage: beta\nstage_round: 1\n"
        "blocker: Temporary note\n---\nImplement #42.\n",
        name="seed-update",
    )
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "specs_url": specs_url,
        "specs_branch": "main",
        "data_dir": str(tmp_path / "state"),
    }
    store = Store(cfg, lambda *a, **kw: None)
    job = next(iter(store.monitor_jobs()))
    assert job.meta["implementation_pr"] == "https://github.com/org/app/pull/12"
    job.update(
        implementation_status="in_beta",
        implementation_pr=None,
        blocker=None,
        beta_comment_id=1001,
        last_seen_comment_id=1001,
        merged_prs=[{
            "round": 1,
            "url": "https://github.com/org/app/pull/12",
            "number": 12,
            "head_sha": "a" * 40,
            "merge_commit_sha": "b" * 40,
            "merged_at": "2027-01-01T00:00:00Z",
            "title": "Add search behind beta",
        }],
    )
    assert "implementation_pr" not in job.meta
    assert "blocker" not in job.meta
    assert job.meta["implementation_status"] == "in_beta"
    raw = _git_show(specs_url, spec_path)
    assert "implementation_pr" not in raw
    assert "blocker" not in raw
    assert "implementation_status: in_beta" in raw


def test_cli_run_syncs_intake_and_missing_intake_skips_auto_intake_repos(tmp_path: Path, monkeypatch, capsys):
    from contextlib import contextmanager

    calls = []

    class FakeStore:
        known_issue_urls = set()

        def sync_issue_intake(self, github):
            calls.append(("sync", github))
            return []

        def next_job(self, file, eligible, **options):
            calls.append(("next_job", options))
            return None

    class FakeWorker:
        github = object()

        @contextmanager
        def github_task(self, task):
            calls.append(("github_task_enter", task))
            try:
                yield
            finally:
                calls.append(("github_task_exit", task))

        def eligible(self, job):
            return True

    real_missing_intake = cli.missing_intake
    monkeypatch.setattr(cli, "components", lambda config, emit: (FakeStore(), FakeWorker()))
    monkeypatch.setattr(cli, "missing_intake", lambda *a, **kw: calls.append(("missing_intake",)))
    base_cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/*"],
        "specs_url": "/tmp/specs.git",
        "data_dir": str(tmp_path / "state"),
        "issues": {"auto_intake_repos": ["org/app"]},
    }
    trace = Trace(tmp_path, "run")
    alerts = SimpleNamespace(issue=lambda *a, **kw: None, finish_scan=lambda *a: None, clear=lambda *a: None)
    events = SimpleNamespace(unavailable=False)

    args = SimpleNamespace(command="run", file=None, inbox_only=False)
    assert cli.supervise(args, base_cfg, trace, alerts, events) is True
    assert [c[0] for c in calls] == [
        "github_task_enter", "sync", "github_task_exit", "next_job", "missing_intake",
    ]
    assert calls[0] == ("github_task_enter", "implementation")
    assert calls[1] == ("sync", FakeWorker.github)

    # Skipped for --inbox-only and --file.
    calls.clear()
    cli.supervise(SimpleNamespace(command="run", file=None, inbox_only=True), base_cfg, trace, alerts, events)
    assert "sync" not in [c[0] for c in calls]
    calls.clear()
    cli.supervise(SimpleNamespace(command="run", file=tmp_path / "x.md", inbox_only=False), base_cfg, trace, alerts, events)
    assert "sync" not in [c[0] for c in calls]

    # missing_intake skips issues matching auto_intake_repos while reporting others.
    search_calls = []

    def fake_search(argv, **kwargs):
        search_calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, (
            '[{"url": "https://github.com/org/app/issues/1"},'
            ' {"url": "https://github.com/org/other/issues/2"}]'
        ), "")

    monkeypatch.setattr(subprocess, "run", fake_search)
    capsys.readouterr()
    real_missing_intake(base_cfg, SimpleNamespace(known_issue_urls=set()), trace)
    out = capsys.readouterr().out
    assert "org/other/issues/2" in out
    assert "org/app/issues/1" not in out

    # Exact allowed_repos matching auto_intake_repos skips GitHub search altogether.
    search_calls.clear()
    exact_cfg = {**base_cfg, "allowed_repos": ["org/app"]}
    real_missing_intake(exact_cfg, SimpleNamespace(known_issue_urls=set()), trace)
    assert search_calls == []
    assert capsys.readouterr().out == ""


def test_sync_issue_intake_respects_scan_limit_after_filtering_known(tmp_path: Path):
    specs_url = _init_specs_repo(tmp_path)
    existing = (
        "---\nwork_type: implementation\ntarget_repo: org/app\n"
        "source_issue_url: https://github.com/org/app/issues/1\nstatus: completed\n---\nDone.\n"
    )
    _push_specs_file(specs_url, tmp_path, "org--app/requirements/issue-1.md", existing, name="known")
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "specs_url": specs_url,
        "specs_branch": "main",
        "data_dir": str(tmp_path / "state"),
        "scan_limit": 1,
        "issues": {
            "auto_intake_repos": ["org/app"],
            "staged_repos": [],
            "auto_merge_repos": [],
        },
    }
    store = Store(cfg, lambda *a, **kw: None)
    gh = FakeGitHub([
        {"repo": "org/app", "number": 1, "state": "open", "title": "Already known", "assignees": [{"login": "mikemagix"}]},
        {"repo": "org/app", "number": 2, "state": "open", "title": "First new", "assignees": [{"login": "mikemagix"}]},
        {"repo": "org/app", "number": 3, "state": "open", "title": "Second new", "assignees": [{"login": "mikemagix"}]},
    ])
    assert store.sync_issue_intake(gh) == ["org--app/requirements/issue-2.md"]
    assert gh.issue_calls == []
    assert store.sync_issue_intake(gh) == ["org--app/requirements/issue-3.md"]
    assert gh.issue_calls == []


def test_sync_issue_intake_uses_repo_backoff_for_missing_and_renamed_repos(tmp_path: Path):
    specs_url = _init_specs_repo(tmp_path)
    state_dir = tmp_path / "state"
    events: list[tuple[str, dict]] = []
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/gone", "org/live"],
        "specs_url": specs_url,
        "specs_branch": "main",
        "data_dir": str(state_dir),
        "scan_limit": 20,
        "issues": {
            "auto_intake_repos": ["org/gone", "org/live"],
            "staged_repos": [],
            "auto_merge_repos": [],
        },
    }
    store = Store(cfg, lambda event, **fields: events.append((event, fields)))

    class ProbingGitHub(FakeGitHub):
        def __init__(self):
            super().__init__([
                {"repo": "org/live", "number": 7, "state": "open", "title": "Live task", "assignees": [{"login": "mikemagix"}]},
            ])
            self.assigned_calls: list[str] = []

        def assigned(self, repo, login):
            self.assigned_calls.append(repo)
            if repo == "org/gone":
                raise GitHubError("HTTP 404")
            return super().assigned(repo, login)

        def probe_repository(self, repo):
            return ("renamed", "org/renamed-app") if repo == "org/gone" else ("ok", None)

    gh = ProbingGitHub()
    # First sync: org/gone enters persistent backoff while org/live still intakes cleanly.
    assert store.sync_issue_intake(gh, now=1000.0) == ["org--live/requirements/issue-7.md"]
    assert any(
        ev == "repo_unavailable"
        and fields.get("scanner") == "issue_intake"
        and fields.get("assignment") == "org/gone"
        and fields.get("renamed_to") == "org/renamed-app"
        for ev, fields in events
    )

    # Second sync within backoff window: org/gone is skipped without hitting GitHub.
    gh.assigned_calls.clear()
    events.clear()
    assert store.sync_issue_intake(gh, now=1060.0) == []
    assert gh.assigned_calls == ["org/live"]
    assert any(
        ev == "repo_backoff_skipped"
        and fields.get("scanner") == "issue_intake"
        and fields.get("assignment") == "org/gone"
        for ev, fields in events
    )

    # Removing org/gone from auto_intake_repos prunes its persisted backoff entry.
    cfg["issues"]["auto_intake_repos"] = ["org/live"]
    store.sync_issue_intake(gh, now=1100.0)
    backoff_path = state_dir / "repo-backoff.json"
    assert not backoff_path.exists() or "issue_intake" not in backoff_path.read_text(encoding="utf-8")
