"""Volume-isolated dashboard view and secret-free JSON API for Arondir."""
import json
import re
import secrets
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from . import ui
from .autoresearch_store import JOB_ID_RE
from .dashboard_autoresearch import (
    AutoresearchDashboardMixin,
    _HttpError,
    escape,
    normalize_allowed_hosts,
)
from .dashboard_session import run_session
from .session_log import latest_session_time
from .ui import format_time, icon, page_heading, render_page, section_heading, status_pill

RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
_RUN_ROUTE = re.compile(r"/runs/([0-9a-f]{32})")
_TERMINAL_EVENTS = ("run.finished", "run.failed", "job.failed")

STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
CSP_HEADER = STRICT_CSP
STYLE = ui.STYLE
_EVENT_FIELDS = ("outcome", "success", "blocker", "next", "issue", "pr")
_AGENT_FIELDS = ("tool", "tool_status", "stop_reason", "duration_ms", "is_error")
_CONTEXT_FIELDS = ("stage", "repo", "job")

_NAV_HREF = {
    "activity": "/",
    "reviews": "/reviews",
    "autoresearch": "/autoresearch",
    "mcp": "/mcp/sessions",
}


def recent_events(path):
    # Long-running jobs can have large traces. Drop partial records at both ends.
    with path.open("rb") as stream:
        end = stream.seek(0, 2)
        start = max(0, end - 131072)
        stream.seek(start)
        if start:
            stream.readline(end - start)
        lines = stream.read(131072).splitlines(keepends=True)
    records = []
    for line in lines[-120:]:
        if not line.endswith(b"\n"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict):
            records.append(event)
    return records


def _is_recent_iso(raw: object, *, max_age_seconds: int = 1800) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    text = raw.strip()
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return abs((datetime.now(UTC) - dt.astimezone(UTC)).total_seconds()) <= max_age_seconds


def _run_status(events: list[dict], *, active: bool) -> tuple[str, str, str]:
    latest = events[-1] if events else {}
    if any(
        e.get("event") in ("job.failed", "run.failed") or e.get("blocker") or e.get("success") is False
        for e in events
    ):
        return "Attention", "attention", "ui-mark ui-mark-danger"
    if latest.get("event") == "run.finished":
        return "Finished", "", "ui-mark"
    label = "In progress" if active else "Incomplete"
    return label, "open", "ui-mark ui-mark-info"


def _run_ref(events: list[dict]) -> str:
    for event in reversed(events):
        for key in ("pr", "issue"):
            val = event.get(key)
            if val not in (None, ""):
                text = str(val).strip()
                return text if text.startswith("#") else f"#{text}"
    return ""


def _run_blocker(events: list[dict]):
    return next((e["blocker"] for e in reversed(events) if e.get("blocker")), None)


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
    active_nav: str = "activity",
    show_nav: bool = False,
    nav_links=None,
    show_logout: bool = False,
    logout_csrf: str = "",
) -> str:
    links = nav_links
    if links is None and show_nav:
        links = [("Activity", "/"), ("Autoresearch", "/autoresearch")]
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
):
    selected = _RUN_ROUTE.fullmatch(route)
    if route != "/" and not selected:
        return None
    if selected:
        paths = [logs / f"run-{selected[1]}.jsonl"]
    else:
        entries = []
        for path in logs.iterdir():
            if RUN.fullmatch(path.name) and not path.is_symlink():
                try:
                    entries.append((path.stat().st_mtime_ns, path))
                except FileNotFoundError:
                    continue
        paths = [path for _, path in sorted(entries, reverse=True)[:30]]
    runs = []
    for path in paths:
        if path.is_symlink() or not path.is_file():
            if selected:
                return None
            continue
        try:
            events = recent_events(path)
        except FileNotFoundError:
            if selected:
                return None
            continue
        runs.append((RUN.fullmatch(path.name)[1], events))

    refresh_seconds = 15
    if selected:
        run_events = runs[0][1]
        latest = run_events[-1] if run_events else {}
        terminal = latest.get("event") in _TERMINAL_EVENTS
        active = not terminal and (
            _is_recent_iso(latest.get("time")) or _is_recent_iso(latest_session_time(logs, selected[1]))
        )
        status, color, _ = _run_status(run_events, active=active)
        session = run_session(logs, selected[1], active=active, paused=paused, before=before, open_target=open_target)
        if paused or before or terminal or (not active and status == "Attention"):
            refresh_seconds = 0
        elif session:
            refresh_seconds = 2 if active else 0
        title = "Run timeline"
        repo_name = next((e.get("repo") for e in reversed(run_events) if e.get("repo")), None)
        ref = _run_ref(run_events)
        heading_title = f"{repo_name} {ref}".strip() if repo_name else title
        meta_parts = [
            f'<span class="mono" title="{selected[1]}">{selected[1][:8]}</span>',
            status_pill(status, color),
        ]
        research = next((e.get("research_id") for e in reversed(run_events) if e.get("research_id")), None)
        if autoresearch_nav and isinstance(research, str) and JOB_ID_RE.fullmatch(research):
            meta_parts.append(f'<a href="/autoresearch/{research}">{icon("flask")} View experiments</a>')
        else:
            meta_parts.append(f"<span>{len(run_events)} worker events</span>")
        heading = page_heading(heading_title, back=("/", "All runs"), meta_html="".join(meta_parts))
        blocker = _run_blocker(run_events)
        notice = f'<div class="banner notice">{escape(blocker)}</div>' if blocker else ""
        log = _event_log(
            run_events, has_session=bool(session), refreshing=bool(refresh_seconds), expanded=open_target == "event-log",
        )
        body = f"{heading}{notice}{session}{log}"
    else:
        title = "Worker activity"
        counts = {"Finished": 0, "Attention": 0}
        rows = []
        for run_id, events in runs:
            latest = events[-1] if events else {}
            context = next(
                (
                    e
                    for e in reversed(events)
                    if e.get("stage") or e.get("repo") or e.get("event") in ("queue.idle", "intake.missing", "monitor.selected")
                ),
                {},
            )
            blocker = _run_blocker(events)
            session_time = None if latest.get("event") in _TERMINAL_EVENTS else latest_session_time(logs, run_id)
            updated = latest.get("time")
            if not _is_recent_iso(updated) and _is_recent_iso(session_time):
                updated = session_time
            status, color, mark_cls = _run_status(events, active=_is_recent_iso(updated))
            if status in counts:
                counts[status] += 1
            command = latest.get("command", "")
            kind_label = {"run": "Assignment", "monitor": "PR monitor"}.get(command, "Worker run")
            row_icon = "pull" if command == "monitor" else "activity"
            if status == "In progress" and session_time:
                kind_label = "Live log"
                row_icon = "terminal"
            repo_name = context.get("repo")
            ref = _run_ref(events)
            row_title = f"{repo_name} {ref}".strip() if repo_name else kind_label
            stage_or_event = context.get("stage") or context.get("event")
            meta_values = [
                kind_label if repo_name else None,
                stage_or_event,
                run_id[:8],
            ]
            meta_spans = "".join(f"<span>{escape(value)}</span>" for value in meta_values if value)
            detail_html = f'<span class="ui-row-detail">{escape(blocker)}</span>' if blocker else ""
            chevron = icon("chevron-right", cls="ui-icon ui-row-chevron")
            rows.append(
                f'<a class="ui-row ui-list-row ui-row-nav" href="/runs/{run_id}" id="run-{run_id}">'
                f'<span class="{mark_cls}">{icon(row_icon)}</span>'
                f'<span class="ui-info"><span class="ui-title">{escape(row_title)}</span>'
                f'<span class="ui-meta">{meta_spans}</span></span>'
                f'<span class="ui-side">{status_pill(status, color)}'
                f'{format_time(updated)}</span>{chevron}{detail_html}</a>'
            )
        attn_cls = " ui-stat-danger" if counts["Attention"] else ""
        summary = (
            '<div class="ui-stats">'
            f'<div class="ui-stat"><strong>{len(runs)}</strong><span>Recent runs</span></div>'
            f'<div class="ui-stat"><strong>{counts["Finished"]}</strong><span>Finished</span></div>'
            f'<div class="ui-stat{attn_cls}"><strong>{counts["Attention"]}</strong><span>Need attention</span></div>'
            "</div>"
        )
        meta_html = f'{icon("delayed")}<span>Auto-refreshes every 15s</span><span>Showing latest {len(runs)} runs</span>'
        heading = page_heading(title, landscape="activity", meta_html=meta_html)
        refresh_link = ui.refresh_link("/")
        content = "".join(rows) or '<p class="ui-empty">No run events yet.</p>'
        body = (
            f"{heading}{summary}"
            f'<section>{section_heading("Run history", count=len(runs), action_html=refresh_link)}'
            f'<div class="ui-card">{content}</div></section>'
        )
    return _page_shell(
        title,
        body,
        refresh_seconds=refresh_seconds,
        fragment=fragment,
        active_nav="activity",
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
        active_nav: str = "activity",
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
        if route == "/" or _RUN_ROUTE.fullmatch(route):
            query = query or {}
            cursor = query.get("before", "")
            page = render(
                self.logs_dir,
                route,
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
