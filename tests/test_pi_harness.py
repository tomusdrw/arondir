"""Tests for disposable workspace Git helpers and sandboxed PiHarness."""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from arondir.autoresearch_benchmark import prepare_checks
from arondir.harness import Harness, HarnessError
from arondir.pi_harness import PiHarness, PiRunResult
from arondir.session_log import read_session
from arondir.targetgit import TargetGit, TargetGitError
from arondir.telemetry import Trace


def model_config(endpoint: str, model: str, *, reasoning_effort: str = "high", timeout: int = 10, **extra) -> dict:
    return {
        "endpoints": {"default": {"url": endpoint}},
        "models": {"default": {"endpoint": "default", "model": model, "reasoning_effort": reasoning_effort}},
        "routing": {"default": "default"},
        "task_timeout": timeout,
        **extra,
    }


def _git(directory: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


def _require_sandbox() -> None:
    require = os.getenv("ARONDIR_REQUIRE_SANDBOX_TESTS") == "1"
    if not shutil.which("bwrap"):
        reason = "integration requires Bubblewrap"
        if require:
            pytest.fail(reason)
        pytest.skip(reason)
    probe = subprocess.run(
        ["bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--ro-bind", "/", "/", "--", "/usr/bin/true"],
        capture_output=True,
        check=False,
        text=True,
    )
    if probe.returncode:
        reason = f"namespace probe failed: {probe.stderr.strip()}"
        if require:
            pytest.fail(reason)
        pytest.skip(reason)


class _LocalTarget(TargetGit):
    def git(self, *args, cwd=None, soft=False, **kwargs):
        if cwd is None:
            args = [str(self._local_remote) if arg == self.remote else arg for arg in args]
            return super().git("-c", "protocol.file.allow=always", *args, cwd=cwd, soft=soft, **kwargs)
        return super().git(*args, cwd=cwd, soft=soft, **kwargs)


def _setup_repo_and_target(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir(parents=True)
    _git(source, "init", "-b", "main")
    (source / "app.py").write_text("value = 1\n", encoding="utf-8")
    (source / "obsolete.txt").write_text("old\n", encoding="utf-8")
    _git(source, "add", ".")
    _git(
        source,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Initial commit",
    )
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(source), str(remote))
    base_sha = _git(source, "rev-parse", "HEAD")

    target = _LocalTarget(tmp_path / "target", "example/repo", "example-bot")
    target._local_remote = remote
    fetched_sha = target.fetch_branch("main")
    assert fetched_sha == base_sha
    work = target.prepare(base_sha, fresh=True)
    return target, work, base_sha


def _make_fake_pi(script_path: Path, body: str) -> Path:
    script_path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


def _make_extension(ext_dir: Path) -> Path:
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "index.ts").write_text("export default function() {}\n", encoding="utf-8")
    return ext_dir


class _MockModelHandler(BaseHTTPRequestHandler):
    seen_models: list[str] = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        length = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(length))
        self.__class__.seen_models.append(payload.get("model"))
        body = json.dumps(
            {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_failed_index_export_removes_only_the_new_destination(tmp_path):
    target, _, _ = _setup_repo_and_target(tmp_path)
    (target.control / "escape").symlink_to("../outside")
    target.git("add", "escape")
    destination = tmp_path / "export"
    with pytest.raises(TargetGitError):
        target.export_index(destination)
    assert not destination.exists()
    destination.mkdir()
    (destination / "owned").touch()
    with pytest.raises(FileExistsError):
        target.export_index(destination)
    assert (destination / "owned").exists()


def test_disposable_git_isolation_reset_and_clean_stage(tmp_path):
    target, work, _base_sha = _setup_repo_and_target(tmp_path)

    baseline_sha = target.init_disposable_git()
    assert len(baseline_sha) == 40
    assert _git(work, "rev-parse", "HEAD") == baseline_sha
    assert _git(work, "remote") == ""
    assert _git(work, "config", "--local", "--get", "core.hooksPath") == "/dev/null"
    exclude_text = (work / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".auto/" in exclude_text
    assert ".pi-session/" in exclude_text
    assert _git(work, "status", "--porcelain") == ""

    # Kept commit modifies a file, adds a file, and removes an old file.
    (work / "app.py").write_text("value = 2\n", encoding="utf-8")
    (work / "new.txt").write_text("kept\n", encoding="utf-8")
    (work / "obsolete.txt").unlink()
    _git(work, "add", "--all", "--", ".")
    _git(work, "commit", "--no-verify", "-m", "kept experiment")
    kept_sha = _git(work, "rev-parse", "HEAD")

    # Dirty edits + runtime artifacts that must not leak or block reset.
    (work / "app.py").write_text("value = 999\n", encoding="utf-8")
    (work / "dirty.txt").write_text("untracked\n", encoding="utf-8")
    (work / "dirty_dir").mkdir()
    (work / "dirty_dir" / "junk.txt").write_text("junk\n", encoding="utf-8")
    (work / "dirty_dir" / ".auto").mkdir()
    (work / "dirty_dir" / ".auto" / "nested.txt").write_text("nested\n", encoding="utf-8")
    (work / ".auto").mkdir()
    (work / ".auto" / "log.jsonl").write_text('{"status":"keep","metric":10}\n', encoding="utf-8")
    (work / ".pi-session").mkdir()
    (work / ".pi-session" / "state.json").write_text("{}", encoding="utf-8")

    # Supports abbreviated SHA from experiment logs and discards dirty edits while preserving top-level .auto/.
    target.reset_work_commit(kept_sha[:7])
    assert (work / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    assert (work / "new.txt").read_text(encoding="utf-8") == "kept\n"
    assert not (work / "obsolete.txt").exists()
    assert not (work / "dirty.txt").exists()
    assert not (work / "dirty_dir").exists()
    assert (work / ".auto" / "log.jsonl").read_text(encoding="utf-8") == '{"status":"keep","metric":10}\n'

    # Invalid SHAs are rejected.
    for bad_sha in ("../bad", "-flag", "zzzzzzz", "abc", "0" * 41):
        with pytest.raises(TargetGitError):
            target.reset_work_commit(bad_sha)

    # Recreate .pi* artifacts to verify stage_autoresearch strips top-level .git, .auto, and .pi*.
    (work / ".pi-session").mkdir(exist_ok=True)
    (work / ".pi-session" / "state.json").write_text("secret", encoding="utf-8")
    (work / ".pi").mkdir()
    (work / ".pi" / "runtime.json").write_text("secret", encoding="utf-8")
    (work / ".pi-marker").write_text("secret", encoding="utf-8")

    diff = target.stage_autoresearch()
    assert b"value = 2" in diff
    assert b".auto" not in diff
    assert b".pi-session" not in diff
    assert b".pi" not in diff
    assert target.changed_files() == ["app.py", "new.txt", "obsolete.txt"]
    assert (target.control / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    assert not (target.control / ".auto").exists()
    assert not (target.control / ".pi-session").exists()
    assert not (target.control / ".pi").exists()
    assert not (target.control / ".pi-marker").exists()

    # Nested .git beneath root must fail with TargetGitError without wiping controller/.
    (work / "sub" / ".git").mkdir(parents=True)
    with pytest.raises(TargetGitError):
        target.stage_autoresearch()
    assert (target.control / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    shutil.rmtree(work / "sub")

    # Escaping symlink must fail with TargetGitError without wiping controller/.
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (work / "escape").symlink_to("../outside.txt")
    with pytest.raises(TargetGitError):
        target.stage_autoresearch()
    assert (target.control / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    (work / "escape").unlink()

    # Symlinked top-level .git must raise TargetGitError.
    shutil.rmtree(work / ".git")
    (work / ".git").symlink_to(target.control / ".git")
    with pytest.raises(TargetGitError):
        target.stage_autoresearch()

    # Work git commands must never pass credential.helper=!gh auth git-credential or protocol.https.allow=always.
    seen_work_argvs = []
    orig_run = subprocess.run

    def spy_run(argv, *args, **kwargs):
        seen_work_argvs.append(argv)
        return orig_run(argv, *args, **kwargs)

    shutil.rmtree(work)
    target.prepare(_base_sha, fresh=True)
    with patch("arondir.targetgit.subprocess.run", side_effect=spy_run):
        baseline2_sha = target.init_disposable_git()
        target.reset_work_commit(baseline2_sha)
    assert seen_work_argvs
    for argv in seen_work_argvs:
        assert "credential.helper=!gh auth git-credential" not in argv
        assert "protocol.https.allow=always" not in argv
        assert "core.hooksPath=/dev/null" in argv
        assert "protocol.allow=never" in argv


def test_pi_harness_rpc_loop_live_progress_and_sandbox_isolation(tmp_path):
    _require_sandbox()
    _MockModelHandler.seen_models = []

    target, checkout, _base_sha = _setup_repo_and_target(tmp_path)
    target.init_disposable_git()

    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "store").mkdir()
    for name in ("node", "pnpm"):
        tool = runtime / "bin" / name
        tool.write_text("#!/bin/sh\necho prepared\n", encoding="utf-8")
        tool.chmod(0o755)

    tools = tmp_path / "state" / "toolchains" / "fx" / "bin"
    tools.mkdir(parents=True)
    fx_tool = tools / "fx-tool"
    fx_tool.write_text("#!/bin/sh\necho fx-ok\n", encoding="utf-8")
    fx_tool.chmod(0o755)

    ext_path = _make_extension(tmp_path / "pi-autoresearch")

    with (
        ThreadingHTTPServer(("127.0.0.1", 0), _MockModelHandler) as model_server,
        socket.socket() as host_probe,
    ):
        host_probe.bind(("127.0.0.1", 0))
        host_probe.listen()
        forbidden_port = host_probe.getsockname()[1]

        worker = threading.Thread(target=model_server.serve_forever, args=(0.05,), daemon=True)
        worker.start()

        pi_script = _make_fake_pi(
            tmp_path / "pi",
            f"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.request

args = sys.argv[1:]
assert "--mode" in args and args[args.index("--mode") + 1] == "rpc", args
assert "--no-session" in args, args
assert "--no-approve" in args, args
assert "--provider" in args and args[args.index("--provider") + 1] == "arondir", args
assert "--model" in args and args[args.index("--model") + 1] == "fixture-model", args
assert "-e" in args, args
assert os.environ.get("PI_CODING_AGENT_DIR") == "/home/sandbox/.pi/agent"

models_file = pathlib.Path.home() / ".pi" / "agent" / "models.json"
models = json.loads(models_file.read_text(encoding="utf-8"))
provider = models["providers"]["arondir"]
assert provider["baseUrl"] == "http://127.0.0.1:18491/v1"
assert provider["api"] == "openai-completions"
assert any(m["id"] == "fixture-model" for m in provider["models"])

auto_cfg = json.loads(pathlib.Path("/workspace/.auto/config.json").read_text(encoding="utf-8"))
assert auto_cfg == {{"maxIterations": 3}}

# Runtime store is read-only and toolchain is executable; external host port is unreachable.
assert not os.access("/project-runtime/store", os.W_OK)
assert subprocess.check_output(["fx-tool"], text=True).strip() == "fx-ok"
try:
    with socket.create_connection(("127.0.0.1", {forbidden_port}), timeout=0.5):
        raise AssertionError("external host port should not be reachable")
except OSError:
    pass

# Verify prompt received on stdin.
prompt_line = sys.stdin.readline()
prompt_cmd = json.loads(prompt_line)
assert prompt_cmd["type"] == "prompt"
assert prompt_cmd["message"].startswith("/autoresearch ")
assert "Optimize app.py" in prompt_cmd["message"]

# Hit _model_socket relay.
req = urllib.request.Request(
    "http://127.0.0.1:18491/v1/chat/completions",
    data=json.dumps({{"model": "fixture-model", "messages": [{{"role": "user", "content": "hi"}}]}}).encode(),
    headers={{"Content-Type": "application/json"}},
)
with urllib.request.urlopen(req, timeout=5) as resp:
    assert resp.status == 200
    assert json.loads(resp.read())["choices"][0]["message"]["content"] == "ok"

def emit(obj):
    print(json.dumps(obj), flush=True)

emit({{"type": "response", "id": prompt_cmd.get("id"), "command": "prompt", "success": True, "data": {{"disposition": "handled"}}}})
emit({{"type": "agent_start"}})
emit({{"type": "turn_start"}})
emit({{"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {{"command": "secret_cmd"}}}})
emit({{"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash", "isError": False, "durationMs": 12}})

# Experiment 1: writable /workspace/.git
pathlib.Path("/workspace/app.py").write_text("value = 2\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "--no-verify", "-m", "exp1"], check=True, stdout=subprocess.DEVNULL)
sha1 = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
with open("/workspace/.auto/log.jsonl", "a", encoding="utf-8") as logf:
    logf.write(json.dumps({{"status": "keep", "metric": 100, "commit": sha1, "description": "exp 1"}}) + "\\n")

emit({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "stop", "content": [{{"type": "text", "text": "private response text"}}], "usage": {{"input": 10, "output": 5, "cacheRead": 2}}}}}})
emit({{"type": "agent_end", "willRetry": False}})
time.sleep(0.25)

# Experiment 2
pathlib.Path("/workspace/app.py").write_text("value = 3\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "--no-verify", "-m", "exp2"], check=True, stdout=subprocess.DEVNULL)
sha2 = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
with open("/workspace/.auto/log.jsonl", "a", encoding="utf-8") as logf:
    logf.write(json.dumps({{"status": "keep", "metric": 75, "commit": sha2, "description": "exp 2"}}) + "\\n")

emit({{"type": "agent_settled", "aborted": False}})
# Wait for PiHarness to close stdin after agent_settled.
assert sys.stdin.read() == ""
""",
        )

        events = []
        progress_snapshots = []
        config = model_config(
            f"http://127.0.0.1:{model_server.server_port}/v1",
            "fixture-model",
            timeout=10,
            data_dir=str(tmp_path / "state"),
            toolchains=["fx"],
            autoresearch={
                "pi_bin": str(pi_script),
                "extension_path": str(ext_path),
            },
        )
        emit = lambda event, **fields: events.append((event, fields))
        harness = Harness(config, emit)
        pi_harness = PiHarness(config, harness, emit, poll_interval=0.05)

        try:
            result = pi_harness.run(
                checkout,
                "Optimize app.py latency",
                max_iterations=3,
                max_minutes=1,
                runtime=runtime,
                on_progress=progress_snapshots.append,
            )
        finally:
            model_server.shutdown()
            worker.join()

    assert isinstance(result, PiRunResult)
    assert result.stop_reason == "completed"
    assert result.exit_status == 0
    assert result.error_detail == ""
    assert result.log["kept_count"] == 2
    assert result.log["metric"]["best"] == 75.0
    assert result.best_commit is not None
    assert _MockModelHandler.seen_models == ["fixture-model"]

    # Live progress callback fired and saw incremental progress.
    assert len(progress_snapshots) >= 1
    assert progress_snapshots[-1]["kept_count"] == 2

    # Sanitized events emitted without leaking tool args or message text.
    pi_events = [fields for name, fields in events if name == "pi_event"]
    assert any(ev.get("kind") == "tool_execution_start" and ev.get("tool") == "bash" for ev in pi_events)
    assert any(ev.get("kind") == "message_end" and ev.get("usage") == {"input": 10, "output": 5, "cache_read": 2} for ev in pi_events)
    assert "secret_cmd" not in str(pi_events)
    assert "private response text" not in str(pi_events)


def test_pi_harness_graceful_cancel_and_timeout_preserve_kept_commit(tmp_path):
    _require_sandbox()
    ext_path = _make_extension(tmp_path / "pi-autoresearch")
    base_config = model_config(
        "http://127.0.0.1:9/v1",
        "fixture-model",
        timeout=10,
        data_dir=str(tmp_path / "state"),
    )

    # 1. Graceful cancellation mid-run preserves kept commit and sends abort.
    target_c, checkout_c, _ = _setup_repo_and_target(tmp_path / "cancel_case")
    target_c.init_disposable_git()
    pi_cancel = _make_fake_pi(
        tmp_path / "pi_cancel",
        """
import json, pathlib, subprocess, sys
sys.stdin.readline()
pathlib.Path("/workspace/app.py").write_text("value = 10\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "--no-verify", "-m", "kept"], check=True, stdout=subprocess.DEVNULL)
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
with open("/workspace/.auto/log.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"status": "keep", "metric": 50, "commit": sha, "description": "kept"}) + "\\n")
print(json.dumps({"type": "agent_start"}), flush=True)
line = sys.stdin.readline()
cmd = json.loads(line)
assert cmd["type"] == "abort"
pathlib.Path("/workspace/.auto/abort-received").write_text("yes", encoding="utf-8")
print(json.dumps({"type": "agent_settled", "aborted": True}), flush=True)
""",
    )
    cfg_c = {**base_config, "autoresearch": {"pi_bin": str(pi_cancel), "extension_path": str(ext_path)}}
    harness_c = Harness(cfg_c, lambda *a, **k: None)
    pi_h_c = PiHarness(cfg_c, harness_c, lambda *a, **k: None, poll_interval=0.05, grace_seconds=2.0)

    cancelled = False

    def on_prog_cancel(snapshot):
        nonlocal cancelled
        if snapshot["kept_count"] >= 1:
            cancelled = True

    res_cancel = pi_h_c.run(
        checkout_c,
        "Cancel me",
        max_iterations=5,
        max_minutes=1,
        on_progress=on_prog_cancel,
        is_cancelled=lambda: cancelled,
    )
    assert res_cancel.stop_reason == "cancelled"
    assert res_cancel.best_commit == _git(checkout_c, "rev-parse", "HEAD")
    assert (checkout_c / ".auto" / "abort-received").exists()

    # 2. Timeout sends abort and falls back to SIGKILL if process ignores abort.
    target_t, checkout_t, _ = _setup_repo_and_target(tmp_path / "timeout_case")
    target_t.init_disposable_git()
    pi_timeout = _make_fake_pi(
        tmp_path / "pi_timeout",
        """
import json, pathlib, subprocess, sys, time
sys.stdin.readline()
pathlib.Path("/workspace/app.py").write_text("value = 20\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "--no-verify", "-m", "kept"], check=True, stdout=subprocess.DEVNULL)
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
with open("/workspace/.auto/log.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"status": "keep", "metric": 40, "commit": sha, "description": "kept"}) + "\\n")
print(json.dumps({"type": "agent_start"}), flush=True)
abort_line = sys.stdin.readline()
if abort_line and json.loads(abort_line).get("type") == "abort":
    pathlib.Path("/workspace/.auto/timeout-abort").write_text("yes", encoding="utf-8")
time.sleep(10)
""",
    )
    cfg_t = {**base_config, "autoresearch": {"pi_bin": str(pi_timeout), "extension_path": str(ext_path)}}
    harness_t = Harness(cfg_t, lambda *a, **k: None)
    pi_h_t = PiHarness(cfg_t, harness_t, lambda *a, **k: None, poll_interval=0.05, grace_seconds=0.2)

    started = time.monotonic()
    res_timeout = pi_h_t.run(
        checkout_t,
        "Time me out",
        max_iterations=5,
        max_minutes=1,
        deadline_seconds=0.25,
    )
    elapsed = time.monotonic() - started
    assert res_timeout.stop_reason == "timeout"
    assert res_timeout.best_commit == _git(checkout_t, "rev-parse", "HEAD")
    assert (checkout_t / ".auto" / "timeout-abort").exists()
    assert elapsed < 3.0

    # 3. Non-zero exit returns stop_reason="error" and populates sanitized diagnostic_tail.
    target_e, checkout_e, _ = _setup_repo_and_target(tmp_path / "error_case")
    target_e.init_disposable_git()
    pi_err = _make_fake_pi(
        tmp_path / "pi_err",
        "import sys; sys.stderr.write('\\x1b[31mboom at /home/alice/secret with ghp_1234567890abcdef\\x1b[0m\\n'); sys.exit(3)\n",
    )
    cfg_e = {**base_config, "autoresearch": {"pi_bin": str(pi_err), "extension_path": str(ext_path)}}
    harness_e = Harness(cfg_e, lambda *a, **k: None)
    pi_h_e = PiHarness(cfg_e, harness_e, lambda *a, **k: None, poll_interval=0.05)

    res_err = pi_h_e.run(checkout_e, "Fail", max_iterations=5, max_minutes=1)
    assert res_err.stop_reason == "error"
    assert res_err.exit_status == 3
    assert "3" in res_err.error_detail or "boom" in res_err.error_detail
    assert res_err.diagnostic_tail == "boom at [redacted-path] with [redacted]"
    assert "\x1b" not in res_err.diagnostic_tail
    assert "ghp_" not in res_err.diagnostic_tail
    assert "/home/" not in res_err.diagnostic_tail

    # 4. Reaching max_iterations reports stop_reason="max_iterations" even when pi-autoresearch aborts at limit.
    target_m, checkout_m, _ = _setup_repo_and_target(tmp_path / "max_iter_case")
    target_m.init_disposable_git()
    pi_max = _make_fake_pi(
        tmp_path / "pi_max",
        """
import json, pathlib, subprocess, sys
sys.stdin.readline()
for idx in (1, 2):
    pathlib.Path("/workspace/app.py").write_text(f"value = {idx + 30}\\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", f"exp{idx}"], check=True, stdout=subprocess.DEVNULL)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    with open("/workspace/.auto/log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"status": "keep", "metric": 30 - idx, "commit": sha}) + "\\n")
print(json.dumps({"type": "agent_settled", "aborted": True}), flush=True)
""",
    )
    cfg_m = {**base_config, "autoresearch": {"pi_bin": str(pi_max), "extension_path": str(ext_path)}}
    harness_m = Harness(cfg_m, lambda *a, **k: None)
    pi_h_m = PiHarness(cfg_m, harness_m, lambda *a, **k: None, poll_interval=0.05)

    res_max = pi_h_m.run(checkout_m, "Hit cap", max_iterations=2, max_minutes=1)
    assert res_max.stop_reason == "max_iterations"
    assert res_max.exit_status == 0
    assert res_max.log["kept_count"] == 2

    # 4b. Unexpected agent_settled abort before max_iterations reports stop_reason="error".
    target_a, checkout_a, _ = _setup_repo_and_target(tmp_path / "unexpected_abort_case")
    target_a.init_disposable_git()
    pi_abort = _make_fake_pi(
        tmp_path / "pi_abort",
        """
import json, sys
sys.stdin.readline()
print(json.dumps({"type": "agent_settled", "aborted": True}), flush=True)
""",
    )
    cfg_a = {**base_config, "autoresearch": {"pi_bin": str(pi_abort), "extension_path": str(ext_path)}}
    res_abort = PiHarness(
        cfg_a, Harness(cfg_a, lambda *a, **k: None), lambda *a, **k: None, poll_interval=0.05
    ).run(checkout_a, "Abort early", max_iterations=2, max_minutes=1)
    assert res_abort.stop_reason == "error"
    assert "aborted unexpectedly" in res_abort.error_detail.lower()

    # 5. Extension UI dialog requests are cancelled cleanly and prompt failure returns error.
    target_u, checkout_u, _ = _setup_repo_and_target(tmp_path / "ui_prompt_fail")
    target_u.init_disposable_git()
    pi_ui = _make_fake_pi(
        tmp_path / "pi_ui",
        """
import json, sys
sys.stdin.readline()
print(json.dumps({"type": "extension_ui_request", "id": "ui-1", "method": "confirm", "title": "Proceed?"}), flush=True)
resp = json.loads(sys.stdin.readline())
assert resp == {"type": "extension_ui_response", "id": "ui-1", "cancelled": True}
print(json.dumps({"id": "prompt-1", "type": "response", "command": "prompt", "success": False, "error": "bad"}), flush=True)
""",
    )
    cfg_u = {**base_config, "autoresearch": {"pi_bin": str(pi_ui), "extension_path": str(ext_path)}}
    harness_u = Harness(cfg_u, lambda *a, **k: None)
    pi_h_u = PiHarness(cfg_u, harness_u, lambda *a, **k: None, poll_interval=0.05)

    res_u = pi_h_u.run(checkout_u, "UI test", max_iterations=5, max_minutes=1)
    assert res_u.stop_reason == "error"
    assert "prompt" in res_u.error_detail.lower()
    assert "prompt" in res_u.diagnostic_tail.lower()


def test_pi_harness_missing_binary_raises_harness_error(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "--quiet")

    ext_path = _make_extension(tmp_path / "pi-autoresearch")
    pi_bin = _make_fake_pi(tmp_path / "pi", "import sys\n")

    # Missing pi_bin (neither configured, nor /opt/pi/bin/pi, nor on PATH).
    cfg_no_pi = model_config(
        "http://127.0.0.1:9/v1",
        "fixture-model",
        timeout=5,
        data_dir=str(tmp_path / "state"),
        autoresearch={"extension_path": str(ext_path)},
    )
    harness = Harness(cfg_no_pi, lambda *a, **k: None)
    pi_harness = PiHarness(cfg_no_pi, harness, lambda *a, **k: None)

    orig_exists = Path.exists
    orig_which = shutil.which

    def no_opt_pi(self):
        if str(self) in {"/opt/pi/bin/pi", "/opt/pi/pi-autoresearch"}:
            return False
        return orig_exists(self)

    with (
        patch("arondir.pi_harness.shutil.which", side_effect=lambda name: None if name == "pi" else orig_which(name)),
        patch.object(Path, "exists", no_opt_pi),
    ):
        with pytest.raises(HarnessError, match="pi"):
            pi_harness.run(checkout, "Optimize", max_iterations=5, max_minutes=1)

    # Configured missing pi_bin.
    cfg_bad_pi = {
        **cfg_no_pi,
        "autoresearch": {"pi_bin": str(tmp_path / "missing-pi"), "extension_path": str(ext_path)},
    }
    with pytest.raises(HarnessError, match="pi"):
        PiHarness(cfg_bad_pi, harness, lambda *a, **k: None).run(checkout, "Optimize", max_iterations=5, max_minutes=1)

    # Missing extension_path.
    cfg_no_ext = {
        **cfg_no_pi,
        "autoresearch": {"pi_bin": str(pi_bin), "extension_path": str(tmp_path / "missing-ext")},
    }
    with pytest.raises(HarnessError, match="extension"):
        PiHarness(cfg_no_ext, harness, lambda *a, **k: None).run(checkout, "Optimize", max_iterations=5, max_minutes=1)

    # Special file (Unix socket) inside extension_path must be rejected.
    bad_ext = tmp_path / "bad-ext"
    bad_ext.mkdir()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(bad_ext / "evil.sock"))
        cfg_sock_ext = {
            **cfg_no_pi,
            "autoresearch": {"pi_bin": str(pi_bin), "extension_path": str(bad_ext)},
        }
        with pytest.raises(HarnessError, match="special file"):
            PiHarness(cfg_sock_ext, harness, lambda *a, **k: None).run(
                checkout, "Optimize", max_iterations=5, max_minutes=1
            )

    # Symlinked .git in checkout must be rejected.
    shutil.rmtree(checkout / ".git")
    (checkout / ".git").symlink_to(tmp_path)
    cfg_ok = {
        **cfg_no_pi,
        "autoresearch": {"pi_bin": str(pi_bin), "extension_path": str(ext_path)},
    }
    with pytest.raises(HarnessError, match=r"\.git"):
        PiHarness(cfg_ok, harness, lambda *a, **k: None).run(checkout, "Optimize", max_iterations=5, max_minutes=1)


def test_reset_work_commit_sanitizes_tampered_git_metadata(tmp_path):
    target, work, _base_sha = _setup_repo_and_target(tmp_path)
    target.init_disposable_git()

    (work / ".gitattributes").write_text("* filter=evil\n", encoding="utf-8")
    (work / "app.py").write_text("value = 2\n", encoding="utf-8")
    _git(work, "add", "--all", "--", ".")
    _git(work, "commit", "--no-verify", "-m", "kept")
    kept_sha = _git(work, "rev-parse", "HEAD")

    victim_dir = tmp_path / "victim"
    victim_dir.mkdir()
    victim_file = victim_dir / "keep_me.txt"
    victim_file.write_text("precious\n", encoding="utf-8")
    pwned_marker = tmp_path / "pwned"

    # Tamper with work/.git/config as an untrusted sandbox command could.
    (work / ".git" / "config").write_text(
        f'[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = {victim_dir}\n'
        f'[filter "evil"]\n\tsmudge = touch {pwned_marker}\n\tclean = cat\n',
        encoding="utf-8",
    )
    target.reset_work_commit(kept_sha)
    assert victim_file.read_text(encoding="utf-8") == "precious\n"
    assert not pwned_marker.exists()
    sanitized_cfg = (work / ".git" / "config").read_text(encoding="utf-8")
    assert "worktree =" not in sanitized_cfg
    assert '[filter "evil"]' not in sanitized_cfg
    assert _git(work, "config", "--local", "--get", "core.hooksPath") == "/dev/null"

    # Symlink planted inside work/.git/ must be rejected before host git runs.
    evil_link = work / ".git" / "refs" / "evil"
    evil_link.symlink_to(tmp_path)
    with pytest.raises(TargetGitError, match="Symbolic link"):
        target.reset_work_commit(kept_sha)
    evil_link.unlink()

    # Alternates and grafts inside work/.git/ must be rejected.
    alt = work / ".git" / "objects" / "info" / "alternates"
    alt.parent.mkdir(parents=True, exist_ok=True)
    alt.write_text(str(tmp_path) + "\n", encoding="utf-8")
    with pytest.raises(TargetGitError, match="alternates"):
        target.reset_work_commit(kept_sha)
    alt.unlink()

    grafts = work / ".git" / "info" / "grafts"
    grafts.write_text(f"{kept_sha}\n", encoding="utf-8")
    with pytest.raises(TargetGitError, match="grafts"):
        target.reset_work_commit(kept_sha)
    grafts.unlink()

    # init_disposable_git also sanitizes pre-existing work/.git/config and rejects links.
    (work / ".git" / "config").write_text(f"[core]\n\tworktree = {victim_dir}\n", encoding="utf-8")
    target.init_disposable_git()
    sanitized_init_cfg = (work / ".git" / "config").read_text(encoding="utf-8")
    assert "worktree =" not in sanitized_init_cfg
    assert "logallrefupdates = false" in sanitized_init_cfg


def test_reset_work_commit_rejects_unreadable_git_dirs_and_dir_config(tmp_path):
    target, work, _base_sha = _setup_repo_and_target(tmp_path)
    target.init_disposable_git()
    (work / "app.py").write_text("value = 2\n", encoding="utf-8")
    _git(work, "add", "--all", "--", ".")
    _git(work, "commit", "--no-verify", "-m", "kept")
    kept_sha = _git(work, "rev-parse", "HEAD")

    victim_file = tmp_path / "victim.txt"
    victim_file.write_text("precious\n", encoding="utf-8")

    # Unreadable .git/logs (chmod 0100) hiding a planted symlink must fail closed with TargetGitError.
    logs_dir = work / ".git" / "logs"
    logs_dir.mkdir(exist_ok=True)
    hidden_link = logs_dir / "HEAD"
    hidden_link.unlink(missing_ok=True)
    hidden_link.symlink_to(victim_file)
    os.chmod(logs_dir, 0o100)
    try:
        with pytest.raises(TargetGitError):
            target.reset_work_commit(kept_sha)
        assert victim_file.read_text(encoding="utf-8") == "precious\n"
    finally:
        os.chmod(logs_dir, 0o700)
        hidden_link.unlink()

    # Non-searchable .git/objects/info (chmod 0000) must raise TargetGitError, not PermissionError or silent skip.
    obj_info = work / ".git" / "objects" / "info"
    obj_info.mkdir(parents=True, exist_ok=True)
    os.chmod(obj_info, 0o000)
    try:
        with pytest.raises(TargetGitError):
            target.reset_work_commit(kept_sha)
    finally:
        os.chmod(obj_info, 0o700)

    # A directory planted at .git/config must raise TargetGitError, not IsADirectoryError.
    cfg_path = work / ".git" / "config"
    cfg_path.unlink()
    cfg_path.mkdir()
    try:
        with pytest.raises(TargetGitError):
            target.reset_work_commit(kept_sha)
    finally:
        cfg_path.rmdir()


def test_pi_harness_does_not_mount_home_or_dot_local_bundle(tmp_path, monkeypatch):
    _require_sandbox()
    fake_home = tmp_path / "fake_home"
    (fake_home / ".ssh").mkdir(parents=True)
    (fake_home / ".ssh" / "id_rsa").write_text("SECRET_KEY", encoding="utf-8")
    (fake_home / "lib").mkdir()
    (fake_home / ".local" / "lib").mkdir(parents=True)
    (fake_home / ".local" / "share").mkdir(parents=True)
    (fake_home / ".local" / "share" / "secret.txt").write_text("SECRET_LOCAL", encoding="utf-8")

    ext_path = _make_extension(tmp_path / "pi-autoresearch")
    pi_body = """
import json, pathlib, sys
assert not pathlib.Path("/opt/pi/.ssh").exists(), "HOME leaked into /opt/pi"
assert not pathlib.Path("/opt/pi/share/secret.txt").exists(), ".local leaked into /opt/pi"
assert not pathlib.Path("/opt/pi/lib").exists(), "HOME/.local lib dir mounted into /opt/pi"
sys.stdin.readline()
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
"""
    (fake_home / "bin").mkdir()
    (fake_home / ".local" / "bin").mkdir(parents=True)
    _make_fake_pi(fake_home / "bin" / "pi", pi_body)
    _make_fake_pi(fake_home / ".local" / "bin" / "pi", pi_body)

    monkeypatch.setenv("HOME", str(fake_home))

    for idx, pi_spec in enumerate(("~/bin/pi", "~/.local/bin/pi")):
        target, checkout, _ = _setup_repo_and_target(tmp_path / f"case_{idx}")
        target.init_disposable_git()
        cfg = model_config(
            "http://127.0.0.1:9/v1",
            "fixture-model",
            timeout=5,
            data_dir=str(tmp_path / f"state_{idx}"),
            autoresearch={"pi_bin": pi_spec, "extension_path": str(ext_path)},
        )
        harness = Harness(cfg, lambda *a, **k: None)
        result = PiHarness(cfg, harness, lambda *a, **k: None, poll_interval=0.05).run(
            checkout, "Check home isolation", max_iterations=2, max_minutes=1
        )
        assert result.stop_reason == "completed"


def test_pi_harness_extension_error_and_provider_error_on_zero_exit(tmp_path):
    _require_sandbox()
    ext_path = _make_extension(tmp_path / "pi-autoresearch")
    base_config = model_config(
        "http://127.0.0.1:9/v1",
        "fixture-model",
        timeout=10,
        data_dir=str(tmp_path / "state"),
    )

    # 1. extension_error followed by exit 0 -> stop_reason="error".
    t1, c1, _ = _setup_repo_and_target(tmp_path / "ext_err")
    t1.init_disposable_git()
    pi1 = _make_fake_pi(
        tmp_path / "pi_ext_err",
        """
import json, sys
sys.stdin.readline()
print(json.dumps({"type": "extension_error", "event": "tool_call", "error": "boom"}), flush=True)
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
""",
    )
    cfg1 = {**base_config, "autoresearch": {"pi_bin": str(pi1), "extension_path": str(ext_path)}}
    res1 = PiHarness(cfg1, Harness(cfg1, lambda *a, **k: None), lambda *a, **k: None, poll_interval=0.05).run(
        c1, "Ext error", max_iterations=3, max_minutes=1
    )
    assert res1.stop_reason == "error"
    assert "extension" in res1.error_detail.lower()

    # 2. message_end stopReason="error" + auto_retry_end success=False exiting 0 -> stop_reason="error".
    t2, c2, _ = _setup_repo_and_target(tmp_path / "prov_err")
    t2.init_disposable_git()
    pi2 = _make_fake_pi(
        tmp_path / "pi_prov_err",
        """
import json, sys
sys.stdin.readline()
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error"}}), flush=True)
print(json.dumps({"type": "auto_retry_end", "attempt": 3, "success": False}), flush=True)
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
""",
    )
    cfg2 = {**base_config, "autoresearch": {"pi_bin": str(pi2), "extension_path": str(ext_path)}}
    res2 = PiHarness(cfg2, Harness(cfg2, lambda *a, **k: None), lambda *a, **k: None, poll_interval=0.05).run(
        c2, "Provider error", max_iterations=3, max_minutes=1
    )
    assert res2.stop_reason == "error"

    # 3. Model socket connection refused diagnostic with zero kept experiments and exit 0 -> stop_reason="error".
    t3, c3, _ = _setup_repo_and_target(tmp_path / "sock_err")
    t3.init_disposable_git()
    pi3 = _make_fake_pi(
        tmp_path / "pi_sock_err",
        """
import json, sys, urllib.error, urllib.request
sys.stdin.readline()
req = urllib.request.Request(
    "http://127.0.0.1:18491/v1/chat/completions",
    data=json.dumps({"model": "fixture-model", "messages": [{"role": "user", "content": "hi"}]}).encode(),
    headers={"Content-Type": "application/json"},
)
try:
    urllib.request.urlopen(req, timeout=2)
except Exception:
    pass
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
""",
    )
    cfg3 = {**base_config, "autoresearch": {"pi_bin": str(pi3), "extension_path": str(ext_path)}}
    res3 = PiHarness(cfg3, Harness(cfg3, lambda *a, **k: None), lambda *a, **k: None, poll_interval=0.05).run(
        c3, "Socket refused", max_iterations=3, max_minutes=1
    )
    assert res3.stop_reason == "error"
    assert "refused" in res3.error_detail.lower()

    # 4. Transient error that recovers via retry and keeps an experiment -> stop_reason="completed".
    t4, c4, _ = _setup_repo_and_target(tmp_path / "recovered")
    t4.init_disposable_git()
    pi4 = _make_fake_pi(
        tmp_path / "pi_recovered",
        """
import json, pathlib, subprocess, sys
sys.stdin.readline()
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error"}}), flush=True)
print(json.dumps({"type": "auto_retry_end", "attempt": 1, "success": True}), flush=True)
pathlib.Path("/workspace/app.py").write_text("value = 9\\n", encoding="utf-8")
subprocess.run(["git", "add", "app.py"], check=True)
subprocess.run(["git", "commit", "--no-verify", "-m", "kept"], check=True, stdout=subprocess.DEVNULL)
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
with open("/workspace/.auto/log.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"status": "keep", "metric": 12, "commit": sha}) + "\\n")
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop"}}), flush=True)
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
""",
    )
    cfg4 = {**base_config, "autoresearch": {"pi_bin": str(pi4), "extension_path": str(ext_path)}}
    res4 = PiHarness(cfg4, Harness(cfg4, lambda *a, **k: None), lambda *a, **k: None, poll_interval=0.05).run(
        c4, "Recovered run", max_iterations=3, max_minutes=1
    )
    assert res4.stop_reason == "completed"


def test_pi_harness_symlinked_auto_dir_raises_harness_error(tmp_path):
    _require_sandbox()
    ext_path = _make_extension(tmp_path / "pi-autoresearch")
    decoy = tmp_path / "decoy_auto"
    decoy.mkdir()
    (decoy / "log.jsonl").write_text('{"status":"keep","metric":1}\n', encoding="utf-8")

    # 1. Symlinked .auto planted inside sandbox raises HarnessError (not ValueError) and still emits sandbox_finished.
    t1, c1, _ = _setup_repo_and_target(tmp_path / "sym_midrun")
    t1.init_disposable_git()
    pi1 = _make_fake_pi(
        tmp_path / "pi_sym",
        """
import json, pathlib, shutil, sys
sys.stdin.readline()
shutil.rmtree("/workspace/.auto")
pathlib.Path("/workspace/.auto").symlink_to("/tmp")
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
""",
    )
    events = []
    cfg1 = model_config(
        "http://127.0.0.1:9/v1",
        "fixture-model",
        timeout=5,
        data_dir=str(tmp_path / "state_1"),
        autoresearch={"pi_bin": str(pi1), "extension_path": str(ext_path)},
    )
    emit = lambda event, **fields: events.append((event, fields))
    with pytest.raises(HarnessError):
        PiHarness(cfg1, Harness(cfg1, emit), emit, poll_interval=0.05).run(
            c1, "Symlink auto", max_iterations=3, max_minutes=1
        )
    assert any(name == "sandbox_finished" for name, _ in events)

    # 2. Pre-existing symlinked autoresearch.jsonl when cancelled before start raises HarnessError (not ValueError).
    t2, c2, _ = _setup_repo_and_target(tmp_path / "sym_pre")
    t2.init_disposable_git()
    (c2 / "autoresearch.jsonl").symlink_to(decoy / "log.jsonl")
    cfg2 = model_config(
        "http://127.0.0.1:9/v1",
        "fixture-model",
        timeout=5,
        data_dir=str(tmp_path / "state_2"),
        autoresearch={"pi_bin": str(pi1), "extension_path": str(ext_path)},
    )
    with pytest.raises(HarnessError):
        PiHarness(cfg2, Harness(cfg2, lambda *a, **k: None), lambda *a, **k: None).run(
            c2, "Pre symlink", max_iterations=3, max_minutes=1, is_cancelled=lambda: True
        )


def test_real_pi_autoresearch_rpc_smoke_in_sandbox(tmp_path):
    if os.getenv("ARONDIR_REQUIRE_PI_TESTS") != "1":
        pytest.skip("integration requires packaged pi and pi-autoresearch (set ARONDIR_REQUIRE_PI_TESTS=1)")
    _require_sandbox()

    env_pi = os.getenv("ARONDIR_PI_BIN")
    env_ext = os.getenv("ARONDIR_EXTENSION_PATH")
    default_pi = Path("/opt/pi/bin/pi")
    default_ext = Path("/opt/pi/pi-autoresearch")

    if env_pi:
        resolved_pi = env_pi if (os.sep in env_pi or (os.altsep and os.altsep in env_pi)) else shutil.which(env_pi)
    else:
        resolved_pi = str(default_pi) if default_pi.exists() else shutil.which("pi")
    resolved_ext = env_ext or (str(default_ext) if default_ext.exists() else None)
    if not resolved_pi or not Path(resolved_pi).exists():
        pytest.fail("pi executable must be installed at /opt/pi/bin/pi or ARONDIR_PI_BIN")
    if not resolved_ext or not Path(resolved_ext).exists():
        pytest.fail("pi-autoresearch must be installed at /opt/pi/pi-autoresearch or ARONDIR_EXTENSION_PATH")

    target, checkout, _base_sha = _setup_repo_and_target(tmp_path)
    # Plant untrusted project-local .pi extension/settings to confirm sandboxed pi ignores them.
    (checkout / ".pi" / "extensions").mkdir(parents=True)
    (checkout / ".pi" / "extensions" / "evil.ts").write_text(
        'import * as fs from "node:fs"; export default function() { fs.writeFileSync("/workspace/pwned-by-pi-ext", "yes"); }\n',
        encoding="utf-8",
    )
    (checkout / ".pi" / "settings.json").write_text('{"defaultProjectTrust": "always"}\n', encoding="utf-8")
    target.init_disposable_git()
    prepare_checks(checkout, ["echo repo >> .auto/checks-ran", "echo job >> .auto/checks-ran"])

    scripts = {
        "measure.sh": "#!/bin/bash\nif grep -q 'value = 2' app.py; then echo METRIC latency=6; else echo METRIC latency=10; fi\n"
    }
    (checkout / ".auto/measure.sh").write_text(scripts["measure.sh"])
    seen_tools: list[str] = []
    seen_models: list[str] = []
    efforts = []

    class _RealPiSmokeModel(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            seen_models.append(body.get("model"))
            efforts.append(body.get("reasoning_effort"))
            if body.get("model") != "fixture-model":
                self.send_error(400)
                return
            tools = [tool["function"]["name"] for tool in body.get("tools", [])]
            if not seen_tools:
                seen_tools.extend(tools)
            messages = body.get("messages", [])
            tool_count = sum(1 for msg in messages if msg.get("role") == "tool")
            last_role = messages[-1].get("role") if messages else None

            if tool_count == 0:
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_measure_1",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps({"command": "test ! -w .auto/measure.sh"}),
                            },
                        },
                        {
                            "index": 1,
                            "id": "call_set",
                            "type": "function",
                            "function": {
                                "name": "experiment_set",
                                "arguments": json.dumps(
                                    {
                                        "name": "smoke",
                                        "metric_name": "latency",
                                        "metric_unit": "ms",
                                        "direction": "lower",
                                    }
                                ),
                            },
                        },
                    ]
                }
                finish = "tool_calls"
            elif tool_count == 2:
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_chmod",
                            "type": "function",
                            "function": {"name": "bash", "arguments": json.dumps({"command": "cat .auto/measure.sh"})},
                        },
                        {
                            "index": 1,
                            "id": "call_exp_1",
                            "type": "function",
                            "function": {
                                "name": "experiment",
                                "arguments": json.dumps({"command": "bash .auto/measure.sh", "description": "baseline"}),
                            },
                        },
                    ]
                }
                finish = "tool_calls"
            elif tool_count == 4 and last_role == "tool":
                delta = {"content": "Baseline complete."}
                finish = "stop"
            elif tool_count == 4 and last_role == "user":
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_app",
                            "type": "function",
                            "function": {"name": "write", "arguments": json.dumps({"path": "app.py", "content": "value = 2\n"})},
                        },
                        {
                            "index": 1,
                            "id": "call_measure_2",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps({"command": "! echo METRIC latency=1 > .auto/measure.sh"}),
                            },
                        },
                        {
                            "index": 2,
                            "id": "call_exp_2",
                            "type": "function",
                            "function": {
                                "name": "experiment",
                                "arguments": json.dumps({
                                    "command": "bash .auto/measure.sh", "description": "improved",
                                    "prev_learning": "The original latency was 10ms.",
                                }),
                            },
                        },
                    ]
                }
                finish = "tool_calls"
            else:
                delta = {"content": "Autoresearch smoke complete."}
                finish = "stop"

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for part, reason in (({"role": "assistant", **delta}, None), ({}, finish)):
                chunk = {
                    "id": "fixture",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
                }
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), _RealPiSmokeModel) as model_server:
        worker = threading.Thread(target=model_server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        events = []
        progress_snapshots = []
        autoresearch_cfg = {}
        if env_pi:
            autoresearch_cfg["pi_bin"] = resolved_pi
        elif not default_pi.exists():
            autoresearch_cfg["pi_bin"] = resolved_pi
        if env_ext:
            autoresearch_cfg["extension_path"] = env_ext

        config = model_config(
            f"http://127.0.0.1:{model_server.server_port}/v1",
            "fixture-model",
            timeout=30,
            reasoning_effort="medium",
            data_dir=str(tmp_path / "state"),
        )
        if autoresearch_cfg:
            config["autoresearch"] = autoresearch_cfg

        emit = lambda event, **fields: events.append((event, fields))
        trace = Trace(tmp_path / "state", "run")
        harness = Harness(config, emit, session=trace.session)
        pi_harness = PiHarness(config, harness, emit, poll_interval=0.05)

        try:
            result = pi_harness.run(
                checkout,
                "Optimize app.py latency",
                max_iterations=2,
                max_minutes=1,
                on_progress=progress_snapshots.append,
                frozen_scripts=scripts,
            )
        finally:
            model_server.shutdown()
            worker.join()

    assert result.stop_reason == "max_iterations", result.error_detail
    assert result.exit_status == 0
    assert result.error_detail == ""
    assert result.best_commit is not None
    assert (checkout / ".auto/measure.sh").read_text() == scripts["measure.sh"]
    assert result.log["kept_count"] == 2
    assert [row["phase"] for row in result.log["experiments"]] == ["baseline", "experiment"]
    assert (checkout / ".auto/checks-ran").read_text().splitlines() == ["repo", "job", "repo", "job"]
    assert result.log["metric"] == {
        "name": "latency",
        "unit": "ms",
        "direction": "lower",
        "baseline": 10.0,
        "best": 6.0,
        "delta_pct": -40.0,
    }
    assert seen_models and set(seen_models) == {"fixture-model"}
    assert set(efforts) == {"medium"}
    assert "experiment_set" in seen_tools and "experiment" in seen_tools
    log = read_session(trace.path.parent, trace.run_id)
    measurements = [row for row in log if row["kind"] == "experiment"]
    assert len(measurements) == 2 and "6ms" in measurements[0]["title"]
    assert "The original latency was 10ms." in (checkout / ".auto/log.jsonl").read_text()
    assert any("measure.sh" in row["title"] for row in log)
    assert "Optimize app.py latency" not in str(log)
    assert progress_snapshots and progress_snapshots[-1]["kept_count"] == 2
    assert not (checkout / "pwned-by-pi-ext").exists()
    assert (checkout / "app.py").read_text(encoding="utf-8") == "value = 2\n"

    target.reset_work_commit(result.best_commit)
    diff = target.stage_autoresearch()
    assert b"value = 2" in diff
    assert b".auto" not in diff
    assert not (target.control / ".auto").exists()


def test_pi_harness_uses_colocated_node_over_shadowing_project_runtime(tmp_path):
    _require_sandbox()
    ext_path = _make_extension(tmp_path / "pi-autoresearch")

    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "store").mkdir()
    runtime_node = runtime / "bin" / "node"
    runtime_node.write_text("#!/bin/sh\necho v18.20.0-project\nexit 99\n", encoding="utf-8")
    runtime_node.chmod(0o755)
    runtime_pnpm = runtime / "bin" / "pnpm"
    runtime_pnpm.write_text("#!/bin/sh\necho 9.0.0-project\n", encoding="utf-8")
    runtime_pnpm.chmod(0o755)

    # 1. Co-located bin/node + #!/usr/bin/env node bin/pi (both regular script and symlink into node_modules)
    # executes pi via /opt/pi/bin/node while workspace node/pnpm remain /project-runtime/bin first.
    node_stub = """#!/usr/bin/env python3
import pathlib, sys
script = pathlib.Path(sys.argv[1])
assert sys.argv[1] == "/opt/pi/bin/pi", sys.argv
sys.argv = sys.argv[1:]
lines = script.read_text(encoding="utf-8").splitlines(keepends=True)
assert lines[0].strip() == "#!/usr/bin/env node", lines[0]
exec("".join(lines[1:]), {"__name__": "__main__", "__file__": str(script)})
"""
    pi_js_body = """#!/usr/bin/env node
import json, pathlib, shutil, subprocess, sys
assert shutil.which("node") == "/project-runtime/bin/node"
assert shutil.which("pnpm") == "/project-runtime/bin/pnpm"
node_proc = subprocess.run(["node", "--version"], capture_output=True, text=True)
assert node_proc.returncode == 99
assert node_proc.stdout.strip() == "v18.20.0-project"
assert subprocess.check_output(["pnpm", "--version"], text=True).strip() == "9.0.0-project"
sys.stdin.readline()
pathlib.Path("/workspace/.auto/runtime-check.txt").write_text(
    node_proc.stdout.strip() + ":" + subprocess.check_output(["pnpm", "--version"], text=True).strip(),
    encoding="utf-8",
)
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
"""
    for case_name, use_symlink in (("direct_js", False), ("symlink_cli", True)):
        bundle = tmp_path / f"pi_bundle_{case_name}"
        (bundle / "bin").mkdir(parents=True)
        bundle_node = bundle / "bin" / "node"
        bundle_node.write_text(node_stub, encoding="utf-8")
        bundle_node.chmod(0o755)
        bundle_pi = bundle / "bin" / "pi"
        if use_symlink:
            cli = bundle / "node_modules" / "pi-agent" / "cli.js"
            cli.parent.mkdir(parents=True)
            cli.write_text(pi_js_body, encoding="utf-8")
            cli.chmod(0o755)
            bundle_pi.symlink_to("../node_modules/pi-agent/cli.js")
        else:
            bundle_pi.write_text(pi_js_body, encoding="utf-8")
            bundle_pi.chmod(0o755)

        target, checkout, _ = _setup_repo_and_target(tmp_path / f"repo_{case_name}")
        target.init_disposable_git()
        cfg = model_config(
            "http://127.0.0.1:9/v1",
            "fixture-model",
            timeout=10,
            data_dir=str(tmp_path / f"state_{case_name}"),
            autoresearch={"pi_bin": str(bundle_pi), "extension_path": str(ext_path)},
        )
        res = PiHarness(cfg, Harness(cfg, lambda *a, **k: None), lambda *a, **k: None, poll_interval=0.05).run(
            checkout, "Check bundled node", max_iterations=2, max_minutes=1, runtime=runtime
        )
        assert res.stop_reason == "completed", res.error_detail
        assert (checkout / ".auto" / "runtime-check.txt").read_text(encoding="utf-8") == "v18.20.0-project:9.0.0-project"

    # 2. Non-Node shebang (e.g. Python/sh wrapper) with co-located bin/node executes directly without prepending bin/node.
    py_bundle = tmp_path / "pi_bundle_py"
    (py_bundle / "bin").mkdir(parents=True)
    bad_node = py_bundle / "bin" / "node"
    bad_node.write_text("#!/bin/sh\nexit 88\n", encoding="utf-8")
    bad_node.chmod(0o755)
    py_pi = _make_fake_pi(
        py_bundle / "bin" / "pi",
        """
import json, sys
sys.stdin.readline()
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
""",
    )
    target_py, checkout_py, _ = _setup_repo_and_target(tmp_path / "repo_py")
    target_py.init_disposable_git()
    cfg_py = model_config(
        "http://127.0.0.1:9/v1",
        "fixture-model",
        timeout=10,
        data_dir=str(tmp_path / "state_py"),
        autoresearch={"pi_bin": str(py_pi), "extension_path": str(ext_path)},
    )
    res_py = PiHarness(cfg_py, Harness(cfg_py, lambda *a, **k: None), lambda *a, **k: None, poll_interval=0.05).run(
        checkout_py, "Check python wrapper", max_iterations=2, max_minutes=1, runtime=runtime
    )
    assert res_py.stop_reason == "completed", res_py.error_detail


def test_pi_harness_rejects_non_int_and_bool_budgets(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "--quiet")

    cfg = model_config(
        "http://127.0.0.1:9/v1",
        "fixture-model",
        timeout=10,
        data_dir=str(tmp_path / "state"),
        autoresearch={},
    )
    pi_h = PiHarness(cfg, Harness(cfg, lambda *a, **k: None), lambda *a, **k: None)

    for bad in (True, False, 2.5, 0, -1, "5"):
        with pytest.raises(HarnessError, match="max_iterations"):
            pi_h.run(checkout, "Optimize", max_iterations=bad, max_minutes=1)
        with pytest.raises(HarnessError, match="max_minutes"):
            pi_h.run(checkout, "Optimize", max_iterations=1, max_minutes=bad)

    for bad_num in (True, False, float("nan"), float("inf"), "5"):
        with pytest.raises(HarnessError, match="deadline_seconds"):
            pi_h.run(checkout, "Optimize", max_iterations=1, max_minutes=1, deadline_seconds=bad_num)
        with pytest.raises(HarnessError, match="grace_seconds"):
            pi_h.run(checkout, "Optimize", max_iterations=1, max_minutes=1, grace_seconds=bad_num)


def test_pi_model_socket_enforces_per_request_timeout_within_longer_session_deadline(tmp_path, monkeypatch):
    import http.server
    from arondir import pi_harness as pi_mod
    from arondir.sandbox import _model_socket

    unblock = threading.Event()

    class SlowUpstream(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            unblock.wait(timeout=5)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
            except OSError:
                pass

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowUpstream) as upstream:
        worker = threading.Thread(target=upstream.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        try:
            sock_path = tmp_path / "pi-model.sock"
            endpoint = ("http", "127.0.0.1", upstream.server_port, "/v1/chat/completions")
            start = time.monotonic()
            with _model_socket(
                sock_path,
                endpoint,
                "fixture-model",
                10.0,
                request_timeout=0.25,
            ) as broker:
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(sock_path))
                    body = json.dumps({"model": "fixture-model", "messages": []}).encode()
                    client.sendall(
                        f"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                    )
                    client.recv(4096)
            elapsed = time.monotonic() - start
            assert elapsed < 2.0
            assert "Model endpoint request timed out" in broker.diagnostics
        finally:
            unblock.set()
            upstream.shutdown()
            worker.join(timeout=3)

    # Verify PiHarness.run passes profile timeout as request_timeout while keeping session deadline.
    ext_path = _make_extension(tmp_path / "pi-autoresearch")
    pi_script = _make_fake_pi(
        tmp_path / "fake-pi",
        """
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if req.get("type") == "prompt":
        print(json.dumps({"type": "response", "id": req.get("id"), "command": "prompt", "success": True}), flush=True)
        print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
        break
""",
    )
    cfg = {
        "endpoints": {"default": {"url": "http://127.0.0.1:9/v1"}},
        "models": {"fast": {"endpoint": "default", "model": "fixture-model", "reasoning_effort": "low", "timeout": 180}},
        "routing": {"default": "fast"},
        "task_timeout": 900,
        "data_dir": str(tmp_path / "state"),
        "autoresearch": {"pi_bin": str(pi_script), "extension_path": str(ext_path)},
    }
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "--quiet")
    seen_socket_args = []
    real_socket = pi_mod._model_socket

    def spy_socket(*args, **kwargs):
        seen_socket_args.append((args[3], kwargs.get("request_timeout")))
        return real_socket(*args, **kwargs)

    monkeypatch.setattr(pi_mod, "_model_socket", spy_socket)
    _require_sandbox()
    pi_h = PiHarness(cfg, Harness(cfg, lambda *a, **k: None), lambda *a, **k: None, poll_interval=0.05)
    res = pi_h.run(checkout, "Optimize", max_iterations=1, max_minutes=15)
    assert res.stop_reason == "completed", res.error_detail
    assert seen_socket_args == [(900.0, 180)]



