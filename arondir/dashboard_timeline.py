"""Readable run details from the same bounded trace as the worker event log."""

from dataclasses import dataclass

from . import ui
from .dashboard_runs import _event_time, describe_failure, review_step_label
from .github import REPO
from .ui import escape, format_duration_ms, format_time, icon, section_heading

_STAGES = {
    "discovering_checks": ("Finding project checks", "Finding checks for this project"),
    "correcting_response": ("Correcting the agent’s reply", "Correcting the format of the agent’s reply"),
    "planning": ("Planning", "Planning the changes"),
    "implementing": ("Implementation", "Working on the changes"),
    "project_setup": ("Project setup", "Setting up the project"),
    "verification": ("Verification", "Checking the changes"),
    "repairing": ("Agent repair", "The agent is working on a failed check"),
    "reviewing": ("Code review", "Reviewing the pull request"),
    "maintaining": ("PR maintenance", "Updating the pull request"),
    "autoresearch": ("Experiments", "Running experiments"),
}
_OUTCOMES = {
    "pr_open": "Pull request is open",
    "merge_ready": "Ready to merge",
    "merged": "Pull request merged",
    "pr_closed": "Pull request closed without merge",
    "reviewed": "Review finished",
    "review_followup": "Review submitted",
    "review_waiting": "Review on hold",
    "awaiting_input": "Waiting for input",
    "cancelled": "Task cancelled",
    "in_beta": "In beta",
    "issue_closed": "Issue closed",
}
_STEP_LIMIT = 10


def _number(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


@dataclass
class _Step:
    stage: str
    time: str | None
    status: int | str | None
    duration: int | None = None
    check: int | None = None
    retry: bool = False
    repair_round: int | None = None
    label: str = ""
    phase_only: bool = False

    @property
    def failed(self):
        return (type(self.status) is int and self.status != 0) or self.status in ("error", "output_limit", "timeout")

    @property
    def title(self):
        if self.label:
            return self.label
        if self.repair_round:
            return f"Repair round {self.repair_round}"
        if self.check:
            return f"Verification check {self.check}"
        return _STAGES[self.stage][0] if self.stage in _STAGES else ui.humanize_label(self.stage)

    def result(self):
        if self.stage == "repairing":
            if self.status == "changed":
                return "Edited files", "ok", "check"
            if self.status == "retry":
                return "Requested a recheck", "muted", "activity"
            if self.status in ("unchanged", "repeated", "unavailable"):
                return "No new fix", "danger", "close"
        if self.status == 0:
            return ("Passed" if self.stage == "verification" else "Done"), "ok", "check"
        if self.status == "running":
            return "Running", "info", "activity"
        if self.status == "started":
            return "Started", "muted", "activity"
        if self.status == "cancelled":
            return "Cancelled", "muted", "close"
        if self.status == "timeout":
            return "Timed out", "danger", "delayed"
        if self.failed:
            return "Failed", "danger", "close"
        return "Recorded", "muted", "activity"


def _steps(events, active):
    """Match sandbox timings to check results without folding retries together."""
    steps = []
    failed_checks = set()
    review_label = ""

    def settle_phase():
        nonlocal review_label
        if steps and steps[-1].phase_only and steps[-1].status == "started":
            steps[-1].status = 0
            review_label = ""

    for event in events:
        name, stage = event.get("event"), event.get("stage")
        if name == "job.finished":
            if stage not in ("failed", "blocked") and not event.get("blocker"):
                settle_phase()
            continue
        if not isinstance(stage, str) or not stage:
            continue
        stamp = event.get("time") if isinstance(event.get("time"), str) else None
        last = steps[-1] if steps and steps[-1].stage == stage else None
        if stage == "repairing":
            # One round can include several sandbox processes for tools and the agent.
            if name in ("workflow", "repair.finished"):
                settle_phase()
                if last and last.status == "started":
                    steps.pop()
                status = event.get("outcome") if name == "repair.finished" else "started"
                steps.append(_Step(stage, stamp, status if isinstance(status, str) else None,
                                   _number(event.get("duration_ms")), repair_round=_number(event.get("repair_round"))))
            continue
        if name == "workflow" and stage == "reviewing":
            step_label = review_step_label(event)
            review_label = step_label
            if event.get("review_phase") in ("preparing", "publishing"):
                if not (last and last.status == "started" and last.label == step_label):
                    settle_phase()
                    steps.append(_Step(stage, stamp, "started", label=step_label, phase_only=True))
            elif step_label:
                if not (last and last.status == "started" and last.label == step_label):
                    settle_phase()
                    steps.append(_Step(stage, stamp, "started", label=step_label))
            elif not last:
                settle_phase()
                steps.append(_Step(stage, stamp, "started"))
            continue
        if name == "sandbox_finished":
            if steps and steps[-1].phase_only and steps[-1].status == "started":
                settle_phase()
                last = steps[-1] if steps and steps[-1].stage == stage else None
            status = event.get("status")
            label = ""
            if last and last.status == "started":
                popped = steps.pop()
                label = popped.label
            if not label and stage == "reviewing":
                label = review_label
            step = _Step(stage, stamp, status if type(status) in (str, int) else None,
                         _number(event.get("duration_ms")), label=label)
            # The runtime check and dependency install are one setup step.
            if stage == "project_setup" and steps and steps[-1].stage == stage and steps[-1].status == 0:
                first = steps.pop()
                if step.duration is not None and first.duration is not None:
                    step.duration += first.duration
                else:
                    step.duration = None
            steps.append(step)
        elif name == "workflow" and stage == "verification" and (number := _number(event.get("check_number"))):
            settle_phase()
            last = steps[-1] if steps and steps[-1].stage == stage else None
            if not last or last.check:
                steps.append(_Step(stage, stamp, None))
            check = steps[-1]
            check.check = number
            check.retry = number in failed_checks
            code = event.get("exit_status")
            if type(code) is int:
                check.status = code
            elif "exit_status" in event and check.status in (None, "started"):
                check.status = "error"
            if check.failed:
                failed_checks.add(number)
        elif name == "sandbox_started":
            settle_phase()
            last = steps[-1] if steps and steps[-1].stage == stage else None
            if not last or last.status != "started":
                steps.append(_Step(stage, stamp, "started", label=review_label if stage == "reviewing" else ""))
        elif name == "workflow" and stage in _STAGES and not last:
            settle_phase()
            steps.append(_Step(stage, stamp, "started"))
    if active and steps and steps[-1].status == "started":
        steps[-1].status = "running"
    return steps


def _attention(run, report, last, failure):
    blocker = str(run.blocker or "")
    if failure and failure.check:
        number, code = failure.check, failure.exit_code
    elif blocker:
        title = "Input needed" if report.get("outcome") == "awaiting_input" else "Task blocked"
        return (title if run.stage != "failed" else "Task failed"), blocker, "", ""
    else:
        info = describe_failure(run.job_events, check=run.check, stage=run.stage, last_step=last)
        if info.detail:
            detail = info.detail
        elif info.error_type:
            if run.stage in _STAGES:
                stage_label = _STAGES[run.stage][0].lower()
            elif run.check:
                stage_label = run.check.lower()
            else:
                stage_label = ui.humanize_label(run.stage).lower() or "execution"
            detail = f"{info.error_type} during {stage_label}."
        else:
            detail = "No error details were recorded in this run trace."
        parts = []
        if info.error_type:
            parts.append(f"<code>{escape(info.error_type)}</code>")
        if info.location:
            parts.append(f'<span class="mono">{escape(info.location)}</span>')
        meta_html = f'<div class="run-error-meta">{"".join(parts)}</div>' if parts else ""
        extra_html = ""
        if info.full_error:
            extra_html += (
                '<div class="check-output"><strong>Error details</strong>'
                f'<pre class="diag" tabindex="0">{escape(info.full_error)}</pre></div>'
            )
        if len(info.frames) >= 2:
            extra_html += (
                f'<details class="error-trace" id="error-trace">'
                f'<summary>Traceback ({len(info.frames)} frames)</summary>'
                f'<pre class="diag" tabindex="0">{escape(chr(10).join(info.frames))}</pre></details>'
            )
        return info.headline, detail, meta_html, extra_html

    retry = last and last.retry and last.check == number
    headline = f"Verification failed on check {number}"
    if retry:
        headline = f"Verification check {number} failed again"
    detail = f"The check returned exit code {code}. " if code is not None else ""
    if not failure.output:
        detail += "No check output was saved. Run the same check locally to see what went wrong."
    return headline, detail.strip(), "", ""


def _result(run, report, steps, failure):
    """Keep the final job outcome separate from individual failed attempts."""
    if run.status == "Attention":
        return _attention(run, report, steps[-1] if steps else None, failure)
    if run.status == "Incomplete":
        return "No final result recorded", "The worker stopped reporting before the run finished.", "", ""
    if run.active:
        if run.stage == "reviewing" and steps and steps[-1].stage == "reviewing" and steps[-1].label:
            return steps[-1].label, "", "", ""
        if run.stage in _STAGES:
            return _STAGES[run.stage][1], "", "", ""
        return ui.humanize_label(run.stage) or "Run in progress", "", "", ""
    outcome = _OUTCOMES.get(run.stage) or _OUTCOMES.get(str(report.get("outcome")))
    if not outcome and run.check:
        outcome = run.stage if run.check in ("PR monitor", "Queue scan") and not run.repo else f"{run.check} finished"
    next_step = report.get("next")
    detail = f"Waiting for {next_step}." if isinstance(next_step, str) and next_step and next_step != "complete" else ""
    return outcome or "Run finished", detail, "", ""


def _step_row(step):
    label, tone, glyph = step.result()
    duration = format_duration_ms(step.duration) if step.duration is not None else ""
    code = ""
    if type(step.status) is int and step.status:
        code = f"<span>Exit code {step.status}</span>"
    retry = '<span class="step-retry">Retry</span>' if step.retry else ""
    return (
        f'<li class="run-step step-{tone}" data-key="{escape(step.time)}-{escape(step.title)}">'
        f'<span class="step-icon">{icon(glyph)}</span>'
        f'<div><strong>{escape(step.title)}</strong>{retry}<div class="step-meta">'
        f'<span>{label}</span>{code}{format_time(step.time, clock=True)}</div></div>'
        f'<span class="step-duration">{duration}</span></li>'
    )


def _facts(run, events, report):
    def fact(glyph, label, value):
        return f'<div><dt>{icon(glyph)}{label}</dt><dd>{value}</dd></div>'

    started = next((e.get("time") for e in events if e.get("event") == "run.started"), None)
    elapsed = _number(events[-1].get("elapsed_ms"))
    if elapsed is None and (start := _event_time(started)) and (end := _event_time(run.updated)) and end >= start:
        elapsed = int((end - start).total_seconds() * 1000)
    facts = ""
    if run.source_url:
        glyph = "pull" if run.source_label == "PR" else "link"
        label = "Pull request" if run.source_label == "PR" else "Issue"
        facts += fact(
            glyph,
            label,
            f'<a class="ui-source-link" href="{escape(run.source_url)}" rel="noopener noreferrer">'
            f'#{escape(run.source_number)} {icon("external")}</a>',
        )
    if elapsed is not None:
        facts += fact("delayed", "Duration" if run.terminal else "Elapsed", format_duration_ms(elapsed))
    if started:
        facts += fact("resume", "Started", format_time(started, clock=True))
    if run.updated:
        facts += fact("calendar", "Ended" if run.terminal else "Last update", format_time(run.updated, clock=True))
    if run.status == "Finished" and (passed := _number(report.get("verified_checks"))):
        facts += fact("check", "Checks passed", passed)
    alert = next(
        (e["event"] for e in reversed(run.job_events)
         if e.get("event") in ("alert.delivered", "alert.failed", "alert.suppressed")),
        "",
    )
    if alert:
        alert_label = {
            "alert.delivered": "Sent",
            "alert.failed": "Delivery failed",
            "alert.suppressed": (
                '<span title="Alert suppressed because this failure was already reported">Already sent</span>'
            ),
        }[alert]
        facts += fact("send", "Email alert", alert_label)
    facts += fact("hash", "Run ID", f'<span class="mono" title="{run.id}">{run.id[:8]}</span>')
    return f'<dl class="run-facts">{facts}</dl>'


def _github_link(run):
    if not REPO.fullmatch(run.repo) or run.repo.split("/")[1] in (".", ".."):
        return ""
    if run.source_url:
        return (
            f'<a href="{escape(run.source_url)}" rel="noopener noreferrer">'
            f'{escape(run.source_label)} #{escape(run.source_number)} {icon("external")}</a>'
        )
    return f'<a href="https://github.com/{escape(run.repo)}" rel="noopener noreferrer">Repository {icon("external")}</a>'


def _diagnosis(run, failure, advice, token):
    output = ""
    if failure and failure.output:
        output = (
            '<div class="check-output"><strong>Check output</strong>'
            f'<pre class="diag" tabindex="0">{escape(failure.output)}</pre></div>'
        )
    status = advice.get("status")
    if not status:
        return output
    is_repo_fix = bool(run.repo)
    prompt_heading = "Suggested prompt" if is_repo_fix else "How to fix"
    copy_label = "Copy prompt" if is_repo_fix else "Copy steps"
    if status == "ready":
        body = (
            f'<h3>{icon("chat")} Agent assessment</h3><p>{escape(advice["assessment"])}</p>'
            f'<div class="fix-prompt"><div class="diagnosis-action"><strong>{prompt_heading}</strong>'
            f'<button data-copy-prompt type="button" class="ui-btn-secondary">{icon("copy")}<span aria-live="polite">{copy_label}</span></button>'
            f'</div><p id="fix-prompt">{escape(advice["prompt"])}</p></div>'
        )
    elif status == "pending":
        body = f'<h3>{icon("activity")} The local agent is reviewing the failure…</h3>'
    elif token:
        label = "Try again" if status == "failed" else "Ask agent"
        if status == "failed":
            hint = "The agent couldn’t finish the analysis. Try again."
        elif is_repo_fix:
            hint = "Get a diagnosis and a fix prompt from the local agent. No changes will be made."
        else:
            hint = "Get a plain-English explanation and fix steps from the local agent. No changes will be made."
        body = (
            f'<form class="diagnosis-action" method="post" action="/runs/{run.id}"><span>{hint}</span>'
            f'<input type="hidden" name="_csrf" value="{escape(token)}">'
            f'<button type="submit" name="action" value="diagnose">{icon("chat")}{label}</button></form>'
        )
    else:
        return output
    return output + f'<div id="diagnosis" aria-live="polite">{body}</div>'


def _attempts(attempts):
    if not attempts:
        return ""
    heading = "Other attempts" if any(a.newer for a in attempts) else "Previous attempts"
    rows = ""
    for idx, item in enumerate(attempts):
        badge = '<span class="step-retry">Latest</span>' if idx == 0 and item.newer else ""
        detail = escape(item.summary) if item.summary else ""
        stamp = format_time(item.updated, clock=True) if item.updated else ""
        rows += (
            f'<a class="run-attempt-row" href="/runs/{item.id}">'
            f'<span class="run-attempt-head"><span class="mono" title="{item.id}">{item.id[:8]}</span>'
            f'{ui.status_pill(item.status, item.color)}{badge}</span>'
            f'<span class="run-attempt-detail">{detail}</span>'
            f'<span class="run-attempt-time">{stamp}</span>'
            f'{icon("chevron-right", cls="ui-icon ui-row-chevron")}</a>'
        )
    return (
        f'<details class="diag-box run-attempts" id="run-attempts">'
        f'<summary><span class="event-log-label">{heading}{ui.count_badge(len(attempts))}</span></summary>'
        f'<div class="run-attempts-list">{rows}</div></details>'
    )


def run_overview(run, events, *, title, experiment, has_session, failure, advice, token, error="",
                 attempts=(), failed_attempts=0):
    kind = run.check or ui.humanize_label(run.kind)
    repo = f"{run.repo} {run.ref}".strip() if run.repo else ""
    heading = title or (experiment and experiment[0]) or repo or kind or "Run timeline"
    meta = ui.status_pill(run.status, run.color)
    if failed_attempts > 1:
        meta += f'<span class="run-repeats">Failed {failed_attempts} times</span>'
    if kind and heading != kind:
        meta += f"<span>{escape(kind)}</span>"
    if run.source_url:
        source_text = repo if (repo and heading != repo) else f"{run.source_label} #{run.source_number}"
        meta += (
            f'<span><a class="ui-source-link" href="{escape(run.source_url)}" rel="noopener noreferrer">'
            f'{escape(source_text)} {icon("external")}</a></span>'
        )
    elif repo and heading != repo:
        meta += f"<span>{escape(repo)}</span>"
    if experiment and experiment[1]:
        meta += f"<span>{escape(experiment[1])}</span>"
    if run.updated:
        meta += f"<span>{format_time(run.updated)}</span>"
    back = ("/monitoring", "Monitoring") if run.check else ("/", "All tasks")
    body = ui.page_heading(heading, back=back, meta_html=meta)
    if error:
        body += f'<div class="banner error" role="alert">{escape(error)}</div>'
    if not events:
        return body

    steps = _steps(run.job_events, run.active)
    report = next((e for e in reversed(run.job_events) if e.get("event") in ("job.finished", "job.failed", "run.failed")), {})
    headline, detail, error_meta, extra_html = _result(run, report, steps, failure)
    repair = next((e for e in reversed(run.job_events) if e.get("event") == "repair.finished"), {})
    if rounds := _number(repair.get("repair_round")):
        count = f"{rounds} repair round{'s' if rounds != 1 else ''}"
        if run.status == "Finished" and run.stage != "cancelled" and _number(report.get("verified_checks")):
            detail = f"All checks passed after {count}. {detail}".strip()
        elif failure and failure.check:
            reason = {
                "unavailable": "The agent couldn’t finish the repair.",
                "unchanged": "The agent made no further changes.",
                "repeated": "The agent returned to a version that had already failed.",
            }.get(str(repair.get("outcome")), f"The check still failed after {count}.")
            detail = f"{detail} {reason}".strip()
    glyph = {"Attention": "blocked", "In progress": "activity", "Incomplete": "delayed"}.get(run.status, "check")
    links = _github_link(run)
    if experiment:
        links += f'<a href="/autoresearch/{run.research}">{icon("flask")} View experiments</a>'
    if has_session:
        links += f'<a href="#session-log">Session log {icon("down")}</a>'
    actions = f'<div class="run-links">{links}</div>' if links else ""
    text = f"<p>{escape(detail)}</p>" if detail else ""
    body += (
        f'<div class="ui-card run-result"><span class="{run.mark}">{icon(glyph)}</span>'
        f'<div role="status">{section_heading(headline)}{text}{error_meta}</div>{actions}'
        f'{extra_html}{_diagnosis(run, failure, advice, token)}</div>'
    )
    timeline = ""
    if steps:
        rows = "".join(_step_row(step) for step in steps[-_STEP_LIMIT:])
        timeline = f'<div>{section_heading("Recent steps")}<ol class="ui-card run-steps">{rows}</ol></div>'
    return (
        f'{body}<section class="run-overview">{timeline}'
        f'<div>{section_heading("Run details")}<div class="ui-card">{_facts(run, events, report)}</div></div></section>'
        f'{_attempts(attempts)}'
    )
