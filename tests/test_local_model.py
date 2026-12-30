"""Both drafting assistants share one bounded model transport."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from arondir import config_editor, draft_agent, local_model
from arondir.autoresearch_validation import interpret_goal
from arondir.harness import Harness, HarnessError
from arondir.local_model import ModelHTTPError, request_json
from arondir.models import resolve_model


def model_config(endpoint: str, model: str, *, timeout: int = 3) -> dict:
    return {
        "endpoints": {"default": {"url": endpoint}},
        "models": {"default": {"endpoint": "default", "model": model, "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": timeout,
    }


def model_toml(endpoint: str, model: str, *, reasoning_effort: str | None = None) -> str:
    effort = f'reasoning_effort = {json.dumps(reasoning_effort)}\n' if reasoning_effort is not None else ""
    return (
        f'[endpoints.default]\nurl = {json.dumps(endpoint)}\n\n'
        f'[models.default]\nendpoint = "default"\nmodel = {json.dumps(model)}\n{effort}\n'
        '[routing]\ndefault = "default"\n'
    )


@pytest.fixture
def model():
    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            self.server.payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.requests.append(self.server.payload)
            self.send_response(self.server.code)
            self.end_headers()
            self.wfile.write(self.server.replies.pop(0) if self.server.replies else self.server.reply)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Model) as server:
        server.code = 200
        server.requests = []
        server.replies = []
        server.reply = b"private provider response"
        config = model_config(f"http://127.0.0.1:{server.server_port}/v1", "test", timeout=3)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield config, server
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_diagnostics_keep_only_http_status(model):
    config, server = model
    server.code = 503
    with pytest.raises(ModelHTTPError, match="^HTTP 503$"):
        draft_agent.ask_agent(config, [])
    with pytest.raises(config_editor.EditorError) as error:
        config_editor._complete(config, [])
    assert error.value.status == 502 and str(error.value) == "The local model returned HTTP 503."


def test_config_editor_complete_maps_missing_api_key_env_to_editor_error_502(model, monkeypatch):
    config, _ = model
    config["endpoints"]["default"]["api_key_env"] = "MISSING_ROUTER_KEY"
    monkeypatch.delenv("MISSING_ROUTER_KEY", raising=False)
    with pytest.raises(config_editor.EditorError) as error:
        config_editor._complete(config, [])
    assert error.value.status == 502
    assert "MISSING_ROUTER_KEY" in str(error.value)


@pytest.mark.parametrize(("setting", "expected"), [
    ({}, "high"), ({"reasoning_effort": "medium"}, "medium"), ({"reasoning_effort": "default"}, None),
])
def test_task_chat_and_config_editor_share_reasoning_policy(model, setting, expected):
    config, server = model
    if setting:
        config["models"]["default"].update(setting)
    else:
        config["models"]["default"].pop("reasoning_effort", None)
    message = {"content": json.dumps({"reply": "Ready", "draft": "Task", "text": None})}
    server.reply = json.dumps({"choices": [{"message": message}]}).encode()
    assert draft_agent.ask_agent(config, []) == ("Ready", "Task")
    assert server.payload.get("reasoning_effort") == expected
    assert config_editor._complete(config, []) == ("Ready", None)
    assert server.payload.get("reasoning_effort") == expected
    if expected is None:
        assert "reasoning_effort" not in server.payload


def test_task_chat_and_config_editor_route_to_dedicated_profiles(model):
    config, server = model
    url = config["endpoints"]["default"]["url"]
    config["endpoints"]["alt"] = {"url": url}
    config["models"]["chat-fast"] = {"endpoint": "alt", "model": "chat-model", "reasoning_effort": "low"}
    config["models"]["cfg-smart"] = {"endpoint": "alt", "model": "cfg-model", "reasoning_effort": "medium"}
    config["routing"]["chat"] = "chat-fast"
    config["routing"]["config_editor"] = "cfg-smart"
    message = {"content": json.dumps({"reply": "Ready", "draft": "Task", "text": None})}
    server.reply = json.dumps({"choices": [{"message": message}]}).encode()

    assert draft_agent.ask_agent(config, []) == ("Ready", "Task")
    assert server.requests[-1]["model"] == "chat-model"
    assert server.requests[-1]["reasoning_effort"] == "low"

    assert config_editor._complete(config, []) == ("Ready", None)
    assert server.requests[-1]["model"] == "cfg-model"
    assert server.requests[-1]["reasoning_effort"] == "medium"


def test_reasoning_effort_is_validated_for_worker_and_editor(tmp_path):
    from arondir.config import parse

    base = 'owner = "bot"\nallowed_repos = ["o/r"]\n'
    for strict in (False, True):
        cfg = parse(base + model_toml("http://localhost:8080/v1", "local"), tmp_path / "config.toml", strict=strict)
        assert cfg["models"]["default"]["reasoning_effort"] == "high"
        cfg_low = parse(
            base + model_toml("http://localhost:8080/v1", "local", reasoning_effort="low"),
            tmp_path / "config.toml",
            strict=strict,
        )
        assert cfg_low["models"]["default"]["reasoning_effort"] == "low"
        with pytest.raises(ValueError, match="reasoning_effort"):
            parse(
                base + model_toml("http://localhost:8080/v1", "local", reasoning_effort="bogus"),
                tmp_path / "config.toml",
                strict=strict,
            )


def test_complete_fenced_json_is_accepted_only_within_the_byte_limit(model):
    config, server = model
    message = {"content": '```json\n{"reply":"Ready","text":null,"draft":"Task"}\n```'}
    server.reply = json.dumps({"choices": [{"message": message}]}).encode()
    assert draft_agent.ask_agent(config, []) == ("Ready", "Task")
    assert config_editor._complete(config, []) == ("Ready", None)
    with pytest.raises(ValueError, match="too large"):
        request_json(resolve_model(config), [], timeout_limit=3, max_bytes=len(server.reply) - 1)
    server.reply = json.dumps({"choices": [{"message": message, "finish_reason": "length"}]}).encode()
    with pytest.raises(ValueError, match="Incomplete"):
        draft_agent.ask_agent(config, [])


def _reply(content, finish_reason="stop"):
    message = {"role": "assistant", "reasoning_content": "private reasoning", "content": content}
    return json.dumps({"choices": [{"message": message, "finish_reason": finish_reason}]}).encode()


def test_tool_free_goal_call_uses_only_the_goal_and_retries_bad_format_once(model):
    config, server = model
    server.replies = [_reply("untrusted response"), _reply('{"shorter_wait":true,"outcome":"Time to ready."}')]
    events = []
    harness = Harness(config, lambda event, **fields: events.append((event, fields)))
    assert interpret_goal(harness, "Open sooner") == ("Time to ready.", True)
    assert len(server.requests) == 2
    first, retry = server.requests
    assert json.loads(first["messages"][-1]["content"]) == {"goal": "Open sooner"}
    assert first["messages"][-1] == retry["messages"][-1]
    assert all(r["reasoning_effort"] == "high" and "tools" not in r for r in server.requests)
    assert "untrusted response" not in str(retry)
    assert "private reasoning" not in str(retry) + str(events)
    assert "Open sooner" not in str(events)
    assert any(ev == "model_request" and fields.get("model_label") == "default" for ev, fields in events)
    server.reply = _reply("private partial", "length")
    with pytest.raises(HarnessError, match="complete model reply") as exc:
        interpret_goal(harness, "Open sooner")
    assert "private" not in str(exc.value) and len(server.requests) == 3


def test_configuration_format_retry_respects_deadline_and_does_not_repeat_invalid_text(model, monkeypatch):
    config, server = model
    server.replies = [_reply("private junk"), _reply('{"reply":"Ready","text":null}')]
    assert config_editor._complete(config, []) == ("Ready", None)
    assert len(server.requests) == 2 and "private junk" not in str(server.payload)
    clock = iter([0, 0, 1, 4])
    monkeypatch.setattr(local_model, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    server.reply = _reply("invalid again")
    with pytest.raises(config_editor.EditorError) as error:
        config_editor._complete(config, [])
    assert error.value.status == 504
    assert len(server.requests) == 3
