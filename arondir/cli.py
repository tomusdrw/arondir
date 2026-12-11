"""Command-line entry points and run supervision."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path

from .autoresearch_store import (
    JOB_ID_RE,
    enqueue_job,
    is_cancelled,
    list_inbox_jobs,
    list_states,
    prune_states,
    read_state,
    request_cancel,
    validate_submission,
    write_meta,
)
from .cache import prune
from .config import load
from .discovery import PreparationBlocked
from .telemetry import Alerts, Trace


def components(config, emit):
    from .coordination import Store
    from .harness import Harness
    from .workflow import Workflow

    return Store(config, emit), Workflow(config, Harness(config, emit), emit)


def missing_intake(config, store, trace):
    known = {url.lower().rstrip("/") for url in store.known_issue_urls}
    seen = set()
    for scope in config["allowed_repos"]:
        flag, value = ("--owner", scope[:-2]) if scope.endswith("/*") else ("--repo", scope)
        result = subprocess.run(
            ["gh", "search", "issues", flag, value, "--assignee", config["owner"], "--state",
             "open", "--limit", "1000", "--json", "url"], capture_output=True,
            text=True, timeout=60, env=os.environ | {"GH_PROMPT_DISABLED": "1"},
        )
        if result.returncode:
            raise RuntimeError("GitHub assignment reconciliation failed: " + result.stderr.strip()[:500])
        seen.update(row["url"].lower().rstrip("/") for row in json.loads(result.stdout))
    for url in sorted(seen - known):
        trace.emit("intake.missing", issue=url)
        print(f"Assigned issue awaiting external intake: {url}")


def error_fields(exc):
    frames = traceback.extract_tb(exc.__traceback__)[-6:]
    return {"error_type": type(exc).__name__, "error": str(exc) or type(exc).__name__,
            "frames": [f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in frames]}


class QueueEvents:
    faults = {"invalid_spec", "identity_conflict", "assignment_deferred", "coordination_unavailable",
              "assignment_blocked"}

    def __init__(self, trace, alerts):
        self.trace = trace
        self.alerts = alerts
        self.observed = set()
        self.unavailable = False

    def __call__(self, event, **fields):
        self.trace.emit(event, **fields)
        if event in self.faults:
            identity = fields.get("path") or fields.get("assignment") or "remote"
            source = f"queue:{event}:{identity}"
            reason = fields.get("reason", event)
            if source not in self.observed:
                print(self.trace.clean(f"{identity}: {reason}"), file=sys.stderr)
                self.alerts.issue(source, "blocked", reason)
            self.observed.add(source)
            self.unavailable |= event == "coordination_unavailable"


def _ensure_private_dir(root: Path, *, create: bool = True) -> None:
    if root.is_symlink():
        raise ValueError("data_dir must not be a symbolic link")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink():
            raise ValueError("data_dir must not be a symbolic link")
    elif not root.exists():
        return
    if root.stat().st_mode & 0o077:
        raise ValueError("data_dir must be private (chmod 700)")


def _autoresearch_meta(config: dict) -> dict:
    ar = config.get("autoresearch") or {}
    return {
        "allowed_repos": list(config["allowed_repos"]),
        "enabled": bool(ar.get("enabled", True)),
        "default_max_iterations": int(ar.get("default_max_iterations", 25)),
        "max_iterations_limit": int(ar.get("max_iterations_limit", 100)),
        "default_max_minutes": int(ar.get("default_max_minutes", 60)),
        "max_minutes_limit": int(ar.get("max_minutes_limit", 480)),
        "default_open_pr": bool(ar.get("default_open_pr", True)),
    }


def _autoresearch_payload(args) -> dict:
    payload = {
        "repo": args.repo,
        "goal": args.goal,
        "base_branch": args.base_branch,
        "public_title": args.public_title,
        "max_iterations": args.max_iterations,
        "max_minutes": args.max_minutes,
        "open_pr": False if args.no_pr else None,
        "measure_cmd": args.measure_cmd,
        "checks_cmd": args.checks_cmd,
        "metric_name": args.metric_name,
        "metric_unit": args.metric_unit,
        "metric_direction": args.metric_direction,
    }
    return {key: value for key, value in payload.items() if value is not None}


def _autoresearch_job_id(job) -> tuple[str, str]:
    raw_job_id = job.meta.get("job_id")
    if isinstance(raw_job_id, str) and JOB_ID_RE.fullmatch(raw_job_id):
        return raw_job_id, raw_job_id
    candidate = str(getattr(job, "key", ""))[:32]
    state_job_id = (
        candidate
        if JOB_ID_RE.fullmatch(candidate)
        else hashlib.sha256(str(getattr(job, "key", "")).encode("utf-8")).hexdigest()[:32]
    )
    notif_job_id = raw_job_id.strip() if isinstance(raw_job_id, str) and raw_job_id.strip() else state_job_id
    return notif_job_id, state_job_id


def _resolve_data_dir(config, trace, alerts) -> Path | None:
    if config and config.get("data_dir"):
        return Path(config["data_dir"])
    for candidate in (getattr(alerts, "path", None), getattr(getattr(trace, "path", None), "parent", None)):
        if isinstance(candidate, (str, Path)):
            return Path(candidate).parent
    return None


def _format_metric_number(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _format_delta_pct(delta_pct) -> str:
    if delta_pct is None:
        return ""
    if round(delta_pct, 1) == round(delta_pct, 2):
        return f"{delta_pct:+.1f}%"
    return f"{delta_pct:+.2f}%"


def _format_metric_summary(metric: dict) -> str:
    if not isinstance(metric, dict):
        return ""
    baseline = metric.get("baseline")
    best = metric.get("best")
    if baseline is None or best is None:
        return ""
    unit = metric.get("unit") or ""
    b_str = f"{_format_metric_number(baseline)}{unit}"
    best_str = f"{_format_metric_number(best)}{unit}"
    delta = _format_delta_pct(metric.get("delta_pct"))
    delta_part = f" ({delta})" if delta else ""
    name = metric.get("name")
    label = f"Metric ({name})" if name else "Metric"
    return f"{label}: {b_str} → {best_str}{delta_part}"


def _autoresearch_completion_summary(stage: str, outcome: str, snapshot: dict | None, observed: dict) -> str:
    if snapshot is None:
        stop_reason = observed.get("stop_reason")
        lines = [f"Status: {outcome}" + (f" ({stop_reason})" if stop_reason else "")]
        if observed.get("kept_count") is not None:
            lines.append(f"Kept experiments: {observed['kept_count']}")
        return "\n".join(lines)
    status = snapshot.get("status") or stage
    stop_reason = snapshot.get("stop_reason") or observed.get("stop_reason")
    lines = [f"Status: {status}" + (f" ({stop_reason})" if stop_reason else "")]
    if metric_line := _format_metric_summary(snapshot.get("metric") or {}):
        lines.append(metric_line)
    kept = int(snapshot.get("kept_count") or 0)
    discarded = int(snapshot.get("discarded_count") or 0)
    crashed = int(snapshot.get("crashed_count") or 0)
    total = int(snapshot.get("iterations_completed") or (kept + discarded + crashed))
    lines.append(f"Experiments: {total} run ({kept} kept, {discarded} discarded, {crashed} crashed)")
    if snapshot.get("verification_summary"):
        lines.append(str(snapshot["verification_summary"]))
    return "\n".join(lines)


def _notify_autoresearch_complete_if_needed(job, repo, stage, outcome, url, observed, trace, alerts, config):
    ar_config = (config or {}).get("autoresearch") or {}
    if not ar_config.get("notify_on_complete", True):
        return
    notif_job_id, state_job_id = _autoresearch_job_id(job)
    snapshot = None
    data_dir = _resolve_data_dir(config, trace, alerts)
    if data_dir is not None:
        state_dir = data_dir / "autoresearch-state"
        if state_dir.exists():
            try:
                snapshot = read_state(state_dir, state_job_id)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                trace.emit("autoresearch.state_read_failed", error=str(exc))
    pr_url = url or (snapshot.get("pr_url") if snapshot else "") or ""
    summary = _autoresearch_completion_summary(stage, outcome, snapshot, observed)
    alerts.notify_autoresearch_complete(notif_job_id, repo, summary, url=pr_url)


def process_job(job, action, trace, alerts, config=None, *, notify=True):
    repo = job.meta.get("target_repo", "")
    with trace.scope(job=job.key, repo=repo):
        trace.last_stage = {}
        trace.emit("job.started", work_type=job.meta.get("work_type", "implementation"),
                   stage=job.meta.get("implementation_status"))
        try:
            action(job)
            if finish_work := getattr(job, "finish_work", None):
                finish_work()
        except Exception as exc:
            detail = trace.clean(str(exc) or type(exc).__name__)
            trace.emit("job.failed", **error_fields(exc),
                       stage=job.meta.get("implementation_status"))
            environment_request = isinstance(exc, PreparationBlocked)
            try:
                if record_failure := getattr(job, "record_failure", None):
                    if environment_request:
                        record_failure(blocker=detail)
                    else:
                        record_failure()
            except Exception as record_error:
                trace.emit("job.failure_state_error", **error_fields(record_error))
            failed_stage = trace.last_stage.get("stage") or job.meta.get("implementation_status") or "assignment"
            summary = f"{type(exc).__name__} during {failed_stage}. See the private run log for details."
            if environment_request and job.meta.get("implementation_status") != "failed":
                alerts.issue(job.key, "blocked", detail, repo=repo)
            else:
                alerts.issue(job.key, "failed", summary, repo=repo, cause=getattr(exc, "alert_cause", detail))
            print(f"{job.key}: {detail} (run {trace.run_id})", file=sys.stderr)
            return False
        stage = job.meta.get("implementation_status", "inspected")
        url = job.meta.get("implementation_pr") or job.meta.get("source_pr_url", "")
        reason = job.meta.get("blocker", "")
        local = getattr(job, "local", {})
        observed = trace.last_stage
        outcome = observed.get("stage", stage)
        report = {"stage": stage, "outcome": outcome, "pr": url, "blocker": reason,
                  "branch": local.get("branch"), "head": observed.get("head") or job.meta.get("reviewed_head_sha") or local.get("head"),
                  "review": job.meta.get("review_url"), "next": observed.get("next_condition"),
                  "verified_checks": len(local.get("verification", []))}
        trace.emit("job.finished", **report)
        if stage == "blocked":
            alerts.issue(job.key, "blocked", reason or "Assignment requires attention", repo=repo, url=url)
        elif stage == "failed":
            alerts.issue(job.key, "failed", reason or "Assignment failed", repo=repo, url=url)
        else:
            alerts.clear(job.key)
            if notify and job.meta.get("work_type") == "autoresearch" and stage in {"completed", "pr_open"}:
                _notify_autoresearch_complete_if_needed(job, repo, stage, outcome, url, observed, trace, alerts, config)
        print(trace.clean(" ".join(str(s) for s in (repo, job.key, outcome) if s)))
        for name in ("branch", "head", "pr", "review", "verified_checks", "blocker", "next"):
            value = report[name]
            if value:
                rendered = ", ".join(value) if isinstance(value, list) else value
                print(trace.clean(f"  {name}: {rendered}"))
        return stage not in {"blocked", "failed"}


def supervise(args, config, trace, alerts, events):
    store, worker = components(config, events)
    if args.command == "autoresearch":
        record = enqueue_job(Path(config["data_dir"]) / "inbox", _autoresearch_payload(args), _autoresearch_meta(config))
        print(record["job_id"])
        job = store.claim_inbox_job(record["job_id"], eligible=worker.eligible)
        if job is not None:
            return process_job(job, worker.run, trace, alerts, config=config)
        print("Autoresearch job is not eligible to run.")
        return False
    if args.command == "run":
        job = store.next_job(args.file, eligible=worker.eligible)
        if job is not None:
            return process_job(job, worker.run, trace, alerts, config=config)
        if not args.file and config["specs_url"]:
            missing_intake(config, store, trace)
        trace.emit("queue.idle")
        print("No actionable assignment.")
        return True
    jobs = sorted(store.monitor_jobs(), key=lambda j: j.key)
    cursor = Path(config["data_dir"]) / "monitor-cursor"
    last = cursor.read_text() if cursor.exists() else ""
    ordered = [j for j in jobs if j.key > last] + [j for j in jobs if j.key <= last]
    selected = ordered[:config["monitor_limit"]]
    trace.emit("monitor.selected", eligible=len(jobs), selected=len(selected))
    success = True
    for job in selected:
        if not process_job(job, worker.monitor, trace, alerts, config=config, notify=False):
            success = False
        tmp = cursor.with_suffix(".tmp")
        tmp.write_text(job.key)
        tmp.replace(cursor)
    if not jobs:
        print("No assignments awaiting PR follow-up.")
    return success


def show_autoresearch_status(root: Path, job_id: str | None) -> int:
    state_dir = root / "autoresearch-state"
    inbox_dir = root / "inbox"
    if job_id is not None:
        if not JOB_ID_RE.fullmatch(job_id):
            raise ValueError("invalid job_id: expected 32 lowercase hex characters")
        if (inbox_dir / f"job-{job_id}.json").is_symlink():
            raise ValueError(f"refusing symbolic link: {inbox_dir / f'job-{job_id}.json'}")
        snap = read_state(state_dir, job_id)
        cancelled = is_cancelled(inbox_dir, job_id)
        if snap is not None:
            print(f"job_id: {snap['job_id']}")
            for key in ("repo", "status", "stop_reason", "base_branch", "branch", "head", "pr_url"):
                if snap.get(key):
                    print(f"{key}: {snap[key]}")
            if cancelled:
                print("cancel_requested: true")
            iters = snap.get("iterations_completed", 0)
            max_iters = snap.get("max_iterations")
            kept = snap.get("kept_count", 0)
            discarded = snap.get("discarded_count", 0)
            crashed = snap.get("crashed_count", 0)
            iter_str = f"{iters}/{max_iters}" if max_iters is not None else str(iters)
            print(f"iterations: {iter_str} (kept={kept}, discarded={discarded}, crashed={crashed})")
            if metric_line := _format_metric_summary(snap.get("metric") or {}):
                print(metric_line)
            if snap.get("verification_summary"):
                print(f"verification: {snap['verification_summary']}")
            for key in ("started_at", "finished_at", "updated_at"):
                if snap.get(key):
                    print(f"{key}: {snap[key]}")
            if snap.get("goal_summary"):
                print(f"goal: {snap['goal_summary']}")
            return 0
        queued = next((item for item in list_inbox_jobs(inbox_dir) if item.get("job_id") == job_id), None)
        if queued is not None:
            print(f"job_id: {queued['job_id']}")
            print(f"repo: {queued.get('repo', '')}")
            print("status: queued")
            if cancelled:
                print("cancel_requested: true")
            for key in ("created_at", "base_branch", "max_iterations", "max_minutes", "open_pr"):
                if queued.get(key) is not None:
                    print(f"{key}: {queued[key]}")
            if queued.get("goal"):
                print(f"goal: {' '.join(str(queued['goal']).split())[:240]}")
            return 0
        print(f"Autoresearch job not found: {job_id}", file=sys.stderr)
        return 1

    states = list_states(state_dir, limit=50)
    seen_ids = {snap.get("job_id") for snap in states if snap.get("job_id")}
    queued_jobs = [item for item in list_inbox_jobs(inbox_dir) if item.get("job_id") not in seen_ids]
    if not queued_jobs and not states:
        print("No autoresearch jobs.")
        return 0
    for item in queued_jobs:
        jid = item["job_id"]
        cancel_tag = " [cancelling]" if is_cancelled(inbox_dir, jid) else ""
        goal = " ".join(str(item.get("goal") or "").split())[:80]
        print(f"{jid} queued{cancel_tag} {item.get('repo', '')} {goal}".strip())
    for snap in states:
        jid = snap["job_id"]
        status = snap.get("status", "unknown")
        repo = snap.get("repo", "")
        iters = snap.get("iterations_completed", 0)
        max_iters = snap.get("max_iterations")
        iter_str = f"iter={iters}/{max_iters}" if max_iters is not None else f"iter={iters}"
        parts = [jid, status, repo, iter_str, f"kept={snap.get('kept_count', 0)}"]
        if metric_str := _format_metric_summary(snap.get("metric") or {}):
            parts.append(metric_str)
        if snap.get("pr_url"):
            parts.append(snap["pr_url"])
        print(" ".join(p for p in parts if p))
    return 0


def show_logs(directory, run_id):
    if run_id:
        if not re.fullmatch("[0-9a-f]{32}", run_id):
            raise ValueError("run ID must be 32 lowercase hexadecimal characters")
        with (directory / "logs" / f"run-{run_id}.jsonl").open() as log:
            for line in log:
                print(line, end="")
    else:
        for path in sorted((directory / "logs").glob("run-*.jsonl"),
                           key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
            with path.open() as log:
                first = log.readline()
                if first:
                    record = json.loads(first)
                    print(record["time"], record["command"], record["run_id"])


def _build_parser():
    parser = argparse.ArgumentParser(prog="arondir", description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(os.environ.get(
        "ARONDIR_CONFIG", "~/.config/arondir/config.toml")), help="operator TOML file")
    cmds = parser.add_subparsers(dest="command", required=True)
    run = cmds.add_parser("run", help="claim one assignment or resume a manual spec")
    run.add_argument("file", type=Path, nargs="?")
    cmds.add_parser("monitor", help="maintain assigned pull requests")
    logs = cmds.add_parser("logs", help="list recent runs or print one JSONL trace")
    logs.add_argument("run_id", nargs="?")
    ar_cmd = cmds.add_parser("autoresearch", help="submit, inspect, or cancel autoresearch jobs")
    ar_cmd.add_argument("--repo", help="target repository (OWNER/REPO)")
    ar_cmd.add_argument("--goal", help="optimization goal description")
    ar_cmd.add_argument("--base", dest="base_branch", help="base branch name")
    ar_cmd.add_argument("--public-title", help="public PR title override")
    ar_cmd.add_argument("--max-iterations", type=int, help="maximum experiment iterations")
    ar_cmd.add_argument("--max-minutes", type=int, help="wall-clock budget in minutes")
    ar_cmd.add_argument("--no-pr", action="store_true", help="skip branch push and pull request creation")
    ar_cmd.add_argument("--measure-cmd", help="benchmark measurement command")
    ar_cmd.add_argument("--checks-cmd", help="guardrail checks command")
    ar_cmd.add_argument("--metric-name", help="primary metric name")
    ar_cmd.add_argument("--metric-unit", help="primary metric unit")
    ar_cmd.add_argument("--metric-direction", choices=("lower", "higher"), help="better metric direction")
    ar_cmd.add_argument("--now", action="store_true", help="run immediately under worker.lock")
    ar_sub = ar_cmd.add_subparsers(dest="autoresearch_action")
    ar_status = ar_sub.add_parser("status", help="show autoresearch job status")
    ar_status.add_argument("job_id", nargs="?", help="specific 32-hex job ID")
    ar_cancel = ar_sub.add_parser("cancel", help="request cancellation of an autoresearch job")
    ar_cancel.add_argument("job_id", help="32-hex job ID to cancel")
    return parser, ar_cmd


_SUBMIT_FLAGS = (
    "repo", "goal", "base_branch", "public_title", "max_iterations", "max_minutes",
    "no_pr", "measure_cmd", "checks_cmd", "metric_name", "metric_unit", "metric_direction", "now",
)


def main(argv=None):
    parser, ar_cmd = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "autoresearch":
        if args.autoresearch_action is not None:
            if any(
                bool(getattr(args, name)) if name in {"no_pr", "now"} else getattr(args, name) is not None
                for name in _SUBMIT_FLAGS
            ):
                ar_cmd.error("submit options cannot be combined with 'status' or 'cancel'")
        elif args.repo is None or args.goal is None:
            ar_cmd.error("--repo and --goal are required unless running 'status' or 'cancel'")
    original_mask = os.umask(0o077)
    try:
        config = load(args.config)
        root = Path(config["data_dir"])
        if args.command == "logs":
            show_logs(root, args.run_id)
            return 0
        if args.command == "autoresearch":
            if args.autoresearch_action == "status":
                _ensure_private_dir(root, create=False)
                return show_autoresearch_status(root, args.job_id)
            if args.autoresearch_action == "cancel":
                if not JOB_ID_RE.fullmatch(args.job_id):
                    raise ValueError("invalid job_id: expected 32 lowercase hex characters")
                _ensure_private_dir(root, create=True)
                request_cancel(root / "inbox", args.job_id)
                print(f"Cancellation requested for {args.job_id}")
                return 0
            payload = _autoresearch_payload(args)
            meta = _autoresearch_meta(config)
            validate_submission(payload, meta)
            if not args.now:
                _ensure_private_dir(root, create=True)
                record = enqueue_job(root / "inbox", payload, meta)
                print(record["job_id"])
                return 0
        _ensure_private_dir(root, create=True)
        with (root / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another Arondir invocation holds the worker lock.")
                return 0
            write_meta(root, config)
            trace = Trace(root, args.command, config["retention_days"],
                          [config["email"].get("password_env"), config["email"].get("resend_api_key_env")])
            alerts = Alerts(root, config["email"], trace)
            trace.emit("run.started")
            print(f"Arondir run {trace.run_id}", file=sys.stderr)
            try:
                events = QueueEvents(trace, alerts)
                success = supervise(args, config, trace, alerts, events)
                if args.command == "monitor" and not events.unavailable:
                    alerts.finish_scan(events.observed)
                success = success and not events.observed
                alerts.clear("command:" + args.command)
            except Exception as exc:
                detail = trace.clean(str(exc) or type(exc).__name__)
                trace.emit("run.failed", **error_fields(exc))
                alerts.issue("command:" + args.command, "failed", detail)
                print(f"{detail} (run {trace.run_id})", file=sys.stderr)
                success = False
            try:
                prune(root / "project-cache", config["project_cache_limit_mib"] * 1024**2, trace.emit)
            except OSError as exc:
                print(f"Cache cleanup failed: {trace.clean(str(exc))} (run {trace.run_id})", file=sys.stderr)
                trace.emit("preparation_cache_prune_failed", **error_fields(exc))
            try:
                prune_states(root / "autoresearch-state", config["retention_days"])
            except (OSError, ValueError) as exc:
                print(f"Autoresearch state cleanup failed: {trace.clean(str(exc))} (run {trace.run_id})", file=sys.stderr)
                trace.emit("autoresearch_state_prune_failed", **error_fields(exc))
            trace.emit("run.finished", success=success)
            return 0 if success else 1
    except (ValueError, OSError, TypeError) as exc:
        print(f"Arondir could not start: {exc}", file=sys.stderr)
        return 2
    finally:
        os.umask(original_mask)
