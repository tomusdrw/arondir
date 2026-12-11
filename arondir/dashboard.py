"""Read-only view of the worker's structured run traces."""
import argparse
import html
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
CSP_HEADER = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f4f4ed;color:#172e27;font:15px/1.5 "Inter",system-ui,sans-serif}
header{background:#102e27;color:#fbf6df;border-bottom:3px solid #c1a668}
.wrap,main{max-width:980px;margin:auto;padding:0 clamp(16px,5vw,52px)}
.wrap{display:flex;align-items:center;gap:12px;min-height:76px}.brand{font:600 26px Georgia,serif;letter-spacing:-.7px}
.wrap img{width:48px;height:48px;object-fit:contain}.refresh{margin-left:auto;color:#c9d8c9;font-size:12px}
.nav{display:flex;align-items:center;gap:14px;margin-left:16px}.nav a{color:#fbf6df;text-decoration:none;font-size:13px;font-weight:600;opacity:.9}.nav a:hover,.nav a:focus-visible{opacity:1;text-decoration:underline}
main{padding-top:32px;padding-bottom:48px}h1{font:500 clamp(32px,5vw,49px)/1.1 Georgia,serif;letter-spacing:-1.6px;margin:12px 0 24px}
h2{font-size:17px;margin:28px 0 12px}.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.stat,.panel{background:#fffefa;border:1px solid #ccd4c9;border-radius:12px}.stat{padding:14px 18px;border-top:3px solid #496e61}
.stat:last-child{border-top-color:#bd8653}.stat strong{display:block;font:36px/1.2 Georgia,serif}.stat span,small,time,dt{color:#53685e;font-size:12px}
.row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:center;padding:17px 20px;color:inherit;text-decoration:none}
.row+.row,article+article{border-top:1px solid #dde2d8}.row:hover,.row:focus-visible{background:#edf3e9;border-radius:10px}
.row strong,.row small,.side time{display:block}.row small{margin-top:3px}.side{text-align:right}
.pill{display:inline-block;background:#e2ede3;color:#23513d;padding:2px 9px;border-radius:20px;font-size:12px;font-weight:650}
.attention{background:#fbe5d6;color:#863c20}.open{background:#e2eaf5;color:#324d78}.side time{margin-top:4px}
a{color:#295c49}.back{font-size:13px;font-weight:600}article{padding:14px 20px 14px 38px;position:relative}
article:before{content:"";position:absolute;left:18px;top:23px;width:7px;height:7px;border-radius:50%;background:#60816b}
article strong{display:block}dl{display:flex;flex-wrap:wrap;gap:4px 16px;margin:6px 0 0}dl div{display:flex;gap:5px}dd{margin:0}
main{overflow-wrap:anywhere}.empty{padding:20px;color:#53685e}.id{font-family:monospace}
@media(max-width:500px){.stat{padding:10px}.stat strong{font-size:28px}.row{padding:12px;gap:6px}.wrap{min-height:64px}}
"""
FIELDS = ("repo", "job", "stage", "outcome", "issue", "pr", "blocker", "next", "success")


def recent_events(path):
    # Long-running jobs can have large traces. Drop partial records at both ends.
    with path.open("rb") as stream:
        end = stream.seek(0, 2)
        start = max(0, end - 131072)
        stream.seek(start)
        if start:
            stream.readline(end - start)
        lines = stream.read(131072).splitlines(keepends=True)
    records = []
    for line in lines[-120:]:
        if not line.endswith(b"\n"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict):
            records.append(event)
    return records


def render(logs, route, *, nav_links=None):
    selected = re.fullmatch(r"/runs/([0-9a-f]{32})", route)
    if route != "/" and not selected:
        return None
    if selected:
        paths = [logs / f"run-{selected[1]}.jsonl"]
    else:
        entries = []
        for path in logs.iterdir():
            if RUN.fullmatch(path.name) and not path.is_symlink():
                try:
                    entries.append((path.stat().st_mtime_ns, path))
                except FileNotFoundError:
                    continue
        paths = [path for _, path in sorted(entries, reverse=True)[:30]]
    runs = []
    for path in paths:
        if path.is_symlink() or not path.is_file():
            if selected:
                return None
            continue
        try:
            events = recent_events(path)
        except FileNotFoundError:
            if selected:
                return None
            continue
        runs.append((RUN.fullmatch(path.name)[1], events))

    rows = []
    counts = {"Finished": 0, "Attention": 0}
    title = "Run activity" if selected else "Worker activity"
    intro = ""
    if selected:
        intro = '<a class="back" href="/">← All runs</a>'
        title = "Run timeline"
        for event in reversed(runs[0][1]):
            details = "".join(
                f"<div><dt>{key}</dt><dd>{escape(event[key])}</dd></div>"
                for key in FIELDS if event.get(key) not in (None, "")
            )
            rows.append(f'<article><time>{escape(event.get("time", ""))}</time>'
                        f'<strong>{escape(event.get("event", "Event"))}</strong><dl>{details}</dl></article>')
        summary = f'<p class="id">{selected[1]}</p>'
        heading = "Latest events"
    else:
        for run_id, events in runs:
            latest = events[-1] if events else {}
            context = next((e for e in reversed(events) if e.get("stage") or e.get("repo")
                            or e.get("event") in ("queue.idle", "intake.missing", "monitor.selected")), {})
            if any(e.get("event") in ("job.failed", "run.failed") or e.get("blocker")
                   or e.get("success") is False for e in events):
                status, color = "Attention", "attention"
            elif latest.get("event") == "run.finished":
                status, color = "Finished", ""
            else:
                status, color = "No finish recorded", "open"
            if status in counts:
                counts[status] += 1
            command = latest.get("command", "")
            label = {"run": "Assignment run", "monitor": "PR monitor"}.get(command, "Worker run")
            subtitle = " · ".join(escape(value) for value in
                                  (context.get("repo"), context.get("stage") or context.get("event"), run_id[:8])
                                  if value)
            rows.append(f'<a class="row" href="/runs/{run_id}"><div><strong>{label}</strong>'
                        f'<small>{subtitle}</small></div><div class="side"><span class="pill {color}">{status}</span>'
                        f'<time>{escape(latest.get("time", ""))}</time></div></a>')
        metrics = (("Recent runs", len(runs)), ("Finished", counts["Finished"]), ("Need attention", counts["Attention"]))
        summary = '<div class="stats">' + "".join(
            f'<div class="stat"><strong>{value}</strong><span>{label}</span></div>' for label, value in metrics
        ) + '</div>'
        heading = "Run history"
    content = "".join(rows) or '<p class="empty">No run events yet.</p>'
    nav_html = ""
    if nav_links:
        links = "".join(f'<a href="{escape(href)}">{escape(label)}</a>' for label, href in nav_links)
        nav_html = f'<nav class="nav">{links}</nav>'
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="15">'
            f'<title>{title} · Arondir</title><style>{STYLE}</style><header><div class="wrap">'
            '<img src="/logo.png" alt=""><span class="brand">Arondir</span>'
            f'{nav_html}<span class="refresh">Refreshes every 15s</span></div></header>'
            f'<main>{intro}<h1>{title}</h1>{summary}<h2>{heading}</h2><div class="panel">{content}</div></main></html>')


def escape(value):
    return html.escape(str(value))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs", type=Path, required=True)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                route = urlsplit(self.path).path
            except ValueError:
                self.send_error(400)
                return
            if route == "/logo.png":
                body = Path(__file__).with_name("logo.png").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            try:
                page = render(args.logs, route)
            except OSError:
                self.send_error(500)
                return
            if page is None:
                self.send_error(404)
                return
            body = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", CSP_HEADER)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
