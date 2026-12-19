"""Volume-isolated dashboard view and secret-free JSON API for Arondir."""
import json
import re
import secrets
from collections.abc import Iterable
from pathlib import Path

from . import ui
from .dashboard_autoresearch import (
    AutoresearchDashboardMixin,
    _HttpError,
    escape,
    normalize_allowed_hosts,
)
from .ui import icon, page_heading, render_page, section_heading, status_pill

RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
_RUN_ROUTE = re.compile(r"/runs/([0-9a-f]{32})")

STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
CSP_HEADER = STRICT_CSP
STYLE = ui.STYLE
FIELDS = ("repo", "job", "stage", "outcome", "issue", "pr", "blocker", "next", "success")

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


def _page_shell(
    title: str,
    body_html: str,
    *,
    refresh_seconds: int = 15,
    active_nav: str = "activity",
    show_nav: bool = False,
    nav_links=None,
    show_logout: bool = False,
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
        show_logout=show_logout,
    )


def render(logs, route, *, autoresearch_nav: bool = False, nav_links=None, show_logout: bool = False):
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

    rows = []
    counts = {"Finished": 0, "Attention": 0}
    if selected:
        title = "Run timeline"
        for event in reversed(runs[0][1]):
            details = "".join(
                f"<div><dt>{key}</dt><dd>{escape(event[key])}</dd></div>"
                for key in FIELDS if event.get(key) not in (None, "")
            )
            rows.append(
                f'<article><time>{escape(event.get("time", ""))}</time>'
                f'<strong>{escape(event.get("event", "Event"))}</strong><dl class="ui-kv">{details}</dl></article>'
            )
        meta_html = f'<span class="mono">{selected[1]}</span><span>{len(rows)} events</span>'
        heading = page_heading(title, back=("/", "All runs"), meta_html=meta_html)
        content = "".join(rows) or '<p class="ui-empty">No run events yet.</p>'
        body = (
            f"{heading}"
            f'<section>{section_heading("Latest events", count=len(rows))}'
            f'<div class="ui-card ui-timeline">{content}</div></section>'
        )
    else:
        title = "Worker activity"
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
            if any(
                e.get("event") in ("job.failed", "run.failed") or e.get("blocker") or e.get("success") is False
                for e in events
            ):
                status, color, mark_cls = "Attention", "attention", "ui-mark ui-mark-danger"
            elif latest.get("event") == "run.finished":
                status, color, mark_cls = "Finished", "", "ui-mark"
            else:
                status, color, mark_cls = "No finish recorded", "open", "ui-mark ui-mark-info"
            if status in counts:
                counts[status] += 1
            command = latest.get("command", "")
            label = {"run": "Assignment run", "monitor": "PR monitor"}.get(command, "Worker run")
            row_icon = "pull" if command == "monitor" else "activity"
            meta_parts = [
                f"<span>{escape(value)}</span>"
                for value in (context.get("repo"), context.get("stage") or context.get("event"), run_id[:8])
                if value
            ]
            meta_spans = "".join(meta_parts)
            rows.append(
                f'<a class="ui-row ui-list-row" href="/runs/{run_id}">'
                f'<span class="{mark_cls}">{icon(row_icon)}</span>'
                f'<span class="ui-info"><span class="ui-title">{label}</span>'
                f'<span class="ui-meta">{meta_spans}</span></span>'
                f'<span class="ui-side">{status_pill(status, color)}'
                f'<time>{escape(latest.get("time", ""))}</time></span></a>'
            )
        attn_cls = " ui-stat-danger" if counts["Attention"] else " ui-stat-warn"
        summary = (
            '<div class="ui-stats">'
            f'<div class="ui-stat"><strong>{len(runs)}</strong><span>Recent runs</span></div>'
            f'<div class="ui-stat"><strong>{counts["Finished"]}</strong><span>Finished</span></div>'
            f'<div class="ui-stat{attn_cls}"><strong>{counts["Attention"]}</strong><span>Need attention</span></div>'
            "</div>"
        )
        meta_html = f'{icon("delayed")}<span>Auto-refreshes every 15s</span><span>Showing latest {len(runs)} runs</span>'
        heading = page_heading(title, landscape="activity", meta_html=meta_html)
        refresh_link = f'<a href="/" class="ui-refresh">{icon("refresh")}Refresh</a>'
        content = "".join(rows) or '<p class="ui-empty">No run events yet.</p>'
        body = (
            f"{heading}{summary}"
            f'<section>{section_heading("Run history", count=len(runs), action_html=refresh_link)}'
            f'<div class="ui-card">{content}</div></section>'
        )
    return _page_shell(
        title,
        body,
        refresh_seconds=15,
        active_nav="activity",
        show_nav=autoresearch_nav,
        nav_links=nav_links,
        show_logout=show_logout,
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
        active_nav: str = "activity",
        show_nav: bool = False,
    ) -> str:
        return _page_shell(
            title,
            body_html,
            refresh_seconds=refresh_seconds,
            active_nav=active_nav,
            show_nav=show_nav,
            nav_links=self.nav_links,
            show_logout=self._show_logout,
        )

    def handle_get(self, route: str, headers) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        if route == "/" or _RUN_ROUTE.fullmatch(route):
            page = render(
                self.logs_dir,
                route,
                autoresearch_nav=self.autoresearch_enabled,
                nav_links=self.nav_links,
                show_logout=self._show_logout,
            )
            if page is None:
                raise _HttpError(404, "Not found")
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), []

        return self._handle_autoresearch_get(route, headers)

    def handle_post(self, route: str, headers, rfile) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        return self._handle_autoresearch_post(route, headers, rfile)


def main():
    """Compatibility entry point. All HTTP requests go through the same ASGI app."""
    from .web import main as web_main

    web_main()


if __name__ == "__main__":
    main()
