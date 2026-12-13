"""Render a self-contained field report for HTML-capable mail clients."""

from html import escape

from .github import SOURCE

LOGO_CID = "arondir-logo"


def render_alert(kind, detail, source, repo, url, run_id, log_name):
    if kind == "completed":
        heading, accent = "Autoresearch complete", "#25533f"
    elif kind == "blocked":
        heading, accent = "Decision needed", "#82591e"
    else:
        heading, accent = "Worker failure", "#863f32"
    rows = []
    for label, value in (("Repository", repo), ("Assignment", source), ("Run", run_id), ("Diagnostic log", log_name)):
        if value:
            rows.append(
                f'<tr><th align="left" valign="top" style="padding:6px 12px 6px 0;color:#655c49">{label}</th>'
                f'<td style="padding:6px 0;overflow-wrap:anywhere;word-break:break-word">{escape(value)}</td></tr>'
            )
    target = SOURCE.fullmatch(url)
    link = ""
    if target:
        item = "pull request" if target["kind"] == "pull" else "issue"
        link = (f'<p><a style="color:#254c3c" href="{escape(url)}">'
                f'Open {item} #{target["number"]} on GitHub</a></p>')
    note = "<br>".join(escape(detail).splitlines())
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Arondir · {heading}</title></head>
<body style="margin:0;background:#e9e2d2;color:#302c22">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:20px 8px">
<table role="presentation" width="600" cellspacing="0" cellpadding="0"
 style="width:100%;max-width:600px;background:#faf5e8;border:1px solid #d8c9a6;font:15px/1.5 Georgia,serif">
<tr><td style="background:#233f34;border-bottom:3px solid #c6a661;padding:16px 22px">
<table role="presentation" cellspacing="0" cellpadding="0"><tr>
<td width="80" align="center" bgcolor="#faf5e8"><img src="cid:{LOGO_CID}" width="76" height="76" alt=""
 style="display:block"></td><td style="padding-left:18px;color:#f9efd7;font:28px Georgia,serif">Arondir</td>
</tr></table></td></tr>
<tr><td style="padding:20px 24px">
<h1 style="margin:0 0 14px;font:26px Georgia,serif;color:{accent}">{heading}</h1>
<p style="margin:0 0 16px;padding:10px 14px;border-left:3px solid {accent};overflow-wrap:anywhere">{note}</p>
{link}<table cellspacing="0" cellpadding="0" style="font:14px/1.5 Arial,sans-serif">{''.join(rows)}</table>
</td></tr></table></td></tr></table></body></html>"""
