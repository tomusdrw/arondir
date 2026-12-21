"""Server-rendered job queue backed only by the inbox and public worker projections."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import quote

from . import ui
from .autoresearch_store import JOB_ID_RE, is_cancelled, list_inbox_jobs, request_cancel
from .config import REPO_NAME
from .dashboard_autoresearch import _HttpError
from .inbox import InboxClient, _is_valid_id, _read_json, _repo_allowed
from .job_queue import GIT_REF, QueueOrder, queue_lock
from .ui import escape, icon, section_heading, status_pill


_ICONS = {"implementation": "terminal", "pr_review": "reviewing", "pr_maintenance": "pull", "autoresearch": "flask"}
_ACTIONS = {"up", "down", "pause", "resume", "cancel"}
_STALE = "The queue changed. Check the latest order and try again."
_PAGE_SIZE = 50


@dataclass
class Entry:
    ref: str
    repo: str
    kind: str
    title: str = ""
    created: str = ""
    run: str = ""
    dependency: bool = False
    cancelling: bool = False
    editable: bool = False


class Queue:
    def __init__(self, inbox: InboxClient, *, research: bool, git: bool = False):
        self.order = QueueOrder.read(inbox.inbox_dir, git=git)
        caps = inbox.capabilities()
        self.workers = caps["workers"]
        self.ready = caps.get("worker_ready")
        self.git_enabled = caps.get("git_queue")
        self.running = []
        self.waiting = []
        if git:
            if self.git_enabled:
                self._git_jobs(inbox, caps.get("allowed_repos", []))
        else:
            self._inbox_jobs(inbox, caps, research)
        self.refs = [item.ref for item in self.waiting if not item.cancelling]
        self.revision = hashlib.sha256("\n".join([self.order.revision, *self.refs]).encode()).hexdigest()

    def _git_jobs(self, inbox, allowed):
        snapshot = _read_json(inbox.public_state_dir / "git-queue.json") or {}
        for row in snapshot.get("jobs", []):
            ref, repo = row.get("ref"), row.get("repo")
            if _repo_allowed(repo, allowed) and isinstance(ref, str) and GIT_REF.fullmatch(ref):
                self.waiting.append(Entry(ref, repo, row["kind"], row["title"], editable=True,
                                          cancelling=ref in self.order.cancelling))
        self.waiting.sort(key=lambda item: self.order.positions.get(item.ref, len(self.order.positions)))

    def _inbox_jobs(self, inbox, caps, research):
        allowed = caps.get("allowed_repos", [])
        steer = caps.get("enabled") and "jobs:steer" in caps.get("max_scopes", [])
        status = _read_json(inbox.public_state_dir / "worker-status.json") or {}
        running = [row for row in status.get("running", [])
                   if isinstance(row, dict) and re.fullmatch("[a-f0-9]{32}", str(row.get("run_id")))]
        live = {str(row.get("ref", "")) for row in running}
        jobs = inbox.queue_jobs({ref[4:] for ref in live if ref.startswith("mcp:")})
        for row in running:
            ref = str(row.get("ref", ""))
            source, _, job_id = ref.partition(":")
            entry = Entry(ref, row.get("repo") or "", row.get("work_type") or "", run=row["run_id"])
            if _repo_allowed(entry.repo, allowed):
                if source == "mcp" and _is_valid_id(job_id) and job_id in jobs:
                    self._mcp_details(entry, jobs[job_id], steer)
                elif research and source == "research" and JOB_ID_RE.fullmatch(job_id):
                    entry.editable = True
                    entry.cancelling = is_cancelled(inbox.inbox_dir, job_id)
            else:
                entry.repo = ""
            self.running.append(entry)

        for job_id, job in jobs.items():
            ref = f"mcp:{job_id}"
            repo = job.get("target_repo")
            if ref in live or not _repo_allowed(repo, allowed) or not REPO_NAME.fullmatch(repo):
                continue
            entry = Entry(ref, repo, str(job.get("job_type") or ""), created=job.get("created_at"),
                          dependency=job.get("stage") == "waiting_for_dependency")
            self._mcp_details(entry, job, steer)
            self.waiting.append(entry)
        if research:
            for job in list_inbox_jobs(inbox.inbox_dir):
                ref = "research:" + job["job_id"]
                repo = job.get("repo") or job.get("target_repo")
                if ref in live or not _repo_allowed(repo, allowed) or not REPO_NAME.fullmatch(repo):
                    continue
                self.waiting.append(Entry(
                    ref, repo, "autoresearch", str(job.get("public_title") or "")[:256], job.get("created_at"),
                    cancelling=is_cancelled(inbox.inbox_dir, job["job_id"]), editable=True,
                ))
        self.waiting.sort(key=lambda item: self.order.key(item.ref, item.created))

    @staticmethod
    def _mcp_details(entry, job, steer):
        entry.title = str(job.get("title") or "")[:256]
        if not entry.title and (pr := re.search(r"/pull/([1-9][0-9]*)/?$", str(job.get("pr_url")))):
            entry.title = f"{ui.humanize_label(entry.kind)} #{pr[1]}"
        entry.cancelling = any(c.get("command_type") == "cancel" for c in job.get("pending_commands", []))
        entry.editable = steer and job.get("status") in ("queued", "in_progress")


def _snapshot_version(inbox, git):
    # Files are published by atomic rename. Directory mtimes track new and
    # claimed submissions. Checking these under the lock is independent of depth.
    public = inbox.public_state_dir
    paths = [public / "capabilities.json"]
    if git:
        paths.extend((public / "git-queue.json", inbox.inbox_dir / "git-queue.json"))
    else:
        paths.extend((public / "worker-status.json", public / "queue-jobs.json",
                      inbox.inbox_dir / "queue.json", inbox.pending_dir, inbox.inbox_dir))
    version = []
    for path in paths:
        try:
            stat = path.lstat()
            version.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            version.append(None)
    return version


def edit(inbox: InboxClient, form: dict[str, list[str]], *, research: bool):
    if set(form) != {"_csrf", "action", "ref", "revision"} or any(len(v) != 1 for v in form.values()):
        raise _HttpError(400, "Invalid queue form")
    action, ref = form["action"][0], form["ref"][0]
    if action not in _ACTIONS:
        raise _HttpError(400, "Unknown queue action")
    git = ref.startswith("git:")
    version = _snapshot_version(inbox, git)
    queue = Queue(inbox, research=research, git=git)
    item = next((e for e in queue.running + queue.waiting if e.ref and e.ref == ref), None)
    if not item or item.cancelling or (item.run and action != "cancel"):
        raise _HttpError(409, _STALE)
    if not item.editable:
        raise _HttpError(403, "Queue controls are disabled by the worker policy.")
    if form["revision"][0] != (item.run or queue.revision):
        raise _HttpError(409, _STALE)
    with queue_lock(inbox.inbox_dir):
        if version != _snapshot_version(inbox, git):
            raise _HttpError(409, _STALE)
        order, paused = queue.refs, queue.order.paused
        if action == "cancel":
            source, _, job_id = ref.partition(":")
            if source == "git":
                queue.order.cancelling.add(ref)
            elif source == "research":
                request_cancel(inbox.inbox_dir, job_id)
            else:
                inbox.enqueue_command("cancel", job_id=job_id, session_id="dashboard", granted_scopes=["jobs:steer"],
                                      session_repos=[item.repo], payload={"reason": "Cancelled from Queue"})
            paused.discard(ref)
            if ref in order:
                order.remove(ref)
        elif action in {"up", "down"}:
            index = order.index(ref)
            other = index + (-1 if action == "up" else 1)
            if not 0 <= other < len(order):
                raise _HttpError(409, _STALE)
            order[index], order[other] = order[other], ref
        elif action == "pause" and ref not in paused:
            paused.add(ref)
        elif action == "resume" and ref in paused:
            paused.remove(ref)
        else:
            raise _HttpError(409, _STALE)
        queue.order.save(inbox.inbox_dir, order)
    return action


def _controls(queue, item, token, index):
    if item.cancelling:
        return status_pill("Cancellation requested", "warn")
    if not item.editable:
        return ""
    controls = ""
    if not item.run:
        for action, disabled in (("up", index == 0), ("down", index == len(queue.refs) - 1)):
            label = f'Move {escape(item.title or item.ref)} {action}'
            controls += (
                f'<button class="btn-sm ui-btn-secondary queue-move" name="action" value="{action}" '
                f'aria-label="{label}" title="Move {action}"{" disabled" if disabled else ""}>{icon(action)}</button>'
            )
        paused = item.ref in queue.order.paused
        action = "resume" if paused else "pause"
        controls += (
            f'<button class="btn-sm queue-toggle{"" if paused else " ui-btn-secondary"}" name="action" '
            f'value="{action}">{icon(action)}{action.capitalize()}</button>'
        )
    confirm = "Mark cancelled in Git" if item.ref.startswith("git:") else "Confirm cancel"
    return (
        '<form method="post" action="/queue">'
        f'<input type="hidden" name="_csrf" value="{escape(token)}">'
        f'<input type="hidden" name="ref" value="{escape(item.ref)}">'
        f'<input type="hidden" name="revision" value="{escape(item.run or queue.revision)}">'
        f'{controls}<details class="queue-cancel"><summary>Cancel</summary>'
        f'<button class="btn-sm ui-btn-danger" name="action" value="cancel">{confirm}</button></details></form>'
    )


def _row(queue, item, token, index=None):
    kind = ui.humanize_label(item.kind) or "Assignment"
    title = item.title or (f"{kind} · {item.ref.split(':')[-1][:12]}" if item.ref else kind)
    mark = icon(_ICONS.get(item.kind, "activity")) if item.run else str(index + 1) if index is not None else icon("delayed")
    paused = item.ref in queue.order.paused
    tone = "info" if item.run else "warn" if paused else "muted"
    meta = [escape(item.repo), escape(kind) if item.title else "", ui.format_time(item.created)]
    labels = "".join(f"<span>{part}</span>" for part in meta if part)
    if paused:
        labels += status_pill("Paused", "warn")
    if item.dependency:
        labels += status_pill("Waiting for dependencies", "muted")
    if item.run:
        labels += f'<a href="/runs/{item.run}">View run {icon("arrow")}</a>'
    elif item.ref.startswith("research:"):
        labels += f'<a href="/autoresearch/{escape(item.ref[9:])}">Experiment {icon("arrow")}</a>'
    return (
        f'<div class="ui-row ui-list-row queue-row{" queue-live" if item.run else ""}" '
        f'data-key="{escape(item.run or item.ref)}">'
        f'<span class="ui-mark ui-mark-{tone}">{mark}</span>'
        f'<div class="ui-info"><div class="ui-title">{escape(title)}</div><div class="ui-meta">{labels}</div></div>'
        f'<div class="queue-actions">{_controls(queue, item, token, index)}</div></div>'
    )


def render(inbox: InboxClient, token: str, *, research: bool, config: bool, notice: str = "", error: str = "",
           after: str = "", focus: str = ""):
    queue = Queue(inbox, research=research)
    count = len(queue.running)
    capacity = f"{count} of {queue.workers} workers busy"
    if queue.workers == 1:
        capacity = "1 worker busy" if count else "1 worker available"
    meta = f'{icon("activity")}<span>{escape(capacity)}</span>' if queue.ready else "<span>Waiting for worker status</span>"
    if config:
        meta += '<span><a href="/config">Configure workers</a></span>'
    body = ui.page_heading("Queue", landscape="queue", meta_html=meta)
    notices = {"up": "Queue reordered.", "down": "Queue reordered.", "pause": "Job paused.",
               "resume": "Job resumed.", "cancel": "Cancellation requested."}
    if error:
        body += f'<div class="banner error" role="alert">{escape(error)}</div>'
    elif notice in notices:
        body += f'<div class="banner token" role="status">{notices[notice]}</div>'
    query = f"?after={quote(after)}" if after else f"?focus={quote(focus)}" if focus else ""
    refresh = ui.refresh_link(f"/queue{query}")
    body += "<section>" + section_heading("Running", count=count, action_html=refresh)
    running = "".join(_row(queue, item, token) for item in queue.running)
    body += '<div class="ui-card">' + (running or '<div class="ui-empty">No jobs running.</div>') + '</div>'
    body += "</section>" + _waiting(queue, token, "Waiting", after, focus)
    if queue.git_enabled:
        body += _waiting(Queue(inbox, research=False, git=True), token, "Git queue", after, focus)
    return body


def _waiting(queue, token, title, after, focus):
    # A user can move any job, so the cursor follows its position in the
    # current order. An edit returns to the page containing the moved row.
    anchor = "git-queue" if queue.order.git else "waiting"
    rows = queue.waiting
    start = 0
    if after or focus:
        for i, item in enumerate(rows):
            if item.ref == (after or focus):
                start = i + 1 if after else i - i % _PAGE_SIZE
                break
    if start >= len(rows):
        start = 0
    end = start + _PAGE_SIZE

    def link(offset, label):
        query = f"?after={quote(rows[offset - 1].ref)}" if offset else ""
        return f'<a data-refresh data-refresh-page class="ui-refresh" href="/queue{escape(query)}#{anchor}">{label}</a>'

    links = link(max(0, start - _PAGE_SIZE), "Previous") if start else ""
    if end < len(rows):
        links += link(end, "Next")
    actions = f'<span class="section-actions">{links}</span>' if links else ""
    body = f'<section id="{anchor}" tabindex="-1">' + section_heading(title, count=len(queue.refs), action_html=actions)
    positions = {ref: i for i, ref in enumerate(queue.refs)}
    waiting = "".join(_row(queue, item, token, positions.get(item.ref)) for item in rows[start:end])
    body += '<div class="ui-card">' + (waiting or '<div class="ui-empty">No jobs waiting.</div>') + '</div>'
    if links:
        body += f'<div class="queue-pages">{links}</div>'
    return body + "</section>"
