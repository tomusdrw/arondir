"""Server-rendered job queue backed only by the inbox and public worker projections."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import urlencode

from . import ui
from .autoresearch_store import JOB_ID_RE, is_cancelled, list_inbox_jobs, request_cancel
from .config import REPO_NAME
from .conversations import check_access
from .dashboard_autoresearch import _HttpError
from .dashboard_runs import source_for_url
from .inbox import InboxClient, _is_valid_id, _read_json, _repo_allowed
from .job_queue import GIT_REF, QueueOrder, queue_lock
from .ui import escape, icon, section_heading, status_pill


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
    source_url: str = ""


def running_slots(inbox, allowed):
    """Read the same reservations for the queue and for individual run pages."""
    status = _read_json(inbox.public_state_dir / "worker-status.json") or {}
    if not isinstance(status, dict) or not isinstance(status.get("running", []), list):
        raise ValueError("Invalid worker status")
    slots = []
    for row in status.get("running", []):
        run = row.get("run_id") if isinstance(row, dict) else None
        if not isinstance(run, str) or not re.fullmatch("[a-f0-9]{32}", run):
            continue
        repo = row.get("repo")
        allowed_repo = repo if _repo_allowed(repo, allowed) else ""
        url = source_for_url(allowed_repo, row.get("url"))[0] if allowed_repo else ""
        slots.append(Entry(str(row.get("ref", "")), allowed_repo,
                           str(row.get("work_type") or ""), run=run, source_url=url))
    return status.get("command"), slots


def _run_job_row(inbox, allowed, run) -> dict | None:
    if not _is_valid_id(run.job_id) or not _repo_allowed(run.repo, allowed):
        return None
    try:
        row = _read_json(inbox.jobs_dir / f"{run.job_id}.json")
    except (OSError, ValueError):
        return None  # A missing public projection must not hide a private run.
    if (isinstance(row, dict) and row.get("job_id") == run.job_id and row.get("target_repo") == run.repo
            and isinstance(row.get("run_ids"), list) and run.id in row["run_ids"]):
        return row
    return None


def run_title(inbox, allowed, run):
    """Only use a public title when the projection confirms this exact run."""
    row = _run_job_row(inbox, allowed, run)
    return str(row.get("title") or "")[:256] if row else ""


def run_source_url(inbox, allowed, run) -> str:
    """Return a projected PR or issue URL when the job file confirms this exact run."""
    row = _run_job_row(inbox, allowed, run)
    if not row:
        return ""
    for key in ("pr_url", "source_issue_url"):
        url = source_for_url(run.repo, row.get(key))[0]
        if url:
            return url
    return ""


class Queue:
    def __init__(self, inbox: InboxClient, *, research: bool, git: bool = False):
        self.inbox = inbox
        self.order = QueueOrder.read(inbox.inbox_dir, git=git)
        self.caps = caps = inbox.capabilities()
        self.allowed = caps.get("allowed_repos", [])
        self.workers = caps["workers"]
        self.ready = caps.get("worker_ready")
        self.git_enabled = caps.get("git_queue")
        self.running = []
        self.waiting = []
        if git:
            if self.git_enabled:
                self._git_jobs(inbox)
        else:
            self._inbox_jobs(inbox, caps, research)
        self.refs = [item.ref for item in self.waiting if not item.cancelling]
        self.revision = hashlib.sha256("\n".join([self.order.revision, *self.refs]).encode()).hexdigest()

    @property
    def can_submit(self):
        try:
            check_access(self.caps, write=True)
        except ValueError:
            return False
        return True

    def _git_jobs(self, inbox):
        snapshot = _read_json(inbox.public_state_dir / "git-queue.json") or {}
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("jobs", []), list):
            raise ValueError("Invalid Git queue")
        for row in snapshot.get("jobs", []):
            if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("kind", "title")):
                raise ValueError("Invalid Git assignment")
            ref, repo = row.get("ref"), row.get("repo")
            if _repo_allowed(repo, self.allowed) and isinstance(ref, str) and GIT_REF.fullmatch(ref):
                self.waiting.append(Entry(ref, repo, row["kind"], row["title"], editable=True,
                                          cancelling=ref in self.order.cancelling))
        self.waiting.sort(key=lambda item: self.order.positions.get(item.ref, len(self.order.positions)))

    def _inbox_jobs(self, inbox, caps, research):
        steer = caps.get("enabled") and "jobs:steer" in caps.get("max_scopes", [])
        self.command, self.running = running_slots(inbox, self.allowed)
        live = {entry.ref for entry in self.running}
        jobs = inbox.queue_jobs({ref[4:] for ref in live if ref.startswith("mcp:")})
        for entry in self.running:
            if not entry.repo:
                continue
            source, _, job_id = entry.ref.partition(":")
            if source == "mcp" and _is_valid_id(job_id) and job_id in jobs:
                self._mcp_details(entry, jobs[job_id], steer)
            elif research and source == "research" and JOB_ID_RE.fullmatch(job_id):
                entry.editable = True
                entry.cancelling = is_cancelled(inbox.inbox_dir, job_id)

        for job_id, job in jobs.items():
            ref = f"mcp:{job_id}"
            repo = job.get("target_repo")
            if ref in live or not _repo_allowed(repo, self.allowed) or not REPO_NAME.fullmatch(repo):
                continue
            entry = Entry(ref, repo, str(job.get("job_type") or ""), created=job.get("created_at"),
                          dependency=job.get("stage") == "waiting_for_dependency")
            self._mcp_details(entry, job, steer)
            self.waiting.append(entry)
        if research:
            for job in list_inbox_jobs(inbox.inbox_dir):
                ref = "research:" + job["job_id"]
                repo = job.get("repo") or job.get("target_repo")
                if ref in live or not _repo_allowed(repo, self.allowed) or not REPO_NAME.fullmatch(repo):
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
        entry.source_url = (
            source_for_url(entry.repo, job.get("pr_url"))[0]
            or source_for_url(entry.repo, job.get("source_issue_url"))[0]
        )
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


def controls(queue, item, token, *, index=None, action_url="/queue"):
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
        f'<form method="post" action="{escape(action_url)}">'
        f'<input type="hidden" name="_csrf" value="{escape(token)}">'
        f'<input type="hidden" name="ref" value="{escape(item.ref)}">'
        f'<input type="hidden" name="revision" value="{escape(item.run or queue.revision)}">'
        f'{controls}<details class="queue-cancel"><summary>Cancel</summary>'
        f'<button class="btn-sm ui-btn-danger" name="action" value="cancel">{confirm}</button></details></form>'
    )


def _row(queue, item, token, index, action_url):
    kind = ui.humanize_label(item.kind) or "Assignment"
    title = item.title or f"{kind} · {item.ref.split(':')[-1][:12]}"
    mark = str(index + 1) if index is not None else icon("delayed")
    paused = item.ref in queue.order.paused
    tone = "warn" if paused else "muted"
    meta = [escape(item.repo), escape(kind) if item.title else "", ui.format_time(item.created)]
    labels = "".join(f"<span>{part}</span>" for part in meta if part)
    if item.source_url:
        url, label, number = source_for_url(item.repo, item.source_url)
        if url:
            labels += (
                f'<span><a class="ui-source-link" href="{escape(url)}" rel="noopener noreferrer">'
                f'{escape(label)} #{escape(number)} {icon("external")}</a></span>'
            )
    if paused:
        labels += status_pill("Paused", "warn")
    if item.dependency:
        labels += status_pill("Waiting for dependencies", "muted")
    if item.ref.startswith("research:"):
        labels += f'<a href="/autoresearch/{escape(item.ref[9:])}">Experiment {icon("arrow")}</a>'
    if item.ref.startswith("mcp:"):
        # Identify the queued job itself, not just its PR: a live automatic
        # review of the same PR shows its run ID instead.
        labels += f'<span class="mono" title="{escape(item.ref)}">{escape(item.ref[4:][:8])}</span>'
    return (
        f'<div class="ui-row ui-list-row queue-row" data-key="{escape(item.ref)}">'
        f'<span class="ui-mark ui-mark-{tone}">{mark}</span>'
        f'<div class="ui-info"><div class="ui-title">{escape(title)}</div><div class="ui-meta">{labels}</div></div>'
        f'<div class="queue-actions">{controls(queue, item, token, index=index, action_url=action_url)}</div></div>'
    )


def worker_status(queue, config):
    count = len(queue.running)
    capacity = f"{count} of {queue.workers} workers busy"
    if queue.workers == 1:
        capacity = "1 worker busy" if count else "1 worker available"
    meta = f'{icon("activity")}<span>{escape(capacity)}</span>' if queue.ready else "<span>Waiting for worker status</span>"
    if config:
        meta += '<span><a href="/config">Configure workers</a></span>'
    return meta


def notice_html(notice, error):
    notices = {"up": "Queue reordered.", "down": "Queue reordered.", "pause": "Job paused.",
               "resume": "Job resumed.", "cancel": "Cancellation requested."}
    if error:
        return f'<div class="banner error" role="alert">{escape(error)}</div>'
    if notice in notices:
        return f'<div class="banner token" role="status">{notices[notice]}</div>'
    return ""


def staged_beta_issues(inbox: InboxClient, allowed) -> list[dict]:
    """Read public-state/staged-issues.json and filter/validate against allowed_repos."""
    snapshot = _read_json(inbox.public_state_dir / "staged-issues.json") or {}
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("issues", []), list):
        raise ValueError("Invalid staged issues projection")
    items: list[dict] = []
    for row in snapshot.get("issues", []):
        if not isinstance(row, dict):
            continue
        key = row.get("key")
        repo = row.get("repo")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            continue
        if not isinstance(repo, str) or not REPO_NAME.fullmatch(repo) or not _repo_allowed(repo, allowed):
            continue
        raw_round = row.get("stage_round", 1)
        stage_round = raw_round if type(raw_round) is int and raw_round >= 1 else 1
        issue_url, issue_label, issue_number = "", "", ""
        raw_issue = row.get("issue_url")
        if isinstance(raw_issue, str) and raw_issue:
            match = re.fullmatch(
                r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]*)/?",
                raw_issue.strip(),
                re.IGNORECASE | re.ASCII,
            )
            if match and _repo_allowed(match[1], allowed):
                issue_url = f"https://github.com/{match[1].lower()}/issues/{match[2]}"
                issue_label = "Issue"
                issue_number = match[2]
        merged_prs: list[dict] = []
        for pr in row.get("merged_prs") or []:
            if not isinstance(pr, dict):
                continue
            pr_url, _, pr_number = source_for_url(repo, pr.get("url"))
            if pr_url:
                merged_prs.append({
                    "url": pr_url,
                    "number": pr_number,
                    "round": pr.get("round") if type(pr.get("round")) is int and pr["round"] >= 1 else 1,
                })
        title = str(row.get("title") or "").strip()[:256]
        if not title:
            title = f"Issue #{issue_number}" if issue_number else f"Staged issue ({repo})"
        items.append({
            "key": key,
            "repo": repo.lower(),
            "title": title,
            "stage_round": stage_round,
            "updated_at": str(row.get("updated_at") or ""),
            "issue_url": issue_url,
            "issue_label": issue_label,
            "issue_number": issue_number,
            "merged_prs": merged_prs,
        })
    return items


def staged_beta_section(items: list[dict]) -> str:
    if not items:
        return ""
    rows = []
    for item in items:
        meta = [f"<span>{escape(item['repo'])}</span>", f"<span>Round {item['stage_round']}</span>"]
        if item["issue_url"]:
            meta.append(
                f'<span><a class="ui-source-link" href="{escape(item["issue_url"])}" rel="noopener noreferrer">'
                f'{escape(item["issue_label"])} #{escape(item["issue_number"])} {icon("external")}</a></span>'
            )
        shown_prs = item["merged_prs"][:5]
        for pr in shown_prs:
            meta.append(
                f'<span><a class="ui-source-link" href="{escape(pr["url"])}" rel="noopener noreferrer">'
                f'PR #{escape(pr["number"])} {icon("external")}</a></span>'
            )
        extra = len(item["merged_prs"]) - len(shown_prs)
        if extra > 0:
            meta.append(f"<span>+{extra} more PRs</span>")
        side = f'<span class="ui-side">{status_pill("In beta", "open")}{ui.format_time(item["updated_at"])}</span>'
        rows.append(
            f'<div class="ui-row ui-list-row" data-key="beta-{escape(item["key"])}">'
            f'<span class="ui-mark ui-mark-info">{icon("branch")}</span>'
            f'<div class="ui-info"><div class="ui-title">{escape(item["title"])}</div>'
            f'<div class="ui-meta">{"".join(meta)}</div></div>{side}</div>'
        )
    return (
        f'<section id="in-beta" tabindex="-1">{section_heading("In beta", count=len(items))}'
        f'<div class="ui-card">{"".join(rows)}</div></section>'
    )


def waiting_section(queue, token, *, route, view, after, focus, action_url):
    # A user can move any job, so the cursor follows its position in the
    # current order. An edit returns to the page containing the moved row.
    anchor = "git-queue" if queue.order.git else "waiting"
    title = "Git queue" if queue.order.git else "Waiting"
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
        params = {"view": view} if view else {}
        if offset:
            params["after"] = rows[offset - 1].ref
        query = "?" + urlencode(params) if params else ""
        return f'<a data-refresh data-refresh-page class="ui-refresh" href="{route}{escape(query)}#{anchor}">{label}</a>'

    links = link(max(0, start - _PAGE_SIZE), "Previous") if start else ""
    if end < len(rows):
        links += link(end, "Next")
    actions = f'<span class="section-actions">{links}</span>' if links else ""
    body = f'<section id="{anchor}" tabindex="-1">' + section_heading(title, count=len(rows), action_html=actions)
    positions = {ref: i for i, ref in enumerate(queue.refs)}
    waiting = "".join(_row(queue, item, token, positions.get(item.ref), action_url) for item in rows[start:end])
    body += '<div class="ui-card">' + (waiting or '<div class="ui-empty">No jobs waiting.</div>') + '</div>'
    if links:
        body += f'<div class="queue-pages">{links}</div>'
    return body + "</section>"
