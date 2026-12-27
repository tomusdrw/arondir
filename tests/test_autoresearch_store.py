import json
import os
import time
from pathlib import Path

import pytest

from arondir import autoresearch_store, config


def _write_config(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "worker.toml"
    path.write_text(
        f'data_dir = "{tmp_path / "state"}"\n'
        'owner = "example-bot"\n'
        'allowed_repos = ["example/*", "other/special"]\n'
        'endpoints = { default = { url = "http://127.0.0.1:8000/v1" } }\n'
        'models = { default = { endpoint = "default", model = "test-model" } }\n'
        'routing = { default = "default" }\n'
        + extra,
        encoding="utf-8",
    )
    return path


def test_config_autoresearch_defaults_and_validation(tmp_path):
    cfg = config.load(_write_config(tmp_path))
    assert cfg["autoresearch"] == {
        "enabled": True,
        "pi_bin": None,
        "extension_path": None,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
        "notify_on_complete": True,
        "resume_on_restart": True,
    }

    custom = config.load(
        _write_config(
            tmp_path,
            '[autoresearch]\n'
            'enabled = false\n'
            'pi_bin = "/opt/pi/bin/pi"\n'
            'extension_path = "/opt/pi/pi-autoresearch"\n'
            'default_max_iterations = 10\n'
            'max_iterations_limit = 50\n'
            'default_max_minutes = 30\n'
            'max_minutes_limit = 120\n'
            'default_open_pr = false\n'
            'notify_on_complete = false\n'
            'resume_on_restart = false\n',
        )
    )
    assert custom["autoresearch"] == {
        "enabled": False,
        "pi_bin": "/opt/pi/bin/pi",
        "extension_path": "/opt/pi/pi-autoresearch",
        "default_max_iterations": 10,
        "max_iterations_limit": 50,
        "default_max_minutes": 30,
        "max_minutes_limit": 120,
        "default_open_pr": False,
        "notify_on_complete": False,
        "resume_on_restart": False,
    }

    bad_sections = [
        "[autoresearch]\ndefault_max_iterations = 101\nmax_iterations_limit = 100\n",
        "[autoresearch]\ndefault_max_minutes = 481\nmax_minutes_limit = 480\n",
        '[autoresearch]\nenabled = "yes"\n',
        '[autoresearch]\nresume_on_restart = "yes"\n',
        "[autoresearch]\nresume_on_restart = 1\n",
        "[autoresearch]\nmax_minutes_limit = 0\n",
        "[autoresearch]\nmax_iterations_limit = true\n",
        "[autoresearch]\npi_bin = 123\n",
        '[autoresearch]\nextension_path = "   "\n',
    ]
    for section in bad_sections:
        with pytest.raises(ValueError):
            config.load(_write_config(tmp_path, section))


def test_meta_and_inbox_submission_validation(tmp_path):
    cfg = config.load(
        _write_config(
            tmp_path,
            "[autoresearch]\ndefault_max_iterations = 15\nmax_iterations_limit = 40\n"
            "default_max_minutes = 20\nmax_minutes_limit = 90\ndefault_open_pr = false\n",
        )
    )
    data_dir = tmp_path / "state"
    meta_path = autoresearch_store.write_meta(data_dir, cfg)
    assert meta_path == data_dir / "meta" / "allowed-repos.json"
    assert (meta_path.parent.stat().st_mode & 0o777) == 0o700
    assert (meta_path.stat().st_mode & 0o777) == 0o600

    meta = autoresearch_store.read_meta(data_dir / "meta")
    assert meta["allowed_repos"] == ["example/*", "other/special"]
    assert meta["max_iterations_limit"] == 40
    assert meta["max_minutes_limit"] == 90

    inbox_dir = data_dir / "inbox"
    queued = autoresearch_store.enqueue_job(
        inbox_dir,
        {
            "repo": "example/widget",
            "goal": "Reduce test suite runtime without changing assertions.",
            "base_branch": "feature/speed-up",
            "public_title": "Speed up test suite",
            "measure_cmd": "pytest -q",
            "checks_cmd": "pytest -q",
            "metric_name": "duration_ms",
            "metric_unit": "ms",
            "metric_direction": "lower",
        },
        meta,
    )
    job_id = queued["job_id"]
    assert autoresearch_store.JOB_ID_RE.fullmatch(job_id)
    assert queued["max_iterations"] == 15
    assert queued["max_minutes"] == 20
    assert queued["open_pr"] is False

    job_file = inbox_dir / f"job-{job_id}.json"
    assert (inbox_dir.stat().st_mode & 0o777) == 0o700
    assert (job_file.stat().st_mode & 0o777) == 0o600

    listed = autoresearch_store.list_inbox_jobs(inbox_dir)
    assert [item["job_id"] for item in listed] == [job_id]

    invalid_payloads = [
        {"repo": "forbidden/repo", "goal": "Optimize"},
        {"repo": "example/*", "goal": "Optimize"},
        {"repo": "example/widget", "goal": "Optimize", "max_iterations": 41},
        {"repo": "example/widget", "goal": "Optimize", "max_minutes": 91},
        {"repo": "example/widget", "goal": "Optimize", "base_branch": "../bad"},
        {"repo": "example/widget", "goal": "Optimize", "base_branch": "-flag"},
        {"repo": "example/widget", "goal": "Optimize", "base_branch": "@"},
        {"repo": "example/widget", "goal": "Optimize", "base_branch": "foo.lock"},
        {"repo": "example/widget", "goal": "   "},
        {"repo": "example/widget", "goal": "x" * (32 * 1024 + 1)},
        {"repo": "example/widget", "goal": "Optimize", "metric_direction": "sideways"},
        {"repo": "example/widget", "goal": "Optimize", "open_pr": "yes"},
    ]
    for bad in invalid_payloads:
        with pytest.raises(ValueError):
            autoresearch_store.enqueue_job(inbox_dir, bad, meta)
    assert autoresearch_store._valid_branch("@") is False
    with pytest.raises(ValueError, match="disabled"):
        autoresearch_store.validate_submission(
            {"repo": "example/widget", "goal": "Optimize"},
            {"allowed_repos": ["example/*"], "autoresearch": {"enabled": False}},
        )

    mismatched_id = "1" * 32
    (inbox_dir / f"job-{mismatched_id}.json").write_text(
        json.dumps({"job_id": "2" * 32, "repo": "example/widget", "goal": "Spoofed"}),
        encoding="utf-8",
    )
    assert [item["job_id"] for item in autoresearch_store.list_inbox_jobs(inbox_dir)] == [job_id]
    (inbox_dir / f"job-{mismatched_id}.json").unlink()

    assert not autoresearch_store.is_cancelled(inbox_dir, job_id)
    cancel_file = autoresearch_store.request_cancel(inbox_dir, job_id)
    assert (cancel_file.stat().st_mode & 0o777) == 0o600
    assert autoresearch_store.is_cancelled(inbox_dir, job_id)

    consumed = autoresearch_store.consume_inbox_job(inbox_dir, job_id)
    assert consumed is not None and consumed["job_id"] == job_id
    assert not job_file.exists()
    assert autoresearch_store.consume_inbox_job(inbox_dir, job_id) is None

    for bad_id in ("not-hex", "../etc/passwd", "a" * 31, "A" * 32):
        with pytest.raises(ValueError):
            autoresearch_store.request_cancel(inbox_dir, bad_id)
        with pytest.raises(ValueError):
            autoresearch_store.is_cancelled(inbox_dir, bad_id)
        with pytest.raises(ValueError):
            autoresearch_store.consume_inbox_job(inbox_dir, bad_id)

    decoy = tmp_path / "decoy.json"
    decoy.write_text("{}", encoding="utf-8")
    symlink_id = "0" * 32
    (inbox_dir / f"job-{symlink_id}.json").symlink_to(decoy)
    (inbox_dir / f"cancel-{symlink_id}.json").symlink_to(decoy)
    with pytest.raises(ValueError):
        autoresearch_store.consume_inbox_job(inbox_dir, symlink_id)
    with pytest.raises(ValueError):
        autoresearch_store.is_cancelled(inbox_dir, symlink_id)
    with pytest.raises(ValueError):
        autoresearch_store.request_cancel(inbox_dir, symlink_id)


def test_parse_experiment_log_handles_auto_legacy_partial_and_directions(tmp_path):
    work_auto = tmp_path / "auto_lower"
    (work_auto / ".auto").mkdir(parents=True)
    (work_auto / ".auto" / "log.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "config",
                        "metricName": "test_ms",
                        "metricUnit": "ms",
                        "bestDirection": "lower",
                    }
                ),
                json.dumps(
                    {
                        "status": "keep",
                        "metric": 1000,
                        "commit": "1111111",
                        "description": "baseline",
                        "duration_ms": 1200,
                    }
                ),
                json.dumps(
                    {
                        "verdict": "discard",
                        "metric": 500,
                        "commit": "2222222",
                        "summary": "faster but broke checks",
                    }
                ),
                json.dumps(
                    {
                        "status": "crash",
                        "commit": "3333333",
                    }
                ),
                json.dumps(
                    {
                        "status": "keep",
                        "metrics": {"test_ms": 720},
                        "sha": "4444444",
                        "description": "cache parsed fixtures",
                        "duration": 950,
                    }
                ),
            ]
        )
        + '\n{"status": "keep", "metric": 600',
        encoding="utf-8",
    )

    parsed = autoresearch_store.parse_experiment_log(work_auto)
    assert parsed["kept_count"] == 2
    assert parsed["discarded_count"] == 1
    assert parsed["crashed_count"] == 1
    assert parsed["best_commit"] == "4444444"
    assert len(parsed["experiments"]) == 4
    assert parsed["metric"] == {
        "name": "test_ms",
        "unit": "ms",
        "direction": "lower",
        "baseline": 1000.0,
        "best": 720.0,
        "delta_pct": -28.0,
    }

    work_legacy = tmp_path / "legacy_higher"
    work_legacy.mkdir(parents=True)
    (work_legacy / "autoresearch.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "status": "keep",
                        "metric": 100.0,
                        "commit": "aaaa111",
                        "higher_is_better": True,
                        "metric_name": "throughput",
                        "metric_unit": "ops/s",
                    }
                ),
                json.dumps(
                    {
                        "status": "discard",
                        "metric": 250.0,
                        "commit": "bbbb222",
                    }
                ),
                json.dumps(
                    {
                        "status": "keep",
                        "metric": 150.0,
                        "commit": "cccc333",
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )

    legacy = autoresearch_store.parse_experiment_log(work_legacy)
    assert legacy["kept_count"] == 2
    assert legacy["discarded_count"] == 1
    assert legacy["crashed_count"] == 0
    assert legacy["best_commit"] == "cccc333"
    assert legacy["metric"] == {
        "name": "throughput",
        "unit": "ops/s",
        "direction": "higher",
        "baseline": 100.0,
        "best": 150.0,
        "delta_pct": 50.0,
    }

    # Directionless rows respect default_direction="higher" and pick the maximum kept commit.
    work_default_higher = tmp_path / "default_higher"
    (work_default_higher / ".auto").mkdir(parents=True)
    (work_default_higher / ".auto" / "log.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"status": "keep", "metric": 100.0, "commit": "111aaaa", "description": "baseline"}),
                json.dumps({"status": "keep", "metric": 250.0, "commit": "222bbbb", "description": "peak"}),
                json.dumps({"status": "keep", "metric": 180.0, "commit": "333cccc", "description": "regression kept"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    higher_parsed = autoresearch_store.parse_experiment_log(work_default_higher, default_direction="higher")
    assert higher_parsed["metric"]["direction"] == "higher"
    assert higher_parsed["metric"]["baseline"] == 100.0
    assert higher_parsed["metric"]["best"] == 250.0
    assert higher_parsed["metric"]["delta_pct"] == 150.0
    assert higher_parsed["best_commit"] == "222bbbb"
    # Explicit direction in log still overrides default_direction.
    lower_override = autoresearch_store.parse_experiment_log(work_auto, default_direction="higher")
    assert lower_override["metric"]["direction"] == "lower"
    assert lower_override["best_commit"] == "4444444"

    # Non-finite or container timestamps are sanitized so write_state(..., allow_nan=False) never fails.
    work_nan_ts = tmp_path / "nan_timestamps"
    (work_nan_ts / ".auto").mkdir(parents=True)
    (work_nan_ts / ".auto" / "log.jsonl").write_text(
        "\n".join(
            [
                '{"status": "keep", "metric": 10, "commit": "aaa1111", "timestamp": NaN}',
                '{"status": "keep", "metric": 8, "commit": "bbb2222", "timestamp": Infinity}',
                '{"status": "keep", "metric": 7, "commit": "ccc3333", "timestamp": {"nested": 1}}',
                '{"status": "keep", "metric": 6, "commit": "ddd4444", "timestamp": true}',
                json.dumps({"status": "keep", "metric": 5, "commit": "eee5555", "timestamp": "x" * 100}),
                json.dumps({"status": "keep", "metric": 4, "commit": "fff6666", "timestamp": 1700000000}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    sanitized_log = autoresearch_store.parse_experiment_log(work_nan_ts)
    assert [exp["timestamp"] for exp in sanitized_log["experiments"]] == [
        None,
        None,
        None,
        None,
        "x" * 64,
        1700000000,
    ]
    ts_state_path = autoresearch_store.write_state(
        tmp_path / "nan-check-state",
        "a" * 32,
        {"status": "researching", "experiments": sanitized_log["experiments"]},
    )
    assert ts_state_path.is_file()
    with pytest.raises(ValueError):
        autoresearch_store.write_state(
            tmp_path / "nan-check-state",
            "b" * 32,
            {"status": "researching", "metric": {"best": float("nan")}},
        )


def test_state_snapshot_roundtrip_symlink_rejection_and_pruning(tmp_path):
    state_dir = tmp_path / "autoresearch-state"
    id_old = "a" * 32
    id_active = "b" * 32
    id_recent = "c" * 32

    path_old = autoresearch_store.write_state(
        state_dir,
        id_old,
        {"repo": "example/one", "status": "completed", "updated_at": "2026-01-01T00:00:00Z"},
    )
    path_active = autoresearch_store.write_state(
        state_dir,
        id_active,
        {"repo": "example/two", "status": "researching", "updated_at": "2026-01-01T00:00:00Z"},
    )
    path_queued = autoresearch_store.write_state(
        state_dir,
        "d" * 32,
        {"repo": "example/three", "status": "queued", "updated_at": "2026-01-01T00:00:00Z"},
    )
    path_recent = autoresearch_store.write_state(
        state_dir,
        id_recent,
        {"repo": "example/four", "status": "failed", "updated_at": "2026-12-10T00:00:00Z"},
    )

    assert (state_dir.stat().st_mode & 0o777) == 0o700
    assert (path_old.stat().st_mode & 0o777) == 0o600
    assert autoresearch_store.read_state(state_dir, id_old)["repo"] == "example/one"
    assert autoresearch_store.read_state(state_dir, "e" * 32) is None

    listed = autoresearch_store.list_states(state_dir, limit=2)
    assert len(listed) == 2
    assert listed[0]["job_id"] == id_recent

    corrupt_path = state_dir / f"{'e' * 32}.json"
    corrupt_path.write_text("{not-json", encoding="utf-8")

    old_ts = time.time() - 40 * 86400
    for stale in (path_old, path_active, path_queued, corrupt_path):
        os.utime(stale, (old_ts, old_ts))

    pruned = autoresearch_store.prune_states(state_dir, retention_days=30)
    assert pruned == 1
    assert not path_old.exists()
    assert path_active.exists()
    assert path_queued.exists()
    assert path_recent.exists()
    assert corrupt_path.exists()
    corrupt_path.unlink()

    target = tmp_path / "secret.json"
    target.write_text('{"leak": true}', encoding="utf-8")
    symlink_id = "f" * 32
    (state_dir / f"{symlink_id}.json").symlink_to(target)
    with pytest.raises(ValueError):
        autoresearch_store.read_state(state_dir, symlink_id)
    with pytest.raises(ValueError):
        autoresearch_store.write_state(state_dir, symlink_id, {"status": "queued"})


def test_prune_cancel_markers_and_shared_metric_formatters(tmp_path):
    inbox_dir = tmp_path / "inbox"
    state_dir = tmp_path / "autoresearch-state"
    meta = {
        "allowed_repos": ["example/one"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    queued = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/one", "goal": "Keep queued"}, meta)
    id_queued = queued["job_id"]
    id_active = "1" * 32
    id_done = "2" * 32
    id_recent = "3" * 32
    autoresearch_store.write_state(state_dir, id_active, {"repo": "example/one", "status": "researching"})
    autoresearch_store.write_state(state_dir, id_done, {"repo": "example/one", "status": "completed"})

    c_queued = autoresearch_store.request_cancel(inbox_dir, id_queued)
    c_active = autoresearch_store.request_cancel(inbox_dir, id_active)
    c_done = autoresearch_store.request_cancel(inbox_dir, id_done)
    c_recent = autoresearch_store.request_cancel(inbox_dir, id_recent)

    old_ts = time.time() - 40 * 86400
    for marker in (c_queued, c_active, c_done):
        os.utime(marker, (old_ts, old_ts))

    assert autoresearch_store.prune_cancel_markers(inbox_dir, state_dir, retention_days=30) == 1
    assert not c_done.exists()
    assert c_queued.exists()
    assert c_active.exists()
    assert c_recent.exists()

    assert autoresearch_store.format_metric_number(1000.0) == "1000"
    assert autoresearch_store.format_metric_number(float("nan")) == "-"
    assert autoresearch_store.format_metric_number(True) == "-"
    assert autoresearch_store.format_delta_pct(-28.0) == "-28.0%"
    assert autoresearch_store.format_delta_pct(-28.25) == "-28.25%"
    assert autoresearch_store.format_delta_pct(float("inf")) == ""


def test_sanitize_diagnostic_text_and_read_prompt_summary(tmp_path):
    raw = (
        "\x1b[31mFAIL\x1b[0m \x1b]0;Title\x07\x00\x08 "
        "tokens: ghp_1234567890abcdef github_pat_11ABCDEF0123456789 "
        "sk-proj-1234567890abcdef AKIAIOSFODNN7EXAMPLE ASIAIOSFODNN7EXAMPLE\n"
        "auth: Bearer super-secret-jwt url: https://bot:pass123@github.com/org/repo.git\n"
        "assign: api_key=abc123 password=hunter2 token=\"tok_99\" secret=xyz\n"
        "paths: /home/alice/repo/app.py:12 /Users/bob/proj /tmp/arondir-verify-123/work /run/user/1000/sock\n"
        "line\twith\ttab\n"
    )
    sanitized = autoresearch_store.sanitize_diagnostic_text(raw, max_chars=2000)
    assert "\x1b" not in sanitized
    assert "\x00" not in sanitized
    assert "\x08" not in sanitized
    assert "line\twith\ttab" in sanitized
    for secret in (
        "ghp_1234567890abcdef",
        "github_pat_11ABCDEF0123456789",
        "sk-proj-1234567890abcdef",
        "AKIAIOSFODNN7EXAMPLE",
        "ASIAIOSFODNN7EXAMPLE",
        "super-secret-jwt",
        "bot:pass123",
        "abc123",
        "hunter2",
        "tok_99",
        "xyz",
        "/home/",
        "/Users/",
        "/tmp/arondir-",
        "/run/user/",
        "alice",
        "bob",
    ):
        assert secret not in sanitized
    assert "[redacted]" in sanitized
    assert "[redacted-path]:12" in sanitized

    # Truncation keeps tail by default or head when keep_tail=False.
    long_text = "HEAD_" + ("a" * 100) + "_TAIL"
    assert autoresearch_store.sanitize_diagnostic_text(long_text, max_chars=20, keep_tail=True) == ("a" * 15) + "_TAIL"
    assert autoresearch_store.sanitize_diagnostic_text(long_text, max_chars=20, keep_tail=False) == "HEAD_" + ("a" * 15)
    assert autoresearch_store.sanitize_diagnostic_text(None) == ""

    # read_prompt_summary: missing, valid (bounded 64 KiB + sanitized), and symlink rejection.
    work_missing = tmp_path / "missing_work"
    work_missing.mkdir()
    assert autoresearch_store.read_prompt_summary(work_missing) == ""

    work_valid = tmp_path / "valid_work"
    (work_valid / ".auto").mkdir(parents=True)
    secret_file = tmp_path / "secret.md"
    secret_file.write_text("SECRET_SHOULD_NOT_BE_READ", encoding="utf-8")
    (work_valid / ".auto" / "prompt.md").write_text(
        "\x1b[32mPlaybook header\x1b[0m\nPath: /home/alice/work\nToken: ghp_1234567890abcdef\n" + ("z" * 70000),
        encoding="utf-8",
    )
    summary = autoresearch_store.read_prompt_summary(work_valid, max_chars=1500)
    assert summary.startswith("Playbook header\nPath: [redacted-path]\nToken: [redacted]")
    assert len(summary) == 1500
    assert "ghp_" not in summary
    assert "/home/" not in summary

    # Symlinked prompt.md rejected.
    work_sym_file = tmp_path / "sym_file_work"
    (work_sym_file / ".auto").mkdir(parents=True)
    (work_sym_file / ".auto" / "prompt.md").symlink_to(secret_file)
    with pytest.raises(ValueError, match="symbolic link"):
        autoresearch_store.read_prompt_summary(work_sym_file)

    # Symlinked .auto directory rejected.
    work_sym_dir = tmp_path / "sym_dir_work"
    work_sym_dir.mkdir()
    secret_dir = tmp_path / "secret_dir"
    secret_dir.mkdir()
    (secret_dir / "prompt.md").write_text("secret", encoding="utf-8")
    (work_sym_dir / ".auto").symlink_to(secret_dir)
    with pytest.raises(ValueError, match="symbolic link"):
        autoresearch_store.read_prompt_summary(work_sym_dir)


@pytest.mark.parametrize("keep_tail", [True, False])
def test_diagnostics_redact_command_and_json_credentials_before_clipping(keep_tail):
    for raw in (
        "bench --to\x1b[31mken\x1b[0m " + "private" * 100,
        '{"password": "' + "private" * 100 + '"}',
        "token=first bench --api-key private",
    ):
        cleaned = autoresearch_store.sanitize_diagnostic_text(raw, max_chars=40, keep_tail=keep_tail)
        assert "[redacted]" in cleaned
        assert "private" not in cleaned and "first" not in cleaned


def test_parse_experiment_log_extracts_sanitized_per_experiment_diagnostic(tmp_path):
    work = tmp_path / "diag_log"
    (work / ".auto").mkdir(parents=True)
    (work / ".auto" / "log.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"status": "keep", "metric": 100, "commit": "1111111", "description": "clean"}),
                json.dumps(
                    {
                        "status": "crash",
                        "description": "oom",
                        "error": "\x1b[31mCrash at /home/alice/app.py with sk-1234567890\x1b[0m",
                        "stderr": "ignored because error comes first",
                    }
                ),
                json.dumps({"status": "discard", "metric": 200, "stderr": "stderr tail " + ("x" * 600)}),
                json.dumps({"status": "discard", "metric": 210, "output_tail": "output tail text"}),
                json.dumps({"status": "discard", "metric": 220, "output": "raw output text"}),
                json.dumps({"status": "discard", "metric": 230, "reason": "regression reason"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    parsed = autoresearch_store.parse_experiment_log(work)
    exps = parsed["experiments"]
    assert exps[0]["diagnostic"] == ""
    assert exps[1]["diagnostic"] == "Crash at [redacted-path] with [redacted]"
    assert len(exps[2]["diagnostic"]) == 500
    assert exps[2]["diagnostic"] == "x" * 500
    assert exps[3]["diagnostic"] == "output tail text"
    assert exps[4]["diagnostic"] == "raw output text"
    assert exps[5]["diagnostic"] == "regression reason"


def test_read_prompt_and_log_reject_fifos_non_dir_and_redact_prefixed_secrets(tmp_path, monkeypatch):
    # 1. Prefixed env-var secrets are redacted cleanly.
    cleaned = autoresearch_store.sanitize_diagnostic_text(
        "GITHUB_TOKEN=raw_gh_val OPENAI_API_KEY=raw_oai_val DB_PASSWORD=raw_pw APP_SECRET=raw_sec"
    )
    assert "raw_gh_val" not in cleaned
    assert "raw_oai_val" not in cleaned
    assert "raw_pw" not in cleaned
    assert "raw_sec" not in cleaned
    assert cleaned.count("[redacted]") == 4

    # 2. FIFOs in .auto/prompt.md and .auto/log.jsonl fail fast (non-blocking) with ValueError.
    work_fifo = tmp_path / "fifo_work"
    (work_fifo / ".auto").mkdir(parents=True)
    os.mkfifo(work_fifo / ".auto" / "prompt.md")
    os.mkfifo(work_fifo / ".auto" / "log.jsonl")
    with pytest.raises(ValueError, match="regular file"):
        autoresearch_store.read_prompt_summary(work_fifo)
    with pytest.raises(ValueError, match="regular file"):
        autoresearch_store.parse_experiment_log(work_fifo)

    # 3. Regular file at .auto raises ValueError (never raw NotADirectoryError).
    work_nondir = tmp_path / "nondir_work"
    work_nondir.mkdir()
    (work_nondir / ".auto").write_text("not a dir", encoding="utf-8")
    with pytest.raises(ValueError, match="expected directory"):
        autoresearch_store.parse_experiment_log(work_nondir)

    # 4. Oversized .auto/log.jsonl is bounded while preserving header and tail entries.
    work_big = tmp_path / "big_work"
    (work_big / ".auto").mkdir(parents=True)
    header = json.dumps({"type": "config", "metric_name": "latency", "unit": "ms", "direction": "lower"})
    filler = "\n".join(json.dumps({"status": "discard", "metric": 900.0, "description": "x" * 200}) for _ in range(30))
    winner = json.dumps({"status": "keep", "metric": 120.0, "commit": "abc1234", "description": "tail winner"})
    (work_big / ".auto" / "log.jsonl").write_text(f"{header}\n{filler}\n{winner}\n", encoding="utf-8")
    monkeypatch.setattr(autoresearch_store, "_MAX_LOG_BYTES", 1024)
    parsed = autoresearch_store.parse_experiment_log(work_big)
    assert parsed["metric"]["name"] == "latency"
    assert parsed["best_commit"] == "abc1234"
    assert len(parsed["experiments"]) < 30


def test_write_meta_and_validate_submission_reject_non_positive_int_limits(tmp_path):
    limit_fields = (
        "default_max_iterations",
        "max_iterations_limit",
        "default_max_minutes",
        "max_minutes_limit",
    )
    for field in limit_fields:
        for bad in (True, False, 2.5, 0, -3, "10"):
            with pytest.raises(ValueError, match=f"{field} must be a positive integer"):
                autoresearch_store.write_meta(
                    tmp_path / "data",
                    {"allowed_repos": ["acme/app"], "autoresearch": {field: bad}},
                )
            with pytest.raises(ValueError, match=f"{field} must be a positive integer"):
                autoresearch_store.validate_submission(
                    {"repo": "acme/app", "goal": "Speed up parser"},
                    {"allowed_repos": ["acme/app"], "enabled": True, field: bad},
                )


def test_list_state_ids_returns_regular_matching_ids_without_opening(tmp_path):
    state_dir = tmp_path / "state"
    assert autoresearch_store.list_state_ids(state_dir) == set()

    state_dir.mkdir()
    valid_a = "a" * 32
    valid_b = "b" * 32
    sym_id = "c" * 32
    dir_id = "d" * 32

    (state_dir / f"{valid_a}.json").write_text("{not even parsed", encoding="utf-8")
    (state_dir / f"{valid_b}.json").write_text("{}", encoding="utf-8")
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    (state_dir / f"{sym_id}.json").symlink_to(target)
    (state_dir / f"{dir_id}.json").mkdir()
    (state_dir / "not-a-job.json").write_text("{}", encoding="utf-8")

    assert autoresearch_store.list_state_ids(state_dir) == {valid_a, valid_b}


def test_pi_baseline_failures_have_separate_counts_diagnostics_and_real_duration(tmp_path):
    auto = tmp_path / ".auto"
    auto.mkdir()
    rows = [
        {"type": "config", "metricName": "bytes"},
        {"status": "crash", "metric": 0, "timing": {"runSeconds": 0.858, "loopSeconds": 600},
         "asi": {"rollback_reason": "benchmark failed (exit 1)", "learning": "Offline /home/dev/cache token=private"}},
        {"status": "checks_failed", "metric": 75, "asi": {"rollback_reason": "checks.sh failed"}},
        {"status": "keep", "metric": 100, "commit": "aaaaaaa", "asi": {"learning": "private note"}},
        {"status": "crash", "metric": 0, "error": "failed", "duration_ms": 50,
         "timing": {"runSeconds": 11}, "asi": {"rollback_reason": "lower priority"}},
        {"status": "keep", "metric": 0, "commit": "bbbbbbb"},
    ]
    log_file = auto / "log.jsonl"
    log_file.write_text("".join(json.dumps(row) + "\n" for row in rows[:3]))
    early = autoresearch_store.parse_experiment_log(tmp_path)
    assert early["metric"]["baseline"] is None
    assert early["setup_count"] == 2 and early["crashed_count"] == 0
    assert early["discarded_count"] == 0
    log_file.write_text("".join(json.dumps(row) + "\n" for row in rows))
    parsed = autoresearch_store.parse_experiment_log(tmp_path)
    assert parsed["setup_count"] == 2 and parsed["crashed_count"] == 1
    assert parsed["metric"]["baseline"] == 100
    assert parsed["metric"]["best"] == 0
    exps = parsed["experiments"]
    assert [r["phase"] for r in exps] == ["setup", "setup", "baseline", "experiment", "experiment"]
    assert [r["metric"] for r in exps] == [None, 75, 100, None, 0]
    assert exps[0]["duration_ms"] == 858
    assert exps[0]["diagnostic"] == "benchmark failed (exit 1)\nOffline [redacted-path] token=[redacted]"
    assert exps[1]["diagnostic"] == "checks.sh failed"
    assert exps[2]["diagnostic"] == ""
    assert exps[3]["duration_ms"] == 50 and exps[3]["diagnostic"] == "failed"


@pytest.mark.parametrize("value", [None, False, "42", float("inf")])
def test_unmeasured_keep_cannot_supply_a_commit_for_resume_or_publication(tmp_path, value):
    rows = [{"status": "crash", "metric": 0}, {"status": "keep", "metric": value, "commit": "abc1234"}]
    (tmp_path / "autoresearch.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n")
    parsed = autoresearch_store.parse_experiment_log(tmp_path)
    assert all(row["phase"] != "baseline" for row in parsed["experiments"])
    assert parsed["metric"]["best"] is None
    assert parsed["best_commit"] is None


@pytest.mark.parametrize(("results", "expected"), [
    ([], (None, None, None)),
    ([("discard", 47)], (47, None, None)),
    ([("discard", 47), ("keep", 50), ("keep", 60)], (50, 60, 20)),
    ([("keep", 0)], (0, 0, 0)),
])
def test_legacy_snapshot_recomputes_metric_after_setup_failures(tmp_path, results, expected):
    rows = [{"index": 1, "status": "crash", "metric": 0}]
    rows.extend({"index": i, "status": status, "metric": value}
                for i, (status, value) in enumerate(results, start=2))
    job_id = "a" * 32
    metadata = {"name": "throughput", "unit": "ops/s", "direction": "higher"}
    path = autoresearch_store.write_state(tmp_path, job_id, {
        "experiments": rows, "iterations_completed": len(rows),
        "metric": dict(metadata, baseline=0, best=0, delta_pct=0),
    })
    original = path.read_bytes()
    snapshot = autoresearch_store.read_state(tmp_path, job_id)
    assert snapshot["setup_count"] == 1
    assert snapshot["experiments"][0]["metric"] is None
    baseline, best, delta = expected
    assert snapshot["metric"] == dict(metadata, baseline=baseline, best=best, delta_pct=delta)
    assert autoresearch_store.list_states(tmp_path) == [snapshot]
    assert path.read_bytes() == original


def test_legacy_snapshot_keeps_original_metric_for_incomplete_history(tmp_path):
    job_id = "b" * 32
    metric = {"baseline": 100, "best": 80, "delta_pct": -20}
    autoresearch_store.write_state(tmp_path, job_id, {
        "experiments": [{"index": 1, "status": "crash", "metric": 0}],
        "iterations_completed": 3, "metric": metric,
    })
    assert autoresearch_store.read_state(tmp_path, job_id)["metric"] == metric


def test_pi_untrusted_metadata_is_bounded_and_optional(tmp_path):
    (tmp_path / ".auto").mkdir()
    rows = [
        {"status": "crash", "timing": {"runSeconds": seconds}, "asi": []}
        for seconds in (None, -1, False, float("inf"), 1e307, 10**500)
    ] + [{"status": "crash", "timing": [], "asi": {"rollback_reason": "exit 1", "learning": "x"*600}}]
    (tmp_path / ".auto/log.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n")
    parsed = autoresearch_store.parse_experiment_log(tmp_path)
    assert all(row["duration_ms"] is None for row in parsed["experiments"])
    detail = parsed["experiments"][-1]["diagnostic"]
    assert detail.startswith("exit 1") and len(detail) <= 500
    json.dumps(parsed, allow_nan=False)


@pytest.mark.parametrize("candidate", [
    {"metrics": {"startup_images": 10}},
    {"metrics": {"startup_ms": None, "value": 10}, "score": 10},
    {"metricName": "startup_images", "metric": 10},
    {"metric": {"name": "startup_images", "value": 10}},
    {"metricUnit": "s", "metric": 10},
    {"direction": "higher", "metric": 10},
    {"metric": {"name": "startup_ms", "unit": "s", "value": 10}, "metricUnit": "ms"},
    {"metricName": ["startup_ms"], "metric": 10},
    {"metric": None, "score": 10},
    {"score": 10},
    {"value": 10},
])
def test_primary_metric_never_falls_back_to_another_measurement(tmp_path, candidate):
    rows = [
        {"type": "config", "metricName": "startup_ms", "metricUnit": "ms", "bestDirection": "lower"},
        {"status": "keep", "metric": 1000, "commit": "aaaaaaa", "metrics": {"startup_images": 1}},
        {"status": "keep", "commit": "bbbbbbb", **candidate},
    ]
    (tmp_path / "autoresearch.jsonl").write_text("\n".join(map(json.dumps, rows)))
    log = autoresearch_store.parse_experiment_log(tmp_path)
    assert log["experiments"][1]["metric"] is None
    assert log["metric"]["best"] == 1000
    assert log["metric"]["delta_pct"] == 0
    assert log["best_commit"] == "aaaaaaa"
    assert log["metric_error"]


def test_new_header_cannot_relabel_following_scalar_measurements(tmp_path):
    rows = [
        {"type": "config", "metricName": "startup_ms", "metricUnit": "ms"},
        {"status": "keep", "metric": 1000, "commit": "aaaaaaa"},
        {"type": "config", "metricName": "startup_images"},
        {"status": "keep", "metric": 10, "commit": "bbbbbbb"},
    ]
    (tmp_path / "autoresearch.jsonl").write_text("\n".join(map(json.dumps, rows)))
    log = autoresearch_store.parse_experiment_log(tmp_path)
    assert log["metric"]["best"] == 1000
    assert log["metric_error"]
