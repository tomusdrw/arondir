"""Chat forms, uploads and worker-side drafting on an isolated loopback model."""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.testclient import TestClient

from arondir import cli, dashboard_chat, draft_agent
from arondir.coordination import Store, WORK_TYPES
from arondir.inbox import InboxWorker
from arondir.web import FORM_CSP_HEADER, create_app

ORIGIN = {"Origin": "https://testserver"}


@pytest.fixture
def env(tmp_path):
    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    config = {
        "endpoints": {"default": {"url": "http://127.0.0.1:8080/v1"}},
        "models": {"default": {"endpoint": "default", "model": "local", "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": 900,
        "owner": "worker",
        "data_dir": str(tmp_path),
        "allowed_repos": ["acme/*"],
        "mcp": {"enabled": True},
        "autoresearch": {"max_iterations_limit": 50},
    }
    worker.write_capabilities(config, sorted(WORK_TYPES))
    app = create_app(
        logs_dir=worker.logs_dir, public_state_dir=worker.public_state_dir, inbox_dir=worker.inbox_dir,
        admin_password="password", allowed_hosts={"testserver"},
    )
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        for response in (client.get("/chat"), client.post("/chat"), client.get("/chat/" + "a" * 32),
                         client.get("/tasks/new/pr_review")):
            assert response.status_code == 303 and response.headers["location"].startswith("/login?")
        client.post("/login", data={"password": "password"})
        response = client.get("/chat")
        assert response.status_code == 200 and 'href="/mcp/sessions"' not in response.text
        assert response.headers["content-security-policy"] == FORM_CSP_HEADER
        assert response.headers["cache-control"] == "no-store"
        assert 'enctype="multipart/form-data"' in response.text and "<script" not in response.text
        token = re.search(r'name="_csrf" value="([^"]+)"', response.text)[1]
        yield config, worker, client, token


@pytest.mark.parametrize("kind", ["implementation", "pr_review", "pr_maintenance", "autoresearch"])
def test_new_task_prepares_the_selected_draft_before_queueing(env, kind):
    _, worker, client, _ = env
    path = f"/tasks/new/{kind}"
    assert f'href="{path}"' in client.get("/").text
    response = client.get(path)
    assert response.status_code == 200 and 'aria-current="page">Tasks</a>' in response.text
    assert response.headers["content-security-policy"] == FORM_CSP_HEADER
    assert f'name="job_type" value="{kind}"' in response.text and 'action="/chat"' in response.text
    token = re.search(r'name="_csrf" value="([^"]+)"', response.text)[1]
    target = "pr_url" if kind.startswith("pr_") else "target_repo"
    assert f'name="{target}"' in response.text
    data = {"_csrf": token, "job_type": kind, "draft": "Check <input> validation", target: "no/access"}
    error = client.post("/chat", headers=ORIGIN, data=data)
    assert error.status_code == 400
    assert "Check &lt;input&gt; validation" in error.text and 'value="no/access"' in error.text
    assert error.text.count("<h1>") == 1
    assert 'aria-current="page">Tasks</a>' in error.text and 'class="ui-back" href="/"' in error.text
    data[target] = "https://github.com/acme/app/pull/42" if target == "pr_url" else "acme/app"
    response = client.post("/chat", headers=ORIGIN, data=data)
    assert response.status_code == 303
    draft = response.headers["location"]
    html = client.get(draft).text
    assert "Check &lt;input&gt; validation" in html and 'value="submit"' in html
    if kind == "pr_review":
        assert '<option value="false" selected>Private findings only</option>' in html
    assert not worker.pending_files()
    assert client.post(draft, headers=ORIGIN, data={"_csrf": token, "revision": 1, "action": "submit"}).status_code == 303
    command, = worker.pending_files()
    job = json.loads(command.read_text())
    assert job["payload"]["job_type"] == kind
    if kind == "pr_review":
        assert job["payload"]["publish_review"] is False
    assert f'data-key="mcp:{job["job_id"]}"' in client.get("/").text
    assert "View in Tasks" in client.get(draft).text


def test_task_picker_respects_worker_policy_changes_and_read_only_mode(env):
    config, worker, client, token = env
    config["mcp"]["allow_pr_maintenance"] = False
    config["autoresearch"]["enabled"] = False
    worker.write_capabilities(config, sorted(WORK_TYPES))
    for path in ("/", "/reviews", "/monitoring"):
        page = client.get(path).text
        assert "/tasks/new/implementation" in page and "/tasks/new/pr_review" in page
        assert "/tasks/new/pr_maintenance" not in page and "/tasks/new/autoresearch" not in page
    config["mcp"]["max_scopes"] = ["jobs:read"]
    worker.write_capabilities(config, sorted(WORK_TYPES))
    assert 'id="task-picker"' not in client.get("/", headers={"X-Arondir-Refresh": "1"}).text
    assert client.get("/tasks/new/pr_review").status_code == 400
    data = {"_csrf": token, "job_type": "implementation", "draft": "Fix issue", "target_repo": "acme/app"}
    assert client.post("/chat", headers=ORIGIN, data=data).status_code == 400
    assert not worker.pending_files()


def test_new_task_preserves_text_if_policy_changes_while_writing(env):
    config, worker, client, token = env
    assert client.get("/tasks/new/pr_review").status_code == 200
    config["mcp"]["max_scopes"] = ["jobs:read"]
    worker.write_capabilities(config, sorted(WORK_TYPES))
    url = "https://github.com/acme/app/pull/42"
    data = {"_csrf": token, "job_type": "pr_review", "draft": "Check <input> validation", "pr_url": url}
    response = client.post("/chat", headers=ORIGIN, data=data)
    assert response.status_code == 400
    assert "<h1>PR review</h1>" in response.text and "PR URL" in response.text
    assert "jobs:submit" in response.text and "Unsaved changes" in response.text
    assert "Check &lt;input&gt; validation" in response.text and url in response.text
    assert 'action="/chat"' not in response.text and not worker.pending_files()
    denied = client.post("/chat", headers=ORIGIN, data=data | {"_csrf": "invalid"})
    assert denied.status_code == 403 and "Check &lt;input&gt;" not in denied.text


def test_file_preview_save_stale_tab_and_dispatch(env):
    config, worker, client, token = env
    response = client.post(
        "/chat", headers=ORIGIN, data={"_csrf": token, "job_type": "implementation"},
        files={"spec_file": ("task.md", b"---\ntarget_repo: acme/app\n---\n# Fix </textarea><script>alert()</script>")},
    )
    assert response.status_code == 303
    path = response.headers["location"]
    page = client.get(path).text
    assert "Fix &lt;/textarea&gt;&lt;script&gt;" in page and "<script>" not in page
    assert "http-equiv" not in page and not worker.pending_files()
    assert path in client.get("/chat").text
    data = {"_csrf": token, "revision": "1", "draft": "# Fixed", "action": "save"}
    error = client.post(path, headers=ORIGIN, data=data | {"base_branch": "-bad", "draft": "# Keep <these> edits"})
    assert error.status_code == 400 and "# Keep &lt;these&gt; edits" in error.text
    assert 'value="-bad"' in error.text and 'role="alert"' in error.text
    assert "# Keep" not in client.get(path).text
    assert client.post(path, headers=ORIGIN, data=data).headers["location"] == f"{path}?saved=1"
    saved_page = client.get(f"{path}?saved=1").text
    assert "Draft saved." in saved_page and 'role="status"' in saved_page
    data.update(action="submit")
    conflict = client.post(path, headers=ORIGIN, data=data | {
        "draft": "# Keep <these> edits", "action": "reply", "message": "My idea", "base_branch": "release",
    })
    assert conflict.status_code == 409 and "# Keep &lt;these&gt; edits" in conflict.text
    assert "My idea" in conflict.text and "release" in conflict.text
    assert 'value="submit"' not in conflict.text and 'data-refresh-seconds=' not in conflict.text
    assert "# Keep" not in client.get(path).text
    assert not worker.pending_files()
    data.update(revision="2", draft="# Final edit", base_branch="next")
    assert client.post(path, headers=ORIGIN, data=data).status_code == 303
    page = client.get(path).text
    assert "Queued" in page and "# Final edit" in page and "http-equiv" not in page
    assert client.post(path, headers=ORIGIN, data=data).status_code == 303
    second = client.post(path, headers=ORIGIN, data=data | {"draft": "# Different version"})
    assert second.status_code == 409 and "# Different version" in second.text
    assert client.post(path, headers=ORIGIN, data=data | {"base_branch": "other"}).status_code == 409
    assert len(worker.pending_files()) == 1
    store = Store(config, lambda *_a, **_kw: None)
    assert store.ingest_inbox() == 1
    job = next(store._mcp_jobs())
    assert job.body == "# Final edit" and job.meta["base_branch"] == "next"


def test_unexpected_error_is_redacted_in_page_and_logs(env, monkeypatch, capsys):
    _, _, client, _ = env

    def broken_projection(*args, **kwargs):
        raise KeyError("private task details")

    monkeypatch.setattr(dashboard_chat, "render", broken_projection)
    response = client.get("/chat")
    assert response.status_code == 500 and 'role="alert"' in response.text
    log = capsys.readouterr().err
    assert "KeyError" in log
    assert "private task details" not in response.text + log


def test_model_http_failure_is_actionable_without_recording_the_body(env, capsys):
    config, worker, client, token = env

    class BusyModel(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(429)
            self.end_headers()
            self.wfile.write(b"private provider response")

    with ThreadingHTTPServer(("127.0.0.1", 0), BusyModel) as model:
        config["endpoints"]["default"]["url"] = f"http://127.0.0.1:{model.server_port}/v1"
        config["models"]["default"]["model"] = "test"
        config["task_timeout"] = 5
        server = threading.Thread(target=model.handle_request, daemon=True)
        server.start()
        response = client.post("/chat", headers=ORIGIN, data={
            "_csrf": token, "target_repo": "acme/app", "message": "A private prompt", "spec_file": "Keep me",
        })
        path = response.headers["location"]
        assert draft_agent.process_turn(config)
        server.join(timeout=3)
    log = capsys.readouterr().err
    page = client.get(path).text
    assert "HTTP 429" in log and "HTTP 429" in page and "Keep me" in page
    assert "private prompt" not in log and "private provider response" not in page + log
    assert not worker.pending_files()
    retry = client.post(path, headers=ORIGIN, data={
        "_csrf": token, "revision": "2", "action": "retry",
    })
    assert retry.status_code == 303 and "HTTP 429" not in client.get(path).text


@pytest.mark.parametrize("legacy", [False, True])
def test_retry_in_place_preserves_the_request_without_duplicate_messages(env, monkeypatch, legacy):
    config, worker, client, token = env
    message = "Watch https://github.com/acme/app/pull/42"
    path = client.post("/chat", headers=ORIGIN, data={"_csrf": token, "message": message}).headers["location"]

    def offline(*args, **kwargs):
        raise TimeoutError("private provider response")

    monkeypatch.setattr(draft_agent, "request_json", offline)
    assert draft_agent.process_turn(config)
    if legacy:
        # Older workers wrote only a failed status and the original user message.
        record = next(worker.inbox_dir.glob("conversations/*/*.json"))
        chat = json.loads(record.read_text())
        chat["messages"] = chat["messages"][:1]
        record.write_text(json.dumps(chat))
    page = client.get(path).text
    assert 'value="retry"' in page and 'value="submit"' not in page
    assert "private provider response" not in page
    if not legacy:
        assert "timed out" in page and "chat-agent" in page.partition("</style>")[2]
    fields = {"_csrf": token, "revision": "2", "action": "retry"}
    assert client.post(path, headers=ORIGIN, data=fields | {"message": "Keep me"}).status_code == 400
    assert client.post(path, headers=ORIGIN, data=fields).status_code == 303
    assert client.post(path, headers=ORIGIN, data=fields).status_code == 409
    waiting = client.get(path).text
    assert 'data-refresh-seconds="3"' in waiting and waiting.count(message) == 1
    monkeypatch.setattr(draft_agent, "request_json", lambda *a, **kw: {
        "reply": "Ready", "tasks": [{"title": "Monitor CI", "draft": "Watch checks", "job_type": "pr_maintenance"}],
    })
    assert draft_agent.process_turn(config)
    page = client.get(path).text
    assert "acme/app #42" in page and "Start task" in page
    assert page.count(message) == 1 and 'value="retry"' not in page and "timed out" not in page
    assert client.post(path, headers=ORIGIN, data=fields | {"revision": "4"}).status_code == 409
    assert not worker.pending_files()


def test_reject_unsafe_forms_files_and_disallowed_settings(env):
    config, worker, client, token = env
    fields = {"_csrf": token, "target_repo": "acme/app", "message": "Test"}
    for headers in ({}, {"Origin": "https://different"}, {**ORIGIN, "Host": "bad.test"}):
        assert client.post("/chat", data=fields, headers=headers).status_code == 403
    assert client.post("/chat", data=fields | {"_csrf": ""}, headers=ORIGIN).status_code == 403
    for name, contents, error in (
        ("binary.zip", b"file", 400), ("invalid.md", b"\xff", 400), ("file.md", b"X\0Y", 400),
        ("empty.md", b"", 400), ("large.md", b"x" * 32769, 413), ("huge.md", b"x" * 70000, 413),
    ):
        result = client.post("/chat", data=fields, files={"spec_file": (name, contents)}, headers=ORIGIN)
        assert result.status_code == error and 'role="alert"' in result.text
    result = client.post("/chat", data=fields | {"target_repo": "no/access"}, headers=ORIGIN)
    assert result.status_code == 400
    config["mcp"]["allow_pr_maintenance"] = False
    config["autoresearch"]["enabled"] = False
    worker.write_capabilities(config, sorted(WORK_TYPES))
    page = client.get("/chat").text
    for kind in ("pr_maintenance", "autoresearch"):
        assert f'value="{kind}"' not in page
        result = client.post("/chat", data=fields | {"job_type": kind}, headers=ORIGIN)
        assert result.status_code == 400
    assert not worker.pending_files() and not list(worker.inbox_dir.glob("conversations/**/*.json"))


@pytest.mark.parametrize(("kind", "options", "key"), [
    ("pr_review", {"publish_review": "true"}, "scope"),
    ("pr_maintenance", {"initial_instruction": "Fix CI"}, "context"),
    ("autoresearch", {"max_iterations": "7", "open_pr": "false", "metric_direction": "lower"}, "goal"),
])
def test_dashboard_task_controls(env, kind, options, key):
    config, worker, client, token = env
    data = {"_csrf": token, "job_type": kind, "pr_url": "https://github.com/acme/app/pull/42", "target_repo": "acme/app"}
    response = client.post("/chat", headers=ORIGIN, data=data, files={"spec_file": ("spec.txt", b"Focus here")})
    path = response.headers["location"]
    page = client.get(path).text
    for name in options:
        assert f'name="{name}"' in page
    submission = {"_csrf": token, "revision": "1", "action": "submit", **options}
    if kind == "autoresearch":
        assert client.post(path, headers=ORIGIN, data=submission | {"max_iterations": "51"}).status_code == 400
        assert not worker.pending_files()
    assert client.post(path, headers=ORIGIN, data=submission).status_code == 303
    command = json.loads(worker.pending_files()[0].read_text())
    payload = command["payload"]
    assert payload[key] == "Focus here"
    for name, value in options.items():
        assert str(payload[name]).lower() == value.lower()
    if kind == "pr_review":
        worker.write_job_projection({
            "job_id": command["job_id"], "stage": "reviewed", "pr_url": "javascript:alert()",
            "review_result": {"verdict": "COMMENT", "body": "Summary", "findings": [
                {"path": "app.py", "line": 42, "body": "Handle <script>"},
            ]},
        })
        page = client.get(path).text
        assert "Handle &lt;script&gt;" in page and "app.py" in page and "javascript:" not in page


def test_serve_answers_while_worker_busy_and_never_queues_on_model_request(env, monkeypatch):
    config, worker, client, token = env
    requests = []
    busy = threading.Event()
    stop = threading.Event()

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            reply = {"reply": "Which dates?", "tasks": [], "auto_merge": True, "submit": True}
            if len(requests) == 2:
                reply = {"reply": "I can do both.", "tasks": [
                    dict(job_type="implementation", target_repo="acme/widget", title="Export", draft="Export last week"),
                    dict(job_type="pr_review", title="Review <CSV>", draft="Check escaping", pr_from=1),
                ]}
            data = {"choices": [{"message": {"content": json.dumps(reply)}, "finish_reason": "stop"}]}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    def busy_worker(*args, **kwargs):
        busy.set()
        stop.wait(timeout=10)
        return 0

    monkeypatch.setattr(cli, "_run_pass", busy_worker)
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        config["endpoints"]["default"]["url"] = f"http://127.0.0.1:{model.server_port}/v1"
        config["models"]["default"]["model"] = "test"
        config["task_timeout"] = 5
        server = threading.Thread(target=model.serve_forever, args=(0.05,), daemon=True)
        supervisor = threading.Thread(target=cli.serve, args=(config, worker.data_dir), kwargs={"stop_event": stop})
        server.start()
        supervisor.start()
        try:
            assert busy.wait(timeout=3)
            start = client.get("/chat").text
            for name in ("job_type", "target_repo", "pr_url", "draft"):
                assert f'name="{name}"' not in start
            response = client.post(
                "/chat", headers=ORIGIN,
                data={"_csrf": token, "message": "Export my orders in acme/widget and review the PR"},
            )
            path = response.headers["location"]

            def wait_for_reply():
                deadline = time.monotonic() + 6
                while 'data-refresh-seconds="3"' in (page := client.get(path).text):
                    assert "textarea " not in page.partition("</style>")[2]
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                return page

            page = wait_for_reply()
            assert "Which dates?" in page and 'value="submit"' not in page
            assert not worker.pending_files()
            assert len(requests) == 1
            url, body = requests[0]
            assert url == "/v1/chat/completions" and body["model"] == "test"
            assert "tools" not in body and "Export my orders" in body["messages"][-1]["content"]
            assert "acme/widget" in str(body) and "auto_merge" not in page
            response = client.post(path, headers=ORIGIN, data={
                "_csrf": token, "revision": "2", "action": "reply",
                "message": "Last week",
            })
            assert response.status_code == 303
            page = wait_for_reply()
            assert "Start 2 tasks" in page and "Export last week" in page
            assert "Review &lt;CSV&gt;" in page and "PR from task 1" in page
            assert 'name="draft"' not in page
            assert "Last week" in requests[1][1]["messages"][-1]["content"]
            assert all(payload["reasoning_effort"] == "high" for _, payload in requests)
            assert not worker.pending_files()
            data = {"_csrf": token, "revision": "4", "action": "submit"}
            assert client.post(path, headers=ORIGIN, data=data | {"message": "Unsaved"}).status_code == 400
            assert not worker.pending_files()
            assert client.post(path, headers=ORIGIN, data=data).status_code == 303
            assert client.post(path, headers=ORIGIN, data=data).status_code == 303
            assert len(worker.pending_files()) == 2
            page = client.get(path).text
            assert "Started tasks" in page and "Waiting for earlier tasks" in page
            assert 'name="message"' in page and 'value="submit"' not in page
            assert 'data-refresh-seconds=' not in page
        finally:
            stop.set()
            supervisor.join(timeout=3)
            model.shutdown()
            server.join(timeout=3)



def test_file_alone_starts_a_conversation(env, monkeypatch):
    config, worker, client, token = env
    response = client.post("/chat", headers=ORIGIN, data={"_csrf": token},
                           files={"spec_file": ("task.md", b"# A <private> spec")})
    path = response.headers["location"]
    assert 'data-refresh-seconds="3"' in client.get(path).text
    monkeypatch.setattr(draft_agent, "request_json", lambda *a, **kw: {"reply": "Which repository?"})
    assert draft_agent.process_turn(config)
    page = client.get(path).text
    assert "Which repository?" in page and "A &lt;private&gt; spec" in page
    assert 'name="message"' in page and 'name="job_type"' not in page
    assert not worker.pending_files()


def test_single_task_editor_stays_visible_while_waiting_for_reply(env):
    _, worker, client, token = env
    response = client.post(
        "/chat", headers=ORIGIN,
        data={"_csrf": token, "job_type": "implementation", "target_repo": "acme/app", "draft": "Initial draft"},
    )
    path = response.headers["location"]
    reply = client.post(
        path, headers=ORIGIN,
        data={"_csrf": token, "revision": "1", "action": "reply", "draft": "Edited draft", "message": "Refine it"},
    )
    assert reply.status_code == 303
    waiting = client.get(path).text
    assert 'data-refresh-seconds="3"' in waiting
    assert 'class="chat-layout"' in waiting and "Task draft" in waiting
    assert "Edited draft" in waiting
    assert re.search(r'<textarea id="draft"[^>]*readonly', waiting)
    assert 'name="draft"' not in waiting
    assert re.search(r'name="action" value="save"[^>]*disabled', waiting)
    assert re.search(r'name="action" value="submit"[^>]*disabled', waiting)
    assert "Stop waiting" in waiting and 'name="message"' not in waiting
    assert not worker.pending_files()


def test_multi_task_conversation_keeps_proposed_tasks_visible_while_waiting(env, monkeypatch):
    config, worker, client, token = env
    path = client.post("/chat", headers=ORIGIN, data={"_csrf": token, "message": "Add CSV export in acme/app"}).headers["location"]
    monkeypatch.setattr(draft_agent, "request_json", lambda *a, **kw: {
        "reply": "Ready to start.",
        "tasks": [{"title": "Export CSV", "draft": "Add export", "job_type": "implementation", "target_repo": "acme/app"}],
    })
    assert draft_agent.process_turn(config)
    page = client.get(path).text
    assert "Export CSV" in page and "Start task" in page
    sent = client.post(
        path, headers=ORIGIN,
        data={"_csrf": token, "revision": "2", "action": "reply", "message": "Also add tests"},
    )
    assert sent.status_code == 303
    waiting = client.get(path).text
    assert 'data-refresh-seconds="3"' in waiting
    assert "Proposed tasks" in waiting and "Export CSV" in waiting
    assert re.search(r'name="action" value="submit"[^>]*disabled', waiting)
    assert "Stop waiting" in waiting and 'name="message"' not in waiting
    assert "textarea " not in waiting.partition("</style>")[2]
    assert not worker.pending_files()


def test_stop_waiting_after_reply_landed_redirects_without_error(env, monkeypatch):
    config, _, client, token = env
    path = client.post("/chat", headers=ORIGIN, data={"_csrf": token, "message": "Add CSV export in acme/app"}).headers["location"]
    monkeypatch.setattr(draft_agent, "request_json", lambda *a, **kw: {"reply": "Which branch?"})
    assert draft_agent.process_turn(config)
    stopped = client.post(path, headers=ORIGIN, data={"_csrf": token, "revision": "1", "action": "stop"})
    assert stopped.status_code == 303 and stopped.headers["location"] == path
    assert "Which branch?" in client.get(path).text


def test_stale_stop_waiting_while_newer_turn_waits_returns_conflict(env, monkeypatch):
    config, _, client, token = env
    path = client.post("/chat", headers=ORIGIN, data={"_csrf": token, "message": "First question"}).headers["location"]
    monkeypatch.setattr(draft_agent, "request_json", lambda *a, **kw: {"reply": "First answer"})
    assert draft_agent.process_turn(config)
    # Tab 2 starts a newer waiting turn (revision 2 -> 3)
    newer = client.post(path, headers=ORIGIN, data={"_csrf": token, "revision": "2", "action": "reply", "message": "Newer question"})
    assert newer.status_code == 303
    # Tab 1 submits a stale stop for revision 1 -> must surface 409 and keep newer wait active
    stale = client.post(path, headers=ORIGIN, data={"_csrf": token, "revision": "1", "action": "stop"})
    assert stale.status_code == 409 and 'role="alert"' in stale.text
    waiting = client.get(path).text
    assert 'data-refresh-seconds="3"' in waiting and "Stop waiting" in waiting


def test_chat_header_and_submitted_job_render_pr_and_issue_links(env):
    _, worker, client, token = env
    pr_url = "https://github.com/acme/app/pull/42"
    issue_url = "https://github.com/acme/app/issues/15"
    response = client.post(
        "/chat", headers=ORIGIN,
        data={"_csrf": token, "job_type": "pr_review", "pr_url": pr_url, "draft": "Check it"},
    )
    path = response.headers["location"]
    header_html = client.get(path).text
    assert f'href="{pr_url}"' in header_html and "acme/app #42" in header_html

    impl_resp = client.post(
        "/chat", headers=ORIGIN,
        data={"_csrf": token, "job_type": "implementation", "target_repo": "acme/app", "draft": "Fix bug"},
    )
    impl_path = impl_resp.headers["location"]
    client.post(
        impl_path, headers=ORIGIN,
        data={
            "_csrf": token, "revision": "1", "action": "submit",
            "draft": "Fix bug", "source_issue_url": issue_url,
        },
    )
    command = json.loads(worker.pending_files()[0].read_text())
    worker.write_job_projection({
        "job_id": command["job_id"], "job_type": "implementation", "status": "queued",
        "stage": "queued", "target_repo": "acme/app", "source_issue_url": issue_url,
    })
    impl_html = client.get(impl_path).text
    assert f'href="{issue_url}"' in impl_html and "View issue #15" in impl_html
