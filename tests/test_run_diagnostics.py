"""Private verification evidence, the dashboard form, and the worker-side diagnosis queue."""

import json
import os
import re
from unittest.mock import Mock, create_autospec

import pytest
from starlette.testclient import TestClient

from arondir import run_diagnostics
from arondir.autoresearch_store import write_state
from arondir.dashboard import render
from arondir.dashboard_runs import Run, read_run
from arondir.harness import HarnessError
from arondir.inbox import InboxWorker
from arondir.telemetry import Trace
from arondir.web import create_app
from arondir.workflow import VerificationFailure, Workflow


def _diag_config(tmp_path, **extra):
    return {
        "endpoints": {"default": {"url": "http://127.0.0.1:8080/v1"}},
        "models": {"default": {"endpoint": "default", "model": "local", "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": 900,
        "data_dir": str(tmp_path),
        "allowed_repos": [REPO],
        "mcp": {"enabled": True},
        **extra,
    }

REPO = "example/app"
CHECK = "Verification check 1 failed with status 1"
ORIGIN = {"Origin": "https://testserver"}


def _failed_run(tmp_path):
    trace = Trace(tmp_path, "run")
    with trace.scope(repo=REPO):
        trace.emit("job.started")
        trace.emit("workflow", stage="verifying", job_id="b" * 32)
        trace.emit("workflow", stage="verification", check_number=1, exit_status=1,
                   error="untrusted-error", output="not-check-output")
        trace.emit("job.finished", stage="failed", blocker=CHECK)
    trace.emit("run.finished", success=False)
    return trace


def _snapshot(tmp_path, trace, **extra):
    write_state(tmp_path / "autoresearch-state", "b" * 32, {
        "run_id": trace.run_id, "repo": REPO, "status": "failed", "stop_reason": "verification_failed",
        "diagnostic_tail": "Sandbox verification exited with status 1\n\033[33m[warn] app.tsx <input>\033[0m\n"
                           "Prettier failed\npassword=my-password",
        "retry_spec": "private instructions", **extra,
    })


def test_legacy_research_uses_only_the_matching_verification_snapshot(tmp_path):
    trace = _failed_run(tmp_path)
    logs = trace.path.parent

    def page():
        return render(logs, f"/runs/{trace.run_id}", state_dir=tmp_path / "autoresearch-state",
                      autoresearch_nav=True, fragment=True)

    for mismatch in ({"repo": "other/repo"}, {"run_id": "c" * 32}, {"stop_reason": "error"}, {"status": "running"}):
        _snapshot(tmp_path, trace, **mismatch)
        assert "Prettier" not in page() and "No check output was saved" in page()
    _snapshot(tmp_path, trace)
    html = page()
    assert "app.tsx &lt;input&gt;" in html and "Prettier failed" in html
    assert "No check output" not in html and "Sandbox verification exited" not in html
    assert f'href="/autoresearch/{"b" * 32}"' in html and "Ask agent" not in html
    assert not any(text in html for text in ("untrusted-error", "not-check-output", "private instructions",
                                             "my-password", "\033"))
    trace.emit("workflow", stage="verification", check_number=1, exit_status=0)
    trace.emit("run.finished", success=False)
    assert "Prettier" not in page()


def test_workflow_records_private_redacted_output_and_matches_only_that_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "sensitive-access-key")
    trace = Trace(tmp_path, "run")
    harness = Mock(session=trace.session)
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, harness, trace.emit)
    job = Mock(key="a" * 64, local={}, is_mcp=False)
    with trace.scope(repo=REPO):
        trace.session.record("verification", "tool", "Verification check 1", "other tool output", status="error")
        for message in ("previous failure", "final failure"):
            harness.check.side_effect = HarnessError(
                f"Sandbox verification exited with status 1\n{message} sensitive-access-key"
            )
            with pytest.raises(VerificationFailure):
                worker._run_checks(job, tmp_path, None, ["private command"])
        trace.emit("job.failed", stage="implementing", error_type="VerificationFailure")
    trace.emit("run.finished", success=False)
    logs = trace.path.parent
    events = read_run(logs, trace.run_id)
    assert not any(value in trace.path.read_text() for value in ("failure", "sensitive-access-key", "private command"))
    assert "sensitive-access-key" not in render(logs, f"/runs/{trace.run_id}", fragment=True)

    def evidence():
        return run_diagnostics.failure_for(logs, None, Run(logs, trace.run_id, events))

    assert evidence().output == "final failure [redacted]"
    check = events[-3]
    assert check["verification_entry"] == 3
    for changes in ({"verification_entry": 1}, {"verification_entry": True},
                    {"verification_entry": 3, "check_number": 2}, {"verification_entry": 2**65}):
        check.update(changes)
        assert not evidence().output


@pytest.fixture
def env(tmp_path):
    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    config = _diag_config(tmp_path)
    worker.write_capabilities(config, ["implementation"])
    trace = _failed_run(tmp_path)
    _snapshot(tmp_path, trace)
    app = create_app(logs_dir=worker.logs_dir, public_state_dir=worker.public_state_dir, inbox_dir=worker.inbox_dir,
                     state_dir=tmp_path / "autoresearch-state", admin_password="password", allowed_hosts={"testserver"})
    route = f"/runs/{trace.run_id}"
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        assert client.get(route).headers["location"].startswith("/login?")
        assert client.post(route).headers["location"].startswith("/login?")
        client.post("/login", data={"password": "password"})
        response = client.get(route)
        assert response.status_code == 200 and "Ask agent" in response.text
        assert "Secure" in response.headers["set-cookie"]
        token = re.search(r'name="_csrf" value="([^"]+)"', response.text)[1]
        yield client, route, {"action": "diagnose", "_csrf": token}, config, trace


def test_only_explicit_same_origin_request_can_trigger_one_local_diagnosis(env, tmp_path, monkeypatch):
    client, route, data, config, trace = env
    model = create_autospec(
        run_diagnostics.request_json,
        return_value={"assessment": "Prettier flagged <input>.", "prompt": "Format app.tsx and rerun check 1."},
    )
    monkeypatch.setattr(run_diagnostics, "request_json", model)
    assert client.post(route, data=data, headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.post(route, data={"action": "diagnose"}, headers=ORIGIN).status_code == 403
    assert client.post(route, data={**data, "prompt": "other task"}, headers=ORIGIN).status_code == 400
    assert not run_diagnostics.process_diagnosis(config)
    for _ in range(2):
        response = client.post(route, data=data, headers=ORIGIN)
        assert response.status_code == 303 and response.headers["location"] == route + "#diagnosis"
    pending = client.get(route).text
    assert "reviewing the failure" in pending and 'data-refresh-seconds="2"' in pending
    assert not model.called
    request = tmp_path / "inbox" / "diagnoses" / f"{trace.run_id}.json"
    assert re.fullmatch(r"[a-f0-9]{64}", json.loads(request.read_text()))
    assert run_diagnostics.process_diagnosis(config)
    assert not run_diagnostics.process_diagnosis(config)
    model.assert_called_once()
    messages = model.call_args.args[1]
    evidence = json.loads(messages[1]["content"])
    assert evidence["repo"] == REPO and "Prettier" in evidence["output"] and evidence["check"] == 1
    assert not any(text in str(messages) for text in ("private instructions", "not-check-output", "my-password"))
    assert not request.exists()
    result = client.get(route)
    assert "Prettier flagged &lt;input&gt;." in result.text and "Format app.tsx" in result.text
    assert "Copy prompt" in result.text and "script-src 'sha256-" in result.headers["content-security-policy"]
    assert 'data-refresh-seconds="' not in result.text and "Ask agent" not in result.text
    assert client.post(route, data=data, headers=ORIGIN).status_code == 303
    assert not run_diagnostics.process_diagnosis(config)
    assert "Prettier flagged" not in trace.path.read_text()
    assert "Prettier flagged" not in str([f.read_text() for f in (tmp_path / "public-state").glob("*.json")])
    _snapshot(tmp_path, trace, diagnostic_tail="changed")
    assert "Prettier flagged" not in client.get(route).text
    os.utime(trace.path, (1, 1))
    Trace(tmp_path, "run")
    assert not (tmp_path / "logs" / f"diagnosis-{trace.run_id}.json").exists()


def test_model_failures_are_private_and_retryable(env, monkeypatch, capsys):
    client, route, data, config, _ = env
    model = create_autospec(
        run_diagnostics.request_json,
        side_effect=[RuntimeError("private response"), {"assessment": "missing prompt"},
                     {"assessment": "Check the formatting.", "prompt": "Reformat and verify."}],
    )
    monkeypatch.setattr(run_diagnostics, "request_json", model)
    for _ in range(2):
        assert client.post(route, data=data, headers=ORIGIN).status_code == 303
        assert run_diagnostics.process_diagnosis(config)
        html = client.get(route).text
        assert "Try again" in html and "private response" not in html and "missing prompt" not in html
    stderr = capsys.readouterr().err
    assert "RuntimeError" in stderr and "ValueError" in stderr and "private response" not in stderr
    assert client.post(route, data=data, headers=ORIGIN).status_code == 303
    assert run_diagnostics.process_diagnosis(config)
    assert "Reformat and verify." in client.get(route).text


def test_worker_rechecks_active_policy_and_evidence(env, tmp_path, monkeypatch):
    client, route, data, config, trace = env
    model = create_autospec(run_diagnostics.request_json)
    monkeypatch.setattr(run_diagnostics, "request_json", model)
    for change in ({"allowed_repos": ["other/*"]}, {"mcp": {"enabled": True, "max_scopes": ["jobs:read"]}}):
        assert client.post(route, data=data, headers=ORIGIN).status_code == 303
        assert run_diagnostics.process_diagnosis({**config, **change})
    assert client.post(route, data=data, headers=ORIGIN).status_code == 303
    _snapshot(tmp_path, trace, diagnostic_tail="replaced")
    assert run_diagnostics.process_diagnosis(config)
    InboxWorker(tmp_path).write_capabilities({**config, "allowed_repos": []}, [])
    assert "Ask agent" not in client.get(route).text
    conflict = client.post(route, data=data, headers=ORIGIN)
    assert conflict.status_code == 409
    assert "text/html" in conflict.headers["content-type"]
    assert 'class="banner error" role="alert"' in conflict.text
    assert "data-refresh-seconds=" not in conflict.text
    assert "Run details" in conflict.text
    model.assert_not_called()


def test_expired_request_and_nonterminal_run_cannot_start_a_model(env, tmp_path, monkeypatch):
    client, route, data, config, trace = env
    model = Mock()
    monkeypatch.setattr(run_diagnostics, "request_json", model)
    assert client.post(route, data=data, headers=ORIGIN).status_code == 303
    marker = tmp_path / "inbox" / "diagnoses" / f"{trace.run_id}.json"
    os.utime(marker, (1, 1))
    assert "Try again" in client.get(route).text
    assert run_diagnostics.process_diagnosis(config)
    assert not marker.exists()
    trace.emit("job.started", repo=REPO)
    assert "Ask agent" not in client.get(route).text
    assert client.post(route, data=data, headers=ORIGIN).status_code == 409
    trace.emit("job.finished", stage="completed", repo=REPO)
    trace.emit("run.finished", success=True)
    assert client.post(route, data=data, headers=ORIGIN).status_code == 409
    model.assert_not_called()


def test_later_setup_failure_does_not_send_an_earlier_checks_output(tmp_path):
    trace = Trace(tmp_path, "run")
    with trace.scope(repo=REPO):
        entry = trace.session.record("verification", "check", "Verification check 1", "old error", status="error")
        trace.emit("workflow", stage="verification", check_number=1, exit_status=1, verification_entry=entry)
        trace.emit("workflow", stage="implementing")
        trace.emit("sandbox_finished", stage="project_setup", status=1)
        trace.emit("job.failed", stage="implementing", error_type="VerificationFailure")
    logs = trace.path.parent
    run = Run(logs, trace.run_id, read_run(logs, trace.run_id))
    failure = run_diagnostics.failure_for(logs, None, run)
    assert not failure.check and not failure.output


def test_worker_uses_only_evidence_visible_without_the_experiment_mount(env, tmp_path, monkeypatch):
    from arondir.draft_agent import serve_drafts

    _, route, _, config, _ = env
    model = create_autospec(
        run_diagnostics.request_json,
        return_value={"assessment": "Only the exit code is known.", "prompt": "Reproduce check 1."},
    )
    monkeypatch.setattr(run_diagnostics, "request_json", model)
    app = create_app(logs_dir=tmp_path / "logs", public_state_dir=tmp_path / "public-state", inbox_dir=tmp_path / "inbox")
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        page = client.get(route).text
        assert "Prettier" not in page and "Ask agent" in page
        data = {"action": "diagnose", "_csrf": client.cookies["arondir_csrf"]}
        assert client.post(route, data=data, headers=ORIGIN).status_code == 303
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        serve_drafts(lambda: config, stop)
        assert "Reproduce check 1." in client.get(route).text
        assert json.loads(model.call_args.args[1][-1]["content"])["output"] == ""


def test_automatic_assessment_keeps_the_final_check_when_repair_is_unavailable(tmp_path, monkeypatch):
    trace = Trace(tmp_path, "run")
    with trace.scope(repo=REPO):
        entry = trace.session.record("verification", "check", "Verification check 1", "lint failed", status="error")
        trace.emit("workflow", stage="verification", check_number=1, exit_status=1, verification_entry=entry)
        for _ in range(125):
            trace.emit("harness_event", stage="repairing", kind="step_start")
        trace.emit("sandbox_finished", stage="repairing", status=127)
        trace.emit("repair.finished", stage="repairing", repair_round=1, outcome="unavailable",
                   check_number=1, exit_status=1, verification_entry=entry)
        trace.emit("job.failed", error_type="VerificationFailure")
    trace.emit("run.finished", success=False)
    config = _diag_config(tmp_path)
    model = create_autospec(
        run_diagnostics.request_json,
        return_value={"assessment": "Check the output.", "prompt": "Run the checks."},
    )
    monkeypatch.setattr(run_diagnostics, "request_json", model)
    for change in ({"allowed_repos": []}, {"mcp": {"enabled": False}},
                   {"mcp": {"enabled": True, "max_scopes": ["jobs:read"]}}):
        run_diagnostics.schedule_failure({**config, **change}, trace.run_id)
        assert not run_diagnostics.process_diagnosis(config)
    run_diagnostics.schedule_failure(config, trace.run_id)
    assert run_diagnostics.process_diagnosis(config)
    assert json.loads(model.call_args.args[1][-1]["content"])["output"] == "lint failed"


def test_process_diagnosis_calls_real_request_json_with_low_reasoning_and_retries_format(env, tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    client, route, data, config, trace = env
    seen = []
    replies = [
        json.dumps({"choices": [{"message": {"content": "not json"}, "finish_reason": "stop"}]}).encode(),
        json.dumps({
            "choices": [{
                "message": {"content": json.dumps({"assessment": "Prettier flagged the file.", "prompt": "Format and rerun."})},
                "finish_reason": "stop",
            }]
        }).encode(),
    ]

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            length = min(max(int(self.headers.get("Content-Length", "0")), 0), 65_536)
            seen.append(json.loads(self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(replies.pop(0))

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Model) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            active_config = {
                **config,
                "endpoints": {"default": {"url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "models": {
                    "default": {"endpoint": "default", "model": "local", "reasoning_effort": "high"},
                    "diag-med": {"endpoint": "default", "model": "diag-model", "reasoning_effort": "medium"},
                },
                "routing": {"default": "default"},
                "task_timeout": 10,
            }
            assert client.post(route, data=data, headers=ORIGIN).status_code == 303
            assert run_diagnostics.process_diagnosis(active_config)

            # Explicit routing.diagnostics honors its configured reasoning_effort and model.
            replies.append(json.dumps({"choices": [{"message": {
                "content": json.dumps({"assessment": "Explicit model diagnosis.", "prompt": "repo: rerun prettier."}),
            }}]}).encode())
            explicit_config = {**active_config, "routing": {"default": "default", "diagnostics": "diag-med"}}
            result = run_diagnostics._answer(explicit_config, run_diagnostics.Failure(
                repo="example/widget", stage="verification", problem="check failed",
            ))
            assert result["assessment"] == "Explicit model diagnosis."
        finally:
            server.shutdown()
            thread.join(timeout=3)

    assert len(seen) == 3
    assert all(req["reasoning_effort"] == "low" for req in seen[:2])
    assert seen[2]["model"] == "diag-model"
    assert seen[2]["reasoning_effort"] == "medium"
    assert "Prettier flagged the file." in client.get(route).text


def test_queue_scan_failure_gets_automatic_diagnosis_and_reuses_identical_fingerprint(tmp_path, monkeypatch):
    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    config = _diag_config(tmp_path)
    worker.write_capabilities(config, ["implementation"])

    def write_scan(elapsed, ts, reason_secret, *, alert_event):
        trace = Trace(tmp_path, "run")
        trace.emit("run.started", time=ts)
        trace.emit("github", operation="assigned issues", exit_status=1, http_status=403,
                   reason="HTTP 403, access denied", elapsed=elapsed, time=ts)
        trace.emit(
            "run.failed",
            error_type="GitHubError",
            error=f"GitHub assignment reconciliation failed for acme/* (HTTP 403, access denied) {reason_secret}",
            frames=["cli.py:865 _run_pass", "github.py:435 assigned_issue_urls"],
            time=ts,
        )
        if alert_event == "delivered":
            trace.emit("alert.delivered", backend="smtp", kind="failed", time=ts)
        else:
            trace.emit("alert.suppressed", reason="already delivered", time=ts)
        trace.emit("run.finished", success=False, elapsed_ms=int(elapsed * 1000), time=ts)
        return trace

    first = write_scan(0.34, "2026-12-30T19:37:25.000Z", "ghp_secret1234567890", alert_event="delivered")
    second = write_scan(0.91, "2026-12-30T19:40:10.000Z", "ghp_other9876543210", alert_event="suppressed")

    model = create_autospec(
        run_diagnostics.request_json,
        return_value={
            "assessment": "Queue scan failed because GitHub returned HTTP 403 while listing assigned issues.",
            "prompt": "Check GitHub App Issues read permission and allowed_repos access, then wait for the next queue scan.",
        },
    )
    monkeypatch.setattr(run_diagnostics, "request_json", model)

    app = create_app(
        logs_dir=worker.logs_dir,
        public_state_dir=worker.public_state_dir,
        inbox_dir=worker.inbox_dir,
        state_dir=tmp_path / "autoresearch-state",
        admin_password="password",
        allowed_hosts={"testserver"},
    )
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        client.post("/login", data={"password": "password"})
        before = client.get(f"/runs/{first.run_id}")
        assert before.status_code == 200
        assert "Ask agent" in before.text
        assert "plain-English explanation and fix steps" in before.text

        run_diagnostics.schedule_failure(config, first.run_id)
        assert run_diagnostics.process_diagnosis(config)
        model.assert_called_once()
        evidence = json.loads(model.call_args.args[1][1]["content"])
        assert evidence["repo"] == ""
        assert evidence["command"] == "run"
        assert evidence["kind"] == "Queue scan"
        assert evidence["error_type"] == "GitHubError"
        assert "HTTP 403, access denied" in evidence["error"]
        assert "ghp_secret1234567890" not in json.dumps(evidence)
        assert evidence["frames"] == ["cli.py:865 _run_pass", "github.py:435 assigned_issue_urls"]
        assert any("github operation=assigned issues" in line and "http_status=403" in line for line in evidence["events"])
        assert all("elapsed" not in line and "2026-12-30" not in line for line in evidence["events"])
        assert all("alert." not in line for line in evidence["events"])

        after = client.get(f"/runs/{first.run_id}")
        assert "Agent assessment" in after.text
        assert "How to fix" in after.text
        assert "Copy steps" in after.text
        assert "Check GitHub App Issues read permission" in after.text

        # Second identical failure (different elapsed/timestamps/secret) hits fingerprint cache with no LLM call.
        f1 = run_diagnostics.failure_for(worker.logs_dir, None, Run(worker.logs_dir, first.run_id, read_run(worker.logs_dir, first.run_id)))
        f2 = run_diagnostics.failure_for(worker.logs_dir, None, Run(worker.logs_dir, second.run_id, read_run(worker.logs_dir, second.run_id)))
        assert f1.fingerprint() == f2.fingerprint()
        run_diagnostics.schedule_failure(config, second.run_id)
        assert run_diagnostics.process_diagnosis(config)
        model.assert_called_once()
        reused = client.get(f"/runs/{second.run_id}")
        assert "Check GitHub App Issues read permission" in reused.text


def test_diagnostic_events_enforce_event_allowlist(tmp_path):
    trace = Trace(tmp_path, "run")
    trace.emit("run.started")
    trace.emit("workflow", stage="implementing", reason="workflow-secret", path="/private/workflow",
               error="workflow-error", detail="workflow-detail")
    trace.emit("pi_event", stage="autoresearch", kind="tool", reason="pi-secret", detail="pi-detail")
    trace.emit("harness_event", stage="implementing", kind="step", reason="harness-secret", detail="harness-detail")
    trace.emit("job.finished", stage="failed", reason="finished-secret", path="/private/finished",
               error="finished-error", detail="finished-detail")
    trace.emit("run.failed", error_type="RuntimeError", error="Actual failure detail")
    trace.emit("run.finished", success=False)

    events = read_run(tmp_path / "logs", trace.run_id)
    failure = run_diagnostics.failure_for(tmp_path / "logs", None, Run(tmp_path / "logs", trace.run_id, events))
    rendered = "\n".join(failure.events)
    assert "Actual failure detail" in rendered
    for forbidden in (
        "workflow-secret", "/private/workflow", "workflow-error", "workflow-detail",
        "pi-secret", "pi-detail", "harness-secret", "harness-detail",
        "finished-secret", "/private/finished", "finished-error", "finished-detail",
    ):
        assert forbidden not in rendered


def test_failure_for_requires_concrete_evidence_not_generic_headline(tmp_path):
    # run.finished success=False alone has no blocker, detail or error_type:
    # the generic "Run failed" headline must not enqueue a diagnosis.
    trace = Trace(tmp_path, "run")
    trace.emit("run.started")
    trace.emit("run.finished", success=False)
    logs = tmp_path / "logs"
    run = Run(logs, trace.run_id, read_run(logs, trace.run_id))
    assert run.status == "Attention"
    assert run_diagnostics.failure_for(logs, None, run) is None
    assert run_diagnostics.failure_for(logs, None, run, automatic=True) is None


def test_diagnosis_index_hits_in_o1_beyond_50_files_and_respects_retention(tmp_path, monkeypatch):
    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    config = _diag_config(tmp_path)
    logs = worker.logs_dir

    def write_scan(ts):
        trace = Trace(tmp_path, "run")
        trace.emit("run.started", time=ts)
        trace.emit("github", operation="assigned issues", exit_status=1, http_status=403,
                   reason="HTTP 403, access denied", time=ts)
        trace.emit("run.failed", error_type="GitHubError",
                   error="GitHub assignment reconciliation failed (HTTP 403, access denied)", time=ts)
        trace.emit("run.finished", success=False, time=ts)
        return trace

    model = create_autospec(
        run_diagnostics.request_json,
        return_value={
            "assessment": "Private assessment text.",
            "prompt": "Private remediation steps.",
        },
    )
    monkeypatch.setattr(run_diagnostics, "request_json", model)

    first = write_scan("2026-12-30T10:00:00.000Z")
    run_diagnostics.schedule_failure(config, first.run_id)
    assert run_diagnostics.process_diagnosis(config)
    assert model.call_count == 1

    index_path = logs / "diagnosis_index.json"
    assert index_path.is_file()
    raw_index = index_path.read_text()
    assert first.run_id in raw_index
    assert "Private assessment" not in raw_index and "Private remediation" not in raw_index

    # Push first diagnosis beyond the 50-file fallback scan window while keeping
    # second newer than the dummy files (simulating real chronological mtimes).
    old_mtime = first.path.stat().st_mtime - 200
    os.utime(first.path, (old_mtime, old_mtime))
    os.utime(logs / f"diagnosis-{first.run_id}.json", (old_mtime, old_mtime))
    base_mtime = old_mtime + 10
    for i in range(60):
        rid = f"{i + 1:032x}"
        run_file = logs / f"run-{rid}.jsonl"
        diag_file = logs / f"diagnosis-{rid}.json"
        run_file.write_text('{"event": "run.finished", "success": false}\n')
        diag_file.write_text(json.dumps({
            "fingerprint": f"{i + 1:064x}", "status": "ready", "assessment": "x", "prompt": "y",
        }))
        os.utime(run_file, (base_mtime + i, base_mtime + i))
        os.utime(diag_file, (base_mtime + i, base_mtime + i))

    second = write_scan("2026-12-30T11:00:00.000Z")
    run_diagnostics.schedule_failure(config, second.run_id)
    assert run_diagnostics.process_diagnosis(config)
    assert model.call_count == 1
    assert second.run_id in index_path.read_text()

    # Corrupt index is safely ignored (fallback still works) and rebuilt on next ready write.
    index_path.write_text("{not valid json")
    rebuilt = write_scan("2026-12-30T11:30:00.000Z")
    run_diagnostics.schedule_failure(config, rebuilt.run_id)
    assert run_diagnostics.process_diagnosis(config)
    assert model.call_count == 1
    assert rebuilt.run_id in json.loads(index_path.read_text())["entries"].values()

    # Expire all cached diagnoses via Trace retention; next identical failure must miss cache and prune index.
    for t in (first, second, rebuilt):
        os.utime(t.path, (1, 1))
    third = write_scan("2026-12-30T12:00:00.000Z")
    assert not (logs / f"diagnosis-{first.run_id}.json").exists()
    assert not (logs / f"diagnosis-{second.run_id}.json").exists()
    assert not (logs / f"diagnosis-{rebuilt.run_id}.json").exists()
    run_diagnostics.schedule_failure(config, third.run_id)
    assert run_diagnostics.process_diagnosis(config)
    assert model.call_count == 2
    entries = json.loads(index_path.read_text())["entries"]
    assert list(entries.values()) == [third.run_id]
