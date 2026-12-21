"""Read-only session views for worker runs and Autoresearch."""

from .session_log import read_session
from .ui import escape, format_time, humanize_label, icon, refresh_link, section_heading, status_pill

_PAGE_SIZE = 40
_MARKS = {"message": "chat", "tool": "terminal", "check": "terminal", "experiment": "flask", "stage": "activity"}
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


def _excerpt(row):
    text = row["body"] or ""
    if row["kind"] == "tool":
        text = text.rstrip().rsplit("\n", 1)[-1]
    if row["kind"] == "stage" and not text:
        text = humanize_label(row["stage"])
    text = " ".join(text.split())
    return text if len(text) <= 180 else text[:179].rstrip() + "…"


def _entry(row, *, multiple_repos, preview, page_link, open_target):
    stage = row["stage"]
    agent = "Pi" if stage == "autoresearch" else "OpenCode"
    if stage in ("verification", "project_setup", "formatting"):
        agent = "Worker"
    mark = _MARKS.get(row["kind"], "activity")
    status = _STATUS.get(row["status"])
    badge = status_pill(*status) if status else ""
    meta = [agent, humanize_label(stage)]
    if multiple_repos and row["repo"]:
        meta.append(row["repo"])
    duration = row["duration_ms"]
    if isinstance(duration, (int, float)):
        meta.append(f"{duration / 1000:.1f}s" if duration >= 1000 else f"{duration:.0f}ms")
    context = escape(" · ".join(meta))
    clock = format_time(row["time"], clock=True)
    target = f'entry-{row["id"]}'
    body = row["body"]
    if not preview and row["kind"] == "message" and row["title"] == "Assistant" and body:
        return (
            f'<div class="session-line session-message" id="{escape(target)}">'
            f'{icon(mark)}<span class="session-prose"><strong title="{context}">Assistant</strong>'
            f'{badge} {escape(body)}</span>{clock}</div>'
        )
    excerpt = _excerpt(row)
    snippet = f' <span class="session-excerpt">{escape(excerpt)}</span>' if excerpt else ""
    chevron = icon("chevron-right" if preview else "down", cls="ui-icon ui-chevron")
    line = (
        f'{icon(mark)}<span class="session-text"><strong>{escape(row["title"])}</strong>{snippet}</span>'
        f'{badge}{clock}{chevron}'
    )
    if page_link:
        href = f"{page_link}&open={target}#{target}"
        refresh = "" if preview else " data-refresh"
        hint = "View in session log" if preview else "Pause updates and expand"
        return (
            f'<a{refresh} class="session-line" id="{escape(target)}" href="{escape(href)}" '
            f'title="{hint} · {context}">{line}</a>'
        )
    output = f'<pre class="session-output mono">{escape(body)}</pre>' if body else ""
    open_attr = " open" if open_target == target else ""
    return (
        f'<details class="session-entry"{open_attr}>'
        f'<summary class="session-line" id="{escape(target)}">{line}</summary>'
        f'<div class="session-detail"><div class="session-context">{context}{clock}</div>'
        f'{output}</div></details>'
    )


def session_panel(entries, run_id, *, live=False, paused=False, before=None, preview=False, open_target=""):
    if not entries:
        return ""
    link = f"/runs/{run_id}"
    action = ""
    if preview:
        action = f'<a class="ui-refresh" href="{link}">View session log {icon("arrow")}</a>'
    elif before or paused:
        label = "Resume live" if live else "Latest entries"
        action = refresh_link(link, label)
    elif live:
        action = refresh_link(f"{link}?paused=1", "Pause updates", glyph="pause")

    heading = "Recent activity" if preview else "Session log"
    refreshing = live and not (before or paused)
    if not preview and refreshing:
        action = status_pill("Live · 2s", icon_name="activity") + action
    # Select the newest page first, then read it in creation order, even
    # when a streaming reply has a later update time than the next entry.
    page = entries[:_PAGE_SIZE]
    multiple = len({entry["repo"] for entry in page}) > 1
    rows = []
    for row in reversed(page):
        page_link = ""
        if preview or refreshing:
            # Pin the page before new rows can push the selected entry out of view.
            # Job previews may skip unrelated entries in the same run.
            newest = row["id"] if preview else page[0]["id"]
            page_link = f"{link}?before={newest + 1}"
        rows.append(_entry(row, multiple_repos=multiple, preview=preview, page_link=page_link, open_target=open_target))
    older = ""
    if len(entries) > _PAGE_SIZE:
        cursor = page[-1]["id"]
        older = f'<a data-refresh data-refresh-page class="session-older" href="{link}?before={cursor}">{icon("up")}Older entries</a>'
    panel_id = "" if preview else ' id="session-log"'
    return (
        f'<section class="session-log"{panel_id}>{section_heading(heading, action_html=action)}'
        f'<div class="ui-card">{older}{"".join(rows)}</div></section>'
    )


def run_session(logs, run_id, *, active, paused, before, open_target=""):
    entries = read_session(logs, run_id, before=before, limit=_PAGE_SIZE + 1)
    return session_panel(entries, run_id, live=active, paused=paused, before=before, open_target=open_target)
