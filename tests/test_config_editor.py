"""The editor uses the real specs Git transport, including failures immediately after push."""

import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from arondir import cli, config_editor, coordination, ui
from arondir.config import load, parse
from arondir.config_editor import CONFIG_PATH, ConfigEditor, EditorError
from arondir.config_socket import serve_editor
from arondir.web import FORM_CSP_HEADER, create_app

SPEC = "app/requirements/example.md"


def git(path, *args):
    return subprocess.check_output([
        "git", "-C", str(path), "-c", "user.name=Tests", "-c", "user.email=tests@example.invalid",
        "-c", "core.hooksPath=/dev/null", *args,
    ], text=True).strip()


def publish(writer, file, text):
    git(writer, "pull", "--ff-only", "origin", "live/eu")
    target = writer / file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    git(writer, "add", file)
    git(writer, "commit", "-m", "External edit")
    git(writer, "push", "origin", "live/eu")


@pytest.fixture
def initial(tmp_path):
    remote = tmp_path / "specs.git"
    writer = tmp_path / "writer"
    git(tmp_path, "init", "--bare", "--initial-branch=live/eu", str(remote))
    git(tmp_path, "init", "--initial-branch=live/eu", str(writer))
    git(writer, "remote", "add", "origin", str(remote))
    (writer / "README.md").write_text("Private assignments\n")
    git(writer, "add", "README.md")
    git(writer, "commit", "-m", "Initial queue")
    git(writer, "push", "origin", "live/eu")
    path = tmp_path / "host.toml"
    path.write_text(
        f'owner = "bot"\nallowed_repos = ["ops/*"]\ndata_dir = "{tmp_path / "state"}"\n'
        f'specs_url = "{remote}"\nspecs_branch = "live/eu"\n'
        'endpoints = { default = { url = "http://127.0.0.1:8080/v1" } }\n'
        'models = { default = { endpoint = "default", model = "local" } }\n'
        'routing = { default = "default" }\n'
        'rules_file = "rules.md"\n'
        '# zażółć\ntask_timeout = 90\n'
    )
    path.chmod(0o400)
    (tmp_path / "state").mkdir(mode=0o700)
    instance = ConfigEditor(path, load(path))
    instance.start()
    return instance


@pytest.fixture
def editor(initial):
    text = initial.path.read_text().replace("task_timeout = 90", "task_timeout = 110")
    publish(initial.path.parent / "writer", CONFIG_PATH, text)
    initial.start()
    return initial


def head(editor):
    return git(editor.bootstrap["specs_url"], "rev-parse", "live/eu")


def test_save_apply_reload_and_conflict(editor, tmp_path):
    assert editor.active["task_timeout"] == 110
    assert editor.active["rules_file"] == str(editor.path.parent / "rules.md")
    snapshot = editor.read()
    draft = snapshot["text"].replace("task_timeout = 110", "task_timeout = 120").replace("\n", "\r\n")
    result = editor.save({"text": draft, "revision": snapshot["revision"]})
    assert result["revision"] != snapshot["revision"]
    assert head(editor) == result["head"]
    assert editor.read()["text"] == draft
    assert editor.mirror.read_bytes() == draft.encode()
    assert editor.mirror.stat().st_mode & 0o777 == 0o600
    assert load(editor.path)["task_timeout"] == 90
    assert editor.active["task_timeout"] == 110
    with pytest.raises(EditorError, match="changed"):
        editor.save(snapshot)
    with pytest.raises(EditorError, match="changed"):
        editor.apply(snapshot)
    assert editor.apply(result)["pending"]
    assert editor.active["task_timeout"] == 110
    assert editor.activate()["task_timeout"] == 120
    assert not editor.status()["pending"]
    assert editor.status()["active"] == result["digest"]
    publish(tmp_path / "writer", CONFIG_PATH, draft + "# external edit\r\n")
    assert editor.read()["text"].endswith("# external edit\r\n")


def test_first_click_creates_file_but_deletion_is_not_recreated(initial, tmp_path):
    snapshot = initial.read()
    assert snapshot["initial"]
    assert git(tmp_path / "specs.git", "rev-list", "--count", "HEAD") == "1"
    initial.save(snapshot)
    assert initial.read()["text"] == initial.path.read_text()
    writer = tmp_path / "writer"
    git(writer, "pull", "--ff-only", "origin", "live/eu")
    git(writer, "rm", CONFIG_PATH)
    git(writer, "commit", "-m", "Remove configuration")
    git(writer, "push", "origin", "live/eu")
    with pytest.raises(EditorError, match="removed"):
        initial.start()


def test_read_overlapping_the_first_save_does_not_report_a_deletion(initial, monkeypatch):
    base = initial.read()
    entered, release = threading.Event(), threading.Event()
    read_text = coordination._Git.read_text

    def read_old_head(*args):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return read_text(*args)

    monkeypatch.setattr(coordination._Git, "read_text", read_old_head)
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(initial.read)
        try:
            assert entered.wait(3)
            saved = initial.save(base | {"text": base["text"] + "scan_limit = 7\n"})
        finally:
            release.set()
        assert reading.result(timeout=3)["revision"] in (base["revision"], saved["revision"])


@pytest.mark.parametrize("failure", ["crash", "lost"])
def test_restart_after_commit_and_retry_do_not_duplicate_writes(editor, failure, monkeypatch):
    snapshot = editor.read()
    snapshot["text"] += "# proposed\n"
    write = coordination._Git.write

    def interrupt(*args, **kwargs):
        assert write(*args, **kwargs)
        if failure == "crash":
            raise SystemExit
        raise RuntimeError("lost response")

    monkeypatch.setattr(coordination._Git, "write", interrupt)
    if failure == "crash":
        with pytest.raises(SystemExit):
            editor.save(snapshot)
    else:
        editor.save(snapshot)
    accepted = head(editor)
    restored = ConfigEditor(editor.path, load(editor.path))
    restored.start()
    assert restored.mirror.read_text() == snapshot["text"]
    assert restored.save(snapshot)["revision"] == restored.read()["revision"]
    assert head(editor) == accepted


@pytest.mark.parametrize("file", [CONFIG_PATH, SPEC])
def test_concurrent_push_only_conflicts_for_same_file(editor, tmp_path, file, monkeypatch):
    snapshot = editor.read()
    draft = snapshot | {"text": snapshot["text"] + "# my edit\n"}
    write = coordination._Git.write
    calls = []

    def competing(*args, **kwargs):
        if not calls:
            publish(tmp_path / "writer", file, "# Concurrent update\n")
        calls.append(True)
        return write(*args, **kwargs)

    monkeypatch.setattr(coordination._Git, "write", competing)
    if file == SPEC:
        editor.save(draft)
        assert editor.read()["text"] == draft["text"]
        assert git(tmp_path / "specs.git", "diff", "--name-only", "HEAD~1", "HEAD") == CONFIG_PATH
    else:
        with pytest.raises(EditorError) as error:
            editor.save(draft)
        assert error.value.status == 409
        assert editor.mirror.read_text() == snapshot["text"]
    assert git(tmp_path / "specs.git", "show", f"HEAD:{file}") == "# Concurrent update"


def test_rejected_push_preserves_local_copy(editor, monkeypatch):
    snapshot = editor.read()

    def deny(*args, **kwargs):
        raise RuntimeError("Access denied")

    monkeypatch.setattr(coordination._Git, "write", deny)
    with pytest.raises(EditorError) as error:
        editor.save(snapshot | {"text": snapshot["text"] + "# change\n"})
    assert error.value.status == 502
    assert editor.mirror.read_text() == snapshot["text"]
    assert head(editor) == snapshot["head"]


def test_private_github_specs_and_fixed_source(editor, monkeypatch):
    cfg = editor.bootstrap | {"specs_url": "https://github.com/ops/private.git"}
    instance = ConfigEditor(editor.path, cfg)
    assert instance.source["config_repo"] == "ops/private"
    assert instance.source["config_branch"] == "live/eu"
    assert instance.source["config_path"] == "arondir/config.toml"
    monkeypatch.setattr(config_editor.GitHub, "repository", lambda self, repo: {"full_name": repo, "private": False})
    with pytest.raises(EditorError, match="private GitHub"):
        instance.start()
    with pytest.raises(EditorError, match="specs_url"):
        ConfigEditor(editor.path, cfg | {"specs_url": ""})
    for key in ("specs_branch", "specs_url"):
        with pytest.raises(EditorError, match=key):
            editor.validate(editor.active_text.replace(editor.bootstrap[key], "other"))


def test_github_task_modes_are_editable_but_app_credentials_are_host_settings(editor):
    text = editor.active_text + (
        '[github]\npr_review = "app"\n[github.app]\nid = 42\ninstallation_id = 123\n'
        'private_key_file = "signing.pem"\n'
    )
    instance = ConfigEditor(editor.path, parse(text, editor.path))
    assert instance.validate(text)["github"]["pr_review"] == "app"
    changed = text.replace('pr_review = "app"', 'implementation = "app"')
    assert instance.validate(changed)["github"]["implementation"] == "app"
    for changed in (text.replace("installation_id = 123", "installation_id = 124"),
                    text.replace("signing.pem", "other.pem")):
        with pytest.raises(EditorError, match="github.app"):
            instance.validate(changed)

    multi_text = editor.active_text + (
        '[github]\npr_review = "app"\n[github.app]\nid = 42\n'
        '[github.app.installations]\ntomusdrw = 111\nFluffyLabs = 222\n'
    )
    multi_instance = ConfigEditor(editor.path, parse(multi_text, editor.path))
    assert multi_instance.validate(multi_text.replace("FluffyLabs", "fluffylabs"))["github"]["app"]["installations"] == {
        "tomusdrw": 111, "fluffylabs": 222,
    }
    for changed in (
        multi_text.replace("FluffyLabs = 222", "FluffyLabs = 333"),
        multi_text + "other = 444\n",
    ):
        with pytest.raises(EditorError, match="github.app"):
            multi_instance.validate(changed)


def test_config_editor_checks_privacy_as_the_specs_identity(editor, monkeypatch):
    cfg = editor.bootstrap | {"specs_url": "https://github.com/ops/private.git",
                              "github": {"specs": "app", "app": {"id": 42, "installation_id": 123}}}
    seen = []

    def private_check(client, repo):
        seen.append(client.app)
        return {"full_name": repo, "private": False}

    monkeypatch.setattr(config_editor.GitHub, "repository", private_check)
    with pytest.raises(EditorError, match="private GitHub"):
        ConfigEditor(editor.path, cfg).start()
    assert seen[0].installation_id == 123


@pytest.mark.parametrize("extra", [
    "mystery = 1", "broken = [", "[reviews]\ndelay_seconds = -1", "[mcp]\nenabled = 1",
    "[email]\npassword_env = 'GH_TOKEN'", "[autoresearch]\nmax_iterations_limit = 5",
    "[checks]\n'ops/app' = []", "scan_limit = false", "toolchains = ['../home']",
])
def test_bad_manual_drafts_have_a_location_and_never_reach_git(editor, extra):
    snapshot = editor.read()
    with pytest.raises(EditorError) as error:
        editor.save(snapshot | {"text": snapshot["text"] + extra})
    assert error.value.status == 422
    if extra.startswith(("mystery", "broken", "scan_limit", "[reviews]", "[mcp]")):
        assert error.value.line
    assert head(editor) == snapshot["head"]


def test_invalid_proposal_and_credentials_do_not_get_saved_or_sent(editor, monkeypatch):
    snapshot = editor.read()
    draft = snapshot["text"]
    calls = []

    def invalid(active, messages):
        calls.append(messages)
        return "Updated", draft + "broken = ["

    monkeypatch.setattr(config_editor, "_complete", invalid)
    for secret in ("ghp_" + "X" * 30, "password = 'secret'", "https://user:pass@example.com"):
        with pytest.raises(EditorError, match="credentials"):
            editor.chat.submit(editor, {"message": secret, "text": draft})
        with pytest.raises(EditorError, match="credentials"):
            editor.save({"text": draft + "# " + secret})
    assert calls == []
    assert editor.chat.read()["turns"] == []
    with pytest.raises(EditorError) as exc_info:
        editor.prepare_chat({"messages": [{"role": "user", "content": "change"}], "text": draft})()
    assert len(calls) == config_editor._MAX_CHAT_ATTEMPTS
    for attempt_index in range(1, len(calls)):
        system_prompt = calls[attempt_index][0]["content"]
        assert "Earlier proposals failed validation:" in system_prompt
        assert f"Attempt {attempt_index}:" in system_prompt
        assert "broken = [" not in system_prompt
    message = str(exc_info.value)
    assert f"after {config_editor._MAX_CHAT_ATTEMPTS} attempts" in message
    assert "Your draft is unchanged" in message
    assert head(editor) == snapshot["head"]


def test_assistant_uses_active_endpoint_and_receives_current_draft(editor):
    received = []
    snapshot = editor.read()
    draft = snapshot["text"] + "scan_limit = 0\n"
    proposal = draft.replace("limit = 0", "limit = 5")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            assert not self.headers.get("Authorization")
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            answer = json.dumps({"reply": "Poprawiłem limit.", "text": proposal})
            self.wfile.write(json.dumps({"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        editor.active["endpoints"]["default"]["url"] = f"http://127.0.0.1:{server.server_port}/v1"
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        result = editor.prepare_chat({"messages": [{"role": "user", "content": "Napraw"}],
                                      "text": draft, "repair": True})()
        thread.join(timeout=3)
    assert result["text"] == proposal
    assert received[0]["model"] == "local"
    assert "tools" not in received[0]
    assert "scan_limit" in received[0]["messages"][0]["content"]
    last = json.loads(received[0]["messages"][-1]["content"])
    assert last["draft"] == draft
    assert "scan_limit" in last["validation_error"]
    assert head(editor) == snapshot["head"]


def test_active_worker_reloads_between_passes(editor, monkeypatch):
    calls = []
    stop = threading.Event()
    new = editor.read()
    new["text"] = new["text"].replace("task_timeout = 110\n", "task_timeout = 300\n")

    def record(command, config, *args, **kwargs):
        calls.append((command, config["task_timeout"]))
        if len(calls) == 1:
            editor.apply(editor.save(new))
        if len(calls) == 3:
            stop.set()

    monkeypatch.setattr(cli, "_run_pass", record)
    cli.serve(editor.active, Path(editor.active["data_dir"]), inbox_interval=0.01, stop_event=stop, editor=editor)
    assert calls == [("run", 110), ("monitor", 110), ("run", 300)]


def test_shipped_example_is_editable():
    path = Path(__file__).parent.parent / "config.example.toml"
    assert parse(path.read_text(), path, strict=True) == load(path)


def test_editor_hidden_without_configured_channel_or_auth(tmp_path):
    with TestClient(create_app(logs_dir=tmp_path, admin_password="admin")) as client:
        for path in ("/config", "/api/config", "/api/config/conversation", "/config.js"):
            assert client.get(path).status_code == 404
    with pytest.raises(ValueError, match="admin password"):
        create_app(logs_dir=tmp_path, config_socket=tmp_path / "worker.sock")


def test_web_editor_channel_access_and_save(editor, tmp_path):
    socket = tmp_path / "config-editor/worker.sock"
    app = create_app(logs_dir=tmp_path, admin_password="admin", config_socket=socket)
    with TestClient(app) as client:
        assert client.get("/config", follow_redirects=False).status_code == 303
        assert client.get("/api/config").status_code == 401
        assert client.post("/api/config/save", json={}).status_code == 401
        client.post("/login", data={"password": "admin", "next": "/"})
        assert 'href="/config"' in client.get("/").text
        assert client.get("/api/config").status_code == 503
        with serve_editor(tmp_path, editor):
            page = client.get("/config")
            assert 'id="config-text"' in page.text and 'id="config-agent"' in page.text
            assert page.headers["Content-Security-Policy"] == f"{FORM_CSP_HEADER}; {ui.REFRESH_CSP}"
            assert ui.REFRESH_CSP in client.get("/").headers["Content-Security-Policy"]
            assert client.get("/config.js").status_code == 404
            assert client.get("/config_chat.js").status_code == 404
            schema = client.get("/api/config/schema").json()
            assert schema["properties"]["reviews"]["properties"]["delay_seconds"]["default"] == 1800
            saved = client.get("/api/config")
            assert saved.headers["cache-control"] == "no-store"
            draft = saved.json()
            assert draft["text"] == editor.active_text
            csrf = re.search('name="_csrf" value="([^"]+)"', page.text)[1]
            headers = {"origin": "http://testserver", "x-arondir-csrf": csrf}
            for path in ("/api/config/save", "/api/config/apply", "/api/config/conversation"):
                assert client.post(path, json={}, headers={"origin": "http://testserver"}).status_code == 403
                assert client.post(path, json={}, headers=headers | {"origin": "http://elsewhere"}).status_code == 403
                assert client.post(path, content="x", headers=headers).status_code == 415
            assert client.post("/api/config/save", headers=headers, json={"text": "x" * 525000}).status_code == 413
            invalid = client.post("/api/config/save", headers=headers, json=draft | {"text": "x = ["})
            assert invalid.status_code == 422 and invalid.json()["line"] == 1
            draft["text"] += "# approved\n"
            result = client.post("/api/config/save", headers=headers, json=draft)
            assert result.status_code == 200 and result.json()["head"] == head(editor)
            assert editor.read()["text"] == draft["text"]
            assert not editor.pending
            changed = result.json() | {"text": draft["text"] + "# unsaved\n"}
            assert client.post("/api/config/apply", headers=headers, json=changed).status_code == 409
            assert client.post("/api/config/apply", headers=headers, json=result.json()).json()["pending"]
            editor.activate()
            assert client.get("/api/config/status").json()["active"] == result.json()["digest"]


def test_conversation_survives_reload_and_proposals_remain_drafts(editor, tmp_path, monkeypatch):
    snapshot = editor.read()
    new = snapshot["text"] + "scan_limit = 10\n"
    replies = []

    def respond(config, messages):
        replies.append(messages)
        return ("Test", new) if len(replies) == 1 else ("Explanation", None)

    monkeypatch.setattr(config_editor, "_complete", respond)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    with serve_editor(tmp_path, editor), TestClient(app) as client:
        csrf = re.search('name="_csrf" value="([^"]+)"', client.get("/config").text)[1]
        headers = {"origin": "http://testserver", "x-arondir-csrf": csrf}
        path = "/api/config/conversation"
        data = {"message": "Set the monitor limit", "text": snapshot["text"]}
        assert client.post(path, json=data, headers=headers).status_code == 200

        first = _finished_turn(client)
        assert first["result"]["text"] == new and first["changes"]
        assert client.post(path, json=data, headers=headers).status_code == 409
        assert client.post(path, json=data | {"after": first["id"]}, headers=headers).status_code == 200
        second = _finished_turn(client)
        assert second["result"]["text"] is None
        assert replies[1][1:3] == [{"role": "user", "content": data["message"]}, {"role": "assistant", "content": "Test"}]
        assert head(editor) == snapshot["head"]
        assert client.get(path + "?before=" + str(second["id"])).json()["turns"] == [first]
        assert client.post(path, json={"clear": True, "after": second["id"]}, headers=headers).json()["turns"] == []


def test_deployment_paths_cannot_be_redirected_by_a_draft(editor):
    draft = editor.active_text
    with pytest.raises(EditorError, match="rules_file"):
        editor.validate(draft.replace("rules.md", "/proc/self/environ"))
    assert editor.validate(draft.replace("rules.md", ""))["rules_file"] == ""
    with pytest.raises(EditorError, match="pi_bin"):
        editor.validate(draft + '[autoresearch]\npi_bin = "/tmp/other"\n')


def test_review_rules_dir_cannot_be_redirected_by_a_draft(editor):
    draft = editor.active_text
    assert editor.validate(draft + '[reviews]\nrules_dir = "reviews"\n')["reviews"]["rules_dir"] == str(
        editor.path.parent / "reviews"
    )
    assert editor.validate(draft + '[reviews]\nrules_dir = ""\n')["reviews"]["rules_dir"] == ""
    with pytest.raises(EditorError, match=r"reviews\.rules_dir") as exc_info:
        editor.validate(draft + '[reviews]\nrules_dir = "/etc/reviews"\n')
    assert exc_info.value.status == 422


def test_mirror_failure_after_push_is_recoverable(editor, monkeypatch):
    draft = editor.read()
    draft["text"] += "# approved\n"

    def fail(_text):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(editor, "_store", fail)
        with pytest.raises(EditorError, match="Local copy failed"):
            editor.save(draft)
    accepted = head(editor)
    assert editor.save(draft)["head"] == accepted
    assert editor.mirror.read_text() == draft["text"]


def test_serve_starts_from_the_specs_branch_only_when_enabled(editor, monkeypatch):
    seen = []

    def spy(config, root, **kwargs):
        seen.append((config["task_timeout"], (root / "config-editor/worker.sock").is_socket()))
        return 0

    monkeypatch.setattr(cli, "serve", spy)
    monkeypatch.delenv("ARONDIR_CONFIG_SYNC", raising=False)
    assert cli.main(["--config", str(editor.path), "serve"]) == 0
    monkeypatch.setenv("ARONDIR_CONFIG_SYNC", "1")
    assert cli.main(["--config", str(editor.path), "serve"]) == 0
    assert seen == [(90, False), (110, True)]


@pytest.mark.parametrize("kind", ["oversized", "symlink"])
def test_remote_file_must_be_small_and_regular(initial, tmp_path, kind):
    writer = tmp_path / "writer"
    path = writer / CONFIG_PATH
    path.parent.mkdir()
    if kind == "symlink":
        path.symlink_to("../README.md")
    else:
        path.write_text("#" * 65537)
    git(writer, "add", CONFIG_PATH)
    git(writer, "commit", "-m", "Bad file")
    git(writer, "push", "origin", "live/eu")
    with pytest.raises(EditorError, match="regular UTF-8"):
        initial.start()


def _fields(response):
    return dict(re.findall('type="hidden" name="([^"]+)" value="([^"]*)"', response.text))


def _finished_turn(client):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        turn = client.get("/api/config/conversation").json()["turns"][-1]
        if turn["result"] or turn["error"]:
            return turn
        time.sleep(0.01)
    pytest.fail("The agent did not finish")


def test_stale_tab_merges_onto_the_winning_version_without_publishing(editor, tmp_path, monkeypatch):
    base = editor.active_text
    first = base.replace("task_timeout = 110", "task_timeout = 150")
    second = base + "scan_limit = 7\n"
    merged = first + "scan_limit = 7\n"
    requests = []

    def respond(config, messages):
        requests.append(json.loads(messages[-1]["content"]))
        return "Kept the new timeout and added your limit.", merged

    monkeypatch.setattr(config_editor, "_complete", respond)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        one = _fields(client.get("/config")) | {"action": "save_apply", "text": first}
        two = _fields(client.get("/config")) | {"action": "save_apply", "text": second}
        assert client.post("/config", data=one, headers=headers).status_code == 303
        winner = editor.read()
        conflict = client.post("/config", data=two, headers=headers)
        assert conflict.status_code == 409 and "scan_limit = 7" in conflict.text
        assert _fields(conflict)["revision"] == two["revision"]
        assert 'value="review-1"' in conflict.text and 'data-refresh-seconds=' not in conflict.text
        assert editor.activate()["task_timeout"] == 150
        turn = _finished_turn(client)
        assert requests[0]["base"] == base and requests[0]["draft"] == second and requests[0]["latest"] == first
        assert turn["revision"] == two["revision"] and turn["draft"] == second
        assert turn["result"]["text"] == merged and turn["result"]["revision"] == winner["revision"]
        review = client.post("/config", data=two | {"action": "review-1"}, headers=headers)
        assert review.status_code == 303
        result = client.get(review.headers["location"])
        fragment = client.get(review.headers["location"], headers={"X-Arondir-Refresh": "1"})
        assert fragment.text.startswith("<main>") and "Review merged changes" in fragment.text
        assert _fields(fragment)["revision"] == two["revision"]
        assert _fields(result)["revision"] == two["revision"]
        assert '<ins><span class="config-diff-sign">+</span><span class="toml-key">scan_limit</span> = <span class="toml-num">7</span></ins>' in result.text
        assert '<ins><span class="config-diff-sign">+</span><span class="toml-key">task_timeout</span>' not in result.text
        accept = two | {"action": "use-1"}
        for edit in ({"text": second + "# changed"}, {"revision": winner["revision"]}):
            assert client.post("/config", data=accept | edit, headers=headers).status_code == 409
        chosen = client.post("/config", data=accept, headers=headers)
        assert chosen.status_code == 200 and "task_timeout = 150" in chosen.text and "scan_limit = 7" in chosen.text
        assert _fields(chosen)["revision"] == winner["revision"]
        assert head(editor) == winner["head"] and editor.mirror.read_text() == first and not editor.pending
        saving = _fields(chosen) | {"action": "save_apply", "text": merged}
        assert client.post("/config", data=saving, headers=headers).status_code == 303
        assert editor.read()["text"] == merged
        assert editor.activate()["scan_limit"] == 7


def test_merge_uses_the_original_revision_after_restart_and_rechecks_before_save(initial, tmp_path, monkeypatch):
    original = initial.read()
    draft = original["text"] + "scan_limit = 7\n"
    first = original["text"].replace("task_timeout = 90", "task_timeout = 200")
    initial.save(original | {"text": first})
    editor = ConfigEditor(initial.path, load(initial.path))
    editor.start()
    proposals = []

    def respond(config, messages):
        data = json.loads(messages[-1]["content"])
        proposals.append(data)
        return "Merged", data["latest"] + "scan_limit = 7\n"

    monkeypatch.setattr(config_editor, "_complete", respond)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        form = _fields(client.get("/config")) | {"action": "save_apply", "text": draft, "revision": original["revision"]}
        assert client.post("/config", data=form, headers=headers).status_code == 409
        assert _finished_turn(client)["result"]
        third = first.replace("task_timeout = 200", "task_timeout = 220")
        publish(tmp_path / "writer", CONFIG_PATH, third)
        chosen = client.post("/config", data=form | {"action": "use-1"}, headers=headers)
        assert chosen.status_code == 200
        saving = _fields(chosen) | {"action": "save_apply", "text": first + "scan_limit = 7\n"}
        assert client.post("/config", data=saving, headers=headers).status_code == 409
        assert _finished_turn(client)["result"]["text"] == third + "scan_limit = 7\n"
        assert [p["base"] for p in proposals] == [original["text"], first]
        assert editor.read()["text"] == third and not editor.pending


def test_merge_can_adopt_latest_when_it_already_includes_the_local_edit(editor, tmp_path, monkeypatch):
    draft = editor.active_text.replace("task_timeout = 110", "task_timeout = 150")
    latest = draft + "scan_limit = 7\n"
    monkeypatch.setattr(config_editor, "_complete", lambda *_: ("Your timeout is already in Git.", latest))
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        form = _fields(client.get("/config")) | {"text": draft}
        publish(tmp_path / "writer", CONFIG_PATH, latest)
        winner = editor.read()
        assert client.post("/config", data=form | {"action": "save_apply"}, headers=headers).status_code == 409
        turn = _finished_turn(client)
        assert not turn["error"] and turn["result"]["text"] == latest
        review = client.get(f'/config?merge={turn["id"]}')
        assert "matches the latest file in Git" in review.text
        assert '<ins><span class="config-diff-sign">+</span><span class="toml-key">scan_limit</span> = <span class="toml-num">7</span></ins>' in review.text
        assert _fields(review)["revision"] == form["revision"]
        accepted = client.post("/config", data=form | {"action": f'use-{turn["id"]}'}, headers=headers)
        assert _fields(accepted)["revision"] == winner["revision"]
        assert "scan_limit = 7" in accepted.text and not editor.pending
        saving = _fields(accepted) | {"text": latest, "action": "save_apply"}
        assert client.post("/config", data=saving, headers=headers).status_code == 303
        assert head(editor) == winner["head"] and editor.chat.read()["latest"] == turn["id"]
        assert editor.activate()["scan_limit"] == 7


def test_overlapping_edit_shows_both_values_even_when_proposal_matches_draft(editor, tmp_path, monkeypatch):
    draft = editor.active_text.replace("task_timeout = 110", "task_timeout = 125")
    latest = editor.active_text.replace("task_timeout = 110", "task_timeout = 150")
    monkeypatch.setattr(config_editor, "_complete", lambda *_: ("Use your timeout.", draft))
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        form = _fields(client.get("/config")) | {"text": draft}
        publish(tmp_path / "writer", CONFIG_PATH, latest)
        assert client.post("/config", data=form | {"action": "save_apply"}, headers=headers).status_code == 409
        assert _finished_turn(client)["result"]
        response = client.get("/config?turn=1")
        assert "Both versions changed" in response.text and "<code>task_timeout</code>" in response.text
        assert '<del><span class="config-diff-sign">-</span><span class="toml-key">task_timeout</span> = <span class="toml-num">150</span></del>' in response.text
        assert '<ins><span class="config-diff-sign">+</span><span class="toml-key">task_timeout</span> = <span class="toml-num">125</span></ins>' in response.text
        assert 'value="use-1"' in response.text
        accepted = client.post("/config", data=form | {"action": "use-1"}, headers=headers)
        assert _fields(accepted)["revision"] == editor.read()["revision"] != form["revision"]
        assert editor.read()["text"] == latest and not editor.pending


@pytest.mark.parametrize("bad_proposal", ["revert", "drop", "extra", "credentials", "invalid", "empty"])
def test_unsafe_merge_keeps_recoverable_draft_and_never_queues(editor, tmp_path, monkeypatch, bad_proposal):
    base = editor.active_text
    latest = base + "\n[reviews]\ndelay_seconds = 180\n"
    draft = base + "scan_limit = 5\n"
    merged = draft + "\n[reviews]\ndelay_seconds = 180\n"
    proposal = {
        "revert": draft,
        "drop": latest,
        "extra": merged.replace("task_timeout = 110", "task_timeout = 100"),
        "credentials": merged + "# ghp_" + "X" * 30,
        "invalid": merged + "broken = [",
        "empty": None,
    }[bad_proposal]
    monkeypatch.setattr(config_editor, "_complete", lambda *_: ("Proposed merge", proposal))
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        form = _fields(client.get("/config")) | {"action": "save_apply", "text": draft}
        publish(tmp_path / "writer", CONFIG_PATH, latest)
        assert client.post("/config", data=form, headers=headers).status_code == 409
        assert _finished_turn(client)["error"]
        review = client.post("/config", data=form | {"action": "review-1"}, headers=headers)
        response = client.get(review.headers["location"])
        assert _fields(response)["revision"] == form["revision"]
        assert "scan_limit = 5" in response.text and 'value="use-1"' not in response.text
        assert 'href="/config" target="_blank"' in response.text
        assert "ghp_" not in response.text
        assert editor.read()["text"] == latest and not editor.pending


def test_config_forms_preserve_drafts_until_save_and_apply(editor, tmp_path, monkeypatch):
    draft = editor.active_text + '# <unsafe> & "quotes"\n'
    proposed = draft.replace("task_timeout = 110", "task_timeout = 120")
    release = threading.Event()
    ready = threading.Event()

    def reply(config, messages):
        assert json.loads(messages[-1]["content"])["draft"] == draft
        assert release.wait(5)
        return "<script>reply</script>", proposed

    original_finish = editor.chat._finish

    def finish(*args):
        original_finish(*args)
        ready.set()

    monkeypatch.setattr(editor.chat, "_finish", finish)
    monkeypatch.setattr(config_editor, "_complete", reply)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        base = head(editor)
        page = client.get("/config")
        data = _fields(page) | {"text": draft.replace("\n", "\r\n"), "message": "Change timeout", "action": "ask"}
        headers = {"origin": "http://testserver"}
        assert client.post("/config", data=data).status_code == 403
        assert client.post("/config", data=data | {"_csrf": ""}, headers=headers).status_code == 403
        assert client.post("/config", data=data, headers={"origin": "https://other.invalid"}).status_code == 403
        sent = client.post("/config", data=data, headers=headers)
        assert sent.status_code == 303
        url = sent.headers["location"]
        try:
            assert re.fullmatch(r"/config\?turn=\d+&until=\d+", url)
            progress = client.get(url)
            assert 'data-refresh-seconds="3"' in progress.text and 'id="config-text"' in progress.text
            assert "Waiting for the agent" in progress.text and re.search(r'id="config-send"[^>]*disabled', progress.text)
            assert re.search(r'id="config-text"[^>]*data-preserve-poll', progress.text)
            assert "data-reload-draft" in progress.text
            content = client.get(url, headers={"X-Arondir-Refresh": "1"})
            assert content.text.startswith('<main data-refresh-seconds="3">') and 'id="config-text"' in content.text
            assert 'data-refresh-seconds=' not in client.get(url.split("&")[0]).text
        finally:
            release.set()
        assert ready.wait(5)
        result = client.get(url)
        assert result.status_code == 200 and 'data-refresh-seconds=' not in result.text
        assert not re.search(r'id="config-send"[^>]*disabled', result.text)
        content = client.get(url, headers={"X-Arondir-Refresh": "1"})
        assert content.text.startswith("<main>") and content.text in result.text
        refresh_headers = headers | {"X-Arondir-Refresh": "1"}
        history = client.post("/config", data=data | {"action": "latest"}, headers=refresh_headers)
        assert history.text.startswith("<main>") and "&lt;script&gt;reply&lt;/script&gt;" in history.text
        assert client.post("/config", data=data | {"action": "latest", "_csrf": ""}, headers=refresh_headers).status_code == 403
        assert "&lt;script&gt;reply&lt;/script&gt;" in result.text and "<unsafe>" not in result.text
        assert '<ins><span class="config-diff-sign">+</span><span class="toml-key">task_timeout</span> = <span class="toml-num">120</span></ins>' in result.text
        assert '<del><span class="config-diff-sign">-</span><span class="toml-key">task_timeout</span> = <span class="toml-num">110</span></del>' in result.text
        accept = _fields(result) | {"text": draft, "action": "use-1"}
        stale = client.post("/config", data=accept | {"text": draft + "# newer"}, headers=headers)
        assert stale.status_code == 409 and "# newer" in stale.text
        chosen = client.post("/config", data=accept, headers=headers)
        assert "Proposal copied" in chosen.text
        assert head(editor) == base
        assert 'value="save_apply"' in chosen.text and ">Save &amp; apply</button>" in chosen.text
        assert "Apply to worker" not in chosen.text
        saving = _fields(chosen) | {"text": proposed, "action": "save_apply"}
        valid = client.post("/config", data=saving | {"action": "check"}, headers=headers)
        assert valid.status_code == 200 and '<pre class="config-preview"' in valid.text
        assert '<span class="toml-key">task_timeout</span> = <span class="toml-num">120</span>' in valid.text and "<unsafe>" not in valid.text
        invalid = client.post("/config", data=saving | {"text": "broken = ["}, headers=headers)
        assert invalid.status_code == 422 and "Line 1" in invalid.text and "Ask agent to repair" in invalid.text
        assert '<mark><span class="toml-key">broken</span> = [</mark>' in invalid.text
        assert head(editor) == base and not editor.pending
        applying = client.post("/config", data=saving, headers=headers)
        assert applying.status_code == 303 and editor.pending
        assert re.fullmatch(r"/config\?saved=1&until=\d+", applying.headers["location"])
        assert editor.read()["text"] == proposed and editor.active["task_timeout"] == 110
        progress = client.get(applying.headers["location"])
        assert "Configuration saved to Git." in progress.text and 'data-refresh-seconds="3"' in progress.text
        assert 'id="config-text"' in progress.text and re.search(r'id="config-save"[^>]*disabled', progress.text)
        assert '<details class="config-folded" id="config-folded-1">' in progress.text
        assert client.post("/config", data=saving, headers=headers).status_code == 409
        editor.activate()
        active = client.get(applying.headers["location"])
        assert 'data-refresh-seconds=' not in active.text and "Configuration saved and active." in active.text
        assert not re.search(r'id="config-save"[^>]*disabled', active.text)
        assert '<details class="config-folded" id="config-folded-1">' in active.text
        assert editor.active["task_timeout"] == 120
        publish(tmp_path / "writer", CONFIG_PATH, proposed + "# external\n")
        old_draft = client.get(url)
        assert _fields(old_draft)["revision"] == data["revision"]
        assert client.post("/config", data=_fields(old_draft) | saving, headers=headers).status_code == 409
        assert not editor.pending


def test_save_and_apply_retries_a_saved_change_without_another_commit(initial, tmp_path, monkeypatch):
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    text = initial.active_text.replace('["ops/*"]', '["ops/app", "ops/web"]')

    def fail(_text):
        raise OSError("disk full")

    with serve_editor(tmp_path, initial), TestClient(app, follow_redirects=False) as client:
        data = _fields(client.get("/config")) | {"action": "save_apply", "text": text}
        with monkeypatch.context() as patch:
            patch.setattr(initial, "_store", fail)
            error = client.post("/config", data=data, headers=headers)
        assert error.status_code == 503 and "Saved in Git" in error.text
        assert not initial.pending and initial.active["allowed_repos"] == ["ops/*"]
        saved = initial.read()
        assert saved["text"] == text

        retry = client.post("/config", data=data, headers=headers)
        assert retry.status_code == 303 and initial.pending
        assert head(initial) == saved["head"]
        assert initial.activate()["allowed_repos"] == ["ops/app", "ops/web"]
        assert client.post("/config", data=data, headers=headers).status_code == 303
        assert head(initial) == saved["head"] and not initial.pending


def test_config_form_accepts_urlencoded_64k_toml_and_preserves_line_endings(editor, tmp_path):
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    snapshot = editor.read()
    snapshot["text"] = snapshot["text"].replace("\n", "\r\n")
    editor.save(snapshot)
    with serve_editor(tmp_path, editor), TestClient(app) as client:
        form = _fields(client.get("/config"))
        assert form["eol"] == "crlf"
        text = snapshot["text"] + "#"
        text += "+" * (65536 - len(text.encode()))
        data = form | {"action": "save_apply", "text": text}
        headers = {"origin": "http://testserver"}
        assert client.post("/config", data=data, headers=headers).status_code == 200
        assert editor.read()["text"] == text and editor.pending
        assert client.post("/config", data=data | {"text": "x" * 525000}, headers=headers).status_code == 413


def test_editor_socket_is_private_at_bind_and_restores_umask(tmp_path, monkeypatch):
    import os
    import socketserver

    path = tmp_path / "config-editor/worker.sock"
    bind = socketserver.UnixStreamServer.server_bind
    modes = []

    def observe(server):
        bind(server)
        modes.append(path.stat().st_mode & 0o777)

    monkeypatch.setattr(socketserver.UnixStreamServer, "server_bind", observe)
    previous = os.umask(0)
    try:
        with serve_editor(tmp_path, None):
            assert modes == [0o600]
            assert path.parent.stat().st_mode & 0o777 == 0o700
            assert os.umask(0) == 0
        assert not path.exists()

        def fail(server):
            raise OSError("bind failed")

        monkeypatch.setattr(socketserver.UnixStreamServer, "server_bind", fail)
        with pytest.raises(OSError, match="bind failed"), serve_editor(tmp_path, None):
            pytest.fail("unexpectedly bound")
        assert os.umask(0) == 0
    finally:
        os.umask(previous)


def test_config_pages_can_read_the_same_revision_concurrently(editor, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    snapshot = editor._snapshot

    def slow_first(git, **options):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return snapshot(git, **options)

    monkeypatch.setattr(editor, "_snapshot", slow_first)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    with serve_editor(tmp_path, editor), TestClient(app) as client, ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.get, "/config")
        try:
            assert entered.wait(3)
            second = pool.submit(client.get, "/config").result(timeout=2)
            assert second.status_code == 200 and 'id="config-text"' in second.text
            assert not first.done()
        finally:
            release.set()
        assert _fields(first.result(timeout=3))["revision"] == _fields(second)["revision"]


def test_simultaneous_writers_report_the_new_revision_even_before_activation(editor, tmp_path, monkeypatch):
    draft = editor.read()
    first = draft | {"text": draft["text"] + "scan_limit = 5\n"}
    second = draft | {"text": draft["text"] + "retention_days = 7\n"}
    entered, release = threading.Event(), threading.Event()
    commit = editor._commit

    def slow(*args):
        entered.set()
        assert release.wait(5)
        return commit(*args)

    monkeypatch.setattr(editor, "_commit", slow)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    with serve_editor(tmp_path, editor), TestClient(app) as client, ThreadPoolExecutor(2) as pool:
        headers = {"origin": "http://testserver", "x-arondir-csrf": _fields(client.get("/config"))["_csrf"]}
        saving = pool.submit(editor.save, first, apply=True)
        try:
            assert entered.wait(3)
            other = pool.submit(client.post, "/api/config/save", json=second, headers=headers)
            assert client.get("/api/config").json()["text"] == draft["text"]
        finally:
            release.set()
        saved = saving.result(timeout=3)
        for conflict in (other.result(timeout=3), client.post("/api/config/save", json=second, headers=headers)):
            assert conflict.status_code == 409
            assert conflict.json()["code"] == "stale_revision"
            assert conflict.json()["revision"] == saved["revision"]
        assert head(editor) == saved["head"]
        assert editor.mirror.read_text() == first["text"]
        assert editor.activate()["scan_limit"] == 5


def test_writer_burst_leaves_room_for_config_reads_status_and_chat(editor, tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    commit = editor._commit

    def slow(*args):
        entered.set()
        assert release.wait(10)
        return commit(*args)

    monkeypatch.setattr(editor, "_commit", slow)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    with serve_editor(tmp_path, editor), TestClient(app) as client, ThreadPoolExecutor(12) as pool:
        form = _fields(client.get("/config"))
        headers = {"origin": "http://testserver", "x-arondir-csrf": form["_csrf"]}
        draft = editor.read()
        draft["text"] += "# slow save\n"
        saving = pool.submit(client.post, "/api/config/save", json=draft, headers=headers)
        try:
            assert entered.wait(3)
            # One request may wait for the slow save. The rest must release their socket slots.
            writers = [pool.submit(client.post, "/api/config/apply", json=draft, headers=headers) for _ in range(11)]
            completed = as_completed(writers, timeout=3)
            for _ in range(10):
                assert next(completed).result().status_code == 503
            queued, = [writer for writer in writers if not writer.done()]
            retry = form | {"action": "save_apply", "text": draft["text"] + "# another edit\n"}
            busy = pool.submit(client.post, "/config", data=retry, headers=headers).result(timeout=2)
            assert busy.status_code == 503 and "# another edit" in busy.text
            assert _fields(busy)["revision"] == form["revision"]
            read = pool.submit(client.get, "/api/config")
            status = pool.submit(client.get, "/api/config/status")
            chat = pool.submit(client.get, "/api/config/conversation")
            assert read.result(timeout=2).json()["text"] == editor.active_text
            assert status.result(timeout=2).json()["pending"] is False
            assert chat.result(timeout=2).json()["turns"] == []
            assert not saving.done() and not queued.done()
        finally:
            release.set()
        saved = saving.result(timeout=5)
        conflict = queued.result(timeout=5)
        assert saved.status_code == 200 and conflict.status_code == 409
        assert conflict.json()["revision"] == saved.json()["revision"]
        assert editor.mirror.read_text() == draft["text"]


def test_authenticated_email_and_secret_names_cannot_be_removed_or_redirected(editor):
    email = '''
[email]
enabled = true
from = "worker@example.org"
to = ["ops@example.org"]
host = "mail.example.org"
username = "worker"
password_env = "CUSTOM_SMTP"
resend_api_key_env = "CUSTOM_RESEND"
'''
    text = editor.active_text + email
    deployed = ConfigEditor(editor.path, parse(text, editor.path))
    deployed.validate(text + 'security = "starttls"\nport = 587\n')
    for key in ("username", "password_env", "resend_api_key_env"):
        stripped = re.sub(rf"^{key} = .*\n", "", text, flags=re.M)
        with pytest.raises(EditorError, match=key):
            deployed.validate(stripped)
    for changed in (
        text.replace('username = "worker"', 'username = ""').replace("mail.example.org", "other.example.org"),
        text.replace("mail.example.org", "other.example.org"),
        text + 'security = "tls"\n',
        text + "port = 465\n",
        editor.active_text,
    ):
        with pytest.raises(EditorError, match="email"):
            deployed.validate(changed)
    with pytest.raises(EditorError, match="email"):
        editor.validate(text.replace("CUSTOM_SMTP", "ARONDIR_SMTP_PASSWORD").replace("CUSTOM_RESEND", "RESEND_API_KEY"))


def test_chat_rejects_malformed_or_oversized_context_before_calling_model(editor):
    turn = {"role": "user", "content": "question"}
    for messages in [None, "hello", [], [{}], [None], [turn] * 12,
                     [turn | {"content": 1}], [turn | {"content": "x" * 4001}],
                     [turn | {"role": "system"}], [turn | {"content": "   "}]]:
        with pytest.raises(EditorError) as error:
            editor.prepare_chat({"text": editor.active_text, "messages": messages})
        assert error.value.status == 400
    with pytest.raises(EditorError) as error:
        editor.prepare_chat({"text": editor.active_text})
    assert error.value.status == 400


@pytest.mark.parametrize("failure", ["initial", "metadata", "capabilities", "cleanup", "activate"])
def test_worker_retries_initialization_and_activation_with_backoff(editor, monkeypatch, capsys, failure):
    root = Path(editor.active["data_dir"])
    (root / "public-state").mkdir(exist_ok=True)
    (root / "public-state/reviews.json").write_text("{}")
    snapshot = editor.read()
    new = snapshot | {"text": snapshot["text"].replace("task_timeout = 110", "task_timeout = 230")}
    saved = editor.save(new)
    runs, waits, errors = [], [], []

    class Stop:
        def is_set(self):
            return 230 in runs or len(waits) > 5

        def wait(self, timeout):
            waits.append(timeout)

    def maybe_fail(stage):
        if failure == stage and not errors:
            errors.append(stage)
            raise OSError("transient initialization error")

    def record(command, config, *args, **kwargs):
        if command == "reviews" and config["task_timeout"] == 230:
            maybe_fail("cleanup")
        if command == "run":
            runs.append(config["task_timeout"])
            if len(runs) == 1:
                editor.apply(saved)

    def activate():
        maybe_fail("activate")
        return original_activate()

    def write_caps(self, config, *args, **kwargs):
        if config["task_timeout"] == 230:
            maybe_fail("capabilities")

    original_activate = editor.activate
    monkeypatch.setattr(cli, "_run_pass", record)
    monkeypatch.setattr(editor, "activate", activate)
    monkeypatch.setattr(cli, "write_meta", lambda root, cfg: maybe_fail("initial" if cfg["task_timeout"] == 110 else "metadata"))
    monkeypatch.setattr(cli.InboxWorker, "write_capabilities", write_caps)
    assert cli.serve(editor.active, root, stop_event=Stop(), editor=editor, inbox_interval=0.25) == 0
    assert errors == [failure]
    assert runs == [110, 230] and not editor.pending
    assert waits == pytest.approx([0.25, 0.25], abs=1e-9)
    assert "transient initialization error" in capsys.readouterr().err


def test_task_chat_follows_activated_model_and_permissions(editor, monkeypatch):
    from queue import Queue

    from arondir import draft_agent
    from arondir.conversations import Conversations
    from arondir.inbox import InboxClient

    root = Path(editor.active["data_dir"])
    inbox = InboxClient(root / "inbox", root / "public-state", root / "logs")
    chats = Conversations(inbox, "dashboard")
    seen = Queue()
    stop = threading.Event()

    def respond(profile, messages, **kwargs):
        seen.put((profile.model, editor.active["mcp"]["allow_pr_maintenance"]))
        return {"reply": "Updated", "tasks": []}

    def activate(text):
        editor.apply(editor.save({**editor.read(), "text": text}))
        deadline = time.monotonic() + 5
        while editor.pending:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    monkeypatch.setattr(cli, "_run_pass", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(draft_agent, "request_json", respond)
    supervisor = threading.Thread(
        target=cli.serve, args=(editor.active, root),
        kwargs={"editor": editor, "stop_event": stop, "inbox_interval": 0.02},
    )
    supervisor.start()
    try:
        # Initially disabled. An operator can enable drafting without a process restart.
        enabled = editor.active_text + "\n[mcp]\nenabled = true\n"
        activate(enabled)
        chats.start(target="ops/app", message="First task")
        assert seen.get(timeout=4) == ("local", True)
        activate(enabled.replace('model = "local"', 'model = "updated"') + "allow_pr_maintenance = false\n")
        chats.start(target="ops/app", message="Second task")
        assert seen.get(timeout=4) == ("updated", False)
        with pytest.raises(ValueError, match="disabled"):
            chats.start("handover", "https://github.com/ops/app/pull/42")
    finally:
        stop.set()
        supervisor.join(timeout=3)
    assert not supervisor.is_alive()


def test_config_save_folds_completed_chat_turns_keeps_new_and_inflight_and_resets_on_clear(
    editor, tmp_path, monkeypatch,
):
    release = threading.Event()
    started = threading.Event()
    calls = 0

    def respond(config, messages):
        nonlocal calls
        calls += 1
        if calls == 3:
            started.set()
            assert release.wait(5)
        return f"Reply {calls}", None

    monkeypatch.setattr(config_editor, "_complete", respond)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        page = client.get("/config")
        form = _fields(page)
        # First turn before save
        sent = client.post("/config", data=form | {"text": editor.active_text, "message": "First question", "action": "ask"},
                           headers=headers)
        assert sent.status_code == 303
        first = _finished_turn(client)
        # Save without activation needed (identical to active text)
        saved_resp = client.post("/config", data=form | {"text": editor.active_text, "action": "save_apply"}, headers=headers)
        assert saved_resp.status_code == 303 and saved_resp.headers["location"] == "/config?saved=1"
        saved_page = client.get("/config?saved=1")
        assert 'data-refresh-seconds=' not in saved_page.text
        assert "Configuration saved and active." in saved_page.text
        assert f'<details class="config-folded" id="config-folded-{first["id"]}">' in saved_page.text
        # Second turn after save stays unfolded below Previous conversation (chronological)
        after_first = _fields(saved_page)
        sent2 = client.post("/config", data=after_first | {"text": editor.active_text, "message": "Second question", "action": "ask"},
                           headers=headers)
        assert sent2.status_code == 303
        second = _finished_turn(client)
        mixed = client.get("/config")
        assert mixed.text.index(f'id="config-folded-{first["id"]}"') < mixed.text.index("First question")
        assert mixed.text.index("First question") < mixed.text.index("Second question")
        # Third turn stays in-flight while saving; save folds only finished turns (through second)
        after_second = _fields(mixed)
        sent3 = client.post("/config", data=after_second | {"text": editor.active_text, "message": "Third inflight", "action": "ask"},
                            headers=headers)
        assert sent3.status_code == 303
        assert started.wait(5)
        try:
            saved_during = client.post("/config", data=after_second | {"text": editor.active_text, "action": "save_apply"},
                                       headers=headers)
            assert saved_during.status_code == 303
            assert re.fullmatch(r"/config\?saved=1&until=\d+", saved_during.headers["location"])
            during_page = client.get(saved_during.headers["location"])
            assert 'data-refresh-seconds="3"' in during_page.text
            assert f'<details class="config-folded" id="config-folded-{second["id"]}">' in during_page.text
            assert during_page.text.index(f'id="config-folded-{second["id"]}"') < during_page.text.index("Third inflight")
            assert "Waiting for the agent" in during_page.text
            # Also check /config?turn=3&until=... shows both inline waiting and folded prior turns
            turn_page = client.get(sent3.headers["location"])
            assert 'id="config-text"' in turn_page.text and 'data-refresh-seconds="3"' in turn_page.text
            assert turn_page.text.index(f'id="config-folded-{second["id"]}"') < turn_page.text.index("Third inflight")
        finally:
            release.set()
        _finished_turn(client)
        assert 'data-refresh-seconds=' not in client.get(saved_during.headers["location"]).text
        # Save requiring activation + finished chat turn still polls until editor.activate()
        new_text = editor.active_text.replace("task_timeout = 110", "task_timeout = 125")
        pending_save = client.post("/config", data=_fields(during_page) | {"text": new_text, "action": "save_apply"},
                                   headers=headers)
        assert pending_save.status_code == 303
        assert re.fullmatch(r"/config\?saved=1&until=\d+", pending_save.headers["location"])
        assert 'data-refresh-seconds="3"' in client.get(pending_save.headers["location"]).text
        editor.activate()
        assert 'data-refresh-seconds=' not in client.get(pending_save.headers["location"]).text
        # Clear resets folded_through marker as well
        cleared = client.post("/config", data=_fields(client.get("/config")) | {"text": editor.active_text, "action": "clear"},
                              headers=headers)
        assert cleared.status_code == 200
        state = client.get("/api/config/conversation").json()
        assert state["turns"] == [] and state["folded_through"] == 0 and state["latest"] == 0


def test_pending_merge_stays_on_editor_and_transitions_to_review(editor, tmp_path, monkeypatch):
    base = editor.active_text
    latest = base.replace("task_timeout = 110", "task_timeout = 150")
    draft = base + "scan_limit = 7\n"
    merged = latest + "scan_limit = 7\n"
    started, release = threading.Event(), threading.Event()

    def respond(config, messages):
        started.set()
        assert release.wait(5)
        return "Merged cleanly.", merged

    monkeypatch.setattr(config_editor, "_complete", respond)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        form = _fields(client.get("/config")) | {"text": draft, "action": "save_apply"}
        publish(tmp_path / "writer", CONFIG_PATH, latest)
        conflict = client.post("/config", data=form, headers=headers)
        assert conflict.status_code == 409
        assert started.wait(5)
        try:
            review = client.post("/config", data=form | {"action": "review-1"}, headers=headers)
            assert review.status_code == 303
            pending = client.get(review.headers["location"])
            assert pending.status_code == 200 and 'data-refresh-seconds="3"' in pending.text
            assert 'id="config-text"' in pending.text and "scan_limit = 7" in pending.text
            assert "Merging your edits." in pending.text and "This updates automatically." in pending.text
            assert re.search(r'id="config-save"[^>]*disabled', pending.text)
            assert re.search(r'id="config-send"[^>]*disabled', pending.text)
            assert _fields(pending)["revision"] == form["revision"]
        finally:
            release.set()
        _finished_turn(client)
        ready = client.get(review.headers["location"])
        assert 'data-refresh-seconds=' not in ready.text
        assert "Review merged changes" in ready.text
        assert '<ins><span class="config-diff-sign">+</span><span class="toml-key">scan_limit</span> = <span class="toml-num">7</span></ins>' in ready.text


def test_saved_config_polling_uses_local_snapshot_without_git_fetches(editor, tmp_path, monkeypatch):
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    updated = editor.active_text.replace("task_timeout = 110", "task_timeout = 140")
    repo_calls = []
    original_repo = editor._repository

    def counted_repo():
        repo_calls.append(True)
        return original_repo()

    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        form = _fields(client.get("/config"))
        saved = client.post("/config", data=form | {"text": updated, "action": "save_apply"}, headers=headers)
        assert saved.status_code == 303
        url = saved.headers["location"]
        monkeypatch.setattr(editor, "_repository", counted_repo)
        # Both full GET and refresh fragment while pending must skip Git completely
        pending_page = client.get(url)
        pending_frag = client.get(url, headers={"X-Arondir-Refresh": "1"})
        assert pending_page.status_code == 200 and 'data-refresh-seconds="3"' in pending_page.text
        assert "Configuration saved to Git." in pending_page.text and "task_timeout = 140" in pending_page.text
        assert pending_frag.status_code == 200 and 'data-refresh-seconds="3"' in pending_frag.text
        assert repo_calls == []
        # After activation, polling saved=1 still skips Git
        editor.activate()
        active_page = client.get(url)
        active_frag = client.get(url, headers={"X-Arondir-Refresh": "1"})
        assert active_page.status_code == 200 and 'data-refresh-seconds=' not in active_page.text
        assert "Configuration saved and active." in active_page.text
        assert active_frag.status_code == 200 and 'data-refresh-seconds=' not in active_frag.text
        assert repo_calls == []
        # Explicit Reload file (plain GET /config) still fetches Git
        reloaded = client.get("/config")
        assert reloaded.status_code == 200 and "task_timeout = 140" in reloaded.text
        assert len(repo_calls) == 1


def test_endpoints_pinned_to_bootstrap_while_models_and_routing_are_editable(tmp_path, monkeypatch):
    remote = tmp_path / "specs.git"
    writer = tmp_path / "writer"
    git(tmp_path, "init", "--bare", "--initial-branch=live/eu", str(remote))
    git(tmp_path, "init", "--initial-branch=live/eu", str(writer))
    git(writer, "remote", "add", "origin", str(remote))
    (writer / "README.md").write_text("Private assignments\n")
    git(writer, "add", "README.md")
    git(writer, "commit", "-m", "Initial queue")
    git(writer, "push", "origin", "live/eu")

    monkeypatch.setenv("CUSTOM_OR_CRED", "or-top-secret-42")
    host_text = f"""\
owner = "bot"
allowed_repos = ["ops/*"]
data_dir = "{tmp_path / "state"}"
specs_url = "{remote}"
specs_branch = "live/eu"

[endpoints.local]
url = "http://127.0.0.1:8080/v1"

[endpoints.openrouter]
url = "https://openrouter.ai/api/v1"
api_key_env = "CUSTOM_OR_CRED"

[models.local-coder]
endpoint = "local"
model = "qwen3-coder"
reasoning_effort = "high"

[routing]
default = "local-coder"
"""
    path = tmp_path / "host.toml"
    path.write_text(host_text, encoding="utf-8")
    (tmp_path / "state").mkdir(mode=0o700)
    ed = ConfigEditor(path, load(path))
    ed.start()

    # Adding a new model label on an existing host endpoint and routing pr_review to it succeeds.
    added_model = host_text + """
[models.or-fast]
endpoint = "openrouter"
model = "anthropic/claude-haiku-4.5"
reasoning_effort = "low"
timeout = 180
"""
    added_model = added_model.replace(
        '[routing]\ndefault = "local-coder"',
        '[routing]\ndefault = "local-coder"\npr_review = "or-fast"',
    )
    validated = ed.validate(added_model)
    assert validated["routing"]["pr_review"] == "or-fast"

    # Modifying an endpoint URL or api_key_env is rejected.
    hijacked = host_text.replace("https://openrouter.ai/api/v1", "https://evil.example/v1")
    with pytest.raises(EditorError, match="endpoints must match the deployment"):
        ed.validate(hijacked)

    # Adding an undeployed endpoint is rejected.
    extra_ep = host_text + '\n[endpoints.rogue]\nurl = "https://rogue.example/v1"\n'
    with pytest.raises(EditorError, match="endpoints must match the deployment"):
        ed.validate(extra_ep)

    # Pasting the secret value from api_key_env into TOML is rejected.
    with pytest.raises(EditorError, match="Remove credentials"):
        ed.validate(host_text + "\n# or-top-secret-42\n")


def test_config_editor_auto_migrates_legacy_git_config_on_start(tmp_path):
    remote = tmp_path / "specs.git"
    writer = tmp_path / "writer"
    git(tmp_path, "init", "--bare", "--initial-branch=live/eu", str(remote))
    git(tmp_path, "init", "--initial-branch=live/eu", str(writer))
    git(writer, "remote", "add", "origin", str(remote))
    legacy_text = (
        f'owner = "bot"\nallowed_repos = ["ops/*"]\ndata_dir = "{tmp_path / "state"}"\n'
        f'specs_url = "{remote}"\nspecs_branch = "live/eu"\n'
        'endpoint = "http://127.0.0.1:8080/v1"\nmodel = "local"\nreasoning_effort = "medium"\n'
        'task_timeout = 110\n'
    )
    (writer / CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    (writer / CONFIG_PATH).write_text(legacy_text, encoding="utf-8")
    git(writer, "add", CONFIG_PATH)
    git(writer, "commit", "-m", "Legacy config")
    git(writer, "push", "origin", "live/eu")

    host_path = tmp_path / "host.toml"
    host_path.write_text(legacy_text.replace("task_timeout = 110", "task_timeout = 90"), encoding="utf-8")
    (tmp_path / "state").mkdir(mode=0o700)
    bootstrap = load(host_path)

    # persist=False migrates in memory without pushing to Git.
    before_head = git(remote, "rev-parse", "live/eu")
    ed_readonly = ConfigEditor(host_path, bootstrap)
    active_ro = ed_readonly.start(persist=False)
    assert active_ro["models"]["default"]["model"] == "local"
    assert active_ro["models"]["default"]["reasoning_effort"] == "medium"
    assert git(remote, "rev-parse", "live/eu") == before_head

    # persist=True commits the migrated config to Git and writes the mirror.
    ed = ConfigEditor(host_path, bootstrap)
    active = ed.start(persist=True)
    assert active["models"]["default"]["model"] == "local"
    assert git(remote, "rev-parse", "live/eu") != before_head
    assert "[endpoints.default]" in ed.mirror.read_text(encoding="utf-8")
    assert "[endpoints.default]" in ed.read()["text"]


def test_config_editor_auto_migrates_pr_maintenance_on_start(tmp_path):
    remote = tmp_path / "specs.git"
    writer = tmp_path / "writer"
    git(tmp_path, "init", "--bare", "--initial-branch=live/eu", str(remote))
    git(tmp_path, "init", "--initial-branch=live/eu", str(writer))
    git(writer, "remote", "add", "origin", str(remote))
    old_text = (
        f'owner = "bot"\nallowed_repos = ["ops/*"]\ndata_dir = "{tmp_path / "state"}"\n'
        f'specs_url = "{remote}"\nspecs_branch = "live/eu"\n'
        'endpoints = { default = { url = "http://127.0.0.1:8080/v1" } }\n'
        'models = { default = { endpoint = "default", model = "local" } }\n'
        'routing = { default = "default" }\n'
        'trusted_review_bots = ["wp-kodus[bot]"]\nmonitor_limit = 3\n'
    )
    (writer / CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    (writer / CONFIG_PATH).write_text(old_text, encoding="utf-8")
    git(writer, "add", CONFIG_PATH)
    git(writer, "commit", "-m", "Old config")
    git(writer, "push", "origin", "live/eu")
    host_path = tmp_path / "host.toml"
    host_path.write_text(old_text, encoding="utf-8")
    (tmp_path / "state").mkdir(mode=0o700)
    before_head = git(remote, "rev-parse", "live/eu")
    active = ConfigEditor(host_path, load(host_path)).start(persist=True)
    assert active["pr_maintenance"]["trusted_review_bots"] == ["wp-kodus[bot]"]
    assert active["scan_limit"] == 3
    assert git(remote, "rev-parse", "live/eu") != before_head
    assert "[pr_maintenance]" in git(remote, "show", f"live/eu:{CONFIG_PATH}")


def test_chat_self_corrects_on_host_only_github_app_edit(editor, monkeypatch):
    app_text = editor.active_text + (
        '\n[github]\npr_review = "app"\n[github.app]\nid = 42\ninstallation_id = 123\n'
    )
    app_editor = ConfigEditor(editor.path, parse(app_text, editor.path))
    calls = []

    def respond(active, messages):
        calls.append(messages)
        if len(calls) == 1:
            return (
                "Added installation.",
                app_text + "\n[github.app.installations]\nfluffylabs = 200343787\n",
            )
        return (
            "Update [github.app.installations] in the host config.toml and restart the worker.",
            app_text,
        )

    monkeypatch.setattr(config_editor, "_complete", respond)
    result = app_editor.prepare_chat(
        {"messages": [{"role": "user", "content": "Add fluffylabs = 200343787"}], "text": app_text}
    )()
    assert len(calls) == 2
    retry_system = calls[1][0]["content"]
    assert re.search(r"Attempt 1: Line \d+: github\.app must match the deployment", retry_system)
    assert "200343787" not in retry_system
    assert result["text"] is None
    assert "host config.toml" in result["reply"]


def test_chat_exhausted_deployment_lock_error_gives_actionable_guidance(editor, monkeypatch):
    app_text = editor.active_text + (
        '\n[github]\npr_review = "app"\n[github.app]\nid = 42\ninstallation_id = 123\n'
    )
    app_editor = ConfigEditor(editor.path, parse(app_text, editor.path))
    calls = []

    def always_bad(active, messages):
        calls.append(messages)
        return (
            "Added installation.",
            app_text + "\n[github.app.installations]\nfluffylabs = 200343787\n",
        )

    monkeypatch.setattr(config_editor, "_complete", always_bad)
    with pytest.raises(EditorError) as exc_info:
        app_editor.prepare_chat(
            {"messages": [{"role": "user", "content": "Add fluffylabs"}], "text": app_text}
        )()
    assert len(calls) == config_editor._MAX_CHAT_ATTEMPTS
    assert exc_info.value.status == 422
    msg = str(exc_info.value)
    assert "github.app must match the deployment" in msg
    assert "host config.toml" in msg
    assert "arondir/config.toml" in msg
    assert "restart the worker" in msg
    assert ".." not in msg


def test_chat_does_not_retry_transport_or_http_errors(editor, monkeypatch):
    calls = []

    def fail(active, messages):
        calls.append(messages)
        raise EditorError(502, "The local model returned HTTP 503.")

    monkeypatch.setattr(config_editor, "_complete", fail)
    with pytest.raises(EditorError, match="HTTP 503") as exc_info:
        editor.prepare_chat(
            {"messages": [{"role": "user", "content": "Change limit"}], "text": editor.active_text}
        )()
    assert exc_info.value.status == 502
    assert len(calls) == 1


def test_failed_chat_turn_is_preserved_in_followup_history(editor, monkeypatch):
    draft = editor.active_text
    calls = []

    def respond(active, messages):
        calls.append(messages)
        if len(calls) <= config_editor._MAX_CHAT_ATTEMPTS:
            return "Bad edit", draft + "broken = ["
        return "Got it, previous edit failed.", None

    monkeypatch.setattr(config_editor, "_complete", respond)
    editor.chat.submit(editor, {"message": "Break something", "text": draft})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        turn = editor.chat.read()["turns"][-1]
        if turn["result"] or turn["error"]:
            break
        time.sleep(0.01)
    assert turn["error"]

    editor.chat.submit(editor, {"message": "Why did that fail?", "text": draft, "after": turn["id"]})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        second = editor.chat.read()["turns"][-1]
        if second["id"] != turn["id"] and (second["result"] or second["error"]):
            break
        time.sleep(0.01)
    assert second["result"] and not second["error"]
    followup_history = calls[-1][1:-1]
    assert followup_history[0] == {"role": "user", "content": "Break something"}
    assert followup_history[1]["role"] == "assistant"
    assert followup_history[1]["content"].startswith("[Previous attempt failed:")
    assert "couldn't produce a valid configuration proposal" in followup_history[1]["content"]


def test_dashboard_config_retry_button_and_merge_exclusion(editor, tmp_path, monkeypatch):
    from arondir.config_chat import MERGE_MESSAGE

    draft = editor.active_text
    calls = []
    started = threading.Event()
    release = threading.Event()

    def respond(active, messages):
        calls.append(messages)
        if len(calls) <= config_editor._MAX_CHAT_ATTEMPTS:
            return "Invalid", draft + "broken = ["
        if len(calls) == config_editor._MAX_CHAT_ATTEMPTS + 1:
            started.set()
            assert release.wait(5)
            return "Worked on retry.", None
        return "Merged", None

    monkeypatch.setattr(config_editor, "_complete", respond)
    app = create_app(logs_dir=tmp_path, config_socket=tmp_path / "config-editor/worker.sock", config_trust_proxy=True)
    headers = {"origin": "http://testserver"}
    with serve_editor(tmp_path, editor), TestClient(app, follow_redirects=False) as client:
        form = _fields(client.get("/config"))
        sent = client.post(
            "/config",
            data=form | {"text": draft, "message": "Set review delay", "action": "ask"},
            headers=headers,
        )
        assert sent.status_code == 303
        first = _finished_turn(client)
        assert first["error"]

        page = client.get("/config")
        assert 'class="banner error config-turn-error"' in page.text
        assert f'value="retry-{first["id"]}"' in page.text
        assert ">Try again</button>" in page.text

        bad_retry = client.post(
            "/config",
            data=_fields(page) | {"text": draft, "action": "retry-abc"},
            headers=headers,
        )
        assert bad_retry.status_code == 400

        retried = client.post(
            "/config",
            data=_fields(page) | {"text": draft, "action": f'retry-{first["id"]}'},
            headers=headers,
        )
        assert retried.status_code == 303
        assert started.wait(5)
        try:
            busy_page = client.get(retried.headers["location"])
            assert "value=\"retry-" not in busy_page.text
        finally:
            release.set()
        second = _finished_turn(client)
        assert second["id"] != first["id"]
        assert second["message"] == "Set review delay"
        assert second["result"]["reply"] == "Worked on retry."
        done_page = client.get("/config")
        assert "value=\"retry-" not in done_page.text

        # Failed merge turns must never expose Try again.
        latest = draft.replace("task_timeout = 110", "task_timeout = 150")
        publish(tmp_path / "writer", CONFIG_PATH, latest)
        conflict = client.post(
            "/config",
            data=_fields(done_page) | {"text": draft + "scan_limit = 7\n", "action": "save_apply"},
            headers=headers,
        )
        assert conflict.status_code == 409
        merge_turn = _finished_turn(client)
        assert merge_turn["message"] == MERGE_MESSAGE and merge_turn["error"]
        merge_page = client.get("/config")
        assert f'value="retry-{merge_turn["id"]}"' not in merge_page.text
        denied = client.post(
            "/config",
            data=_fields(merge_page) | {"text": draft + "scan_limit = 7\n", "action": f'retry-{merge_turn["id"]}'},
            headers=headers,
        )
        assert denied.status_code == 409


def test_schema_marks_github_app_fields_host_only():
    from arondir.config_schema import SCHEMA

    app_schema = SCHEMA["properties"]["github"]["properties"]["app"]
    assert "host" in app_schema["description"].lower()
    assert "set on the host" in app_schema["properties"]["id"]["description"].lower()
    assert "set on the host" in app_schema["properties"]["installation_id"]["description"].lower()
    assert "set on the host" in app_schema["properties"]["installations"]["description"].lower()
    assert "set on the host" in app_schema["properties"]["installations"]["additionalProperties"]["description"].lower()
    assert "set on the host" in app_schema["properties"]["private_key_file"]["description"].lower()


def test_chat_retry_bounds_each_attempt_to_remaining_budget(editor, monkeypatch):
    draft = editor.active_text
    now = [100.0]
    seen_limits = []

    def fake_request_json(profile, messages, *, timeout_limit, max_bytes, retry_format=False):
        seen_limits.append(timeout_limit)
        if len(seen_limits) == 1:
            now[0] += 600.0
            return {"reply": "Invalid", "text": draft + "broken = ["}
        return {"reply": "Fixed", "text": draft}

    monkeypatch.setattr(config_editor, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(config_editor, "request_json", fake_request_json)
    result = editor.prepare_chat(
        {"messages": [{"role": "user", "content": "Fix config"}], "text": draft}
    )()
    assert seen_limits == [900, 300]
    assert result == {"reply": "Fixed", "text": None}

    # If the first attempt exhausts the whole budget, do not start a second call.
    now[0] = 200.0
    seen_limits.clear()

    def slow_invalid(profile, messages, *, timeout_limit, max_bytes, retry_format=False):
        seen_limits.append(timeout_limit)
        now[0] += 901.0
        return {"reply": "Invalid", "text": draft + "broken = ["}

    monkeypatch.setattr(config_editor, "request_json", slow_invalid)
    with pytest.raises(EditorError) as exc_info:
        editor.prepare_chat(
            {"messages": [{"role": "user", "content": "Fix config"}], "text": draft}
        )()
    assert seen_limits == [900]
    assert "after 1 attempt" in str(exc_info.value)


def test_repair_without_proposal_fails_fast_without_retrying(editor, monkeypatch):
    draft = editor.active_text + "scan_limit = 0\n"
    calls = []

    def respond(active, messages):
        calls.append(messages)
        return "Need more info", None

    monkeypatch.setattr(config_editor, "_complete", respond)
    with pytest.raises(EditorError) as exc_info:
        editor.prepare_chat(
            {"messages": [{"role": "user", "content": "Repair"}], "text": draft, "repair": True}
        )()
    assert exc_info.value.status == 502
    assert str(exc_info.value) == "The model did not return a repaired draft."
    assert len(calls) == 1


def test_repair_accepts_null_proposal_explanation_for_host_only_lock(editor, monkeypatch):
    app_text = editor.active_text + (
        '\n[github]\npr_review = "app"\n[github.app]\nid = 42\ninstallation_id = 123\n'
    )
    app_editor = ConfigEditor(editor.path, parse(app_text, editor.path))
    locked_draft = app_text + "\n[github.app.installations]\nfluffylabs = 200343787\n"

    calls = []

    def direct_explanation(active, messages):
        calls.append(messages)
        return "Update host config.toml and reload.", None

    monkeypatch.setattr(config_editor, "_complete", direct_explanation)
    result = app_editor.prepare_chat(
        {"messages": [{"role": "user", "content": "Repair"}], "text": locked_draft, "repair": True}
    )()
    assert len(calls) == 1
    assert result == {"reply": "Update host config.toml and reload.", "text": None}

    calls.clear()

    def retry_then_null(active, messages):
        calls.append(messages)
        if len(calls) == 1:
            return "Unchanged", locked_draft
        return "Update host config.toml.", None

    monkeypatch.setattr(config_editor, "_complete", retry_then_null)
    result = app_editor.prepare_chat(
        {"messages": [{"role": "user", "content": "Repair"}], "text": locked_draft, "repair": True}
    )()
    assert len(calls) == 2
    assert result == {"reply": "Update host config.toml.", "text": None}

