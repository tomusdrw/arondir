"""Review approvals use the worker's read-only summary and a separate decision inbox."""
import hashlib
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from time import time

from . import ui
from .autoresearch_store import _atomic_write_json, _check_not_symlink, _read_json_file
from .dashboard_autoresearch import _HttpError
from .github import REPO
from .inbox import _read_json
from .ui import count_badge, escape, icon, page_heading, section_heading, status_pill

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
    meta_html = ""
    if type(delay) is int and 0 <= delay <= 86400:
        wait = f"{_duration(delay)} after a push" if delay else "Immediate after a push"
        meta_html = f'{icon("delayed")}<span>{wait}</span><span>Instant on comments and re‑requests</span>'
    return page_heading("Reviews", landscape="reviews", meta_html=meta_html)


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
        f'<div class="ui-card ui-pending"><div class="ui-row">{_identity(item, pending=True)}{skip}</div>'
        f'{decide}</div>'
    )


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
    detail = f'<span class="ui-detail">{escape(item["detail"])}</span>' if item.get("detail") else ""
    chevron = icon("down", cls="ui-icon ui-chevron")
    return (
        f'<details class="ui-item ui-{item["status"]}"><summary class="ui-row">'
        f'{_identity(item)}{status_html}{chevron}{detail}</summary>'
        f'<div class="ui-controls">{latest}{timing}{stop}</div></details>'
    )


def _trusted(repo, token, *, configured):
    control = '<span class="ui-origin">From configuration</span>' if configured else _form(
        token, "repo", repo, '<button class="ui-btn-text" name="action" value="revoke">Revoke trust</button>',
        f"Manage {repo}",
    )
    return f'<div class="ui-repo">{icon("repo")}<strong>{escape(repo)}</strong>{control}</div>'


def render(public_state: Path, token: str, *, queued: bool) -> str:
    state = _snapshot(public_state)
    heading = _heading(state.get("delay_seconds"))
    if state.get("error"):
        return heading + f'<div class="banner error" role="alert">{escape(state["error"])}</div>'
    if state.get("paused_by_policy"):
        return heading + (
            '<div class="ui-card ui-card-pad">Automatic reviews are paused by the shared policy. '
            'Check <code>[reviews]</code> on the configured GitHub branch.</div>'
        )
    if not state:
        return heading + (
            '<div class="ui-card ui-card-pad">Automatic reviews are off or the worker has not reported yet. '
            'Set <code>enabled = true</code> under <code>[reviews]</code> in the worker configuration.</div>'
        )
    pending, active, ignored = [], [], []
    now = time()
    for item in state["requests"]:
        if item["status"] == "pending":
            pending.append(_pending(item, token))
        elif item["status"] == "ignored":
            ignored.append(f'<div class="ui-row">{_identity(item)}</div>')
        else:
            active.append(_active(item, token, now))
    trusted = [_trusted(repo, token, configured=False) for repo in state["trusted_repos"]]
    trusted.extend(_trusted(repo, token, configured=True) for repo in state["configured_repos"])
    if queued:
        heading += (
            '<div class="banner token" role="status">Decision queued. '
            '<a href="/reviews">Refresh</a> to see the worker’s update.</div>'
        )
    refresh_link = f'<a href="/reviews" class="ui-refresh">{icon("refresh")}Refresh</a>'
    chevron = icon("down", cls="ui-icon ui-chevron")
    return (
        heading
        + f'<section>{section_heading("Needs approval", count=len(pending), action_html=refresh_link)}'
        + ("".join(pending) or '<div class="ui-empty-plain">No requests waiting for approval.</div>')
        + f'</section><section>{section_heading("In progress", count=len(active))}'
        + (f'<div class="ui-card">{"".join(active)}</div>' if active else
           '<div class="ui-empty-plain">No pull requests under review.</div>')
        + '</section><div class="ui-card ui-settings"><details>'
        + f'<summary>{icon("shield")}Trusted repositories {count_badge(len(trusted))}{chevron}</summary>'
        + ("".join(trusted) or '<div class="ui-empty">No repositories approved for automatic reviews.</div>')
        + '</details>'
        + (f'<details><summary>{icon("ignored")}Ignored {count_badge(len(ignored))}{chevron}</summary>'
           f'{"".join(ignored)}</details>' if ignored else "")
        + '</div>'
    )
