"""Command-line entry points and run supervision."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path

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


def process_job(job, action, trace, alerts):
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
            if environment_request:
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
        else:
            alerts.clear(job.key)
        print(trace.clean(" ".join(str(s) for s in (repo, job.key, outcome) if s)))
        for name in ("branch", "head", "pr", "review", "verified_checks", "blocker", "next"):
            value = report[name]
            if value:
                rendered = ", ".join(value) if isinstance(value, list) else value
                print(trace.clean(f"  {name}: {rendered}"))
        return stage != "blocked"


def supervise(args, config, trace, alerts, events):
    store, worker = components(config, events)
    if args.command == "run":
        job = store.next_job(args.file, eligible=worker.eligible)
        if job is not None:
            return process_job(job, worker.run, trace, alerts)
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
        if not process_job(job, worker.monitor, trace, alerts):
            success = False
        tmp = cursor.with_suffix(".tmp")
        tmp.write_text(job.key)
        tmp.replace(cursor)
    if not jobs:
        print("No assignments awaiting PR follow-up.")
    return success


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


def main(argv=None):
    parser = argparse.ArgumentParser(prog="arondir", description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(os.environ.get(
        "ARONDIR_CONFIG", "~/.config/arondir/config.toml")), help="operator TOML file")
    cmds = parser.add_subparsers(dest="command", required=True)
    run = cmds.add_parser("run", help="claim one assignment or resume a manual spec")
    run.add_argument("file", type=Path, nargs="?")
    cmds.add_parser("monitor", help="maintain assigned pull requests")
    logs = cmds.add_parser("logs", help="list recent runs or print one JSONL trace")
    logs.add_argument("run_id", nargs="?")
    args = parser.parse_args(argv)
    original_mask = os.umask(0o077)
    try:
        config = load(args.config)
        root = Path(config["data_dir"])
        if args.command == "logs":
            show_logs(root, args.run_id)
            return 0
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.stat().st_mode & 0o077:
            raise ValueError("data_dir must be private (chmod 700)")
        with (root / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another Arondir invocation holds the worker lock.")
                return 0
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
            trace.emit("run.finished", success=success)
            return 0 if success else 1
    except (ValueError, OSError, TypeError) as exc:
        print(f"Arondir could not start: {exc}", file=sys.stderr)
        return 2
    finally:
        os.umask(original_mask)
