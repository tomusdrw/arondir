"""Autoresearch HTML/SVG rendering, state sanitization, CSRF/Origin checks, and routes."""

import hmac
import json
import math
import re
import secrets
from collections.abc import Iterable
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from .autoresearch_store import (
    JOB_ID_RE,
    enqueue_job,
    format_delta_pct,
    format_metric_number,
    is_cancelled,
    list_inbox_jobs,
    list_state_ids,
    list_states,
    read_meta,
    read_state,
    request_cancel,
    sanitize_diagnostic_text,
)
from .dashboard_runs import experiment_state
from .dashboard_session import session_panel
from .github import REPO, SHA
from .session_log import read_session
from .ui import (
    PALETTE, escape, format_duration_ms, format_time, humanize_label, icon, page_heading, refresh_link,
    section_heading, status_pill,
)

_AUTORESEARCH_JOB_ROUTE = re.compile(rf"/autoresearch/({JOB_ID_RE.pattern})")
_AUTORESEARCH_CANCEL_ROUTE = re.compile(rf"/autoresearch/({JOB_ID_RE.pattern})/cancel")
_AUTORESEARCH_RETRY_ROUTE = re.compile(rf"/autoresearch/({JOB_ID_RE.pattern})/retry")
_API_JOB_ROUTE = re.compile(rf"/api/autoresearch/jobs/({JOB_ID_RE.pattern})")
_API_CANCEL_ROUTE = re.compile(rf"/api/autoresearch/jobs/({JOB_ID_RE.pattern})/cancel")
_API_RETRY_ROUTE = re.compile(rf"/api/autoresearch/jobs/({JOB_ID_RE.pattern})/retry")

MAX_BODY_BYTES = 65536
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ACTIVE_STATUSES = frozenset({"queued", "researching", "verifying"})
_TERMINAL_RETRY_STATUSES = frozenset({"completed", "failed", "cancelled", "blocked", "merged"})
_CLOSED_META_DEFAULT = {
    "allowed_repos": [],
    "enabled": False,
    "default_max_iterations": 25,
    "max_iterations_limit": 100,
    "default_max_minutes": 60,
    "max_minutes_limit": 480,
    "default_open_pr": True,
}


class _HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _finite_or_none(value) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _positive_int_or_default(value: object, default: int) -> int:
    return value if type(value) is int and value >= 1 else default


def normalize_allowed_hosts(hosts: Iterable[str] | None) -> frozenset[str] | None:
    if hosts is None:
        return None
    normalized: set[str] = set()
    for raw in hosts:
        if not isinstance(raw, str):
            raise ValueError("allowed host must be a string")
        entry = raw.strip()
        if not entry:
            raise ValueError("allowed host must not be empty")
        probe = f"[{entry}]" if ":" in entry and not (entry.startswith("[") and entry.endswith("]")) else entry
        parts = _parse_netloc_host_port(probe)
        if parts is None or parts[1] is not None:
            raise ValueError(f"invalid allowed host: {raw}")
        normalized.add(parts[0])
    return frozenset(normalized)


_format_metric_number = format_metric_number
_format_delta_pct = format_delta_pct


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


def run_summary(state_dir, run):
    state = experiment_state(state_dir, run)
    if not state:
        return None
    title = str(state.get("public_title") or state.get("goal_summary") or "")[:240]
    done, limit = state.get("iterations_completed"), state.get("max_iterations")
    progress = ""
    if type(done) is int and type(limit) is int and 0 <= done <= limit:
        progress = f"{done} of {limit} iterations"
    return title, progress


def _active_metric(job):
    metric = job.get("metric") or {}
    if not job.get("experiments") or metric.get("best") is None:
        return ""
    unit = metric.get("unit") or ""
    best = f'{_format_metric_number(metric["best"])}{unit}'
    delta = _format_delta_pct(metric.get("delta_pct"))
    baseline = metric.get("baseline")
    start = f"Baseline {_format_metric_number(baseline)}{unit}" if baseline is not None else ""
    return (
        '<div class="experiment-metric">'
        f'<div><span>Best {escape(metric.get("name") or "result")}</span>'
        f'<strong>{escape(best)}</strong> {escape(delta or "")}<span>{escape(start)}</span></div>'
        f'{_build_sparkline_svg(job["experiments"], metric)}</div>'
    )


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


def _exp_pill_class(status: str) -> str:
    lower = status.lower()
    if lower == "keep":
        return ""
    if lower == "discard":
        return "muted"
    if lower in ("crash", "checks_failed"):
        return "attention"
    if lower == "baseline":
        return "open"
    return _pill_class(lower)


def _setup_failures(count):
    return f"{count} setup failure" + ("" if count == 1 else "s")


def _kept_changes(job):
    # Pi includes the first successful measurement in its raw keep count.
    has_baseline = (job.get("metric") or {}).get("best") is not None
    return max(0, int(job.get("kept_count") or 0) - int(has_baseline))


def _benchmark_setup(job, rows, baseline):
    """Keep the original attempt numbers so the details line up with Pi's log."""
    count = job.get("setup_count", 0)
    if not count and not job.get("benchmark_reused"):
        return ""
    notes = []
    if job.get("benchmark_reused"):
        notes.append("Reused measurement scripts")
    if count:
        notes.append(_setup_failures(count))
    if baseline:
        notes.append(f'Baseline on attempt {baseline["index"]}')
    elif job.get("status") == "researching":
        notes.append("Waiting for a baseline")
    elif count:
        notes.append("No baseline recorded")
    summary = (
        f'<span class="ui-mark ui-mark-{"warn" if count and not baseline else "info"}">{icon("flask")}</span>'
        f'<span class="ui-info"><span class="ui-title">Benchmark setup</span>'
        f'<span class="ui-meta">{escape(" · ".join(notes))}</span></span>'
    )
    if not rows:
        return f'<section class="ui-card"><div class="ui-row ui-list-row">{summary}</div></section>'
    attempts = []
    for row in rows:
        reason = "Checks failed" if row["status"] == "checks_failed" else "Measurement failed"
        detail = row["diagnostic"]
        attempts.append(
            '<div class="setup-attempt">'
            f'<span class="mono">#{escape(row["index"])}</span>'
            f'<div>{escape(row["description"] or reason)}'
            + (f'<pre class="diag">{escape(detail)}</pre>' if detail else "")
            + f'</div><span>{escape(format_duration_ms(row["duration_ms"]))}</span></div>'
        )
    opened = "" if baseline else " open"
    return (
        f'<section><details class="ui-card benchmark-setup"{opened}>'
        f'<summary class="ui-row ui-list-row">{summary}{icon("chevron-right", cls="ui-icon ui-row-chevron")}</summary>'
        + "".join(attempts) + "</details></section>"
    )


def _pr_label(pr_url: str) -> str:
    match = re.search(r"/pull/([0-9]+)(?:[/?#]|$)", pr_url)
    return f"Open PR #{match.group(1)}" if match else "Open PR"


def _build_sparkline_svg(experiments: list, metric: dict) -> str:
    points = []
    for pos, exp in enumerate(experiments or []):
        if not isinstance(exp, dict) or exp.get("phase") == "setup" or exp.get("status") == "crash":
            continue
        val = exp.get("metric")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            continue
        idx = exp.get("index")
        label_idx = idx if isinstance(idx, int) and not isinstance(idx, bool) else pos + 1
        status = str(exp.get("status") or "discard")
        points.append((label_idx, status, float(val)))

    if not points:
        return '<p class="ui-empty">No numeric metric samples yet.</p>'

    width = 640
    height = 116
    pad_l, pad_r, pad_t, pad_b = 8.0, 8.0, 5.0, 5.0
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
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" '
        f'aria-label="Experiment metric sparkline">'
    ]

    baseline = (metric or {}).get("baseline")
    if isinstance(baseline, (int, float)) and not isinstance(baseline, bool) and math.isfinite(baseline):
        base_f = float(baseline)
        if min_v <= base_f <= max_v:
            by = map_y(base_f)
            svg_parts.append(
                f'<line x1="{pad_l:.2f}" y1="{by:.2f}" x2="{width - pad_r:.2f}" y2="{by:.2f}" '
                f'stroke="{PALETTE["rule"]}" stroke-width="1" stroke-dasharray="4 4"/>'
            )

    if len(coords) >= 2:
        pts_attr = " ".join(f"{x:.2f},{y:.2f}" for x, y, _, _, _ in coords)
        svg_parts.append(
            f'<polyline fill="none" stroke="{PALETTE["pine"]}" stroke-width="2.5" '
            f'stroke-linejoin="round" stroke-linecap="round" points="{pts_attr}"/>'
        )

    dot_colors = {"keep": PALETTE["ok_fg"], "discard": PALETTE["focus"]}
    for x, y, idx, status, val in coords:
        fill = dot_colors.get(status, PALETTE["pine"])
        tip = escape(f"#{idx} ({status}): {_format_metric_number(val)}{unit}")
        svg_parts.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4.2" fill="{fill}"><title>{tip}</title></circle>')

    max_label = escape(f"max {_format_metric_number(max_v)}{unit}")
    min_label = escape(f"min {_format_metric_number(min_v)}{unit}")
    svg_parts.append("</svg>")
    return (
        f'<div class="sparkline-plot"><span>{max_label}</span>'
        + "".join(svg_parts) + f"<span>{min_label}</span></div>"
    )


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


def request_body_length(headers, *, limit=MAX_BODY_BYTES) -> int:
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
        raise _HttpError(413, f"Request body exceeds {limit} byte limit")
    length = int(raw_len)
    if length > limit:
        raise _HttpError(413, f"Request body exceeds {limit} byte limit")
    return length


def _read_request_body(headers, rfile) -> bytes:
    length = request_body_length(headers)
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


class AutoresearchDashboardMixin:
    """Autoresearch HTML/JSON handlers, CSRF/Origin checks, and state sanitization."""

    @property
    def autoresearch_enabled(self) -> bool:
        return self.state_dir is not None or self.meta_dir is not None or self.write_enabled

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

    def _validated_host(self, headers) -> str:
        host = _single_host_header(headers)
        host_parts = _parse_netloc_host_port(host) if host is not None else None
        if host is None or host_parts is None:
            raise _HttpError(403, "Invalid Host header")
        allowed = getattr(self, "allowed_hosts", None)
        if allowed is not None and host_parts[0] not in allowed:
            raise _HttpError(403, "Host header is not allowlisted")
        return host

    def _check_html_same_origin(self, headers) -> None:
        host = self._validated_host(headers)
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
        host = self._validated_host(headers)
        origins = headers.get_all("Origin") or []
        if not origins:
            return
        if len(origins) > 1:
            raise _HttpError(403, "Ambiguous Origin header")
        if not _url_matches_host(origins[0], host, require_origin_shape=True):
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
            "default_max_iterations": _positive_int_or_default(meta.get("default_max_iterations"), 25),
            "max_iterations_limit": _positive_int_or_default(meta.get("max_iterations_limit"), 100),
            "default_max_minutes": _positive_int_or_default(meta.get("default_max_minutes"), 60),
            "max_minutes_limit": _positive_int_or_default(meta.get("max_minutes_limit"), 480),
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
        status = str(snap.get("status") or "unknown")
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
        raw_prompt_summary = snap.get("prompt_summary")
        prompt_summary = (
            sanitize_diagnostic_text(raw_prompt_summary, max_chars=1500, keep_tail=False)
            if isinstance(raw_prompt_summary, str)
            else ""
        )
        raw_diag_tail = snap.get("diagnostic_tail")
        diagnostic_tail = (
            sanitize_diagnostic_text(raw_diag_tail, max_chars=2000, keep_tail=True)
            if isinstance(raw_diag_tail, str)
            else ""
        )
        retryable = bool(
            isinstance(snap.get("retry_spec"), dict) and status.lower() in _TERMINAL_RETRY_STATUSES
        )
        data = {
            "job_id": job_id,
            "repo": snap.get("repo"),
            "base_branch": snap.get("base_branch"),
            "goal_summary": snap.get("goal_summary"),
            "status": status,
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
            "setup_count": int(snap.get("setup_count") or 0),
            "benchmark_reused": bool(snap.get("benchmark_reused")),
            "discarded_count": int(snap.get("discarded_count") or 0),
            "crashed_count": int(snap.get("crashed_count") or 0),
            "branch": snap.get("branch"),
            "head": snap.get("head"),
            "pr_url": snap.get("pr_url"),
            "verification_summary": snap.get("verification_summary"),
            "run_id": snap.get("run_id"),
            "cancel_requested": self._safe_is_cancelled(job_id) if JOB_ID_RE.fullmatch(job_id) else False,
            "retryable": retryable,
            "prompt_summary": prompt_summary,
            "diagnostic_tail": diagnostic_tail,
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
                raw_exp_diag = exp.get("diagnostic")
                exp_diag = (
                    sanitize_diagnostic_text(raw_exp_diag, max_chars=500, keep_tail=True)
                    if isinstance(raw_exp_diag, str)
                    else ""
                )
                exps.append(
                    {
                        "index": exp.get("index"),
                        "phase": exp.get("phase", "experiment"),
                        "status": exp.get("status"),
                        "metric": _finite_or_none(exp.get("metric")),
                        "commit": exp.get("commit"),
                        "description": exp.get("description"),
                        "duration_ms": _finite_or_none(exp.get("duration_ms")),
                        "timestamp": ts,
                        "diagnostic": exp_diag,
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
            "retryable": False,
            "prompt_summary": "",
            "diagnostic_tail": "",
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

    def _list_jobs(self, *, active_experiments=False) -> list[dict]:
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

        all_state_ids: set[str] | None = None
        for item in inbox_items:
            jid = item.get("job_id")
            if not isinstance(jid, str) or jid in seen_ids:
                continue
            if self.state_dir is not None and not self.state_dir.is_symlink():
                if all_state_ids is None:
                    try:
                        all_state_ids = list_state_ids(self.state_dir)
                    except (ValueError, OSError):
                        all_state_ids = set()
                if jid in all_state_ids:
                    continue
            jobs.append(self._sanitize_queued_job(item))

        for snap in states:
            include = active_experiments and str(snap.get("status")) in _ACTIVE_STATUSES
            jobs.append(self._sanitize_state_snapshot(snap, include_experiments=include))
        return jobs

    def _render_autoresearch_list(self, csrf_token: str, *, logout_csrf: str = "", fragment: bool = False) -> str:
        jobs = self._list_jobs(active_experiments=True)

        active_count = sum(1 for j in jobs if j.get("status") in _ACTIVE_STATUSES)
        refresh = 5 if active_count > 0 else 15
        active, past = [], []
        chevron = icon("chevron-right", cls="ui-icon ui-row-chevron")
        for job in jobs:
            jid = str(job.get("job_id") or "")
            status = str(job.get("status") or "unknown")
            variant = _pill_class(status)
            cancel_tag = f' {status_pill("Cancelling", "muted")}' if job.get("cancel_requested") else ""
            pill = f'{status_pill(humanize_label(status), variant)}{cancel_tag}'
            mark_variant = {
                "attention": "ui-mark ui-mark-danger",
                "open": "ui-mark ui-mark-info",
                "muted": "ui-mark ui-mark-muted",
            }.get(variant, "ui-mark")

            iters = job.get("iterations_completed", 0)
            max_iters = job.get("max_iterations")
            iter_text = f"{iters}/{max_iters} iter" if (status != "queued" and max_iters is not None) else (
                f"max {max_iters} iter" if max_iters is not None else f"{iters} iter"
            )
            kept = _kept_changes(job)
            kept_text = "1 change kept" if kept == 1 else f"{kept} changes kept"
            if status == "queued":
                kept_text = ""
            setup_text = _setup_failures(job["setup_count"]) if job.get("setup_count") else ""
            chart = _active_metric(job)
            metric_text = "" if chart else _format_metric_summary(job.get("metric") or {})
            elapsed_text = _format_elapsed(job.get("started_at"), job.get("finished_at"), job.get("created_at"))
            meta_spans = "".join(
                f"<span>{escape(p)}</span>"
                for p in (job.get("repo"), iter_text, metric_text, kept_text, setup_text, elapsed_text)
                if p and p != "-"
            )
            goal_line = escape(job.get("goal_summary") or job.get("public_title") or jid[:12])
            pr_link = ""
            safe_pr = _safe_http_url(job.get("pr_url"))
            if safe_pr:
                pr_link = (
                    f'<a class="ui-row-action" href="{escape(safe_pr)}" rel="noopener noreferrer">'
                    f'View PR&nbsp;{icon("external")}</a>'
                )
            rows = active if status in _ACTIVE_STATUSES else past
            rows.append(
                f'<div class="ui-row ui-list-row ui-row-nav ui-row-link" id="job-{escape(jid)}">'
                f'<span class="{mark_variant}">{icon("flask")}</span>'
                f'<span class="ui-info"><a class="ui-title" href="/autoresearch/{escape(jid)}">{goal_line}</a>'
                f'<span class="ui-meta">{meta_spans}</span></span>'
                f'<span class="ui-side"><span>{pill}</span>'
                f'<span class="ui-side-links"><time class="mono">{escape(jid[:8])}</time>{pr_link}</span></span>'
                f"{chevron}{chart}</div>"
            )

        heading_meta = (
            f'{icon("delayed")}<span>Refreshes every {refresh}s</span>'
            f'<span class="run-refresh">{refresh_link("/autoresearch")}</span>'
        )
        body = self.task_navigation().heading("/autoresearch", meta_html=heading_meta)
        for key, title, rows in (("active", "Active experiments", active), ("past", "Past experiments", past)):
            if rows:
                body += (
                    f'<section id="{key}">{section_heading(title, count=len(rows))}'
                    f'<div class="ui-card">{"".join(rows)}</div></section>'
                )
        if not jobs:
            body += '<div class="ui-card ui-empty">No autoresearch jobs yet.</div>'
        return self._page_shell(
            "Autoresearch",
            body,
            refresh_seconds=refresh,
            fragment=fragment,
            logout_csrf=logout_csrf,
        )

    def _render_autoresearch_new(
        self, csrf_token: str, *, logout_csrf: str = "", fields: dict[str, str] | None = None, error: str = "",
    ) -> str:
        meta = self._meta_public(self._load_meta(strict=False))
        values = fields or {}
        allowed_repos = meta["allowed_repos"]
        has_wildcard = any("*" in repo for repo in allowed_repos)
        repo_val = values.get("repo", "")
        if allowed_repos and not has_wildcard:
            options = "".join(
                f'<option value="{escape(r)}"{" selected" if r == repo_val else ""}>{escape(r)}</option>'
                for r in allowed_repos
            )
            repo_input = f'<select id="f-repo" name="repo" required>{options}</select>'
            repo_help = ""
        else:
            datalist = "".join(f'<option value="{escape(r)}">' for r in allowed_repos)
            repo_input = (
                f'<input id="f-repo" name="repo" type="text" list="allowed-repos" required placeholder="owner/repo"'
                f' value="{escape(repo_val)}">'
                f'<datalist id="allowed-repos">{datalist}</datalist>'
            )
            allowed_hint = ", ".join(allowed_repos) if allowed_repos else "none configured"
            repo_help = f'<p class="help">Allowed: {escape(allowed_hint)}</p>'

        disabled_notice = ""
        if not meta["enabled"]:
            disabled_notice = (
                '<div class="banner notice">Autoresearch submissions are currently disabled in operator metadata.</div>'
            )
        error_banner = f'<div class="banner error" role="alert">{escape(error)}</div>' if error else ""
        default_open_pr = "true" if meta["default_open_pr"] else "false"
        selected_open_pr = values.get("open_pr", "").strip().lower() or default_open_pr
        if selected_open_pr not in {"true", "false"}:
            selected_open_pr = default_open_pr
        open_pr_yes = " selected" if selected_open_pr == "true" else ""
        open_pr_no = " selected" if selected_open_pr == "false" else ""
        selected_dir = values.get("metric_direction", "").strip().lower()
        dir_auto = " selected" if selected_dir not in {"lower", "higher"} else ""
        dir_lower = " selected" if selected_dir == "lower" else ""
        dir_higher = " selected" if selected_dir == "higher" else ""
        advanced_open = (
            any(values.get(k, "").strip() for k in (
                "base_branch", "public_title", "metric_direction", "metric_name",
                "metric_unit", "measure_cmd", "checks_cmd",
            ))
            or selected_open_pr != default_open_pr
        )
        advanced_attr = " open" if advanced_open else ""
        iters_val = values.get("max_iterations", "") if "max_iterations" in values else str(meta["default_max_iterations"])
        mins_val = values.get("max_minutes", "") if "max_minutes" in values else str(meta["default_max_minutes"])
        chevron = icon("down", cls="ui-icon ui-chevron")

        heading = page_heading(
            "New autoresearch job",
            back=("/autoresearch", "All autoresearch jobs"),
            meta_html="<span>Define a measurable optimization goal and budget</span>",
        )
        body = (
            f"{heading}{error_banner}{disabled_notice}"
            f'<div class="ui-card ui-card-pad">'
            f'<form method="post" action="/autoresearch/new">'
            f'<input type="hidden" name="_csrf" value="{escape(csrf_token)}">'
            f'<div class="form-grid">'
            f'<div class="field field-full"><label for="f-repo">Repository</label>{repo_input}{repo_help}</div>'
            f'<div class="field field-full"><label for="f-goal">Goal</label>'
            f'<textarea id="f-goal" name="goal" required placeholder="Describe what to optimize and constraints...">'
            f'{escape(values.get("goal", ""))}</textarea></div>'
            f'<div class="field"><label for="f-iters">Max iterations</label>'
            f'<input id="f-iters" name="max_iterations" type="number" min="1" max="{meta["max_iterations_limit"]}" '
            f'value="{escape(iters_val)}"></div>'
            f'<div class="field"><label for="f-mins">Max minutes</label>'
            f'<input id="f-mins" name="max_minutes" type="number" min="1" max="{meta["max_minutes_limit"]}" '
            f'value="{escape(mins_val)}"></div>'
            f'</div>'
            f'<details class="ui-advanced"{advanced_attr}><summary>Advanced options (branch, PR, metric &amp; commands){chevron}</summary>'
            f'<div class="ui-advanced-body"><div class="form-grid">'
            f'<div class="field"><label for="f-branch">Base branch (optional)</label>'
            f'<input id="f-branch" name="base_branch" type="text" placeholder="default branch" '
            f'value="{escape(values.get("base_branch", ""))}"></div>'
            f'<div class="field"><label for="f-openpr">Open PR on improvement</label>'
            f'<select id="f-openpr" name="open_pr">'
            f'<option value="true"{open_pr_yes}>Yes (open PR)</option>'
            f'<option value="false"{open_pr_no}>No (local only)</option></select></div>'
            f'<div class="field field-full"><label for="f-title">Public PR title (optional)</label>'
            f'<input id="f-title" name="public_title" type="text" placeholder="Autoresearch optimization summary" '
            f'value="{escape(values.get("public_title", ""))}"></div>'
            f'<div class="field"><label for="f-dir">Metric direction</label>'
            f'<select id="f-dir" name="metric_direction"><option value=""{dir_auto}>Auto</option>'
            f'<option value="lower"{dir_lower}>Lower is better</option>'
            f'<option value="higher"{dir_higher}>Higher is better</option></select></div>'
            f'<div class="field"><label for="f-mname">Metric name (optional)</label>'
            f'<input id="f-mname" name="metric_name" type="text" placeholder="e.g. latency" '
            f'value="{escape(values.get("metric_name", ""))}"></div>'
            f'<div class="field"><label for="f-munit">Metric unit (optional)</label>'
            f'<input id="f-munit" name="metric_unit" type="text" placeholder="e.g. ms" '
            f'value="{escape(values.get("metric_unit", ""))}"></div>'
            f'<div class="field"><label for="f-measure">Measure command (optional)</label>'
            f'<input id="f-measure" name="measure_cmd" type="text" '
            f'value="{escape(values.get("measure_cmd", ""))}"></div>'
            f'<div class="field field-full"><label for="f-checks">Checks command (optional)</label>'
            f'<input id="f-checks" name="checks_cmd" type="text" '
            f'value="{escape(values.get("checks_cmd", ""))}"></div>'
            f'</div></div></details>'
            f'<div class="actions"><button type="submit">Start Autoresearch Job</button>'
            f'<a class="btn ui-btn-secondary" href="/autoresearch">Cancel</a></div>'
            f"</form></div>"
        )
        return self._page_shell(
            "New Autoresearch Job",
            body,
            refresh_seconds=0,
            logout_csrf=logout_csrf,
        )

    def _render_autoresearch_detail(
        self, job: dict, csrf_token: str, *, logout_csrf: str = "", fragment: bool = False,
        error: str = "", allow_refresh: bool = True,
    ) -> str:
        jid = str(job.get("job_id") or "")
        status = str(job.get("status") or "unknown")
        metric = job.get("metric") if isinstance(job.get("metric"), dict) else {}
        unit = str(metric.get("unit") or "")

        iters = job.get("iterations_completed", 0)
        max_iters = job.get("max_iterations")
        iter_disp = f"{iters}/{max_iters}" if max_iters is not None else str(iters)

        delta_str = _format_delta_pct(metric.get("delta_pct"))
        baseline_v = metric.get("baseline")
        best_v = metric.get("best")
        if delta_str and baseline_v is not None and best_v is not None:
            metric_big = delta_str
            range_str = f"{_format_metric_number(baseline_v)}{unit} → {_format_metric_number(best_v)}{unit}"
            metric_sub = f"{range_str} · {metric['name']}" if metric.get("name") else range_str
        elif best_v is not None:
            metric_big = f"{_format_metric_number(best_v)}{unit}"
            metric_sub = f"Metric ({metric['name']})" if metric.get("name") else "Metric"
        else:
            metric_big = _format_metric_summary(metric) or "-"
            metric_sub = f"Metric ({metric['name']})" if metric.get("name") else "Metric"

        attempts = job.get("experiments") or []
        setup = [row for row in attempts if row.get("phase") == "setup"]
        experiments = [row for row in attempts if row.get("phase") != "setup"]
        baseline_row = next((row for row in experiments if row.get("phase") == "baseline"), None)
        setup_panel = _benchmark_setup(job, setup, baseline_row)
        kept = _kept_changes(job)
        discarded = int(job.get("discarded_count") or 0)
        crashed = int(job.get("crashed_count") or 0)

        cards = (
            '<div class="ui-stats research-stats">'
            f'<div class="ui-stat"><strong>{escape(iter_disp)}</strong><span>Total attempts</span></div>'
            f'<div class="ui-stat"><strong>{escape(metric_big)}</strong><span>{escape(metric_sub)}</span></div>'
            f'<div class="ui-stat"><strong>{kept}</strong>'
            f'<span>Kept changes · {discarded} discarded · {crashed} crashed</span></div>'
            "</div>"
        )

        safe_pr = _safe_http_url(job.get("pr_url"))
        top_actions: list[str] = []
        if safe_pr:
            top_actions.append(
                f'<a class="btn btn-sm" href="{escape(safe_pr)}" rel="noopener noreferrer">'
                f'{escape(_pr_label(safe_pr))}{icon("external")}</a>'
            )
        if self.write_enabled and status in _ACTIVE_STATUSES:
            top_actions.append(
                f'<form method="post" action="/autoresearch/{escape(jid)}/cancel">'
                f'<input type="hidden" name="_csrf" value="{escape(csrf_token)}">'
                f'<button class="btn-danger btn-sm" type="submit">Cancel job</button></form>'
            )
        if self.write_enabled and job.get("retryable"):
            retry_cls = "ui-btn-secondary btn-sm" if safe_pr else "btn-sm"
            top_actions.append(
                f'<form method="post" action="/autoresearch/{escape(jid)}/retry">'
                f'<input type="hidden" name="_csrf" value="{escape(csrf_token)}">'
                f'<button class="{retry_cls}" type="submit">Retry job</button></form>'
            )

        elapsed = _format_elapsed(job.get("started_at"), job.get("finished_at"), job.get("created_at"))
        cancel_badge = f' {status_pill("Cancellation requested", "muted")}' if job.get("cancel_requested") else ""
        meta_parts = []
        if job.get("repo"):
            meta_parts.append(f"<span>{escape(job['repo'])}</span>")
        meta_parts.append(f'<span class="mono" title="{escape(jid)}">{escape(jid[:8])}</span>')
        if elapsed != "-":
            meta_parts.append(f"<span>{escape(elapsed)}</span>")
        meta_parts.append(status_pill(humanize_label(status), _pill_class(status)))
        if cancel_badge:
            meta_parts.append(cancel_badge)

        heading_title = str(job.get("goal_summary") or job.get("public_title") or "Autoresearch job")
        heading = page_heading(
            heading_title,
            back=("/autoresearch", "All autoresearch jobs"),
            meta_html="".join(meta_parts),
            actions_html="".join(top_actions),
        )

        meta_items = []
        repo_val = job.get("repo")
        valid_repo = isinstance(repo_val, str) and bool(REPO.fullmatch(repo_val)) and repo_val.split("/")[1] not in (".", "..")
        for label, key in (
            ("Repository", "repo"),
            ("Base branch", "base_branch"),
            ("Branch", "branch"),
            ("Head", "head"),
            ("Verification", "verification_summary"),
        ):
            val = job.get(key)
            if val:
                cls = ' class="mono"' if key in {"branch", "head"} else ""
                if key == "repo" and valid_repo:
                    rendered = (
                        f'<a class="ui-source-link" href="https://github.com/{escape(val)}" rel="noopener noreferrer">'
                        f'{escape(val)} {icon("external")}</a>'
                    )
                elif key == "head" and valid_repo and isinstance(val, str) and SHA.fullmatch(val):
                    rendered = (
                        f'<a class="ui-source-link" href="https://github.com/{escape(repo_val)}/commit/{escape(val)}" '
                        f'rel="noopener noreferrer" title="{escape(val)}">{escape(val[:12])} {icon("external")}</a>'
                    )
                else:
                    rendered = escape(val)
                meta_items.append(f"<dt>{label}</dt><dd{cls}>{rendered}</dd>")
        if job.get("stop_reason"):
            meta_items.append(f"<dt>Stop reason</dt><dd>{escape(humanize_label(job['stop_reason']))}</dd>")
        metric_summary = _format_metric_summary(metric)
        if metric_summary:
            metric_label = f"Metric ({metric['name']})" if metric.get("name") else "Metric"
            meta_items.append(f"<dt>{escape(metric_label)}</dt><dd>{escape(metric_summary)}</dd>")
        for label, key in (("Started", "started_at"), ("Finished", "finished_at"), ("Created", "created_at")):
            val = job.get(key)
            if val:
                meta_items.append(f"<dt>{label}</dt><dd>{format_time(val)}</dd>")
        if elapsed != "-":
            meta_items.append(f"<dt>Elapsed</dt><dd>{escape(elapsed)}</dd>")
        if safe_pr:
            meta_items.append(
                f'<dt>Pull Request</dt><dd><a href="{escape(safe_pr)}" rel="noopener noreferrer">'
                f"{escape(safe_pr)}</a></dd>"
            )
        run_id = job.get("run_id")
        session = ""
        if isinstance(run_id, str) and JOB_ID_RE.fullmatch(run_id):
            entries = read_session(self.logs_dir, run_id, limit=2, research_id=jid)
            session = session_panel(entries, run_id, preview=True)
            meta_items.append(f'<dt>Run trace</dt><dd><a class="mono" href="/runs/{run_id}">{escape(run_id[:8])}</a></dd>')
        details_panel = f'<div class="ui-card ui-card-pad"><dl class="meta-grid">{"".join(meta_items)}</dl></div>'

        diag_blocks = []
        diag_tail = str(job.get("diagnostic_tail") or "")
        if diag_tail:
            open_attr = " open" if status in {"failed", "blocked"} else ""
            diag_blocks.append(
                f'<details class="diag-box"{open_attr}><summary>Diagnostic tail</summary>'
                f'<pre class="diag">{escape(diag_tail)}</pre></details>'
            )
        prompt_summary = str(job.get("prompt_summary") or "")
        if prompt_summary:
            diag_blocks.append(
                f'<details class="diag-box" id="research-playbook"><summary>Research playbook (.auto/prompt.md)</summary>'
                f'<pre class="diag">{escape(prompt_summary)}</pre></details>'
            )
        diag_section = (
            f'<section>{section_heading("Diagnostics")}{"".join(diag_blocks)}</section>'
            if diag_blocks
            else ""
        )

        sparkline = f'<div class="ui-card sparkline">{_build_sparkline_svg(experiments, metric)}</div>'

        baseline = metric.get("baseline")
        exp_rows = []
        for pos, exp in enumerate(experiments):
            if not isinstance(exp, dict):
                continue
            idx = exp.get("index") if exp.get("index") is not None else pos + 1
            exp_status = "baseline" if exp.get("phase") == "baseline" else str(exp.get("status") or "")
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
            dur_cell = format_duration_ms(exp.get("duration_ms"))
            commit_cell = str(exp.get("commit") or "-")
            desc_cell = str(exp.get("description") or "")
            exp_diag = str(exp.get("diagnostic") or "")
            diag_html = (
                f'<details class="exp-diag"><summary>Output</summary><pre>{escape(exp_diag)}</pre></details>'
                if exp_diag
                else ""
            )
            exp_rows.append(
                f'<tr data-key="{escape(idx)}">'
                f"<td>{escape(idx)}</td>"
                f"<td>{status_pill(humanize_label(exp_status) or exp_status, _exp_pill_class(exp_status))}</td>"
                f"<td>{escape(metric_cell)}</td>"
                f"<td>{escape(delta_cell)}</td>"
                f"<td>{escape(dur_cell)}</td>"
                f'<td class="mono">{escape(commit_cell)}</td>'
                f"<td>{escape(desc_cell)}{diag_html}</td>"
                f"</tr>"
            )
        if exp_rows:
            table_html = (
                '<div class="ui-card table-wrap research-results"><table><thead><tr>'
                "<th>#</th><th>Status</th><th>Metric</th><th>Delta</th><th>Duration</th><th>Commit</th><th>Description</th>"
                f"</tr></thead><tbody>{''.join(exp_rows)}</tbody></table></div>"
            )
        else:
            table_html = '<div class="ui-card"><p class="ui-empty">No experiments recorded yet.</p></div>'

        error_banner = f'<div class="banner error" role="alert">{escape(error)}</div>' if error else ""
        body = (
            f"{heading}{error_banner}{cards}{setup_panel}{session}"
            f'<section>{section_heading("Metric trend")}{sparkline}</section>'
            f'<section>{section_heading("Experiments", count=len(exp_rows))}{table_html}</section>'
            f"{diag_section}"
            f'<section>{section_heading("Summary")}{details_panel}</section>'
        )
        refresh = 5 if allow_refresh and status in _ACTIVE_STATUSES else 0
        return self._page_shell(
            f"Autoresearch {jid[:8]}",
            body,
            refresh_seconds=refresh,
            fragment=fragment,
            logout_csrf=logout_csrf,
        )

    def _render_error_page(self, status: int, message: str, *, logout_csrf: str = "") -> str:
        back_href = "/autoresearch" if self.autoresearch_enabled else "/"
        back_label = "Back to Autoresearch" if self.autoresearch_enabled else "Back to Tasks"
        body = (
            page_heading(f"Request error ({status})", back=(back_href, back_label))
            + f'<div class="banner error" role="alert">{escape(message)}</div>'
        )
        return self._page_shell(
            f"Error {status}",
            body,
            refresh_seconds=0,
            logout_csrf=logout_csrf,
        )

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

    def _handle_autoresearch_get(
        self,
        route: str,
        headers,
        *,
        logout_csrf: str = "",
        fragment: bool = False,
    ) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        if not self.autoresearch_enabled:
            raise _HttpError(404, "Not found")

        if route == "/autoresearch":
            csrf_token, cookie_hdr = self._resolve_page_csrf(headers)
            page = self._render_autoresearch_list(csrf_token, logout_csrf=logout_csrf, fragment=fragment)
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), [("Set-Cookie", cookie_hdr)]

        if route == "/autoresearch/new":
            if not self.write_enabled:
                raise _HttpError(404, "Not found")
            csrf_token, cookie_hdr = self._resolve_page_csrf(headers)
            page = self._render_autoresearch_new(csrf_token, logout_csrf=logout_csrf)
            return 200, "text/html; charset=utf-8", page.encode("utf-8"), [("Set-Cookie", cookie_hdr)]

        if m := _AUTORESEARCH_JOB_ROUTE.fullmatch(route):
            csrf_token, cookie_hdr = self._resolve_page_csrf(headers)
            job = self._load_job(m[1])
            page = self._render_autoresearch_detail(job, csrf_token, logout_csrf=logout_csrf, fragment=fragment)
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

    def _retry_job(self, job_id: str) -> dict:
        if not JOB_ID_RE.fullmatch(job_id):
            raise _HttpError(404, "Not found")
        self._check_job_symlinks(job_id)
        snap = None
        if self.state_dir is not None:
            try:
                snap = read_state(self.state_dir, job_id)
            except (ValueError, json.JSONDecodeError) as exc:
                raise _HttpError(404, "Not found") from exc
        if snap is None:
            if self.inbox_dir is not None:
                try:
                    queued_items = list_inbox_jobs(self.inbox_dir)
                except ValueError as exc:
                    raise _HttpError(404, "Not found") from exc
                if any(item.get("job_id") == job_id for item in queued_items):
                    raise _HttpError(409, "Cannot retry a queued or active job")
            raise _HttpError(404, "Autoresearch job not found")
        status = str(snap.get("status") or "").lower()
        if status in _ACTIVE_STATUSES or status == "pr_open":
            raise _HttpError(409, "Cannot retry an active job")
        retry_spec = snap.get("retry_spec")
        if status not in _TERMINAL_RETRY_STATUSES or not isinstance(retry_spec, dict):
            raise _HttpError(400, "Job is not retryable")
        meta = self._load_meta(strict=True)
        try:
            return enqueue_job(self.inbox_dir, retry_spec, meta)
        except ValueError as exc:
            raise _HttpError(400, str(exc)) from exc

    def _handle_autoresearch_post(
        self, route: str, headers, rfile, *, logout_csrf: str = "",
    ) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        if not self.autoresearch_enabled or not self.write_enabled:
            raise _HttpError(404, "Not found")

        if route == "/autoresearch/new":
            form = self._parse_html_form_post(headers, rfile)
            fields = {k: (v[0] if v else "") for k, v in form.items()}
            try:
                meta = self._load_meta(strict=True)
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
            except (_HttpError, ValueError) as exc:
                if isinstance(exc, _HttpError) and exc.status != 400:
                    raise
                message = exc.message if isinstance(exc, _HttpError) else str(exc)
                csrf_token, cookie_hdr = self._resolve_page_csrf(headers)
                page = self._render_autoresearch_new(
                    csrf_token, logout_csrf=logout_csrf, fields=fields, error=message,
                )
                return 400, "text/html; charset=utf-8", page.encode("utf-8"), [("Set-Cookie", cookie_hdr)]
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

        if m := _AUTORESEARCH_RETRY_ROUTE.fullmatch(route):
            job_id = m[1]
            self._parse_html_form_post(headers, rfile)
            try:
                record = self._retry_job(job_id)
            except _HttpError as exc:
                if exc.status not in {400, 409}:
                    raise
                job = self._load_job(job_id)
                csrf_token, cookie_hdr = self._resolve_page_csrf(headers)
                page = self._render_autoresearch_detail(
                    job, csrf_token, logout_csrf=logout_csrf, error=exc.message, allow_refresh=False,
                )
                return exc.status, "text/html; charset=utf-8", page.encode("utf-8"), [("Set-Cookie", cookie_hdr)]
            return 303, "text/html; charset=utf-8", b"", [("Location", f"/autoresearch/{record['job_id']}")]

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

        if m := _API_RETRY_ROUTE.fullmatch(route):
            job_id = m[1]
            self._parse_json_post(headers, rfile, allow_empty=True)
            record = self._retry_job(job_id)
            body = json.dumps(
                {"job_id": record["job_id"], "status": "queued", "retried_from": job_id},
                allow_nan=False,
            ).encode("utf-8")
            return 201, "application/json; charset=utf-8", body, []

        raise _HttpError(404, "Not found")
