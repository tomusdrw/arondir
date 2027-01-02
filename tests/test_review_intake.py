"""Public webhook, GitHub discovery and controller wakeups for automatic reviews."""
import asyncio
import fcntl
import hashlib
import hmac
import json
import re
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from arondir import cli, review_hook
from arondir.cache import cache_lock
from arondir.github import GitHub, GitHubError
from arondir.web import create_app


_DEFAULT_META = object()


def hook_client(root, secret, *, meta_dir=_DEFAULT_META):
    if meta_dir is _DEFAULT_META:
        meta_dir = root / "meta"
        meta_dir.mkdir(parents=True, exist_ok=True)
        meta_file = meta_dir / "allowed-repos.json"
        if not meta_file.exists():
            meta_file.write_text(json.dumps({"allowed_repos": ["acme/*"]}))
    return TestClient(create_app(
        logs_dir=root / "logs", public_state_dir=root / "public-state", inbox_dir=root / "inbox",
        meta_dir=meta_dir, admin_password="admin-only", webhook_secret=secret,
    ))


def send(client, event, data, secret="hook-secret"):
    body = json.dumps(data).encode()
    return client.post("/hooks/github", content=body, headers={
        "Content-Type": "application/json", "X-GitHub-Event": event,
        "X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
    })


def test_webhook_is_opt_in_and_authenticates_the_raw_body(tmp_path):
    payload = {"action": "review_requested", "number": 7, "repository": {"full_name": "Acme/Lib"}}
    with hook_client(tmp_path, None) as client:
        assert send(client, "pull_request", payload).status_code == 404
    with hook_client(tmp_path, "hook-secret") as client:
        assert send(client, "pull_request", payload, "wrong").status_code == 403
        assert client.post("/hooks/github", json=payload).status_code == 403
        assert client.post("/hooks/github", content=b"a" * (2 * 1024 * 1024 + 1)).status_code == 413
        assert not list((tmp_path / "inbox").rglob("*.json"))
        assert send(client, "ping", {}).status_code == 200


def test_webhook_rejects_non_post_before_reading_any_body(tmp_path, monkeypatch):
    def forbidden_read(self):
        pytest.fail("A non-POST webhook must not read the body")

    monkeypatch.setattr(Request, "stream", forbidden_read)
    with hook_client(tmp_path, "hook-secret") as client:
        for method in ("GET", "PUT", "HEAD"):
            response = client.request(method, "/hooks/github")
            assert response.status_code == 405
            assert response.headers["allow"] == "POST"


def test_webhook_body_deadline_interrupts_a_stalled_stream(tmp_path, monkeypatch):
    async def stalled(self):
        yield b"{"
        await asyncio.sleep(0.2)
        pytest.fail("The deadline should interrupt the wait for the next chunk")

    monkeypatch.setattr(Request, "stream", stalled)
    monkeypatch.setattr(review_hook, "_BODY_TIMEOUT_SECONDS", 0.01)
    with hook_client(tmp_path, "hook-secret") as client:
        assert client.post("/hooks/github").status_code == 408
    assert not list((tmp_path / "inbox").rglob("*.json"))


def test_webhook_backlog_is_bounded_across_repositories_and_restarts(tmp_path, monkeypatch):
    monkeypatch.setattr(review_hook, "_MAX_PENDING_HINTS", 1)
    inbox = tmp_path / "inbox"
    folder = inbox / "review-events"
    first = {"repository": {"full_name": "Acme/Lib"}, "number": 7}
    second = {"repository": {"full_name": "Acme/Other"}, "number": 8}
    with hook_client(tmp_path, "hook-secret") as client:
        with cache_lock(folder, fcntl.LOCK_EX):
            assert send(client, "pull_request", first).status_code == 429
        assert send(client, "pull_request", first).status_code == 202
    with hook_client(tmp_path, "hook-secret") as client:
        assert send(client, "pull_request", second).status_code == 429
        assert send(client, "pull_request", first).status_code == 202
        queued, = folder.glob("*.json")
        queued.unlink()
        assert send(client, "pull_request", second).status_code == 202
        review_hook.queue_review_refresh(inbox, "acme/lib", 7)
        assert len(list(folder.glob("*.json"))) == 2


def test_webhook_rate_limit_counts_only_new_authenticated_hints(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(review_hook, "_HINTS_PER_MINUTE", 1)
    monkeypatch.setattr(review_hook, "monotonic", lambda: now)
    payload = {"repository": {"full_name": "Acme/Lib"}, "number": 7}
    with hook_client(tmp_path, "hook-secret") as client:
        assert send(client, "pull_request", payload, "wrong").status_code == 403
        assert send(client, "pull_request", payload).status_code == 202
        assert send(client, "pull_request", payload).status_code == 202
        queued, = (tmp_path / "inbox/review-events").glob("*.json")
        queued.unlink()
        now += 59
        denied = send(client, "pull_request", payload)
        assert denied.status_code == 429
        assert denied.headers["retry-after"] == "60"
        assert not queued.exists()
        now += 1
        assert send(client, "pull_request", payload).status_code == 202


@pytest.mark.parametrize(("event", "fields"), [
    ("pull_request", {"number": 7, "action": "review_requested"}),
    ("pull_request", {"number": 7, "action": "synchronize"}),
    ("pull_request_review", {"pull_request": {"number": 7}, "action": "submitted"}),
    ("pull_request_review_comment", {"pull_request": {"number": 7}, "action": "created"}),
    ("issue_comment", {"issue": {"number": 7, "pull_request": {"url": "pr"}}, "action": "edited"}),
])
def test_webhook_coalesces_only_pr_identity_as_a_hint(tmp_path, event, fields):
    with hook_client(tmp_path, "hook-secret") as client:
        for i in range(2):
            payload = {**fields, "repository": {"full_name": "Acme/Lib"}, "comment": {"body": f"private {i}"}}
            assert send(client, event, payload).status_code == 202
    path, = (tmp_path / "inbox").rglob("*.json")
    assert path.parent.name == "review-events"
    assert json.loads(path.read_text()) == {"repo": "acme/lib", "number": 7}


def test_issue_or_bad_webhook_cannot_enqueue_work(tmp_path):
    with hook_client(tmp_path, "hook-secret") as client:
        for repo, issue in [("acme/lib", {"number": 7}), ("acme/..", {"number": 7, "pull_request": {}})]:
            send(client, "issue_comment", {"repository": {"full_name": repo}, "issue": issue, "action": "created"})
        for repo, number in [("acme/" + "a" * 2048, 7), ("acme/lib", 10 ** 1500)]:
            data = {"repository": {"full_name": repo}, "number": number}
            assert send(client, "pull_request", data).status_code == 400
    assert not list((tmp_path / "inbox").rglob("*.json"))


def test_webhook_filters_disallowed_repos_before_rate_limit_and_backlog(tmp_path, monkeypatch):
    monkeypatch.setattr(review_hook, "_HINTS_PER_MINUTE", 1)
    monkeypatch.setattr(review_hook, "_MAX_PENDING_HINTS", 1)
    meta = tmp_path / "meta"
    meta.mkdir()
    (meta / "allowed-repos.json").write_text(json.dumps({
        "allowed_repos": ["acme/*", "FluffyLabs/typeberry"],
    }))
    with hook_client(tmp_path, "hook-secret", meta_dir=meta) as client:
        # Foreign repositories are ignored with 204 and do not consume rate limit or backlog.
        for number in range(1, 5):
            foreign = {"repository": {"full_name": "stranger/spam"}, "number": number}
            assert send(client, "pull_request", foreign).status_code == 204
        assert not list((tmp_path / "inbox").rglob("*.json"))

        # Allowed exact repository (case-insensitive) still succeeds immediately.
        allowed = {"repository": {"full_name": "fluffylabs/Typeberry"}, "number": 42}
        assert send(client, "pull_request", allowed).status_code == 202
        queued, = (tmp_path / "inbox/review-events").glob("*.json")
        assert json.loads(queued.read_text()) == {"repo": "fluffylabs/typeberry", "number": 42}
        queued.unlink()

        # Live meta update immediately enables newly added repositories without restart.
        (meta / "allowed-repos.json").write_text(json.dumps({
            "allowed_repos": ["acme/*", "FluffyLabs/typeberry", "partner/app"],
        }))
        monkeypatch.setattr(review_hook, "_HINTS_PER_MINUTE", 5)
        assert send(client, "pull_request", {"repository": {"full_name": "Partner/App"}, "number": 3}).status_code == 202
        assert send(client, "pull_request", {"repository": {"full_name": "ACME/widget"}, "number": 4}).status_code == 429
        for path in (tmp_path / "inbox/review-events").glob("*.json"):
            path.unlink()
        assert send(client, "pull_request", {"repository": {"full_name": "ACME/widget"}, "number": 4}).status_code == 202


def test_webhook_fails_closed_when_meta_missing_invalid_or_symlink(tmp_path):
    meta = tmp_path / "meta"
    meta.mkdir()
    payload = {"repository": {"full_name": "acme/lib"}, "number": 7}
    # Omitting meta_dir fails closed (204) so unfiltered webhooks cannot consume shared limits.
    with hook_client(tmp_path, "hook-secret", meta_dir=None) as client:
        assert send(client, "pull_request", payload).status_code == 204
    with hook_client(tmp_path, "hook-secret", meta_dir=meta) as client:
        # Missing allowed-repos.json -> closed defaults -> 204.
        assert send(client, "pull_request", payload).status_code == 204

        # Malformed JSON -> fail closed -> 204.
        meta_file = meta / "allowed-repos.json"
        meta_file.write_text("{not-json")
        assert send(client, "pull_request", payload).status_code == 204

        # Deeply nested JSON (RecursionError in json.load) -> fail closed -> 204.
        meta_file.write_text("[" * 2000 + "]" * 2000)
        assert send(client, "pull_request", payload).status_code == 204

        # Wrong allowed_repos type -> fail closed -> 204.
        meta_file.write_text(json.dumps({"allowed_repos": "acme/*"}))
        assert send(client, "pull_request", payload).status_code == 204

        # Non-string entry in allowed_repos -> fail closed -> 204.
        meta_file.write_text(json.dumps({"allowed_repos": ["acme/*", 123]}))
        assert send(client, "pull_request", payload).status_code == 204

        # Symlinked allowed-repos.json -> fail closed -> 204.
        target = tmp_path / "outside.json"
        target.write_text(json.dumps({"allowed_repos": ["acme/*"]}))
        meta_file.unlink()
        meta_file.symlink_to(target)
        assert send(client, "pull_request", payload).status_code == 204

    assert not list((tmp_path / "inbox").rglob("*.json"))


def config_file(root):
    path = root / "worker.toml"
    path.write_text(
        f'data_dir = "{root / "state"}"\nowner = "worker"\nallowed_repos = ["acme/*"]\n'
        'endpoints = { default = { url = "http://localhost:8000/v1" } }\n'
        'models = { default = { endpoint = "default", model = "test" } }\n'
        'routing = { default = "default" }\n[reviews]\nenabled = true\n'
    )
    return path


@pytest.mark.parametrize("event_at", [0, 2])
def test_serve_reviews_on_own_timer_and_wakes_early_for_inbox(tmp_path, monkeypatch, event_at):
    cfg = cli.load(config_file(tmp_path))
    root = tmp_path / "state"
    now = 0
    calls = []

    def deliver():
        with hook_client(root, "hook-secret") as client:
            send(client, "pull_request", {"number": 7, "action": "review_requested",
                                           "repository": {"full_name": "Acme/Lib"}})

    class Stop:
        def is_set(self):
            return now > 31

        def wait(self, timeout):
            nonlocal now
            now += timeout
            if now == event_at:
                deliver()

    def run(command, *args, **kwargs):
        calls.append((now, command))
        # A regular scan can reach its limit before getting to this delivery.
        if command == "review-events":
            for path in (root / "inbox/review-events").glob("*.json"):
                path.unlink()
        return 0

    monkeypatch.setattr(cli, "_run_pass", run)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now))
    if event_at == 0:
        deliver()
    cli.serve(cfg, root, stop_event=Stop())
    assert [(t, cmd) for t, cmd in calls if cmd.startswith("review")] == [
        (0, "reviews"), (2, "review-events"), (30, "reviews")
    ]


def test_discovery_uses_direct_review_requests_and_returns_canonical_urls(monkeypatch):
    def gh(args, op, **kwargs):
        assert args[:3] == ["gh", "search", "prs"]
        assert args[args.index("--review-requested")+1] == "worker"
        assert args[args.index("--state")+1] == "open"
        return SimpleNamespace(returncode=0, stdout='[{"url":"https://github.com/acme/lib/pull/7"}]')
    gh_client = GitHub()
    monkeypatch.setattr(gh_client, "_run", gh)
    assert gh_client.review_requests("worker") == ["https://github.com/acme/lib/pull/7"]


def test_auto_review_batches_repositories_and_paginates_only_incomplete_results(monkeypatch):
    client = GitHub()
    calls = []

    def page(name, numbers, cursor=None):
        return {"nameWithOwner": f"Acme/{name}", "pullRequests": {
            "nodes": [{"number": number} for number in numbers],
            "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor},
        }}

    def gh(args, op, **kwargs):
        assert "graphql" in args
        payload = json.loads(kwargs["input"])
        calls.append(payload["variables"])
        assert "states: [OPEN]" in payload["query"] and "CREATED_AT" in payload["query"]
        if len(calls) == 1:
            data = {"r0": page("app", [5]), "r1": page("lib", [1], "after-1"), "r2": None}
            response = {"data": data, "errors": [{"path": ["r2"], "message": "no access"}]}
            # gh exits nonzero even when other aliases succeeded.
            return SimpleNamespace(returncode=1, stderr="gh: no access", stdout=json.dumps(response))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"r0": page("lib", [1, 2])}}))

    monkeypatch.setattr(client, "_run", gh)
    urls, failed = client.open_review_pulls(["acme/app", "acme/lib", "acme/other"])
    assert failed == {"acme/other"}
    assert urls == ["https://github.com/acme/app/pull/5", "https://github.com/acme/lib/pull/1",
                    "https://github.com/acme/lib/pull/2"]
    assert len(calls) == 2
    assert calls[0]["name0"] == "app" and calls[0]["name2"] == "other"
    assert calls[1] == {"owner0": "acme", "name0": "lib", "after0": "after-1"}


@pytest.mark.parametrize("alias", ["global", "r1", "r00"])
def test_auto_review_rejects_errors_outside_the_requested_aliases(monkeypatch, alias):
    client = GitHub()
    repo = {"nameWithOwner": "acme/lib", "pullRequests": {
        "nodes": [{"number": 7}], "pageInfo": {"hasNextPage": False},
    }}
    monkeypatch.setattr(client, "api", lambda *a, **kw: {
        "data": {"r0": repo}, "errors": [{"path": [alias, "pullRequests"]}],
    })
    assert client.open_review_pulls(["acme/lib"]) == ([], {"acme/lib"})


def test_auto_review_uses_the_server_cursor_across_tied_creation_times(monkeypatch):
    client = GitHub()
    progress = {}
    monkeypatch.setattr("arondir.github._REVIEW_PAGE_LIMIT", 1)

    def api(path, payload, **kwargs):
        cursor = payload["variables"]["after0"]
        numbers = {None: [12, 11], "opaque-edge-11": [10, 9]}[cursor]
        return {"data": {"r0": {"nameWithOwner": "acme/lib", "pullRequests": {
            "nodes": [{"number": n, "createdAt": "2026-01-02T03:04:05Z"} for n in numbers],
            "pageInfo": {"hasNextPage": cursor is None, "endCursor": "opaque-edge-11"},
        }}}}

    monkeypatch.setattr(client, "api", api)
    first, failed = client.open_review_pulls(["acme/lib"], progress=progress)
    assert not failed and progress["cursors"] == {"acme/lib": "opaque-edge-11"}
    second, failed = client.open_review_pulls(["acme/lib"], progress=json.loads(json.dumps(progress)))
    assert not failed and [url.split("/")[-1] for url in first + second] == ["12", "11", "10", "9"]


def test_auto_review_bounds_batch_size_and_rejects_nonadvancing_cursors(monkeypatch):
    client = GitHub()
    calls = []
    def api(path, payload, **kwargs):
        variables = payload["variables"]
        names = [name for key, name in variables.items() if key.startswith("name")]
        calls.append(len(names))
        return {"data": {f"r{i}": {"nameWithOwner": f"acme/{name}", "pullRequests": {
            "nodes": [{"number": 7}], "pageInfo": {"hasNextPage": True, "endCursor": "stuck"},
        }} for i, name in enumerate(names)}}
    monkeypatch.setattr(client, "api", api)
    repos = [f"acme/r{i}" for i in range(23)]
    _, failed = client.open_review_pulls(repos)
    assert failed == set(repos)
    assert sorted(calls) == [3, 3, 20, 20]


def test_auto_review_resumes_large_repositories_and_restarts_at_newest(monkeypatch):
    client = GitHub()
    progress = {}
    seen = []

    def api(path, payload, **kwargs):
        assert "direction:DESC" in payload["query"]
        after = int(payload["variables"]["after0"] or 0)
        seen.append(after)
        return {"data": {"r0": {"nameWithOwner": "acme/lib", "pullRequests": {
            "nodes": [{"number": i} for i in range(2100 - after, 2000 - after, -1)],
            "pageInfo": {"hasNextPage": after < 2000, "endCursor": str(after + 100)},
        }}}}

    monkeypatch.setattr(client, "api", api)
    urls, failed = client.open_review_pulls(["acme/lib"], progress=progress)
    assert not failed and len(urls) == 2000 and urls[0].endswith("/2100")
    progress = json.loads(json.dumps(progress))
    rest, failed = client.open_review_pulls(["acme/lib"], progress=progress)
    assert not failed and len(rest) == 100 and rest[-1].endswith("/1")
    assert len(set(urls + rest)) == 2100
    client.open_review_pulls(["acme/lib"], progress=progress)
    assert seen[21] == 0


def test_auto_review_shares_one_deadline_across_pages_and_batches(monkeypatch):
    clock = [10]
    monkeypatch.setattr("arondir.github.time", SimpleNamespace(monotonic=lambda: clock[0]))
    client = GitHub(timeout=5)
    repos = [f"acme/r{i}" for i in range(21)]
    calls = []

    def api(path, payload, **kwargs):
        variables = payload["variables"]
        calls.append((variables["name0"], variables["after0"], kwargs["timeout"]))
        clock[0] += 3
        return {"data": {f"r{i}": {"nameWithOwner": f"acme/{name}", "pullRequests": {
            "nodes": [{"number": len(calls)}],
            "pageInfo": {"hasNextPage": name == "r0", "endCursor": str(len(calls))},
        }} for i, name in enumerate(v for k, v in variables.items() if k.startswith("name"))}}

    monkeypatch.setattr(client, "api", api)
    progress = {}
    urls, failed = client.open_review_pulls(repos, progress=progress)
    assert calls == [("r0", None, 5), ("r0", "1", 2)]
    assert len(urls) == 21 and failed == {"acme/r0", "acme/r20"}
    client.open_review_pulls(repos, progress=progress)
    assert calls[2][0] == "r20"


def test_review_check_recovery_searches_all_matching_runs_for_the_app(monkeypatch):
    client = GitHub()
    def api(path, **kwargs):
        assert path == ("repos/acme/lib/commits/" + "a" * 40 + "/check-runs?"
                        "filter=all&check_name=Arondir+Review&app_id=42&per_page=100")
        return 'HTTP/2 200 OK\n\n{"check_runs":[{"id":91}]}'
    monkeypatch.setattr(client, "api", api)
    assert client.review_check_runs("acme/lib", "a" * 40, "Arondir Review", 42) == [{"id": 91}]


def test_cli_runs_manual_review_scan_and_proposal_with_worker_lock(tmp_path, monkeypatch, capsys):
    import fcntl
    import arondir.review_config as config
    cfg = config_file(tmp_path)
    root = tmp_path / "state"
    args = ["--config", str(cfg)]
    monkeypatch.setattr(GitHub, "login", lambda self: "worker")
    monkeypatch.setattr(GitHub, "review_requests", lambda self, owner: [])
    assert cli.main(args + ["reviews"]) == 0
    assert json.loads((root / "public-state/reviews.json").read_text())["enabled"] is True

    def propose(settings, github, path):
        with (root / "worker.lock").open("a") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert path == tmp_path / "policy.toml"
        return "https://github.com/acme/config/pull/2"

    monkeypatch.setattr(config, "propose_reviews", propose)
    assert cli.main(args + ["propose-config", str(tmp_path / "policy.toml")]) == 0
    assert "https://github.com/acme/config/pull/2" in capsys.readouterr().out


def test_idle_review_scans_do_not_bury_worker_activity(tmp_path, monkeypatch):
    cfg = cli.load(config_file(tmp_path))
    root = tmp_path / "state"
    inbox = cli.InboxWorker(root)
    inbox.ensure_dirs()
    monkeypatch.setattr(GitHub, "login", lambda self: "worker")
    searches = []
    monkeypatch.setattr(GitHub, "review_requests", lambda self, owner: searches.append(owner) or [])
    assert cli._run_pass("reviews", cfg, root, inbox=inbox) == 0
    assert cli._run_pass("reviews", cfg, root, inbox=inbox) == 0
    assert searches == ["worker"]
    assert not list((root / "logs").glob("run-*.jsonl"))
    assert cli._run_pass("reviews", cfg, root) == 0
    assert searches == ["worker", "worker"]
    assert len(list((root / "logs").glob("run-*.jsonl"))) == 1


def test_review_diagnostic_links_to_the_saved_failure_trace_only(tmp_path, monkeypatch):
    from arondir.github import GitHubError

    cfg = cli.load(config_file(tmp_path))
    root = tmp_path / "state"
    inbox = cli.InboxWorker(root)
    inbox.ensure_dirs()
    monkeypatch.setattr(GitHub, "login", lambda self: "worker")

    def fail(*args):
        raise GitHubError("private diagnostic detail")

    monkeypatch.setattr(GitHub, "review_requests", fail)
    assert cli._run_pass("reviews", cfg, root, inbox=inbox) == 1
    trace, = (root / "logs").glob("run-*.jsonl")
    run_id = trace.stem.removeprefix("run-")
    with hook_client(root, "hook-secret") as client:
        client.post("/login", data={"password": "admin-only", "next": "/reviews"})
        html = client.get("/reviews").text
        assert f'href="/runs/{run_id}"' in html and "GitHub search failed" in html
        assert "Webhook enabled" in html
        assert "private diagnostic detail" not in html and "hook-secret" not in html
        monkeypatch.setattr(GitHub, "review_requests", lambda *args: [])
        assert cli._run_pass("reviews", cfg, root, inbox=inbox) == 0
        html = client.get("/reviews").text
        assert f'href="/runs/{run_id}"' in html and "No open requests" in html
        assert not re.search(r'href="/runs/(?!' + run_id + r')', html)


def test_command_discovery_searches_open_pr_comments(monkeypatch):
    def gh(args, op, **kwargs):
        assert args[:3] == ["gh", "search", "prs"]
        assert args[args.index("--match")+1] == "comments"
        assert args[args.index("--state")+1] == "open"
        assert '"green-elf"' in args
        return SimpleNamespace(returncode=0, stdout='[{"url":"https://github.com/acme/lib/pull/7"}]')

    client = GitHub()
    monkeypatch.setattr(client, "_run", gh)
    assert client.review_command_pulls("green-elf") == ["https://github.com/acme/lib/pull/7"]


@pytest.mark.parametrize("permission,user_id,allowed", [
    ("admin", 12, True), ("write", 12, True), ("read", 12, False), ("triage", 12, False),
    ("none", 12, False), ("admin", 22, False),
])
def test_review_command_checks_current_write_permission_and_identity(monkeypatch, permission, user_id, allowed):
    def api(path):
        assert path == "repos/acme/lib/collaborators/dev/permission"
        return {"user": {"id": user_id, "login": "dev"}, "permission": permission}

    client = GitHub()
    monkeypatch.setattr(client, "api", api)
    assert client.can_command_review("acme/lib", {"login": "dev", "id": 12}) is allowed


@pytest.mark.parametrize("reaction", ["eyes", "+1"])
def test_review_command_reacts_to_the_conversation_comment(monkeypatch, reaction):
    def api(path, payload, **kwargs):
        assert path == "repos/acme/lib/issues/comments/123/reactions"
        assert payload == {"content": reaction}
        assert kwargs["timeout"] <= 10
        return {"id": 1, "content": reaction}

    client = GitHub()
    monkeypatch.setattr(client, "api", api)
    client.react_to_comment("acme/lib", 123, reaction)


@pytest.mark.parametrize(("status", "created"), [(201, True), (200, False)])
def test_react_to_issue_reports_creation_status(monkeypatch, status, created):
    def api(path, payload, **kwargs):
        assert path == "repos/acme/lib/issues/7/reactions"
        assert payload == {"content": "eyes"}
        assert kwargs["endpoint"] == "review_pr_reaction"
        assert kwargs["include"] is True
        assert kwargs["timeout"] <= 10
        return f"HTTP/2 {status}\r\nContent-Type: application/json\r\n\r\n" + '{"id": 55, "content": "eyes"}'

    client = GitHub()
    monkeypatch.setattr(client, "api", api)
    assert client.react_to_issue("acme/lib", 7, "eyes") == {"id": 55, "created": created}


@pytest.mark.parametrize("body", ["not-json", '{"id": 0}', '{"id": "55"}', '[]'])
def test_react_to_issue_rejects_unexpected_payload(monkeypatch, body):
    client = GitHub()
    monkeypatch.setattr(client, "api", lambda *args, **kwargs: f"HTTP/2 201\n\n{body}")
    with pytest.raises(GitHubError, match="Unexpected GitHub reaction response"):
        client.react_to_issue("acme/lib", 7, "eyes")


def test_delete_issue_reaction_and_list_issue_reactions(monkeypatch):
    calls = []

    def api(path, payload=None, **kwargs):
        calls.append((path, payload, kwargs))
        return None

    client = GitHub()
    monkeypatch.setattr(client, "api", api)
    client.delete_issue_reaction("acme/lib", 7, 55)
    assert len(calls) == 1
    path, payload, kwargs = calls[0]
    assert path == "repos/acme/lib/issues/7/reactions/55"
    assert payload is None
    assert kwargs["method"] == "DELETE"
    assert kwargs["endpoint"] == "review_pr_reaction_delete"
    assert kwargs["timeout"] <= 10

    for bad_id in (0, -1, True, "55", None):
        with pytest.raises(ValueError, match="Invalid GitHub reaction ID"):
            client.delete_issue_reaction("acme/lib", 7, bad_id)

    monkeypatch.setattr(client, "_items", lambda path, **kwargs: (calls.append((path, kwargs)) or [{"id": 55}]))
    assert client.issue_reactions("acme/lib", 7) == [{"id": 55}]
    assert calls[-1] == ("repos/acme/lib/issues/7/reactions", {"endpoint": "issue_reactions", "content": "eyes"})
