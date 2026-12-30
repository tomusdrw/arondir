"""Server-rendered task conversations and Markdown uploads for the dashboard."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import NamedTuple

from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request

from .conversations import Conflict, Conversations, UnknownConversation, check_access
from .coordination import AUTORESEARCH, PR_MAINTENANCE, REVIEW
from .dashboard_autoresearch import _HttpError
from .dashboard_runs import source_for_url
from .inbox import InboxClient, _repo_from_pr_url
from .task_plans import PlanError
from .task_specs import MAX_SPEC_BYTES, OPTIONS, PR_TYPES, TaskPolicyError, checked_job_type
from .ui import (
    TaskChoice, escape, format_time, humanize_label, icon, page_heading, refresh_link, render_markdown,
    section_heading, status_pill,
)


class Task(NamedTuple):
    label: str
    glyph: str
    draft_label: str
    submit_label: str
    description: str = ""


_TASKS = {
    "implementation": Task("Implementation", "file", "Specification", "Start implementation",
                           "Describe a change in a repository"),
    REVIEW: Task("PR review", "reviewing", "Review scope", "Start review", "Check an open pull request"),
    PR_MAINTENANCE: Task("PR handoff", "pull", "Handoff context", "Hand off PR",
                         "Delegate follow-up work on a pull request"),
    AUTORESEARCH: Task("Autoresearch", "flask", "Research goal", "Start research", "Optimize a measurable goal"),
}
_OPTION_FIELDS = set().union(*OPTIONS.values())


def _task(kind: str) -> Task:
    return _TASKS.get(kind) or Task(humanize_label(kind), "file", "Specification", "Start task")


def _check_draft_access(caps, kind):
    check_access(caps, write=True)
    checked_job_type(kind, caps)


def task_choices(caps, *, direct_research):
    choices = []
    for kind, task in _TASKS.items():
        if kind == AUTORESEARCH and direct_research:
            href = "/autoresearch/new"
        else:
            try:
                _check_draft_access(caps, kind)
            except ValueError:
                continue
            href = f"/tasks/new/{kind}"
        choices.append(TaskChoice(task.label, task.glyph, task.description, href))
    return choices


def _draft_heading(task):
    return page_heading(task.label, back=("/", "All tasks"), meta_html=f'{icon(task.glyph)}{task.description}')


def new_draft(caps, kind, token, fields=None):
    if kind not in _TASKS:
        raise _HttpError(404, "Unknown task type.")
    try:
        _check_draft_access(caps, kind)
    except ValueError:
        if fields is None:
            raise
        # A policy change can prevent redisplaying a form the user already filled.
        return unsaved_edits(fields)
    task = _TASKS[kind]
    heading = _draft_heading(task) if fields is None else ""
    fields = fields or {}
    if kind in PR_TYPES:
        target = (
            '<label for="pr-url">GitHub pull request URL</label>'
            '<input type="url" id="pr-url" name="pr_url" placeholder="https://github.com/owner/repo/pull/42" '
            f'value="{escape(fields.get("pr_url", ""))}" required>'
        )
    else:
        options = "".join(
            f'<option value="{escape(repo)}"></option>' for repo in caps.get("allowed_repos", []) if "*" not in repo
        )
        target = (
            '<label for="repo">Repository</label>'
            '<input type="text" id="repo" name="target_repo" list="repos" placeholder="owner/repo" '
            f'value="{escape(fields.get("target_repo", ""))}" required><datalist id="repos">{options}</datalist>'
        )
    optional = kind in PR_TYPES
    return (
        heading + '<form class="ui-card ui-card-pad chat-new" method="post" action="/chat" enctype="multipart/form-data">'
        + _hidden(token) + f'<input type="hidden" name="job_type" value="{escape(kind)}">'
        f'<div class="field">{target}</div>'
        f'<div class="field"><label for="draft">{task.draft_label}{" (optional)" if optional else ""}</label>'
        f'<textarea id="draft" name="draft" rows="6"{"" if optional else " required"}>'
        f'{escape(fields.get("draft", ""))}</textarea></div>'
        '<div class="chat-actions"><span class="help">Review the draft and settings in Chat before starting.</span>'
        f'<button type="submit">Create draft {icon("arrow")}</button></div></form>'
    )


async def parse_form(request: Request, raw: bytes) -> dict[str, str]:
    """Parse only the bytes already bounded by the dashboard's request reader."""
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() not in {
        "multipart/form-data", "application/x-www-form-urlencoded",
    }:
        raise _HttpError(415, "Expected an HTML form.")

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    fields = {}
    try:
        async with Request(request.scope, receive).form(max_files=1, max_fields=24) as form:
            for name, value in form.multi_items():
                if name in fields:
                    raise _HttpError(400, "Duplicate form field.")
                if isinstance(value, UploadFile):
                    if name != "spec_file" or (value.filename and Path(value.filename).suffix.lower() not in {
                        ".md", ".markdown", ".txt",
                    }):
                        raise _HttpError(400, "Upload a Markdown or plain text file.")
                    contents = await value.read(MAX_SPEC_BYTES + 1)
                    if len(contents) > MAX_SPEC_BYTES:
                        raise _HttpError(413, "The file exceeds 32 KiB.")
                    if value.filename and not contents.strip():
                        raise _HttpError(400, "The uploaded file is empty.")
                    value = contents.decode("utf-8-sig")
                fields[name] = value
    except UnicodeDecodeError as exc:
        raise _HttpError(400, "Save the specification as UTF-8 before uploading.") from exc
    except (HTTPException, ValueError, LookupError) as exc:
        raise _HttpError(400, "Invalid form or file upload.") from exc
    return fields


def _options(form: dict) -> dict:
    options = {}
    for key in _OPTION_FIELDS & form.keys():
        value = form[key].strip()
        if key in {"max_minutes", "max_iterations"}:
            if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
                raise ValueError(f"{humanize_label(key)} must be a positive number.")
            value = int(value)
        if key in {"open_pr", "publish_review"}:
            if value not in {"true", "false"}:
                raise ValueError("Invalid publication choice.")
            value = value == "true"
        options[key] = value
    return options


def post(inbox: InboxClient, cid: str | None, form: dict) -> str:
    chats = Conversations(inbox, "dashboard")
    message = form.get("message", "").strip()
    if cid is None:
        kind = form.get("job_type")
        target = form.get("pr_url" if kind in PR_TYPES else "target_repo", "").strip()
        spec = form.get("spec_file", "") or (form.get("draft", "") if kind else "")
        chat = chats.start(kind, target, spec=spec, message=message)
        return f'/chat/{chat["conversation_id"]}'
    action = form.get("action")
    if not re.fullmatch(r"[0-9]{1,10}", form.get("revision", "")):
        raise ValueError("Missing or invalid draft revision.")
    revision = int(form["revision"])
    if action == "stop":
        try:
            chats.stop(cid, revision)
        except Conflict:
            if chats.get(cid)["status"] == "waiting":
                raise
    elif action == "retry":
        if message:
            raise ValueError("Send or clear the unsent message before retrying.")
        chats.retry(cid, revision, draft=form.get("draft"), options=_options(form))
    elif action == "reply":
        if not message:
            raise ValueError("Enter a message to send to Arondir.")
        chats.reply(cid, revision, message, draft=form.get("draft"), options=_options(form))
    elif action in {"submit", "save"}:
        if message:
            raise ValueError("Send or clear the unsent message before saving or starting work.")
        change = chats.submit if action == "submit" else chats.reply
        change(cid, revision, draft=form.get("draft"), options=_options(form))
    else:
        raise ValueError("Unknown conversation action.")
    return f"/chat/{cid}?saved=1" if action == "save" else f"/chat/{cid}"


def error_page(exc: Exception, cid: str | None, *, kind=None) -> tuple[str, int]:
    if isinstance(exc, _HttpError):
        status, message = exc.status, exc.message
    elif isinstance(exc, OSError):
        status, message = 503, "Conversation storage is unavailable."
    elif type(exc) is ValueError or isinstance(exc, (UnknownConversation, Conflict, PlanError, TaskPolicyError)):
        status = 404 if isinstance(exc, UnknownConversation) else 409 if isinstance(exc, Conflict) else 400
        message = str(exc)
    else:
        # Exception messages may contain paths, payloads or private task data.
        print(f"Chat request failed ({type(exc).__name__})", file=sys.stderr)
        status, message = 500, "Chat could not handle this request. Reload the page and try again."
    back = ("/chat", "Back to Chat")
    if cid and re.fullmatch(r"[0-9a-f]{32}", cid) and status != 404:
        back = (f"/chat/{cid}", "Back to conversation")
    heading = _draft_heading(_TASKS[kind]) if kind in _TASKS else page_heading("Chat", back=back)
    return heading + f'<div role="alert" class="banner error">{escape(message)}</div>', status


def _hidden(token, revision=None):
    csrf = f'<input type="hidden" name="_csrf" value="{escape(token)}">'
    if revision is not None:
        csrf += f'<input type="hidden" name="revision" value="{int(revision)}">'
    return csrf


def unsaved_edits(form: dict) -> str:
    """Keep edits available for copying without offering a stale submit button."""
    fields = ("target_repo", "pr_url", "draft", "message", *sorted(_OPTION_FIELDS))
    edits = [
        f'<details class="diag-box" open><summary>{escape(humanize_label(key))}</summary>'
        f'<pre class="diag">{escape(form[key])}</pre></details>'
        for key in fields if form.get(key)
    ]
    if not edits:
        return ""
    return (
        section_heading("Unsaved changes")
        + "<p>Copy any changes you want to keep before leaving this page.</p>"
        + "".join(edits)
    )


def correction_form(inbox, cid, fields, token):
    """Redisplay unsaved input only for validated, same-origin form submissions."""
    caps = inbox.capabilities()
    if cid is None:
        if "draft" in fields and fields.get("job_type") in _TASKS:
            return new_draft(caps, fields["job_type"], token, fields)
        hint = '<p>Choose the specification file again before continuing.</p>' if fields.get("spec_file") else ""
        return hint + _new_task(caps, token, fields)
    chat = Conversations(inbox, "dashboard").get(cid)
    if "tasks" in chat:
        return _conversation(chat, token, message=fields.get("message", ""))
    if str(chat["revision"]) != fields.get("revision") or chat["status"] not in {"draft", "failed"}:
        return ""
    chat["draft"] = fields.get("draft", chat["draft"])
    for key in OPTIONS.get(chat["job_type"], set()) & fields.keys():
        chat["options"][key] = fields[key]
    return _editor(chat, caps, token, message=fields.get("message", ""))


def _new_task(caps, token, fields=None):
    fields = fields or {}
    try:
        check_access(caps, write=True)
    except ValueError as exc:
        return f'<div class="banner notice" role="status">{escape(exc)}</div>'
    return (
        '<section>' + section_heading("What would you like to do?")
        + '<form class="ui-card ui-card-pad chat-new" method="post" action="/chat" enctype="multipart/form-data">'
        + _hidden(token)
        + '<div class="field"><label for="message">Message to Arondir</label>'
        '<textarea id="message" name="message" rows="4" '
        'placeholder="Add CSV export to the order history in acme/shop and review the resulting PR.">'
        f'{escape(fields.get("message", ""))}</textarea></div>'
        '<div class="chat-actions"><div class="chat-upload">'
        '<label for="spec_file">Attach a spec</label>'
        '<input id="spec_file" type="file" name="spec_file" accept=".md,.markdown,.txt" aria-describedby="file-help">'
        '<span class="help" id="file-help">Markdown or text · up to 32 KiB</span></div>'
        f'<button type="submit">{icon("send")}Send</button></div></form></section>'
    )


def _recent(chats):
    items = chats.recent()
    if not items:
        return ""
    rows = []
    for row in items:
        task = _task(row["job_type"])
        status = row["status"]
        variant = {"waiting": "open", "draft": "muted", "failed": "attention"}.get(status, "")
        meta = f'<span>{escape(row["target_repo"])}</span><span>{escape(task.label)}</span>'
        if not row["job_type"]:
            count = row["task_count"]
            meta = f'<span>{count} task{"s" if count != 1 else ""} started</span>' if count else ""
            status = {"waiting": "Waiting for Arondir", "draft": "In conversation", "submitted": "Started"}.get(status, status)
        title = row["summary"].partition("\n")[0].lstrip("# ") or task.label
        rows.append(
            f'<a class="ui-row ui-list-row ui-row-nav" href="/chat/{escape(row["conversation_id"])}">'
            f'<span class="ui-mark">{icon(task.glyph if row["job_type"] else "chat")}</span><span class="ui-info">'
            f'<span class="ui-title">{escape(title)}</span>'
            f'<span class="ui-meta">{meta}</span></span>'
            f'<span class="ui-side">{status_pill(humanize_label(status), variant)}{format_time(row["updated_at"])}</span>'
            f'{icon("chevron-right", cls="ui-row-chevron")}</a>'
        )
    return (
        '<section>' + section_heading("Recent conversations", count=len(items))
        + f'<div class="ui-card">{"".join(rows)}</div></section>'
    )


def _edit_options(chat, caps, *, disabled=False):
    opts = chat["options"]
    kind = chat["job_type"]
    dis_attr = " disabled" if disabled else ""

    def field(name, label, *, limit=None, long=False):
        value = escape(opts.get(name, ""))
        attrs = f'id="{name}" name="{name}"{dis_attr}'
        if long:
            control = f'<textarea {attrs} rows="2">{value}</textarea>'
        else:
            attr = f'type="number" min="1" max="{int(limit)}" required' if limit else 'type="text"'
            control = f'<input {attr} {attrs} value="{value}">'
        return f'<div class="field"><label for="{name}">{label}</label>{control}</div>'

    def select(name, label, choices):
        selected = str(opts.get(name, "")).lower()
        items = "".join(
            f'<option value="{value}"{" selected" if selected == value else ""}>{text}</option>'
            for value, text in choices
        )
        return (
            f'<div class="field"><label for="{name}">{label}</label>'
            f'<select id="{name}" name="{name}"{dis_attr}>{items}</select></div>'
        )

    if kind == REVIEW:
        return select("publish_review", "Review visibility", [
            ("false", "Private findings only"), ("true", "Publish review on GitHub"),
        ])
    if kind == PR_MAINTENANCE:
        return (
            field("initial_instruction", "First action (optional)", long=True)
            + '<p class="help">Context is for reference. Add an action here to request an immediate change.</p>'
        )
    if kind not in {"implementation", AUTORESEARCH}:
        return ""
    controls = field("base_branch", "Base branch")
    main = ""
    if kind == AUTORESEARCH:
        ar = caps["autoresearch"]
        main = (
            '<div class="form-grid">'
            + field("max_iterations", "Max iterations", limit=ar.get("max_iterations_limit", 100))
            + field("max_minutes", "Max minutes", limit=ar.get("max_minutes_limit", 480))
            + '</div>'
            + select("open_pr", "On improvement", [("true", "Open a pull request"), ("false", "Keep results local")])
        )
        controls += (
            field("public_title", "Public PR title")
            + field("measure_cmd", "Measurement command", long=True)
            + field("checks_cmd", "Checks command", long=True)
            + field("metric_name", "Metric name") + field("metric_unit", "Unit")
            + select("metric_direction", "Metric direction", [
                ("", "Automatic"), ("lower", "Lower is better"), ("higher", "Higher is better"),
            ])
        )
    else:
        controls += field("title", "Task title") + field("source_issue_url", "Source issue URL")
    expanded = " open" if opts.keys() - {"max_minutes", "max_iterations", "open_pr"} else ""
    return (
        main + f'<details class="ui-advanced"{expanded}><summary>Task settings'
        f'{icon("down", cls="ui-icon ui-chevron")}</summary><div class="ui-advanced-body">{controls}</div></details>'
    )


def _transcript(chat):
    rows = []
    messages = chat["messages"]
    failed = chat["status"] == "failed"
    if failed and messages and messages[-1]["role"] == "user":
        # Older workers saved the request without an assistant explanation.
        code = chat.get("model_http_status")
        problem = f"The local model returned HTTP {code}." if type(code) is int else "I couldn't finish this reply."
        messages = [*messages, {"role": "assistant", "content": problem + " You can retry your last message here."}]
    for index, msg in enumerate(messages):
        agent = msg["role"] == "assistant"
        retry = failed and index == len(messages) - 1
        alert = ' role="alert"' if retry else ""
        button = ('<button name="action" value="retry" class="ui-btn-secondary btn-sm chat-retry">'
                  f'{icon("refresh")}Retry reply</button>') if retry else ""
        rows.append(
            f'<article class="chat-turn{" chat-agent" if agent else ""}">'
            f'<strong>{"Arondir" if agent else "You"}</strong>'
            + (f'<div class="chat-text markdown"{alert}>{render_markdown(msg["content"])}</div>'
               if agent else f'<div class="chat-text"{alert}>{escape(msg["content"])}</div>')
            + f'{button}</article>'
        )
    if "tasks" in chat and chat["draft"]:
        rows[0] = rows[0].removesuffix("</article>") + (
            '<details class="chat-attachment"><summary>Specification '
            f'{icon("down", cls="ui-icon ui-chevron")}</summary><pre class="diag">{escape(chat["draft"])}</pre>'
            '</details></article>'
        )
    if not rows:
        return '<p class="ui-empty">Your draft is ready to edit. Ask Arondir to refine it or start the task.</p>'
    if len(rows) > 4:
        rows = [
            '<details class="chat-previous"><summary>Earlier messages '
            f'{icon("down", cls="ui-icon ui-chevron")}</summary>{"".join(rows[:-4])}</details>', *rows[-4:],
        ]
    return "".join(rows)


def _waiting_bar():
    return (
        '<div class="ui-card-pad chat-actions">'
        f'<span role="status">{status_pill("Waiting for Arondir", "open", icon_name="delayed")}</span>'
        '<button class="ui-btn-secondary" name="action" value="stop">Stop waiting</button></div>'
    )


def _editor(chat, caps, token, *, message=""):
    task = _task(chat["job_type"])
    waiting = chat["status"] == "waiting"
    if waiting:
        conversation_footer = _waiting_bar()
        draft_pill = status_pill("Updating", "open")
        draft_attrs = 'id="draft" rows="10" readonly'
        note = "Waiting for Arondir’s reply. Select Stop waiting to edit or start now."
        disabled_attr = " disabled"
    else:
        conversation_footer = (
            '<div class="ui-card-pad chat-compose"><div class="field"><label for="message">Message to Arondir</label>'
            '<textarea id="message" name="message" placeholder="Answer a question or suggest a change.">'
            f'{escape(message)}</textarea></div>'
            '<div class="chat-actions"><span class="help">The agent sees your draft edits.</span>'
            f'<button name="action" value="reply" class="ui-btn-secondary">{icon("send")}Send</button></div>'
            '</div>'
        )
        draft_pill = status_pill("Draft", "muted")
        draft_attrs = 'name="draft" id="draft" rows="10"'
        note = {
            "implementation": "Arondir can open a pull request for this change.",
            PR_MAINTENANCE: "Arondir can push fixes to this PR. Auto-merge is off.",
            REVIEW: "Only a published review is sent to GitHub.",
            AUTORESEARCH: "The worker stops when it reaches either limit.",
        }.get(chat["job_type"], "Only the draft and settings go to the worker.")
        disabled_attr = ""
    return (
        '<form class="chat-layout" method="post" enctype="multipart/form-data">'
        + _hidden(token, chat["revision"])
        + '<div>' + section_heading("Conversation")
        + f'<div class="ui-card">{_transcript(chat)}{conversation_footer}</div></div><div>'
        + section_heading("Task draft", action_html=draft_pill)
        + '<div class="ui-card ui-card-pad chat-editor">'
        f'<div class="field"><label for="draft">{escape(task.draft_label)}</label>'
        f'<textarea {draft_attrs}>{escape(chat["draft"])}</textarea></div>'
        + _edit_options(chat, caps, disabled=waiting)
        + f'<p class="help chat-note">{escape(note)}</p><div class="actions chat-actions">'
        f'<button type="submit" class="ui-btn-secondary" name="action" value="save"{disabled_attr}>Save draft</button>'
        f'<button type="submit" name="action" value="submit"{disabled_attr}>{escape(task.submit_label)}{icon("arrow")}</button>'
        '</div></div></div></form>'
    )


def _stage_pill(job):
    stage = job.get("stage") or job.get("status") or "unavailable"
    variant = "open"
    if stage in {"completed", "reviewed", "merged", "finished", "done"}:
        variant = ""
    elif stage in {"rejected", "failed", "blocked", "unavailable"}:
        variant = "attention"
    elif stage in {"cancelled", "canceled", "withdrawn", "pr_closed"}:
        variant = "muted"
    label = "Waiting for earlier tasks" if stage == "waiting_for_dependency" else humanize_label(stage)
    return status_pill(label, variant)


def _job_details(job_id, job, show_research):
    parts = [f'<div class="chat-job"><code>{escape(job_id)}</code></div>']
    if job.get("blocker"):
        parts.append(f'<p role="alert">{escape(job["blocker"])}</p>')
    if job.get("progress_summary"):
        parts.append(f'<p>{escape(job["progress_summary"])}</p>')
    if review := job.get("review_result"):
        parts.append(f'<h3>{escape(humanize_label(review["verdict"]))}</h3><p>{escape(review["body"])}</p>')
        for item in review.get("findings", []):
            parts.append(
                f'<code>{escape(item.get("path"))} · {escape(item.get("line"))}</code>'
                f'<p>{escape(item.get("body"))}</p>'
            )
    links = []
    pr_repo = _repo_from_pr_url(job.get("pr_url"))
    if pr_repo:
        pr_url, _, pr_num = source_for_url(pr_repo, job.get("pr_url"))
        if pr_url:
            links.append(
                f'<a href="{escape(pr_url)}" rel="noopener noreferrer">'
                f'View pull request #{escape(pr_num)} {icon("external")}</a>'
            )
    else:
        issue_url, _, issue_num = source_for_url(str(job.get("target_repo") or ""), job.get("source_issue_url"))
        if issue_url:
            links.append(
                f'<a href="{escape(issue_url)}" rel="noopener noreferrer">'
                f'View issue #{escape(issue_num)} {icon("external")}</a>'
            )
    research = job.get("progress", {}).get("autoresearch_job_id")
    if show_research and isinstance(research, str) and re.fullmatch(r"[a-f0-9]{32}", research):
        links.append(f'<a href="/autoresearch/{research}">View experiments</a>')
    runs = job.get("run_ids") or []
    if runs and re.fullmatch(r"[a-f0-9]{32}", runs[-1]):
        links.append(f'<a href="/runs/{runs[-1]}">View latest run</a>')
    if links:
        parts.append('<div class="actions">' + "".join(links) + '</div>')
    return "".join(parts)


def _refresh(chat):
    return refresh_link(f'/chat/{chat["conversation_id"]}')


def _job(chats, chat, show_research):
    job_id = chat["job_id"]
    job = chats.inbox.get_job(job_id, include_events=False) or {}
    parts = [
        section_heading("Task status", action_html=_refresh(chat)),
        '<div class="ui-card ui-card-pad">', _stage_pill(job), _job_details(job_id, job, show_research),
        f'<a class="ui-refresh" href="/?focus=mcp%3A{escape(job_id)}">View in Tasks {icon("arrow")}</a>',
    ]
    parts.append("</div>")
    parts.append(f'<details class="diag-box"><summary>Submitted draft</summary><pre class="diag">{escape(chat["draft"])}</pre></details>')
    if chat["messages"]:
        parts.append('<section class="chat-history">' + section_heading("Conversation") + f'<div class="ui-card">{_transcript(chat)}</div></section>')
    return "".join(parts)


def _task_row(task, index, *, show_research=False):
    kind = task["job_type"]
    display = _task(kind)
    opts = task["options"]
    target = task["target_repo"]
    _, _, pr_num = source_for_url(task["target_repo"], task["pr_url"])
    if pr_num:
        target += f" #{pr_num}"
    elif task["pr_from"]:
        target += f' · PR from task {task["pr_from"]}'
    info = [display.label, target]
    after = [str(n) for n in task["depends_on"] if n != task["pr_from"]]
    if after:
        info.append("After " + ("task " if len(after) == 1 else "tasks ") + ", ".join(after))
    if kind == AUTORESEARCH:
        info.append(f'Up to {opts["max_iterations"]} iterations or {opts["max_minutes"]} min')
        info.append("Can open a PR" if opts["open_pr"] else "No PR")
    elif kind == PR_MAINTENANCE:
        info.append("Can push fixes")
    elif kind == REVIEW:
        info.append("Private")
    elif kind == "implementation":
        info.append("Can open a PR")
    details = ""
    if "job" in task:
        details = _job_details(task["job_id"], task["job"], show_research)
    setting_rows = []
    for k, v in opts.items():
        if k in {"max_iterations", "max_minutes", "open_pr", "publish_review"}:
            continue
        rendered = escape(str(v))
        if k == "source_issue_url":
            url, label, num = source_for_url(task["target_repo"], v)
            if url:
                rendered = (
                    f'<a class="ui-source-link" href="{escape(url)}" rel="noopener noreferrer">'
                    f'{escape(label)} #{escape(num)} {icon("external")}</a>'
                )
        setting_rows.append(f"<dt>{escape(humanize_label(k))}</dt><dd>{rendered}</dd>")
    settings = "".join(setting_rows)
    if settings:
        details += f'<dl class="meta-grid">{settings}</dl>'
    stage = _stage_pill(task["job"]) if "job" in task else ""
    return (
        f'<details class="chat-task" data-key="{escape(task.get("job_id", index))}"><summary class="ui-row ui-list-row">'
        f'<span class="ui-mark">{icon(display.glyph)}</span><span class="ui-info">'
        f'<span class="ui-title">{index}. {escape(task["title"])}</span>'
        '<span class="ui-meta">' + "".join(f'<span>{escape(label)}</span>' for label in info) + '</span>'
        f'{stage}</span>{icon("down", cls="ui-icon ui-chevron")}</summary>'
        f'<div class="chat-brief">{details}<pre class="diag">{escape(task["draft"])}</pre></div></details>'
    )


def _conversation(chat, token, *, message=""):
    waiting = chat["status"] == "waiting"
    tasks = chat["tasks"] if chat["status"] in {"draft", "waiting"} else []
    proposal = ""
    if tasks:
        label = "Start task" if len(tasks) == 1 else f"Start {len(tasks)} tasks"
        hint = "Waiting for Arondir’s update." if waiting else "You can ask for changes below. Auto-merge is off."
        disabled_attr = " disabled" if waiting else ""
        proposal = (
            '<div class="chat-proposal">' + section_heading("Proposed tasks", count=len(tasks))
            + "".join(_task_row(t, i) for i, t in enumerate(tasks, 1))
            + f'<div class="chat-actions"><span class="help">{hint}</span>'
            f'<button type="submit" name="action" value="submit"{disabled_attr}>{label}{icon("arrow")}</button></div></div>'
        )
    if chat["status"] == "submitted":
        count = len(chat["batches"][-1]["tasks"])
        label = "1 task queued" if count == 1 else f"{count} tasks queued"
        proposal = (
            f'<div class="chat-receipt" role="status">{icon("check")}{label}'
            f'<a href="#started">View progress {icon("down")}</a></div>'
        )
    if waiting:
        footer = _waiting_bar()
    else:
        secondary = ' class="ui-btn-secondary"' if tasks else ""
        footer = (
            '<div class="ui-card-pad chat-compose"><div class="field"><label for="message">Message to Arondir</label>'
            '<textarea id="message" name="message" rows="2" placeholder="Reply or ask for a change.">'
            f'{escape(message)}</textarea></div>'
            f'<button name="action" value="reply"{secondary}>{icon("send")}Send</button></div>'
        )
    return (
        '<form class="ui-card chat-thread" method="post" enctype="multipart/form-data">'
        + _hidden(token, chat["revision"]) + _transcript(chat) + proposal + footer + '</form>'
    )


def _started(chat, show_research):
    sections = []
    for batch in reversed(chat["batches"]):
        tasks = batch["tasks"]
        key = batch.get("plan_id", len(chat["batches"]) - len(sections))
        heading = "Started tasks" if not sections else "Earlier tasks"
        sections.append(
            f'<section data-key="{escape(key)}">'
            + section_heading(heading, count=len(tasks), action_html="" if sections else _refresh(chat))
            + '<div class="ui-card">' + "".join(
                _task_row(t, i, show_research=show_research) for i, t in enumerate(tasks, 1)
            ) + '</div></section>'
        )
    return '<div class="chat-history" id="started" data-refresh-scope>' + "".join(sections) + '</div>' if sections else ""


def render(
    inbox: InboxClient, cid: str | None, token: str, *, show_research: bool, saved: bool = False,
) -> tuple[str, int]:
    chats = Conversations(inbox, "dashboard")
    caps = inbox.capabilities()
    if cid is None:
        meta = f'{icon("chat")}<span>Describe your goal or attach a spec. Arondir will suggest the tasks.</span>'
        body = page_heading("Chat", landscape="chat", meta_html=meta) + _new_task(caps, token)
        if caps.get("worker_ready") and caps.get("enabled", True) and "jobs:read" in caps.get("max_scopes", ["jobs:read"]):
            body += _recent(chats)
        return body, 0
    chat = chats.get(cid, include_jobs=True)
    notice = ('<div class="banner token" role="status">Draft saved.</div>'
              if saved and chat["status"] != "submitted" else "")
    if "tasks" in chat:
        heading = page_heading("Conversation", back=("/chat", "All conversations"))
        body = heading + notice + '<section>' + _conversation(chat, token) + '</section>' + _started(chat, show_research)
        return body, 3 if chat["status"] == "waiting" else 0
    task = _task(chat["job_type"])
    target = chat["target_repo"]
    source_url, _, source_num = source_for_url(target, chat["pr_url"])
    if not source_url:
        source_url, _, source_num = source_for_url(target, chat.get("options", {}).get("source_issue_url"))
    if source_url:
        target_html = (
            f'<span><a class="ui-source-link" href="{escape(source_url)}" rel="noopener noreferrer">'
            f'{escape(target)} #{escape(source_num)} {icon("external")}</a></span>'
        )
    else:
        target_html = f"<span>{escape(target)}</span>"
    meta = f'{icon(task.glyph)}{target_html}<span>{format_time(chat["updated_at"])}</span>'
    heading = page_heading(task.label, meta_html=meta, back=("/chat", "All conversations"))
    if chat["status"] == "submitted":
        return heading + _job(chats, chat, show_research), 0
    return heading + notice + _editor(chat, caps, token), 3 if chat["status"] == "waiting" else 0
