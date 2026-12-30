"""Review approvals use the worker's read-only summary and a separate decision inbox."""
import hashlib
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from time import time

from . import ui
from .autoresearch_store import _atomic_write_json, _check_not_symlink, _read_json_file
from .config import LOGIN, REPO_NAME
from .dashboard_autoresearch import _HttpError
from .dashboard_runs import source_for_url
from .github import REPO
from .inbox import _read_json
from .ui import count_badge, escape, icon, section_heading, status_pill

STYLE = ui.STYLE
_STATUS = {
    "pending": "Needs approval",
    "watching": "Watching",
    "reviewing": "Reviewing",
    "delayed": "Waiting after push",
    "blocked": "Blocked",
    "ignored": "Ignored",
}
_OUTCOME = {"approved": "Approved", "changes_requested": "Changes requested", "commented": "Commented"}
_EVENTS = {
    **_OUTCOME, "pending": "Waiting for approval", "grant": "Allowed for this PR", "trust": "Repository trusted",
    "revoke": "Trust revoked", "ignored": "Ignored by operator", "draft": "Waiting for draft to be ready",
    "reviewing": "Review started", "submitted": "Review submitted", "checks": "Waiting for required checks",
    "delayed": "Waiting after push", "closed": "Closed or merged", "withdrawn": "Request withdrawn",
    "self_review": "Skipped self-review", "invalid": "PR identity mismatch", "gone": "PR removed",
    "not_requested": "No direct request", "unavailable": "PR unavailable · Check GitHub access",
    "identity_changed": "Waiting for previous GitHub identity", "read_failed": "GitHub read failed",
    "failed": "Review failed · Retry scheduled", "stopped": "Review stopped before publication",
    "interrupted": "Review interrupted", "unconfirmed": "Submission unconfirmed · Checking GitHub",
}
_SOURCES = {
    "github": "GitHub search", "cache": "Cached results", "inbox": "Inbox refresh",
    "search_failed": "GitHub search failed", "login_failed": "GitHub login failed",
}


def _repo(value):
    return isinstance(value, str) and REPO.fullmatch(value) and value.split("/")[1] not in {".", ".."}


def _pattern(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/\*", value) is not None


def snapshot(public_state: Path) -> dict:
    _check_not_symlink(public_state)
    state = _read_json_file(public_state / "reviews.json", missing_ok=True)
    if state and state.get("error"):
        return {"error": state["error"]}
    if state and state.get("paused_by_policy") is True:
        return {"paused_by_policy": True}
    if not state or state.get("enabled") is not True:
        return {}
    for key in ("configured_repos", "trusted_repos"):
        if not isinstance(state.get(key), list) or not all(_repo(repo) for repo in state[key]):
            raise ValueError("Invalid review repositories")
    if not isinstance(state.get("configured_patterns", []), list) \
            or not all(_pattern(pattern) for pattern in state.get("configured_patterns", [])):
        raise ValueError("Invalid review repository patterns")
    if not isinstance(state.get("installation_missing", []), list) \
            or not all(_repo(repo) for repo in state.get("installation_missing", [])):
        raise ValueError("Invalid installation-missing repositories")
    if not isinstance(state.get("requests"), list):
        raise ValueError("Invalid review requests")
    seen = set()
    for item in state["requests"]:
        if not (isinstance(item, dict) and _repo(item.get("repo"))
                and type(item.get("number")) is int and item["number"] > 0
                and isinstance(item.get("status"), str) and item["status"] in _STATUS
                and isinstance(item.get("id"), str) and re.fullmatch(r"[a-f0-9]{32}", item["id"])
                and item["id"] not in seen):
            raise ValueError("Invalid review request")
        seen.add(item["id"])
    return state


def enqueue(public_state: Path, inbox: Path, form: dict[str, list[str]]) -> None:
    if any(len(values) != 1 for values in form.values()):
        raise _HttpError(400, "Expected a single decision")
    action = form.get("action", [""])[0]
    key = "repo" if action == "revoke" else "id"
    if action not in {"approve", "trust", "ignore", "revoke"} or set(form) != {"_csrf", "action", key}:
        raise _HttpError(400, "Invalid review decision")
    value = form[key][0]
    state = snapshot(public_state)
    if action == "revoke":
        valid = value in state.get("trusted_repos", [])
    else:
        status = next((r["status"] for r in state.get("requests", []) if r["id"] == value), None)
        valid = status == "pending" or (action == "ignore" and status not in {None, "ignored"})
    if not valid:
        raise _HttpError(409, "This request has changed. Reload Reviews to see the latest state.")
    _check_not_symlink(inbox)
    decision = {"action": action, key: value}
    digest = hashlib.sha256(f"{action}:{value}".encode()).hexdigest()[:32]
    target = inbox / "reviews" / f"{digest}.json"
    try:
        _atomic_write_json(target.parent, target.name, decision, exclusive=True)
    except FileExistsError:
        # Preserve the original queue position. The worker may have consumed it since the collision.
        if _read_json(target, max_bytes=1024) != decision and (target.exists() or not target.parent.is_dir()):
            raise


def _form(token, key, value, controls, label):
    return (
        f'<form class="review-actions" aria-label="{escape(label)}" method="post" action="/reviews">'
        f'<input type="hidden" name="_csrf" value="{escape(token)}">'
        f'<input type="hidden" name="{key}" value="{escape(value)}">{controls}</form>'
    )


def _duration(seconds):
    if seconds % 3600 == 0:
        return f"{seconds // 3600} hr"
    if seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} sec"


def _heading(delay, navigation):
    meta_html = ""
    if type(delay) is int and 0 <= delay <= 86400:
        wait = f"{_duration(delay)} after a push" if delay else "Immediate after a push"
        meta_html = f'{icon("delayed")}<span>{wait}</span><span>Comments, re‑requests or a reaction on the pending notice skip the delay</span>'
    return navigation.heading("/reviews", meta_html=meta_html)


def _status(item, now):
    status = item["status"]
    label = _STATUS[status]
    detail = ""
    due = item.get("review_after")
    if status == "delayed" and type(due) in (float, int) and 0 < due < 253402300800:
        remaining = math.ceil((due - now) / 60)
        label = f"In {remaining} min" if remaining > 0 else "Next scan"
        stamp = datetime.fromtimestamp(due, UTC)
        detail = f'<time datetime="{stamp.isoformat()}">Eligible after {stamp:%H:%M:%S UTC}</time>'
    variant = "" if status == "watching" else status
    return status_pill(label, variant, icon_name=status), detail


def _identity(item, *, pending: bool = False):
    repo, number = item["repo"], item["number"]
    title = escape(item.get("title") or "Untitled pull request")
    author = escape(item.get("author") or "unknown")
    link = f"https://github.com/{repo}/pull/{number}"
    verdict = _OUTCOME.get(str(item.get("review_outcome")), "")
    mark_cls = "ui-mark ui-mark-pending" if pending else "ui-mark"
    return (
        f'<span class="{mark_cls}">{icon("pull")}</span><span class="ui-info">'
        f'<a class="ui-title" href="{escape(link)}" rel="noopener noreferrer">{title}&nbsp;{icon("external")}</a>'
        f'<span class="ui-meta"><span>{escape(repo)} <b>#{number}</b></span><span>@{author}</span>'
        + (f'<span>{verdict}</span>' if verdict else "") + '</span></span>'
    )


def _pending(item, token):
    label = f'{item["repo"]} #{item["number"]}'
    skip = _form(
        token, "id", item["id"],
        '<button class="ui-btn-text" name="action" value="ignore">Ignore</button>',
        f"Ignore {label}",
    )
    decide = _form(token, "id", item["id"], (
        '<label class="ui-choice"><input type="radio" name="action" value="approve" checked>'
        '<span><strong>This PR only</strong><small>Until it closes</small></span></label>'
        '<label class="ui-choice rv-trust"><input type="radio" name="action" value="trust">'
        '<span><strong>Trust repository</strong><small>Current and future requests</small></span></label>'
        '<button class="rv-accept" type="submit"><span>Review PR</span>'
        f'<span>Trust &amp; review</span>{icon("arrow")}</button>'
    ), f"Allow GitHub reviews for {label}")
    return (
        f'<div class="ui-card ui-pending" id="pending-{item["id"]}"><div class="ui-row">{_identity(item, pending=True)}{skip}</div>'
        f'{decide}</div>'
    )


def _progress_text(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:160]


def _active_review_progress(state, run_id):
    if not isinstance(state, dict) or not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{32}", run_id):
        return ""
    requests = state.get("requests")
    if not isinstance(requests, list):
        return ""
    for item in requests:
        if (isinstance(item, dict) and item.get("status") == "reviewing"
                and item.get("run_id") == run_id):
            return _progress_text(item.get("progress"))
    return ""


def _active(item, token, now):
    repo, number = item["repo"], item["number"]
    review = item.get("review_url")
    link = f"https://github.com/{repo}/pull/{number}"
    latest = ""
    if isinstance(review, str) and re.fullmatch(re.escape(link) + r"#pullrequestreview-[1-9][0-9]*", review, re.I):
        count = item.get("review_round")
        prefix = f"Round {count} · " if type(count) is int and count > 0 else ""
        latest = f'<span>{prefix}<a href="{escape(review)}" rel="noopener noreferrer">Latest review {icon("external")}</a></span>'
    stop = _form(
        token, "id", item["id"],
        '<button name="action" value="ignore" class="ui-btn-text">Stop watching</button>',
        f"Stop watching {repo} #{number}",
    )
    status_html, timing = _status(item, now)
    progress_html = ""
    if item["status"] == "reviewing":
        progress = _progress_text(item.get("progress"))
        run_link = _run_link(item)
        if progress or run_link:
            progress_text = f"<span>{escape(progress)}</span>" if progress else ""
            progress_html = f'<span class="ui-detail rv-progress">{progress_text}{run_link}</span>'
    detail = f'<span class="ui-detail">{escape(item["detail"])}</span>' if item.get("detail") else ""
    chevron = icon("down", cls="ui-icon ui-chevron")
    return (
        f'<details class="ui-item ui-{item["status"]}" id="review-{item["id"]}"><summary class="ui-row">'
        f'{_identity(item)}{status_html}{chevron}{progress_html}{detail}</summary>'
        f'<div class="ui-controls">{latest}{timing}{stop}</div></details>'
    )


def _trusted(repo, token, *, configured):
    control = '<span class="ui-origin">From configuration</span>' if configured else _form(
        token, "repo", repo, '<button class="ui-btn-text" name="action" value="revoke">Revoke trust</button>',
        f"Manage {repo}",
    )
    return (
        f'<div class="ui-repo">{icon("repo")}<strong>'
        f'<a class="ui-source-link" href="https://github.com/{escape(repo)}" rel="noopener noreferrer">'
        f'{escape(repo)} {icon("external")}</a></strong>{control}</div>'
    )


def _trusted_pattern(pattern):
    return (
        f'<div class="ui-repo">{icon("repo")}<strong>{escape(pattern)}</strong>'
        '<span class="ui-origin">From configuration</span></div>'
    )


def _stamp(value):
    if type(value) in (float, int) and 0 <= value <= 253402300799:
        return datetime.fromtimestamp(value, UTC).isoformat(timespec="seconds")
    return ""


def _run_link(item):
    run = item.get("run_id")
    if isinstance(run, str) and re.fullmatch(r"[a-f0-9]{32}", run):
        return f'<a href="/runs/{run}" class="ui-refresh">View run {icon("arrow")}</a>'
    return ""


def _history_row(item, label, detail, now):
    stamp = _stamp(item["at"])
    dt = datetime.fromisoformat(stamp)
    date = ""
    if dt.date() != now.date():
        date = dt.strftime("%d %b" if dt.year == now.year else "%d %b %Y") + "<br>"
    return (
        f'<li><span>{date}{ui.format_time(stamp, clock=True)}</span>'
        f'<strong>{label}</strong><span>{detail}{_run_link(item)}</span></li>'
    )


def _pr_event(item, now):
    if not isinstance(item, dict) or not _stamp(item.get("at")) or not _repo(item.get("repo")):
        return ""
    repo, number = item["repo"], item.get("number")
    kind = item.get("kind")
    if not isinstance(kind, str) or kind not in _EVENTS:
        return ""
    if kind == "revoke":
        label = escape(repo)
    elif type(number) is int and number > 0:
        label = (
            f'<a class="ui-source-link" href="https://github.com/{escape(repo)}/pull/{number}" '
            f'rel="noopener noreferrer">{escape(repo)} #{number} {icon("external")}</a>'
        )
    else:
        return ""
    return _history_row(item, label, _EVENTS[kind], now)


def _scan_result(scan):
    counts = []
    if all(type(scan.get(k)) is int for k in ("found", "excluded")):
        if scan["found"] or scan["excluded"]:
            counts.append(f'{scan["found"]} matched')
            if scan["excluded"]:
                counts.append(f'{scan["excluded"]} excluded by repository rules')
        else:
            counts.append("No open requests found")
    if all(type(scan.get(k)) is int for k in ("selected", "total")) and scan["total"]:
        counts.append("1 PR selected" if scan["total"] == 1 else f'{scan["selected"]} of {scan["total"]} PRs selected')
    elif scan.get("source") == "inbox":
        counts.append("No PRs queued")
    if type(scan.get("errors")) is int and scan["errors"]:
        counts.append(f'{scan["errors"]} failed')
    return " · ".join(counts)


def _scan_time(scan):
    finished = scan.get("finished_at")
    return finished if _stamp(finished) else scan["at"]


def last_success(state):
    """Successful idle scans remove their run logs. The ledger records recovery."""
    ledger = state.get("ledger")
    scans = ledger.get("scans") if isinstance(ledger, dict) else None
    if isinstance(scans, list):
        for scan in scans[:30]:
            if isinstance(scan, dict) and scan.get("errors") == 0 and _stamp(scan.get("finished_at")):
                return scan["finished_at"]
    return 0


def run_review_pr(state: dict, run) -> str:
    """Resolve a PR URL for pre-upgrade or active automatic review runs from reviews.json."""
    if not isinstance(state, dict) or run.kind != "pr_review" or not _repo(run.repo):
        return ""
    ledger = state.get("ledger")
    events = ledger.get("events") if isinstance(ledger, dict) else None
    if isinstance(events, list):
        for event in events:
            if (isinstance(event, dict) and event.get("run_id") == run.id
                    and _repo(event.get("repo")) and event["repo"].casefold() == run.repo.casefold()
                    and type(event.get("number")) is int and event["number"] > 0):
                return f'https://github.com/{run.repo}/pull/{event["number"]}'
    if run.active and isinstance(state.get("requests"), list):
        matches = [
            item for item in state["requests"]
            if isinstance(item, dict) and item.get("status") == "reviewing"
            and item.get("run_id") == run.id
            and _repo(item.get("repo")) and item["repo"].casefold() == run.repo.casefold()
            and type(item.get("number")) is int and item["number"] > 0
        ]
        if len(matches) == 1:
            return f'https://github.com/{run.repo}/pull/{matches[0]["number"]}'
    return ""


def _worker_notice(public_state, scan, poll, now, *, worker=None, state=None):
    if worker is None:
        worker = _read_json(public_state / "worker-status.json")
    if isinstance(worker, dict) and worker.get("worker_busy") is True:
        task = worker.get("work_type")
        if worker.get("command") in ("reviews", "review-events") and not task:
            return status_pill("Scanning", "reviewing", icon_name="refresh") + _run_link(worker)
        description = ui.humanize_label(task) if task in (
            "implementation", "autoresearch", "pr_review", "pr_maintenance",
        ) else "Current run"
        if _repo(worker.get("repo")):
            description += f' · {escape(worker["repo"])}'
            url, label, number = source_for_url(worker["repo"], worker.get("url"))
            if url:
                description += (
                    f' · <a class="ui-source-link" href="{escape(url)}" rel="noopener noreferrer">'
                    f'{escape(label)} #{escape(number)} {icon("external")}</a>'
                )
        start = ui.format_time(worker.get("updated_at"), now=now)
        if worker.get("command") in ("reviews", "review-events") and task == "pr_review":
            progress = _active_review_progress(state, worker.get("run_id"))
            sub_parts = [escape(progress)] if progress else []
            if start:
                sub_parts.append(f"Started {start}")
            subtitle = f'<small>{" · ".join(sub_parts)}</small>' if sub_parts else ""
            return (
                f'{status_pill("Reviewing", "reviewing", icon_name="reviewing")}'
                f'<span>{description}{subtitle}</span>{_run_link(worker)}'
            )
        timing = f"Started {start} · " if start else ""
        return (
            f'{status_pill("Worker busy", "warn", icon_name="delayed")}'
            f'<span>{description}<small>{timing}Scans resume after this run.</small></span>{_run_link(worker)}'
        )
    if scan["source"] in ("login_failed", "search_failed") or scan.get("errors"):
        link = _run_link(scan) or '<a class="ui-refresh" href="/monitoring">View monitoring</a>'
        return (status_pill("Scan failed", "attention", icon_name="blocked")
                + f'<span>Check the worker log for details.</span>{link}')
    if now.timestamp() - _scan_time(scan) > max(60, 2 * poll):
        return (status_pill("Scan overdue", "warn", icon_name="delayed")
                + '<span>Check whether the worker is running.</span>')
    return ""


def _ledger(public_state, data, now, webhook_enabled, refresh, *, worker=None, state=None):
    # Older workers have no ledger. Diagnostics must never prevent an approval.
    if not isinstance(data, dict) or not isinstance(data.get("scans"), list):
        return ""
    scans = [s for s in data["scans"][:30] if isinstance(s, dict) and _stamp(s.get("at"))
             and isinstance(s.get("source"), str) and s["source"] in _SOURCES]
    owner, poll, cache = data.get("owner"), data.get("poll_seconds"), data.get("cache_seconds")
    if (not scans or not isinstance(owner, str) or not LOGIN.fullmatch(owner)
            or not all(type(v) is int and 0 < v <= 86400 for v in (poll, cache))
            or not isinstance(data.get("events"), list) or not isinstance(data.get("allowed_repos"), list)):
        return ""
    last = scans[0]
    ref = datetime.fromtimestamp(now, UTC)
    notice = _worker_notice(public_state, last, poll, ref, worker=worker, state=state)
    webhook = "Webhook enabled" if webhook_enabled else "Webhook off"
    search = ui.format_time(_stamp(data.get("last_search_at")), now=ref, empty="No successful search")
    last_scan = ui.format_time(_stamp(_scan_time(last)), now=ref)
    events = [row for item in data["events"][:100] if (row := _pr_event(item, ref))]
    sources = "".join(_history_row(s, _SOURCES[s["source"]], _scan_result(s), ref) for s in scans)
    repos = ", ".join(escape(r) for r in data["allowed_repos"] if isinstance(r, str) and REPO_NAME.fullmatch(r))
    arrow = icon("down", cls="ui-icon ui-chevron")
    return (
        f'<section id="ledger">{section_heading("Review ledger", action_html=refresh)}<div class="ui-card rv-ledger">'
        + (f'<div class="rv-notice">{notice}</div>' if notice else "")
        + '<div class="rv-facts">'
        + f'<div>{icon("pull")}<span>Direct requests</span><strong>@{escape(owner)}</strong><small>{webhook}</small></div>'
        + f'<div>{icon("reviewing")}<span>Last GitHub search</span><strong>{search}</strong>'
        + f'<small>Results cached for {_duration(cache)}</small></div>'
        + f'<div>{icon("activity")}<span>Last scan</span><strong>{last_scan}</strong>'
        + f'<small>{_SOURCES[last["source"]]} · Poll every {_duration(poll)}</small></div></div>'
        + f'<details id="rv-pr-history"><summary>{icon("branch")}PR history {count_badge(len(events))}{arrow}</summary>'
        + (f'<ol>{"".join(events)}</ol>' if events else '<div class="ui-empty">No PR events recorded yet.</div>')
        + f'</details><details id="rv-scan-history"><summary>{icon("refresh")}Scan history {count_badge(len(scans))}'
        + f'<small>{_scan_result(last)}</small>{arrow}</summary>'
        + f'<p>Allowed repositories · <strong>{repos}</strong></p>'
        + f'<ol>{sources}</ol></details></div></section>'
    )


def pending_count(state):
    return sum(item["status"] == "pending" for item in state.get("requests", []))


def render_view(
    public_state: Path,
    token: str,
    *,
    queued: bool,
    webhook_enabled: bool = False,
    task_navigation=None,
    error: str = "",
) -> tuple[str, int]:
    state = snapshot(public_state)
    navigation = task_navigation(state) if task_navigation else ui.TaskNavigation(pending=pending_count(state))
    heading = _heading(state.get("delay_seconds"), navigation)
    if error:
        heading += f'<div class="banner error" role="alert">{escape(error)}</div>'
    if state.get("installation_missing"):
        heading += (
            '<div class="banner error" role="alert">GitHub App is not installed on '
            + escape(", ".join(state["installation_missing"]))
            + ' — install it on GitHub or remove it from the configuration.</div>'
        )
    if state.get("error"):
        return heading + f'<div class="banner error" role="alert">{escape(state["error"])}</div>', 0
    if state.get("paused_by_policy"):
        return heading + (
            '<div class="ui-card ui-card-pad">Automatic reviews are paused by the shared policy. '
            'Check <code>[reviews]</code> on the configured GitHub branch.</div>'
        ), 0
    if not state:
        return heading + (
            '<div class="ui-card ui-card-pad">Automatic reviews are off or the worker has not reported yet. '
            'Set <code>enabled = true</code> under <code>[reviews]</code> in the worker configuration.</div>'
        ), 0
    worker = _read_json(public_state / "worker-status.json")
    has_reviewing = any(item["status"] == "reviewing" for item in state["requests"])
    worker_reviewing = (
        isinstance(worker, dict)
        and worker.get("worker_busy") is True
        and (worker.get("command") in ("reviews", "review-events") or worker.get("work_type") == "pr_review")
    )
    refresh_seconds = 0 if error else (5 if has_reviewing or worker_reviewing else 15)
    pending, active_items, ignored = [], [], []
    now = time()
    for item in state["requests"]:
        if item["status"] == "pending":
            pending.append(_pending(item, token))
        elif item["status"] == "ignored":
            ignored.append(f'<div class="ui-row">{_identity(item)}</div>')
        else:
            active_items.append(item)
    active_items.sort(key=lambda item: item["status"] != "reviewing")
    active = [_active(item, token, now) for item in active_items]
    trusted = [_trusted(repo, token, configured=False) for repo in state["trusted_repos"]]
    trusted.extend(_trusted(repo, token, configured=True) for repo in state["configured_repos"])
    trusted.extend(_trusted_pattern(pattern) for pattern in state.get("configured_patterns", []))
    if queued:
        heading += (
            '<div class="banner token" role="status">Decision queued. '
            '<a data-refresh href="/reviews">Refresh</a> to see the worker’s update.</div>'
        )
    refresh_link = ui.refresh_link(
        "/reviews",
        title=f"Auto-refreshes every {refresh_seconds}s" if refresh_seconds else "",
    )
    ledger = _ledger(
        public_state,
        state.get("ledger"),
        now,
        webhook_enabled,
        "" if pending else refresh_link,
        worker=worker,
        state=state,
    )
    approval_heading = section_heading("Needs approval", count=len(pending),
                                       action_html=refresh_link if pending or not ledger else "")
    approvals = "".join(pending) or '<div class="ui-empty-plain">No requests waiting for approval.</div>'
    approvals = f'<section id="approvals">{approval_heading}{approvals}</section>'
    chevron = icon("down", cls="ui-icon ui-chevron")
    return (
        heading + (approvals + ledger if pending else ledger + approvals)
        + f'<section>{section_heading("In progress", count=len(active))}'
        + (f'<div class="ui-card">{"".join(active)}</div>' if active else
           '<div class="ui-empty-plain">No pull requests under review.</div>')
        + '</section><div class="ui-card ui-settings"><details id="rv-trusted-repos">'
        + f'<summary>{icon("shield")}Trusted repositories {count_badge(len(trusted))}{chevron}</summary>'
        + ("".join(trusted) or '<div class="ui-empty">No repositories approved for automatic reviews.</div>')
        + '</details>'
        + (f'<details id="rv-ignored-prs"><summary>{icon("ignored")}Ignored {count_badge(len(ignored))}{chevron}</summary>'
           f'{"".join(ignored)}</details>' if ignored else "")
        + '</div>'
    ), refresh_seconds


def render(
    public_state: Path,
    token: str,
    *,
    queued: bool,
    webhook_enabled: bool = False,
    task_navigation=None,
    error: str = "",
) -> str:
    body, _ = render_view(
        public_state,
        token,
        queued=queued,
        webhook_enabled=webhook_enabled,
        task_navigation=task_navigation,
        error=error,
    )
    return body
