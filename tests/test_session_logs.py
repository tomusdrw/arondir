"""Worker-to-dashboard session activity with disposable model processes."""

import html
import json
import os
import re
import sqlite3
import sys

import pytest
from starlette.testclient import TestClient

from arondir import autoresearch_store, session_log
from arondir.autoresearch_store import write_state
from arondir.cli import QueueEvents, components
from arondir.harness import Harness, HarnessError, _OpenCodeAnswer
from arondir.pi_harness import PiHarness, _PiActivity
from arondir.session_log import read_session
from arondir.telemetry import Trace


def model_config(endpoint: str, model: str, *, timeout: int = 10, **extra) -> dict:
    return {
        "endpoints": {"default": {"url": endpoint}},
        "models": {"default": {"endpoint": "default", "model": model, "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": timeout,
        **extra,
    }
from arondir.web import create_app


def test_opencode_publishes_complete_lines_before_process_exit(tmp_path, monkeypatch):
    # The child cannot finish until the parent has handled the first tool call.
    # A parser that waits for EOF deadlocks until the child gives up.
    ack = tmp_path / "ack"
    script = tmp_path / "agent"
    script.write_text(r'''
import pathlib, sys, time
out = sys.stdout.buffer
out.write(b'{"type":"step_start"}\r\n{"type":"tool_use","part":{"tool":"read"}}\n')
out.flush()
for _ in range(300):
    if pathlib.Path(sys.argv[1]).exists():
        break
    time.sleep(.01)
else:
    sys.exit(12)
out.write(b'{"type":"text","part":{"text":"caf\xc3')
out.flush()
time.sleep(.02)
out.write(b'\xa9"}}\n{"type":"step_finish","part":{"reason":"stop"}}')
''')
    monkeypatch.setattr("arondir.harness.build_base_bwrap", lambda *a, **k: (
        [sys.executable, str(script), str(ack)], [],
    ))
    monkeypatch.setattr("arondir.harness.shutil.which", lambda name: "/unused")
    events = []

    def emit(event, **fields):
        events.append((event, fields))
        if fields.get("tool") == "read":
            ack.touch()

    harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=8, rules_file=""), emit)
    assert harness.ask("planning", tmp_path, "test") == "café"
    assert [row["kind"] for event, row in events if event == "harness_event"] == [
        "step_start", "tool_use", "text", "step_finish",
    ]
    assert "café" not in json.dumps(events, ensure_ascii=False)
    assert events[-1][0] == "sandbox_finished"


def test_pi_progress_is_visible_without_putting_transcripts_in_job_logs(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_TOKEN", "opaque-value")
    trace = Trace(tmp_path, "run")
    emit = QueueEvents(trace, None)
    config = model_config("http://127.0.0.1/v1", "test", timeout=8, data_dir=str(tmp_path),
                          owner="bot", allowed_repos=["acme/*"])
    _, workflow = components(config, emit)
    pi = PiHarness(config, workflow.harness, emit)
    state = {}

    def send(kind, **fields):
        pi._handle_rpc_line(json.dumps(dict(type=kind, **fields)).encode(), None, state)

    def history():
        from arondir.session_log import read_session
        return read_session(tmp_path / "logs", trace.run_id)

    with trace.scope(job="job-1", repo="acme/app", research_id="e" * 32):
        emit("sandbox_started", stage="autoresearch")
        send("message_end", message={"role": "user", "content": "private assignment"})
        send("message_update", assistantMessageEvent={"type": "text_delta", "delta": "Measuring parser"})
        assert "Measuring parser" in str(history())
        send("message_update", assistantMessageEvent={"type": "text_delta", "delta": " speed"})
        send("message_end", message={"role": "assistant", "content": [
            {"type": "text", "text": "Measuring parser speed"},
            {"type": "toolCall", "arguments": {"content": "private edits"}},
        ]})
        send("tool_execution_start", toolCallId="a", toolName="bash",
             args={"command": "pytest -q", "env": {"test": "private env"}})
        send("tool_execution_update", toolCallId="a", toolName="bash",
             partialResult={"content": [{"type": "text", "text": "Collecting tests"}]})
        assert "Collecting tests" in str(history())
        send("tool_execution_end", toolCallId="a", toolName="bash", durationMs=15,
             result={"content": [{"type": "text", "text": "\x1b[31m5 passed\x1b[0m opaque-value token=abc123"}]})
        send("tool_execution_start", toolCallId="b", toolName="read", args={"path": "app.py"})
        send("tool_execution_end", toolCallId="b", toolName="read",
             result={"content": [{"type": "text", "text": "private contents"}]})
        emit("sandbox_finished", stage="autoresearch", status=0)
    saved = str(history())
    assert saved.count("Measuring parser speed") == 1
    assert saved.count("pytest -q") == 1 and "5 passed" in saved and "app.py" in saved
    assert "Collecting tests" not in saved and "31m" not in saved
    assert "opaque-value" not in saved and "abc123" not in saved and "private" not in saved
    assert "Measuring parser" not in trace.path.read_text() and "pytest" not in trace.path.read_text()


def test_pi_overflow_calls_only_publish_one_terminal_row(tmp_path):
    trace = Trace(tmp_path, "run")
    activity = _PiActivity(trace.session)

    def send(kind, index, **fields):
        activity.consume(dict(type=f"tool_execution_{kind}", toolCallId=str(index),
                              toolName="bash", **fields), now=1)

    for index in range(65):
        send("start", index, args={"command": f"test {index}"})
    send("start", 0, args={"command": "duplicate start"})
    assert len(activity.tools) == 64
    assert len(read_session(trace.path.parent, trace.run_id, limit=100)) == 64
    send("end", 64, isError=True)
    for index in range(64):
        send("end", index, result=f"result {index}")
    rows = read_session(trace.path.parent, trace.run_id, limit=100)
    assert len(rows) == 65 and not activity.tools
    assert rows[0]["status"] == "error"
    assert all(row["status"] == "completed" for row in rows[1:])
    assert rows[-1]["title"] == "bash · test 0" and rows[-1]["body"] == "result 0"


def test_session_history_is_separate_private_bounded_and_expires(tmp_path, monkeypatch):
    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="planning")
    logs = trace.path.parent
    files = list(logs.glob("session-*"))
    assert len(files) == 1
    assert files[0].stat().st_mode & 0o077 == 0
    monkeypatch.setattr(session_log, "MAX_ENTRIES", 3)
    for i in range(5):
        trace.session.record("planning", "message", "Assistant", f"reply {i}")
    newest = read_session(logs, trace.run_id, limit=2)
    assert [row["body"] for row in newest] == ["reply 4", "reply 3"]
    older = read_session(logs, trace.run_id, before=newest[-1]["id"], limit=2)
    assert [row["body"] for row in older] == ["reply 2"]
    assert read_session(logs, "a" * 32, limit=2) == []
    os.utime(trace.path, (0, 0))
    Trace(tmp_path, "run")
    assert not files[0].exists()


def test_session_pagination_validates_bounds_before_opening_sqlite(tmp_path, monkeypatch):
    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="planning")
    logs = trace.path.parent
    assert read_session(logs, trace.run_id, before=2**63 - 1, limit=session_log.MAX_ENTRIES)
    assert not read_session(logs, trace.run_id, before=0, limit=1)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: pytest.fail("invalid pagination reached SQLite"))
    for limit in (True, False, None, "1", 1.0, -1, 0, session_log.MAX_ENTRIES + 1):
        assert read_session(logs, trace.run_id, limit=limit) == []
    for before in (True, False, "3", 1.5, -1, 2**63):
        assert read_session(logs, trace.run_id, before=before) == []


def test_opencode_outputs_are_redacted_and_replace_neither_answer_nor_trace(tmp_path):
    trace = Trace(tmp_path, "run")
    answer = _OpenCodeAnswer(trace.emit, session=trace.session, stage="planning")
    for event in [
        {"type": "step_start"},
        {"type": "tool_use", "part": {"tool": "bash", "state": {
            "status": "completed", "input": {"command": "pytest -q", "private": "do not log"},
            "output": "3 passed\nAPI_KEY=not_public",
        }}},
        {"type": "tool_use", "part": {"tool": "edit", "state": {
            "input": {"filePath": "parser.py", "newString": "do not log"},
            "output": "do not log",
        }}},
        {"type": "text", "part": {"text": "Next step\nBearer ABCDEFGH"}},
        {"type": "step_finish", "part": {"reason": "stop"}},
    ]:
        answer.consume(json.dumps(event))
    assert answer.finish() == "Next step\nBearer ABCDEFGH"
    saved = str(read_session(trace.path.parent, trace.run_id))
    assert "Next step" in saved and "3 passed" in saved and "parser.py" in saved
    assert "ABCDEFGH" not in saved and "not_public" not in saved and "do not log" not in saved
    assert "Next step" not in trace.path.read_text() and "3 passed" not in trace.path.read_text()


def test_autoresearch_records_each_measurement_once_as_it_arrives(tmp_path):
    trace = Trace(tmp_path, "run")
    cfg = model_config("http://127.0.0.1/v1", "test", timeout=10)
    pi = PiHarness(cfg, Harness(cfg, trace.emit, session=trace.session), trace.emit)
    work = tmp_path / "work"
    (work / ".auto").mkdir(parents=True)
    log = work / ".auto" / "log.jsonl"
    log.write_text('{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
                   '{"metric":120,"description":"baseline","status":"keep"}\n')
    sig, _ = pi._poll_progress(work, None, None)
    first = read_session(trace.path.parent, trace.run_id)
    assert len(first) == 1 and "120ms" in first[0]["title"]
    with log.open("a") as stream:
        stream.write('{"metric":125,"description":"more threads","status":"discard"}\n')
    pi._poll_progress(work, sig, None)
    saved = read_session(trace.path.parent, trace.run_id)
    assert [row["status"] for row in saved] == ["discard", "keep"]
    assert "125ms" in saved[0]["title"] and "more threads" in saved[0]["body"]


def test_experiments_follow_byte_offsets_when_the_log_window_moves(tmp_path, monkeypatch):
    trace = Trace(tmp_path, "run")
    cfg = model_config("http://127.0.0.1/v1", "test", timeout=10)
    pi = PiHarness(cfg, Harness(cfg, trace.emit, session=trace.session), trace.emit)
    work = tmp_path / "work"
    (work / ".auto").mkdir(parents=True)
    log = work / ".auto" / "log.jsonl"
    header = b'{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    row = '{"metric":100,"description":"café","status":"keep"}\r\n'.encode()
    # Keep two complete records and a fragment. Identical measurements at
    # different offsets are distinct experiments, even with no timestamp.
    monkeypatch.setattr(autoresearch_store, "_MAX_LOG_BYTES", len(row) * 2 + 5)
    log.write_bytes(header + row * 2)
    sig, first = pi._poll_progress(work, None, None)
    with log.open("ab") as stream:
        stream.write(row)
    sig, second = pi._poll_progress(work, sig, None)
    assert len(first["experiments"]) == len(second["experiments"]) == 2
    assert second == autoresearch_store.parse_experiment_log(work)
    with log.open("ab") as stream:
        stream.write(row[:20])
    sig, _ = pi._poll_progress(work, sig, None)
    with log.open("ab") as stream:
        stream.write(row[20:])
    sig, _ = pi._poll_progress(work, sig, None)
    entries = read_session(trace.path.parent, trace.run_id)
    assert [r["title"] for r in entries] == [f"Experiment #{n} · latency 100ms" for n in (4, 3, 2, 1)]
    assert all(r["body"] == "café" for r in entries)

    log.write_bytes(header + row.replace(b"100", b"120"))
    sig, _ = pi._poll_progress(work, sig, None)
    replacement = work / "replacement"
    replacement.write_bytes(header + row.replace(b"100", b"130"))
    replacement.replace(log)
    pi._poll_progress(work, sig, None)
    entries = read_session(trace.path.parent, trace.run_id)
    assert [r["title"] for r in entries[:2]] == ["Experiment #1 · latency 130ms", "Experiment #1 · latency 120ms"]


@pytest.fixture
def pi_log(tmp_path):
    trace = Trace(tmp_path, "run")
    config = model_config("http://127.0.0.1/v1", "test", timeout=10)
    pi = PiHarness(config, Harness(config, trace.emit, session=trace.session), trace.emit)
    work = tmp_path / "work"
    (work / ".auto").mkdir(parents=True)
    log = work / ".auto" / "log.jsonl"
    log.write_text('{"metric":11,"description":"initial"}\n')
    return pi, trace, work, log


def test_experiment_cursor_describes_the_file_actually_opened(pi_log, monkeypatch):
    pi, trace, work, log = pi_log
    replacement = work / "replacement"
    replacement.write_text('{"metric":22,"description":"replacement"}\n')
    original_open = autoresearch_store._open_experiment_log_fd

    def replace_before_open(root):
        if replacement.exists():
            replacement.replace(log)
        return original_open(root)

    monkeypatch.setattr(autoresearch_store, "_open_experiment_log_fd", replace_before_open)
    progress = []
    cursor, _ = pi._poll_progress(work, None, progress.append)
    pi._poll_progress(work, cursor, progress.append)
    assert [s["experiments"][0]["metric"] for s in progress] == [22]
    assert [r["body"] for r in read_session(trace.path.parent, trace.run_id)] == ["replacement"]


def test_experiment_cursor_resets_when_rewritten_log_regrows_between_polls(pi_log):
    pi, trace, work, log = pi_log
    header = '{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    log.write_text(header + log.read_text())
    cursor, _ = pi._poll_progress(work, None, None)
    log.write_text(header + '{"metric":22,"description":"restarted"}\n{"metric":33}\n')
    cursor, _ = pi._poll_progress(work, cursor, None)
    with log.open("a") as out:
        out.write('{"metric":44}\n')
    pi._poll_progress(work, cursor, None)
    assert [r["title"] for r in read_session(trace.path.parent, trace.run_id)] == [
        "Experiment #3 · latency 44ms", "Experiment #2 · latency 33ms",
        "Experiment #1 · latency 22ms", "Experiment #1 · latency 11ms",
    ]


def test_restarted_history_cannot_replace_a_session_row_at_the_same_offset_and_timestamp(pi_log):
    pi, trace, work, log = pi_log
    header = '{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    prefix = '{"timestamp":10,"metric":90}\n{"timestamp":11,"metric":80}\n'
    log.write_text(header + prefix + '{"timestamp":12,"metric":70}\n')
    cursor, _ = pi._poll_progress(work, None, None)
    original = read_session(trace.path.parent, trace.run_id)

    # A new first attempt takes exactly as many bytes as the first two old ones.
    restarted = '{"timestamp":20,"metric":60}'.ljust(len(prefix) - 1) + "\n"
    log.write_text(header + restarted + '{"timestamp":12,"metric":50}\n')
    cursor, _ = pi._poll_progress(work, cursor, None)
    with log.open("a") as out:
        out.write('{"timestamp":21,"metric":40}\n')
    pi._poll_progress(work, cursor, None)
    rows = read_session(trace.path.parent, trace.run_id)
    assert rows[3:] == original
    assert [row["title"] for row in rows[:3]] == [
        "Experiment #3 · latency 40ms", "Experiment #2 · latency 50ms", "Experiment #1 · latency 60ms",
    ]


@pytest.mark.parametrize("timestamps", [
    (0, 1700000000002),
    (1700000000.25, 1700000000.75),
    ("2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z"),
])
def test_pi_learning_updates_one_existing_attempt_without_replaying_history(pi_log, timestamps):
    pi, trace, work, log = pi_log
    attempts = [
        {"run": i, "timestamp": timestamp, "metric": 0, "status": "crash",
         "description": "offline build", "asi": {"rollback_reason": "benchmark failed (exit 1)"}}
        for i, timestamp in enumerate(timestamps, start=1)
    ]

    def write_attempts():
        log.write_text("".join(json.dumps(row) + "\n" for row in attempts))

    write_attempts()
    cursor, _ = pi._poll_progress(work, None, None)
    first = read_session(trace.path.parent, trace.run_id)
    assert len(first) == 2
    # Pi's prev_learning rewrites the last line in place before starting the next run.
    attempts[-1]["asi"]["learning"] = "missing local fonts, token=hidden"
    write_attempts()
    cursor, _ = pi._poll_progress(work, cursor, None)
    updated = read_session(trace.path.parent, trace.run_id)
    assert [row["id"] for row in updated] == [row["id"] for row in first]
    assert updated[1] == first[1]
    assert "missing local fonts" in updated[0]["body"] and "hidden" not in str(updated)

    attempts.append({"run": 3, "timestamp": 1700000000003, "metric": 85, "status": "keep"})
    write_attempts()
    cursor, _ = pi._poll_progress(work, cursor, None)
    attempts[-1]["asi"] = {"learning": "baseline done"}
    attempts.append({"run": 4, "timestamp": 1700000000004, "metric": 80, "status": "keep"})
    write_attempts()
    pi._poll_progress(work, cursor, None)
    history = read_session(trace.path.parent, trace.run_id)
    assert [row["title"] for row in history] == [
        "Experiment #4 · Metric 80", "Experiment #3 · Metric 85", "Benchmark setup #2", "Benchmark setup #1",
    ]


@pytest.mark.parametrize("interruption", ["truncate", "header", "partial_row", "short_read", "regrow", "metadata"])
def test_pi_learning_rewrite_keeps_baseline_once_during_concurrent_poll(pi_log, monkeypatch, interruption):
    pi, trace, work, log = pi_log
    header = '{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    baseline = {"run": 1, "timestamp": 101, "metric": 10, "status": "keep"}
    log.write_text(header + json.dumps(baseline) + "\n")
    progress = []
    cursor, _ = pi._poll_progress(work, None, progress.append)
    original, = read_session(trace.path.parent, trace.run_id)
    baseline["asi"] = {"learning": "The original latency was 10ms."}
    annotated = header + json.dumps(baseline) + "\n"

    # Pi opens the mirror for writing before redrawing it with prev_learning.
    if interruption == "truncate":
        log.write_bytes(b"")
    elif interruption == "header":
        log.write_text(header)
    elif interruption == "partial_row":
        log.write_text(header + '{"run": 1, "timestamp": 101,')
    else:
        stat = log.stat()
        os.utime(log, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    with monkeypatch.context() as patch:
        if interruption in {"short_read", "regrow"}:
            # Pi can also finish rewriting after fstat but before the read.
            read_window = autoresearch_store._read_log_window

            def rewrite_before_read(fd, size):
                log.write_text(annotated if interruption == "regrow" else "")
                return read_window(fd, size)

            patch.setattr(autoresearch_store, "_read_log_window", rewrite_before_read)
        cursor, _ = pi._poll_progress(work, cursor, progress.append)

    candidate = {"run": 2, "timestamp": 102, "metric": 6, "status": "keep"}
    log.write_text(annotated + json.dumps(candidate) + "\n")
    pi._poll_progress(work, cursor, progress.append)
    history = read_session(trace.path.parent, trace.run_id)
    assert [row["title"] for row in history] == ["Experiment #2 · latency 6ms", "Experiment #1 · latency 10ms"]
    assert history[1] == original
    assert [s["kept_count"] for s in progress] == [1, 2]


@pytest.mark.parametrize("pause", ["between_attempts", "inside_learning"])
def test_pi_rewrite_preserves_the_original_learning_row(pi_log, pause):
    pi, trace, work, log = pi_log
    header = '{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    baseline = '{"timestamp":101,"metric":10,"status":"keep"}\n'
    failure = {"timestamp": 102, "status": "crash", "asi": {"rollback_reason": "build failed"}}
    log.write_text(header + baseline + json.dumps(failure) + "\n")
    progress = []
    cursor, _ = pi._poll_progress(work, None, progress.append)
    first = read_session(trace.path.parent, trace.run_id)

    failure["asi"]["learning"] = "install the offline dependency"
    annotated = json.dumps(failure) + "\n"
    partial = "" if pause == "between_attempts" else annotated[:-6]
    log.write_text(header + baseline + partial)
    for _ in range(2):
        cursor, _ = pi._poll_progress(work, cursor, progress.append)
    with log.open("a") as out:
        out.write(annotated[len(partial):])
    pi._poll_progress(work, cursor, progress.append)

    updated = read_session(trace.path.parent, trace.run_id)
    assert [row["id"] for row in updated] == [row["id"] for row in first]
    assert "install the offline dependency" in updated[0]["body"]
    assert [len(s["experiments"]) for s in progress] == [2, 2]


def test_complete_shorter_learning_replaces_the_original_note(pi_log):
    pi, trace, work, log = pi_log
    attempt = {"timestamp": 101, "status": "crash", "asi": {"learning": "build failed because a font was missing"}}
    log.write_text(json.dumps(attempt) + "\n")
    cursor, _ = pi._poll_progress(work, None, None)
    original, = read_session(trace.path.parent, trace.run_id)
    attempt["asi"]["learning"] = "missing font"
    log.write_text(json.dumps(attempt) + "\n")
    pi._poll_progress(work, cursor, None)
    updated, = read_session(trace.path.parent, trace.run_id)
    assert updated["id"] == original["id"] and updated["body"] == "missing font"


@pytest.mark.parametrize(("old_note", "new_note"), [
    ("long explanation " * 6, "missing font"),
    ("missing font", "long explanation " * 6),
])
def test_learning_edit_across_a_bounded_window_keeps_attempt_numbers(pi_log, monkeypatch, old_note, new_note):
    pi, trace, work, log = pi_log
    header = '{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    attempts = [json.dumps({"timestamp": n, "status": "crash"}) + "\n" for n in range(10, 20)]
    prefix = header + "".join(attempts)

    def note(text):
        return json.dumps({"timestamp": 20, "status": "crash", "asi": {"learning": text}}) + "\n"

    # Start with three complete attempts visible. Shortening the note brings
    # older rows into view, and lengthening it moves other rows out of view.
    limit = 2 * len(attempts[-1]) + len(note(old_note)) + 30
    monkeypatch.setattr(autoresearch_store, "_MAX_LOG_BYTES", limit)
    log.write_text(prefix + note(old_note))
    cursor, snapshot = pi._poll_progress(work, None, None)
    assert len(snapshot["experiments"]) == 3
    original = read_session(trace.path.parent, trace.run_id)
    log.write_text(prefix + note(new_note)[:-5])
    cursor, partial = pi._poll_progress(work, cursor, None)
    assert partial is None

    log.write_text(prefix + note(new_note))
    cursor, snapshot = pi._poll_progress(work, cursor, None)
    assert snapshot is not None and snapshot["experiments"][-1]["diagnostic"] == new_note.strip()
    updated = read_session(trace.path.parent, trace.run_id)
    assert [(r["id"], r["title"]) for r in updated] == [(r["id"], r["title"]) for r in original]
    assert updated[0]["body"] == new_note.strip()
    with log.open("a") as out:
        out.write('{"timestamp":21,"status":"keep","metric":10}\n')
    pi._poll_progress(work, cursor, None)
    assert read_session(trace.path.parent, trace.run_id)[0]["title"] == "Experiment #4 · latency 10ms"


@pytest.mark.parametrize("missing", ["outside_window", "no_timestamp", "write_failed"])
def test_learning_edit_keeps_numbering_without_the_previous_session_row(pi_log, monkeypatch, missing):
    pi, trace, work, log = pi_log
    header = '{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    attempts = [{"timestamp": n, "metric": 100 - n, "status": "keep"} for n in range(10, 15)]
    if missing == "no_timestamp":
        del attempts[1]["timestamp"]

    def write(count):
        log.write_text(header + "".join(json.dumps(row) + "\n" for row in attempts[:count]))

    if missing == "outside_window":
        monkeypatch.setattr(autoresearch_store, "_MAX_LOG_BYTES", 2 * (len(json.dumps(attempts[0])) + 1))
    write(2)
    with monkeypatch.context() as patch:
        if missing == "write_failed":
            patch.setattr(trace.session, "record", lambda *args, **kwargs: None)
        cursor, _ = pi._poll_progress(work, None, None)
    original = read_session(trace.path.parent, trace.run_id)

    attempts[1]["asi"] = {"learning": "warm cache"}
    write(4)
    cursor, snapshot = pi._poll_progress(work, cursor, None)
    if missing == "outside_window":
        assert [row["timestamp"] for row in snapshot["experiments"]] == [12, 13]
    write(5)
    pi._poll_progress(work, cursor, None)
    rows = read_session(trace.path.parent, trace.run_id)
    assert [row["title"] for row in rows[:3]] == [
        "Experiment #5 · latency 86ms", "Experiment #4 · latency 87ms", "Experiment #3 · latency 88ms",
    ]
    assert rows[3:] == original


def test_experiment_cursor_survives_temporary_disappearance(pi_log):
    pi, trace, work, log = pi_log
    cursor, _ = pi._poll_progress(work, None, None)
    parked = log.rename(work / "parked")
    cursor, snapshot = pi._poll_progress(work, cursor, None)
    assert snapshot is None
    parked.rename(log)
    cursor, snapshot = pi._poll_progress(work, cursor, None)
    assert snapshot is None
    with log.open("a") as out:
        out.write('{"metric":22,"description":"resumed"}\n')
    pi._poll_progress(work, cursor, None)
    rows = read_session(trace.path.parent, trace.run_id)
    assert [r["body"] for r in rows] == ["resumed", "initial"]
    assert rows[0]["title"].startswith("Experiment #2 ")


def test_shorter_log_prefix_does_not_restart_the_moving_window(pi_log, monkeypatch):
    pi, trace, work, log = pi_log
    header = '{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    attempts = [json.dumps({"timestamp": n, "metric": n, "status": "keep"}) + "\n" for n in (3, 2, 1)]
    monkeypatch.setattr(autoresearch_store, "_MAX_LOG_BYTES", 2 * len(attempts[0]) + 1)
    log.write_text(header + "".join(attempts))
    cursor, snapshot = pi._poll_progress(work, None, None)
    assert [row["metric"] for row in snapshot["experiments"]] == [2, 1]
    original = read_session(trace.path.parent, trace.run_id)
    log.write_text(header + "".join(attempts[:2]))
    cursor, snapshot = pi._poll_progress(work, cursor, None)
    assert snapshot is None
    log.write_text(header + "".join(attempts))
    pi._poll_progress(work, cursor, None)
    assert read_session(trace.path.parent, trace.run_id) == original


def test_new_shorter_history_after_first_poll_already_omitted_early_runs(pi_log, monkeypatch):
    pi, trace, work, log = pi_log
    header = '{"type":"config","metricName":"latency","metricUnit":"ms"}\n'
    row = '{"metric":100,"status":"keep"}\n'
    monkeypatch.setattr(autoresearch_store, "_MAX_LOG_BYTES", len(row) * 2 + 1)
    log.write_text(header + row * 5)
    cursor, snapshot = pi._poll_progress(work, None, None)
    assert len(snapshot["experiments"]) == 2
    log.write_text(header + '{"metric":120,"status":"keep"}\n')
    _, snapshot = pi._poll_progress(work, cursor, None)
    assert snapshot is not None and snapshot["metric"]["baseline"] == 120
    assert read_session(trace.path.parent, trace.run_id)[0]["title"] == "Experiment #1 · latency 120ms"


def test_fresh_in_place_update_keeps_a_quiet_run_live_until_it_finishes(tmp_path):
    trace = Trace(tmp_path, "run")
    trace.path.write_text('{"event":"pi_event","time":"2000-01-01T00:00:00Z"}\n')
    row = trace.session.record("autoresearch", "message", "Assistant", "Starting", status="running")
    trace.session.record("autoresearch", "tool", "bash", status="running")
    with sqlite3.connect(trace.session.path) as db:
        db.execute("UPDATE entries SET time = '2000-01-01T00:00:00Z'")
    db.close()
    path = f"/runs/{trace.run_id}"
    with TestClient(create_app(logs_dir=trace.path.parent)) as client:
        assert 'data-refresh-seconds=' not in client.get(path).text
        assert "Incomplete" in client.get("/").text
        # A streaming update can replace a row other than the one with the highest ID.
        trace.session.record("autoresearch", "message", "Assistant", "Continuing", status="running", replace=row)
        live = client.get(path).text
        assert 'data-refresh-seconds="2"' in live
        assert "In progress" in live and "Pause updates" in live
        assert "Live log" in client.get("/").text
        assert 'data-refresh-seconds=' not in client.get(path + "?paused=1").text
        trace.emit("run.finished", success=True)
        assert 'data-refresh-seconds=' not in client.get(path).text
        assert "Live log" not in client.get("/").text


def test_session_shows_assistant_text_inline_and_pins_selected_tools_during_live_updates(tmp_path):
    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="planning")
    tool = trace.session.tool(
        "planning", "bash", {"command": "pytest -q"}, "collecting…\n12 passed\n",
        status="completed", duration_ms=1500,
    )
    for i in range(38):
        trace.session.record("planning", "stage", f"Step {i}")
    text = "First <step>\n\n  second step " + "x" * 200 + " final words"
    message = trace.session.record("planning", "message", "Assistant", text)
    path = f"/runs/{trace.run_id}"
    with TestClient(create_app(logs_dir=trace.path.parent)) as client:
        live = client.get(path).text
        assert live.count(html.escape(text)) == 1 and "<step>" not in live
        assert f'open=entry-{message}#' not in live
        assert "12 passed" in live and "collecting…" not in live
        url = f"{path}?before={message + 1}&open=entry-{tool}#entry-{tool}"
        assert f'href="{html.escape(url)}"' in live
        trace.session.record("planning", "message", "Assistant", "Newer entry")
        paused = client.get(url).text
        assert "Newer entry" not in paused and "Resume live" in paused
        assert 'data-refresh-seconds=' not in paused
        assert paused.count('<details class="session-entry">') == 38
        assert f'<details class="session-entry" open><summary class="session-line" id="entry-{tool}">' in paused
        assert paused.count(html.escape(text)) == 1
        assert "collecting…\n12 passed" in paused and "1.5s" in paused


def test_dashboard_live_pause_history_and_finished_session(tmp_path):
    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="planning")
    trace.session.record("planning", "message", "Assistant", "First observation")
    for idx in range(45):
        trace.session.record("planning", "message", "Assistant", f"Observation #{idx}.")
    trace.session.tool("planning", "bash", {"command": "pytest -q"}, "<script>unsafe</script>")
    path = f"/runs/{trace.run_id}"
    app = create_app(logs_dir=trace.path.parent, admin_password="password")
    with TestClient(app, follow_redirects=False) as client:
        assert client.get(path).status_code == 303
        assert client.post("/login", data={"password": "password", "next": "/"}).status_code == 303
        live = client.get(path)
        assert live.status_code == 200 and live.headers["cache-control"] == "no-store"
        assert "OpenCode" in live.text and "pytest -q" in live.text
        assert "Live log" in client.get("/").text
        assert "&lt;script&gt;unsafe&lt;/script&gt;" in live.text and "<script" not in live.text.split("</main>")[0]
        assert 'http-equiv="refresh"' not in live.text
        assert 'data-refresh-seconds="2"' in live.text
        assert "First observation" not in live.text
        assert live.text.index("Older entries") < live.text.index("Observation #6.")
        assert re.findall(r"Observation #(\d+)\.", live.text) == [str(i) for i in range(6, 45)]
        assert live.text.index("Observation #44.") < live.text.index("pytest -q")
        assert f'href="{path}?paused=1"' in live.text
        assert 'href="?paused=1&amp;open=event-log#event-log"' in live.text
        paused = client.get(path + "?paused=1").text
        assert paused.index("Observation #6.") < paused.index("Observation #44.") < paused.index("pytest -q")
        assert 'data-refresh-seconds=' not in paused and "Resume" in paused
        assert '<details class="diag-box"><summary>' in paused
        log = client.get(path + "?paused=1&open=event-log#event-log").text
        assert 'data-refresh-seconds=' not in log and '<details class="diag-box" open>' in log
        assert 'id="event-log"' in log and "sandbox_started" in log
        assert '<details class="session-entry" open>' not in log
        cursor = re.search(r'href="([^"]+\?before=\d+)"', live.text)[1]
        trace.session.record("planning", "message", "Assistant", "Second update")
        older = client.get(cursor).text
        assert "First observation" in older and "Second update" not in older
        assert "Older entries" not in older and older.index("First observation") < older.index("Observation #0.")
        assert re.findall(r"Observation #(\d+)\.", older) == [str(i) for i in range(6)]
        assert 'data-refresh-seconds=' not in older
        assert '<details class="session-entry"><summary' in older
        trace.emit("sandbox_finished", stage="planning", status=0)
        trace.emit("run.finished", success=True)
        finished = client.get(path).text
        assert finished.index("Observation #44.") < finished.index("pytest -q") < finished.index("Second update")
        assert "Second update" in finished and 'data-refresh-seconds=' not in finished
        assert "Pause" not in finished
        assert finished.count('<details class="session-entry">') == 2
        assert finished.count('class="session-line session-message"') == 38
        assert '<details class="diag-box"><summary>' in finished
        assert 'id="event-log"' in finished and "run.finished" in finished


def test_pi_text_replaces_collapsed_thinking_inline_and_preserves_status(tmp_path):
    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="autoresearch")
    message = trace.session.record("autoresearch", "message", "Thinking", status="running")
    path = f"/runs/{trace.run_id}"
    with TestClient(create_app(logs_dir=trace.path.parent)) as client:
        assert f"open=entry-{message}#" in client.get(path).text
        trace.session.record("autoresearch", "message", "Assistant", "Starting now", status="running", replace=message)
        live = client.get(path).text
        assert f'open=entry-{message}#' not in live
        assert "Starting now" in live and "Thinking" not in live and ">Running</span>" in live
        trace.session.record("autoresearch", "message", "Assistant", "Unable to finish", status="error", replace=message)
        paused = client.get(path + "?paused=1").text
        assert "Unable to finish" in paused and ">Failed</span>" in paused
        assert paused.count('<details class="session-entry">') == 1


def test_autoresearch_preview_is_scoped_to_job_and_stays_out_of_api(tmp_path):
    trace = Trace(tmp_path, "run")
    job_id = "f" * 32
    with trace.scope(research_id=job_id):
        trace.emit("sandbox_started", stage="autoresearch")
        text = "Collecting samples " + "x" * 200 + " from the full dataset"
        message = trace.session.record("autoresearch", "message", "Assistant", text)
    with trace.scope(research_id="e" * 32):
        trace.session.record("autoresearch", "message", "Assistant", "Unrelated task")
    state = tmp_path / "autoresearch-state"
    write_state(state, job_id, {
        "job_id": job_id, "repo": "acme/app", "status": "researching", "run_id": trace.run_id,
    })
    with TestClient(create_app(logs_dir=trace.path.parent, state_dir=state)) as client:
        page = client.get(f"/autoresearch/{job_id}").text
        assert "Collecting samples" in page and "Unrelated task" not in page and "full dataset" not in page
        assert page.index("entry-1#entry-1") < page.index("Collecting samples")
        assert "Pi" in page and f'href="/runs/{trace.run_id}"' in page
        assert f'href="/runs/{trace.run_id}?before={message + 1}&amp;open=entry-{message}#entry-{message}"' in page
        # A focused preview link must keep its identity as the two-entry window moves.
        with trace.scope(research_id=job_id):
            newer = trace.session.record("autoresearch", "message", "Assistant", "Next step")
        updated = client.get(f"/autoresearch/{job_id}", headers={"X-Arondir-Refresh": "1"}).text
        assert re.findall(r'id="entry-(\d+)"', page) == ["1", str(message)]
        assert re.findall(r'id="entry-(\d+)"', updated) == [str(message), str(newer)]
        pinned = client.get(f"/runs/{trace.run_id}?before={message + 1}&open=entry-{message}").text
        assert f'id="entry-{message}"' in pinned and pinned.count(text) == 1
        assert '<details class="session-entry" open>' not in pinned
        assert f'href="/autoresearch/{job_id}"' in client.get(f"/runs/{trace.run_id}").text
        api = client.get(f"/api/autoresearch/jobs/{job_id}")
        assert api.status_code == 200 and "Collecting samples" not in api.text


def test_unfinished_tool_is_interrupted_and_missing_session_does_not_break_worker(tmp_path):
    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="autoresearch")
    trace.session.tool("autoresearch", "bash", {"command": "./measure.sh"}, status="running")
    trace.emit("sandbox_finished", stage="autoresearch", status="cancelled")
    entries = read_session(trace.path.parent, trace.run_id)
    assert entries[1]["status"] == "interrupted"
    assert entries[0]["status"] == "cancelled"

    other = Trace(tmp_path, "run")
    other.session.path.symlink_to(trace.session.path)
    other.emit("sandbox_started", stage="planning")
    assert read_session(trace.path.parent, other.run_id) == []
    assert read_session(trace.path.parent, trace.run_id) == entries


def test_incompatible_session_database_leaves_the_run_timeline_readable(tmp_path):
    trace = Trace(tmp_path, "run")
    trace.emit("run.finished", success=True)
    with sqlite3.connect(trace.session.path) as db:
        db.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, research_id TEXT)")
        db.execute("INSERT INTO entries VALUES (1, NULL)")
    db.close()
    with TestClient(create_app(logs_dir=trace.path.parent)) as client:
        page = client.get(f"/runs/{trace.run_id}")
        assert page.status_code == 200 and "Latest events" in page.text
        assert "Session log" not in page.text


def test_pi_treats_excessive_json_nesting_as_a_malformed_event(tmp_path):
    trace = Trace(tmp_path, "run")
    cfg = model_config("http://127.0.0.1/v1", "test", timeout=10)
    pi = PiHarness(cfg, Harness(cfg, trace.emit, session=trace.session), trace.emit)
    pi._handle_rpc_line(b"[" * 5000 + b"]" * 5000, None, {})
    assert json.loads(trace.path.read_text())["kind"] == "malformed"


def test_previews_redact_credential_flags_long_text_and_suppress_prompt_output(tmp_path):
    trace = Trace(tmp_path, "run")
    trace.session.tool("planning", "bash", {"command": "tool --api-key do_not_show"}, "done")
    trace.session.tool("planning", "bash", {"command": "cat /model/assignment.md"}, "private prompt")
    trace.session.record("planning", "message", "Assistant", '{"apiKey": "another-secret"}')
    trace.session.record("planning", "message", "Assistant", "discarded head" + "x" * 8000
                         + " https://www:do_not_show@example.org tail")
    rows = read_session(trace.path.parent, trace.run_id)
    assert all(text not in str(rows) for text in ("do_not_show", "private prompt", "another-secret", "discarded head"))
    assert rows[0]["body"].endswith("tail") and len(rows[0]["body"]) <= 4000


def test_malformed_stream_keeps_the_last_successful_event_and_marks_sandbox_failed(tmp_path, monkeypatch):
    script = tmp_path / "agent"
    script.write_text("""print('{"type":"text","part":{"text":"First step"}}')
print('invalid event containing a private value')
""")
    monkeypatch.setattr("arondir.harness.build_base_bwrap", lambda *a, **k: ([sys.executable, str(script)], []))
    monkeypatch.setattr("arondir.harness.shutil.which", lambda name: "/unused")
    trace = Trace(tmp_path, "run")
    harness = Harness(model_config("http://127.0.0.1/v1", "test", timeout=5, rules_file=""),
                      trace.emit, session=trace.session)
    with pytest.raises(HarnessError, match="malformed"):
        harness.ask("reviewing", tmp_path, "test")
    entries = read_session(trace.path.parent, trace.run_id)
    assert entries[0]["status"] == "error" and "First step" in str(entries)
    assert "private value" not in str(entries) + trace.path.read_text()


def test_pi_deltas_do_not_reveal_raw_thinking_partial_secrets_or_file_edits(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_TOKEN", "opaque_value_12345")
    trace = Trace(tmp_path, "run")
    cfg = model_config("http://127.0.0.1/v1", "test", timeout=10)
    pi = PiHarness(cfg, Harness(cfg, trace.emit, session=trace.session), trace.emit)
    state = {}
    for kind, delta in [
        ("thinking_delta", "private reasoning"),
        ("toolcall_delta", "private edit"),
        ("text_delta", "Starting checks opaque_value"),
    ]:
        event = {"type": "message_update", "assistantMessageEvent": {"type": kind, "delta": delta}}
        pi._handle_rpc_line(json.dumps(event).encode(), None, state)
    saved = str(read_session(trace.path.parent, trace.run_id))
    assert "Starting checks" in saved
    assert "private" not in saved and "opaque" not in saved


def test_pi_final_messages_and_tool_rows_keep_partial_credentials_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_TOKEN", "opaque_value_12345")
    trace = Trace(tmp_path, "run")
    cfg = model_config("http://127.0.0.1/v1", "test", timeout=10)
    pi = PiHarness(cfg, Harness(cfg, trace.emit, session=trace.session), trace.emit)
    state = {}

    def send(kind, **fields):
        pi._handle_rpc_line(json.dumps(dict(type=kind, **fields)).encode(), None, state)
        rows = read_session(trace.path.parent, trace.run_id)
        assert "opaque_value" not in str(rows)
        return rows[0]

    reply = "Checking opaque_value"
    send("message_update", assistantMessageEvent={"type": "text_delta", "delta": reply})
    final = send("message_end", message={"role": "assistant", "content": reply})
    assert final["body"] == "Checking [redacted]"
    tool = dict(toolName="bash", toolCallId="a")
    start = send("tool_execution_start", **tool, args={"command": "echo opaque_value"})
    assert start["title"] == "bash · echo [redacted]"
    send("tool_execution_update", **tool, partialResult="printed opaque_value")
    end = send("tool_execution_end", **tool, result="printed opaque_value")
    assert end["body"] == "printed [redacted]" and end["id"] == start["id"]


def test_secret_prefixes_are_scrubbed_inside_messages_commands_and_tool_output(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_TOKEN", "opaque_value_12345")
    monkeypatch.setenv("OTHER_SECRET", "complex-prefix:full-credential")
    trace = Trace(tmp_path, "run")
    trace.session.record("autoresearch", "message", "Assistant", 'Checking "opaque_value" and opaque_value.')
    trace.session.tool("autoresearch", "bash", {"command": "echo 'opaque_value' | wc"},
                       "result [opaque_value] and complex-prefix:full-credential")
    tool, message = read_session(trace.path.parent, trace.run_id)
    assert message["body"] == 'Checking "[redacted]" and [redacted].'
    assert tool["title"] == "bash · echo '[redacted]' | wc"
    assert tool["body"] == "result [[redacted]] and [redacted]"


def test_pi_text_end_flushes_a_fast_burst_without_waiting_for_the_turn(tmp_path):
    trace = Trace(tmp_path, "run")
    cfg = model_config("http://127.0.0.1/v1", "test", timeout=10)
    pi = PiHarness(cfg, Harness(cfg, trace.emit, session=trace.session), trace.emit, clock=lambda: 1)
    state = {}
    for update in [
        {"type": "text_delta", "delta": "Running "},
        {"type": "text_delta", "delta": "tests"},
        {"type": "text_end", "content": "Running tests now"},
    ]:
        event = {"type": "message_update", "assistantMessageEvent": update}
        pi._handle_rpc_line(json.dumps(event).encode(), None, state)
    assert [r["body"] for r in read_session(trace.path.parent, trace.run_id)] == ["Running tests now"]
