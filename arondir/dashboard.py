"""Volume-isolated dashboard view and secret-free JSON API for Arondir."""
import argparse
import json
import re
import secrets
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .dashboard_autoresearch import (
    LOOPBACK_HOSTS,
    MAX_BODY_BYTES,
    AutoresearchDashboardMixin,
    _HttpError,
    escape,
    normalize_allowed_hosts,
)

RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
_RUN_ROUTE = re.compile(r"/runs/([0-9a-f]{32})")

STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
CSP_HEADER = STRICT_CSP
STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f4f4ed;color:#172e27;font:15px/1.5 "Inter",system-ui,sans-serif}
header{background:#113a31;color:#fff9e9}
.wrap,main{max-width:1020px;margin:auto;padding:0 clamp(16px,4vw,36px)}
.wrap{display:flex;align-items:center;gap:12px;min-height:68px;flex-wrap:wrap;position:relative}
.brand{font:600 25px Georgia,serif;letter-spacing:-.7px}
.wrap img{width:42px;height:42px;clip-path:circle(38% at 50% 43%);background:#f8eaca;transform:translateY(4px) scale(1.2)}
.refresh{margin-left:auto;color:#c9d8c9;font-size:12px}
.nav{display:flex;align-items:center;flex-wrap:wrap;gap:clamp(14px,2.5vw,30px);margin-left:24px;flex:1}
.nav a{color:#c9dcd4;text-decoration:none;padding:24px 0 21px;border-bottom:3px solid transparent;font-size:13px;font-weight:600}
.nav a:hover,.nav a:focus-visible,.nav a.active{color:#fff;border-bottom-color:#e9bb71}
main{padding-top:32px;padding-bottom:48px}h1{font:500 clamp(32px,5vw,49px)/1.1 Georgia,serif;letter-spacing:-1.6px;margin:12px 0 24px}
h2{font-size:17px;margin:28px 0 12px}.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.stat,.panel{background:#fffefa;border:1px solid #ccd4c9;border-radius:12px}.stat{padding:14px 18px;border-top:3px solid #496e61}
.stat:last-child{border-top-color:#bd8653}.stat strong{display:block;font:36px/1.2 Georgia,serif}.stat span,small,time,dt{color:#53685e;font-size:12px}
.row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:center;padding:17px 20px;color:inherit;text-decoration:none}
.row+.row,article+article{border-top:1px solid #dde2d8}.row:hover,.row:focus-visible{background:#edf3e9;border-radius:10px}
.row strong,.row small,.side time{display:block}.row small{margin-top:3px}.side{text-align:right}
.pill{display:inline-block;background:#e2ede3;color:#23513d;padding:2px 9px;border-radius:20px;font-size:12px;font-weight:650}
.attention{background:#fbe5d6;color:#863c20}.open{background:#e2eaf5;color:#324d78}.muted{background:#e9ece7;color:#4a5a52}.side time{margin-top:4px}
a{color:#295c49}.back{font-size:13px;font-weight:600}article{padding:14px 20px 14px 38px;position:relative}
article:before{content:"";position:absolute;left:18px;top:23px;width:7px;height:7px;border-radius:50%;background:#60816b}
article strong{display:block}dl{display:flex;flex-wrap:wrap;gap:4px 16px;margin:6px 0 0}dl div{display:flex;gap:5px}dd{margin:0}
main{overflow-wrap:anywhere}.empty{padding:20px;color:#53685e}.id,.mono{font-family:monospace}
.panel-pad{padding:18px 20px}.form-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.field-full{grid-column:1/-1}.field label{display:block;font-size:13px;font-weight:600;margin-bottom:4px}
.field input,.field select,.field textarea{width:100%;padding:8px 10px;border:1px solid #bcc7b9;border-radius:8px;background:#fff;color:#172e27;font:inherit}
.field textarea{min-height:84px;resize:vertical}.help{color:#53685e;font-size:12px;margin:4px 0 0}
.actions{display:flex;gap:10px;align-items:center;margin-top:12px}
button{background:#1d453b;color:#fbf6df;border:0;border-radius:8px;padding:9px 16px;font:600 14px inherit;cursor:pointer}
button:hover{background:#295c49}.btn-danger{background:#863c20}.btn-danger:hover{background:#6d2f18}
.notice{background:#fbe5d6;border:1px solid #e7bfa5;color:#6d2f18;padding:12px 16px;border-radius:10px;margin:12px 0}
.table-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:10px 12px;text-align:left;border-top:1px solid #dde2d8;vertical-align:top}
thead th{border-top:0;color:#53685e;font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.03em}
.sparkline{padding:14px 18px}.meta-dl{padding:14px 20px}
.diag-box{background:#fffefa;border:1px solid #ccd4c9;border-radius:12px;padding:12px 16px;margin-top:12px}
.diag-box summary{cursor:pointer;font-weight:600;font-size:13px;color:#172e27}
.diag{margin:10px 0 0;padding:10px 12px;background:#f4f4ed;border:1px solid #dde2d8;border-radius:8px;font:12px/1.45 monospace;white-space:pre-wrap;overflow-x:auto;max-height:360px}
.exp-diag{margin-top:6px}.exp-diag summary{cursor:pointer;font-size:12px;font-weight:600;color:#53685e}
.exp-diag pre{margin:6px 0 0;padding:8px 10px;background:#f4f4ed;border:1px solid #dde2d8;border-radius:6px;font:12px/1.4 monospace;white-space:pre-wrap;overflow-x:auto;max-height:240px}
@media(max-width:900px){
.wrap:has(.refresh){padding-top:7px;gap:5px 10px}
.wrap:has(.refresh) .nav{order:1;flex-basis:100%;margin-left:0}
.wrap:has(.refresh) .nav a{padding:9px 0 12px}
}
@media(max-width:700px){
.wrap{padding-top:7px;gap:5px 10px}.nav{margin:0;flex-basis:100%;gap:clamp(12px,4vw,22px)}
.nav a{padding:9px 0 12px;font-size:clamp(11px,3vw,13px)}
}
@media(max-width:640px){.form-grid{grid-template-columns:1fr}.stats{grid-template-columns:1fr}}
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


def _page_shell(
    title: str,
    body_html: str,
    *,
    refresh_seconds: int = 15,
    active_nav: str = "activity",
    show_nav: bool = False,
    nav_links=None,
) -> str:
    nav_html = ""
    if nav_links is not None:
        items = []
        for label, href in nav_links:
            cls = ""
            if (active_nav == "activity" and href == "/") or (active_nav == "autoresearch" and href == "/autoresearch"):
                cls = ' class="active"'
            items.append(f'<a href="{escape(href)}"{cls}>{escape(label)}</a>')
        if items:
            nav_html = f'<nav class="nav" aria-label="Primary">{"".join(items)}</nav>'
    elif show_nav:
        act_cls = ' class="active"' if active_nav == "activity" else ""
        auto_cls = ' class="active"' if active_nav == "autoresearch" else ""
        nav_html = (
            f'<nav class="nav" aria-label="Primary">'
            f'<a href="/"{act_cls}>Activity</a>'
            f'<a href="/autoresearch"{auto_cls}>Autoresearch</a>'
            f"</nav>"
        )
    refresh_meta = f'<meta http-equiv="refresh" content="{refresh_seconds}">' if refresh_seconds else ""
    refresh_label = f'<span class="refresh">Refreshes every {refresh_seconds}s</span>' if refresh_seconds else ""
    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" '
        f'content="width=device-width, initial-scale=1">{refresh_meta}'
        f"<title>{escape(title)} · Arondir</title><style>{STYLE}</style><header><div class=\"wrap\">"
        f'<img src="/logo.png" alt=""><span class="brand">Arondir</span>{nav_html}'
        f"{refresh_label}</div></header><main>{body_html}</main></html>"
    )


def render(logs, route, *, autoresearch_nav: bool = False, nav_links=None):
    selected = _RUN_ROUTE.fullmatch(route)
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
    title = "Worker activity"
    intro = ""
    if selected:
        intro = '<a class="back" href="/">← All runs</a>'
        title = "Run timeline"
        for event in reversed(runs[0][1]):
            details = "".join(
                f"<div><dt>{key}</dt><dd>{escape(event[key])}</dd></div>"
                for key in FIELDS if event.get(key) not in (None, "")
            )
            rows.append(
                f'<article><time>{escape(event.get("time", ""))}</time>'
                f'<strong>{escape(event.get("event", "Event"))}</strong><dl>{details}</dl></article>'
            )
        summary = f'<p class="id">{selected[1]}</p>'
        heading = "Latest events"
    else:
        for run_id, events in runs:
            latest = events[-1] if events else {}
            context = next(
                (
                    e
                    for e in reversed(events)
                    if e.get("stage") or e.get("repo") or e.get("event") in ("queue.idle", "intake.missing", "monitor.selected")
                ),
                {},
            )
            if any(
                e.get("event") in ("job.failed", "run.failed") or e.get("blocker") or e.get("success") is False
                for e in events
            ):
                status, color = "Attention", "attention"
            elif latest.get("event") == "run.finished":
                status, color = "Finished", ""
            else:
                status, color = "No finish recorded", "open"
            if status in counts:
                counts[status] += 1
            command = latest.get("command", "")
            label = {"run": "Assignment run", "monitor": "PR monitor"}.get(command, "Worker run")
            subtitle = " · ".join(
                escape(value)
                for value in (context.get("repo"), context.get("stage") or context.get("event"), run_id[:8])
                if value
            )
            rows.append(
                f'<a class="row" href="/runs/{run_id}"><div><strong>{label}</strong>'
                f'<small>{subtitle}</small></div><div class="side"><span class="pill {color}">{status}</span>'
                f'<time>{escape(latest.get("time", ""))}</time></div></a>'
            )
        metrics = (("Recent runs", len(runs)), ("Finished", counts["Finished"]), ("Need attention", counts["Attention"]))
        summary = (
            '<div class="stats">'
            + "".join(f'<div class="stat"><strong>{value}</strong><span>{label}</span></div>' for label, value in metrics)
            + "</div>"
        )
        heading = "Run history"
    content = "".join(rows) or '<p class="empty">No run events yet.</p>'
    body = f"{intro}<h1>{title}</h1>{summary}<h2>{heading}</h2><div class=\"panel\">{content}</div>"
    return _page_shell(
        title,
        body,
        refresh_seconds=15,
        active_nav="activity",
        show_nav=autoresearch_nav,
        nav_links=nav_links,
    )


class DashboardApp(AutoresearchDashboardMixin):
    """Route handler for worker logs and volume-isolated autoresearch UI/API."""

    def __init__(
        self,
        logs: Path,
        state: Path | None = None,
        meta: Path | None = None,
        inbox: Path | None = None,
        *,
        allowed_hosts: Iterable[str] | None = None,
        nav_links=None,
    ):
        self.logs_dir = Path(logs)
        self.state_dir = Path(state) if state is not None else None
        self.meta_dir = Path(meta) if meta is not None else None
        self.inbox_dir = Path(inbox) if inbox is not None else None
        self.allowed_hosts = normalize_allowed_hosts(allowed_hosts)
        self._nav_links = nav_links
        self._csrf_key = secrets.token_bytes(32)

    def _page_shell(self, title: str, body_html: str, *, refresh_seconds: int = 15, active_nav: str = "activity", show_nav: bool = False) -> str:
        return _page_shell(
            title,
            body_html,
            refresh_seconds=refresh_seconds,
            active_nav=active_nav,
            show_nav=show_nav,
            nav_links=self._nav_links,
        )

    def handle_get(self, route: str, headers) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        if route == "/logo.png":
            return 200, "image/png", Path(__file__).with_name("logo.png").read_bytes(), []

        if route == "/" or _RUN_ROUTE.fullmatch(route):
            page = render(self.logs_dir, route, autoresearch_nav=self.autoresearch_enabled)
            if page is None:
                raise _HttpError(404, "Not found")
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), []

        return self._handle_autoresearch_get(route, headers)

    def handle_post(self, route: str, headers, rfile) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        return self._handle_autoresearch_post(route, headers, rfile)


def make_handler(app: DashboardApp):
    class Handler(BaseHTTPRequestHandler):
        def _send_payload(self, status: int, content_type: str, body: bytes, extra_headers: list[tuple[str, str]]):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if content_type != "image/png":
                self.send_header("Cache-Control", "no-store")
            if content_type.startswith("text/html"):
                self.send_header("Content-Security-Policy", STRICT_CSP)
            for name, value in extra_headers:
                self.send_header(name, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_http_error(self, route: str, status: int, message: str):
            self.close_connection = True
            if route.startswith("/api/"):
                body = json.dumps({"error": message}).encode("utf-8")
                self._send_payload(status, "application/json; charset=utf-8", body, [])
                return
            if status in {400, 403, 404, 409, 411, 413, 415} and route.startswith("/autoresearch"):
                page = app._render_error_page(status, message)
                self._send_payload(status, "text/html; charset=utf-8", page.encode("utf-8"), [])
                return
            self.send_error(status)

        def _route(self) -> str | None:
            try:
                return urlsplit(self.path).path
            except ValueError:
                self.close_connection = True
                self.send_error(400)
                return None

        def do_GET(self):
            route = self._route()
            if route is None:
                return
            try:
                status, content_type, body, extra = app.handle_get(route, self.headers)
            except _HttpError as exc:
                self._send_http_error(route, exc.status, exc.message)
                return
            except OSError:
                self.send_error(500)
                return
            self._send_payload(status, content_type, body, extra)

        def do_POST(self):
            route = self._route()
            if route is None:
                return
            try:
                status, content_type, body, extra = app.handle_post(route, self.headers, self.rfile)
            except _HttpError as exc:
                self._send_http_error(route, exc.status, exc.message)
                return
            except OSError:
                self.close_connection = True
                self.send_error(500)
                return
            self._send_payload(status, content_type, body, extra)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs", type=Path, required=True)
    parser.add_argument("--state", type=Path, default=None)
    parser.add_argument("--meta", type=Path, default=None)
    parser.add_argument("--inbox", type=Path, default=None)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        help="Allowed Host header hostname for mutating requests (repeatable; defaults to loopback hosts when --bind is loopback)",
    )
    args = parser.parse_args()

    if args.allowed_host:
        allowed_hosts = args.allowed_host
    elif args.bind.strip().lower().strip("[]") in LOOPBACK_HOSTS:
        allowed_hosts = LOOPBACK_HOSTS
    else:
        allowed_hosts = None

    try:
        app = DashboardApp(
            args.logs,
            state=args.state,
            meta=args.meta,
            inbox=args.inbox,
            allowed_hosts=allowed_hosts,
        )
    except ValueError as exc:
        parser.error(str(exc))
    with ThreadingHTTPServer((args.bind, args.port), make_handler(app)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
