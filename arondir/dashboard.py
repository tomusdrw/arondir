"""Volume-isolated dashboard view and secret-free JSON API for Arondir."""
import json
import re
import secrets
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlencode

from . import dashboard_chat, dashboard_queue, dashboard_reviews, run_diagnostics, ui
from .dashboard_autoresearch import (
    AutoresearchDashboardMixin,
    _HttpError,
    escape,
    normalize_allowed_hosts,
    run_summary,
)
from .dashboard_runs import HISTORY_SIZE, Run, RunIndex, read_run, safe_event_fields
from .dashboard_session import run_session
from .dashboard_timeline import run_overview
from .ui import format_time, icon, render_page, section_heading, status_pill

_RUN_ROUTE = re.compile(r"/runs/([0-9a-f]{32})")

STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
CSP_HEADER = STRICT_CSP
STYLE = ui.STYLE
_EVENT_FIELDS = ("outcome", "success", "blocker", "next")
_AGENT_FIELDS = ("tool", "tool_status", "stop_reason", "duration_ms", "is_error")
_CONTEXT_FIELDS = ("stage", "repo", "pr", "issue", "job")

def _log_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    text = " ".join(str(value).split())
    return json.dumps(text, ensure_ascii=False) if re.search(r'[ "\\=]', text) else text


def _event_line(event: dict, previous: dict) -> str:
    # Private traces contain more fields than the dashboard may display.
    name = event.get("event") or "event"
    pairs: list[tuple[str, object]] = []
    keys = _EVENT_FIELDS
    if name in ("pi_event", "harness_event"):
        if event.get("kind"):
            name = f'{name.removesuffix("_event")}.{event["kind"]}'
        keys = _AGENT_FIELDS + keys
    else:
        pairs.extend(safe_event_fields(event, volatile=True))
    keys += tuple(key for key in _CONTEXT_FIELDS if event.get(key) != previous.get(key))
    pairs.extend((key, event[key]) for key in keys if event.get(key) not in (None, ""))
    fields = "  ".join(f"{key}={_log_value(val)}" for key, val in pairs)
    raw_time = event.get("time")
    stamp = format_time(
        " ".join(raw_time.split()) if isinstance(raw_time, str) else "",
        clock=True, milliseconds=True, empty="--:--:--.--- ",
    )
    line = f"{_log_value(name):<23}  {fields}".rstrip()
    return f"{stamp}  {escape(line)}"


def _event_log(events: list[dict], *, has_session: bool, refreshing: bool, expanded: bool) -> str:
    if not events:
        return "" if has_session else '<div class="ui-empty-plain">No run events yet.</div>'
    label = f'<span class="event-log-label">Latest events {ui.count_badge(len(events))}</span>'
    if has_session and refreshing:
        return (
            f'<a data-refresh class="diag-box event-log-link" href="?paused=1&amp;open=event-log#event-log">{label}'
            '<span>Pause updates &amp; view log</span></a>'
        )
    lines = []
    previous = {}
    for event in reversed(events):
        lines.append(_event_line(event, previous))
        previous = event
    content = "\n".join(lines)
    open_attr = " open" if expanded else ""
    return (
        f'<details class="diag-box"{open_attr}><summary>{label}</summary>'
        '<pre class="diag event-log" id="event-log" tabindex="0" role="region" aria-label="Worker event log">'
        f'{content}</pre></details>'
    )


def _page_shell(
    title: str,
    body_html: str,
    *,
    refresh_seconds: int = 15,
    fragment: bool = False,
    nav_links=None,
    show_logout: bool = False,
    logout_csrf: str = "",
) -> str:
    return render_page(
        title,
        body_html,
        nav_links=ui.primary_links() if nav_links is None else nav_links,
        active_href="/",
        refresh_seconds=refresh_seconds,
        fragment=fragment,
        show_logout=show_logout,
        logout_csrf=logout_csrf,
    )


_RUN_ICONS = {
    "implementation": "terminal", "pr_review": "reviewing", "pr_maintenance": "pull", "autoresearch": "flask",
    "PR monitor": "pull", "Queue scan": "delayed", "Review scan": "reviewing", "Task dispatch": "branch",
}


def _enrich_run_source(run, *, inbox=None, allowed=(), review_state=None):
    if run.source_url:
        return
    if inbox and run.job_id:
        run.set_source(dashboard_queue.run_source_url(inbox, allowed, run))
    if not run.source_url and review_state:
        run.set_source(dashboard_reviews.run_review_pr(review_state, run))


def _run_row(run, queue, token, action_url, state_dir):
    kind = run.check or ui.humanize_label(run.kind) or "Assignment"
    repo = f"{run.repo} {run.ref}".strip()
    experiment = run_summary(state_dir, run) if run.repo else None
    goal, progress = experiment or ("", "")
    title = run.title or (dashboard_queue.run_title(queue.inbox, queue.allowed, run) if queue else "")
    title = title or goal or repo or kind
    stage = progress or run.progress or ui.humanize_label(run.stage)
    meta = [repo if title != repo else "", kind if title != kind else "", stage if stage != kind else ""]
    if run.active and run.slot and not run.slot.ref and run.command in ("reviews", "review-events"):
        # An automatic review occupies a slot without a queue ref, so it can
        # share a PR with a separate queued MCP job. Label its origin.
        meta.append("Automatic review")
    labels = "".join(f"<span>{escape(value)}</span>" for value in meta if value)
    if run.source_url:
        labels += (
            f'<span><a class="ui-row-action ui-source-link" href="{escape(run.source_url)}" '
            f'rel="noopener noreferrer">{escape(run.source_label)} #{escape(run.source_number)} '
            f'{icon("external")}</a></span>'
        )
    if run.active and run.updated:
        labels += f'<span>{format_time(run.updated)}</span>'
    if run.failed_attempts > 1:
        labels += f'<span class="run-repeats">Failed {run.failed_attempts} times</span>'
    href = f"/runs/{run.id}"
    link = "Live log" if run.session else "View run"
    log_link = ""
    if experiment:
        log_link = f'<a class="ui-row-action" href="{href}">{link}</a>'
        href, link = f"/autoresearch/{run.research}", "Results"
    else:
        labels += f'<span class="mono" title="{run.id}">{run.id[:8]}</span>'
    glyph = _RUN_ICONS.get(run.check or run.kind, "activity")
    mark = f'<span class="{run.mark}">{icon(glyph)}</span>'
    row_detail = run.blocker or (run.failure_summary if run.status == "Attention" else "")
    detail = f'<span class="ui-row-detail">{escape(row_detail)}</span>' if row_detail else ""
    if run.active:
        controls = dashboard_queue.controls(queue, run.slot, token, action_url=action_url) if run.slot else ""
        if run.attention:
            labels += status_pill(run.status, run.color)
        row_class = "queue-row queue-live"
        side = (
            f'<div class="queue-actions"><span class="run-link" aria-hidden="true">{link} {icon("arrow")}</span>'
            f'{log_link}{controls}</div>'
        )
    else:
        row_class = "ui-row-nav"
        labels += log_link
        side = (
            f'<span class="ui-side">{status_pill(run.status, run.color)}{format_time(run.updated)}</span>'
            f'{icon("chevron-right", cls="ui-icon ui-row-chevron")}'
        )
    return (
        f'<div class="ui-row ui-list-row ui-row-link {row_class}" id="run-{run.id}">{mark}'
        f'<div class="ui-info"><a class="ui-title" href="{href}" '
        f'aria-label="{link} for {escape(title)}">{escape(title)}</a>'
        f'<div class="ui-meta">{labels}</div></div>{side}{detail}</div>'
    )


def _filters(route, view, counts):
    links = []
    for key, count in counts.items():
        href = f"{route}?view={key}" if key else route
        current = ' aria-current="true"' if key == view else ""
        alert = ' class="has-alerts"' if key == "attention" and count else ""
        label = key.capitalize() if key else "All statuses"
        links.append(
            f'<a data-refresh data-refresh-page id="filter-{key or "all"}" href="{href}"{current}{alert}>'
            f'{label}{ui.count_badge(count)}</a>'
        )
    selected = view.capitalize() if view else "All statuses"
    return (
        '<details class="run-filters">'
        f'<summary aria-label="Filter by status, {selected}">{icon("filter")}<span>{selected}</span>{icon("down")}</summary>'
        f'<nav aria-label="Filter by status">{"".join(links)}</nav></details>'
    )


def overview(logs, route, index, query, *, inbox=None, token="", navigation=ui.TaskNavigation(),
             state_dir=None, review_success=0, config=False, error="", review_state=None):
    monitoring = route == "/monitoring"
    title = "Monitoring" if monitoring else "Tasks"
    queue = git = None
    if inbox:
        try:
            queue = dashboard_queue.Queue(inbox, research=navigation.research)
            if not monitoring and queue.git_enabled:
                git = dashboard_queue.Queue(inbox, research=False, git=True)
        except (OSError, ValueError):
            if route == "/queue":
                raise
            error = "Queue state unavailable. Run logs are still available."
        if review_state is None:
            try:
                review_state = dashboard_reviews.snapshot(inbox.public_state_dir)
            except (OSError, ValueError):
                review_state = {}

    running, history, failures = index.latest(
        logs, monitoring=monitoring, queue=queue, review_success=review_success,
    )
    beta_items = []
    if inbox and queue and not monitoring:
        try:
            beta_items = dashboard_queue.staged_beta_issues(inbox, queue.allowed)
        except (OSError, ValueError):
            beta_items = []
    limited = len(history) == HISTORY_SIZE
    queues = [q for q in (queue, git) if q and q.waiting and not monitoring]
    waiting = sum(len(q.waiting) for q in queues)
    counts = {"": len(running) + len(beta_items) + waiting + len(history), "running": len(running)}
    if queue and not monitoring:
        counts["waiting"] = waiting + len(beta_items)
    counts["finished"] = sum(run.status == "Finished" for run in history)
    counts["attention"] = sum(run.attention for run in running + history)
    view = query.get("view", "")
    if view not in counts:
        view = ""
    params = {"view": view} if view else {}
    action_params = {"monitoring": "1", **params} if monitoring else params.copy()
    action_url = "/queue" + ("?" + urlencode(action_params) if action_params else "")
    after, focus = query.get("after", ""), query.get("focus", "")
    if not monitoring and (after or focus):
        params.update({"after": after} if after else {"focus": focus})
    refresh = ui.refresh_link(route + ("?" + urlencode(params) if params else ""), title="Auto-refreshes every 15s")
    if monitoring:
        meta = f'{icon("watching")}<span>PR checks, review scans and queue polls</span>'
    elif queue:
        meta = dashboard_queue.worker_status(queue, config)
    else:
        meta = f'{icon("activity")}<span>Worker run logs</span>'
    body = navigation.heading(
        "/monitoring" if monitoring else "/",
        meta_html=f'{meta}<span class="run-refresh">{refresh}</span>',
        tools=_filters(route, view, counts),
    )
    if inbox:
        body += dashboard_queue.notice_html(query.get("updated"), error)
    if not monitoring and not view and navigation.pending:
        n = navigation.pending
        message = "1 review request needs approval" if n == 1 else f"{n} review requests need approval"
        body += (
            f'<a class="task-notice" href="/reviews#approvals">{icon("shield")}{message}'
            f'<span>View requests</span>{icon("arrow")}</a>'
        )
    if not monitoring and not view and failures:
        message = f"{next(iter(failures))} failed" if len(failures) == 1 else f"{len(failures)} monitoring checks failed"
        body += (
            f'<a class="task-notice failure" href="/monitoring?view=attention">{icon("blocked")}{message}'
            f'<span>View checks</span>{icon("arrow")}</a>'
        )

    def section(anchor, heading, runs):
        for run in runs:
            _enrich_run_source(
                run,
                inbox=queue.inbox if queue else None,
                allowed=queue.allowed if queue else (),
                review_state=review_state,
            )
        rows = "".join(_run_row(run, queue, token, action_url, state_dir) for run in runs)
        hint = ""
        if anchor == "history" and limited:
            hint = f'<span class="history-limit">Latest {HISTORY_SIZE} runs</span>'
        return (f'<section id="{anchor}">{section_heading(heading, count=len(runs), action_html=hint)}'
                f'<div class="ui-card">{rows}</div></section>')

    if view == "attention":
        running = [run for run in running if run.attention]
        history = [run for run in history if run.attention]
    if view == "finished":
        history = [run for run in history if run.status == "Finished"]
    if not counts[view]:
        if not view and not monitoring and queue and queue.can_submit:
            return title, body + (
                f'<div class="ui-card task-empty"><span class="ui-mark">{icon("chat")}</span>'
                '<div><strong>No tasks yet</strong><p><a href="/chat">Open Chat</a> to plan your work '
                'or attach a specification.</p></div></div>'
            )
        empty = {
            "running": "No checks running." if monitoring else "No tasks running.",
            "waiting": "No tasks waiting.",
            "finished": "No finished runs in recent history.",
            "attention": "No recent runs need attention.",
            "": "No checks recorded yet." if monitoring else "No run events yet.",
        }
        return title, body + f'<div class="ui-card ui-empty">{empty[view]}</div>'
    if running and view in ("", "running", "attention"):
        body += section("running", "Running", running)
    if beta_items and view in ("", "waiting"):
        body += dashboard_queue.staged_beta_section(beta_items)
    if view in ("", "waiting"):
        for q in queues:
            body += dashboard_queue.waiting_section(
                q, token, route=route, view=view, after=after, focus=focus, action_url=action_url,
            )
    if history and view in ("", "finished", "attention"):
        body += section("history", "Check history" if monitoring else "Run history", history)
    return title, body


def render(
    logs,
    route,
    *,
    autoresearch_nav: bool = False,
    nav_links=None,
    show_logout: bool = False,
    logout_csrf: str = "",
    paused: bool = False,
    before: int | None = None,
    open_target: str = "",
    fragment: bool = False,
    run_index=None,
    inbox_client=None,
    state_dir=None,
    query=None,
    diagnosis_token="",
    error: str = "",
):
    selected = _RUN_ROUTE.fullmatch(route)
    refresh_seconds = 15
    if selected:
        run_events = read_run(logs, selected[1])
        if run_events is None:
            return None
        slot, command, caps, allowed, review_state = None, "", {}, [], {}
        if inbox_client:
            try:
                caps = inbox_client.capabilities()
                allowed = caps.get("allowed_repos", [])
                worker_command, slots = dashboard_queue.running_slots(inbox_client, allowed)
                slot = next((entry for entry in slots if entry.run == selected[1]), None)
                if slot:
                    command = worker_command
            except (OSError, ValueError):
                pass  # Worker projections are optional. The trace is still readable.
            try:
                review_state = dashboard_reviews.snapshot(inbox_client.public_state_dir)
            except (OSError, ValueError):
                pass
        run = Run(logs, selected[1], run_events, slot=slot, command=command)
        _enrich_run_source(run, inbox=inbox_client, allowed=allowed, review_state=review_state)
        active = run.active
        session = run_session(logs, selected[1], active=active, paused=paused, before=before, open_target=open_target)
        if error or paused or before or run.terminal or (not active and run.status == "Attention"):
            refresh_seconds = 0
        elif session:
            refresh_seconds = 2 if active else 0
        title = "Run timeline"
        task_title = dashboard_queue.run_title(inbox_client, allowed, run) if inbox_client else ""
        failure = run_diagnostics.failure_for(logs, state_dir, run)
        advice = run_diagnostics.diagnosis(inbox_client, caps, run, failure)
        if not error and advice.get("status") == "pending" and not paused and not before:
            refresh_seconds = 2
        index = run_index or RunIndex()
        attempts, failed_attempts = index.related_attempts(logs, run)
        heading = run_overview(
            run, run_events, title=task_title, experiment=run_summary(state_dir, run) if autoresearch_nav else None,
            has_session=bool(session), failure=failure, advice=advice, token=diagnosis_token, error=error,
            attempts=attempts, failed_attempts=failed_attempts,
        )
        log = _event_log(
            run_events, has_session=bool(session), refreshing=active and bool(refresh_seconds),
            expanded=open_target == "event-log",
        )
        body = f"{heading}{session}{log}"
    elif route in ("/", "/monitoring"):
        title, body = overview(logs, route, run_index or RunIndex(), query or {},
                               navigation=ui.TaskNavigation(research=autoresearch_nav))
    else:
        return None
    return _page_shell(
        title,
        body,
        refresh_seconds=refresh_seconds,
        fragment=fragment,
        nav_links=nav_links,
        show_logout=show_logout,
        logout_csrf=logout_csrf,
    )


class DashboardApp(AutoresearchDashboardMixin):
    """Route handler for worker logs and volume-isolated autoresearch UI/API."""

    def __init__(
        self,
        logs: Path,
        state: Path | None = None,
        meta: Path | None = None,
        inbox: Path | None = None,
        *,
        inbox_client=None,
        allowed_hosts: Iterable[str] | None = None,
        nav_links=None,
        show_logout: bool = False,
    ):
        self.logs_dir = Path(logs)
        self.run_index = RunIndex()
        self.state_dir = Path(state) if state is not None else None
        self.meta_dir = Path(meta) if meta is not None else None
        self.inbox_dir = Path(inbox) if inbox is not None else None
        self.allowed_hosts = normalize_allowed_hosts(allowed_hosts)
        self.nav_links = nav_links
        self.inbox_client = inbox_client
        self._show_logout = show_logout
        self._csrf_key = secrets.token_bytes(32)

    def _review_state(self):
        if self.inbox_client:
            try:
                return dashboard_reviews.snapshot(self.inbox_client.public_state_dir)
            except (OSError, ValueError):
                pass  # Failure of one projection must not hide unrelated tasks.
        return {}

    def task_navigation(self, review_state=None):
        pending, caps = None, {}
        if self.inbox_client:
            try:
                caps = self.inbox_client.capabilities()
            except (OSError, ValueError):
                pass  # Keep the read-only tabs usable without a worker policy.
            pending = dashboard_reviews.pending_count(self._review_state() if review_state is None else review_state)
        direct = self.write_enabled and self._load_meta().get("enabled") is True
        return ui.TaskNavigation(
            pending=pending, research=self.autoresearch_enabled,
            choices=dashboard_chat.task_choices(caps, direct_research=direct),
        )

    def overview(self, route, query, *, token, config, error):
        reviews = self._review_state()
        return overview(
            self.logs_dir, route, self.run_index, query, inbox=self.inbox_client, token=token,
            navigation=self.task_navigation(reviews), state_dir=self.state_dir, config=config, error=error,
            review_success=dashboard_reviews.last_success(reviews), review_state=reviews,
        )

    def _page_shell(
        self,
        title: str,
        body_html: str,
        *,
        refresh_seconds: int = 15,
        fragment: bool = False,
        logout_csrf: str = "",
    ) -> str:
        return _page_shell(
            title,
            body_html,
            refresh_seconds=refresh_seconds,
            fragment=fragment,
            nav_links=self.nav_links,
            show_logout=self._show_logout,
            logout_csrf=logout_csrf,
        )

    def handle_get(
        self,
        route: str,
        headers,
        *,
        logout_csrf: str = "",
        query=None,
        fragment: bool = False,
    ) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        if route in ("/", "/monitoring") or _RUN_ROUTE.fullmatch(route):
            query = query or {}
            cursor = query.get("before", "")
            token, cookie = ("", "")
            if self.inbox_client and _RUN_ROUTE.fullmatch(route):
                token, cookie = self._resolve_page_csrf(headers)
            page = render(
                self.logs_dir,
                route,
                run_index=self.run_index,
                inbox_client=self.inbox_client,
                state_dir=self.state_dir,
                query=query,
                autoresearch_nav=self.autoresearch_enabled,
                nav_links=self.nav_links,
                show_logout=self._show_logout,
                logout_csrf=logout_csrf,
                paused=query.get("paused") == "1",
                before=int(cursor) if re.fullmatch(r"[1-9][0-9]{0,17}", cursor) else None,
                open_target=query.get("open", ""),
                fragment=fragment,
                diagnosis_token=token,
            )
            if page is None:
                raise _HttpError(404, "Not found")
            extra = [("Set-Cookie", cookie)] if cookie else []
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), extra

        return self._handle_autoresearch_get(route, headers, logout_csrf=logout_csrf, fragment=fragment)

    def handle_post(
        self, route: str, headers, rfile, *, logout_csrf: str = "",
    ) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        if self.inbox_client and (match := _RUN_ROUTE.fullmatch(route)):
            form = self._parse_html_form_post(headers, rfile)
            if set(form) != {"_csrf", "action"} or form["action"] != ["diagnose"]:
                raise _HttpError(400, "Invalid diagnosis request")
            try:
                run_diagnostics.enqueue(self.inbox_client, self.state_dir, match[1])
            except ValueError as exc:
                token, cookie = self._resolve_page_csrf(headers)
                page = render(
                    self.logs_dir,
                    route,
                    run_index=self.run_index,
                    inbox_client=self.inbox_client,
                    state_dir=self.state_dir,
                    autoresearch_nav=self.autoresearch_enabled,
                    nav_links=self.nav_links,
                    show_logout=self._show_logout,
                    logout_csrf=logout_csrf,
                    diagnosis_token=token,
                    error=str(exc),
                )
                if page is None:
                    raise _HttpError(409, str(exc)) from exc
                return 409, "text/html; charset=utf-8", page.encode("utf-8"), [("Set-Cookie", cookie)]
            return 303, "text/plain", b"", [("Location", f"{route}#diagnosis")]
        return self._handle_autoresearch_post(route, headers, rfile, logout_csrf=logout_csrf)


def main():
    """Compatibility entry point. All HTTP requests go through the same ASGI app."""
    from .web import main as web_main

    web_main()


if __name__ == "__main__":
    main()
