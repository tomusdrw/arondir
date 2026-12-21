"""Volume-isolated dashboard view and secret-free JSON API for Arondir."""
import json
import re
import secrets
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlencode

from . import dashboard_queue, ui
from .autoresearch_store import JOB_ID_RE
from .dashboard_autoresearch import (
    AutoresearchDashboardMixin,
    _HttpError,
    escape,
    normalize_allowed_hosts,
)
from .dashboard_runs import HISTORY_SIZE, Run, RunIndex, read_run
from .dashboard_session import run_session
from .ui import format_time, icon, page_heading, render_page, section_heading, status_pill

_RUN_ROUTE = re.compile(r"/runs/([0-9a-f]{32})")

STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
CSP_HEADER = STRICT_CSP
STYLE = ui.STYLE
_EVENT_FIELDS = ("outcome", "success", "blocker", "next", "issue", "pr")
_AGENT_FIELDS = ("tool", "tool_status", "stop_reason", "duration_ms", "is_error")
_CONTEXT_FIELDS = ("stage", "repo", "job")

_NAV_HREF = {
    "tasks": "/",
    "monitoring": "/monitoring",
    "reviews": "/reviews",
    "autoresearch": "/autoresearch",
    "mcp": "/mcp/sessions",
}


def _log_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    text = " ".join(str(value).split())
    return json.dumps(text, ensure_ascii=False) if re.search(r'[ "\\=]', text) else text


def _event_line(event: dict, previous: dict) -> str:
    # Private traces contain more fields than the dashboard may display.
    name = event.get("event") or "event"
    keys = _EVENT_FIELDS
    if name in ("pi_event", "harness_event"):
        if event.get("kind"):
            name = f'{name.removesuffix("_event")}.{event["kind"]}'
        keys = _AGENT_FIELDS + keys
    keys += tuple(key for key in _CONTEXT_FIELDS if event.get(key) != previous.get(key))
    fields = "  ".join(
        f"{key}={_log_value(event[key])}" for key in keys if event.get(key) not in (None, "")
    )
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
    open_attr = " open" if expanded or not has_session else ""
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
    active_nav: str = "tasks",
    show_nav: bool = False,
    nav_links=None,
    show_logout: bool = False,
    logout_csrf: str = "",
) -> str:
    links = nav_links
    if links is None:
        links = list(ui.RUN_TABS)
        if show_nav:
            links.append(("Autoresearch", "/autoresearch"))
    return render_page(
        title,
        body_html,
        nav_links=links,
        active_href=_NAV_HREF.get(active_nav, "/"),
        refresh_seconds=refresh_seconds,
        fragment=fragment,
        show_logout=show_logout,
        logout_csrf=logout_csrf,
    )


_RUN_ICONS = {
    "implementation": "terminal", "pr_review": "reviewing", "pr_maintenance": "pull", "autoresearch": "flask",
    "PR monitor": "pull", "Queue scan": "delayed", "Review scan": "reviewing", "Task dispatch": "branch",
}


def _run_row(run, queue, token, action_url):
    kind = run.check or ui.humanize_label(run.kind) or "Assignment"
    repo = f"{run.repo} {run.ref}".strip()
    title = run.title or (queue.run_title(run) if queue else "") or repo or kind
    stage = ui.humanize_label(run.stage)
    meta = [repo if title != repo else "", kind if title != kind else "", stage if stage != kind else ""]
    labels = "".join(f"<span>{escape(value)}</span>" for value in meta if value)
    if run.active and run.updated:
        labels += f'<span>{format_time(run.updated)}</span>'
    labels += f'<span class="mono" title="{run.id}">{run.id[:8]}</span>'
    glyph = _RUN_ICONS.get(run.check or run.kind, "activity")
    mark = f'<span class="{run.mark}">{icon(glyph)}</span>'
    detail = f'<span class="ui-row-detail">{escape(run.blocker)}</span>' if run.blocker else ""
    if run.active:
        controls = dashboard_queue.controls(queue, run.slot, token, action_url=action_url) if run.slot else ""
        link = "Live log" if run.session else "View run"
        if run.attention:
            labels += status_pill(run.status, run.color)
        return (
            f'<div class="ui-row ui-list-row ui-row-link queue-row queue-live" id="run-{run.id}">{mark}'
            f'<div class="ui-info"><a class="ui-title" href="/runs/{run.id}" '
            f'aria-label="{link} for {escape(title)}">{escape(title)}</a>'
            f'<div class="ui-meta">{labels}</div></div>'
            f'<div class="queue-actions"><span class="run-link" aria-hidden="true">{link} {icon("arrow")}</span>'
            f'{controls}</div>'
            f'{detail}</div>'
        )
    return (
        f'<a class="ui-row ui-list-row ui-row-nav" href="/runs/{run.id}" id="run-{run.id}">{mark}'
        f'<span class="ui-info"><span class="ui-title">{escape(title)}</span>'
        f'<span class="ui-meta">{labels}</span></span>'
        f'<span class="ui-side">{status_pill(run.status, run.color)}{format_time(run.updated)}</span>'
        f'{icon("chevron-right", cls="ui-icon ui-row-chevron")}{detail}</a>'
    )


def _filters(route, view, counts):
    links = []
    for key, count in counts.items():
        href = f"{route}?view={key}" if key else route
        current = ' aria-current="true"' if key == view else ""
        alert = ' class="has-alerts"' if key == "attention" and count else ""
        label = key.capitalize() if key else "All"
        links.append(
            f'<a data-refresh data-refresh-page id="filter-{key or "all"}" href="{href}"{current}{alert}>'
            f'{label}{ui.count_badge(count)}</a>'
        )
    return f'<nav class="run-filters" aria-label="Filter by status">{"".join(links)}</nav>'


def overview(logs, route, index, query, *, inbox=None, token="", research=False, config=False, error=""):
    monitoring = route == "/monitoring"
    title = "Monitoring" if monitoring else "Tasks"
    queue = git = None
    if inbox:
        try:
            queue = dashboard_queue.Queue(inbox, research=research)
            if not monitoring and queue.git_enabled:
                git = dashboard_queue.Queue(inbox, research=False, git=True)
        except (OSError, ValueError):
            if route == "/queue":
                raise
            error = "Queue state unavailable. Run logs are still available."

    running, history = index.latest(logs, monitoring=monitoring, queue=queue)
    limited = len(history) == HISTORY_SIZE
    queues = [q for q in (queue, git) if q and q.waiting and not monitoring]
    waiting = sum(len(q.waiting) for q in queues)
    counts = {"": len(running) + waiting + len(history), "running": len(running)}
    if queue and not monitoring:
        counts["waiting"] = waiting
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
    body = page_heading(
        title, landscape="activity" if monitoring else "queue",
        meta_html=f'{meta}<span class="run-refresh">{refresh}</span>',
    )
    if inbox:
        body += dashboard_queue.notice_html(query.get("updated"), error)
    body += _filters(route, view, counts)

    def section(anchor, heading, runs):
        rows = "".join(_run_row(run, queue, token, action_url) for run in runs)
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
                '<div><strong>No tasks yet</strong><p>Describe a task or attach a specification in Chat.</p></div>'
                f'<a href="/chat" class="btn">{icon("plus")}New task</a></div>'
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
    query=None,
):
    selected = _RUN_ROUTE.fullmatch(route)
    monitoring = route == "/monitoring"
    refresh_seconds = 15
    if selected:
        run_events = read_run(logs, selected[1])
        if run_events is None:
            return None
        run = Run(logs, selected[1], run_events)
        monitoring = bool(run.check)
        active = run.active
        session = run_session(logs, selected[1], active=active, paused=paused, before=before, open_target=open_target)
        if paused or before or run.terminal or (not active and run.status == "Attention"):
            refresh_seconds = 0
        elif session:
            refresh_seconds = 2 if active else 0
        title = "Run timeline"
        heading_title = f"{run.repo} {run.ref}".strip() if run.repo else run.check or title
        meta_parts = [
            f'<span class="mono" title="{selected[1]}">{selected[1][:8]}</span>',
            status_pill(run.status, run.color),
        ]
        if autoresearch_nav and JOB_ID_RE.fullmatch(run.research):
            meta_parts.append(f'<a href="/autoresearch/{run.research}">{icon("flask")} View experiments</a>')
        else:
            meta_parts.append(f"<span>{len(run_events)} worker events</span>")
        back = ("/monitoring", "Monitoring") if monitoring else ("/", "All tasks")
        heading = page_heading(heading_title, back=back, meta_html="".join(meta_parts))
        notice = f'<div class="banner notice">{escape(run.blocker)}</div>' if run.blocker else ""
        log = _event_log(
            run_events, has_session=bool(session), refreshing=bool(refresh_seconds), expanded=open_target == "event-log",
        )
        body = f"{heading}{notice}{session}{log}"
    elif route in ("/", "/monitoring"):
        title, body = overview(logs, route, run_index or RunIndex(), query or {})
    else:
        return None
    return _page_shell(
        title,
        body,
        refresh_seconds=refresh_seconds,
        fragment=fragment,
        active_nav="monitoring" if monitoring else "tasks",
        show_nav=autoresearch_nav,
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
        self._show_logout = show_logout
        self._csrf_key = secrets.token_bytes(32)

    def _page_shell(
        self,
        title: str,
        body_html: str,
        *,
        refresh_seconds: int = 15,
        fragment: bool = False,
        active_nav: str = "tasks",
        show_nav: bool = False,
        logout_csrf: str = "",
    ) -> str:
        return _page_shell(
            title,
            body_html,
            refresh_seconds=refresh_seconds,
            fragment=fragment,
            active_nav=active_nav,
            show_nav=show_nav,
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
            page = render(
                self.logs_dir,
                route,
                run_index=self.run_index,
                query=query,
                autoresearch_nav=self.autoresearch_enabled,
                nav_links=self.nav_links,
                show_logout=self._show_logout,
                logout_csrf=logout_csrf,
                paused=query.get("paused") == "1",
                before=int(cursor) if re.fullmatch(r"[1-9][0-9]{0,17}", cursor) else None,
                open_target=query.get("open", ""),
                fragment=fragment,
            )
            if page is None:
                raise _HttpError(404, "Not found")
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), []

        return self._handle_autoresearch_get(route, headers, logout_csrf=logout_csrf, fragment=fragment)

    def handle_post(self, route: str, headers, rfile) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        return self._handle_autoresearch_post(route, headers, rfile)


def main():
    """Compatibility entry point. All HTTP requests go through the same ASGI app."""
    from .web import main as web_main

    web_main()


if __name__ == "__main__":
    main()
