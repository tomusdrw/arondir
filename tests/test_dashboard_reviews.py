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
    (tmp_path / "public-state" / "reviews.json").write_text('{"enabled":false}')
    assert 'value="trust"' not in client.get("/reviews").text
    response = client.post("/reviews", data={"_csrf": token, "action": "trust", "id": PENDING}, headers=ORIGIN)
    assert response.status_code == 409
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
