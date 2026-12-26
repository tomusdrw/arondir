"""Render the same alert destinations in plain text and HTML."""

import re

from .autoresearch_store import JOB_ID_RE
from .github import REPO, SOURCE
from .ui import PALETTE, escape, humanize_label

LOGO_CID = "arondir-logo"
_SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,'Liberation Sans',Arial,sans-serif"
_MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
_STATUS_LINE = re.compile(r"^(Status:\s*)([a-z0-9_]+)(?:\s*\(([a-z0-9_]+)\))?$", re.I)


class AlertLinks:
    """Resolve the same work item, run and event log for both message parts."""

    def __init__(self, *, repo: str, url: str, origin: str, run_id: str, research_id: str = ""):
        self.repository = ""
        if isinstance(repo, str) and REPO.fullmatch(repo) and repo.split("/")[1] not in {".", ".."}:
            self.repository = f"https://github.com/{repo}"
        self.github = ""
        self.github_repo = ""
        self.github_label = ""
        self.github_kind = ""
        self.github_ref = ""
        if isinstance(url, str) and (target := SOURCE.fullmatch(url.strip().rstrip("/"))):
            target_repo = target["repo"]
            if (
                target_repo.split("/")[1] not in {".", ".."}
                and (not repo or (isinstance(repo, str) and target_repo.casefold() == repo.casefold()))
            ):
                item = "pull request" if target["kind"] == "pull" else "issue"
                self.github = f'https://github.com/{target_repo}/{target["kind"]}/{target["number"]}'
                self.github_repo = target_repo
                self.github_kind = "Pull request" if target["kind"] == "pull" else "Issue"
                self.github_ref = f'#{target["number"]}'
                self.github_label = f'Open {item} #{target["number"]} on GitHub'
        self.job_id = research_id if isinstance(research_id, str) and JOB_ID_RE.fullmatch(research_id) else ""
        self.job = f"{origin}/autoresearch/{self.job_id}" if origin and self.job_id else ""
        self.run = f"{origin}/runs/{run_id}" if origin else ""
        self.log = f"{self.run}?paused=1&open=event-log#event-log" if self.run else ""


def render_plain(detail, source, repo, links: AlertLinks, run_id, log_name):
    lines = [detail, ""]
    if links.job:
        lines.append(f"Open autoresearch job: {links.job}")
    if links.github:
        lines.append(f"{links.github_label}: {links.github}")
    if repo:
        lines.append(f"Repository: {links.repository or repo}")
    lines.extend([f"Assignment: {source}", f"Run: {run_id}"])
    if links.run:
        lines.append(links.run)
    lines.append(f"Diagnostic log: {log_name}")
    if links.log:
        lines.append(links.log)
    return "\n".join(lines) + "\n"


def _link(url, label):
    if not url:
        return escape(label)
    return f'<a href="{escape(url)}" style="color:{PALETTE["pine"]};text-decoration:underline">{escape(label)}</a>'


def _format_detail_line(line: str) -> str:
    match = _STATUS_LINE.fullmatch(line.strip())
    if not match:
        return escape(line)
    prefix, status, reason = match.groups()
    status_label = humanize_label(status)
    reason_part = f" ({humanize_label(reason).lower()})" if reason else ""
    return f"{escape(prefix)}{escape(status_label)}{escape(reason_part)}"


def render_alert(kind, detail, source, repo, links: AlertLinks, run_id, log_name):
    if kind == "completed":
        heading = "Autoresearch complete"
        accent, tint_bg, badge = PALETTE["pine"], PALETTE["ok_bg"], "Completed"
    elif kind == "blocked":
        heading = "Decision needed"
        accent, tint_bg, badge = PALETTE["warn_fg"], PALETTE["warn_bg"], "Action required"
    else:
        heading = "Worker failure"
        accent, tint_bg, badge = PALETTE["danger_fg"], PALETTE["danger_bg"], "Attention"

    assignment = ("Assignment", source, source, links.github, False)
    if links.job:
        assignment = ("Job", source, links.job_id[:8], links.job, True)
    elif re.fullmatch(r"[a-f0-9]{64}", source):
        assignment = ("Assignment", source, source[:8], links.github, True)

    rows = []
    source_rows = [("Repository", repo, repo, links.repository, False)]
    if links.github:
        source_rows.append((
            links.github_kind, links.github, f"{links.github_repo} {links.github_ref}".strip(),
            links.github, False,
        ))
    for label, value, display, href, is_mono in (
        *source_rows,
        assignment,
        ("Run", run_id, run_id[:8], links.run, True),
        ("Diagnostic log", log_name, "View events" if links.log else log_name, links.log, not links.log),
    ):
        if value:
            title_attr = f' title="{escape(value)}"' if display != value else ""
            val_style = (
                f"padding:8px 0;border-top:1px solid {PALETTE['rule']};color:{PALETTE['ink']};"
                f"overflow-wrap:anywhere;word-break:break-word;"
                + (f"font:12px/1.4 {_MONO}" if is_mono else "")
            )
            rows.append(
                f'<tr><th align="left" valign="top" width="104" style="padding:8px 14px 8px 0;'
                f'border-top:1px solid {PALETTE["rule"]};color:{PALETTE["quiet"]};font-weight:600;white-space:nowrap">'
                f'{label}</th>'
                f'<td style="{val_style}"{title_attr}>{_link(href, display)}</td></tr>'
            )

    primary = links.job or links.github or links.run
    label = "Open autoresearch job" if links.job else links.github_label or "Open run"
    link = ""
    if primary:
        link = (
            f'<p style="margin:0 0 18px"><a style="display:inline-block;padding:12px 16px;'
            f'border-radius:9px;background:{PALETTE["pine"]};color:{PALETTE["paper"]};text-decoration:none;'
            f'font:600 14px/1.2 {_SANS}" href="{escape(primary)}">{escape(label)}</a></p>'
        )
    if links.job and links.github:
        link += f'<p style="margin:0 0 18px">{_link(links.github, links.github_label)}</p>'

    note = "<br>".join(_format_detail_line(line) for line in str(detail).splitlines())
    meta_table = (
        f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        f'style="border-collapse:collapse;font:13px/1.45 {_SANS}">{"".join(rows)}</table>'
        if rows
        else ""
    )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Arondir · {heading}</title></head>
<body style="margin:0;background:{PALETTE["bg"]};color:{PALETTE["ink"]};font:14px/1.45 {_SANS}">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="600" cellspacing="0" cellpadding="0"
 style="width:100%;max-width:600px;background:{PALETTE["paper"]};border:1px solid {PALETTE["rule"]};border-radius:14px;overflow:hidden;font:14px/1.45 {_SANS}">
<tr><td style="background:{PALETTE["header_bg"]};border-bottom:3px solid {PALETTE["accent_gold"]};padding:16px 24px">
<table role="presentation" cellspacing="0" cellpadding="0"><tr>
<td width="44" align="center" bgcolor="{PALETTE["header_ink"]}" style="border-radius:50%;overflow:hidden"><img src="cid:{LOGO_CID}" width="44" height="44" alt=""
 style="display:block;border-radius:50%"></td><td style="padding-left:14px;color:{PALETTE["header_ink"]};font:600 25px Georgia,serif;letter-spacing:-0.6px">Arondir</td>
</tr></table></td></tr>
<tr><td style="padding:24px">
<p style="margin:0 0 10px"><span style="display:inline-block;padding:4px 10px;border-radius:20px;background:{tint_bg};color:{accent};font:600 12px/1.2 {_SANS}">{badge}</span></p>
<h1 style="margin:0 0 16px;font:500 28px/1.2 Georgia,serif;letter-spacing:-0.8px;color:{accent}">{heading}</h1>
<p style="margin:0 0 18px;padding:12px 14px;border-radius:0 8px 8px 0;background:{tint_bg};border-left:3px solid {accent};color:{PALETTE["ink"]};overflow-wrap:anywhere">{note}</p>
{link}{meta_table}
</td></tr></table></td></tr></table></body></html>"""
