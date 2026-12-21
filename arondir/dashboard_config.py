"""Server-rendered configuration editor, settings reference and assistant."""

import json
import re
import time
from difflib import unified_diff

from starlette.responses import RedirectResponse

from .config_editor import EditorError
from .config_schema import SCHEMA
from .config_socket import request_editor
from .ui import escape, icon, page_heading, refresh_link, settings_heading, status_pill


def _reference():
    groups = {"Top level": {}}
    for key, prop in SCHEMA["properties"].items():
        if prop["type"] == "object":
            groups[f"[{key}]"] = prop.get("properties") or {'"owner/repo"': prop["additionalProperties"]}
        else:
            groups["Top level"][key] = prop
    sections = []
    for section, fields in groups.items():
        rows = []
        for key, prop in fields.items():
            hints = ["list of strings" if prop["type"] == "array" else prop["type"]]
            if key in SCHEMA["required"]:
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
    lines = text.replace("\r\n", "\n").split("\n")
    start = max(0, error_line - 3) if error_line else 0
    end = error_line + 2 if error_line else len(lines)
    rows = []
    for number, line in enumerate(lines[start:end], start + 1):
        source = escape(line)
        if line.lstrip().startswith("#"):
            source = f"<i>{source}</i>"
        elif line.lstrip().startswith("["):
            source = f"<strong>{source}</strong>"
        elif "=" in line:
            key, _, value = line.partition("=")
            source = f"<b>{escape(key)}</b>={escape(value)}"
        if number == error_line:
            source = f"<mark>{source or ' '}</mark>"
        rows.append(f'<span aria-hidden="true">{number:4}  </span>{source}')
    return '<pre class="config-preview" tabindex="0">' + "\n".join(rows) + '</pre>'


def _matches(turn, draft):
    return turn["draft"] == draft["text"] and (not turn["revision"] or turn["revision"] == draft["revision"])


def _proposal(turn, draft):
    proposed = turn["result"]["text"]
    if not proposed:
        return ""
    # If Git already contains the merged result, show what adopting it changes in the draft.
    latest = turn["result"].get("latest")
    before = latest if latest is not None and latest != proposed else turn["draft"]
    lines = unified_diff(before.splitlines(), proposed.splitlines(), n=1, lineterm="")
    diff = []
    for index, line in enumerate(lines):
        if index < 2:
            continue
        if index == 102:
            diff.append("… See full proposal below.")
            break
        tag = {"+": "ins", "-": "del"}.get(line[:1], "span")
        diff.append(f"<{tag}>{escape(line)}</{tag}>")
    if "latest" in turn["result"] and _matches(turn, draft):
        control = (f'<button class="btn-sm" name="action" value="use-{turn["id"]}">'
                   'Use merged draft</button>')
    elif draft["text"] == proposed:
        control = status_pill("In editor", icon_name="check")
    elif _matches(turn, draft):
        control = (f'<button class="ui-btn-secondary btn-sm" name="action" value="use-{turn["id"]}">'
                   'Apply to editor</button>')
    else:
        control = '<p class="help">Draft changed. Ask the agent for an updated proposal.</p>'
    return (
        '<div class="config-proposal"><pre class="config-diff">' + "\n".join(diff) + '</pre>'
        f'{control}<details><summary>Full proposal{_CHEVRON}</summary><pre>{escape(proposed)}</pre></details></div>'
    )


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


def _conversation(history, draft, merge):
    turns = history["turns"]
    if not turns:
        starters = "".join(
            f'<button name="action" value="starter-{index}" class="ui-btn-secondary">{escape(message)}</button>'
            for index, message in enumerate(_STARTERS)
        )
        return f'<div id="config-starters"><strong>Try asking</strong>{starters}</div>'
    parts = []
    if history["latest"] > turns[-1]["id"]:
        parts.append('<button data-refresh class="ui-btn-text" name="action" value="latest">Latest messages</button>')
    for turn in reversed(turns):
        if turn["error"]:
            reply = f'<p class="banner error" role="alert">{escape(turn["error"])}</p>'
        elif turn["result"]:
            reply = f'<p>{escape(turn["result"]["reply"])}</p>'
            if turn is not merge:
                reply += _proposal(turn, draft)
        else:
            reply = '<button data-refresh name="action" value="latest" class="ui-btn-secondary">Check reply</button>'
        parts.append(
            f'<article data-key="{escape(turn["id"])}"><p class="config-question">{escape(turn["message"])}</p>'
            f'{reply}</article>'
        )
    if history["has_earlier"]:
        parts.append(f'<button data-refresh name="action" value="before-{turns[0]["id"]}" class="ui-btn-text">'
                     'Earlier messages</button>')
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


def _render(csrf, draft, info, history, *, mcp=False, message="", notice="", error=None, validated=False):
    text = draft["text"]
    merge = None
    if history["turns"]:
        turn = history["turns"][-1]
        if "latest" in (turn["result"] or {}) and _matches(turn, draft):
            merge = turn
    conflict = error and error.get("turn")
    reviewing = merge is not None or bool(conflict)
    if reviewing:
        help_text = "This is your original draft. Review the merge above before saving."
    elif info["initial"]:
        help_text = "Creates the file in Git and applies it to the worker."
    elif info["pending"]:
        help_text = "Applying the previous save. Use Validate to check again without losing edits."
    elif info["saved"] and info["active"] != info["digest"]:
        help_text = "Saved in Git. The worker is using a different version."
    else:
        help_text = "Saves to Git and updates the worker after its current pass."
    banner = f'<div class="banner token" role="status">{escape(notice)}</div>' if notice else ""
    if validated:
        banner = (f'<div class="ui-card ui-settings config-validation"><details open>'
                  f'<summary>{icon("check")}Valid draft · Preview{_CHEVRON}</summary>{_preview(text)}</details></div>')
    if conflict:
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
    if merge and not conflict:
        banner += _merge_review(merge, draft)
    disabled = " disabled" if info["pending"] or reviewing else ""
    clear = ('<button id="config-chat-clear" name="action" value="clear" class="ui-btn-text">Clear</button>'
             if history["turns"] else "")
    eol = "crlf" if "\r\n" in text else "lf"
    return _heading(info, mcp) + f"""
<form id="config-editor" method="post" action="/config" autocomplete="off">
  <input type="hidden" name="_csrf" value="{escape(csrf)}">
  <input type="hidden" name="revision" value="{escape(draft["revision"])}">
  <input type="hidden" name="eol" value="{eol}">
  {banner}
  <div class="config-layout">
    <div class="ui-card config-panel">
      <div class="config-toolbar">
        <h2>{icon("file")}<label for="config-text">{escape(info["config_path"])}</label></h2>
        {refresh_link("/config", "Reload file", title="Discard edits and reload from Git")}
      </div>
      <textarea id="config-text" name="text" aria-label="Configuration TOML" wrap="off" spellcheck="false"
        autocapitalize="off" aria-describedby="config-help">
{escape(text)}</textarea>
      <div class="config-footer">
        <p class="help" id="config-help">{escape(help_text)}</p>
        <div class="section-actions">
          <button name="action" value="check" class="ui-btn-secondary btn-sm">Validate</button>
          <button name="action" value="save_apply" id="config-save" class="btn-sm"{disabled}>Save &amp; apply</button>
        </div>
      </div>
    </div>
    <div class="ui-card config-panel" id="config-agent" data-refresh-scope>
      <input type="hidden" name="after" value="{history.get("latest", 0)}">
      <div class="config-toolbar"><h2>{icon("chat")}Configuration agent</h2>{clear}</div>
      <div id="config-messages" role="log" aria-label="Conversation">{_conversation(history, draft, merge)}</div>
      <div class="field">
        <label for="config-message">Ask about this draft or describe a change</label>
        <textarea id="config-message" name="message" rows="3" maxlength="4000" data-preserve
          placeholder="What should change?">
{escape(message)}</textarea>
        <div class="config-send">
          <span class="help">Uses the active local model</span>
          <button id="config-send" name="action" value="ask" class="btn-sm">{icon("send")}Send</button>
        </div>
      </div>
    </div>
  </div>
</form>
<div class="ui-card ui-settings">
  <details id="config-reference">
    <summary>{icon("book")}Configuration reference{_CHEVRON}</summary>
    <div class="config-guide">
      <span>Put top-level settings before the first table. Keep credentials in the service environment.</span>
      <a href="/api/config/schema" download="arondir.schema.json">JSON Schema</a>
    </div>
    <div id="config-reference-sections">{_reference()}</div>
  </details>
</div>"""


def _wait_for(query):
    # Only the read-only progress view refreshes. A failed request never schedules a retry.
    url = f"/config?{query}&until={int(time.time()) + 900}"
    return RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store"})


def _progress(render, title, detail, until):
    pending = 0 < until - time.time() <= 900
    hint = "This page updates automatically." if pending else refresh_link("", "Check again")
    return render(
        page_heading(title, back=("/config", "Configuration"))
        + f'<div class="ui-card ui-card-pad" role="status">{escape(detail)}<p class="help">{hint}</p></div>',
        refresh_seconds=3 if pending else 0,
    )


async def page(socket, csrf, form, query, render, *, mcp=False):
    """Keep the original file revision across form submissions, including a slow model reply."""
    async def call(action, **body):
        status, result = await request_editor(socket, action, body)
        if status != 200:
            raise EditorError(status, result["error"], result.get("line"))
        return result

    draft = None
    history = None
    validated = False
    message = notice = ""
    error = None
    try:
        if form is None:
            until = int(query.get("until", 0))
            if "turn" in query or "merge" in query:
                merging = "merge" in query
                turn_id = int(query["merge" if merging else "turn"])
                history = await call("conversation", before=turn_id + 1)
                turns = history["turns"]
                if not turns or turns[-1]["id"] != turn_id or not turns[-1]["revision"]:
                    raise EditorError(404, "This draft is no longer available.")
                turn = turns[-1]
                if not (turn["result"] or turn["error"]):
                    if merging:
                        return _progress(render, "Merging your edits", "The agent is preparing a draft for review.", until)
                    return _progress(render, "Waiting for the agent", turn["message"], until)
                draft = {"text": turn["draft"], "revision": turn["revision"]}
                if merging and turn["error"]:
                    error = {"status": 200, "merge_failed": True, "error": turn["error"]}
            else:
                if "applying" in query and (await call("status"))["pending"]:
                    return _progress(render, "Applying configuration", "Saved in Git. Waiting for the current pass to finish.", until)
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
                    return _wait_for("applying=1")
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
        info = await call("inspect", **draft)
        if history is None:
            history = await call("conversation")
    except EditorError as exc:
        # Keep the draft recoverable even if the worker shuts down mid-request.
        return render(settings_heading("/config", both=mcp, error=True, meta_html=refresh_link("/config", "Reload file"))
                      + f'<div class="banner error" role="alert">{escape(exc)}</div>'
                      + f'<pre class="diag">{escape(draft["text"])}</pre>', status_code=exc.status)
    return render(_render(csrf, draft, info, history, mcp=mcp, message=message, notice=notice, error=error, validated=validated),
                  status_code=error["status"] if error else 200)
