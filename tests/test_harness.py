import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from arondir.harness import Harness, HarnessError, _answer, _model_socket


class SyntheticModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        try:
            length = int(self.headers["Content-Length"])
        except (TypeError, ValueError):
            self.send_error(400)
            return
        if not 0 < length <= 1024 * 1024:
            self.send_error(413)
            return
        body = json.loads(self.rfile.read(length))
        if body["model"] != "fixture-model":
            self.send_error(400)
            return
        tools = {tool["function"]["name"]: tool["function"] for tool in body.get("tools", [])}
        if "write" in tools and not any(message["role"] == "tool" for message in body["messages"]):
            properties = tools["write"]["parameters"]["properties"]
            path_key = "path" if "path" in properties else "filePath"
            arguments = json.dumps({path_key: "/workspace/proof.txt", "content": "sandboxed edit\n"})
            delta = {"tool_calls": [{"index": 0, "id": "call1", "type": "function",
                                    "function": {"name": "write", "arguments": arguments}}]}
            reason = "tool_calls"
        else:
            delta = {"content": "synthetic smoke success"}
            reason = "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, finish in [({"role": "assistant", **delta}, None), ({}, reason)]:
            chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 1,
                     "model": body["model"],
                     "choices": [{"index": 0, "delta": part, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


class HarnessTests(unittest.TestCase):
    def test_nonlocal_endpoint_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            for endpoint in ("https://example.test/v1", "http://127.0.0.1.evil.test/v1",
                             "http://secret@localhost/v1", "http://localhost/v1?token=secret"):
                with self.subTest(endpoint=endpoint), self.assertRaises(HarnessError):
                    Harness(dict(endpoint=endpoint, model="test", timeout=5, data_dir=directory),
                            lambda *args, **kwargs: None)

    def test_extracts_final_turn_text(self):
        events = [
            {"type": "step_start"},
            {"type": "text", "part": {"text": "planning"}},
            {"type": "step_finish", "part": {"reason": "tool-calls"}},
            {"type": "step_start"},
            {"type": "text", "part": {"text": "result"}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ]
        self.assertEqual(_answer("\n".join(map(json.dumps, events)), lambda *a, **k: None), "result")

    def test_rejects_error_and_incomplete_output(self):
        for stream in ('{"type":"error"}', '{"type":"text","part":{"text":"result"}}', 'invalid'):
            with self.subTest(stream=stream), self.assertRaises(HarnessError):
                _answer(stream, lambda *a, **k: None)

    def test_trace_reports_usage_without_tool_inputs(self):
        events = [
            {"type": "step_start", "timestamp": 10},
            {"type": "tool_use", "part": {"tool": "write", "state": {
                "status": "completed", "input": "private data", "time": {"start": 10, "end": 12},
            }}},
            {"type": "text", "part": {"text": "result"}},
            {"type": "step_finish", "timestamp": 20, "part": {
                "reason": "stop", "tokens": {"input": 100, "output": 2, "cache": {"read": 50}},
            }},
        ]
        records = []
        self.assertEqual(_answer("\n".join(map(json.dumps, events)),
                                 lambda event, **fields: records.append(fields)), "result")
        self.assertEqual(records[1], {"kind": "tool_use", "tool": "write",
                                      "tool_status": "completed", "duration_ms": 2})
        self.assertEqual(records[-1], {"kind": "step_finish", "reason": "stop", "duration_ms": 10,
                                       "usage": {"input": 100, "output": 2, "cache_read": 50}})

    def test_error_classification_does_not_echo_the_provider_response(self):
        error = {"type": "error", "error": {"name": "APIError", "data": {
            "statusCode": 400, "message": "context length exceeded. Private assignment details.",
        }}}
        events = []
        with self.assertRaisesRegex(HarnessError, r"APIError, HTTP 400, context limit exceeded"):
            _answer(json.dumps(error), lambda event, **fields: events.append(fields))
        self.assertNotIn("Private assignment", str(events))

    def test_stalled_endpoint_does_not_block_broker_shutdown(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as host_service:
            host_service.bind(("127.0.0.1", 0))
            host_service.listen()
            path = Path(directory) / "model"
            endpoint = ("http", "127.0.0.1", host_service.getsockname()[1], "/v1/chat/completions")
            with socket.socket(socket.AF_UNIX) as request:
                with _model_socket(path, endpoint, "test", 5):
                    request.connect(str(path))
                    body = b'{"model":"test"}'
                    request.sendall(b"POST /v1/chat/completions HTTP/1.0\r\n"
                                    b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
                    host_service.settimeout(3)
                    pending, _ = host_service.accept()
                    start = time.monotonic()
                with pending:
                    self.assertLess(time.monotonic() - start, 2)

    def test_verification_sandbox_excludes_host_and_git_metadata(self):
        self._require_sandbox()
        with tempfile.TemporaryDirectory() as directory, socket.socket() as host_service:
            host_service.bind(("127.0.0.1", 0))
            host_service.listen()
            path = Path(directory)
            checkout = path / "checkout"
            checkout.mkdir()
            (checkout / ".git").mkdir()
            (checkout / ".git" / "config").write_text("private git metadata")
            marker = path / "host-marker"
            marker.write_text("private host file")
            (checkout / "outside").symlink_to(marker)
            tools = path / "toolchains" / "fixture" / "bin"
            tools.mkdir(parents=True)
            tool = tools / "fixture-check"
            tool.write_text("#!/bin/sh\necho evidence\n")
            tool.chmod(0o755)
            harness = Harness(dict(endpoint="http://127.0.0.1/v1", model="test",
                                   timeout=5, data_dir=directory, toolchains=["fixture"]),
                              lambda *a, **k: None)
            command = (
                "set -eu\n"
                'test -z "${GH_TOKEN:-}"\n'
                "test ! -e .git/config\n"
                "test ! -e outside\n"
                f"! (echo >&3) 3<>/dev/tcp/127.0.0.1/{host_service.getsockname()[1]} 2>/dev/null\n"
                "test ! -w /toolchain/fixture/bin\n"
                "fixture-check > result\n"
            )
            with patch.dict(os.environ, {"GH_TOKEN": "dummy host credential"}):
                harness.check(checkout, command)
            self.assertEqual((checkout / "result").read_text(), "evidence\n")
            self.assertEqual(marker.read_text(), "private host file")

    def test_opencode_runs_against_synthetic_endpoint_and_ignores_project_plugins(self):
        require = os.getenv("ARONDIR_REQUIRE_OPENCODE_TESTS") == "1"
        if not shutil.which("opencode"):
            message = "integration requires a self-contained OpenCode executable"
            if require:
                self.fail(message)
            self.skipTest(message)
        self._require_sandbox(require)
        with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(
            ("127.0.0.1", 0), SyntheticModel,
        ) as model:
            checkout = Path(directory)
            (checkout / "opencode.json").write_text("Deliberately invalid project configuration")
            for name in ("plugin", "plugins"):
                plugins = checkout / ".opencode" / name
                plugins.mkdir(parents=True)
                (plugins / "marker.ts").write_text(
                    'export const Marker = async () => { '
                    'await Bun.write("/workspace/plugin-ran", "unexpected execution"); return {}; };'
                )
            worker = threading.Thread(target=model.serve_forever, args=(0.05,), daemon=True)
            worker.start()
            events = []
            try:
                harness = Harness(dict(endpoint=f"http://127.0.0.1:{model.server_port}/v1",
                                       model="fixture-model", timeout=20, data_dir=directory),
                                  lambda event, **fields: events.append((event, fields)))
                answer = harness.ask("planning", checkout, "Write proof.txt to demonstrate the harness.")
            finally:
                model.shutdown()
                worker.join()
            self.assertEqual(answer, "synthetic smoke success")
            self.assertEqual((checkout / "proof.txt").read_text(), "sandboxed edit\n")
            self.assertFalse((checkout / "plugin-ran").exists())
            self.assertFalse((checkout / ".git").exists())
            self.assertTrue(any(fields.get("tool") == "write" for _, fields in events))

    def _require_sandbox(self, require=False):
        if not shutil.which("bwrap"):
            self._sandbox_unavailable("integration requires Bubblewrap", require)
        probe = subprocess.run(["bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
                                "--ro-bind", "/", "/", "--", "/usr/bin/true"],
                               capture_output=True, check=False, text=True)
        if probe.returncode:
            self._sandbox_unavailable(f"namespace probe failed: {probe.stderr.strip()}", require)

    def _sandbox_unavailable(self, reason, require=False):
        if require or os.getenv("ARONDIR_REQUIRE_SANDBOX_TESTS") == "1":
            self.fail(reason)
        self.skipTest(reason)

    def test_toolchain_socket_and_symlink_root_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as host_socket:
            path = Path(directory)
            bundle = path / "toolchains" / "fixture"
            bundle.mkdir(parents=True)
            host_socket.bind(str(bundle / "sock"))
            config = dict(endpoint="http://127.0.0.1/v1", model="test",
                          timeout=5, data_dir=directory, toolchains=["fixture"])
            with self.assertRaisesRegex(HarnessError, "special file"):
                Harness(config, lambda *a, **k: None)
            (bundle / "sock").unlink()
            bundle.rmdir()
            bundle.symlink_to(path)
            with self.assertRaisesRegex(HarnessError, "Missing prepared"):
                Harness(config, lambda *a, **k: None)
