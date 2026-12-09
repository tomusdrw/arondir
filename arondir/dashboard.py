"""Read-only view of the worker's structured run traces."""
import argparse
import html
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
STYLE = """
*{box-sizing:border-box}body{max-width:64rem;margin:auto;padding:2rem 1rem;background:#f7f4e9;color:#23372c;font:1rem/1.5 system-ui}
header{border-bottom:3px solid #536a45}h1,h2{font-family:Georgia,serif}a{color:#245d42}
article{border-bottom:1px solid #cecaba;padding:.8rem 0}article p{margin:.25rem 0;overflow-wrap:anywhere}
time,small{color:#4d5b50}nav{margin:1rem 0}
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


def render(logs, route):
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
    rows = []
    for path in paths:
        if path.is_symlink() or not path.is_file():
            if selected:
                return None
            continue
        try:
            events = recent_events(path)
        except FileNotFoundError:
            continue
        run_id = RUN.fullmatch(path.name)[1]
        meaningful = None
        if selected:
            visible = reversed(events)
        else:
            latest = events[-1:] or [{}]
            meaningful = next((e for e in reversed(events) if e.get("event") in
                               {"queue.idle", "intake.missing", "job.finished", "job.failed",
                                "run.failed", "workflow", "monitor.selected"}), None)
            visible = latest
        for e in visible:
            esc = lambda value: html.escape(str(value))
            label = esc(e.get("event", "Waiting for first event"))
            if not selected:
                label = f'<a href="/runs/{run_id}">{esc(e.get("command", "Run"))} · {label}</a>'
            context = [meaningful, e] if meaningful and meaningful != e else [e]
            detail = " · ".join(f"{key}={esc(item[key])}" for item in context
                                 for key in FIELDS if item.get(key) not in (None, ""))
            status = esc(meaningful["event"]) if not selected and meaningful else ""
            rows.append(f'<article><strong>{label}</strong> <time>{esc(e.get("time", ""))}</time>'
                        f'<p>{status} {detail}</p></article>')
    title = "Run activity" if selected else "Recent runs"
    nav = f'<nav><a href="/">All runs</a> / {selected[1]}</nav>' if selected else ""
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="15">'
            f'<title>{title} · Arondir</title><style>{STYLE}</style><header><h1>Arondir</h1></header>'
            f'<main>{nav}<h2>{title}</h2>{"".join(rows) or "<p>No run events yet.</p>"}</main></html>')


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
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
