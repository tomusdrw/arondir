"""Autoresearch-specific workflow methods mixed into arondir.workflow.Workflow."""

import hashlib
import json
import math
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import autoresearch_benchmark, autoresearch_checks, autoresearch_validation as validation
from .autoresearch_store import (
    JOB_ID_RE,
    format_delta_pct,
    format_metric_number,
    is_cancelled,
    parse_experiment_log,
    read_prompt_summary,
    read_state,
    sanitize_diagnostic_text,
    write_state,
)
from .discovery import PreparationBlocked, ProjectMetadataError, discover
from .github import SHA
from .harness import HarnessError
from .pi_harness import PiHarness
from .targetgit import TargetGitError


class _MaintenanceCancelled(Exception):
    pass


class _MaintenanceRevoked(Exception):
    pass


def _wf():
    from . import workflow

    return workflow


def _still_in_setup(log):
    """Require a measured baseline before accepting a kept result."""
    # Older Pi logs can finish with only a measured discard and no winner.
    if not log.get("metric_error") and not log.get("kept_count") and log["metric"]["baseline"] is not None:
        return False
    return not any(row.get("phase") == "baseline" for row in log["experiments"])


class AutoresearchWorkflowMixin:
    """Autoresearch execution, recovery, verification, and PR monitoring methods."""

    def _pi(self):
        if self.pi_harness is None:
            self.pi_harness = PiHarness(self.config, self.harness, self.emit)
        return self.pi_harness

    @staticmethod
    def _utc_now():
        return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    @staticmethod
    def _parse_iso_ts(raw) -> datetime | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt

    def _accumulated_pi_elapsed(self, job) -> float:
        base = job.local.get("pi_elapsed_seconds")
        elapsed = (
            float(base)
            if not isinstance(base, bool) and isinstance(base, (int, float)) and math.isfinite(base) and base >= 0
            else 0.0
        )
        seg_start = self._parse_iso_ts(job.local.get("pi_segment_started_at"))
        if seg_start is not None:
            now_dt = self._parse_iso_ts(self._utc_now()) or datetime.now(UTC)
            elapsed += max(0.0, (now_dt - seg_start).total_seconds())
        return round(elapsed, 3)

    def _record_pi_segment_elapsed(self, job, seg_started_iso: str, seg_started_mono: float) -> float:
        base = job.local.get("pi_elapsed_seconds")
        prev = (
            float(base)
            if not isinstance(base, bool) and isinstance(base, (int, float)) and math.isfinite(base) and base >= 0
            else 0.0
        )
        mono_delta = max(0.0, time.monotonic() - seg_started_mono)
        t0 = self._parse_iso_ts(seg_started_iso)
        t1 = self._parse_iso_ts(self._utc_now())
        iso_delta = max(0.0, (t1 - t0).total_seconds()) if t0 is not None and t1 is not None else 0.0
        total = round(prev + max(mono_delta, iso_delta), 3)
        job.local["pi_elapsed_seconds"] = total
        job.local.pop("pi_segment_started_at", None)
        return total

    def _autoresearch_job_id(self, job):
        job_id = job.meta.get("job_id")
        if isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id):
            return job_id
        candidate = str(getattr(job, "key", ""))[:32]
        if JOB_ID_RE.fullmatch(candidate):
            return candidate
        return hashlib.sha256(str(getattr(job, "key", "")).encode("utf-8")).hexdigest()[:32]

    def _run_id(self, job):
        for candidate in (
            job.local.get("run_id"),
            getattr(self.emit, "run_id", None),
            getattr(getattr(self.emit, "trace", None), "run_id", None),
            getattr(getattr(self.emit, "__self__", None), "run_id", None),
        ):
            if isinstance(candidate, str) and candidate:
                return candidate
        return ""

    def _autoresearch_state_dirs(self):
        root = Path(self.config["data_dir"])
        return root / "autoresearch-state", root / "inbox"

    def _autoresearch_limits(self, job):
        wf = _wf()
        ar = self.config.get("autoresearch") or {}
        iter_limit = int(ar.get("max_iterations_limit", 100))
        iter_default = min(int(ar.get("default_max_iterations", 25)), iter_limit)
        min_limit = int(ar.get("max_minutes_limit", 480))
        min_default = min(int(ar.get("default_max_minutes", 60)), min_limit)
        open_pr_default = bool(ar.get("default_open_pr", True))

        raw_iters = job.meta.get("max_iterations")
        if raw_iters is None:
            max_iterations = iter_default
        elif isinstance(raw_iters, bool) or not isinstance(raw_iters, int):
            raise wf.WorkflowError("max_iterations must be a positive integer")
        else:
            max_iterations = max(1, min(raw_iters, iter_limit))

        raw_mins = job.meta.get("max_minutes")
        if raw_mins is None:
            max_minutes = min_default
        elif isinstance(raw_mins, bool) or not isinstance(raw_mins, int):
            raise wf.WorkflowError("max_minutes must be a positive integer")
        else:
            max_minutes = max(1, min(raw_mins, min_limit))

        raw_open_pr = job.meta.get("open_pr")
        open_pr = open_pr_default if raw_open_pr is None else bool(raw_open_pr)
        return max_iterations, max_minutes, open_pr

    @staticmethod
    def _empty_autoresearch_log(default_direction=None):
        direction = default_direction if default_direction in {"lower", "higher"} else "lower"
        return {
            "experiments": [],
            "metric": {
                "name": None,
                "unit": None,
                "direction": direction,
                "baseline": None,
                "best": None,
                "delta_pct": None,
            },
            "kept_count": 0,
            "setup_count": 0,
            "discarded_count": 0,
            "crashed_count": 0,
            "best_commit": None,
        }

    def _safe_parse_work_log(self, work_dir, *, default_direction=None):
        if not Path(work_dir).is_dir():
            return self._empty_autoresearch_log(default_direction=default_direction)
        try:
            return parse_experiment_log(work_dir, default_direction=default_direction)
        except ValueError:
            return self._empty_autoresearch_log(default_direction=default_direction)

    def _enriched_metric(self, job, log):
        raw_metric = dict((log or {}).get("metric") or {})
        contract = (job.local.get("benchmark") or {}).get("metric") or {}
        return {
            "name": contract.get("name") or job.meta.get("metric_name") or raw_metric.get("name"),
            "unit": contract.get("unit", job.meta.get("metric_unit") or raw_metric.get("unit")),
            "direction": contract.get("direction") or job.meta.get("metric_direction") or raw_metric.get("direction") or "lower",
            "baseline": raw_metric.get("baseline"),
            "best": raw_metric.get("best"),
            "delta_pct": raw_metric.get("delta_pct"),
        }

    _format_metric_number = staticmethod(format_metric_number)
    _format_delta_pct = staticmethod(format_delta_pct)

    @staticmethod
    def _safe_read_prompt_summary(work_dir) -> str:
        if work_dir is None:
            return ""
        try:
            return read_prompt_summary(Path(work_dir))
        except (ValueError, OSError):
            return ""

    def _build_retry_spec(self, job, repo: str, max_iterations: int, max_minutes: int) -> dict | None:
        record = getattr(job, "record", None)
        if not isinstance(record, dict) or (not record.get("inbox") and record.get("source") != "mcp"):
            return None
        ar = self.config.get("autoresearch") or {}
        raw_open_pr = job.meta.get("open_pr")
        open_pr = bool(ar.get("default_open_pr", True)) if raw_open_pr is None else bool(raw_open_pr)
        return {
            "repo": repo,
            "goal": job.body,
            "base_branch": job.meta.get("base_branch"),
            "public_title": job.meta.get("public_title"),
            "max_iterations": max_iterations,
            "max_minutes": max_minutes,
            "open_pr": open_pr,
            "measure_cmd": job.meta.get("measure_cmd"),
            "checks_cmd": job.meta.get("checks_cmd"),
            "metric_name": job.meta.get("metric_name"),
            "metric_unit": job.meta.get("metric_unit"),
            "metric_direction": job.meta.get("metric_direction"),
        }

    def _autoresearch_snapshot(
        self,
        job,
        job_id,
        repo,
        base_branch,
        *,
        max_iterations,
        max_minutes,
        status,
        stop_reason=None,
        started_at=None,
        finished_at=None,
        log=None,
        branch=None,
        head=None,
        pr_url=None,
        verification_summary=None,
        merged_at=None,
        work_dir=None,
        diagnostic_tail=None,
    ):
        raw_log = log or {}
        metric = self._enriched_metric(job, raw_log)
        if not raw_log.get("verification_samples") and metric["best"] is not None:
            if status in ("researching", "verifying"):
                verification_summary = "Provisional Pi measurements. Independent verification pending."
            elif stop_reason != "no_improvement" or metric["baseline"] != metric["best"]:
                metric.update(best=None, delta_pct=None)
        if stop_reason == "invalid_benchmark":
            metric["baseline"] = None
        raw_experiments = raw_log.get("experiments") or []
        experiments = [
            {
                "index": exp.get("index"),
                "phase": exp.get("phase", "experiment"),
                "status": exp.get("status"),
                "metric": exp.get("metric"),
                "commit": exp.get("commit"),
                "description": str(exp.get("description") or "")[:500],
                "duration_ms": exp.get("duration_ms"),
                "timestamp": exp.get("timestamp"),
                "diagnostic": sanitize_diagnostic_text(exp.get("diagnostic") or "", max_chars=500, keep_tail=True),
            }
            for exp in raw_experiments[-500:]
        ]
        raw_diag = diagnostic_tail if diagnostic_tail is not None else job.local.get("diagnostic_tail")
        snapshot = {
            "job_id": job_id,
            "repo": repo,
            "base_branch": base_branch,
            "goal_summary": " ".join((job.body or "").split())[:240],
            "status": status,
            "stop_reason": stop_reason,
            "started_at": started_at,
            "finished_at": finished_at,
            "iterations_completed": len(raw_experiments),
            "max_iterations": max_iterations,
            "max_minutes": max_minutes,
            "metric": metric,
            "verification_samples": raw_log.get("verification_samples"),
            "kept_count": int(raw_log.get("kept_count") or 0),
            "setup_count": int(raw_log.get("setup_count") or 0),
            "benchmark_reused": bool(job.local.get("benchmark_reused")),
            "discarded_count": int(raw_log.get("discarded_count") or 0),
            "crashed_count": int(raw_log.get("crashed_count") or 0),
            "experiments": experiments,
            "branch": branch,
            "head": head,
            "pr_url": pr_url,
            "verification_summary": verification_summary,
            "run_id": self._run_id(job),
            "prompt_summary": self._safe_read_prompt_summary(work_dir),
            "diagnostic_tail": sanitize_diagnostic_text(raw_diag or "", max_chars=2000, keep_tail=True),
        }
        retry_spec = self._build_retry_spec(job, repo, max_iterations, max_minutes)
        if retry_spec is not None:
            snapshot["retry_spec"] = retry_spec
        if merged_at is not None:
            snapshot["merged_at"] = merged_at
        return snapshot

    def _is_autoresearch_cancelled(self, job, inbox_dir: Path, job_id: str) -> bool:
        if is_cancelled(inbox_dir, job_id):
            return True
        if job.meta.get("status") in {"cancelled", "canceled"}:
            return True
        if getattr(job, "is_mcp", False):
            store = getattr(job, "store", None)
            mcp_id = getattr(job, "mcp_id", None)
            if store is not None and mcp_id and hasattr(store, "inbox"):
                if store.inbox.has_pending_control(mcp_id)["cancel"]:
                    return True
        return False

    def _sync_mcp_autoresearch_projection(self, job, snapshot: dict) -> None:
        if not getattr(job, "is_mcp", False):
            return
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        if not isinstance(mcp, dict):
            return
        metric = snapshot.get("metric") if isinstance(snapshot.get("metric"), dict) else {}
        iters = snapshot.get("iterations_completed", 0)
        max_iters = snapshot.get("max_iterations")
        kept = snapshot.get("kept_count", 0)
        status = str(snapshot.get("status") or "researching")
        iter_part = f"{iters}/{max_iters} iters" if max_iters is not None else f"{iters} iters"
        setup = snapshot.get("setup_count", 0)
        parts = [status, f"{iter_part} ({kept} kept)"]
        if setup:
            parts.append(f"{setup} setup failures")
        baseline = metric.get("baseline")
        best = metric.get("best")
        if baseline is not None and best is not None:
            unit = metric.get("unit") or ""
            delta = self._format_delta_pct(metric.get("delta_pct"))
            delta_part = f" ({delta})" if delta else ""
            label = "Verified" if snapshot.get("verification_samples") else "Pi estimate"
            parts.append(
                f"{label} {self._format_metric_number(baseline)}{unit} → {self._format_metric_number(best)}{unit}{delta_part}"
            )
        mcp["progress_summary"] = " · ".join(parts)
        exps = snapshot.get("experiments") or []
        mcp["progress"] = {
            "autoresearch_job_id": snapshot.get("job_id"),
            "status": status,
            "stop_reason": snapshot.get("stop_reason"),
            "iterations_completed": iters,
            "max_iterations": max_iters,
            "max_minutes": snapshot.get("max_minutes"),
            "kept_count": kept,
            "setup_count": setup,
            "benchmark_reused": snapshot.get("benchmark_reused", False),
            "discarded_count": snapshot.get("discarded_count", 0),
            "crashed_count": snapshot.get("crashed_count", 0),
            "metric": metric,
            "verification_samples": snapshot.get("verification_samples"),
            "verification_summary": snapshot.get("verification_summary"),
            "experiments_count": len(exps),
            "latest_experiments": exps[-10:],
        }
        artifacts: list[dict] = []
        prompt_summary = snapshot.get("prompt_summary")
        if isinstance(prompt_summary, str) and prompt_summary:
            artifacts.append({"name": ".auto/prompt.md", "kind": "playbook", "summary": prompt_summary})
        diag_tail = snapshot.get("diagnostic_tail")
        if isinstance(diag_tail, str) and diag_tail:
            artifacts.append({"name": "diagnostic_tail", "kind": "diagnostic", "summary": diag_tail})
        mcp["artifacts"] = artifacts
        store = getattr(job, "store", None)
        if store is not None and hasattr(store, "project_job"):
            store.project_job(job)

    def _write_autoresearch_state(self, state_dir: Path, job, job_id: str, snapshot: dict) -> None:
        write_state(state_dir, job_id, snapshot)
        self._sync_mcp_autoresearch_projection(job, snapshot)

    def _sync_autoresearch_pr_state(
        self,
        state_dir,
        job,
        job_id,
        repo,
        *,
        status,
        pr_url=None,
        head=None,
        branch=None,
        stop_reason_default=None,
        finished_at=None,
        merged_at=None,
    ):
        existing = read_state(state_dir, job_id)
        if existing is None:
            max_iterations, max_minutes, open_pr = self._autoresearch_limits(job)
            base = job.local.get("base") or job.meta.get("base_branch") or ""
            snapshot = self._autoresearch_snapshot(
                job,
                job_id,
                repo,
                base,
                max_iterations=max_iterations,
                max_minutes=max_minutes,
                status=status,
                stop_reason=job.local.get("stop_reason") or stop_reason_default,
                started_at=job.local.get("started_at"),
                finished_at=finished_at,
                branch=branch or (job.local.get("branch") if open_pr else None),
                head=head or job.local.get("head"),
                pr_url=pr_url,
                verification_summary=job.local.get("verification_summary"),
                merged_at=merged_at,
            )
        else:
            snapshot = dict(existing)
            snapshot["status"] = status
            snapshot["updated_at"] = self._utc_now()
            if pr_url is not None:
                snapshot["pr_url"] = pr_url
            if head is not None:
                snapshot["head"] = head
            if branch is not None:
                snapshot["branch"] = branch
            if stop_reason_default is not None and (status == "cancelled" or not snapshot.get("stop_reason")):
                snapshot["stop_reason"] = stop_reason_default
            if finished_at is not None and not snapshot.get("finished_at"):
                snapshot["finished_at"] = finished_at
            if merged_at is not None:
                snapshot["merged_at"] = merged_at
            # Keep the session with the experiments when a later pass checks the PR.
            if not snapshot.get("run_id"):
                snapshot["run_id"] = self._run_id(job)
        update = job.local.get("verified_update")
        if update and update["head"] == snapshot.get("head"):
            snapshot.update(update["evidence"])
        self._write_autoresearch_state(state_dir, job, job_id, snapshot)

    @contextmanager
    def _autoresearch_environment(self, job, repo, checkout, *, baseline=False):
        wf = _wf()
        max_iterations, max_minutes, open_pr = self._autoresearch_limits(job)
        recipe = discover(checkout) if self.config.get("auto_prepare", True) else None
        commands = self._verification_commands(job, repo, checkout, recipe, baseline=baseline)
        if open_pr and not commands:
            job_id = self._autoresearch_job_id(job)
            state_dir, _ = self._autoresearch_state_dirs()
            base = job.local.get("base") or job.meta.get("base_branch") or ""
            now = self._utc_now()
            msg = "Autoresearch with open_pr=true requires configured [checks], auto-discovered checks, or checks_cmd."
            snapshot = self._autoresearch_snapshot(
                job,
                job_id,
                repo,
                base,
                max_iterations=max_iterations,
                max_minutes=max_minutes,
                status="failed",
                stop_reason="missing_checks",
                started_at=job.local.get("started_at") or now,
                finished_at=now,
                diagnostic_tail=msg,
            )
            self._write_autoresearch_state(state_dir, job, job_id, snapshot)
            job.update(status="failed", implementation_status="failed", blocker=msg)
            raise wf.WorkflowError(msg)
        if not recipe:
            yield None, commands
            return
        with self._recipe_runtime(job, repo, checkout, recipe) as runtime:
            yield runtime, commands

    @staticmethod
    def _autoresearch_prompt(job, max_iterations, max_minutes, *, commands, resumed_from=None):
        parts = [job.body.strip()]
        contract = job.local["benchmark"]
        targets, inputs = validation.reviewed_scope(contract)
        metric = contract["metric"]
        hints = [
            "The sandbox is offline. Use the prepared dependency store and local fixtures for network-only inputs.",
            "The benchmark is frozen. If no session config exists, use experiment_set once with "
            + json.dumps({"metric_name": metric["name"], "metric_unit": metric["unit"], "direction": metric["direction"]})
            + ". Use command 'bash .auto/measure.sh' for every experiment. Never change "
            "the scripts, workload, fixtures, metric or checks, reset the baseline, or use a proxy. "
            "If the outcome cannot be measured, stop and explain why. Do not edit the application before baseline.",
            "Limit application edits to these reviewed paths: " + json.dumps(targets) +
            ". Always leave these benchmark inputs unchanged: " + json.dumps(inputs) + ".",
        ]
        if job.meta.get("measure_cmd"):
            hints.append(f"Measurement command: {job.meta['measure_cmd']}")
        if commands:
            hints.append(
                "Keep all of these checks in .auto/checks.sh for every experiment. Preserve any extra project "
                "checks. Fix failures including formatting before keeping code. Allow enough checks_timeout_seconds.\n"
                + "\n".join(commands)
            )
        hints.append(f"Budgets: max_iterations={max_iterations}, max_minutes={max_minutes}.")
        if resumed_from is not None:
            remaining = max(0, max_iterations - resumed_from)
            hints.append(
                f"Resume with {resumed_from} attempt{'s' if resumed_from != 1 else ''} already recorded in "
                f".auto/log.jsonl. Continue from the current workspace and .auto/prompt.md with up to "
                f"{remaining} remaining attempt{'s' if remaining != 1 else ''}."
            )
        hints.append(
            "If the log has no passing baseline, prepare dependencies and smoke-test .auto/measure.sh on the "
            "unchanged checkout using bash. Verify that it emits the requested numeric METRIC. Resolve offline dependencies "
            "before recording the baseline. Use the experiment tool to record the baseline and every candidate."
        )
        hints.append(
            "After a failed attempt, summarize the concrete error and the fix you are trying in prev_learning "
            "on the next experiment. Omit credentials and raw logs."
        )
        hints.append("Work inside /workspace using the local Git repository and record experiments in .auto/log.jsonl.")
        return "\n\n".join([*parts, "\n".join(hints)])

    def _autoresearch_pr_title(self, job, log):
        explicit = job.meta.get("public_title")
        if explicit:
            return " ".join(str(explicit).splitlines()).strip()
        metric = self._enriched_metric(job, log)
        name = metric.get("name")
        baseline = metric.get("baseline")
        best = metric.get("best")
        unit = metric.get("unit") or ""
        kept = int((log or {}).get("kept_count") or 0)
        if name and baseline is not None and best is not None:
            b_str = f"{self._format_metric_number(baseline)}{unit}"
            best_str = f"{self._format_metric_number(best)}{unit}"
            delta = self._format_delta_pct(metric.get("delta_pct"))
            delta_part = f", {delta}" if delta else ""
            title = f"Autoresearch: optimize {name} ({b_str} → {best_str}{delta_part})"
            return " ".join(title.split())[:250]
        return f"Autoresearch optimization ({kept} kept experiment{'s' if kept != 1 else ''})"

    def _autoresearch_pr_summary(self, job, log, change, paths):
        benchmark = job.local["benchmark"]
        metric = log["metric"]
        unit = metric["unit"]
        delta = self._format_delta_pct(metric["delta_pct"])
        delta_part = f" ({delta})" if delta else ""
        samples = log["verification_samples"]

        def display(values):
            return ", ".join(self._format_metric_number(n) + unit for n in values)

        if any(not path.isprintable() or "`" in path for path in paths):
            raise _wf().WorkflowError("Unsafe path in the proposed public description")
        baseline = f"`{job.local['start'][:12]}`"
        if job.local.get("setup_tree"):
            baseline += " with the same project setup repair as the candidate"
        benefit = self._format_metric_number(abs(metric["baseline"] - metric["best"])) + unit
        movement = "decreased" if metric["direction"] == "lower" else "increased"
        files = ", ".join(f"`{path}`" for path in paths[:20])
        if len(paths) > 20:
            files += f" and {len(paths) - 20} more"
        return "\n".join([
            "## User problem", benchmark["problem"], "",
            "## Changes", change, "", f"Changed paths: {files}", "",
            "## Measurement", benchmark["method"], "",
            f"The median `{metric['name']}` {movement} by {benefit} in this workload.", "",
            f"At PR creation Arondir ran the same frozen benchmark on clean copies of {baseline} "
            "and the proposed tree in the offline sandbox, alternating execution order.",
            "Every candidate result beat every baseline result. The median gain exceeded both sample ranges.", "",
            f"- Metric: `{metric['name']}` ({metric['direction']} is better)",
            f"- Baseline samples: {display(samples['baseline'])}",
            f"- Candidate samples: {display(samples['candidate'])}",
            f"- Median: {display([metric['baseline']])} → {display([metric['best']])}{delta_part}",
        ])

    def _fail_autoresearch(self, job, save_snapshot, *, stop_reason, blocker, log=None, diagnostic_tail=None):
        if diagnostic_tail is not None:
            job.local["diagnostic_tail"] = sanitize_diagnostic_text(diagnostic_tail, max_chars=2000, keep_tail=True)
            job.save_local()
        save_snapshot(
            "failed",
            stop_reason=stop_reason,
            finished_at=self._utc_now(),
            log=log,
            branch_val=None,
            diagnostic_tail=diagnostic_tail,
        )
        job.update(status="failed", implementation_status="failed", blocker=blocker)
        self._event(job, "failed", stop_reason=stop_reason)

    def _execute_pi_segment(
        self,
        job,
        target,
        checkout,
        base_commands,
        inbox_dir,
        job_id,
        max_iterations,
        segment_minutes,
        runtime,
        save_snapshot,
        *,
        direction=None,
        deadline_seconds=None,
        resumed_from=None,
    ):
        seg_started_iso = self._utc_now()
        job.local["pi_segment_started_at"] = seg_started_iso
        job.local.pop("diagnostic_tail", None)
        job.save_local()
        seg_started_mono = time.monotonic()
        try:
            cache = autoresearch_benchmark.cache_path(self.config["data_dir"], job, self._repo(job), base_commands)
            contract = job.local.get("benchmark")
            if not contract:
                contract = validation.prepare(
                    self.harness, job, target, runtime, cache, self.config.get("retention_days", 30),
                )
                job.local["benchmark"] = contract
                job.save_local()
                save_snapshot("researching", log=self._safe_parse_work_log(checkout) if resumed_from else None)
            direction = contract["metric"]["direction"]
            autoresearch_benchmark.write_scripts(checkout / ".auto", contract["scripts"])
            commands = autoresearch_benchmark.prepare_checks(checkout, base_commands)
            prompt = self._autoresearch_prompt(
                job, max_iterations, segment_minutes, commands=commands, resumed_from=resumed_from,
            )
            if self._is_autoresearch_cancelled(job, inbox_dir, job_id):
                self._record_pi_segment_elapsed(job, seg_started_iso, seg_started_mono)
                job.save_local()
                self._cancel_research(job, save_snapshot, self._safe_parse_work_log(checkout, default_direction=direction))
                return None
            budget = deadline_seconds if deadline_seconds is not None else segment_minutes * 60
            deadline_seconds = budget - (time.monotonic() - seg_started_mono)
            if deadline_seconds <= 0:
                raise validation.Unmeasurable("The time budget expired during benchmark setup.")

            observed = resumed_from or 0

            def progress(parsed):
                nonlocal observed
                # Pi can rewrite a previous row's learning while editing the next candidate.
                count = len(parsed["experiments"])
                if parsed.get("metric_error") or parsed["kept_count"] or parsed["metric"]["name"]:
                    validation.validate_log(job, parsed)
                if count > observed:
                    observed = count
                    autoresearch_benchmark.remember(
                        cache, checkout, job.local.get("baseline_commit"), parsed, frozen=contract["scripts"],
                    )
                save_snapshot("researching", log=parsed)

            result = self._pi().run(
                checkout,
                prompt,
                max_iterations=max_iterations,
                max_minutes=segment_minutes,
                deadline_seconds=deadline_seconds,
                runtime=runtime,
                on_progress=progress,
                is_cancelled=lambda: self._is_autoresearch_cancelled(job, inbox_dir, job_id),
                default_direction=direction,
                frozen_scripts=contract["scripts"],
            )
        except (HarnessError, PreparationBlocked, ValueError, OSError) as exc:
            self._record_pi_segment_elapsed(job, seg_started_iso, seg_started_mono)
            log = self._safe_parse_work_log(target.work, default_direction=direction)
            setup = not job.local.get("benchmark")
            invalid = isinstance(exc, validation.Unmeasurable)
            reason = "benchmark_setup_failed" if setup else "invalid_benchmark" if invalid else "error"
            self._fail_autoresearch(
                job, save_snapshot, stop_reason=reason, log=log,
                blocker="Cannot validate the benchmark." if setup or invalid else "Autoresearch harness failed",
                diagnostic_tail=str(exc),
            )
            return None
        except Exception as exc:
            self._record_pi_segment_elapsed(job, seg_started_iso, seg_started_mono)
            job.save_local()
            log = self._safe_parse_work_log(target.work, default_direction=direction)
            self._fail_autoresearch(
                job,
                save_snapshot,
                stop_reason="error",
                blocker="Autoresearch harness failed",
                log=log,
                diagnostic_tail=str(exc),
            )
            raise

        self._record_pi_segment_elapsed(job, seg_started_iso, seg_started_mono)
        log = result.log or self._empty_autoresearch_log(default_direction=direction)
        stop_reason = result.stop_reason
        job.local["pi_stop_reason"] = stop_reason
        diag_text = sanitize_diagnostic_text(
            result.diagnostic_tail or (result.error_detail if stop_reason == "error" else ""),
            max_chars=2000,
        )
        if diag_text:
            job.local["diagnostic_tail"] = diag_text
        else:
            job.local.pop("diagnostic_tail", None)
        job.save_local()
        if stop_reason == "cancelled":
            return self._cancel_research(job, save_snapshot, log)
        if stop_reason == "error":
            blocker = (result.error_detail or "Autoresearch failed").splitlines()[0][:500]
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="error", blocker=blocker, log=log, diagnostic_tail=diag_text,
            )
            return None
        return log, log.get("best_commit"), stop_reason

    def _recover_autoresearch_publication(self, job, target, repo, branch, base, state_dir, job_id, save_snapshot):
        wf = _wf()
        pending = job.local.get("pending", {})
        head = pending.get("head") if pending.get("kind") == "push" else job.local.get("head")
        if head and head != job.local.get("verified_head"):
            if self._recover_branch_pull(job, target, repo, branch, base):
                self._sync_autoresearch_pr_state(
                    state_dir, job, job_id, repo, status="pr_open", pr_url=job.meta.get("implementation_pr"),
                    head=job.local.get("head"), branch=branch, finished_at=self._utc_now(),
                )
                return True
            self._clear(job)
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="verification_failed",
                blocker="Cannot publish interrupted research without verification for this commit.",
                diagnostic_tail="The previous run recorded no independent verification for this commit. Retry the job.",
            )
            return True
        if pending.get("kind") == "push":
            if (
                pending.get("branch") != branch
                or not SHA.fullmatch(pending.get("head") or "")
                or target.remote_head(branch) not in {pending.get("head"), pending.get("previous")}
            ):
                if self._recover_branch_pull(job, target, repo, branch, base):
                    self._sync_autoresearch_pr_state(
                        state_dir, job, job_id, repo, status="pr_open",
                        pr_url=job.meta.get("implementation_pr"), head=job.local.get("head"),
                        branch=job.local.get("branch"), finished_at=self._utc_now(),
                    )
                    return True
                raise wf.WorkflowError("Pending publication differs from the target branch")
            self._recover_push(job, target)
        title = job.local.get("public_title", "Autoresearch optimization")
        if job.local.get("head"):
            if target.remote_head(branch) != job.local["head"]:
                if self._recover_branch_pull(job, target, repo, branch, base):
                    self._sync_autoresearch_pr_state(
                        state_dir, job, job_id, repo, status="pr_open",
                        pr_url=job.meta.get("implementation_pr"), head=job.local.get("head"),
                        branch=job.local.get("branch"), finished_at=self._utc_now(),
                    )
                    return True
                raise wf.WorkflowError("Remote branch changed before pull request publication")
            self._open_pull(job, repo, branch, base, title)
            self._sync_autoresearch_pr_state(
                state_dir, job, job_id, repo, status="pr_open",
                pr_url=job.meta.get("implementation_pr"), head=job.local.get("head"),
                branch=branch, finished_at=self._utc_now(),
            )
            return True
        return False

    def _prepare_baseline_runtime(self, job, target, repo, start, save_snapshot, *, log=None):
        try:
            return self._prepare_project(job, repo, target, start, self._autoresearch_environment)
        except PreparationBlocked as error:
            terminal_resume = bool(
                job.local.get("pi_started")
                and not job.meta.get("implementation_pr")
                and not job.local.get("head")
            )
            save_snapshot(
                "failed" if terminal_resume else "blocked",
                stop_reason="preparation_blocked",
                finished_at=self._utc_now() if terminal_resume else None,
                log=log,
                branch_val=None,
                diagnostic_tail=str(error),
            )
            if not job.local.get("preparation_base"):
                job.local["refresh_preparation_base"] = True
                job.save_local()
            raise

    def _resume_interrupted_autoresearch(self, job, target, inbox_dir, job_id, save_snapshot):
        contract = job.local.get("benchmark")
        direction = contract["metric"]["direction"] if contract else job.meta.get("metric_direction")
        if self._is_autoresearch_cancelled(job, inbox_dir, job_id) or job.local.get("pi_stop_reason") == "cancelled":
            log = self._safe_parse_work_log(target.work, default_direction=direction)
            return self._cancel_research(job, save_snapshot, log)
        if job.local.get("pi_stop_reason") == "error":
            log = self._safe_parse_work_log(target.work, default_direction=direction)
            diag = job.local.get("diagnostic_tail") or "Autoresearch failed"
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="error", blocker="Autoresearch failed",
                log=log, diagnostic_tail=diag,
            )
            return None
        if job.local.get("start"):
            target.reset(job.local["start"])
            if job.local.get("setup_tree"):
                target.restore_setup_tree(job.local["setup_tree"])
        try:
            log = (
                parse_experiment_log(target.work, default_direction=direction)
                if target.work.is_dir()
                else self._empty_autoresearch_log(default_direction=direction)
            )
        except ValueError as error:
            self._fail_autoresearch(
                job,
                save_snapshot,
                stop_reason="interrupted",
                blocker="Autoresearch experiment log is invalid",
                diagnostic_tail=str(error),
            )
            return None
        try:
            validation.validate_workspace(job, target.work, log)
        except (HarnessError, OSError, ValueError) as error:
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="invalid_benchmark", log=log,
                blocker="Cannot resume an unverified benchmark.", diagnostic_tail=str(error),
            )
            return None
        best_commit = log.get("best_commit")
        ar_cfg = self.config.get("autoresearch") or {}
        if (
            ar_cfg.get("resume_on_restart", True) is True
            and job.local.get("pi_stop_reason") is None
            and not self._is_autoresearch_cancelled(job, inbox_dir, job_id)
        ):
            repo = self._repo(job)
            max_iterations, max_minutes, _ = self._autoresearch_limits(job)
            elapsed_s = self._accumulated_pi_elapsed(job)
            remaining_seconds = max_minutes * 60 - elapsed_s
            remaining_minutes = math.ceil(remaining_seconds / 60)
            remaining_iterations = max_iterations - len(log["experiments"])
            reset_to = best_commit or job.local.get("baseline_commit")
            if (
                remaining_iterations > 0
                and remaining_minutes > 0
                and reset_to
                and target.work.is_dir()
                and (target.work / ".git").is_dir()
            ):
                try:
                    target.reset_work_commit(reset_to)
                except TargetGitError as error:
                    self._fail_autoresearch(
                        job,
                        save_snapshot,
                        stop_reason="error",
                        blocker="Failed to reset autoresearch workspace for resume",
                        log=log,
                        diagnostic_tail=str(error),
                    )
                    raise
                job.local["pi_elapsed_seconds"] = round(elapsed_s, 3)
                job.local.pop("pi_segment_started_at", None)
                job.local.pop("diagnostic_tail", None)
                job.save_local()
                runtime, base_commands = self._prepare_baseline_runtime(
                    job, target, repo, job.local.get("start"), save_snapshot, log=log,
                )
                job.update(status="in_progress", implementation_status="researching", blocker=None)
                save_snapshot("researching", log=log)
                self._event(job, "researching", job_id=job_id, resumed=True)
                return self._execute_pi_segment(
                    job,
                    target,
                    target.work,
                    base_commands,
                    inbox_dir,
                    job_id,
                    max_iterations,
                    remaining_minutes,
                    runtime,
                    save_snapshot,
                    direction=direction,
                    deadline_seconds=remaining_seconds,
                    resumed_from=len(log["experiments"]),
                )
            job.local["pi_elapsed_seconds"] = round(elapsed_s, 3)
            job.local.pop("pi_segment_started_at", None)
            job.save_local()
            if _still_in_setup(log) and (remaining_seconds <= 0 or remaining_iterations <= 0):
                return log, None, "timeout" if remaining_seconds <= 0 else "max_iterations"
        if not best_commit:
            if job.local.get("pi_stop_reason") in {"completed", "max_iterations", "timeout"}:
                return log, None, job.local["pi_stop_reason"]
            self._fail_autoresearch(
                job,
                save_snapshot,
                stop_reason="interrupted",
                blocker="Autoresearch was interrupted before keeping any improvements",
                log=log,
                diagnostic_tail=job.local.get("diagnostic_tail") or "Autoresearch was interrupted before keeping any improvements",
            )
            return None
        return log, best_commit, job.local.get("pi_stop_reason") or "interrupted_finalized"

    def _run_autoresearch_loop(
        self, job, target, repo, base, inbox_dir, job_id, max_iterations, max_minutes, open_pr, save_snapshot,
    ):
        wf = _wf()
        previous_start = job.local.get("start")
        start = previous_start
        if not start or job.local.get("refresh_preparation_base"):
            start = target.fetch_branch(base)
        checkout = target.prepare(start, fresh=job.local.get("repaired_base") != start)
        if start != previous_start:
            job.local.pop("setup_tree", None)
            job.local["start"] = start
            job.save_local()
        runtime, base_commands = self._prepare_baseline_runtime(job, target, repo, start, save_snapshot)
        if job.local.pop("refresh_preparation_base", False):
            job.save_local()
        if open_pr and job.meta.get("public_title"):
            try:
                checked_title = self._public(job, job.meta["public_title"])
                self._private_content(job, checked_title)
            except wf.WorkflowError:
                self._fail_autoresearch(
                    job,
                    save_snapshot,
                    stop_reason="error",
                    blocker="Public title contains private or local data",
                    diagnostic_tail="Public title contains private or local data",
                )
                raise
        if self._is_autoresearch_cancelled(job, inbox_dir, job_id):
            save_snapshot("cancelled", stop_reason="cancelled", finished_at=self._utc_now(), branch_val=None)
            job.update(status="cancelled", implementation_status="cancelled", blocker=None)
            self._event(job, "cancelled", stop_reason="cancelled", kept_count=0)
            return None
        baseline_sha = target.init_disposable_git()
        job.local["baseline_commit"] = baseline_sha
        job.local["pi_started"] = True
        job.save_local()
        job.update(status="in_progress", implementation_status="researching", blocker=None)
        save_snapshot("researching")
        self._event(job, "researching", job_id=job_id)

        direction = job.meta.get("metric_direction")
        return self._execute_pi_segment(
            job,
            target,
            checkout,
            base_commands,
            inbox_dir,
            job_id,
            max_iterations,
            max_minutes,
            runtime,
            save_snapshot,
            direction=direction,
        )

    def _verify_research_tree(self, job, target, repo, baseline, paths, required, cancelled):
        """Check the exact proposed tree against the same reviewed inputs on every publication."""
        contract = job.local["benchmark"]
        with tempfile.TemporaryDirectory(dir=baseline.parent) as tmp:
            candidate = Path(tmp) / "candidate"
            target.export_index(candidate)
            with self._autoresearch_environment(job, repo, candidate) as (runtime, commands):
                if contract.get("runtime") != (str(runtime) if runtime else None):
                    raise validation.Unmeasurable("The project runtime changed after the baseline.")
                commands = list(dict.fromkeys((*required, *commands)))
                assets = autoresearch_checks.candidate_checks(baseline, candidate, paths, commands, contract)
                change = validation.review_candidate(self.harness, target, candidate, contract)
                metric, samples = validation.compare(self.harness, baseline, candidate, runtime, contract, cancelled)
                try:
                    results = self._run_checks(job, candidate, runtime, commands)
                except _wf().VerificationFailure as error:
                    # Rebuild the HTTP probe for the next tree's actual public files.
                    if assets:
                        error.required = commands[:-1]
                    raise
                if [r["command"] for r in results] != commands:
                    raise HarnessError("The sandbox did not run all required project checks.")
                return change, {
                    "metric": metric, "verification_samples": samples,
                    "verification_summary": autoresearch_checks.summary(commands, assets),
                }

    def _verify_research_update(self, job, target, repo, required):
        contract = job.local.get("benchmark") or {}
        validation.reviewed_scope(contract)
        if not contract.get("start") or contract["start"] != job.local.get("start"):
            raise validation.Unmeasurable("The original research baseline is unavailable.")
        tree = job.local.get("setup_tree") or contract["start"]

        def cancelled():
            self._assert_current(job)
            return False

        with tempfile.TemporaryDirectory(prefix="arondir-remeasure-", dir="/tmp") as tmp:
            baseline = Path(tmp) / "baseline"
            target.export_index(baseline, tree=tree)
            _, evidence = self._verify_research_tree(
                job, target, repo, baseline, target.staged_paths(tree), required, cancelled,
            )
            return evidence

    def _verify_and_publish_autoresearch(
        self, job, target, repo, branch, base, job_id, log, diff, stop_reason, save_snapshot, baseline,
    ):
        wf = _wf()

        _, inbox_dir = self._autoresearch_state_dirs()

        def cancelled():
            return self._is_autoresearch_cancelled(job, inbox_dir, job_id)

        def checkpoint():
            if cancelled():
                raise validation.Unmeasurable("Verification cancelled.")

        def verify(patch, required):
            # Setup repairs are part of the measured baseline, even if they differ from HEAD.
            paths = target.staged_paths(job.local.get("setup_tree"))
            if not patch or not paths:
                return None
            try:
                self._private_content(job, patch.decode("utf-8", errors="replace"))
            except wf.WorkflowError:
                self._fail_autoresearch(
                    job, save_snapshot, stop_reason="error", blocker="Diff contains private or local data",
                    log=log, diagnostic_tail="Diff contains private or local data",
                )
                raise

            job.update(status="in_progress", implementation_status="verifying", blocker=None)
            save_snapshot("verifying", stop_reason=stop_reason, log=log)
            self._event(job, "verifying", job_id=job_id)
            return self._verify_research_tree(job, target, repo, baseline, paths, required, cancelled)

        try:
            _, verified = self._verify_staged(
                job, target, diff, verify, research=True, checkpoint=checkpoint,
                context="Preserve the winning optimization, frozen benchmark, application scope and checks.\n" + job.body,
            )
            checkpoint()
        except wf.WorkflowError:
            raise
        except (HarnessError, PreparationBlocked, TargetGitError, OSError, ValueError) as error:
            if cancelled():
                self._cancel_research(job, save_snapshot, log)
                return
            blocker = str(error) if isinstance(error, (wf.VerificationFailure, ProjectMetadataError)) else (
                "Autoresearch could not verify the improvement."
            )
            diag = error.evidence if isinstance(error, wf.VerificationFailure) else str(error)
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="verification_failed", blocker=blocker,
                log=log, diagnostic_tail=diag,
            )
            return

        if verified is None:
            self._no_improvement(job, save_snapshot, log)
            return
        change, evidence = verified
        verification_summary = evidence["verification_summary"]
        log = {**log, **evidence}
        paths = target.staged_paths()
        if not branch:
            reason = "interrupted_finalized" if stop_reason == "interrupted_finalized" else "completed_no_pr"
            save_snapshot("completed", stop_reason=reason, finished_at=self._utc_now(), log=log, branch_val=None,
                          verification_summary=verification_summary)
            job.update(status="completed", implementation_status="completed", blocker=None)
            self._event(job, "completed", stop_reason=reason, kept_count=log["kept_count"])
            return
        try:
            title = self._public(job, self._autoresearch_pr_title(job, log))
            self._private_content(job, title)
            summary = self._public(job, self._autoresearch_pr_summary(job, log, change, paths))
            self._private_content(job, summary)
            for private in (job.meta.get("measure_cmd"), job.meta.get("checks_cmd"), job.body.strip()):
                if private and len(private) >= 8 and private in summary:
                    raise wf.WorkflowError("The proposed PR text echoes private input")
        except wf.WorkflowError:
            self._fail_autoresearch(
                job,
                save_snapshot,
                stop_reason="error",
                blocker="PR content failed privacy validation",
                log=log,
                diagnostic_tail="PR content failed privacy validation",
            )
            raise

        finished_at = self._utc_now()
        job.local["public_title"] = title
        job.local["public_summary"] = summary
        job.local["stop_reason"] = stop_reason
        job.local["verification_summary"] = verification_summary
        job.save_local()
        save_snapshot(
            "verifying",
            stop_reason=stop_reason,
            finished_at=finished_at,
            log=log,
            verification_summary=verification_summary,
        )

        sha = target.commit(title)
        job.local["verified_head"] = sha
        self._push(job, target, branch, sha, None)
        self._open_pull(job, repo, branch, base, title)
        save_snapshot(
            "pr_open",
            stop_reason=stop_reason,
            finished_at=finished_at,
            log=log,
            head=job.local.get("head"),
            pr_url=job.meta.get("implementation_pr"),
            verification_summary=verification_summary,
        )

    def _no_improvement(self, job, save_snapshot, log):
        save_snapshot("completed", stop_reason="no_improvement", finished_at=self._utc_now(), log=log, branch_val=None)
        job.update(status="completed", implementation_status="completed", blocker=None)
        self._event(job, "completed", stop_reason="no_improvement")

    def _cancel_research(self, job, save_snapshot, log):
        save_snapshot("cancelled", stop_reason="cancelled", finished_at=self._utc_now(), log=log, branch_val=None)
        job.update(status="cancelled", implementation_status="cancelled", blocker=None)
        self._event(job, "cancelled", stop_reason="cancelled", kept_count=log.get("kept_count", 0))

    def _autoresearch(self, job):
        wf = _wf()
        repo = self._repo(job)
        job_id = self._autoresearch_job_id(job)
        state_dir, inbox_dir = self._autoresearch_state_dirs()
        max_iterations, max_minutes, open_pr = self._autoresearch_limits(job)
        initial_base = job.local.get("base") or job.meta.get("base_branch") or ""
        base = initial_base
        branch = job.local.get("branch") or (f"arondir/autoresearch-{job_id[:12]}" if open_pr else None)
        started_at = job.local.setdefault("started_at", self._utc_now())
        target_work: Path | None = None

        def save_snapshot(
            status,
            *,
            stop_reason=None,
            finished_at=None,
            log=None,
            branch_val=...,
            head=None,
            pr_url=None,
            verification_summary=None,
            diagnostic_tail=None,
        ):
            current_base = job.local.get("base") or base
            resolved_branch = (
                branch
                if (branch_val is ... and open_pr)
                else (None if branch_val is ... else branch_val)
            )
            snapshot = self._autoresearch_snapshot(
                job,
                job_id,
                repo,
                current_base,
                max_iterations=max_iterations,
                max_minutes=max_minutes,
                status=status,
                stop_reason=stop_reason,
                started_at=started_at,
                finished_at=finished_at,
                log=log,
                branch=resolved_branch,
                head=head,
                pr_url=pr_url,
                verification_summary=verification_summary,
                work_dir=target_work,
                diagnostic_tail=diagnostic_tail,
            )
            self._write_autoresearch_state(state_dir, job, job_id, snapshot)

        if (
            not job.local.get("pi_started")
            and not job.local.get("head")
            and not job.meta.get("implementation_pr")
            and self._is_autoresearch_cancelled(job, inbox_dir, job_id)
        ):
            job.save_local()
            save_snapshot("cancelled", stop_reason="cancelled", finished_at=self._utc_now(), branch_val=None)
            job.update(status="cancelled", implementation_status="cancelled", blocker=None)
            self._event(job, "cancelled", stop_reason="cancelled", kept_count=0)
            return

        is_terminal = (
            job.meta.get("status") in {"completed", "failed", "cancelled"}
            or job.meta.get("implementation_status") in {"completed", "failed", "cancelled", "merged"}
        )
        wrote_initial = False
        if not is_terminal and read_state(state_dir, job_id) is None:
            save_snapshot("researching")
            wrote_initial = True

        target = self._target(job, repo)
        target_work = target.work
        target.init()
        if open_pr:
            job.local.setdefault("branch", branch)
        if not job.local.get("base"):
            job.local["base"] = job.meta.get("base_branch") or self.github.repository(repo)["default_branch"]
        base = job.local["base"]
        job.save_local()
        if wrote_initial and base != initial_base:
            save_snapshot("researching")

        if self._recover_autoresearch_publication(job, target, repo, branch, base, state_dir, job_id, save_snapshot):
            return
        if open_pr and not job.local.get("pi_started") and target.remote_head(branch):
            raise wf.WorkflowError("Assignment branch exists without recorded publication intent")

        if job.local.get("pi_started"):
            outcome = self._resume_interrupted_autoresearch(job, target, inbox_dir, job_id, save_snapshot)
        else:
            outcome = self._run_autoresearch_loop(
                job, target, repo, base, inbox_dir, job_id, max_iterations, max_minutes, open_pr, save_snapshot,
            )
        if outcome is None:
            return
        log, best_commit, stop_reason = outcome

        if _still_in_setup(log):
            last_error = log["experiments"][-1].get("diagnostic") if log["experiments"] else None
            fallback = (
                "The time budget expired before a valid baseline was measured."
                if stop_reason == "timeout" else "No valid baseline was measured."
            )
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="benchmark_setup_failed", log=log,
                blocker="The benchmark failed before establishing a baseline.",
                diagnostic_tail=last_error or job.local.get("diagnostic_tail") or fallback,
            )
            return

        try:
            validation.validate_workspace(job, target.work, log)
        except (HarnessError, OSError, ValueError) as error:
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="invalid_benchmark", log=log,
                blocker="The search did not preserve the reviewed benchmark.", diagnostic_tail=str(error),
            )
            return
        if log["metric"]["best"] == log["metric"]["baseline"]:
            best_commit = None
        if not best_commit:
            self._no_improvement(job, save_snapshot, log)
            return

        with tempfile.TemporaryDirectory(prefix="arondir-verify-", dir="/tmp") as directory:
            baseline = Path(directory) / "baseline"
            try:
                target.export_index(baseline)
                target.reset_work_commit(best_commit)
                diff = target.stage_autoresearch()
            except TargetGitError as error:
                self._fail_autoresearch(
                    job, save_snapshot, stop_reason="error", blocker="Failed to stage winning autoresearch commit",
                    log=log, diagnostic_tail=str(error),
                )
                raise

            self._verify_and_publish_autoresearch(
                job, target, repo, branch if open_pr else None, base, job_id, log, diff, stop_reason, save_snapshot, baseline,
            )

    def _assert_autoresearch_maintenance(self, job):
        _, inbox = self._autoresearch_state_dirs()
        if self._is_autoresearch_cancelled(job, inbox, self._autoresearch_job_id(job)):
            raise _MaintenanceCancelled
        if self._is_mcp(job) and not self._mcp_authorized(job):
            raise _MaintenanceRevoked

    def _check_autoresearch_pull(self, job, pull):
        """Only maintain the published experiment, including an interrupted push of its next revision."""
        pending = job.local.get("pending") or {}
        branch = job.local.get("branch")
        known = {job.local.get("head")}
        if pending.get("kind") == "push":
            if pending.get("branch") != branch or pending.get("previous") not in known:
                raise _wf().WorkflowError("Pending maintenance push differs from the owned experiment branch")
            known.add(pending.get("head"))
        head = pull.get("head") or {}
        base = pull.get("base") or {}
        repo = self._repo(job).casefold()
        if (pull.get("state") != "open" or pull.get("html_url") != job.meta["implementation_pr"]
                or not branch or head.get("ref") != branch or base.get("ref") != job.local.get("base")
                or (head.get("repo") or {}).get("full_name", "").casefold() != repo
                or (pull.get("user") or {}).get("login", "").casefold() != self.actor.casefold()
                or self._pull_head(pull) not in known):
            raise _wf().WorkflowError("Maintenance target is not the owned autoresearch branch")

    def _monitor_autoresearch_pr(self, job):
        repo = self._repo(job)
        state_dir, _ = self._autoresearch_state_dirs()
        job_id = self._autoresearch_job_id(job)
        try:
            self._assert_current(job)
            self._maintain(job)
        except _MaintenanceCancelled:
            job.update(status="cancelled", implementation_status="cancelled", blocker=None)
            self._event(job, "cancelled", stop_reason="cancelled")
        except _MaintenanceRevoked:
            self._event(job, "waiting", reason="MCP session is no longer authorized")
            return

        stage = job.meta.get("implementation_status")
        # A closed-unmerged PR is terminal for the job (completed/pr_closed);
        # keep the experiment snapshot on its historical blocked status.
        status = {"merged": "completed", "cancelled": "cancelled", "blocked": "blocked",
                  "pr_closed": "blocked"}.get(stage, "pr_open")
        reason = stage
        self._sync_autoresearch_pr_state(
            state_dir, job, job_id, repo, status=status, pr_url=job.meta["implementation_pr"],
            head=job.local.get("head"), branch=job.local.get("branch"),
            stop_reason_default=reason if status != "pr_open" else None,
            finished_at=(job.meta.get("merged_at") or self._utc_now()) if status != "pr_open" else None,
            merged_at=job.meta.get("merged_at"),
        )
