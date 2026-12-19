"""Read-only session views for Activity and Autoresearch."""

from .session_log import read_session
from .ui import escape, format_time, humanize_label, icon, section_heading, status_pill

_PAGE_SIZE = 40
_MARKS = {"message": "chat", "tool": "terminal", "experiment": "flask", "stage": "activity"}
_STATUS = {
    "running": ("Running", "open"),
    "error": ("Failed", "attention"),
    "completed": ("Done", ""),
    "keep": ("Keep", ""),
    "discard": ("Discard", "muted"),
    "crash": ("Crash", "attention"),
    "checks_failed": ("Checks failed", "attention"),
    "interrupted": ("Interrupted", "warn"),
    "cancelled": ("Cancelled", "muted"),
    "timeout": ("Timed out", "attention"),
}


def _entry(row, *, preview, multiple_repos):
    stage = row["stage"]
    agent = "Pi" if stage == "autoresearch" else "OpenCode"
    if stage in ("verification", "project_setup"):
        agent = "Worker"
    mark = _MARKS.get(row["kind"], "activity")
    status = _STATUS.get(row["status"])
    badge = status_pill(*status) if status else ""
    variant = {"attention": " ui-mark-danger", "open": " ui-mark-info", "warn": " ui-mark-warn",
               "muted": " ui-mark-muted"}.get(status[1] if status else "", "")
    meta = [agent, humanize_label(stage)]
    if multiple_repos and row["repo"]:
        meta.append(row["repo"])
    duration = row["duration_ms"]
    if isinstance(duration, (int, float)):
        meta.append(f"{duration / 1000:.1f}s" if duration >= 1000 else f"{duration:.0f}ms")
    parts = "".join(f"<span>{escape(value)}</span>" for value in meta)
    body = row["body"]
    if preview and len(body) > 180:
        body = "…" + body[-180:]
    output = f'<pre class="session-output mono">{escape(body)}</pre>' if body else ""
    return (
        f'<article class="session-entry">'
        f'<span class="ui-mark{variant}">{icon(mark)}</span>'
        f'<div class="ui-info"><strong class="ui-title">{escape(row["title"])}</strong>'
        f'<div class="ui-meta">{parts}</div></div>'
        f'<div class="ui-side">{badge}{format_time(row["time"], clock=True)}</div>'
        f'{output}</article>'
    )


def session_panel(entries, run_id, *, live=False, paused=False, before=None, preview=False):
    if not entries:
        return ""
    link = f"/runs/{run_id}"
    action = ""
    if preview:
        action = f'<a class="ui-refresh" href="{link}">View session log {icon("arrow")}</a>'
    elif before or paused:
        label = "Resume live" if live else "Latest entries"
        action = f'<a class="ui-refresh" href="{link}">{icon("refresh")}{label}</a>'
    elif live:
        action = f'<a class="ui-refresh" href="{link}?paused=1">{icon("pause")}Pause updates</a>'

    heading = "Recent activity" if preview else "Session log"
    if not preview and live and not (before or paused):
        action = status_pill("Live · 2s", icon_name="activity") + action
    multiple = len({entry["repo"] for entry in entries}) > 1
    rows = "".join(_entry(row, preview=preview, multiple_repos=multiple) for row in entries[:_PAGE_SIZE])
    older = ""
    if len(entries) > _PAGE_SIZE:
        cursor = entries[_PAGE_SIZE - 1]["id"]
        older = f'<a class="session-older" href="{link}?before={cursor}">Older entries {icon("down")}</a>'
    return (
        f'<section class="session-log">{section_heading(heading, action_html=action)}'
        f'<div class="ui-card">{rows}{older}</div></section>'
    )


def run_session(logs, run_id, *, active, paused, before):
    entries = read_session(logs, run_id, before=before, limit=_PAGE_SIZE + 1)
    return session_panel(entries, run_id, live=active, paused=paused, before=before)
