"""Volume-isolated dashboard view and secret-free JSON API for Arondir."""
import argparse
import hmac
import html
import json
import math
import re
import secrets
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .autoresearch_store import (
    JOB_ID_RE,
    enqueue_job,
    is_cancelled,
    list_inbox_jobs,
    list_states,
    read_meta,
    read_state,
    request_cancel,
)

RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
_RUN_ROUTE = re.compile(r"/runs/([0-9a-f]{32})")
_AUTORESEARCH_JOB_ROUTE = re.compile(rf"/autoresearch/({JOB_ID_RE.pattern})")
_AUTORESEARCH_CANCEL_ROUTE = re.compile(rf"/autoresearch/({JOB_ID_RE.pattern})/cancel")
_API_JOB_ROUTE = re.compile(rf"/api/autoresearch/jobs/({JOB_ID_RE.pattern})")
_API_CANCEL_ROUTE = re.compile(rf"/api/autoresearch/jobs/({JOB_ID_RE.pattern})/cancel")

STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
MAX_BODY_BYTES = 65536
_ACTIVE_STATUSES = frozenset({"queued", "researching", "verifying"})
_CLOSED_META_DEFAULT = {
    "allowed_repos": [],
    "enabled": False,
    "default_max_iterations": 25,
    "max_iterations_limit": 100,
    "default_max_minutes": 60,
    "max_minutes_limit": 480,
    "default_open_pr": True,
}

STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f4f4ed;color:#172e27;font:15px/1.5 "Inter",system-ui,sans-serif}
header{background:#102e27;color:#fbf6df;border-bottom:3px solid #c1a668}
.wrap,main{max-width:980px;margin:auto;padding:0 clamp(16px,5vw,52px)}
.wrap{display:flex;align-items:center;gap:12px;min-height:76px;flex-wrap:wrap}.brand{font:600 26px Georgia,serif;letter-spacing:-.7px}
.wrap img{width:48px;height:48px;object-fit:contain}.refresh{margin-left:auto;color:#c9d8c9;font-size:12px}
.nav{display:flex;gap:8px;margin-left:16px}.nav a{color:#c9d8c9;text-decoration:none;padding:6px 12px;border-radius:8px;font-size:13px;font-weight:600}
.nav a:hover,.nav a.active{background:#1d453b;color:#fbf6df}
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
@media(max-width:640px){.form-grid{grid-template-columns:1fr}.stats{grid-template-columns:1fr}}
@media(max-width:500px){.stat{padding:10px}.stat strong{font-size:28px}.row{padding:12px;gap:6px}.wrap{min-height:64px}}
"""
FIELDS = ("repo", "job", "stage", "outcome", "issue", "pr", "blocker", "next", "success")


class _HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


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


def escape(value):
    return html.escape(str(value), quote=True)


def _finite_or_none(value) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _format_metric_number(value) -> str:
    if value is None or isinstance(value, bool):
        return "-"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "-"
        if value.is_integer():
            return str(int(value))
        return f"{value:.6g}"
    return str(value)


def _format_delta_pct(delta_pct) -> str:
    if delta_pct is None or isinstance(delta_pct, bool) or not isinstance(delta_pct, (int, float)):
        return ""
    if not math.isfinite(delta_pct):
        return ""
    if round(delta_pct, 1) == round(delta_pct, 2):
        return f"{delta_pct:+.1f}%"
    return f"{delta_pct:+.2f}%"


def _format_metric_summary(metric: dict) -> str:
    if not isinstance(metric, dict):
        return ""
    baseline = metric.get("baseline")
    best = metric.get("best")
    if baseline is None or best is None:
        return ""
    unit = metric.get("unit") or ""
    b_str = f"{_format_metric_number(baseline)}{unit}"
    best_str = f"{_format_metric_number(best)}{unit}"
    delta = _format_delta_pct(metric.get("delta_pct"))
    delta_part = f" ({delta})" if delta else ""
    return f"{b_str} → {best_str}{delta_part}"


def _format_duration_ms(duration_ms) -> str:
    if duration_ms is None or isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
        return "-"
    if not math.isfinite(duration_ms) or duration_ms < 0:
        return "-"
    if duration_ms < 1000:
        return f"{int(round(duration_ms))}ms"
    secs = duration_ms / 1000.0
    if secs < 60:
        return f"{secs:.1f}s"
    mins = int(secs // 60)
    rem = int(secs % 60)
    return f"{mins}m {rem}s"


def _parse_iso_ts(raw) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _format_elapsed(started_at, finished_at=None, created_at=None) -> str:
    start_dt = _parse_iso_ts(started_at) or _parse_iso_ts(created_at)
    if start_dt is None:
        return "-"
    end_dt = _parse_iso_ts(finished_at) or datetime.now(UTC)
    seconds = max(0, int((end_dt - start_dt).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    mins, rem_s = divmod(seconds, 60)
    if mins < 60:
        return f"{mins}m {rem_s}s"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h {rem_m}m"


def _safe_http_url(raw_url) -> str | None:
    if not isinstance(raw_url, str):
        return None
    url = raw_url.strip()
    if not url or any(ord(c) < 32 or c.isspace() for c in url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return url


def _pill_class(status: str) -> str:
    if status in {"failed", "blocked"}:
        return "attention"
    if status in _ACTIVE_STATUSES:
        return "open"
    if status == "cancelled":
        return "muted"
    return ""


def _page_shell(title: str, body_html: str, *, refresh_seconds: int = 15, active_nav: str = "activity", show_nav: bool = False) -> str:
    nav_html = ""
    if show_nav:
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


def _build_sparkline_svg(experiments: list, metric: dict) -> str:
    points = []
    for pos, exp in enumerate(experiments or []):
        if not isinstance(exp, dict):
            continue
        val = exp.get("metric")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            continue
        idx = exp.get("index")
        label_idx = idx if isinstance(idx, int) and not isinstance(idx, bool) else pos + 1
        status = str(exp.get("status") or "discard")
        points.append((label_idx, status, float(val)))

    if not points:
        return '<p class="empty">No numeric metric samples yet.</p>'

    width = 640
    height = 150
    pad_l, pad_r, pad_t, pad_b = 18.0, 18.0, 20.0, 24.0
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    values = [p[2] for p in points]
    min_v = min(values)
    max_v = max(values)
    span = max_v - min_v

    def map_x(i: int) -> float:
        if len(points) == 1:
            return pad_l + plot_w / 2.0
        return pad_l + (i / (len(points) - 1)) * plot_w

    def map_y(v: float) -> float:
        if span == 0.0:
            return pad_t + plot_h / 2.0
        return pad_t + plot_h - ((v - min_v) / span) * plot_h

    coords = [(map_x(i), map_y(val), idx, status, val) for i, (idx, status, val) in enumerate(points)]
    unit = str((metric or {}).get("unit") or "")

    svg_parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="150" role="img" '
        f'aria-label="Experiment metric sparkline">'
    ]

    baseline = (metric or {}).get("baseline")
    if isinstance(baseline, (int, float)) and not isinstance(baseline, bool) and math.isfinite(baseline):
        base_f = float(baseline)
        if min_v <= base_f <= max_v:
            by = map_y(base_f)
            svg_parts.append(
                f'<line x1="{pad_l:.2f}" y1="{by:.2f}" x2="{width - pad_r:.2f}" y2="{by:.2f}" '
                f'stroke="#ccd4c9" stroke-width="1" stroke-dasharray="4 4"/>'
            )

    if len(coords) >= 2:
        pts_attr = " ".join(f"{x:.2f},{y:.2f}" for x, y, _, _, _ in coords)
        svg_parts.append(
            f'<polyline fill="none" stroke="#496e61" stroke-width="2.5" '
            f'stroke-linejoin="round" stroke-linecap="round" points="{pts_attr}"/>'
        )

    dot_colors = {"keep": "#23513d", "discard": "#bd8653", "crash": "#863c20"}
    for x, y, idx, status, val in coords:
        fill = dot_colors.get(status, "#496e61")
        tip = escape(f"#{idx} ({status}): {_format_metric_number(val)}{unit}")
        svg_parts.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4.2" fill="{fill}"><title>{tip}</title></circle>')

    max_label = escape(f"max {_format_metric_number(max_v)}{unit}")
    min_label = escape(f"min {_format_metric_number(min_v)}{unit}")
    svg_parts.append(f'<text x="{pad_l:.2f}" y="13.00" fill="#53685e" font-size="11">{max_label}</text>')
    svg_parts.append(f'<text x="{pad_l:.2f}" y="{height - 6:.2f}" fill="#53685e" font-size="11">{min_label}</text>')
    svg_parts.append("</svg>")
    return "".join(svg_parts)


def render(logs, route, *, autoresearch_nav: bool = False):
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
    return _page_shell(title, body, refresh_seconds=15, active_nav="activity", show_nav=autoresearch_nav)


def _parse_netloc_host_port(netloc: str) -> tuple[str, int | None] | None:
    if not netloc or any(c.isspace() for c in netloc):
        return None
    try:
        parsed = urlsplit(f"http://{netloc}")
        port = parsed.port
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if not parsed.hostname or parsed.path or parsed.query or parsed.fragment:
        return None
    return parsed.hostname.lower(), port


def _url_matches_host(raw_url: str, host_header: str, *, require_origin_shape: bool = False) -> bool:
    host_parts = _parse_netloc_host_port(host_header)
    if host_parts is None:
        return False
    cleaned = raw_url.strip()
    if not cleaned or cleaned.lower() == "null":
        return False
    try:
        parsed = urlsplit(cleaned)
        url_port = parsed.port
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if require_origin_shape and (parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        return False
    host_name, host_port = host_parts
    if parsed.hostname.lower() != host_name:
        return False
    default_port = 443 if scheme == "https" else 80
    eff_url_port = url_port if url_port is not None else default_port
    eff_host_port = host_port if host_port is not None else default_port
    return eff_url_port == eff_host_port


def _single_host_header(headers) -> str | None:
    hosts = headers.get_all("Host") or []
    if len(hosts) != 1:
        return None
    return hosts[0].strip()


def _media_type(headers) -> str:
    raw = headers.get("Content-Type") or ""
    return raw.split(";", 1)[0].strip().lower()


def _read_request_body(headers, rfile) -> bytes:
    if headers.get_all("Transfer-Encoding"):
        raise _HttpError(411, "Transfer-Encoding is not supported; Content-Length is required")
    cl_values = headers.get_all("Content-Length") or []
    if not cl_values:
        raise _HttpError(411, "Content-Length header is required")
    if len(cl_values) > 1:
        raise _HttpError(411, "Multiple Content-Length headers are not allowed")
    raw_len = cl_values[0].strip()
    if not re.fullmatch(r"[0-9]+", raw_len):
        raise _HttpError(411, "Invalid Content-Length header")
    if len(raw_len) > 10:
        raise _HttpError(413, f"Request body exceeds {MAX_BODY_BYTES} byte limit")
    length = int(raw_len)
    if length > MAX_BODY_BYTES:
        raise _HttpError(413, f"Request body exceeds {MAX_BODY_BYTES} byte limit")
    data = rfile.read(length) if length > 0 else b""
    if len(data) != length:
        raise _HttpError(400, "Incomplete request body")
    return data


def _parse_int_field(raw: str | None, field_name: str) -> int | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if not re.fullmatch(r"-?[0-9]+", text):
        raise ValueError(f"{field_name} must be an integer")
    return int(text)


def _parse_bool_field(values: list[str], field_name: str) -> bool | None:
    if not values:
        return None
    raw = values[-1].strip().lower()
    if raw == "":
        return None
    if raw in {"true", "1", "yes", "on"}:
        return True
    if raw in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"{field_name} must be a boolean")


class DashboardApp:
    """Route handler for worker logs and volume-isolated autoresearch UI/API."""

    def __init__(self, logs: Path, state: Path | None = None, meta: Path | None = None, inbox: Path | None = None):
        self.logs_dir = Path(logs)
        self.state_dir = Path(state) if state is not None else None
        self.meta_dir = Path(meta) if meta is not None else None
        self.inbox_dir = Path(inbox) if inbox is not None else None
        self._csrf_key = secrets.token_bytes(32)

    @property
    def autoresearch_enabled(self) -> bool:
        return self.state_dir is not None or self.inbox_dir is not None

    @property
    def write_enabled(self) -> bool:
        return self.inbox_dir is not None

    def _mint_csrf_token(self) -> str:
        nonce = secrets.token_urlsafe(24)
        sig = hmac.new(self._csrf_key, nonce.encode("ascii"), "sha256").hexdigest()
        return f"{nonce}.{sig}"

    def _is_valid_csrf_token(self, token: str | None) -> bool:
        if not isinstance(token, str) or not token.isascii() or "." not in token:
            return False
        nonce, sig = token.split(".", 1)
        if not nonce or not sig:
            return False
        expected = hmac.new(self._csrf_key, nonce.encode("ascii"), "sha256").hexdigest()
        return hmac.compare_digest(sig.encode("ascii"), expected.encode("ascii"))

    def _extract_csrf_cookie(self, headers) -> str | None:
        found = []
        for header in headers.get_all("Cookie") or []:
            for part in header.split(";"):
                if "=" not in part:
                    continue
                name, val = part.split("=", 1)
                if name.strip() == "arondir_csrf":
                    cleaned = val.strip()
                    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
                        cleaned = cleaned[1:-1]
                    found.append(cleaned)
        if len(found) != 1:
            return None
        return found[0]

    def _resolve_page_csrf(self, headers) -> tuple[str, str]:
        existing = self._extract_csrf_cookie(headers)
        token = existing if self._is_valid_csrf_token(existing) else self._mint_csrf_token()
        cookie_hdr = f"arondir_csrf={token}; HttpOnly; SameSite=Strict; Path=/"
        return token, cookie_hdr

    def _verify_csrf(self, headers, form_token: str | None) -> None:
        cookie_token = self._extract_csrf_cookie(headers)
        if (
            not cookie_token
            or not isinstance(form_token, str)
            or not form_token.isascii()
            or not self._is_valid_csrf_token(cookie_token)
            or not hmac.compare_digest(cookie_token.encode("utf-8"), form_token.encode("utf-8"))
        ):
            raise _HttpError(403, "Invalid or missing CSRF token")

    def _check_html_same_origin(self, headers) -> None:
        host = _single_host_header(headers)
        if host is None:
            raise _HttpError(403, "Invalid Host header")
        origins = headers.get_all("Origin") or []
        referers = headers.get_all("Referer") or []
        if len(origins) > 1 or len(referers) > 1:
            raise _HttpError(403, "Ambiguous Origin or Referer header")
        if not origins and not referers:
            raise _HttpError(403, "Same-origin Origin or Referer header required")
        if origins and not _url_matches_host(origins[0], host, require_origin_shape=True):
            raise _HttpError(403, "Cross-origin request rejected")
        if referers and not _url_matches_host(referers[0], host, require_origin_shape=False):
            raise _HttpError(403, "Cross-origin Referer rejected")

    def _check_json_origin(self, headers) -> None:
        origins = headers.get_all("Origin") or []
        if not origins:
            return
        if len(origins) > 1:
            raise _HttpError(403, "Ambiguous Origin header")
        host = _single_host_header(headers)
        if host is None or not _url_matches_host(origins[0], host, require_origin_shape=True):
            raise _HttpError(403, "Cross-origin request rejected")

    def _load_meta(self, *, strict: bool = False) -> dict:
        if self.meta_dir is None:
            return dict(_CLOSED_META_DEFAULT)
        try:
            return read_meta(self.meta_dir)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            if strict:
                raise _HttpError(400, f"Invalid metadata configuration: {exc}") from exc
            return dict(_CLOSED_META_DEFAULT)

    def _meta_public(self, meta: dict) -> dict:
        allowed = [str(r) for r in meta.get("allowed_repos", []) if isinstance(r, str)]
        payload = {
            "allowed_repos": allowed,
            "enabled": bool(meta.get("enabled", False)),
            "default_max_iterations": int(meta.get("default_max_iterations", 25)),
            "max_iterations_limit": int(meta.get("max_iterations_limit", 100)),
            "default_max_minutes": int(meta.get("default_max_minutes", 60)),
            "max_minutes_limit": int(meta.get("max_minutes_limit", 480)),
            "default_open_pr": bool(meta.get("default_open_pr", True)),
        }
        if isinstance(meta.get("updated_at"), str):
            payload["updated_at"] = meta["updated_at"]
        return payload

    def _check_job_symlinks(self, job_id: str) -> None:
        if self.state_dir is not None:
            if self.state_dir.is_symlink() or (self.state_dir / f"{job_id}.json").is_symlink():
                raise _HttpError(404, "Not found")
        if self.inbox_dir is not None:
            if (
                self.inbox_dir.is_symlink()
                or (self.inbox_dir / f"job-{job_id}.json").is_symlink()
                or (self.inbox_dir / f"cancel-{job_id}.json").is_symlink()
            ):
                raise _HttpError(404, "Not found")

    def _safe_is_cancelled(self, job_id: str) -> bool:
        if self.inbox_dir is None:
            return False
        try:
            return is_cancelled(self.inbox_dir, job_id)
        except ValueError:
            return False

    def _sanitize_state_snapshot(self, snap: dict, *, include_experiments: bool) -> dict:
        job_id = str(snap.get("job_id") or "")
        raw_metric = snap.get("metric") if isinstance(snap.get("metric"), dict) else {}
        metric_name = raw_metric.get("name")
        metric_unit = raw_metric.get("unit")
        metric = {
            "name": str(metric_name) if metric_name not in (None, "") else None,
            "unit": str(metric_unit) if metric_unit not in (None, "") else None,
            "direction": raw_metric.get("direction"),
            "baseline": _finite_or_none(raw_metric.get("baseline")),
            "best": _finite_or_none(raw_metric.get("best")),
            "delta_pct": _finite_or_none(raw_metric.get("delta_pct")),
        }
        data = {
            "job_id": job_id,
            "repo": snap.get("repo"),
            "base_branch": snap.get("base_branch"),
            "goal_summary": snap.get("goal_summary"),
            "status": snap.get("status") or "unknown",
            "stop_reason": snap.get("stop_reason"),
            "started_at": snap.get("started_at"),
            "finished_at": snap.get("finished_at"),
            "updated_at": snap.get("updated_at"),
            "merged_at": snap.get("merged_at"),
            "iterations_completed": snap.get("iterations_completed", 0),
            "max_iterations": snap.get("max_iterations"),
            "max_minutes": snap.get("max_minutes"),
            "metric": metric,
            "kept_count": int(snap.get("kept_count") or 0),
            "discarded_count": int(snap.get("discarded_count") or 0),
            "crashed_count": int(snap.get("crashed_count") or 0),
            "branch": snap.get("branch"),
            "head": snap.get("head"),
            "pr_url": snap.get("pr_url"),
            "verification_summary": snap.get("verification_summary"),
            "run_id": snap.get("run_id"),
            "cancel_requested": self._safe_is_cancelled(job_id) if JOB_ID_RE.fullmatch(job_id) else False,
        }
        if include_experiments:
            exps = []
            for exp in snap.get("experiments") or []:
                if not isinstance(exp, dict):
                    continue
                ts = exp.get("timestamp")
                if isinstance(ts, bool) or not isinstance(ts, (int, float, str)):
                    ts = None
                elif isinstance(ts, float) and not math.isfinite(ts):
                    ts = None
                exps.append(
                    {
                        "index": exp.get("index"),
                        "status": exp.get("status"),
                        "metric": _finite_or_none(exp.get("metric")),
                        "commit": exp.get("commit"),
                        "description": exp.get("description"),
                        "duration_ms": _finite_or_none(exp.get("duration_ms")),
                        "timestamp": ts,
                    }
                )
            data["experiments"] = exps
        return data

    def _sanitize_queued_job(self, item: dict) -> dict:
        job_id = str(item.get("job_id") or "")
        goal = " ".join(str(item.get("goal") or "").split())[:240]
        return {
            "job_id": job_id,
            "repo": item.get("repo"),
            "base_branch": item.get("base_branch"),
            "goal_summary": goal,
            "public_title": item.get("public_title"),
            "status": "queued",
            "created_at": item.get("created_at"),
            "max_iterations": item.get("max_iterations"),
            "max_minutes": item.get("max_minutes"),
            "open_pr": item.get("open_pr"),
            "metric_name": item.get("metric_name"),
            "metric_unit": item.get("metric_unit"),
            "metric_direction": item.get("metric_direction"),
            "cancel_requested": self._safe_is_cancelled(job_id) if JOB_ID_RE.fullmatch(job_id) else False,
        }

    def _load_job(self, job_id: str) -> dict:
        if not JOB_ID_RE.fullmatch(job_id):
            raise _HttpError(404, "Not found")
        self._check_job_symlinks(job_id)
        if self.state_dir is not None:
            try:
                snap = read_state(self.state_dir, job_id)
            except (ValueError, json.JSONDecodeError) as exc:
                raise _HttpError(404, "Not found") from exc
            if snap is not None:
                return self._sanitize_state_snapshot(snap, include_experiments=True)
        if self.inbox_dir is not None:
            try:
                queued_items = list_inbox_jobs(self.inbox_dir)
            except ValueError as exc:
                raise _HttpError(404, "Not found") from exc
            for item in queued_items:
                if item.get("job_id") == job_id:
                    return self._sanitize_queued_job(item)
        raise _HttpError(404, "Autoresearch job not found")

    def _list_jobs(self) -> list[dict]:
        jobs = []
        seen_ids = set()
        if self.inbox_dir is not None and not self.inbox_dir.is_symlink():
            try:
                inbox_items = list_inbox_jobs(self.inbox_dir)
            except ValueError:
                inbox_items = []
        else:
            inbox_items = []

        if self.state_dir is not None and not self.state_dir.is_symlink():
            try:
                states = list_states(self.state_dir, limit=50)
            except ValueError:
                states = []
        else:
            states = []

        for snap in states:
            jid = snap.get("job_id")
            if isinstance(jid, str):
                seen_ids.add(jid)

        for item in inbox_items:
            jid = item.get("job_id")
            if not isinstance(jid, str) or jid in seen_ids:
                continue
            if self.state_dir is not None and not self.state_dir.is_symlink():
                try:
                    if read_state(self.state_dir, jid) is not None:
                        continue
                except (ValueError, json.JSONDecodeError, OSError):
                    continue
            jobs.append(self._sanitize_queued_job(item))

        for snap in states:
            jobs.append(self._sanitize_state_snapshot(snap, include_experiments=False))
        return jobs

    def _render_autoresearch_list(self, csrf_token: str) -> str:
        meta = self._meta_public(self._load_meta(strict=False))
        jobs = self._list_jobs()

        active_count = sum(1 for j in jobs if j.get("status") in _ACTIVE_STATUSES)
        pr_count = sum(1 for j in jobs if j.get("pr_url"))
        metrics = (("Jobs", len(jobs)), ("Active / queued", active_count), ("With PR", pr_count))
        summary = (
            '<div class="stats">'
            + "".join(f'<div class="stat"><strong>{value}</strong><span>{label}</span></div>' for label, value in metrics)
            + "</div>"
        )

        rows = []
        for job in jobs:
            jid = str(job.get("job_id") or "")
            status = str(job.get("status") or "unknown")
            cancel_tag = ' <span class="pill muted">cancelling</span>' if job.get("cancel_requested") else ""
            pill = f'<span class="pill {_pill_class(status)}">{escape(status)}</span>{cancel_tag}'

            iters = job.get("iterations_completed", 0)
            max_iters = job.get("max_iterations")
            iter_text = f"{iters}/{max_iters} iter" if (status != "queued" and max_iters is not None) else (
                f"max {max_iters} iter" if max_iters is not None else f"{iters} iter"
            )
            kept = job.get("kept_count")
            kept_text = f"{kept} kept" if kept is not None else ""
            metric_text = _format_metric_summary(job.get("metric") or {})
            elapsed_text = _format_elapsed(job.get("started_at"), job.get("finished_at"), job.get("created_at"))
            sub_parts = [p for p in (job.get("repo"), iter_text, metric_text, kept_text, elapsed_text) if p]
            subtitle = " · ".join(escape(p) for p in sub_parts)
            goal_line = escape(job.get("goal_summary") or job.get("public_title") or jid[:12])
            pr_link = ""
            safe_pr = _safe_http_url(job.get("pr_url"))
            if safe_pr:
                pr_link = f'<time><a href="{escape(safe_pr)}" rel="noopener noreferrer">View PR</a></time>'
            rows.append(
                f'<div class="row"><div><a href="/autoresearch/{escape(jid)}"><strong>{goal_line}</strong></a>'
                f'<small>{subtitle}</small></div>'
                f'<div class="side">{pill}<time class="mono">{escape(jid[:8])}</time>{pr_link}</div></div>'
            )

        jobs_panel = "".join(rows) or '<p class="empty">No autoresearch jobs yet.</p>'

        form_html = ""
        if self.write_enabled:
            allowed_repos = meta["allowed_repos"]
            has_wildcard = any("*" in repo for repo in allowed_repos)
            if allowed_repos and not has_wildcard:
                options = "".join(f'<option value="{escape(r)}">{escape(r)}</option>' for r in allowed_repos)
                repo_input = f'<select id="f-repo" name="repo" required>{options}</select>'
            else:
                datalist = "".join(f'<option value="{escape(r)}">' for r in allowed_repos)
                repo_input = (
                    '<input id="f-repo" name="repo" type="text" list="allowed-repos" required placeholder="owner/repo">'
                    f'<datalist id="allowed-repos">{datalist}</datalist>'
                )
            disabled_notice = ""
            if not meta["enabled"]:
                disabled_notice = '<div class="notice">Autoresearch submissions are currently disabled in operator metadata.</div>'
            open_pr_yes = " selected" if meta["default_open_pr"] else ""
            open_pr_no = "" if meta["default_open_pr"] else " selected"
            allowed_hint = ", ".join(allowed_repos) if allowed_repos else "none configured"
            form_html = (
                f'<h2>New Autoresearch Job</h2>{disabled_notice}<div class="panel panel-pad">'
                f'<form method="post" action="/autoresearch/new">'
                f'<input type="hidden" name="_csrf" value="{escape(csrf_token)}">'
                f'<div class="form-grid">'
                f'<div class="field"><label for="f-repo">Repository</label>{repo_input}'
                f'<p class="help">Allowed: {escape(allowed_hint)}</p></div>'
                f'<div class="field"><label for="f-branch">Base branch (optional)</label>'
                f'<input id="f-branch" name="base_branch" type="text" placeholder="default branch"></div>'
                f'<div class="field field-full"><label for="f-goal">Goal</label>'
                f'<textarea id="f-goal" name="goal" required placeholder="Describe what to optimize and constraints..."></textarea></div>'
                f'<div class="field field-full"><label for="f-title">Public PR title (optional)</label>'
                f'<input id="f-title" name="public_title" type="text" placeholder="Autoresearch optimization summary"></div>'
                f'<div class="field"><label for="f-iters">Max iterations</label>'
                f'<input id="f-iters" name="max_iterations" type="number" min="1" max="{meta["max_iterations_limit"]}" '
                f'value="{meta["default_max_iterations"]}"></div>'
                f'<div class="field"><label for="f-mins">Max minutes</label>'
                f'<input id="f-mins" name="max_minutes" type="number" min="1" max="{meta["max_minutes_limit"]}" '
                f'value="{meta["default_max_minutes"]}"></div>'
                f'<div class="field"><label for="f-openpr">Open PR on improvement</label>'
                f'<select id="f-openpr" name="open_pr">'
                f'<option value="true"{open_pr_yes}>Yes (open PR)</option>'
                f'<option value="false"{open_pr_no}>No (local only)</option></select></div>'
                f'<div class="field"><label for="f-dir">Metric direction</label>'
                f'<select id="f-dir" name="metric_direction"><option value="">Auto</option>'
                f'<option value="lower">Lower is better</option><option value="higher">Higher is better</option></select></div>'
                f'<div class="field"><label for="f-mname">Metric name (optional)</label>'
                f'<input id="f-mname" name="metric_name" type="text" placeholder="e.g. latency"></div>'
                f'<div class="field"><label for="f-munit">Metric unit (optional)</label>'
                f'<input id="f-munit" name="metric_unit" type="text" placeholder="e.g. ms"></div>'
                f'<div class="field"><label for="f-measure">Measure command (optional)</label>'
                f'<input id="f-measure" name="measure_cmd" type="text"></div>'
                f'<div class="field"><label for="f-checks">Checks command (optional)</label>'
                f'<input id="f-checks" name="checks_cmd" type="text"></div>'
                f'</div><div class="actions"><button type="submit">Start Autoresearch Job</button></div>'
                f"</form></div>"
            )

        body = f"<h1>Autoresearch</h1>{summary}<h2>Jobs</h2><div class=\"panel\">{jobs_panel}</div>{form_html}"
        refresh = 5 if active_count > 0 else 15
        return _page_shell("Autoresearch", body, refresh_seconds=refresh, active_nav="autoresearch", show_nav=True)

    def _render_autoresearch_detail(self, job: dict, csrf_token: str) -> str:
        jid = str(job.get("job_id") or "")
        status = str(job.get("status") or "unknown")
        metric = job.get("metric") if isinstance(job.get("metric"), dict) else {}
        unit = str(metric.get("unit") or "")

        iters = job.get("iterations_completed", 0)
        max_iters = job.get("max_iterations")
        iter_disp = f"{iters}/{max_iters}" if max_iters is not None else str(iters)
        metric_disp = _format_metric_summary(metric) or "-"
        kept = int(job.get("kept_count") or 0)
        discarded = int(job.get("discarded_count") or 0)
        crashed = int(job.get("crashed_count") or 0)

        cards = (
            '<div class="stats">'
            f'<div class="stat"><strong>{escape(iter_disp)}</strong><span>Iterations</span></div>'
            f'<div class="stat"><strong>{escape(metric_disp)}</strong><span>Metric'
            f'{escape(" (" + str(metric["name"]) + ")") if metric.get("name") else ""}</span></div>'
            f'<div class="stat"><strong>{kept}</strong><span>Kept ({discarded} discarded, {crashed} crashed)</span></div>'
            "</div>"
        )

        cancel_form = ""
        if self.write_enabled and status in _ACTIVE_STATUSES:
            cancel_form = (
                f'<form method="post" action="/autoresearch/{escape(jid)}/cancel">'
                f'<input type="hidden" name="_csrf" value="{escape(csrf_token)}">'
                f'<div class="actions"><button class="btn-danger" type="submit">Cancel job</button></div></form>'
            )

        cancel_badge = ' <span class="pill muted">cancellation requested</span>' if job.get("cancel_requested") else ""
        header_line = (
            f'<p class="id">{escape(jid)} · <span class="pill {_pill_class(status)}">{escape(status)}</span>'
            f"{cancel_badge}</p>"
        )

        meta_items = []
        for label, key in (
            ("Repository", "repo"),
            ("Base branch", "base_branch"),
            ("Branch", "branch"),
            ("Head", "head"),
            ("Stop reason", "stop_reason"),
            ("Verification", "verification_summary"),
            ("Started", "started_at"),
            ("Finished", "finished_at"),
            ("Created", "created_at"),
        ):
            val = job.get(key)
            if val:
                meta_items.append(f"<div><dt>{label}</dt><dd>{escape(val)}</dd></div>")
        elapsed = _format_elapsed(job.get("started_at"), job.get("finished_at"), job.get("created_at"))
        if elapsed != "-":
            meta_items.append(f"<div><dt>Elapsed</dt><dd>{escape(elapsed)}</dd></div>")
        safe_pr = _safe_http_url(job.get("pr_url"))
        if safe_pr:
            meta_items.append(
                f'<div><dt>Pull Request</dt><dd><a href="{escape(safe_pr)}" rel="noopener noreferrer">'
                f"{escape(safe_pr)}</a></dd></div>"
            )
        run_id = job.get("run_id")
        if isinstance(run_id, str) and JOB_ID_RE.fullmatch(run_id):
            meta_items.append(f'<div><dt>Run trace</dt><dd><a href="/runs/{run_id}">{escape(run_id[:8])}</a></dd></div>')
        if job.get("goal_summary"):
            meta_items.append(f'<div><dt>Goal</dt><dd>{escape(job["goal_summary"])}</dd></div>')
        details_panel = f'<div class="panel meta-dl"><dl>{"".join(meta_items)}</dl>{cancel_form}</div>'

        experiments = job.get("experiments") or []
        sparkline = f'<div class="panel sparkline">{_build_sparkline_svg(experiments, metric)}</div>'

        baseline = metric.get("baseline")
        exp_rows = []
        for pos, exp in enumerate(experiments):
            if not isinstance(exp, dict):
                continue
            idx = exp.get("index") if exp.get("index") is not None else pos + 1
            exp_status = str(exp.get("status") or "")
            exp_val = exp.get("metric")
            metric_cell = f"{_format_metric_number(exp_val)}{unit}" if exp_val is not None else "-"
            delta_cell = "-"
            if (
                isinstance(exp_val, (int, float))
                and not isinstance(exp_val, bool)
                and math.isfinite(exp_val)
                and isinstance(baseline, (int, float))
                and not isinstance(baseline, bool)
                and math.isfinite(baseline)
                and baseline != 0
            ):
                pct = ((float(exp_val) - float(baseline)) / abs(float(baseline))) * 100.0
                delta_cell = _format_delta_pct(pct) or "-"
            dur_cell = _format_duration_ms(exp.get("duration_ms"))
            commit_cell = str(exp.get("commit") or "-")
            desc_cell = str(exp.get("description") or "")
            exp_rows.append(
                f"<tr>"
                f"<td>{escape(idx)}</td>"
                f"<td><span class=\"pill {_pill_class(exp_status)}\">{escape(exp_status)}</span></td>"
                f"<td>{escape(metric_cell)}</td>"
                f"<td>{escape(delta_cell)}</td>"
                f"<td>{escape(dur_cell)}</td>"
                f'<td class="mono">{escape(commit_cell)}</td>'
                f"<td>{escape(desc_cell)}</td>"
                f"</tr>"
            )
        if exp_rows:
            table_html = (
                '<div class="panel table-wrap"><table><thead><tr>'
                "<th>#</th><th>Status</th><th>Metric</th><th>Delta</th><th>Duration</th><th>Commit</th><th>Description</th>"
                f"</tr></thead><tbody>{''.join(exp_rows)}</tbody></table></div>"
            )
        else:
            table_html = '<div class="panel"><p class="empty">No experiments recorded yet.</p></div>'

        body = (
            '<a class="back" href="/autoresearch">← All autoresearch jobs</a>'
            f"<h1>Autoresearch job</h1>{header_line}{cards}"
            f"<h2>Summary</h2>{details_panel}"
            f"<h2>Metric trend</h2>{sparkline}"
            f"<h2>Experiments</h2>{table_html}"
        )
        refresh = 5 if status in _ACTIVE_STATUSES else 15
        return _page_shell(f"Autoresearch {jid[:8]}", body, refresh_seconds=refresh, active_nav="autoresearch", show_nav=True)

    def _render_error_page(self, status: int, message: str) -> str:
        back_href = "/autoresearch" if self.autoresearch_enabled else "/"
        back_label = "← Back to Autoresearch" if self.autoresearch_enabled else "← Back to Activity"
        body = (
            f'<a class="back" href="{back_href}">{back_label}</a>'
            f"<h1>Request error ({status})</h1>"
            f'<div class="panel panel-pad"><p>{escape(message)}</p></div>'
        )
        return _page_shell(f"Error {status}", body, refresh_seconds=0, active_nav="autoresearch", show_nav=self.autoresearch_enabled)

    def _parse_html_form_post(self, headers, rfile) -> dict[str, list[str]]:
        self._check_html_same_origin(headers)
        ctype = _media_type(headers)
        if ctype and ctype != "application/x-www-form-urlencoded":
            raise _HttpError(415, "Unsupported Content-Type")
        raw_body = _read_request_body(headers, rfile)
        try:
            form = parse_qs(raw_body.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError as exc:
            raise _HttpError(400, "Invalid UTF-8 form body") from exc
        csrf_vals = form.get("_csrf") or []
        self._verify_csrf(headers, csrf_vals[0] if len(csrf_vals) == 1 else None)
        return form

    def _parse_json_post(self, headers, rfile, *, allow_empty: bool = False) -> dict:
        self._check_json_origin(headers)
        if _media_type(headers) != "application/json":
            raise _HttpError(415, "Content-Type must be application/json")
        raw_body = _read_request_body(headers, rfile)
        if allow_empty and not raw_body.strip():
            return {}
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise _HttpError(400, "Invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise _HttpError(400, "JSON payload must be an object")
        return payload

    def handle_get(self, route: str, headers) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        if route == "/logo.png":
            return 200, "image/png", Path(__file__).with_name("logo.png").read_bytes(), []

        if route == "/" or _RUN_ROUTE.fullmatch(route):
            page = render(self.logs_dir, route, autoresearch_nav=self.autoresearch_enabled)
            if page is None:
                raise _HttpError(404, "Not found")
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), []

        if not self.autoresearch_enabled:
            raise _HttpError(404, "Not found")

        if route == "/autoresearch":
            csrf_token, cookie_hdr = self._resolve_page_csrf(headers)
            page = self._render_autoresearch_list(csrf_token)
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), [("Set-Cookie", cookie_hdr)]

        if m := _AUTORESEARCH_JOB_ROUTE.fullmatch(route):
            csrf_token, cookie_hdr = self._resolve_page_csrf(headers)
            job = self._load_job(m[1])
            page = self._render_autoresearch_detail(job, csrf_token)
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), [("Set-Cookie", cookie_hdr)]

        if route == "/api/autoresearch/jobs":
            payload = {
                "jobs": self._list_jobs(),
                "meta": self._meta_public(self._load_meta(strict=False)),
            }
            return 200, "application/json; charset=utf-8", json.dumps(payload, allow_nan=False).encode("utf-8"), []

        if m := _API_JOB_ROUTE.fullmatch(route):
            job = self._load_job(m[1])
            return 200, "application/json; charset=utf-8", json.dumps(job, allow_nan=False).encode("utf-8"), []

        raise _HttpError(404, "Not found")

    def handle_post(self, route: str, headers, rfile) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        if not self.autoresearch_enabled or not self.write_enabled:
            raise _HttpError(404, "Not found")

        if route == "/autoresearch/new":
            form = self._parse_html_form_post(headers, rfile)
            meta = self._load_meta(strict=True)
            try:
                payload = {
                    "repo": (form.get("repo") or [""])[0],
                    "goal": (form.get("goal") or [""])[0],
                    "public_title": (form.get("public_title") or [None])[0],
                    "base_branch": (form.get("base_branch") or [None])[0],
                    "max_iterations": _parse_int_field((form.get("max_iterations") or [None])[0], "max_iterations"),
                    "max_minutes": _parse_int_field((form.get("max_minutes") or [None])[0], "max_minutes"),
                    "open_pr": _parse_bool_field(form.get("open_pr") or [], "open_pr"),
                    "measure_cmd": (form.get("measure_cmd") or [None])[0],
                    "checks_cmd": (form.get("checks_cmd") or [None])[0],
                    "metric_name": (form.get("metric_name") or [None])[0],
                    "metric_unit": (form.get("metric_unit") or [None])[0],
                    "metric_direction": (form.get("metric_direction") or [None])[0],
                }
                record = enqueue_job(self.inbox_dir, payload, meta)
            except ValueError as exc:
                raise _HttpError(400, str(exc)) from exc
            return 303, "text/html; charset=utf-8", b"", [("Location", f"/autoresearch/{record['job_id']}")]

        if m := _AUTORESEARCH_CANCEL_ROUTE.fullmatch(route):
            job_id = m[1]
            self._parse_html_form_post(headers, rfile)
            self._load_job(job_id)
            try:
                request_cancel(self.inbox_dir, job_id)
            except ValueError as exc:
                raise _HttpError(404, str(exc)) from exc
            return 303, "text/html; charset=utf-8", b"", [("Location", f"/autoresearch/{job_id}")]

        if route == "/api/autoresearch/jobs":
            payload = self._parse_json_post(headers, rfile)
            meta = self._load_meta(strict=True)
            try:
                record = enqueue_job(self.inbox_dir, payload, meta)
            except ValueError as exc:
                raise _HttpError(400, str(exc)) from exc
            body = json.dumps({"job_id": record["job_id"], "status": "queued"}, allow_nan=False).encode("utf-8")
            return 201, "application/json; charset=utf-8", body, []

        if m := _API_CANCEL_ROUTE.fullmatch(route):
            job_id = m[1]
            self._parse_json_post(headers, rfile, allow_empty=True)
            self._load_job(job_id)
            try:
                request_cancel(self.inbox_dir, job_id)
            except ValueError as exc:
                raise _HttpError(404, str(exc)) from exc
            body = json.dumps({"job_id": job_id, "cancel_requested": True}, allow_nan=False).encode("utf-8")
            return 202, "application/json; charset=utf-8", body, []

        raise _HttpError(404, "Not found")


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
            if status in {400, 403, 404, 411, 413, 415} and route.startswith("/autoresearch"):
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
    args = parser.parse_args()

    app = DashboardApp(args.logs, state=args.state, meta=args.meta, inbox=args.inbox)
    with ThreadingHTTPServer((args.bind, args.port), make_handler(app)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
