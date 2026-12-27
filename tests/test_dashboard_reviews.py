"""Approval forms require operator access and can only decide real requests."""
import json
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from arondir.dashboard_reviews import enqueue
from arondir.web import create_app

PENDING = "a" * 32
WATCHING = "b" * 32
ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def controller(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    public = tmp_path / "public-state"
    public.mkdir()
    request = {
        "repo": "Acme/Widget", "number": 12, "title": "<script>alert(1)</script>", "author": 'abc">xyz',
        "status": "pending", "id": PENDING,
    }
    snapshot = {
        "enabled": True,
        "requests": [
            request,
            {**request, "number": 14, "status": "watching", "id": WATCHING,
             "review_url": "https://github.com/Acme/Widget/pull/14#pullrequestreview-224"},
            {**request, "number": 15, "status": "blocked", "id": "c" * 32,
             "review_url": "javascript:alert(2)", "detail": "<unsafe>"},
        ],
        "trusted_repos": ["acme/docs"],
        "configured_repos": ["acme/mobile"],
    }
    (public / "reviews.json").write_text(json.dumps(snapshot))
    return create_app(
        logs_dir=logs, public_state_dir=public, inbox_dir=tmp_path / "inbox", admin_password="secret",
        allowed_hosts={"testserver"},
    )


@pytest.fixture
def client(controller):
    with TestClient(controller, follow_redirects=False) as client:
        assert client.post("/login", data={"password": "secret", "next": "/reviews"}).status_code == 303
        yield client


def _token(client):
    page = client.get("/reviews")
    assert page.status_code == 200
    return re.search(r'name="_csrf" value="([^"]+)"', page.text)[1]


def test_reviews_only_visible_to_authenticated_admin(controller, tmp_path):
    with TestClient(controller, follow_redirects=False) as browser:
        for response in (browser.get("/reviews"), browser.post("/reviews", data={"action": "trust", "id": PENDING})):
            assert response.status_code == 303
            assert response.headers["location"] == "/login?next=%2Freviews"
    assert not (tmp_path / "inbox" / "reviews").exists()


def test_dashboard_links_to_requests_and_escapes_github_content(client):
    assert 'href="/reviews"' in client.get("/").text
    page = client.get("/reviews")
    assert page.status_code == 200
    assert "form-action 'self'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"
    assert 'href="https://github.com/Acme/Widget/pull/12"' in page.text
    assert 'href="https://github.com/Acme/Widget/pull/14#pullrequestreview-224"' in page.text
    assert "javascript:" not in page.text
    assert "&lt;script&gt;" in page.text and "abc&quot;&gt;xyz" in page.text and "&lt;unsafe&gt;" in page.text
    assert "acme/mobile" in page.text and 'value="acme/mobile"' not in page.text
    for value in (PENDING, WATCHING, "acme/docs", "approve", "trust", "ignore", "revoke"):
        assert f'value="{value}"' in page.text


def _rewrite_state(tmp_path, **changes):
    path = tmp_path / "public-state" / "reviews.json"
    state = json.loads(path.read_text())
    state.update(changes)
    path.write_text(json.dumps(state))


def test_configured_pattern_rendered_without_link(client, tmp_path):
    _rewrite_state(tmp_path, configured_patterns=["acme/*"])
    page = client.get("/reviews")
    assert page.status_code == 200
    assert "acme/*" in page.text
    assert 'href="https://github.com/acme/*"' not in page.text


def test_bad_configured_pattern_rejected(client, tmp_path):
    _rewrite_state(tmp_path, configured_patterns=["acme"])
    assert client.get("/reviews").status_code == 503


def test_installation_missing_banner(client, tmp_path):
    _rewrite_state(tmp_path, installation_missing=["acme/orphan"])
    page = client.get("/reviews")
    assert page.status_code == 200
    assert "GitHub App is not installed on acme/orphan" in page.text


def test_review_badge_tracks_operator_decisions_without_exposing_request_details(client, tmp_path):
    headers = {"X-Arondir-Refresh": "1"}
    for path in ("/", "/queue", "/monitoring"):
        page = client.get(path, headers=headers).text
        assert 'Reviews<span class="ui-count">1</span>' in page
        assert ('href="/reviews#approvals"' in page) == (path != "/monitoring")
        assert "Acme/Widget" not in page and "alert(1)" not in page
    response = client.post("/reviews", headers=ORIGIN, data={"_csrf": _token(client), "id": PENDING, "action": "approve"})
    assert response.status_code == 303
    decision, = (tmp_path / "inbox/reviews").glob("*.json")
    assert json.loads(decision.read_text()) == {"action": "approve", "id": PENDING}
    # Only the worker acknowledges a decision and starts the actual review.
    path = tmp_path / "public-state/reviews.json"
    state = json.loads(path.read_text())
    state["requests"][0]["status"] = "reviewing"
    path.write_text(json.dumps(state))
    run = "e" * 32
    (tmp_path / f"logs/run-{run}.jsonl").write_text(json.dumps({
        "command": "reviews", "event": "job.started", "work_type": "pr_review", "repo": "Acme/Widget",
    }) + "\n")
    tasks = client.get("/", headers=headers).text
    assert 'href="/reviews#approvals"' not in tasks and 'Reviews<span' not in tasks
    assert f'href="/runs/{run}"' in tasks and run not in client.get("/monitoring").text
    path.write_text("{")
    assert f'href="/runs/{run}"' in client.get("/").text


def test_healthy_scan_clears_the_overview_alert_even_if_its_log_was_pruned(client, tmp_path):
    from arondir.telemetry import Trace

    failed = Trace(tmp_path, "reviews")
    failed.emit("run.finished", success=False)
    home = client.get("/").text
    assert "Review scan failed" in home and failed.run_id not in home
    path = tmp_path / "public-state/reviews.json"
    state = json.loads(path.read_text())
    state["ledger"] = {"scans": [{"finished_at": failed.path.stat().st_mtime + 10, "errors": 0}]}
    path.write_text(json.dumps(state))
    assert "Review scan failed" not in client.get("/").text
    assert failed.run_id in client.get("/monitoring?view=attention").text


def test_review_inbox_alone_does_not_expose_autoresearch(client, tmp_path):
    from arondir.autoresearch_store import enqueue_job

    job = enqueue_job(
        tmp_path / "inbox", {"repo": "acme/app", "goal": "Reduce latency"},
        {"enabled": True, "allowed_repos": ["acme/app"]},
    )
    for path in ("/", "/reviews"):
        assert 'href="/autoresearch"' not in client.get(path).text
    assert client.get("/autoresearch").status_code == 404
    assert client.get("/api/autoresearch/jobs").status_code == 404
    assert client.post(f"/api/autoresearch/jobs/{job['job_id']}/cancel", json={}).status_code == 404


def test_approval_scope_defaults_to_one_pr_and_ignore_is_independent(client):
    html = client.get("/reviews").text
    forms = re.findall(r"<form\b.*?</form>", html, re.S)
    grant, skip = sorted((form for form in forms if PENDING in form), key=len, reverse=True)
    assert 'type="radio" name="action" value="approve" checked' in grant
    assert 'type="radio" name="action" value="trust"' in grant
    assert grant.count(" checked") == 1
    assert 'value="ignore"' in skip and 'type="radio"' not in skip
    assert 'name="_csrf"' in skip and 'name="_csrf"' in grant
    assert 'aria-current="page">Reviews' in html


def test_review_timing_and_latest_verdict_use_the_worker_snapshot(client, tmp_path, monkeypatch):
    from arondir import dashboard_reviews
    monkeypatch.setattr(dashboard_reviews, "time", lambda: 1_800_000_000)
    path = tmp_path / "public-state/reviews.json"
    state = json.loads(path.read_text())
    state["delay_seconds"] = 1800
    state["requests"][1].update(status="delayed", review_after=1_800_001_080,
                                review_round=2, review_outcome="changes_requested")
    state["requests"][2].update(status="reviewing")
    path.write_text(json.dumps(state))
    html = client.get("/reviews").text
    assert "30 min after a push" in html and "In 18 min" in html
    assert "Changes requested" in html and "Round 2" in html
    assert "Reviewing" in html and "<time datetime=" in html
    assert "Stop watching" in html
    state["requests"][1]["review_after"] = 1_799_999_999
    state["delay_seconds"] = 45
    path.write_text(json.dumps(state))
    html = client.get("/reviews").text
    assert "45 sec after a push" in html and "Next scan" in html
    assert "In 18 min" not in html


def test_old_snapshots_and_unknown_timing_are_not_shown_as_live_estimates(client, tmp_path):
    path = tmp_path / "public-state/reviews.json"
    state = json.loads(path.read_text())
    state["requests"][1].update(status="delayed", review_outcome="<unsafe>", review_round="<unsafe>")
    path.write_text(json.dumps(state))
    html = client.get("/reviews").text
    assert "Waiting after push" in html and "Latest review" in html
    assert "30 min after a push" not in html and "<unsafe>" not in html


@pytest.mark.parametrize("command", [
    {"action": "approve", "id": PENDING},
    {"action": "trust", "id": PENDING},
    {"action": "ignore", "id": PENDING},
    {"action": "ignore", "id": WATCHING},
    {"action": "revoke", "repo": "acme/docs"},
])
def test_review_form_queues_only_selected_decision(client, tmp_path, command):
    form = {"_csrf": _token(client), **command}
    response = client.post("/reviews", data=form, headers=ORIGIN)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/reviews")
    path, = (tmp_path / "inbox" / "reviews").iterdir()
    assert re.fullmatch(r"[a-f0-9]{32}\.json", path.name)
    assert json.loads(path.read_text()) == command
    original = path.stat()
    assert client.post("/reviews", data=form, headers=ORIGIN).status_code == 303
    assert list(path.parent.iterdir()) == [path]
    assert path.stat().st_ino == original.st_ino
    assert path.stat().st_mtime_ns == original.st_mtime_ns


def test_concurrent_retries_preserve_distinct_review_commands(controller, tmp_path):
    inbox = tmp_path / "inbox"

    def submit(action):
        enqueue(tmp_path / "public-state", inbox, {"_csrf": ["token"], "action": [action], "id": [PENDING]})

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(submit, ["approve", "ignore"] * 4))
    commands = [json.loads(path.read_text()) for path in (inbox / "reviews").iterdir()]
    assert sorted(command["action"] for command in commands) == ["approve", "ignore"]


def test_conflicting_decision_file_is_not_acknowledged_as_a_retry(client, tmp_path):
    form = {"_csrf": _token(client), "action": "approve", "id": PENDING}
    assert client.post("/reviews", data=form, headers=ORIGIN).status_code == 303
    path, = (tmp_path / "inbox" / "reviews").iterdir()
    path.write_text("{}")
    assert client.post("/reviews", data=form, headers=ORIGIN).status_code == 503
    assert path.read_text() == "{}"


def test_rejects_stale_requests_scope_changes_and_config_revocation(client, tmp_path):
    token = _token(client)
    for command in [
        {"action": "trust", "id": "d" * 32}, {"action": "approve", "id": WATCHING},
        {"action": "revoke", "repo": "acme/mobile"}, {"action": "revoke", "repo": "someone/else"},
        {"action": "trust", "id": PENDING, "repo": "someone/else"}, {"action": "approve", "id": [PENDING, WATCHING]},
        {"action": "drop", "id": PENDING},
    ]:
        response = client.post("/reviews", data={"_csrf": token, **command}, headers=ORIGIN)
        assert response.status_code in {400, 409}
        if response.status_code == 409:
            assert "text/html" in response.headers["content-type"]
            assert 'class="banner error" role="alert"' in response.text
            assert "Review ledger" in response.text or "Needs approval" in response.text
    (tmp_path / "public-state" / "reviews.json").write_text('{"enabled":false}')
    assert 'value="trust"' not in client.get("/reviews").text
    response = client.post("/reviews", data={"_csrf": token, "action": "trust", "id": PENDING}, headers=ORIGIN)
    assert response.status_code == 409
    assert "text/html" in response.headers["content-type"]
    assert 'class="banner error" role="alert"' in response.text
    assert "Automatic reviews are off" in response.text
    assert not (tmp_path / "inbox" / "reviews").exists()


def test_review_decisions_require_csrf_same_origin_and_small_form(client, tmp_path):
    valid = {"_csrf": _token(client), "action": "trust", "id": PENDING}
    for headers in ({}, {"Origin": "https://elsewhere.test"}, {"Host": "other", "Origin": "http://other"}):
        assert client.post("/reviews", data=valid, headers=headers).status_code == 403
    assert client.post("/reviews", data={**valid, "_csrf": "fake"}, headers=ORIGIN).status_code == 403
    assert client.post("/reviews", json=valid, headers=ORIGIN).status_code == 415
    assert client.post("/reviews", data={**valid, "extra": "a" * 65536}, headers=ORIGIN).status_code == 413
    client.cookies.delete("arondir_csrf")
    assert client.post("/reviews", data=valid, headers=ORIGIN).status_code == 403
    assert not (tmp_path / "inbox" / "reviews").exists()


def test_unavailable_review_policy_shows_escaped_worker_notice_and_stops_approvals(client, tmp_path):
    token = _token(client)
    path = tmp_path / "public-state" / "reviews.json"
    state = json.loads(path.read_text())
    state["error"] = "Could not read the policy <retry>"
    path.write_text(json.dumps(state))
    page = client.get("/reviews")
    assert "Could not read the policy &lt;retry&gt;" in page.text
    assert 'value="trust"' not in page.text
    response = client.post("/reviews", data={"_csrf": token, "action": "trust", "id": PENDING}, headers=ORIGIN)
    assert response.status_code == 409
    assert not (tmp_path / "inbox" / "reviews").exists()


def test_dashboard_proxy_mode_and_approval_inbox_symlink(controller, tmp_path):
    app = create_app(
        logs_dir=tmp_path / "logs", state_dir=tmp_path / "autoresearch-state",
        public_state_dir=tmp_path / "public-state", inbox_dir=tmp_path / "inbox",
    )
    with TestClient(app) as browser:
        assert 'href="/reviews"' in browser.get("/autoresearch").text
        token = _token(browser)
        (tmp_path / "inbox").mkdir(exist_ok=True)
        other = tmp_path / "other"
        other.mkdir()
        (tmp_path / "inbox" / "reviews").symlink_to(other)
        response = browser.post("/reviews", data={"_csrf": token, "action": "trust", "id": PENDING}, headers=ORIGIN)
        assert response.status_code == 503
        assert not list(other.iterdir())


@pytest.fixture
def ledger(tmp_path, controller):
    path = tmp_path / "public-state/reviews.json"
    state = json.loads(path.read_text())
    state["ledger"] = {
        "owner": "worker", "allowed_repos": ["acme/*"], "poll_seconds": 30, "cache_seconds": 120,
        "last_search_at": 1_800_000_000,
        "scans": [
            {"at": 1_800_000_060, "source": "cache", "found": 2, "excluded": 3, "selected": 1, "total": 2},
            {"at": 1_800_000_000, "source": "github", "found": 2, "excluded": 3, "selected": 1, "total": 2},
        ],
        "events": [
            {"at": 1_800_000_060, "repo": "acme/lib", "number": 7, "kind": "withdrawn"},
            {"at": 1_800_000_000, "repo": "acme/lib", "number": 7, "kind": "pending"},
        ],
    }
    path.write_text(json.dumps(state))
    return path


def test_busy_worker_and_cached_scan_explain_a_missing_request(client, ledger, monkeypatch):
    monkeypatch.setattr("arondir.dashboard_reviews.time", lambda: 1_800_000_480)
    run_id = "d" * 32
    worker = ledger.parent / "worker-status.json"
    worker.write_text(json.dumps({
        "worker_busy": True, "updated_at": "2027-01-15T08:01:05Z", "command": "run",
        "run_id": run_id, "work_type": "autoresearch", "repo": "acme/tools",
        "url": "https://github.com/acme/tools/pull/19",
    }))
    before = ledger.read_bytes()
    html = client.get("/reviews").text
    assert "<h2>Review ledger" in html and "Worker busy" in html
    assert "Autoresearch" in html and "acme/tools" in html and f'href="/runs/{run_id}"' in html
    assert 'href="https://github.com/acme/tools/pull/19"' in html and "PR #19" in html
    assert "Last GitHub search" in html and "8m ago" in html and "7m ago" in html
    assert "Cached results" in html and "@worker" in html and "acme/*" in html
    assert "Webhook off" in html and "30 sec" in html and "2 min" in html
    assert "3 excluded" in html and "1 of 2" in html
    assert 'href="https://github.com/acme/lib/pull/7"' in html and 'rel="noopener noreferrer"' in html
    assert html.index("Request withdrawn") < html.index("Waiting for approval")
    assert ledger.read_bytes() == before
    assert not (ledger.parent.parent / "inbox/reviews").exists()
    worker.write_text('{"worker_busy": false}')
    html = client.get("/reviews").text
    assert "Worker busy" not in html and "Scan overdue" in html and run_id not in html


@pytest.mark.parametrize("command", ["reviews", "review-events"])
def test_scanning_links_to_the_active_run(client, ledger, command):
    run_id = "d" * 32
    worker = ledger.parent / "worker-status.json"
    worker.write_text(json.dumps({"worker_busy": True, "command": command, "run_id": run_id}))
    html = client.get("/reviews").text
    assert "Scanning" in html and f'href="/runs/{run_id}"' in html
    assert "Worker busy" not in html and "Scan overdue" not in html


def test_overdue_timer_runs_from_scan_completion(client, ledger, monkeypatch):
    state = json.loads(ledger.read_text())
    scan = state["ledger"]["scans"][0]
    scan["finished_at"] = 1_800_000_480
    ledger.write_text(json.dumps(state))
    now = scan["finished_at"] + 60
    monkeypatch.setattr("arondir.dashboard_reviews.time", lambda: now)
    html = client.get("/reviews").text
    assert "Scan overdue" not in html and "1m ago" in html
    now += 1
    assert "Scan overdue" in client.get("/reviews").text


def test_interrupted_review_links_to_its_log_without_promising_a_retry(client, ledger):
    state = json.loads(ledger.read_text())
    run_id = "e" * 32
    state["ledger"]["scans"][0].update(errors=1, run_id=run_id)
    state["ledger"]["events"][0].update(kind="interrupted", run_id=run_id)
    ledger.write_text(json.dumps(state))
    html = client.get("/reviews").text
    assert "Scan failed" in html and "Review interrupted" in html
    assert f'href="/runs/{run_id}"' in html and "Retry scheduled" not in html


def test_ledger_keeps_failures_visible_and_does_not_invent_a_success(client, ledger):
    state = json.loads(ledger.read_text())
    state["ledger"].update(last_search_at=None, scans=[
        {"at": 1_800_000_030, "source": "search_failed"},
        {"at": 1_800_000_000, "source": "login_failed"},
    ])
    ledger.write_text(json.dumps(state))
    html = client.get("/reviews").text
    assert "GitHub search failed" in html and "GitHub login failed" in html
    assert "No successful search" in html and "Review PR" in html


def test_untrusted_ledger_data_cannot_inject_links_or_break_consent(client, ledger):
    state = json.loads(ledger.read_text())
    state["ledger"]["events"] += [
        {"at": 1, "repo": 'a/b"><script>', "number": 8, "kind": "pending"},
        {"at": 1, "repo": "acme/lib", "number": -1, "kind": "pending"},
        {"at": 10**80, "repo": "acme/lib", "number": 7, "kind": "<script>"},
        {"at": 2, "kind": []}, None,
    ]
    state["ledger"]["scans"] += [{"source": [], "at": 4}, {"source": "cache", "at": 10**80}]
    ledger.write_text(json.dumps(state))
    (ledger.parent / "worker-status.json").write_text(json.dumps({
        "worker_busy": True, "run_id": 'bad"><script>', "repo": "<script>", "work_type": "<script>",
    }))
    html = client.get("/reviews").text
    assert "<script>" not in html and "/pull/-1" not in html and "/runs/bad" not in html
    assert "Request withdrawn" in html and "Review PR" in html
    state["ledger"] = {"scans": "invalid", "events": None}
    ledger.write_text(json.dumps(state))
    assert _token(client)


def test_approval_is_reachable_before_the_ledger_and_older_events_show_the_date(client, ledger, monkeypatch):
    monkeypatch.setattr("arondir.dashboard_reviews.time", lambda: 1_800_086_400)
    html = client.get("/reviews").text
    assert html.index("Review PR") < html.index("<h2>Review ledger")
    assert "15 Jan" in html and "08:01:00 UTC" in html
    assert html.count('class="ui-refresh"') == 1


def test_trusted_repo_links_to_github(client, ledger):
    state = json.loads(ledger.read_text())
    state["trusted_repos"] = ["acme/lib"]
    ledger.write_text(json.dumps(state))
    html = client.get("/reviews").text
    assert 'href="https://github.com/acme/lib"' in html and "acme/lib" in html


def test_active_review_row_shows_live_progress_run_link_and_sorts_first(client, ledger):
    run_id = "f" * 32
    state = json.loads(ledger.read_text())
    state["requests"][1].update(status="watching", title="Quiet watch")
    state["requests"][2].update(
        status="reviewing", title="Active review", run_id=run_id, progress="Review pass 2/3 · <security>",
    )
    ledger.write_text(json.dumps(state))
    worker = ledger.parent / "worker-status.json"
    worker.write_text(json.dumps({
        "worker_busy": True, "command": "reviews", "work_type": "pr_review",
        "repo": "Acme/Widget", "url": "https://github.com/Acme/Widget/pull/15", "run_id": run_id,
    }))
    response = client.get("/reviews")
    html = response.text
    assert 'data-refresh-seconds="5"' in html
    assert html.index("Active review") < html.index("Quiet watch")
    assert "Review pass 2/3 · &lt;security&gt;" in html
    assert f'href="/runs/{run_id}"' in html
    assert "Worker busy" not in html
    assert '<span class="pill reviewing">' in html

    # Invalid run_id must never produce a broken link.
    state["requests"][2]["run_id"] = "bad-id"
    ledger.write_text(json.dumps(state))
    html_bad = client.get("/reviews").text
    assert "/runs/bad-id" not in html_bad
    assert "Review pass 2/3 · &lt;security&gt;" in html_bad


def test_reviews_refresh_interval_tracks_review_activity_and_disabled_state(client, ledger):
    worker = ledger.parent / "worker-status.json"
    worker.write_text(json.dumps({"worker_busy": False}))
    assert 'data-refresh-seconds="15"' in client.get("/reviews").text

    worker.write_text(json.dumps({"worker_busy": True, "command": "reviews"}))
    assert 'data-refresh-seconds="5"' in client.get("/reviews").text

    ledger.write_text(json.dumps({"enabled": False}))
    assert "data-refresh-seconds=" not in client.get("/reviews").text

    ledger.write_text(json.dumps({"paused_by_policy": True}))
    assert "data-refresh-seconds=" not in client.get("/reviews").text

    ledger.write_text(json.dumps({"error": "Policy unavailable"}))
    assert "data-refresh-seconds=" not in client.get("/reviews").text


def test_reviews_stable_disclosure_ids_and_render_wrapper(client, ledger):
    from arondir import dashboard_reviews

    html = client.get("/reviews").text
    for elem_id in ("rv-pr-history", "rv-scan-history", "rv-trusted-repos"):
        assert f'<details id="{elem_id}">' in html
    wrapped = dashboard_reviews.render(ledger.parent, "csrf-token", queued=False)
    assert isinstance(wrapped, str) and "Review ledger" in wrapped
