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
from unittest.mock import Mock, patch

from arondir.discovery import PreparationBlocked, ProjectMetadataError
from arondir.harness import Harness, HarnessError, _OpenCodeAnswer, _answer, _model_socket, ask_structured
from arondir.session_log import read_session
from arondir.telemetry import Trace


def model_config(endpoint: str, model: str, *, timeout: int = 5, **extra) -> dict:
    return {
        "endpoints": {"default": {"url": endpoint}},
        "models": {"default": {"endpoint": "default", "model": model, "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": timeout,
        **extra,
    }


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
        self.server.efforts.append(body.get("reasoning_effort"))
        if body["model"] != "fixture-model":
            self.send_error(400)
            return
        tools = {tool["function"]["name"]: tool["function"] for tool in body.get("tools", [])}
        if "write" in tools and not any(message["role"] == "tool" for message in body["messages"]):
            self.server.task_messages.extend(
                message["content"] for message in body["messages"] if message["role"] == "user"
            )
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
    def test_editing_stages_restate_reports_without_repeating_the_edit_or_authorizing_replies(self):
        for stage, report in (
            ("planning", {"plan_path": "docs/plans/feature.md", "public_title": "Add feature"}),
            ("implementing", {"public_summary": "Added the feature."}),
            ("maintaining", {"changed": True, "reason": "Repaired the build."}),
        ):
            with self.subTest(stage=stage):
                harness = Mock()
                harness.ask.return_value = "Final report with some extra prose"
                harness.reason.return_value = dict(report, addressed=[23], replies=[{"id": 23, "body": "Posted"}])
                self.assertEqual(ask_structured(harness, stage, Path("."), "private task"), report)
                harness.ask.assert_called_once()
                harness.reason.assert_called_once()
                self.assertEqual(harness.reason.call_args.args[0], "format_report")
                self.assertEqual(harness.reason.call_args.args[2], {"report": harness.ask.return_value})
                self.assertNotIn("private task", str(harness.reason.call_args))

    def test_unclear_edit_report_cannot_create_a_new_decision(self):
        harness = Mock()
        harness.ask.return_value = "Not sure what happened"
        harness.reason.return_value = {"approved": True}
        with self.assertRaisesRegex(HarnessError, "substantiate"):
            ask_structured(harness, "maintaining", Path("."), "private task")
        harness.ask.assert_called_once()
        harness.reason.assert_called_once()

    def test_reviews_retry_original_evidence_once_and_ignore_unparseable_answers(self):
        for stage in ("reviewing", "benchmark_review", "research_review"):
            with self.subTest(stage=stage):
                harness = Mock()
                harness.ask.side_effect = ["private invalid text", "private invalid text again"]
                with self.assertRaisesRegex(HarnessError, "after one retry") as error:
                    ask_structured(harness, stage, Path("."), "evidence", attachments=Path("files"))
                self.assertEqual(harness.ask.call_count, 2)
                self.assertEqual(harness.ask.call_args.args[:2], (stage, Path(".")))
                self.assertIn("evidence", harness.ask.call_args.args[2])
                self.assertEqual(harness.ask.call_args.kwargs, {"attachments": Path("files")})
                self.assertNotIn("private invalid", str(error.exception) + str(harness.ask.call_args))
                harness.reason.assert_not_called()

    def test_complete_rejections_never_trigger_a_second_opinion(self):
        harness = Mock()
        harness.ask.return_value = '```json\n{"approved": false, "reason": "No offline browser."}\n```'
        self.assertFalse(ask_structured(harness, "benchmark_review", Path("."), "evidence")["approved"])
        harness.ask.assert_called_once()
        harness.reason.assert_not_called()

    def test_autoresearch_transcripts_stay_out_of_activity_and_session_logs(self):
        for stage in ("benchmark_setup", "benchmark_review", "research_review"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                trace = Trace(Path(directory), "run")
                trace.emit("sandbox_started", stage=stage)
                answer = _OpenCodeAnswer(trace.emit, session=trace.session, stage=stage)
                for event in [
                    {"type": "tool_use", "part": {"tool": "bash", "state": {
                        "input": {"command": "cat .auto/measure.sh # private goal"},
                        "output": "private script", "status": "completed", "time": {"start": 2, "end": 7},
                    }}},
                    {"type": "tool_use", "part": {"tool": "read", "state": {"input": {"path": "private.py"}}}},
                    {"type": "tool_use", "part": {"tool": "private_tool", "state": {"status": "private_status"}}},
                    {"type": "private_event"},
                    {"type": "text", "part": {"text": "private rejection"}},
                    {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 42}}},
                ]:
                    answer.consume(json.dumps(event))
                self.assertEqual(answer.finish(), "private rejection")
                rows = read_session(trace.path.parent, trace.run_id)
                self.assertEqual([row["title"] for row in rows], ["Started"])
                events = [json.loads(line) for line in trace.path.read_text().splitlines()]
                self.assertNotIn("private", str(events))
                self.assertTrue(any(event.get("duration_ms") == 5 for event in events))
                self.assertEqual(events[-1]["usage"], {"input": 42})

    def test_autoresearch_errors_expose_only_classified_diagnostics(self):
        error = {"type": "error", "error": {"name": "private_name", "data": {
            "statusCode": 400, "message": "context length exceeded. private goal",
        }}}
        for stage in ("benchmark_setup", "benchmark_review", "research_review"):
            with self.subTest(stage=stage):
                emit, session = Mock(), Mock()
                answer = _OpenCodeAnswer(emit, session=session, stage=stage)
                with self.assertRaisesRegex(HarnessError, "HTTP 400, context limit exceeded") as caught:
                    answer.consume(json.dumps(error))
                self.assertNotIn("private", str(caught.exception) + str(emit.mock_calls))
                session.record.assert_not_called()

    def test_read_only_retry_can_return_a_concrete_review(self):
        harness = Mock()
        harness.ask.side_effect = ["See my findings above.", '{"verdict":"COMMENT","body":"Missing coverage."}']
        self.assertEqual(ask_structured(harness, "reviewing", Path("."), "diff")["verdict"], "COMMENT")
        self.assertEqual(harness.ask.call_count, 2)
        harness.reason.assert_not_called()

    def test_prepared_runtime_is_available_only_to_model_stages_that_request_it(self):
        self._require_sandbox()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            checkout, runtime = path / "work", path / "runtime"
            checkout.mkdir()
            (runtime / "bin").mkdir(parents=True)
            (runtime / "store").mkdir()
            for name in ("node", "pnpm"):
                executable = runtime / "bin" / name
                executable.write_text("#!/bin/sh\necho prepared\n")
                executable.chmod(0o755)
            opencode = path / "opencode"
            opencode.write_text(
                "#!/bin/sh\nset -eu\n"
                "if grep -q '^With runtime$' /model/assignment.md; then\n"
                "  test \"$(pnpm --version)\" = prepared\n"
                "  test \"$npm_config_offline\" = true\n"
                "  test ! -w /project-runtime/store\n"
                "else\n"
                "  test ! -e /project-runtime\n"
                "fi\n"
                "test ! -e node_modules\n"
                """printf '%s\\n' '{"type":"text","part":{"text":"ok"}}' '{"type":"step_finish","part":{"reason":"stop"}}'\n"""
            )
            opencode.chmod(0o755)
            harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=5,
                                           data_dir=directory, rules_file=""), lambda *a, **k: None)
            which = shutil.which
            with patch("arondir.harness.shutil.which",
                       side_effect=lambda name: str(opencode) if name == "opencode" else which(name)):
                self.assertEqual(harness.ask("planning", checkout, "With runtime", runtime=runtime), "ok")
                self.assertEqual(harness.ask("reviewing", checkout, "Without runtime"), "ok")
                self.assertEqual(harness.ask("reviewing", checkout, "With runtime", runtime=runtime), "ok")
                self.assertEqual(harness.ask("research_review", checkout, "Without runtime", runtime=runtime), "ok")
            self.assertFalse((checkout / "node_modules").exists())

    @unittest.skipUnless(os.getenv("ARONDIR_REQUIRE_PACKAGED_PYTHON") == "1", "requires the worker image")
    def test_packaged_python_runs_pytest_against_the_current_checkout(self):
        self._require_sandbox(require=True)
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            (checkout / "arondir").mkdir()
            (checkout / "arondir/__init__.py").write_text("candidate = True\n")
            (checkout / "test_head.py").write_text(
                "import httpx, jwt, mcp, pytest, subprocess, sys, yaml\n"
                "def test_head():\n"
                "    subprocess.run([sys.executable, '-I', '-c', 'import arondir; assert arondir.candidate'], "
                "cwd='/tmp', check=True)\n"
            )
            harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=30,
                                           data_dir=directory), lambda *a, **k: None)
            results = []
            harness.project_checks(checkout, None, ["python3 -m pytest -q"],
                                   lambda number, command, run: results.append(run()))
            self.assertIn("1 passed", results[0])
            self.assertFalse((checkout / ".pytest_cache").exists())

    def test_project_checks_install_offline_and_write_only_to_temporary_checkout(self):
        self._require_sandbox()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            checkout, runtime = path / "work", path / "runtime"
            checkout.mkdir()
            (checkout / "candidate").write_text("candidate")
            (checkout / "candidate-link").symlink_to("candidate")
            (checkout / "node_modules").mkdir()
            (checkout / "node_modules" / "stale").touch()
            (checkout / ".git").mkdir()
            (checkout / ".git" / "config").touch()
            (runtime / "bin").mkdir(parents=True)
            (runtime / "store").mkdir()
            (runtime / "bin" / "node").write_text("#!/bin/sh\necho v24.22.2\n")
            (runtime / "bin" / "node").chmod(0o755)
            pnpm = runtime / "bin" / "pnpm"
            pnpm.write_text(
                "#!/bin/sh\nset -eu\n"
                "test \"$1\" = install\n"
                "case \" $* \" in *' --offline '*) ;; *) exit 2 ;; esac\n"
                "case \" $* \" in *' --frozen-lockfile '*) ;; *) exit 3 ;; esac\n"
                "test \"$npm_config_manage_package_manager_versions\" = false\n"
                "test \"$npm_config_use_node_version\" = 24.22.2\n"
                "test ! -w /project-runtime/store\n"
                "test ! -e node_modules/stale\n"
                "printf 'installed' > candidate\n"
            )
            pnpm.chmod(0o755)
            harness = Harness(model_config("http://127.0.0.1/v1", "test",
                                           timeout=5, data_dir=directory), lambda *a, **k: None)
            command = "test ! -e .git/config && test \"$(node --version)\" = v24.22.2 && cat candidate-link"
            results = []
            harness.project_checks(checkout, runtime, [command],
                                   lambda number, command, run: results.append((number, command, run())))
            self.assertEqual(results, [(1, command, "installed")])
            self.assertEqual((checkout / "candidate").read_text(), "candidate")
            self.assertTrue((checkout / "node_modules" / "stale").exists())
            failing = "printf '%0131072dtest failure' 0 >&2; exit 7"
            with self.assertRaisesRegex(HarnessError, "exited with status 7") as error:
                harness.project_checks(checkout, runtime, [failing], lambda number, command, run: run())
            self.assertTrue(str(error.exception).endswith("test failure"))
            self.assertLess(len(str(error.exception)), 4100)

            marker = path / "host-marker"
            marker.write_text("outside checkout")
            (checkout / "outside").symlink_to("../host-marker")
            with self.assertRaisesRegex(PreparationBlocked, "stay inside the verification checkout"):
                harness.project_checks(checkout, runtime, ["false"], lambda *args: self.fail("check ran"))

    def test_repair_and_review_can_use_project_binaries_without_staging_the_install(self):
        self._require_sandbox()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, runtime = root / "repo", root / "runtime"
            repo.mkdir()
            (runtime / "bin").mkdir(parents=True)
            (runtime / "store").mkdir()
            (runtime / "bin/node").write_text("#!/bin/sh\necho v24.1.0\n")
            (runtime / "bin/node").chmod(0o755)
            install = runtime / "bin/pnpm"
            install.write_text(
                "#!/bin/sh\nset -eu\ntest \"$1\" = install\ntest \"$2\" = --offline\n"
                "mkdir -p node_modules/.bin\ncp tool node_modules/.bin/fix\nchmod +x node_modules/.bin/fix\n"
                "echo unexpected > source.txt\n"
            )
            install.chmod(0o755)
            (repo / "tool").write_text("#!/bin/sh\nset -eu\ngrep -q original source.txt\necho fixed > source.txt\n")
            (repo / "source.txt").write_text("original")
            opencode = root / "opencode"
            opencode.write_text(
                "#!/bin/sh\nset -eu\ntest ! -w /project-runtime/store\n"
                "if grep -q '^Review$' /model/assignment.md; then\n"
                "  test -x node_modules/.bin/fix && test ! -w node_modules/.bin/fix\n"
                "  test ! -w source.txt && grep -q original source.txt\n"
                "else\n"
                "  ./node_modules/.bin/fix\n"
                "fi\n"
                """printf '%s\\n' '{"type":"text","part":{"text":"repaired"}}' '{"type":"step_finish","part":{"reason":"stop"}}'\n"""
            )
            opencode.chmod(0o755)
            harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=5,
                                           data_dir=directory, rules_file=""), lambda *a, **k: None)
            which = shutil.which
            with patch("arondir.harness.shutil.which",
                       side_effect=lambda name: str(opencode) if name == "opencode" else which(name)):
                self.assertEqual(harness.ask("reviewing", repo, "Review", runtime=runtime), "repaired")
                self.assertFalse((repo / "node_modules").exists())
                self.assertEqual((repo / "source.txt").read_text(), "original")
                self.assertEqual(harness.ask("repairing", repo, "Repair", runtime=runtime), "repaired")
            self.assertEqual((repo / "source.txt").read_text(), "fixed\n")
            self.assertFalse(list((repo / "node_modules").glob("*")))

    def test_project_install_failure_is_distinct_from_a_check_failure(self):
        self._require_sandbox()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            checkout, runtime = path / "work", path / "runtime"
            checkout.mkdir()
            (runtime / "bin").mkdir(parents=True)
            (runtime / "store").mkdir()
            for name in ("node", "pnpm"):
                executable = runtime / "bin" / name
                script = ("echo v24.22.2" if name == "node"
                          else "echo 'ERR_PNPM_NO_OFFLINE_TARBALL private diagnostic' >&2\nexit 1")
                executable.write_text(f"#!/bin/sh\n{script}\n")
                executable.chmod(0o755)
            harness = Harness(model_config("http://127.0.0.1/v1", "test",
                                           timeout=5, data_dir=directory), lambda *a, **k: None)
            with self.assertRaisesRegex(PreparationBlocked, "Populate the prepared store") as blocked:
                harness.project_checks(checkout, runtime, ["false"], lambda *args: self.fail("check ran"))
            self.assertNotIsInstance(blocked.exception, ProjectMetadataError)
            self.assertNotIn("private diagnostic", str(blocked.exception))

            (runtime / "bin/pnpm").write_text(
                "#!/bin/sh\necho 'ERR_PNPM_OUTDATED_LOCKFILE private diagnostic'\nexit 1\n"
            )
            with self.assertRaisesRegex(ProjectMetadataError, "Update pnpm-lock.yaml") as invalid:
                harness.project_checks(checkout, runtime, ["false"], lambda *args: self.fail("check ran"))
            self.assertNotIn("private diagnostic", str(invalid.exception))

            (runtime / "bin/pnpm").write_text(
                "#!/bin/sh\necho 'Fixture not found in scripts/setup.js'\n"
                "echo 'TOKEN=sensitive-test-value' >&2\nexit 2\n"
            )
            with self.assertRaises(ProjectMetadataError) as lifecycle:
                harness.project_checks(checkout, runtime, ["false"], lambda *args: self.fail("check ran"))
            self.assertNotIn("setup.js", str(lifecycle.exception))
            self.assertIn("Fixture not found in scripts/setup.js", lifecycle.exception.evidence)
            self.assertNotIn("sensitive-test-value", lifecycle.exception.evidence)

            for detail in ("bwrap: creating sandbox failed", "ERR_PNPM_TARBALL_INTEGRITY", "ENOSPC", "EACCES"):
                with self.subTest(detail=detail):
                    (runtime / "bin/pnpm").write_text(f"#!/bin/sh\necho '{detail}' >&2\nexit 1\n")
                    with self.assertRaises(PreparationBlocked) as infra:
                        harness.project_checks(checkout, runtime, (), None)
                    self.assertNotIsInstance(infra.exception, ProjectMetadataError)

    def test_unsafe_endpoint_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            for endpoint in ("http://example.test/v1", "http://127.0.0.1.evil.test/v1",
                             "https://169.254.169.254/v1", "https://0.0.0.0/v1",
                             "http://secret@localhost/v1", "http://localhost/v1?token=secret"):
                with self.subTest(endpoint=endpoint), self.assertRaises(HarnessError):
                    Harness(model_config(endpoint, "test", timeout=5, data_dir=directory),
                            lambda *args, **kwargs: None)

    def test_model_context_and_model_timeout_do_not_shorten_sandbox_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = {
                "endpoints": {
                    "local": {"url": "http://127.0.0.1:8080/v1"},
                    "openrouter": {"url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY"},
                },
                "models": {
                    "local-coder": {"endpoint": "local", "model": "qwen3-coder", "reasoning_effort": "high"},
                    "or-fast": {
                        "endpoint": "openrouter",
                        "model": "anthropic/claude-haiku-4.5",
                        "reasoning_effort": "low",
                        "timeout": 180,
                    },
                },
                "routing": {"default": "local-coder", "pr_review": "or-fast"},
                "task_timeout": 900,
                "data_dir": directory,
                "rules_file": "",
            }
            from arondir.models import resolve_model

            harness = Harness(cfg, lambda *a, **k: None)
            self.assertEqual(harness.model, "qwen3-coder")
            self.assertEqual(harness.sandbox_model, "qwen3-coder")
            self.assertEqual(harness.timeout, 900)
            self.assertEqual(harness.model_timeout, 900)

            with harness.model_context(resolve_model(cfg, "pr_review")):
                self.assertEqual(harness.model, "anthropic/claude-haiku-4.5")
                self.assertEqual(harness.sandbox_model, "or-fast")
                self.assertEqual(harness.api_key_env, "OPENROUTER_API_KEY")
                self.assertEqual(harness.reasoning_effort, "low")
                # Non-model sandbox timeout stays 900 while model_timeout is 180.
                self.assertEqual(harness.timeout, 900)
                self.assertEqual(harness.model_timeout, 180)

            self.assertEqual(harness.model, "qwen3-coder")
            self.assertEqual(harness.model_timeout, 900)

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

    def test_verbose_check_keeps_each_stream_tail_and_only_logs_dropped_counts(self):
        self._require_sandbox()
        with tempfile.TemporaryDirectory() as directory:
            trace = Trace(Path(directory), "run")
            harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=5), trace.emit)
            checkout = Path(directory) / "work"
            checkout.mkdir()
            output = harness.check(checkout, "printf '%0262144dstdout-end' 0; printf '%0131072dstderr-end' 0 >&2")
            self.assertEqual(len(output), 2 * 65536)
            self.assertTrue(output[:65536].endswith("stdout-end"))
            self.assertTrue(output.endswith("stderr-end"))
            log = trace.path.read_text()
            self.assertNotIn("stdout-end", log)
            self.assertNotIn("stderr-end", log)
            finished = json.loads(log.splitlines()[-1])
            self.assertEqual(finished["status"], 0)
            self.assertEqual(finished["stdout_dropped_bytes"], 262144 + 10 - 65536)
            self.assertEqual(finished["stderr_dropped_bytes"], 131072 + 10 - 65536)
            with self.assertRaises(HarnessError) as failed:
                harness.check(checkout, "printf '%0262144dassertion failure' 0; echo 'script failed' >&2; exit 1")
            self.assertIn("assertion failure\nscript failed", str(failed.exception))
            self.assertLess(len(str(failed.exception)), 4100)
            self.assertNotIn("assertion failure", trace.path.read_text())

    def test_verbose_check_still_times_out(self):
        self._require_sandbox()
        with tempfile.TemporaryDirectory() as directory:
            harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=1), lambda *a, **k: None)
            with self.assertRaisesRegex(HarnessError, "exceeded its timeout"):
                harness.check(Path(directory), "printf '%0131072d' 0; sleep 10")

    def test_setup_and_model_output_limits_still_stop_the_sandbox(self):
        self._require_sandbox()
        with tempfile.TemporaryDirectory() as directory:
            harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=5), lambda *a, **k: None)
            for stage, on_line in (("project_setup", None), ("planning", self.fail)):
                with self.subTest(stage=stage), self.assertRaisesRegex(HarnessError, "exceeded its output limit"):
                    harness._run(stage, Path(directory), [], ["/bin/bash", "-c", "printf '%0100d' 0"],
                                 limit=64, on_line=on_line)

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
            harness = Harness(model_config("http://127.0.0.1/v1", "test",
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
            model.task_messages = []
            model.efforts = []
            rules = Path(directory) / "rules.md"
            rules.write_text("Zachowaj {{KEY}}.", encoding="utf-8")
            checkout = Path(directory) / "work"
            checkout.mkdir()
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
            trace = Trace(Path(directory), "run")
            try:
                harness = Harness(model_config(f"http://127.0.0.1:{model.server_port}/v1",
                                               "fixture-model", timeout=20, data_dir=directory,
                                               rules_file=str(rules)),
                                  lambda event, **fields: events.append((event, fields)), session=trace.session)
                task = "Write proof.txt to demonstrate the harness."
                answer = harness.ask("planning", checkout, task)
            finally:
                model.shutdown()
                worker.join()
            self.assertEqual(answer, "synthetic smoke success")
            self.assertEqual(set(model.efforts), {"high"})
            expected = "# Reguły agentów (globalne)\n\nZachowaj {{KEY}}.\n\n---\n\n" + task
            received = "\n".join(model.task_messages)
            self.assertIn(expected, received)
            self.assertNotIn(str(rules), received)
            self.assertEqual((checkout / "proof.txt").read_text(), "sandboxed edit\n")
            self.assertFalse((checkout / "plugin-ran").exists())
            self.assertFalse((checkout / ".git").exists())
            self.assertTrue(any(fields.get("tool") == "write" for _, fields in events))
            log = read_session(trace.path.parent, trace.run_id)
            self.assertTrue(any("proof.txt" in row["title"] for row in log))
            self.assertTrue(any(row["body"] == "synthetic smoke success" for row in log))
            self.assertNotIn("sandboxed edit", str(log))
            self.assertNotIn(task, str(log))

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
            config = model_config("http://127.0.0.1/v1", "test",
                                  timeout=5, data_dir=directory, toolchains=["fixture"])
            with self.assertRaisesRegex(HarnessError, "special file"):
                Harness(config, lambda *a, **k: None)
            (bundle / "sock").unlink()
            bundle.rmdir()
            bundle.symlink_to(path)
            with self.assertRaisesRegex(HarnessError, "Missing prepared"):
                Harness(config, lambda *a, **k: None)

    def test_ask_mounts_attachments_readonly_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            checkout = path / "work"
            checkout.mkdir()
            att_dir = path / "attachments"
            att_dir.mkdir()
            (att_dir / "note.txt").write_text("hello")
            harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=5,
                                           data_dir=directory, rules_file=""), lambda *a, **k: None)
            captured = []

            class FakeProcess:
                def __init__(self):
                    self.stdout = self._pipe(
                        b'{"type":"text","part":{"text":"ok"}}\n'
                        b'{"type":"step_finish","part":{"reason":"stop"}}\n'
                    )
                    self.stderr = self._pipe(b"")
                    self.pid = 99999

                @staticmethod
                def _pipe(data):
                    r, w = os.pipe()
                    os.write(w, data)
                    os.close(w)
                    return os.fdopen(r, "rb", buffering=0)

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.stdout.close()
                    self.stderr.close()

                def poll(self):
                    return 0

                def wait(self, timeout=None):
                    return 0

            def fake_popen(argv, **kwargs):
                captured.append(argv)
                return FakeProcess()

            with patch("arondir.harness.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"), \
                 patch("arondir.harness.subprocess.Popen", side_effect=fake_popen):
                answer = harness.ask("planning", checkout, "Use attachments", attachments=att_dir)

            self.assertEqual(answer, "ok")
            self.assertEqual(len(captured), 1)
            argv = captured[0]
            bind_index = argv.index("/attachments")
            self.assertEqual(argv[bind_index - 2:bind_index + 1], ["--ro-bind", str(att_dir), "/attachments"])

            (att_dir / "link").symlink_to("note.txt")
            with patch("arondir.harness.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"), \
                 self.assertRaises(HarnessError):
                harness.ask("planning", checkout, "Use attachments", attachments=att_dir)
