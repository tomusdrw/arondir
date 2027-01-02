"""Command-line entry points and run supervision."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import sys
import threading
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from enum import Enum, auto
from pathlib import Path
from types import SimpleNamespace

from .autoresearch_benchmark import prune_benchmarks
from .autoresearch_store import (
    JOB_ID_RE,
    enqueue_job,
    format_delta_pct,
    format_metric_number,
    is_cancelled,
    list_inbox_jobs,
    list_states,
    prune_cancel_markers,
    prune_states,
    read_state,
    request_cancel,
    sanitize_diagnostic_text,
    validate_submission,
    write_meta,
)
from .cache import prune
from .config import MCP_SCOPES, REPO_NAME, load
from .coordination import SOURCE, WORK_TYPES
from .dashboard_runs import source_for_url
from .discovery import PreparationBlocked
from .draft_agent import serve_drafts
from .github import GitHub, GitHubError
from .github_auth import APP_KEY_ENV, app_for
from .inbox import DEFER_BASE_SECONDS, DEFER_MAX_SECONDS, InboxWorker, _repo_allowed
from .job_queue import QueueOrder, queue_lock
from .mcp_auth import AuthStore
from .mcp_server import run_stdio
from .models import endpoint_secret_envs
from .repo_backoff import (
    PERMANENT_KINDS,
    RepoBackoff,
    alert_source,
    classify_repository_error,
    clear_repo_alert,
    context_digest,
    prune_scanner_backoff,
    unavailable_reason,
)
from .run_diagnostics import schedule_failure
from .telemetry import Alerts, Trace


def _workflow(config, emit):
    from .harness import Harness
    from .workflow import Workflow

    return Workflow(config, Harness(config, emit, session=emit.trace.session), emit)


def components(config, emit):
    from .coordination import Store

    return Store(config, emit), _workflow(config, emit)


def _trace(root, command, config):
    return Trace(
        root,
        command,
        config["retention_days"],
        [
            config["email"].get("password_env"),
            config["email"].get("resend_api_key_env"),
            APP_KEY_ENV,
            *endpoint_secret_envs(config),
        ],
    )


def missing_intake(config, store, trace, *, events=None, alerts=None, now=None):
    app = app_for(config, "implementation")
    client = GitHub(config.get("github_timeout", 90), emit=trace.emit, app=app)
    root = Path(config["data_dir"]) if config.get("data_dir") else None
    backoff = RepoBackoff(root, "intake", context_key=context_digest(config["owner"], app))
    active_alerts = alerts or (getattr(events, "alerts", None) if events is not None else None)
    clock = time.time() if now is None else float(now)
    known = {url.lower().rstrip("/") for url in store.known_issue_urls}
    auto_intake = (config.get("issues") or {}).get("auto_intake_repos") or []
    seen = set()
    try:
        stale_repos = backoff.prune(config["allowed_repos"])
        if stale_repos:
            backoff.save()
            for stale in stale_repos:
                clear_repo_alert(active_alerts, "intake", stale)
        for scope in config["allowed_repos"]:
            if auto_intake and _repo_allowed(scope, auto_intake):
                continue
            if deferred := backoff.is_deferred(scope, clock):
                trace.emit(
                    "repo_backoff_skipped",
                    scanner="intake",
                    assignment=scope,
                    kind=deferred["kind"],
                    retry_in_seconds=max(0, int(deferred["next_retry_at"] - clock)),
                )
                continue
            try:
                urls = client.assigned_issue_urls(scope, config["owner"])
            except GitHubError as error:
                kind, target = classify_repository_error(client, scope, error)
                if kind in PERMANENT_KINDS:
                    entry = backoff.record_unavailable(scope, kind, target, now=clock)
                    backoff.save()
                    reason = unavailable_reason(scope, kind, target)
                    fields = {
                        "scanner": "intake",
                        "assignment": scope,
                        "kind": kind,
                        "reason": reason,
                        "backoff_seconds": entry["backoff_seconds"],
                    }
                    if target:
                        fields["renamed_to"] = target
                    if events is not None:
                        events("repo_unavailable", **fields)
                    else:
                        trace.emit("repo_unavailable", **fields)
                        print(trace.clean(f"{scope}: {reason}"), file=sys.stderr)
                        if isinstance(active_alerts, Alerts):
                            active_alerts.issue(alert_source("intake", scope), "blocked", reason, repo=scope)
                else:
                    if events is not None:
                        events("assignment_deferred", assignment=scope, reason=str(error))
                    else:
                        trace.emit("assignment_deferred", assignment=scope, reason=str(error))
                        print(trace.clean(f"{scope}: {error}"), file=sys.stderr)
                continue
            if backoff.record_success(scope):
                backoff.save()
                clear_repo_alert(active_alerts, "intake", scope)
            seen.update(url.lower().rstrip("/") for url in urls)
    finally:
        backoff.save()
    for url in sorted(seen - known):
        if auto_intake:
            match = SOURCE.fullmatch(url)
            if match and _repo_allowed(match[1], auto_intake):
                continue
        trace.emit("intake.missing", issue=url)
        print(f"Assigned issue awaiting external intake: {url}")


def error_fields(exc):
    frames = traceback.extract_tb(exc.__traceback__)[-6:]
    return {"error_type": type(exc).__name__, "error": str(exc) or type(exc).__name__,
            "frames": [f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in frames]}


class QueueEvents:
    faults = {"invalid_spec", "identity_conflict", "assignment_deferred", "coordination_unavailable",
              "assignment_blocked", "repo_unavailable"}

    def __init__(self, trace, alerts):
        self.trace = trace
        self.alerts = alerts
        self.observed = set()
        self.unavailable = False

    def __call__(self, event, **fields):
        self.trace.emit(event, **fields)
        if event in self.faults:
            identity = fields.get("path") or fields.get("assignment") or "remote"
            if event == "repo_unavailable":
                scanner = fields.get("scanner") or "queue"
                source = alert_source(scanner, identity)
            else:
                source = f"queue:{event}:{identity}"
            reason = fields.get("reason", event)
            if source not in self.observed:
                print(self.trace.clean(f"{identity}: {reason}"), file=sys.stderr)
                if event == "repo_unavailable":
                    self.alerts.issue(source, "blocked", reason, repo=identity)
                else:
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


def _format_metric_summary(metric: dict) -> str:
    if not isinstance(metric, dict):
        return ""
    baseline = metric.get("baseline")
    best = metric.get("best")
    if baseline is None or best is None:
        return ""
    unit = metric.get("unit") or ""
    b_str = f"{format_metric_number(baseline)}{unit}"
    best_str = f"{format_metric_number(best)}{unit}"
    delta = format_delta_pct(metric.get("delta_pct"))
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
    setup = int(snapshot.get("setup_count") or 0)
    total = int(snapshot.get("iterations_completed") or (setup + kept + discarded + crashed))
    if setup:
        lines.append(f"Benchmark setup failures: {setup}")
    lines.append(f"Experiments: {total - setup} run ({kept} kept, {discarded} discarded, {crashed} crashed)")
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
    item_url = ""
    for candidate in (url, snapshot.get("pr_url") if snapshot else "", job.meta.get("source_issue_url", "")):
        if validated := source_for_url(repo, candidate)[0]:
            item_url = validated
            break
    summary = _autoresearch_completion_summary(stage, outcome, snapshot, observed)
    alerts.notify_autoresearch_complete(notif_job_id, repo, summary, url=item_url, state_job_id=state_job_id)


def _job_source_url(repo, meta) -> str:
    if not isinstance(repo, str) or not isinstance(meta, dict):
        return ""
    for key in ("implementation_pr", "source_pr_url", "source_issue_url"):
        url = source_for_url(repo, meta.get(key))[0]
        if url:
            return url
    return ""


def _job_scope(job) -> dict:
    repo = job.meta.get("target_repo", "")
    # Keep the task type and source link available in the bounded log tail for long assignments.
    scope_fields = {"job": job.key, "repo": repo, "work_type": job.meta.get("work_type", "implementation")}
    if job.meta.get("work_type") == "autoresearch":
        scope_fields["research_id"] = _autoresearch_job_id(job)[1]
    if pr_url := (job.meta.get("implementation_pr") or job.meta.get("source_pr_url")):
        scope_fields["pr"] = pr_url
    if issue_url := job.meta.get("source_issue_url"):
        scope_fields["issue"] = issue_url
    if mcp_id := getattr(job, "mcp_id", None):
        scope_fields["job_id"] = mcp_id
    return scope_fields


def process_job(job, action, trace, alerts, config=None, *, notify=True):
    repo = job.meta.get("target_repo", "")
    scope_fields = _job_scope(job)

    def report_fault(kind, detail, *, cause=None):
        url = _job_source_url(repo, job.meta)
        alerts.issue(job.key, kind, detail, repo=repo, url=url, cause=cause,
                     research_id=scope_fields.get("research_id", ""))

    mcp_id = getattr(job, "mcp_id", None)
    if mcp_id:
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        if isinstance(mcp, dict) and getattr(trace, "run_id", None):
            run_ids = [rid for rid in (mcp.get("run_ids") or []) if isinstance(rid, str) and rid != trace.run_id]
            run_ids.append(trace.run_id)
            mcp["run_ids"] = run_ids[-50:]
            if save_local := getattr(job, "save_local", None):
                save_local()
    with trace.scope(**scope_fields):
        trace.last_stage = {}
        trace.emit("job.started", stage=job.meta.get("implementation_status"))
        try:
            action(job)
            if finish_work := getattr(job, "finish_work", None):
                finish_work()
        except Exception as exc:
            detail = trace.clean(str(exc) or type(exc).__name__)
            failed_fields = {"stage": job.meta.get("implementation_status")}
            if pr_url := (job.meta.get("implementation_pr") or job.meta.get("source_pr_url")):
                failed_fields["pr"] = pr_url
            trace.emit("job.failed", **error_fields(exc), **failed_fields)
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
                report_fault("blocked", detail)
            else:
                report_fault("failed", summary, cause=getattr(exc, "alert_cause", detail))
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
            report_fault("blocked", reason or "Assignment requires attention")
        elif stage == "failed":
            report_fault("failed", reason or "Assignment failed")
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


def _job_status(job, config):
    repo = job.meta.get("target_repo")
    work_type = job.meta.get("work_type", "implementation")
    allowed_repo = repo if _repo_allowed(repo, config["allowed_repos"]) and REPO_NAME.fullmatch(repo) else None
    url = _job_source_url(allowed_repo, job.meta) if allowed_repo else ""
    status = {
        "work_type": work_type if work_type in WORK_TYPES else None,
        "repo": allowed_repo,
    }
    if url:
        status["url"] = url
    return status


class _Dispatch(Enum):
    START = auto()
    RESELECT = auto()
    SKIP = auto()


def _report_running(inbox, config, command, active, *, starting=None):
    """Reserve a slot atomically with respect to Queue edits."""
    running = []
    for job, trace in active:
        entry = dict(_job_status(job, config), run_id=trace.run_id)
        if getattr(job, "mcp_id", None):
            entry["ref"] = f"mcp:{job.mcp_id}"
        elif getattr(job, "source", None) == "inbox":
            entry["ref"] = f"research:{job.meta['job_id']}"
        running.append(entry)
    with queue_lock(inbox.inbox_dir):
        if getattr(starting, "mcp_id", None):
            current = QueueOrder.read(inbox.inbox_dir)
            ref = f"mcp:{starting.mcp_id}"
            if command == "run" and current.revision != starting.store.queue.revision:
                return _Dispatch.RESELECT
            if command == "monitor" and ref in current.positions and starting.store._mcp_actionable(starting):
                return _Dispatch.SKIP
            if ref in current.paused or inbox.has_pending_control(starting.mcp_id)["cancel"]:
                return _Dispatch.SKIP
        # Older dashboards link to one live run. Keep that link on the oldest active job.
        first = running[0]
        inbox.set_worker_busy(True, command=command, run_id=first["run_id"], work_type=first["work_type"],
                              repo=first["repo"], url=first.get("url"), running=running)
    return _Dispatch.START


def _finish_run(trace, config, success):
    trace.emit("run.finished", success=success)
    if not success:
        try:
            schedule_failure(config, trace.run_id)
        except (OSError, ValueError) as error:
            # Diagnosis is optional and cannot change the run result or leak evidence.
            print(f"Could not queue run diagnosis ({type(error).__name__})", file=sys.stderr)


def _execute_job(job, config, trace):
    """Keep the workflow, session log and alert context private to one assignment."""
    alerts = Alerts(Path(config["data_dir"]), config["email"], trace)
    success = False
    with trace.scope(**_job_scope(job)):
        trace.emit("run.started")
        try:
            worker = _workflow(config, QueueEvents(trace, alerts))
            action = worker.run if trace.command == "run" else worker.monitor
            success = process_job(job, action, trace, alerts, config, notify=trace.command == "run")
        except Exception as exc:
            trace.emit("run.failed", **error_fields(exc))
            repo = job.meta.get("target_repo", "")
            url = _job_source_url(repo, job.meta)
            alerts.issue(job.key, "failed", f"{type(exc).__name__}. See the private run log for details.",
                         repo=repo, url=url)
        finally:
            _finish_run(trace, config, success)
    return success


def _job_targets(job):
    # Separate review requests and maintenance assignments can refer to the same PR.
    targets = {job.key}
    for field in ("source_pr_url", "implementation_pr", "source_issue_url"):
        if url := job.meta.get(field):
            targets.add(url.lower().rstrip("/"))
    if job.meta.get("work_type") == "autoresearch":
        targets.add(_autoresearch_job_id(job)[1])
    return targets


def _advance_cursor(cursor, job):
    tmp = cursor.with_suffix(".tmp")
    tmp.write_text(job.key)
    tmp.replace(cursor)


def _parallel_jobs(args, config, trace, store, worker, *, monitoring=None, cursor=None):
    """Only the supervisor selects jobs and consumes inbox commands under worker.lock."""
    root = Path(config["data_dir"])
    limit = config["workers"]
    active = {}
    seen = set()
    finished = set()
    position = 0
    success = True
    inbox_only = args.inbox_only
    deferred_git = False
    git_revision = QueueOrder.read(store.inbox_dir, git=True).revision if store.url else ""
    next_git, git_interval = args.git_poll

    def available(job):
        nonlocal deferred_git
        if job.key in seen:
            return False
        targets = _job_targets(job)
        if all(targets.isdisjoint(_job_targets(other)) for other, _ in active.values()):
            return True
        if getattr(job, "path", None):
            deferred_git = True
        return False

    def wait_for_work():
        nonlocal git_revision, inbox_only
        # A free slot should notice new local submissions without repeating GitHub
        # eligibility checks for every blocked job on each inbox tick.
        while monitoring is None and len(active) < limit and not args.stopping():
            done, _ = wait(active, timeout=args.inbox_interval, return_when=FIRST_COMPLETED)
            if store.url:
                revision = QueueOrder.read(store.inbox_dir, git=True).revision
                if git_revision != revision or time.monotonic() >= next_git:
                    git_revision = revision
                    inbox_only = False
                    return done
            if done or store.inbox.due_pending_files(busy_ids=store.in_flight) or (
                _autoresearch_inbox_signature(root) != ar_before
                or QueueOrder.read(store.inbox_dir).revision != store.queue.revision
            ):
                return done
        return wait(active, return_when=FIRST_COMPLETED).done

    with ThreadPoolExecutor(max_workers=limit, thread_name_prefix="arondir") as pool:
        while True:
            while len(active) < limit and not args.stopping():
                if monitoring is None:
                    # Long-running inbox jobs must leave spare slots available
                    # to the Git queue when a scheduled scan comes due.
                    if store.url and time.monotonic() >= next_git:
                        inbox_only = False
                        next_git = time.monotonic() + git_interval
                    ar_before = _autoresearch_inbox_signature(root)
                    job = store.next_job(eligible=lambda j: available(j) and worker.eligible(j),
                                         inbox_only=inbox_only)
                else:
                    job = next((j for j in monitoring if available(j)), None)
                if job is None:
                    # A full Git scan found no more work. While jobs run, only poll local arrivals.
                    inbox_only = True
                    break
                child = _trace(root, args.command, config)
                decision = _report_running(args.inbox, config, args.command, [*active.values(), (job, child)],
                                           starting=job)
                if decision is not _Dispatch.START:
                    child.path.unlink(missing_ok=True)
                    if decision is _Dispatch.SKIP:
                        seen.add(job.key)
                    continue
                seen.add(job.key)
                store.in_flight.add(job.key)
                if mcp_id := getattr(job, "mcp_id", None):
                    store.in_flight.add(mcp_id)
                trace.emit("job.dispatched", assignment=job.key, job_run_id=child.run_id)
                active[pool.submit(_execute_job, job, config, child)] = job, child
            if not active:
                break
            done = wait_for_work()
            if done and deferred_git:
                # The last scan skipped a PR or issue owned by a busy slot.
                # Reconsider it as soon as the reservation is released.
                inbox_only = deferred_git = False
            for future in done:
                job, _ = active.pop(future)
                store.in_flight.discard(job.key)
                if mcp_id := getattr(job, "mcp_id", None):
                    store.in_flight.discard(mcp_id)
                if not future.result():
                    success = False
                finished.add(job.key)
            if monitoring is not None:
                # Only advance past a contiguous prefix, even if a later job finished first.
                while position < len(monitoring) and monitoring[position].key in finished:
                    _advance_cursor(cursor, monitoring[position])
                    position += 1
            if done and active:
                _report_running(args.inbox, config, args.command, active.values())
            elif done:
                args.inbox.set_worker_busy(True, command=args.command, run_id=trace.run_id)
    return success if seen else None


def supervise(args, config, trace, alerts, events):
    def process(job, action, *, notify=True):
        inbox = getattr(args, "status_inbox", None) or getattr(args, "inbox", None)
        if inbox is not None:
            decision = _report_running(inbox, config, args.command, [(job, trace)], starting=job)
            if decision is _Dispatch.RESELECT:
                return None
            if decision is _Dispatch.SKIP:
                return True
        try:
            return process_job(job, action, trace, alerts, config=config, notify=notify)
        finally:
            if inbox is not None:
                # The pass may still be scanning other PRs after this job finishes.
                inbox.set_worker_busy(True, command=args.command, run_id=trace.run_id)

    if args.command == "propose-config":
        from .review_config import propose_reviews

        client = GitHub(config.get("github_timeout", 90), emit=events, app=app_for(config, "propose_config"))
        print(propose_reviews(config, client, args.file))
        return True
    store, worker = components(config, events)
    parallel = getattr(args, "inbox", None) is not None and config.get("workers", 1) > 1
    if args.command in {"reviews", "review-events"}:
        from .review_watch import poll_reviews

        return poll_reviews(
            config, worker, lambda job: process(job, worker.monitor, notify=False),
            run_id=trace.run_id,
            wake_only=args.command == "review-events",
            force_scan=args.command == "reviews" and not getattr(args, "scheduled_review", False),
        )
    if args.command == "autoresearch":
        record = enqueue_job(Path(config["data_dir"]) / "inbox", _autoresearch_payload(args), _autoresearch_meta(config))
        print(record["job_id"])
        job = store.claim_inbox_job(record["job_id"], eligible=worker.eligible)
        if job is not None:
            return process(job, worker.run)
        print("Autoresearch job is not eligible to run.")
        return False
    if args.command == "run":
        inbox_only = bool(getattr(args, "inbox_only", False))
        if (
            not args.file
            and not inbox_only
            and config.get("specs_url")
            and (config.get("issues") or {}).get("auto_intake_repos")
        ):
            with worker.github_task("implementation"):
                store.sync_issue_intake(worker.github)
        elif not args.file and not inbox_only and config.get("data_dir"):
            prune_scanner_backoff(
                Path(config["data_dir"]),
                "issue_intake",
                [],
                alerts,
                context_key=context_digest(config["owner"], app_for(config, "implementation")),
            )
        if parallel:
            result = _parallel_jobs(args, config, trace, store, worker)
            if result is not None:
                return result
        else:
            options = {"inbox_only": True} if inbox_only else {}
            while (job := store.next_job(args.file, eligible=worker.eligible, **options)) is not None:
                result = process(job, worker.run)
                if result is not None:
                    return result
        if not args.file and not inbox_only and config["specs_url"]:
            missing_intake(config, store, trace, events=events, alerts=alerts)
        trace.emit("queue.idle")
        print("No actionable assignment.")
        return True
    mcp_only = bool(getattr(args, "mcp_only", False))
    if mcp_only:
        jobs = list(store.monitor_jobs(mcp_only=True))
        cursor = Path(config["data_dir"]) / "monitor-cursor-mcp"
        last = cursor.read_text() if cursor.exists() else ""
        urgent_fn = getattr(store, "_mcp_has_urgent_update", lambda _job: False)
        urgent = [j for j in jobs if urgent_fn(j)]
        regular = sorted((j for j in jobs if not urgent_fn(j)), key=lambda j: j.key)
        ordered = urgent + [j for j in regular if j.key > last] + [j for j in regular if j.key <= last]
    else:
        jobs = list(store.monitor_jobs())
        if config.get("pr_maintenance", {}).get("auto_merge_assigned_prs") and not events.unavailable:
            from .assigned_prs import assigned_jobs

            jobs.extend(assigned_jobs(worker, store.managed_prs))
        elif not events.unavailable:
            prune_scanner_backoff(Path(config["data_dir"]), "assigned_prs", [], alerts)
        jobs.sort(key=lambda j: j.key)
        cursor = Path(config["data_dir"]) / "monitor-cursor"
        last = cursor.read_text() if cursor.exists() else ""
        ordered = [j for j in jobs if j.key > last] + [j for j in jobs if j.key <= last]
    selected = ordered[:config["scan_limit"]]
    trace.emit("monitor.selected", eligible=len(jobs), selected=len(selected))
    if parallel and selected:
        return _parallel_jobs(args, config, trace, store, worker, monitoring=selected, cursor=cursor) is not False
    success = True
    for job in selected:
        if not process(job, worker.monitor, notify=False):
            success = False
        _advance_cursor(cursor, job)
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
            setup = snap.get("setup_count", 0)
            print(f"iterations: {iter_str} (setup_failed={setup}, kept={kept}, discarded={discarded}, crashed={crashed})")
            if snap.get("benchmark_reused"):
                print("benchmark_reused: true")
            if metric_line := _format_metric_summary(snap.get("metric") or {}):
                print(metric_line)
            if snap.get("verification_summary"):
                print(f"verification: {snap['verification_summary']}")
            if snap.get("status") in {"failed", "blocked"} and snap.get("diagnostic_tail"):
                print(f"diagnostic: {sanitize_diagnostic_text(snap['diagnostic_tail'])}")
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
        cancel_tag = (
            "[cancelling]"
            if status in {"queued", "researching", "verifying"} and is_cancelled(inbox_dir, jid)
            else ""
        )
        repo = snap.get("repo", "")
        iters = snap.get("iterations_completed", 0)
        max_iters = snap.get("max_iterations")
        iter_str = f"iter={iters}/{max_iters}" if max_iters is not None else f"iter={iters}"
        parts = [jid, f"{status} {cancel_tag}".strip(), repo, iter_str, f"kept={snap.get('kept_count', 0)}"]
        if snap.get("setup_count"):
            parts.append(f"setup_failed={snap['setup_count']}")
        if metric_str := _format_metric_summary(snap.get("metric") or {}):
            parts.append(metric_str)
        if snap.get("pr_url"):
            parts.append(snap["pr_url"])
        print(" ".join(p for p in parts if p))
    return 0


_TERMINAL_MCP_STATUSES = {"completed", "failed", "merged", "reviewed", "cancelled", "canceled", "withdrawn", "rejected"}


def _supported_job_types(config: dict) -> list[str]:
    types = set(WORK_TYPES)
    if config.get("autoresearch", {}).get("enabled") is False:
        types.discard("autoresearch")
    return sorted(types)


_INBOX_JOB_FILE_RE = re.compile(r"^job-[0-9a-f]{32}\.json\Z")


def _autoresearch_inbox_signature(root: Path) -> frozenset[tuple[str, int, int]]:
    inbox_dir = root / "inbox"
    if inbox_dir.is_symlink() or not inbox_dir.is_dir():
        return frozenset()
    paused = QueueOrder.read(inbox_dir).paused
    entries: set[tuple[str, int, int]] = set()
    try:
        with os.scandir(inbox_dir) as it:
            for entry in it:
                if not _INBOX_JOB_FILE_RE.fullmatch(entry.name):
                    continue
                job_id = entry.name[4:-5]
                if f"research:{job_id}" in paused and not is_cancelled(inbox_dir, job_id):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if entry.is_file(follow_symlinks=False):
                    entries.add((entry.name, st.st_mtime_ns, st.st_size))
    except OSError:
        return frozenset()
    return frozenset(entries)


def _parse_csv(raw, *, field):
    if not isinstance(raw, str):
        raise ValueError(f"{field} must be a comma-separated string")
    items = []
    for part in re.split(r"[\s,]+", raw.strip()):
        if part and part not in items:
            items.append(part)
    if not items:
        raise ValueError(f"{field} must not be empty")
    return items


_RUNNABLE_MCP_STAGES = frozenset({"queued", "planning", "implementing", "reviewing", "researching"})


def _has_active_mcp_jobs(inbox: InboxWorker) -> bool:
    if not inbox.jobs_dir.is_dir():
        return False
    for path in inbox.jobs_dir.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix != ".json" or path.name.startswith("."):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("status") not in _TERMINAL_MCP_STATUSES:
            return True
    return False


def _runnable_mcp_snapshot(inbox: InboxWorker) -> frozenset[tuple[str, str, str, str]]:
    if not inbox.jobs_dir.is_dir():
        return frozenset()
    paused = QueueOrder.read(inbox.inbox_dir).paused
    items: set[tuple[str, str, str, str]] = set()
    for path in inbox.jobs_dir.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix != ".json" or path.name.startswith("."):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        status = str(data.get("status") or "")
        stage = str(data.get("stage") or "")
        if (
            status not in _TERMINAL_MCP_STATUSES
            and status != "needs_clarification"
            and status != "blocked"
            and stage in _RUNNABLE_MCP_STAGES
            and f"mcp:{path.stem}" not in paused
            and not data.get("blocker")
        ):
            items.add((str(data.get("job_id") or path.stem), status, stage, str(data.get("updated_at") or "")))
    return frozenset(items)


class _WorkerBusy(Exception):
    """A competing invocation took the worker lock before the scheduled pass."""


def _run_pass(command, config, root, *, file=None, inbox_only=False, mcp_only=False, inbox=None, pass_args=None,
              inbox_interval=2.0, stopping=lambda: False, git_poll=(math.inf, math.inf)):
    with (root / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if inbox is not None:
                raise _WorkerBusy from None
            print("Another Arondir invocation holds the worker lock.")
            return 1 if command == "propose-config" else 0
        write_meta(root, config)
        status_inbox = inbox
        if status_inbox is None and (root / "public-state" / "capabilities.json").is_file():
            # One-shot commands can share the service's state while it is idle.
            # Publish their slot without turning them into a parallel serve pass.
            status_inbox = InboxWorker(root)
        try:
            trace = _trace(root, command, config)
            if status_inbox is not None:
                status_inbox.set_worker_busy(True, command=command, run_id=trace.run_id)
            alerts = Alerts(root, config["email"], trace)
            trace.emit("run.started")
            scheduled_review = inbox is not None and command in {"reviews", "review-events"}
            if not scheduled_review:
                print(f"Arondir run {trace.run_id}", file=sys.stderr)
            try:
                events = QueueEvents(trace, alerts)
                run_args = pass_args if pass_args is not None else SimpleNamespace(
                    command=command,
                    inbox=inbox,
                    scheduled_review=scheduled_review,
                    file=file,
                    inbox_only=inbox_only,
                    mcp_only=mcp_only,
                    inbox_interval=inbox_interval,
                    git_poll=git_poll,
                    stopping=stopping,
                )
                run_args.status_inbox = status_inbox
                success = supervise(run_args, config, trace, alerts, events)
                if command == "monitor" and not mcp_only and not events.unavailable:
                    alerts.finish_scan(events.observed)
                success = success and not events.observed
                if not inbox_only and not mcp_only:
                    alerts.clear("command:" + command)
            except Exception as exc:
                detail = trace.clean(str(exc) or type(exc).__name__)
                trace.emit("run.failed", **error_fields(exc))
                alerts.issue("command:" + command, "failed", detail)
                print(f"{detail} (run {trace.run_id})", file=sys.stderr)
                success = False
            if scheduled_review:
                # Keep the activity feed useful with frequent polling. Full passes handle cache pruning.
                if success and not trace.last_stage and not trace.executed_job:
                    trace.path.unlink(missing_ok=True)
                else:
                    _finish_run(trace, config, success)
                return 0 if success else 1
            try:
                prune(root / "project-cache", config["project_cache_limit_mib"] * 1024**2, trace.emit)
            except OSError as exc:
                print(f"Cache cleanup failed: {trace.clean(str(exc))} (run {trace.run_id})", file=sys.stderr)
                trace.emit("preparation_cache_prune_failed", **error_fields(exc))
            try:
                prune_states(root / "autoresearch-state", config["retention_days"])
                prune_cancel_markers(root / "inbox", root / "autoresearch-state", config["retention_days"])
                prune_benchmarks(root, config["retention_days"])
            except (OSError, ValueError) as exc:
                print(f"Autoresearch state cleanup failed: {trace.clean(str(exc))} (run {trace.run_id})", file=sys.stderr)
                trace.emit("autoresearch_state_prune_failed", **error_fields(exc))
            _finish_run(trace, config, success)
            return 0 if success else 1
        finally:
            if status_inbox is not None:
                try:
                    status_inbox.set_worker_busy(False)
                except OSError as exc:
                    print(f"Failed to clear worker busy state: {exc}", file=sys.stderr)


def serve(config, root, *, poll_seconds=600, inbox_interval=2.0, stop_event=None, editor=None):
    """Run the worker supervision loop with fast inbox wakeups, MCP monitoring, and full polling."""
    if type(poll_seconds) is not int or poll_seconds < 1:
        raise ValueError("poll_seconds must be a positive integer")
    if (
        isinstance(inbox_interval, bool)
        or not isinstance(inbox_interval, (int, float))
        or not math.isfinite(inbox_interval)
        or inbox_interval <= 0
    ):
        raise ValueError("inbox_interval must be a positive number")

    inbox = InboxWorker(root)
    inbox.ensure_dirs()

    stop = stop_event or threading.Event()

    def run_pass(command, **options):
        if config.get("workers", 1) > 1:
            options.update(inbox_interval=inbox_interval,
                           stopping=lambda: stop.is_set() or (editor is not None and editor.pending))
            if command == "run" and config.get("specs_url"):
                options["git_poll"] = (next_full, poll_seconds)
        return _run_pass(command, config, root, inbox=inbox, **options)

    previous_handlers = {}
    if threading.current_thread() is threading.main_thread():
        def _handle_signal(_signum, _frame):
            stop.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)

    initialize = True
    queue_revision = ""
    git_revision = ""
    ar_backoff = DEFER_BASE_SECONDS
    next_ar_attempt = 0.0
    last_unclaimed_ar_sig: frozenset[tuple[str, int, int]] = frozenset()
    draft_stop = threading.Event()
    draft_thread = None
    try:
        while not stop.is_set():
            now = time.monotonic()
            force_backoff = False
            try:
                pending = editor.pending if editor is not None else None
                if initialize or pending:
                    # Only publish the active revision after all initialization steps succeed.
                    # The supervisor is the sole consumer of the queued configuration.
                    candidate = pending[0] if pending else config
                    write_meta(root, candidate)
                    inbox.write_capabilities(candidate, _supported_job_types(candidate), worker_busy=False)
                    mcp_interval = candidate.get("mcp", {}).get("monitor_interval_seconds", 60)
                    next_full = now
                    next_mcp = now + mcp_interval
                    reviews = candidate.get("reviews", {})
                    next_review = now if reviews.get("enabled") else math.inf
                    if not reviews.get("enabled") and (root / "public-state/reviews.json").exists():
                        if _run_pass("reviews", candidate, root, inbox=inbox):
                            raise RuntimeError("Could not publish the disabled review policy")
                    if pending:
                        config = editor.activate()
                    if draft_thread is None and config.get("mcp", {}).get("enabled"):
                        # Take a fresh snapshot of the active configuration at each turn.
                        draft_thread = threading.Thread(target=serve_drafts, args=(lambda: config, draft_stop), daemon=True)
                        draft_thread.start()
                    previous_review_messages = set()
                    initialize = False
                if reviews.get("enabled"):
                    if now >= next_review:
                        _run_pass("reviews", config, root, inbox=inbox)
                        next_review = time.monotonic() + reviews["poll_seconds"]
                        # A full scan can hit its limit without consuming any queued wakeups.
                        previous_review_messages = set()
                    else:
                        messages = {(p, p.lstat().st_mtime_ns) for name in ("reviews", "review-events")
                                    for p in (root / "inbox" / name).glob("*.json")}
                        if messages and messages != previous_review_messages:
                            _run_pass("review-events", config, root, inbox=inbox)
                        # Drain additional batches only on progress or new deliveries.
                        previous_review_messages = messages
                    if stop.is_set():
                        break
                did_inbox = False
                # Only acknowledge edits after acquiring worker.lock and running
                # the corresponding pass. A resume may have no pending file.
                git_request = QueueOrder.read(inbox.inbox_dir, git=True).revision if config.get("specs_url") else ""
                if git_request != git_revision:
                    next_full = now
                queue_request = QueueOrder.read(inbox.inbox_dir).revision
                pending_mcp = bool(inbox.due_pending_files()) or queue_request != queue_revision
                ar_sig = _autoresearch_inbox_signature(root)
                if not ar_sig:
                    ar_backoff = DEFER_BASE_SECONDS
                    next_ar_attempt = 0.0
                    last_unclaimed_ar_sig = frozenset()
                elif ar_sig != last_unclaimed_ar_sig:
                    ar_backoff = DEFER_BASE_SECONDS
                    next_ar_attempt = 0.0
                ar_due = bool(ar_sig) and now >= next_ar_attempt
                combined = config.get("workers", 1) > 1 and config.get("specs_url") and now >= next_full
                if (pending_mcp or ar_due) and not combined:
                    did_inbox = True
                    run_pass("run", inbox_only=True)
                    queue_revision = queue_request
                    if not stop.is_set():
                        run_pass("monitor", mcp_only=True)
                    ar_sig_after = _autoresearch_inbox_signature(root)
                    ar_stalled = bool(ar_sig_after) and ar_sig_after == ar_sig
                    if ar_stalled:
                        last_unclaimed_ar_sig = ar_sig_after
                        next_ar_attempt = time.monotonic() + ar_backoff
                        ar_backoff = min(DEFER_MAX_SECONDS, ar_backoff * 2)
                    else:
                        ar_backoff = DEFER_BASE_SECONDS
                        next_ar_attempt = 0.0
                        last_unclaimed_ar_sig = frozenset()
                    if inbox.due_pending_files() or ar_stalled:
                        # Lock contention, pre-ingestion failure, or unclaimable autoresearch job: avoid hot loop.
                        force_backoff = True
                    else:
                        # Drain any additional batch-submitted runnable MCP jobs while making progress.
                        while not stop.is_set() and not (editor is not None and editor.pending):
                            before = _runnable_mcp_snapshot(inbox)
                            if not before:
                                break
                            run_pass("run", inbox_only=True)
                            if not stop.is_set():
                                run_pass("monitor", mcp_only=True)
                            if _runnable_mcp_snapshot(inbox) == before:
                                force_backoff = True
                                break
                    next_mcp = time.monotonic() + mcp_interval

                # Evaluate full-pass schedule independently so due/deferred pending files cannot starve it.
                if not force_backoff and not stop.is_set() and time.monotonic() >= next_full:
                    run_pass("run")
                    queue_revision, git_revision = queue_request, git_request
                    if not stop.is_set():
                        run_pass("monitor")
                    now_after = time.monotonic()
                    next_full = now_after + poll_seconds
                    next_mcp = now_after + mcp_interval
                elif not did_inbox and not stop.is_set() and now >= next_mcp:
                    if _has_active_mcp_jobs(inbox):
                        run_pass("monitor", mcp_only=True)
                    next_mcp = time.monotonic() + mcp_interval
            except _WorkerBusy:
                force_backoff = True
            except Exception as exc:
                print(f"Serve loop iteration failed ({type(exc).__name__}): {exc}", file=sys.stderr)
                force_backoff = True

            if stop.is_set():
                break
            now_sleep = time.monotonic()
            if force_backoff:
                delay = inbox_interval
            else:
                wake_at = min(now_sleep + inbox_interval, next_full, next_mcp, next_review)
                delay = max(0.0, wake_at - now_sleep)
            stop.wait(timeout=delay)
    finally:
        draft_stop.set()
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
    return 0


def _validate_scopes_and_repos(raw_scopes: str, raw_repos: str | None, config: dict) -> tuple[list[str], list[str] | None]:
    requested_scopes = _parse_csv(raw_scopes, field="scopes")
    unknown = [s for s in requested_scopes if s not in MCP_SCOPES]
    if unknown:
        raise ValueError(f"unsupported scope(s): {', '.join(unknown)}")
    mcp_cfg = config.get("mcp", {})
    max_scopes = list(mcp_cfg.get("max_scopes", MCP_SCOPES))
    disallowed = [s for s in requested_scopes if s not in max_scopes]
    if disallowed:
        raise ValueError(f"scope(s) disallowed by mcp.max_scopes: {', '.join(disallowed)}")
    allow_auto_merge = bool(mcp_cfg.get("allow_auto_merge", False))
    if "jobs:merge" in requested_scopes and not allow_auto_merge:
        raise ValueError("scope 'jobs:merge' requires mcp.allow_auto_merge = true")
    repos = None
    if raw_repos is not None:
        repos = _parse_csv(raw_repos, field="repos")
        for repo in repos:
            if not REPO_NAME.fullmatch(repo) or repo.split("/")[1] in {".", ".."}:
                raise ValueError(f"invalid repository pattern: {repo}")
    return requested_scopes, repos


def _run_mcp_token(args, config, root):
    store = AuthStore(root / "mcp-auth")
    if args.token_command == "create":
        requested_scopes, repos = _validate_scopes_and_repos(args.scopes, args.repos, config)
        mcp_cfg = config.get("mcp", {})
        max_scopes = list(mcp_cfg.get("max_scopes", MCP_SCOPES))
        allow_auto_merge = bool(mcp_cfg.get("allow_auto_merge", False))
        created = store.create_static_token(
            args.label,
            requested_scopes,
            repos,
            max_scopes=max_scopes,
            allow_auto_merge=allow_auto_merge,
        )
        repos_str = ",".join(created["repos"]) if created["repos"] is not None else "*"
        print(f"token: {created['token']}")
        print(f"session_id: {created['session_id']}")
        print(f"label: {created['label']}")
        print(f"scopes: {','.join(created['scopes'])}")
        print(f"repos: {repos_str}")
        return 0
    if args.token_command == "list":
        sessions = store.list_sessions()
        if not sessions:
            print("No MCP sessions.")
            return 0
        for sess in sessions:
            status = "active" if sess["active"] else "revoked"
            scopes = ",".join(sess.get("scopes") or [])
            repos = ",".join(sess["repos"]) if sess.get("repos") is not None else "*"
            print(
                f"{sess['session_id']} {status} {sess.get('kind', '')} "
                f"label={sess.get('label')!r} scopes={scopes} repos={repos}"
            )
        return 0
    if args.token_command == "revoke":
        if store.revoke_session(args.session_id):
            print(f"Revoked {args.session_id}")
            return 0
        print(f"Unknown session: {args.session_id}", file=sys.stderr)
        return 1
    raise ValueError(f"unsupported mcp-token command: {args.token_command}")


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
    cmds.add_parser("reviews", help="scan GitHub for review requests and revisit watched PRs once")
    proposal = cmds.add_parser("propose-config", help="open a PR proposing a shared review policy")
    proposal.add_argument("file", type=Path)
    serve_cmd = cmds.add_parser("serve", help="supervise inbox, active MCP jobs, and full polling loop")
    serve_cmd.add_argument("--poll-seconds", type=int, default=None)
    serve_cmd.add_argument("--inbox-interval", type=float, default=2.0)
    mcp_cmd = cmds.add_parser("mcp", help="run the Arondir MCP server over stdio")
    mcp_cmd.add_argument("--scopes", default="jobs:read,jobs:submit,jobs:steer")
    mcp_cmd.add_argument("--repos", default=None)
    mcp_token_cmd = cmds.add_parser("mcp-token", help="manage static scoped MCP tokens")
    mcp_token_sub = mcp_token_cmd.add_subparsers(dest="token_command", required=True)
    token_create = mcp_token_sub.add_parser("create", help="create a static scoped MCP token")
    token_create.add_argument("--label", required=True)
    token_create.add_argument("--scopes", required=True)
    token_create.add_argument("--repos", default=None)
    mcp_token_sub.add_parser("list", help="list active and revoked MCP sessions")
    token_revoke = mcp_token_sub.add_parser("revoke", help="revoke an MCP session or token")
    token_revoke.add_argument("session_id")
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
        editor = None
        if os.environ.get("ARONDIR_CONFIG_SYNC") == "1" and args.command != "logs":
            from .config_editor import ConfigEditor

            _ensure_private_dir(root, create=True)
            editor = ConfigEditor(args.config, config)
            config = editor.start(persist=args.command == "serve")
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
            return _run_pass("autoresearch", config, root, pass_args=args)
        _ensure_private_dir(root, create=True)
        if args.command == "mcp":
            scopes, repos = _validate_scopes_and_repos(args.scopes, args.repos, config)
            run_stdio(config, scopes=scopes, repos=repos)
            return 0
        if args.command == "mcp-token":
            return _run_mcp_token(args, config, root)
        if args.command == "serve":
            raw_poll = args.poll_seconds
            if raw_poll is None:
                env_poll = os.environ.get("ARONDIR_POLL_SECONDS", "600")
                try:
                    raw_poll = int(env_poll)
                except ValueError as exc:
                    raise ValueError("ARONDIR_POLL_SECONDS must be a positive integer") from exc
            if editor:
                from .config_socket import serve_editor

                with serve_editor(root, editor):
                    return serve(config, root, poll_seconds=raw_poll, inbox_interval=args.inbox_interval, editor=editor)
            return serve(config, root, poll_seconds=raw_poll, inbox_interval=args.inbox_interval)
        return _run_pass(args.command, config, root, file=getattr(args, "file", None))
    except (ValueError, OSError, TypeError) as exc:
        print(f"Arondir could not start: {exc}", file=sys.stderr)
        return 2
    finally:
        os.umask(original_mask)
