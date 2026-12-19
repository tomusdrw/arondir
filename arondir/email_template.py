"""Render a self-contained field report for HTML-capable mail clients."""

import re
from html import escape

from .github import SOURCE
from .ui import PALETTE, humanize_label

LOGO_CID = "arondir-logo"
_SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,'Liberation Sans',Arial,sans-serif"
_MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
_STATUS_LINE = re.compile(r"^(Status:\s*)([a-z0-9_]+)(?:\s*\(([a-z0-9_]+)\))?$", re.I)


def _format_detail_line(line: str) -> str:
    match = _STATUS_LINE.fullmatch(line.strip())
    if not match:
        return escape(line)
    prefix, status, reason = match.groups()
    status_label = humanize_label(status)
    reason_part = f" ({humanize_label(reason).lower()})" if reason else ""
    return f"{escape(prefix)}{escape(status_label)}{escape(reason_part)}"


def render_alert(kind, detail, source, repo, url, run_id, log_name):
    if kind == "completed":
        heading = "Autoresearch complete"
        accent, tint_bg, badge = PALETTE["pine"], PALETTE["ok_bg"], "Completed"
    elif kind == "blocked":
        heading = "Decision needed"
        accent, tint_bg, badge = PALETTE["warn_fg"], PALETTE["warn_bg"], "Action required"
    else:
        heading = "Worker failure"
        accent, tint_bg, badge = PALETTE["danger_fg"], PALETTE["danger_bg"], "Attention"

    rows = []
    for label, value, is_mono, shorten in (
        ("Repository", repo, False, False),
        ("Assignment", source, False, False),
        ("Run", run_id, True, True),
        ("Diagnostic log", log_name, True, False),
    ):
        if value:
            display = value[:8] if (shorten and len(str(value)) > 12) else value
            title_attr = f' title="{escape(value)}"' if display != value else ""
            val_style = (
                f"padding:8px 0;border-top:1px solid {PALETTE['rule']};color:{PALETTE['ink']};"
                f"overflow-wrap:anywhere;word-break:break-word;"
                + (f"font:12px/1.4 {_MONO}" if is_mono else "")
            )
            rows.append(
                f'<tr><th align="left" valign="top" style="padding:8px 14px 8px 0;'
                f'border-top:1px solid {PALETTE["rule"]};color:{PALETTE["quiet"]};font-weight:600;white-space:nowrap">'
                f'{label}</th>'
                f'<td style="{val_style}"{title_attr}>{escape(display)}</td></tr>'
            )

    target = SOURCE.fullmatch(url)
    link = ""
    if target:
        item = "pull request" if target["kind"] == "pull" else "issue"
        link = (
            f'<p style="margin:0 0 18px"><a style="display:inline-block;padding:10px 16px;'
            f'border-radius:9px;background:{PALETTE["pine"]};color:#ffffff;text-decoration:none;'
            f'font:600 14px/1.2 {_SANS}" href="{escape(url)}">'
            f'Open {item} #{target["number"]} on GitHub</a></p>'
        )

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
<td width="44" align="center" bgcolor="#f8eaca" style="border-radius:50%;overflow:hidden"><img src="cid:{LOGO_CID}" width="44" height="44" alt=""
 style="display:block;border-radius:50%"></td><td style="padding-left:14px;color:{PALETTE["header_ink"]};font:600 25px Georgia,serif;letter-spacing:-0.6px">Arondir</td>
</tr></table></td></tr>
<tr><td style="padding:24px">
<p style="margin:0 0 10px"><span style="display:inline-block;padding:4px 10px;border-radius:20px;background:{tint_bg};color:{accent};font:600 12px/1.2 {_SANS}">{badge}</span></p>
<h1 style="margin:0 0 16px;font:500 28px/1.2 Georgia,serif;letter-spacing:-0.8px;color:{accent}">{heading}</h1>
<p style="margin:0 0 18px;padding:12px 14px;border-radius:0 8px 8px 0;background:{tint_bg};border-left:3px solid {accent};color:{PALETTE["ink"]};overflow-wrap:anywhere">{note}</p>
{link}{meta_table}
</td></tr></table></td></tr></table></body></html>"""
