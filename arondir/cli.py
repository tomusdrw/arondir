"""Command-line entry points and run supervision."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

from .cache import prune
from .config import MCP_SCOPES, REPO_NAME, load
from .coordination import WORK_TYPES
from .discovery import PreparationBlocked
from .inbox import InboxWorker
from .mcp_auth import AuthStore
from .mcp_server import run_stdio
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
    scope_fields = {"job": job.key, "repo": repo}
    mcp_id = getattr(job, "mcp_id", None)
    if mcp_id:
        scope_fields["job_id"] = mcp_id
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
        inbox_only = bool(getattr(args, "inbox_only", False))
        if inbox_only:
            job = store.next_job(args.file, eligible=worker.eligible, inbox_only=True)
        else:
            job = store.next_job(args.file, eligible=worker.eligible)
        if job is not None:
            return process_job(job, worker.run, trace, alerts)
        if not args.file and not inbox_only and config["specs_url"]:
            missing_intake(config, store, trace)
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


_TERMINAL_MCP_STATUSES = {"completed", "merged", "reviewed", "cancelled", "canceled", "withdrawn", "rejected"}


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


_RUNNABLE_MCP_STAGES = frozenset({"queued", "planning", "implementing", "reviewing"})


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
            and not data.get("blocker")
        ):
            items.add((str(data.get("job_id") or path.stem), status, stage, str(data.get("updated_at") or "")))
    return frozenset(items)


def _run_pass(command, config, root, *, file=None, inbox_only=False, mcp_only=False, inbox=None):
    with (root / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another Arondir invocation holds the worker lock.")
            return 0
        if inbox is not None:
            inbox.set_worker_busy(True)
        try:
            trace = Trace(root, command, config["retention_days"],
                          [config["email"].get("password_env"), config["email"].get("resend_api_key_env")])
            alerts = Alerts(root, config["email"], trace)
            trace.emit("run.started")
            print(f"Arondir run {trace.run_id}", file=sys.stderr)
            try:
                events = QueueEvents(trace, alerts)
                pass_args = SimpleNamespace(
                    command=command,
                    file=file,
                    inbox_only=inbox_only,
                    mcp_only=mcp_only,
                )
                success = supervise(pass_args, config, trace, alerts, events)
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
            try:
                prune(root / "project-cache", config["project_cache_limit_mib"] * 1024**2, trace.emit)
            except OSError as exc:
                print(f"Cache cleanup failed: {trace.clean(str(exc))} (run {trace.run_id})", file=sys.stderr)
                trace.emit("preparation_cache_prune_failed", **error_fields(exc))
            trace.emit("run.finished", success=success)
            return 0 if success else 1
        finally:
            if inbox is not None:
                try:
                    inbox.set_worker_busy(False)
                except OSError as exc:
                    print(f"Failed to clear worker busy state: {exc}", file=sys.stderr)


def serve(config, root, *, poll_seconds=600, inbox_interval=2.0, stop_event=None):
    """Run the worker supervision loop with fast inbox wakeups, MCP monitoring, and full polling."""
    if type(poll_seconds) is not int or poll_seconds < 1:
        raise ValueError("poll_seconds must be a positive integer")
    if isinstance(inbox_interval, bool) or not isinstance(inbox_interval, (int, float)) or inbox_interval <= 0:
        raise ValueError("inbox_interval must be a positive number")

    inbox = InboxWorker(root)
    inbox.ensure_dirs()
    inbox.write_capabilities(config, sorted(WORK_TYPES), worker_busy=False)

    stop = stop_event or threading.Event()
    previous_handlers = {}
    if threading.current_thread() is threading.main_thread():
        def _handle_signal(_signum, _frame):
            stop.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)

    mcp_interval = config.get("mcp", {}).get("monitor_interval_seconds", 60)
    now = time.monotonic()
    next_full = now
    next_mcp = now + mcp_interval
    try:
        while not stop.is_set():
            now = time.monotonic()
            force_backoff = False
            try:
                did_inbox = False
                if inbox.due_pending_files():
                    did_inbox = True
                    _run_pass("run", config, root, inbox_only=True, inbox=inbox)
                    if not stop.is_set():
                        _run_pass("monitor", config, root, mcp_only=True, inbox=inbox)
                    if inbox.due_pending_files():
                        # Lock contention or pre-ingestion failure: sleep inbox_interval instead of busy-looping.
                        force_backoff = True
                    else:
                        # Drain any additional batch-submitted runnable MCP jobs while making progress.
                        while not stop.is_set():
                            before = _runnable_mcp_snapshot(inbox)
                            if not before:
                                break
                            _run_pass("run", config, root, inbox_only=True, inbox=inbox)
                            if not stop.is_set():
                                _run_pass("monitor", config, root, mcp_only=True, inbox=inbox)
                            if _runnable_mcp_snapshot(inbox) == before:
                                force_backoff = True
                                break
                    next_mcp = time.monotonic() + mcp_interval

                # Evaluate full-pass schedule independently so due/deferred pending files cannot starve it.
                if not force_backoff and not stop.is_set() and time.monotonic() >= next_full:
                    _run_pass("run", config, root, inbox=inbox)
                    if not stop.is_set():
                        _run_pass("monitor", config, root, inbox=inbox)
                    now_after = time.monotonic()
                    next_full = now_after + poll_seconds
                    next_mcp = now_after + mcp_interval
                elif not did_inbox and not stop.is_set() and now >= next_mcp:
                    if _has_active_mcp_jobs(inbox):
                        _run_pass("monitor", config, root, mcp_only=True, inbox=inbox)
                    next_mcp = time.monotonic() + mcp_interval
            except Exception as exc:
                print(f"Serve loop iteration failed ({type(exc).__name__}): {exc}", file=sys.stderr)
                force_backoff = True

            if stop.is_set():
                break
            now_sleep = time.monotonic()
            if force_backoff:
                delay = inbox_interval
            else:
                wake_at = min(now_sleep + inbox_interval, next_full, next_mcp)
                delay = max(0.0, wake_at - now_sleep)
            stop.wait(timeout=delay)
    finally:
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


def main(argv=None):
    parser = argparse.ArgumentParser(prog="arondir", description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(os.environ.get(
        "ARONDIR_CONFIG", "~/.config/arondir/config.toml")), help="operator TOML file")
    cmds = parser.add_subparsers(dest="command", required=True)
    run = cmds.add_parser("run", help="claim one assignment or resume a manual spec")
    run.add_argument("file", type=Path, nargs="?")
    cmds.add_parser("monitor", help="maintain assigned pull requests")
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
            return serve(config, root, poll_seconds=raw_poll, inbox_interval=args.inbox_interval)
        return _run_pass(args.command, config, root, file=getattr(args, "file", None))
    except (ValueError, OSError, TypeError) as exc:
        print(f"Arondir could not start: {exc}", file=sys.stderr)
        return 2
    finally:
        os.umask(original_mask)
