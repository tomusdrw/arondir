"""Server-rendered configuration editor, settings reference and assistant."""

import json
import re
import time
from difflib import unified_diff

from starlette.responses import RedirectResponse

from .config_chat import MERGE_MESSAGE
from .config_editor import EditorError
from .config_schema import SCHEMA
from .config_socket import request_editor
from .ui import (
    count_badge, escape, highlight_toml, highlight_toml_lines, icon, refresh_link,
    render_markdown, settings_heading, status_pill,
)


def _reference():
    groups: dict[str, tuple[dict, set[str]]] = {"Top level": ({}, set(SCHEMA["required"]))}
    for key, prop in SCHEMA["properties"].items():
        if prop["type"] == "object":
            if prop.get("properties"):
                groups[f"[{key}]"] = (prop["properties"], set(prop.get("required", ())))
            else:
                additional = prop["additionalProperties"]
                if additional.get("type") == "object" and additional.get("properties"):
                    placeholder = {"endpoints": "<name>", "models": "<label>"}.get(key, "<name>")
                    groups[f"[{key}.{placeholder}]"] = (
                        additional["properties"],
                        set(additional.get("required", ())),
                    )
                else:
                    groups[f"[{key}]"] = ({'"owner/repo"': additional}, set())
        else:
            groups["Top level"][0][key] = prop
    sections = []
    for section, (fields, required) in groups.items():
        rows = []
        for key, prop in fields.items():
            hints = ["list of strings" if prop["type"] == "array" else prop["type"]]
            if key in required:
                hints.append("required")
            if "default" in prop:
                hints.append("default " + json.dumps(prop["default"]))
            if "minimum" in prop:
                hints.append(f"{prop['minimum']}–{prop['maximum']}" if "maximum" in prop else f"≥ {prop['minimum']}")
            if "enum" in prop:
                hints.append(" / ".join(prop["enum"]))
            rows.append(
                f'<div><dt>{escape(key)}</dt><dd>{escape(prop["description"])}'
                f'<small>{escape(" · ".join(hints))}</small></dd></div>'
            )
        sections.append(
            f'<details><summary>{escape(section)}{icon("down", cls="ui-icon ui-chevron")}</summary><dl>{"".join(rows)}</dl></details>'
        )
    return "".join(sections)


_STARTERS = ("Which repositories can Arondir review?", "Set the review delay to 15 minutes.")
_REPAIR = "Propose a repair for the validation error in my draft."
_CHEVRON = icon("down", cls="ui-icon ui-chevron")


def _preview(text, error_line=None):
    """Render a numbered snapshot of the validation input, with context around an error."""
    lines = highlight_toml_lines(text)
    start = max(0, error_line - 3) if error_line else 0
    end = error_line + 2 if error_line else len(lines)
    rows = []
    for number, source in enumerate(lines[start:end], start + 1):
        if number == error_line:
            source = f"<mark>{source or ' '}</mark>"
        rows.append(f'<span class="config-preview-ln" aria-hidden="true">{number:4}  </span>{source}')
    return '<pre class="config-preview" tabindex="0">' + "\n".join(rows) + '</pre>'


def _matches(turn, draft):
    return turn["draft"] == draft["text"] and (not turn["revision"] or turn["revision"] == draft["revision"])


_DIFF_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _proposal(turn, draft):
    proposed = turn["result"]["text"]
    if not proposed:
        return ""
    # If Git already contains the merged result, show what adopting it changes in the draft.
    latest = turn["result"].get("latest")
    before = latest if latest is not None and latest != proposed else turn["draft"]
    before_lines = highlight_toml_lines(before)
    after_lines = highlight_toml_lines(proposed)
    lines = unified_diff(before.splitlines(), proposed.splitlines(), n=1, lineterm="")
    diff = []
    old_idx = new_idx = 0
    for index, line in enumerate(lines):
        if index < 2:
            continue
        if index == 102:
            diff.append("… See full proposal below.")
            break
        hunk = _DIFF_HUNK.match(line)
        if hunk:
            old_idx = int(hunk.group(1)) - 1
            new_idx = int(hunk.group(2)) - 1
            diff.append(f'<span class="config-diff-hunk">{escape(line)}</span>')
        elif line.startswith("-"):
            body = before_lines[old_idx] if 0 <= old_idx < len(before_lines) else escape(line[1:])
            old_idx += 1
            diff.append(f'<del><span class="config-diff-sign">-</span>{body}</del>')
        elif line.startswith("+"):
            body = after_lines[new_idx] if 0 <= new_idx < len(after_lines) else escape(line[1:])
            new_idx += 1
            diff.append(f'<ins><span class="config-diff-sign">+</span>{body}</ins>')
        elif line.startswith(" "):
            body = after_lines[new_idx] if 0 <= new_idx < len(after_lines) else escape(line[1:])
            old_idx += 1
            new_idx += 1
            diff.append(f'<span><span class="config-diff-sign"> </span>{body}</span>')
        else:
            diff.append(f'<span class="config-diff-hunk">{escape(line)}</span>')
    if "latest" in turn["result"] and _matches(turn, draft):
        control = (f'<button class="btn-sm" name="action" value="use-{turn["id"]}">'
                   'Use merged draft</button>')
        open_diff = True
    elif draft["text"] == proposed:
        control = status_pill("In editor", icon_name="check")
        open_diff = False
    elif _matches(turn, draft):
        control = (f'<button class="ui-btn-secondary btn-sm" name="action" value="use-{turn["id"]}">'
                   'Apply to editor</button>')
        open_diff = True
    else:
        control = '<p class="help">Draft changed. Ask the agent for an updated proposal.</p>'
        open_diff = False
    diff_pre = '<pre class="config-diff">' + "\n".join(diff) + '</pre>'
    full_toml = "\n".join(after_lines)
    full_details = f'<details><summary>Full proposal{_CHEVRON}</summary><pre class="toml-code">{full_toml}</pre></details>'
    if open_diff:
        return f'<div class="config-proposal">{diff_pre}{control}{full_details}</div>'
    diff_details = f'<details><summary>Show diff{_CHEVRON}</summary>{diff_pre}</details>'
    return f'<div class="config-proposal config-proposal-compact">{control}{diff_details}{full_details}</div>'


def _merge_review(turn, draft):
    fields = ", ".join(f'<code>{escape(key)}</code>' for key in turn["result"]["overlap"])
    if turn["result"]["text"] == turn["result"]["latest"]:
        detail = "The proposal matches the latest file in Git. These changes are relative to your draft."
    else:
        detail = "These changes are relative to the latest file in Git. You can edit the result before saving."
    warning = ""
    if fields:
        warning = f'<div class="banner notice">Both versions changed {fields}. Check the proposed values.</div>'
    return (
        '<section class="ui-card ui-card-pad config-merge">'
        '<h2>Review merged changes</h2>'
        f'<p>{detail}</p>'
        + warning + _proposal(turn, draft) + '</section>'
    )


def _turn_article(turn, draft, merge, *, can_retry=False):
    if turn["error"]:
        retry = (
            f'<button name="action" value="retry-{int(turn["id"])}" class="ui-btn-secondary btn-sm">Try again</button>'
            if can_retry
            else ""
        )
        reply = f'<div class="banner error config-turn-error" role="alert"><span>{escape(turn["error"])}</span>{retry}</div>'
    elif turn["result"]:
        reply = f'<div class="markdown">{render_markdown(turn["result"]["reply"])}</div>' if turn["result"]["reply"] else ""
        if turn is not merge:
            reply += _proposal(turn, draft)
    else:
        reply = (
            '<div class="config-pending" role="status">'
            f'{status_pill("Waiting for the agent", "open", icon_name="delayed")}'
            '<button data-refresh name="action" value="latest" class="ui-btn-secondary btn-sm">Check reply</button>'
            '</div>'
        )
    return (
        f'<article data-key="{escape(turn["id"])}"><p class="config-question">{escape(turn["message"])}</p>'
        f'{reply}</article>'
    )


def _conversation(history, draft, merge, *, chat_busy=False):
    turns = history["turns"]
    if not turns:
        starters = "".join(
            f'<button name="action" value="starter-{index}" class="ui-btn-secondary">{escape(message)}</button>'
            for index, message in enumerate(_STARTERS)
        )
        return f'<div id="config-starters"><strong>Try asking</strong>{starters}</div>'
    latest = history.get("latest", 0)
    has_earlier = history.get("has_earlier", False)
    folded_through = history.get("folded_through", 0)
    parts = []
    active = []
    folded = []
    for turn in turns:
        finished = bool(turn["result"] or turn["error"])
        if turn["id"] <= folded_through and turn is not merge and finished:
            folded.append(turn)
        else:
            active.append(turn)
    # Chronological order: oldest first, newest last (just above the composer).
    earlier = (f'<button data-refresh name="action" value="before-{turns[0]["id"]}" class="ui-btn-text">'
               'Earlier messages</button>') if has_earlier else ""
    if earlier:
        parts.append(earlier)
    if folded:
        folded_html = "".join(_turn_article(turn, draft, merge, can_retry=False) for turn in folded)
        parts.append(
            f'<details class="config-folded" id="config-folded-{int(folded_through)}">'
            f'<summary>Previous conversation {count_badge(len(folded))}{_CHEVRON}</summary>'
            f'<div class="config-folded-body">{folded_html}</div></details>'
        )
    parts.extend(
        _turn_article(
            turn,
            draft,
            merge,
            can_retry=(
                not chat_busy
                and turn is active[-1]
                and turn["id"] == latest
                and turn["message"] != MERGE_MESSAGE
            ),
        )
        for turn in active
    )
    if latest > turns[-1]["id"]:
        parts.append('<button data-refresh class="ui-btn-text" name="action" value="latest">Latest messages</button>')
    return "".join(parts)


def _heading(info, mcp):
    repo, branch = escape(info["config_repo"]), escape(info["config_branch"])
    if info["github"]:
        repo = f'<a href="https://github.com/{repo}" target="_blank" rel="noopener noreferrer">{repo}</a>'
    if info["pending"]:
        state = status_pill("Applying", "open")
    elif info["initial"]:
        state = status_pill("First save", "warn")
    elif not info["saved"]:
        state = status_pill("Draft", "warn")
    elif info["active"] == info["digest"]:
        state = status_pill("Active", icon_name="check")
    else:
        state = status_pill("Saved", "open")
    return settings_heading(
        "/config", both=mcp,
        meta_html=f'{icon("repo")}<span>{repo}</span><span>{icon("branch")} {branch}</span>{state}',
    )


def _render(
    csrf, draft, info, history, *, mcp=False, message="", notice="", notice_action="",
    error=None, validated=False, merging_pending=None,
):
    text = draft["text"]
    merge = None
    if history["turns"]:
        turn = history["turns"][-1]
        if "latest" in (turn["result"] or {}) and _matches(turn, draft):
            merge = turn
    chat_busy = any(not (t["result"] or t["error"]) for t in history["turns"])
    conflict = error and error.get("turn")
    reviewing = merge is not None or bool(conflict) or merging_pending is not None
    if merging_pending is not None:
        help_text = "This is your original draft. Waiting for the merged draft to review."
    elif reviewing:
        help_text = "This is your original draft. Review the merge above before saving."
    elif info["initial"]:
        help_text = "Creates the file in Git and applies it to the worker."
    elif info["pending"]:
        help_text = "Applying the previous save. Use Validate to check again without losing edits."
    elif info["saved"] and info["active"] != info["digest"]:
        help_text = "Saved in Git. The worker is using a different version."
    else:
        help_text = "Saves to Git and updates the worker after its current pass."
    if notice and notice_action:
        banner = f'<div class="banner token config-banner" role="status"><span>{escape(notice)}</span>{notice_action}</div>'
    elif notice:
        banner = f'<div class="banner token" role="status">{escape(notice)}</div>'
    else:
        banner = ""
    if validated:
        banner = (f'<div class="ui-card ui-settings config-validation"><details open>'
                  f'<summary>{icon("check")}Valid draft · Preview{_CHEVRON}</summary>{_preview(text)}</details></div>')
    if merging_pending is not None:
        auto = " This updates automatically." if merging_pending["polling"] else ""
        check = "" if merging_pending["polling"] else refresh_link(f'/config?merge={int(merging_pending["turn_id"])}', "Check merge")
        banner = (
            '<div class="banner notice config-conflict" role="status">'
            f'<div><strong>Merging your edits.</strong>'
            f'<div>The agent is preparing a draft for review.{auto}</div></div>{check}</div>'
        )
    elif conflict:
        banner = (
            '<div class="banner notice config-conflict" role="alert">'
            '<div><strong>A newer version was saved.</strong>'
            '<div>Your draft is unchanged. The agent is merging your edits into the latest file.</div></div>'
            f'<button name="action" value="review-{int(conflict)}" class="btn-sm">Review merge</button></div>'
        )
    elif error and error.get("merge_failed"):
        banner = (
            '<div class="banner notice" role="alert"><strong>Merge failed.</strong> '
            f'{escape(error["error"])}<div>Retry Save &amp; apply or '
            '<a href="/config" target="_blank" rel="noopener noreferrer">open the latest file in a new tab</a>'
            ' to copy your edits manually.</div></div>'
        )
    elif error:
        line = error.get("line")
        location = f'Line {int(line)} · ' if line else ""
        repair = ('<button name="action" value="repair" class="ui-btn-secondary btn-sm">Ask agent to repair</button>'
                  if error.get("status") == 422 else "")
        preview = _preview(text, line) if line else ""
        banner = f'<div class="banner error" role="alert">{location}{escape(error["error"])} {repair}{preview}</div>'
    if merge and not conflict and merging_pending is None:
        banner += _merge_review(merge, draft)
    disabled = " disabled" if info["pending"] or reviewing else ""
    send_disabled = " disabled" if chat_busy else ""
    if merging_pending is not None:
        send_help = "Waiting for the merge to finish…"
    elif chat_busy:
        send_help = "Waiting for the agent to reply…"
    else:
        send_help = "Uses the active local model"
    clear_bar = (
        '<div class="config-chat-bar">'
        '<button id="config-chat-clear" name="action" value="clear" class="ui-btn-text config-chat-clear">Clear</button>'
        '</div>'
        if history["turns"]
        else ""
    )
    eol = "crlf" if "\r\n" in text else "lf"
    highlighted_editor = highlight_toml(text)
    if text.endswith(("\n", "\r")):
        highlighted_editor += " "
    return _heading(info, mcp) + f"""
<form id="config-editor" method="post" action="/config" autocomplete="off">
  <input type="hidden" name="_csrf" value="{escape(csrf)}">
  <input type="hidden" name="revision" value="{escape(draft["revision"])}" data-preserve-poll>
  <input type="hidden" name="eol" value="{eol}" data-preserve-poll>
  {banner}
  <div class="config-layout">
    <div class="ui-card config-panel">
      <div class="config-view-tabs-bar">
        <div class="config-view-tabs" role="tablist" aria-label="Editor view">
          <input type="radio" name="config-view" id="config-view-file" value="file" checked form="">
          <input type="radio" name="config-view" id="config-view-reference" value="reference" form="">
          <label for="config-view-file" role="tab" aria-controls="config-file-pane">{icon("file")}<span>{escape(info["config_path"])}</span></label>
          <label for="config-view-reference" role="tab" aria-controls="config-reference">Reference</label>
        </div>
        {refresh_link("/config", "Reload file", title="Discard edits and reload from Git", reload_draft=True)}
      </div>
      <div class="config-pane" id="config-file-pane" role="tabpanel">
        <div class="config-editor-wrap">
          <pre id="config-highlight" class="config-highlight" aria-hidden="true" data-preserve-poll><code id="config-highlight-code" data-preserve-poll>{highlighted_editor}</code></pre>
          <textarea id="config-text" name="text" aria-label="Configuration TOML" wrap="off" spellcheck="false"
            autocapitalize="off" aria-describedby="config-help" data-preserve-poll>
{escape(text)}</textarea>
        </div>
        <div class="config-footer">
          <p class="help" id="config-help">{escape(help_text)}</p>
          <div class="section-actions">
            <button name="action" value="check" class="ui-btn-secondary btn-sm">Validate</button>
            <button name="action" value="save_apply" id="config-save" class="btn-sm"{disabled}>Save &amp; apply</button>
          </div>
        </div>
      </div>
      <div class="config-pane config-reference-pane" id="config-reference" role="tabpanel">
        <div class="config-guide">
          <span>Put top-level settings before the first table. Keep credentials in the service environment.</span>
          <a href="/api/config/schema" download="arondir.schema.json">JSON Schema</a>
        </div>
        <div id="config-reference-sections">{_reference()}</div>
      </div>
    </div>
    <div class="ui-card config-panel" id="config-agent" data-refresh-scope>
      <input type="hidden" name="after" value="{history.get("latest", 0)}">
      <div class="config-messages-scroll">
        {clear_bar}
        <div id="config-messages" role="log" aria-label="Conversation">{_conversation(history, draft, merge, chat_busy=chat_busy)}</div>
      </div>
      <div class="field">
        <textarea id="config-message" name="message" rows="2" maxlength="4000" data-preserve
          aria-label="Ask about this draft or describe a change"
          placeholder="Ask about this draft or describe a change…">
{escape(message)}</textarea>
        <div class="config-send">
          <span class="help">{escape(send_help)}</span>
          <button id="config-send" name="action" value="ask" class="btn-sm"{send_disabled}>{icon("send")}Send</button>
        </div>
      </div>
    </div>
  </div>
</form>
"""


def _wait_for(query):
    # Only read-only GET views poll. A failed request never schedules a retry.
    url = f"/config?{query}&until={int(time.time()) + 900}"
    return RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store"})


async def page(socket, csrf, form, query, render, *, mcp=False):
    """Keep the original file revision across form submissions, including a slow model reply."""
    async def call(action, **body):
        status, result = await request_editor(socket, action, body)
        if status != 200:
            raise EditorError(status, result["error"], result.get("line"))
        return result

    draft = None
    info = None
    history = None
    validated = False
    message = notice = notice_action = ""
    error = None
    refresh_seconds = 0
    can_poll = False
    merging_pending = None
    try:
        if form is None:
            until = int(query.get("until", 0))
            can_poll = 0 < until - time.time() <= 900
            if "turn" in query or "merge" in query:
                merging = "merge" in query
                turn_id = int(query["merge" if merging else "turn"])
                history = await call("conversation", before=turn_id + 1)
                turns = history["turns"]
                if not turns or turns[-1]["id"] != turn_id or not turns[-1]["revision"]:
                    raise EditorError(404, "This draft is no longer available.")
                turn = turns[-1]
                draft = {"text": turn["draft"], "revision": turn["revision"]}
                if not (turn["result"] or turn["error"]):
                    refresh_seconds = 3 if can_poll else 0
                    if merging:
                        merging_pending = {"turn_id": turn_id, "polling": bool(refresh_seconds)}
                elif merging and turn["error"]:
                    error = {"status": 200, "merge_failed": True, "error": turn["error"]}
            elif "saved" in query or "applying" in query:
                saved = await call("cached")
                draft = {"text": saved["text"], "revision": saved["revision"]}
                info = saved
                if info["pending"]:
                    refresh_seconds = 3 if can_poll else 0
                    notice = "Configuration saved to Git. Applying to the worker after its current pass."
                    if not refresh_seconds:
                        notice_action = refresh_link("/config?saved=1", "Check status")
                elif info["saved"] and info["active"] == info["digest"]:
                    notice = "Configuration saved and active."
                else:
                    notice = "Configuration saved to Git."
            else:
                saved = await call("read")
                draft = {"text": saved["text"], "revision": saved["revision"]}
        else:
            text = form["text"].replace("\r\n", "\n")
            if form.get("eol") == "crlf":
                text = text.replace("\n", "\r\n")
            if not re.fullmatch(r"[a-f0-9]{64}", form["revision"]):
                raise EditorError(400, "Invalid configuration revision.")
            draft = {"text": text, "revision": form["revision"]}
            message = form.get("message", "")
            action = form["action"]
            if action == "save_apply":
                status, result = await request_editor(socket, "save_apply", draft)
                if status == 200:
                    if result.get("pending"):
                        return _wait_for("saved=1")
                    chat = await call("conversation")
                    if any(not (t["result"] or t["error"]) for t in chat["turns"]):
                        return _wait_for("saved=1")
                    return RedirectResponse("/config?saved=1", status_code=303, headers={"Cache-Control": "no-store"})
                error = {"status": status, **result}
            elif action == "check":
                await call("inspect", **draft, validate=True)
                validated = True
            elif action == "clear":
                history = await call("message", clear=True, after=int(form["after"]))
            elif action in {"ask", "repair", "starter-0", "starter-1"}:
                prompt = _STARTERS[int(action[-1])] if action.startswith("starter-") else message.strip()
                result = await call("message", **draft, after=int(form["after"]), repair=action == "repair",
                                    message=_REPAIR if action == "repair" else prompt)
                return _wait_for(f'turn={result["submitted"]}')
            elif action.startswith("retry-"):
                try:
                    turn_id = int(action.split("-", 1)[1])
                except ValueError:
                    raise EditorError(400, "Unknown configuration action.") from None
                history = await call("conversation", before=turn_id + 1)
                turn = history["turns"][-1] if history["turns"] else None
                if not turn or turn["id"] != turn_id or not turn["error"] or turn["message"] == MERGE_MESSAGE:
                    raise EditorError(409, "That failed request is no longer available to retry.")
                result = await call(
                    "message",
                    **draft,
                    after=int(form["after"]),
                    repair=turn["message"] == _REPAIR,
                    message=turn["message"],
                )
                return _wait_for(f'turn={result["submitted"]}')
            elif action.startswith(("use-", "review-")):
                turn_id = int(action.split("-", 1)[1])
                history = await call("conversation", before=turn_id + 1)
                turn = history["turns"][-1] if history["turns"] else None
                if not turn or turn["id"] != turn_id or not _matches(turn, draft):
                    raise EditorError(409, "The draft or conversation changed. Ask for a new proposal.")
                if action.startswith("review-"):
                    return _wait_for(f"merge={turn_id}")
                if not turn["result"] or not turn["result"]["text"]:
                    raise EditorError(409, "No proposal is available for this draft.")
                draft["text"] = turn["result"]["text"]
                if "revision" in turn["result"]:
                    draft["revision"] = turn["result"]["revision"]
                notice = "Proposal copied to the editor. Review it before saving."
            elif action.startswith("before-"):
                history = await call("conversation", before=int(action[7:]))
            elif action != "latest":
                raise EditorError(400, "Unknown configuration action.")
    except EditorError as exc:
        error = {"status": exc.status, "error": str(exc), "line": exc.line}

    if draft is None:
        return render(settings_heading("/config", both=mcp, error=True, meta_html=refresh_link("/config", "Reload file"))
                      + f'<div class="banner error" role="alert">{escape(error["error"])}</div>',
                      status_code=error["status"])
    try:
        if info is None:
            info = await call("inspect", **draft)
        if history is None:
            history = await call("conversation")
    except EditorError as exc:
        # Keep the draft recoverable even if the worker shuts down mid-request.
        return render(settings_heading("/config", both=mcp, error=True, meta_html=refresh_link("/config", "Reload file"))
                      + f'<div class="banner error" role="alert">{escape(exc)}</div>'
                      + f'<pre class="diag">{escape(draft["text"])}</pre>', status_code=exc.status)
    if form is None and can_poll and (info["pending"] or any(not (t["result"] or t["error"]) for t in history["turns"])):
        refresh_seconds = 3
    return render(
        _render(csrf, draft, info, history, mcp=mcp, message=message, notice=notice, notice_action=notice_action,
                error=error, validated=validated, merging_pending=merging_pending),
        status_code=error["status"] if error else 200,
        refresh_seconds=refresh_seconds,
    )
