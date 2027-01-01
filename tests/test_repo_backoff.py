"""Tests for per-repository error isolation, rename/404 detection, and persistent backoff."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arondir import cli, review_watch
from arondir.assigned_prs import assigned_jobs
from arondir.config import parse
from arondir.github import GitHub, GitHubError
from arondir.github_auth import MissingInstallationError
from arondir.repo_backoff import (
    BACKOFF_STEPS,
    FILENAME,
    RepoBackoff,
    alert_source,
    classify_repository_error,
    prune_scanner_backoff,
    should_probe_repository,
    unavailable_reason,
)
from arondir.telemetry import Alerts, Trace
from arondir.workflow import Workflow

BASE_TOML = '''owner = "Worker"
allowed_repos = ["acme/old", "acme/good"]
endpoints = { default = { url = "http://localhost:8000/v1" } }
models = { default = { endpoint = "default", model = "test" } }
routing = { default = "default" }
'''


def test_repo_backoff_progression_clock_guard_reset_and_persistence(tmp_path):
    store = RepoBackoff(tmp_path, "intake", context_key="ctx-1")
    store.save()
    assert not (tmp_path / FILENAME).exists()

    expected = [1800, 3600, 21600, 86400, 86400]
    now = 10_000.0
    for attempt, delay in enumerate(expected, start=1):
        entry = store.record_unavailable("Acme/Old", "renamed", "acme/new", now=now)
        assert entry["attempts"] == attempt
        assert entry["backoff_seconds"] == delay
        assert store.is_deferred("acme/old", now + delay - 1) is not None
        assert store.is_deferred("acme/old", now + delay) is None
        # A backwards clock jump beyond the max step must not freeze the repo.
        assert store.is_deferred("acme/old", now - BACKOFF_STEPS[-1]) is None
        now += delay
    store.save()
    assert (tmp_path / FILENAME).is_file()

    # Changing (kind, target) resets attempts back to step 0.
    reloaded = RepoBackoff(tmp_path, "intake", context_key="ctx-1")
    assert reloaded.record_unavailable("acme/old", "not_found", now=now)["backoff_seconds"] == BACKOFF_STEPS[0]
    assert reloaded.record_unavailable("acme/old", "renamed", "acme/newer", now=now)["attempts"] == 1
    reloaded.save()

    # Separate scanners share the file without clobbering each other.
    reviews = RepoBackoff(tmp_path, "reviews", context_key="ctx-r")
    reviews.record_unavailable("acme/missing", "not_found", now=now)
    reviews.save()

    assert RepoBackoff(tmp_path, "intake", context_key="ctx-1").is_deferred("acme/old", now + 10) is not None
    assert RepoBackoff(tmp_path, "reviews", context_key="ctx-r").is_deferred("acme/missing", now + 10) is not None

    # Pruning keeps only exact active repos (ignoring wildcards).
    intake = RepoBackoff(tmp_path, "intake", context_key="ctx-1")
    assert intake.prune(["acme/*", "acme/other"]) == ["acme/old"]
    intake.save()
    assert RepoBackoff(tmp_path, "reviews", context_key="ctx-r").is_deferred("acme/missing", now + 10) is not None

    # Context change resets entries and returns them from prune for alert clearing.
    reset = RepoBackoff(tmp_path, "reviews", context_key="ctx-r-new")
    assert reset.is_deferred("acme/missing", now + 10) is None
    assert reset.prune(["acme/missing"]) == ["acme/missing"]
    reset.save()

    # record_success clears an active entry.
    ok = RepoBackoff(tmp_path, "intake", context_key="ctx-1")
    ok.record_unavailable("acme/old", "not_found", now=now)
    assert ok.record_success("ACME/OLD") is True
    assert ok.record_success("acme/old") is False
    ok.save()
    assert json.loads((tmp_path / FILENAME).read_text()) == {"version": 1, "scanners": {}}


def test_repo_backoff_recovers_from_corrupt_json_and_refuses_symlinks(tmp_path):
    path = tmp_path / FILENAME
    path.write_text("{not valid json", encoding="utf-8")
    recovered = RepoBackoff(tmp_path, "intake", context_key="ctx")
    recovered.record_unavailable("acme/old", "not_found", now=100.0)
    recovered.save()
    assert json.loads(path.read_text())["version"] == 1

    # Symlinks (including broken symlinks) are always rejected.
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    (sym_dir / FILENAME).symlink_to(tmp_path / "missing-target.json")
    with pytest.raises(ValueError, match="symbolic link"):
        RepoBackoff(sym_dir, "intake")
    with pytest.raises(ValueError, match="symbolic link"):
        prune_scanner_backoff(sym_dir, "intake", [])


def test_prune_scanner_backoff_noop_when_file_missing(tmp_path):
    assert prune_scanner_backoff(tmp_path, "assigned_prs", []) == []
    assert not (tmp_path / FILENAME).exists()


def test_should_probe_and_classify_defensive_for_mocks():
    assert should_probe_repository("acme/old", GitHubError("gh exit 1")) is True
    assert should_probe_repository("acme/*", GitHubError("gh exit 1")) is False
    assert should_probe_repository("acme/old", MissingInstallationError("missing")) is False
    for msg in ("timed out", "rate limit exceeded", "HTTP 401", "HTTP 403", "HTTP 429", "HTTP 500", "HTTP 503"):
        assert should_probe_repository("acme/old", GitHubError(msg)) is False

    # Unconfigured Mock(spec=GitHub) returns a Mock from probe_repository -> safe fallback.
    gh_mock = Mock(spec=GitHub)
    assert classify_repository_error(gh_mock, "acme/old", GitHubError("gh exit 1")) == ("transient", None)
    assert "renamed to acme/new" in unavailable_reason("acme/old", "renamed", "acme/new")
    assert "HTTP 404" in unavailable_reason("acme/old", "not_found")


@pytest.mark.parametrize(
    ("repo", "outcome", "expected"),
    [
        ("acme/old", {"full_name": "acme/new"}, ("renamed", "acme/new")),
        ("acme/old", {"full_name": "Acme/Old"}, ("ok", None)),
        ("acme/old", GitHubError("HTTP 404"), ("not_found", None)),
        ("acme/old", GitHubError("HTTP 410"), ("not_found", None)),
        ("acme/old", GitHubError("HTTP 500"), ("transient", None)),
        ("acme/old", GitHubError("HTTP 403"), ("transient", None)),
        ("acme/old", GitHubError("GitHub GET timed out"), ("transient", None)),
        ("acme/old", MissingInstallationError("none"), ("transient", None)),
        ("acme/old", {"full_name": "acme/.."}, ("transient", None)),
        ("acme/old", {"full_name": "bad name"}, ("transient", None)),
        ("acme/*", {"full_name": "acme/new"}, ("transient", None)),
    ],
)
def test_github_probe_repository(monkeypatch, repo, outcome, expected):
    client = GitHub()
    if isinstance(outcome, Exception):
        monkeypatch.setattr(client, "repository", Mock(side_effect=outcome))
    else:
        monkeypatch.setattr(client, "repository", Mock(return_value=outcome))
    assert client.probe_repository(repo) == expected


def test_assigned_pull_numbers_detects_repository_url_mismatch(monkeypatch):
    client = GitHub()
    monkeypatch.setattr(
        client,
        "_assigned_items",
        lambda repo, login: [
            {"number": 7, "pull_request": {}, "repository_url": "https://api.github.com/repos/acme/new"},
        ],
    )
    with pytest.raises(GitHubError, match="renamed to acme/new"):
        client.assigned_pull_numbers("acme/old", "worker")

    monkeypatch.setattr(
        client,
        "_assigned_items",
        lambda repo, login: [
            {"number": 8, "pull_request": {}, "repository_url": "https://api.github.com/repos/Acme/Old"},
            {"number": 9, "pull_request": {}},
        ],
    )
    assert client.assigned_pull_numbers("acme/old", "worker") == [8, 9]


def test_open_review_pulls_reports_permanent_repo_issues_only(monkeypatch):
    client = GitHub()

    def api(path, payload, **kwargs):
        return {
            "data": {
                "r0": {"nameWithOwner": "acme/new", "pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}}},
                "r1": None,
                "r2": None,
                "r3": {
                    "nameWithOwner": "acme/good",
                    "pullRequests": {"nodes": [{"number": 42}], "pageInfo": {"hasNextPage": False}},
                },
            },
            "errors": [
                {"path": ["r1"], "type": "NOT_FOUND", "message": "Could not resolve"},
                {"path": ["r2"], "type": "FORBIDDEN", "message": "No access"},
            ],
        }

    monkeypatch.setattr(client, "api", api)
    issues = {}
    urls, failed = client.open_review_pulls(["acme/old", "acme/gone", "acme/denied", "acme/good"], repo_issues=issues)
    assert urls == ["https://github.com/acme/good/pull/42"]
    assert failed == {"acme/old", "acme/gone", "acme/denied"}
    assert issues == {"acme/old": ("renamed", "acme/new"), "acme/gone": ("not_found", None)}


def _alert_keys(data_dir):
    db = data_dir / "alerts.sqlite3"
    if not db.exists():
        return set()
    with sqlite3.connect(db) as conn:
        return {row[0] for row in conn.execute("SELECT source FROM alerts").fetchall()}


def test_missing_intake_isolates_renamed_repo_backs_off_persists_alert_and_resets(tmp_path, monkeypatch, capsys):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    cfg = tmp_path / "worker.toml"
    cfg.write_text(
        BASE_TOML
        + f'data_dir = "{state_dir}"\n'
        + f'specs_url = "{tmp_path / "specs"}"\n'
        + '[email]\nenabled = true\nhost = "localhost"\nfrom = "a@example.org"\nto = ["b@example.org"]\n'
    )
    sent = []
    monkeypatch.setattr(Alerts, "_send", lambda self, msg: sent.append(msg) or {})
    monkeypatch.setattr(cli, "components", lambda config, emit: (
        SimpleNamespace(
            known_issue_urls=set(),
            managed_prs=set(),
            next_job=lambda *a, **kw: None,
            monitor_jobs=lambda: iter([]),
        ),
        SimpleNamespace(eligible=lambda job: True, run=lambda job: None),
    ))
    now = [1_000_000.0]
    monkeypatch.setattr(cli.time, "time", lambda: now[0])

    calls = []
    renamed = [True]

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[:3] == ["gh", "search", "issues"]:
            repo = argv[argv.index("--repo") + 1]
            if repo == "acme/old" and renamed[0]:
                return subprocess.CompletedProcess(argv, 1, "", "gh exit 1")
            if repo == "acme/good":
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps([{"url": "https://github.com/acme/good/issues/5"}]), "",
                )
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        if argv[:4] == ["gh", "api", "--hostname", "github.com"] and argv[4] == "repos/acme/old":
            if renamed[0]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"full_name": "acme/new"}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"full_name": "acme/old"}), "")
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # First run: isolates acme/old, reports acme/good issue, emits repo_unavailable without repo field, alerts once.
    assert cli.main(["--config", str(cfg), "run"]) == 1
    out = capsys.readouterr()
    assert "https://github.com/acme/good/issues/5" in out.out
    assert "renamed to acme/new" in out.err
    assert len(sent) == 1
    assert _alert_keys(state_dir) == {alert_source("intake", "acme/old")}
    first_log = next((state_dir / "logs").glob("run-*.jsonl"))
    events = [json.loads(line) for line in first_log.read_text().splitlines()]
    unavail = next(e for e in events if e["event"] == "repo_unavailable")
    assert unavail["assignment"] == "acme/old"
    assert unavail["renamed_to"] == "acme/new"
    assert unavail["backoff_seconds"] == 1800
    assert "repo" not in unavail

    # Second run inside backoff window skips GitHub for acme/old and succeeds.
    calls.clear()
    now[0] += 600
    assert cli.main(["--config", str(cfg), "run"]) == 0
    assert not any("acme/old" in a for a in calls)
    assert any("acme/good" in a for a in calls)
    latest_log = next(p for p in (state_dir / "logs").glob("run-*.jsonl") if p != first_log)
    skip_events = [json.loads(line) for line in latest_log.read_text().splitlines()]
    skipped = next(e for e in skip_events if e["event"] == "repo_backoff_skipped")
    assert skipped["assignment"] == "acme/old"
    assert "repo" not in skipped

    # Running monitor calls Alerts.finish_scan; it must NOT erase the repo:intake alert.
    assert cli.main(["--config", str(cfg), "monitor"]) == 0
    assert _alert_keys(state_dir) == {alert_source("intake", "acme/old")}

    # After 30m, retries acme/old, suppresses duplicate email, advances backoff to 1h.
    now[0] += 1200
    assert cli.main(["--config", str(cfg), "run"]) == 1
    assert len(sent) == 1
    backoff_data = json.loads((state_dir / FILENAME).read_text())
    assert backoff_data["scanners"]["intake"]["repos"]["acme/old"]["backoff_seconds"] == 3600

    # Recovery clears both backoff and persisted alert.
    renamed[0] = False
    now[0] += 3600
    assert cli.main(["--config", str(cfg), "run"]) == 0
    assert _alert_keys(state_dir) == set()
    assert json.loads((state_dir / FILENAME).read_text())["scanners"] == {}

    # Removing a backed-off repo from config prunes backoff and clears its alert.
    renamed[0] = True
    assert cli.main(["--config", str(cfg), "run"]) == 1
    assert _alert_keys(state_dir) == {alert_source("intake", "acme/old")}
    cfg.write_text(cfg.read_text().replace('["acme/old", "acme/good"]', '["acme/good"]'))
    assert cli.main(["--config", str(cfg), "run"]) == 0
    assert _alert_keys(state_dir) == set()
    assert json.loads((state_dir / FILENAME).read_text())["scanners"] == {}


@pytest.mark.parametrize(
    ("search_stderr", "probe_called", "probe_result"),
    [
        ("HTTP 503", False, ("not_found", None)),
        ("HTTP 403 rate limit exceeded", False, ("not_found", None)),
        ("gh exit 1", True, ("ok", None)),
    ],
)
def test_missing_intake_does_not_backoff_transient_errors(
    tmp_path, monkeypatch, search_stderr, probe_called, probe_result,
):
    cfg = {
        "owner": "worker",
        "data_dir": str(tmp_path),
        "allowed_repos": ["acme/old", "acme/good"],
    }
    gh = Mock(spec=GitHub)
    gh.assigned_issue_urls.side_effect = [
        GitHubError(search_stderr),
        ["https://github.com/acme/good/issues/1"],
    ]
    gh.probe_repository.return_value = probe_result
    monkeypatch.setattr("arondir.cli.GitHub", lambda *a, **kw: gh)
    emitted = []
    trace = Trace(tmp_path, "run")
    cli.missing_intake(
        cfg,
        SimpleNamespace(known_issue_urls=set()),
        trace,
        events=lambda event, **fields: emitted.append((event, fields)),
        now=1000.0,
    )
    assert [e for e, _ in emitted] == ["assignment_deferred"]
    assert gh.probe_repository.called is probe_called
    assert not (tmp_path / FILENAME).exists()


def test_assigned_jobs_backs_off_renamed_repo_and_prunes_when_disabled(tmp_path, monkeypatch):
    config = parse(
        BASE_TOML + '[pr_maintenance]\nauto_merge_assigned_prs = ["acme/old", "acme/good"]\n',
        tmp_path / "cfg",
    )
    config.update(data_dir=str(tmp_path))
    gh = Mock(spec=GitHub)
    gh.login.return_value = "worker"
    gh.assigned_pull_numbers.side_effect = lambda repo, login: (
        (_ for _ in ()).throw(GitHubError("gh exit 1")) if repo == "acme/old" else [12]
    )
    gh.probe_repository.return_value = ("not_found", None)
    emitted = []
    trace = Trace(tmp_path, "monitor")
    alerts = Alerts(tmp_path, {"enabled": True, "from": "a@example.org", "to": ["b@example.org"]}, trace)
    monkeypatch.setattr(alerts, "_send", lambda msg: {})
    events = cli.QueueEvents(trace, alerts)
    original_call = events.__call__

    def capture(event, **fields):
        emitted.append((event, fields))
        return original_call(event, **fields)

    now = [5000.0]
    monkeypatch.setattr("arondir.assigned_prs.time.time", lambda: now[0])
    worker = Workflow(config, None, capture, github=gh)

    # First pass: acme/old fails with 404 backoff, acme/good still discovered.
    jobs = list(assigned_jobs(worker, set()))
    assert [j.repo for j in jobs] == ["acme/good"]
    assert any(e == "repo_unavailable" and f["assignment"] == "acme/old" for e, f in emitted)

    # Second pass inside backoff skips acme/old without probing it again.
    emitted.clear()
    gh.assigned_pull_numbers.reset_mock()
    gh.probe_repository.reset_mock()
    now[0] += 600
    jobs = list(assigned_jobs(worker, set()))
    assert [j.repo for j in jobs] == ["acme/good"]
    gh.assigned_pull_numbers.assert_called_once_with("acme/good", "Worker")
    gh.probe_repository.assert_not_called()

    # Disabling auto_merge_assigned_prs via monitor prunes backoff and clears alert.
    cfg_path = tmp_path / "worker.toml"
    cfg_path.write_text(BASE_TOML + f'data_dir = "{tmp_path}"\n')
    monkeypatch.setattr(cli, "components", lambda cfg, emit: (
        SimpleNamespace(monitor_jobs=lambda: iter([]), managed_prs=set()),
        SimpleNamespace(),
    ))
    assert cli.main(["--config", str(cfg_path), "monitor"]) == 0
    assert json.loads((tmp_path / FILENAME).read_text())["scanners"] == {}


def test_review_watch_backs_off_renamed_and_missing_repos(tmp_path, monkeypatch):
    cfg = parse(
        BASE_TOML.replace('["acme/old", "acme/good"]', '["acme/old", "acme/gone", "acme/good"]')
        + '[github]\ndefault = "app"\n[github.app]\nid = 1\ninstallation_id = 2\n'
        + '[reviews]\nenabled = true\nauto_review_repos = ["acme/old", "acme/gone", "acme/good"]\n',
        tmp_path / "cfg",
    )
    cfg.update(
        data_dir=str(tmp_path),
        allowed_repos=["acme/old", "acme/gone", "acme/good"],
    )
    policy = {
        "enabled": True,
        "poll_seconds": 30,
        "delay_seconds": 0,
        "instructions": "",
        "owner": True,
        "self": True,
        "bots": False,
        "drafts": False,
        "publish_checks": False,
        "pending_notice": False,
        "trusted_repos": [],
        "auto_review_repos": ["acme/old", "acme/gone", "acme/good"],
    }
    monkeypatch.setattr(review_watch, "effective_reviews", lambda *a: dict(policy))

    gh = Mock(spec=GitHub)
    gh.login.return_value = "reviewer[bot]"
    gh.review_requests.return_value = []
    gh.review_command_pulls.return_value = []
    gh.owner_repos.return_value = ["acme/good"]
    queried = []

    def open_review_pulls(repos, *, progress=None, capacity=None, repo_issues=None):
        queried.append(list(repos))
        failed = set()
        for repo in repos:
            if repo == "acme/old":
                failed.add(repo)
                repo_issues[repo] = ("renamed", "acme/new")
            elif repo == "acme/gone":
                failed.add(repo)
                repo_issues[repo] = ("not_found", None)
        return [], failed

    gh.open_review_pulls.side_effect = open_review_pulls
    emitted = []
    trace = Trace(tmp_path, "reviews")
    alerts = Alerts(tmp_path, {"enabled": True, "from": "a@example.org", "to": ["b@example.org"]}, trace)
    monkeypatch.setattr(alerts, "_send", lambda msg: {})
    events = cli.QueueEvents(trace, alerts)

    def emit(event, **fields):
        emitted.append((event, fields))
        events(event, **fields)

    emit.alerts = alerts

    fake_app = SimpleNamespace(scope_key=[1, 2])
    worker = SimpleNamespace(
        owner="reviewer[bot]",
        actor="reviewer[bot]",
        github=gh,
        github_app=fake_app,
        emit=emit,
        _login=lambda: None,
        github_task=lambda name: _null_ctx(),
    )

    # Poll 1: detects renamed and missing repos, persists backoff and alerts.
    assert review_watch.poll_reviews(cfg, worker, lambda job: True, now=10_000.0, run_id="r1") is False
    assert queried == [["acme/old", "acme/gone", "acme/good"]]
    unavail = [f for e, f in emitted if e == "repo_unavailable"]
    assert {f["assignment"] for f in unavail} == {"acme/old", "acme/gone"}
    assert all("repo" not in f for f in unavail)
    assert _alert_keys(tmp_path) == {alert_source("reviews", "acme/old"), alert_source("reviews", "acme/gone")}

    # Poll 2 at t=30: skips backed-off repos cleanly with 0 errors and populates discovery cache.
    emitted.clear()
    queried.clear()
    assert review_watch.poll_reviews(cfg, worker, lambda job: True, now=10_030.0, force_scan=True, run_id="r2") is True
    assert queried == [["acme/good"]]
    assert {f["assignment"] for e, f in emitted if e == "repo_backoff_skipped"} == {"acme/old", "acme/gone"}
    state = json.loads((tmp_path / "review-watch.json").read_text())
    assert "discovery" in state and state["ledger"]["scans"][0]["errors"] == 0

    # Poll 3 at t=1800: re-checks and advances backoff to 3600.
    queried.clear()
    assert review_watch.poll_reviews(cfg, worker, lambda job: True, now=11_800.0, force_scan=True, run_id="r3") is False
    assert queried == [["acme/old", "acme/gone", "acme/good"]]
    repos_state = json.loads((tmp_path / FILENAME).read_text())["scanners"]["reviews"]["repos"]
    assert repos_state["acme/old"]["backoff_seconds"] == 3600
    assert repos_state["acme/gone"]["backoff_seconds"] == 3600

    # Removing all auto_review_repos prunes backoff and clears alerts.
    cfg["reviews"]["auto_review_repos"] = []
    policy["auto_review_repos"] = []
    assert review_watch.poll_reviews(cfg, worker, lambda job: True, now=11_830.0, force_scan=True, run_id="r4") is True
    assert _alert_keys(tmp_path) == set()
    assert json.loads((tmp_path / FILENAME).read_text())["scanners"] == {}


class _null_ctx:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.mark.parametrize("reason", ["disabled_mcp", "outside_allowed"])
def test_assigned_jobs_prunes_backoff_and_alerts_on_early_returns(tmp_path, monkeypatch, reason):
    cfg = parse(BASE_TOML + '[pr_maintenance]\nauto_merge_assigned_prs = ["acme/old"]\n', tmp_path / "cfg")
    cfg.update(data_dir=str(tmp_path))
    trace = Trace(tmp_path, "monitor")
    alerts = Alerts(tmp_path, {"enabled": True, "host": "localhost", "from": "a@example.org", "to": ["b@example.org"]}, trace)
    monkeypatch.setattr(alerts, "_send", lambda msg: {})
    alerts.issue(alert_source("assigned_prs", "acme/old"), "blocked", "old alert", repo="acme/old")
    backoff = RepoBackoff(tmp_path, "assigned_prs", context_key="ctx")
    backoff.record_unavailable("acme/old", "not_found", now=1000.0)
    backoff.save()

    if reason == "disabled_mcp":
        cfg["mcp"]["allow_pr_maintenance"] = False
    else:
        cfg["allowed_repos"] = ["acme/good"]

    events = cli.QueueEvents(trace, alerts)
    worker = Workflow(cfg, None, events, github=Mock(spec=GitHub))
    assert list(assigned_jobs(worker, set())) == []
    assert _alert_keys(tmp_path) == set()
    assert json.loads((tmp_path / FILENAME).read_text())["scanners"] == {}


def test_missing_intake_persists_backoff_before_emitting_repo_unavailable(tmp_path, monkeypatch):
    cfg = {"owner": "worker", "data_dir": str(tmp_path), "allowed_repos": ["acme/old"]}
    gh = Mock(spec=GitHub)
    gh.assigned_issue_urls.side_effect = GitHubError("gh exit 1")
    gh.probe_repository.return_value = ("renamed", "acme/new")
    monkeypatch.setattr("arondir.cli.GitHub", lambda *a, **kw: gh)
    trace = Trace(tmp_path, "run")
    seen_persisted = []

    def events(event, **fields):
        if event == "repo_unavailable":
            data = json.loads((tmp_path / FILENAME).read_text())
            seen_persisted.append(data["scanners"]["intake"]["repos"]["acme/old"]["target"])

    cli.missing_intake(cfg, SimpleNamespace(known_issue_urls=set()), trace, events=events, now=1000.0)
    assert seen_persisted == ["acme/new"]


def test_open_review_pulls_ignores_nested_not_found_errors(monkeypatch):
    client = GitHub()

    def api(path, payload, **kwargs):
        return {
            "data": {"r0": None, "r1": None},
            "errors": [
                {"path": ["r0", "pullRequests"], "type": "NOT_FOUND", "message": "Invalid cursor"},
                {"path": ["r1"], "type": "NOT_FOUND", "message": "Could not resolve to a Repository"},
            ],
        }

    monkeypatch.setattr(client, "api", api)
    issues = {}
    urls, failed = client.open_review_pulls(["acme/cursor", "acme/gone"], repo_issues=issues)
    assert urls == []
    assert failed == {"acme/cursor", "acme/gone"}
    assert issues == {"acme/gone": ("not_found", None)}


def test_review_watch_does_not_clear_backoff_for_budget_zero_repo(tmp_path, monkeypatch):
    cfg = parse(
        BASE_TOML + '[github]\ndefault = "app"\n[github.app]\nid = 1\ninstallation_id = 2\n'
        + '[reviews]\nenabled = true\nauto_review_repos = ["acme/old"]\n',
        tmp_path / "cfg",
    )
    cfg.update(data_dir=str(tmp_path))
    policy = {
        "enabled": True, "poll_seconds": 30, "delay_seconds": 0, "instructions": "",
        "owner": True, "self": True, "bots": False, "drafts": False,
        "publish_checks": False, "pending_notice": False,
        "trusted_repos": [], "auto_review_repos": ["acme/old"],
    }
    monkeypatch.setattr(review_watch, "effective_reviews", lambda *a: dict(policy))
    gh = Mock(spec=GitHub)
    gh.login.return_value = "reviewer[bot]"
    gh.review_requests.return_value = []
    gh.review_command_pulls.return_value = []
    gh.owner_repos.return_value = ["acme/old"]
    gh.open_review_pulls.return_value = ([], set())

    trace = Trace(tmp_path, "reviews")
    alerts = Alerts(tmp_path, {"enabled": True, "host": "localhost", "from": "a@example.org", "to": ["b@example.org"]}, trace)
    monkeypatch.setattr(alerts, "_send", lambda msg: {})
    alerts.issue(alert_source("reviews", "acme/old"), "blocked", "old alert", repo="acme/old")
    events = cli.QueueEvents(trace, alerts)
    fake_app = SimpleNamespace(scope_key=[1, 2])
    worker = SimpleNamespace(
        owner="reviewer[bot]", actor="reviewer[bot]", github=gh, github_app=fake_app,
        emit=events, _login=lambda: None, github_task=lambda name: _null_ctx(),
    )

    from arondir.repo_backoff import context_digest

    backoff = RepoBackoff(tmp_path, "reviews", context_key=context_digest("worker", fake_app))
    backoff.record_unavailable("acme/old", "not_found", now=10_000.0)
    backoff.save()

    from arondir.workflow import digest

    # Fill backlog to 1950 items -> remaining capacity 50 < _REVIEW_PAGE_SIZE (100) -> page budget 0.
    backlog = {f"acme/old#{n}": ["acme/old", n] for n in range(1, 1951)}
    (tmp_path / "review-watch.json").write_text(json.dumps({
        "owner": "worker",
        "scope": digest([cfg["allowed_repos"], fake_app.scope_key]),
        "auto_review_repos": ["acme/old"],
        "auto_patterns": ["acme/old"],
        "auto_filters": [True, True, False, False, False],
        "requests": {},
        "trusted_repos": {},
        "auto_scan": {"backlog": backlog},
    }))

    assert review_watch.poll_reviews(cfg, worker, lambda job: True, now=12_000.0, force_scan=True, run_id="r1") is True
    assert _alert_keys(tmp_path) == {alert_source("reviews", "acme/old")}
    saved = json.loads((tmp_path / FILENAME).read_text())
    assert "acme/old" in saved["scanners"]["reviews"]["repos"]


def test_review_watch_skips_pruning_when_wildcard_expansion_fails(tmp_path, monkeypatch):
    cfg = parse(
        BASE_TOML.replace('["acme/old", "acme/good"]', '["acme/*"]')
        + '[github]\ndefault = "app"\n[github.app]\nid = 1\ninstallation_id = 2\n'
        + '[reviews]\nenabled = true\nauto_review_repos = ["acme/*"]\n',
        tmp_path / "cfg",
    )
    cfg.update(data_dir=str(tmp_path))
    policy = {
        "enabled": True, "poll_seconds": 30, "delay_seconds": 0, "instructions": "",
        "owner": True, "self": True, "bots": False, "drafts": False,
        "publish_checks": False, "pending_notice": False,
        "trusted_repos": [], "auto_review_repos": ["acme/*"],
    }
    monkeypatch.setattr(review_watch, "effective_reviews", lambda *a: dict(policy))
    gh = Mock(spec=GitHub)
    gh.login.return_value = "reviewer[bot]"
    gh.review_requests.return_value = []
    gh.review_command_pulls.return_value = []
    gh.owner_repos.side_effect = GitHubError("HTTP 503")
    gh.open_review_pulls.return_value = ([], set())

    trace = Trace(tmp_path, "reviews")
    alerts = Alerts(tmp_path, {"enabled": True, "host": "localhost", "from": "a@example.org", "to": ["b@example.org"]}, trace)
    monkeypatch.setattr(alerts, "_send", lambda msg: {})
    alerts.issue(alert_source("reviews", "acme/old"), "blocked", "old alert", repo="acme/old")
    events = cli.QueueEvents(trace, alerts)
    fake_app = SimpleNamespace(scope_key=[1, 2])
    worker = SimpleNamespace(
        owner="reviewer[bot]", actor="reviewer[bot]", github=gh, github_app=fake_app,
        emit=events, _login=lambda: None, github_task=lambda name: _null_ctx(),
    )

    from arondir.repo_backoff import context_digest

    backoff = RepoBackoff(tmp_path, "reviews", context_key=context_digest("worker", fake_app))
    backoff.record_unavailable("acme/old", "renamed", "acme/new", now=10_000.0)
    backoff.save()

    assert review_watch.poll_reviews(cfg, worker, lambda job: True, now=10_030.0, force_scan=True, run_id="r1") is False
    assert _alert_keys(tmp_path) == {alert_source("reviews", "acme/old")}
    saved = json.loads((tmp_path / FILENAME).read_text())
    assert saved["scanners"]["reviews"]["repos"]["acme/old"]["target"] == "acme/new"
