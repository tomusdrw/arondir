"""Review approvals use the worker's read-only summary and a separate decision inbox."""
import hashlib
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from time import time

from .autoresearch_store import _atomic_write_json, _check_not_symlink, _read_json_file
from .dashboard_autoresearch import _HttpError, escape
from .github import REPO
from .inbox import _read_json

STYLE = Path(__file__).with_name("reviews.css").read_text(encoding="utf-8")
_LANDSCAPE = Path(__file__).with_name("review-landscape.svg").read_text(encoding="utf-8")
_STATUS = {
    "pending": "Needs approval",
    "watching": "Watching",
    "reviewing": "Reviewing",
    "delayed": "Waiting after push",
    "blocked": "Blocked",
    "ignored": "Ignored",
}
_OUTCOME = {"approved": "Approved", "changes_requested": "Changes requested", "commented": "Commented"}
_ICONS = {
    "pull": "M6 8v8m-3-11a3 3 0 1 0 6 0 3 3 0 0 0-6 0m0 14a3 3 0 1 0 6 0 3 3 0 0 0-6 0M18 16V9a4 4 0 0 0-4-4h-1m3-3-3 3 3 3m-1 11a3 3 0 1 0 6 0 3 3 0 0 0-6 0",
    "external": "M6 18 18 6M7 6h11v11",
    "arrow": "M4 12h16m-7-7 7 7-7 7",
    "down": "m6 9 6 6 6-6",
    "refresh": "M20 5v5h-5m5 0a8 8 0 1 0-1 7",
    "delayed": "M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0m9-5v5l3 2",
    "reviewing": "M3 11a8 8 0 1 0 16 0 8 8 0 0 0-16 0m14 6 5 5M8 11l2 2 4-4",
    "watching": "M2 12Q12 -3 22 12 12 27 2 12Zm7 0a3 3 0 1 0 6 0 3 3 0 1 0-6 0",
    "blocked": "M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 7v6m0 3v.2",
    "ignored": "M4 4l16 16M2 12a10 10 0 0 0 14 6M8 6q8-3 14 6l-2 3",
    "shield": "M12 2 4 5v6q0 7 8 11 8-4 8-11V5Zm-4 10 3 3 5-6",
    "repo": "M5 19V5q0-2 2-2h12v18H7a2 2 0 1 1 0-4h12M9 7h6",
}


def _icon(name):
    return (f'<svg class="rv-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            f'<path d="{_ICONS[name]}"/></svg>')


def _repo(value):
    return isinstance(value, str) and REPO.fullmatch(value) and value.split("/")[1] not in {".", ".."}


def _snapshot(public_state: Path) -> dict:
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
    state = _snapshot(public_state)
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


def _heading(delay):
    policy = ""
    if type(delay) is int and 0 <= delay <= 86400:
        wait = f"{_duration(delay)} after a push" if delay else "Immediate after a push"
        policy = (
            f'<div class="rv-policy">{_icon("delayed")}<span>{wait}</span>'
            '<span>Instant on comments and re‑requests</span></div>'
        )
    return f'<div class="rv-heading">{_LANDSCAPE}<h1>Reviews</h1>{policy}</div>'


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
    return f'<span class="rv-status">{_icon(status)}{label}</span>', detail


def _identity(item):
    repo, number = item["repo"], item["number"]
    title = escape(item.get("title") or "Untitled pull request")
    author = escape(item.get("author") or "unknown")
    link = f"https://github.com/{repo}/pull/{number}"
    verdict = _OUTCOME.get(str(item.get("review_outcome")), "")
    return (
        f'<span class="rv-mark">{_icon("pull")}</span><span class="rv-info">'
        f'<a class="rv-title" href="{escape(link)}">{title}&nbsp;{_icon("external")}</a>'
        f'<span class="rv-meta"><span>{escape(repo)} <b>#{number}</b></span><span>@{author}</span>'
        + (f'<span>{verdict}</span>' if verdict else "") + '</span></span>'
    )


def _pending(item, token):
    label = f'{item["repo"]} #{item["number"]}'
    skip = _form(token, "id", item["id"], '<button class="rv-text" name="action" value="ignore">Ignore</button>',
                 f"Ignore {label}")
    decide = _form(token, "id", item["id"], (
        '<label><input type="radio" name="action" value="approve" checked>'
        '<span><strong>This PR only</strong><small>Until it closes</small></span></label>'
        '<label class="rv-trust"><input type="radio" name="action" value="trust">'
        '<span><strong>Trust repository</strong><small>Current and future requests</small></span></label>'
        '<button class="rv-accept" type="submit"><span>Review PR</span>'
        f'<span>Trust &amp; review</span>{_icon("arrow")}</button>'
    ), f"Allow GitHub reviews for {label}")
    return (f'<div class="rv-card rv-pending"><div class="rv-row">{_identity(item)}{skip}</div>'
            f'{decide}</div>')


def _active(item, token, now):
    repo, number = item["repo"], item["number"]
    review = item.get("review_url")
    link = f"https://github.com/{repo}/pull/{number}"
    latest = ""
    if isinstance(review, str) and re.fullmatch(re.escape(link) + r"#pullrequestreview-[1-9][0-9]*", review, re.I):
        count = item.get("review_round")
        prefix = f"Round {count} · " if type(count) is int and count > 0 else ""
        latest = f'<span>{prefix}<a href="{escape(review)}">Latest review {_icon("external")}</a></span>'
    stop = _form(token, "id", item["id"],
                 '<button name="action" value="ignore" class="rv-text">Stop watching</button>',
                 f"Stop watching {repo} #{number}")
    status, timing = _status(item, now)
    detail = f'<span class="rv-detail">{escape(item["detail"])}</span>' if item.get("detail") else ""
    return (
        f'<details class="rv-item rv-{item["status"]}"><summary class="rv-row">'
        f'{_identity(item)}{status}{_icon("down")}{detail}</summary>'
        f'<div class="rv-controls">{latest}{timing}{stop}</div></details>'
    )


def _trusted(repo, token, *, configured):
    control = '<span class="rv-origin">From configuration</span>' if configured else _form(
        token, "repo", repo, '<button class="rv-text" name="action" value="revoke">Revoke trust</button>',
        f"Manage {repo}",
    )
    return f'<div class="rv-repo">{_icon("repo")}<strong>{escape(repo)}</strong>{control}</div>'


def _count(number):
    return f'<span class="rv-count">{number}</span>'


def render(public_state: Path, token: str, *, queued: bool) -> str:
    state = _snapshot(public_state)
    heading = _heading(state.get("delay_seconds"))
    if state.get("error"):
        return heading + f'<div class="banner error" role="alert">{escape(state["error"])}</div>'
    if state.get("paused_by_policy"):
        return heading + (
            '<div class="panel panel-pad">Automatic reviews are paused by the shared policy. '
            'Check <code>[reviews]</code> on the configured GitHub branch.</div>'
        )
    if not state:
        return heading + (
            '<div class="panel panel-pad">Automatic reviews are off or the worker has not reported yet. '
            'Set <code>enabled = true</code> under <code>[reviews]</code> in the worker configuration.</div>'
        )
    pending, active, ignored = [], [], []
    now = time()
    for item in state["requests"]:
        if item["status"] == "pending":
            pending.append(_pending(item, token))
        elif item["status"] == "ignored":
            ignored.append(f'<div class="rv-row">{_identity(item)}</div>')
        else:
            active.append(_active(item, token, now))
    trusted = [_trusted(repo, token, configured=False) for repo in state["trusted_repos"]]
    trusted.extend(_trusted(repo, token, configured=True) for repo in state["configured_repos"])
    if queued:
        heading += ('<div class="banner token" role="status">Decision queued. '
                    '<a href="/reviews">Refresh</a> to see the worker’s update.</div>')
    return (
        heading + f'<section><h2>Needs approval {_count(len(pending))}'
        f'<a href="/reviews" class="rv-refresh">{_icon("refresh")}Refresh</a></h2>'
        + ("".join(pending) or '<div class="rv-empty">No requests waiting for approval.</div>')
        + f'</section><section><h2>In progress {_count(len(active))}</h2>'
        + (f'<div class="rv-card">{"".join(active)}</div>' if active else
           '<div class="rv-empty">No pull requests under review.</div>')
        + '</section><div class="rv-card rv-settings"><details>'
        + f'<summary>{_icon("shield")}Trusted repositories {_count(len(trusted))}{_icon("down")}</summary>'
        + ("".join(trusted) or '<div class="rv-empty">No repositories approved for automatic reviews.</div>')
        + '</details>'
        + (f'<details><summary>{_icon("ignored")}Ignored {_count(len(ignored))}{_icon("down")}</summary>'
           f'{"".join(ignored)}</details>' if ignored else "") + '</div>'
    )
