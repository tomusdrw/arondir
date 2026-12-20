"""Both drafting assistants share one bounded, loopback-only transport."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from arondir import config_editor, draft_agent
from arondir.local_model import ModelHTTPError, request_json


@pytest.fixture
def model():
    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            self.server.payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(self.server.code)
            self.end_headers()
            self.wfile.write(self.server.reply)

    with HTTPServer(("127.0.0.1", 0), Model) as server:
        server.code = 200
        server.reply = b"private provider response"
        config = {"endpoint": f"http://127.0.0.1:{server.server_port}/v1", "model": "test", "timeout": 3}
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


def test_task_chat_requests_high_reasoning_without_changing_the_config_editor(model):
    config, server = model
    message = {"content": json.dumps({"reply": "Ready", "draft": "Task", "text": None})}
    server.reply = json.dumps({"choices": [{"message": message}]}).encode()
    assert draft_agent.ask_agent(config, []) == ("Ready", "Task")
    assert server.payload["reasoning_effort"] == "high"
    assert config_editor._complete(config, []) == ("Ready", None)
    assert "reasoning_effort" not in server.payload


def test_complete_fenced_json_is_accepted_only_within_the_byte_limit(model):
    config, server = model
    message = {"content": '```json\n{"reply":"Ready","text":null,"draft":"Task"}\n```'}
    server.reply = json.dumps({"choices": [{"message": message}]}).encode()
    assert draft_agent.ask_agent(config, []) == ("Ready", "Task")
    assert config_editor._complete(config, []) == ("Ready", None)
    with pytest.raises(ValueError, match="too large"):
        request_json(config, [], timeout_limit=3, max_bytes=len(server.reply) - 1)
    server.reply = json.dumps({"choices": [{"message": message, "finish_reason": "length"}]}).encode()
    with pytest.raises(ValueError, match="Incomplete"):
        draft_agent.ask_agent(config, [])
