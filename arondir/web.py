"""Unified credential-free ASGI web server for dashboard, OAuth 2.1 consent/sessions UI, and Streamable HTTP MCP."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shlex
import time
from collections.abc import Iterable
from contextlib import asynccontextmanager
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from arondir import dashboard, dashboard_reviews
from arondir.config import MCP_SCOPES
from arondir.dashboard import DashboardApp
from arondir.dashboard_autoresearch import LOOPBACK_HOSTS, MAX_BODY_BYTES, _HttpError
from arondir.inbox import InboxClient
from arondir.mcp_auth import ArondirOAuthProvider, ConsentError
from arondir.mcp_server import create_mcp_server
from arondir.review_hook import review_webhook

ADMIN_COOKIE_NAME = "arondir_admin_session"
CSRF_COOKIE_NAME = "arondir_csrf"
ADMIN_SESSION_TTL_SECONDS = 12 * 3600

FORM_CSP_HEADER = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'"
)

_SCOPE_DESCRIPTIONS: dict[str, str] = {
    "jobs:read": "Read capabilities, job statuses, events, artifacts, and sanitized job logs",
    "jobs:submit": "Submit implementation, PR review, and PR maintenance jobs",
    "jobs:steer": "Answer clarifications, steer active jobs, and cancel jobs",
    "jobs:merge": "Enable auto-merge on pull requests (HIGH PRIVILEGE)",
}

_EXTRA_STYLE = """
.card{background:#fffefa;border:1px solid #ccd4c9;border-radius:12px;padding:22px 24px;margin-bottom:20px}
.card h2{margin-top:0}
.connect ol{margin:0;padding-left:1.4em}
.connect li+li{margin-top:12px}
.connect li::marker{font-weight:600;color:#295c49}
.connect summary{cursor:pointer;color:#295c49;font-weight:600;font-size:14px;margin-top:8px}
.card code.diag{display:block;font-size:14px;user-select:all}
.field{margin:14px 0}
.field label.lbl{display:block;font-weight:600;margin-bottom:6px;font-size:14px}
input[type=text],input[type=password],textarea{width:100%;padding:9px 11px;border:1px solid #b9c5b6;border-radius:8px;font:inherit;background:#fff;color:#172e27}
.scope-list,.repo-list{display:flex;flex-direction:column;gap:8px;margin:8px 0}
label.scope-opt{display:flex;align-items:flex-start;gap:10px;padding:10px 12px;border:1px solid #dde2d8;border-radius:8px;background:#fafbf7}
.scope-opt.high-privilege{border-color:#c97a4b;background:#fff5ee}
.scope-opt.disabled{opacity:.6}
.scope-opt input{width:auto;margin-top:3px}
.scope-meta{display:flex;flex-direction:column;gap:2px}
.scope-name{font-family:monospace;font-weight:600}
.scope-desc{font-size:13px;color:#53685e}
.badge-high{display:inline-block;background:#fbe5d6;color:#863c20;padding:1px 7px;border-radius:12px;font-size:11px;font-weight:700;margin-left:6px;text-transform:uppercase}
.actions{display:flex;gap:10px;align-items:center;margin-top:18px;flex-wrap:wrap}
button,.btn{appearance:none;border:1px solid #295c49;background:#295c49;color:#fffefa;padding:9px 16px;border-radius:8px;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
button.secondary,.btn.secondary{background:#fffefa;color:#172e27;border-color:#b9c5b6}
button.danger{background:#9b3b24;border-color:#9b3b24;color:#fffefa;padding:6px 12px;font-size:13px}
.banner{padding:14px 16px;border-radius:10px;margin-bottom:18px;border:1px solid #ccd4c9}
.banner.token{background:#edf6ee;border-color:#496e61}
.banner.error{background:#fbe5d6;border-color:#c97a4b;color:#732e16}
.secret-box{font-family:monospace;background:#102e27;color:#fbf6df;padding:10px 12px;border-radius:8px;margin:8px 0;word-break:break-all;font-size:13px}
.meta-grid{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;font-size:14px;margin:10px 0 16px}
.meta-grid dt{font-weight:600;color:#53685e}.meta-grid dd{margin:0;word-break:break-all}
.sess-row{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;padding:16px 20px}
.sess-row+.sess-row{border-top:1px solid #dde2d8}
.sess-info{min-width:0;flex:1}
.sess-meta{font-size:12px;color:#53685e;margin-top:4px;display:flex;flex-wrap:wrap;gap:6px 14px}
.nav form{display:inline;margin:0 0 0 auto}
@media(max-width:700px){.nav form{position:absolute;top:14px;right:clamp(16px,4vw,36px)}}
.nav button.nav-logout{background:transparent;border:1px solid rgba(251,246,223,.4);color:#fbf6df;padding:3px 9px;font-size:12px;border-radius:6px;font-weight:600}
"""


def _parse_bool_env(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _safe_next_url(raw: str | None) -> str:
    if not isinstance(raw, str) or not raw:
        return "/"
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return "/"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return "/"
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return "/"
    if not parts.path.startswith("/") or parts.path in ("/login", "/logout"):
        return "/"
    return f"{parts.path}?{parts.query}" if parts.query else parts.path


def _parse_scopes(values: list[Any]) -> list[str]:
    result: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            continue
        for item in re.split(r"[\s,]+", raw.strip()):
            if item and item not in result:
                result.append(item)
    return result


def _parse_repos(selected_list: list[Any], custom_text: str) -> list[str] | None:
    items: list[str] = []
    for raw in selected_list:
        if not isinstance(raw, str):
            continue
        for piece in re.split(r"[\n,]+", raw):
            cleaned = piece.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    for piece in re.split(r"[\n,]+", custom_text):
        cleaned = piece.strip()
        if cleaned and cleaned not in items:
            items.append(cleaned)
    return items or None


def _html_page(
    *,
    title: str,
    body_html: str,
    mcp_enabled: bool,
    autoresearch_enabled: bool = False,
    reviews_enabled: bool = False,
    admin_enabled: bool = False,
    authenticated: bool = False,
    status_code: int = 200,
    form_page: bool = True,
) -> HTMLResponse:
    nav_parts: list[str] = ['<a href="/">Activity</a>']
    if reviews_enabled:
        active = ' class="active" aria-current="page"' if title == "Reviews" else ""
        nav_parts.append(f'<a href="/reviews"{active}>Reviews</a>')
    if autoresearch_enabled:
        nav_parts.append('<a href="/autoresearch">Autoresearch</a>')
    if mcp_enabled:
        nav_parts.append('<a href="/mcp/sessions">MCP Sessions</a>')
    if admin_enabled and authenticated:
        nav_parts.append('<form method="post" action="/logout"><button class="nav-logout" type="submit">Log out</button></form>')
    nav_html = f'<nav class="nav" aria-label="Primary">{"".join(nav_parts)}</nav>'
    page_style = dashboard_reviews.STYLE if title == "Reviews" else ""
    doc = (
        f'<!doctype html><html lang="en"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{dashboard.escape(title)} · Arondir</title>'
        f'<style>{dashboard.STYLE}{_EXTRA_STYLE}{page_style}</style>'
        f'<header><div class="wrap"><img src="/logo.png" alt=""><span class="brand">Arondir</span>'
        f'{nav_html}</div></header>'
        f'<main>{body_html}</main></html>'
    )
    return HTMLResponse(
        doc,
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": FORM_CSP_HEADER if form_page else dashboard.CSP_HEADER,
        },
    )


def _render_connection_guide(endpoint: str) -> str:
    command = shlex.join(["codex", "mcp", "add", "arondir", "--url", endpoint])
    return (
        '<section class="card connect">'
        '<h2>Connect an MCP client</h2>'
        '<ol><li>In your client, add a <strong>Streamable HTTP</strong> server named '
        '<code>arondir</code> with this URL.'
        f'<code class="diag">{dashboard.escape(endpoint)}</code>'
        '<details><summary>Use the Codex CLI</summary>'
        f'<code class="diag">{dashboard.escape(command)}</code>'
        '<p>If the browser doesn’t open, run <code>codex mcp login arondir</code>.</p></details></li>'
        '<li>Connect with <strong>OAuth</strong>. In the browser, keep <code>jobs:read</code> selected, '
        'choose any additional scopes and repositories, then select <strong>Approve access</strong>.</li>'
        '<li>Ask your client to run <code>arondir_capabilities</code> to check your permissions and worker status.</li>'
        '</ol></section>'
    )


def _render_scope_checkboxes(
    *,
    max_scopes: list[str],
    allow_auto_merge: bool,
    checked_scopes: set[str],
) -> str:
    items: list[str] = []
    for scope in MCP_SCOPES:
        is_merge = scope == "jobs:merge"
        permitted = scope in max_scopes and (not is_merge or allow_auto_merge)
        checked = permitted and not is_merge and scope in checked_scopes
        classes = ["scope-opt"]
        if is_merge:
            classes.append("high-privilege")
        if not permitted:
            classes.append("disabled")
        attrs = [f'type="checkbox"', f'name="scopes"', f'value="{dashboard.escape(scope)}"']
        if checked:
            attrs.append("checked")
        if not permitted:
            attrs.append("disabled")
        badge = '<span class="badge-high">High privilege</span>' if is_merge else ""
        policy_note = " — disabled by server policy" if not permitted else ""
        desc = _SCOPE_DESCRIPTIONS.get(scope, scope) + policy_note
        items.append(
            f'<label class="{" ".join(classes)}">'
            f'<input {" ".join(attrs)}>'
            f'<span class="scope-meta"><span class="scope-name">{dashboard.escape(scope)}{badge}</span>'
            f'<span class="scope-desc">{dashboard.escape(desc)}</span></span></label>'
        )
    return f'<div class="scope-list">{"".join(items)}</div>'


def _render_repo_controls(allowed_repos: list[str]) -> str:
    checkboxes: list[str] = []
    for repo in allowed_repos:
        checkboxes.append(
            f'<label class="scope-opt"><input type="checkbox" name="repos" value="{dashboard.escape(repo)}">'
            f'<span class="scope-name">{dashboard.escape(repo)}</span></label>'
        )
    list_html = f'<div class="repo-list">{"".join(checkboxes)}</div>' if checkboxes else ""
    return (
        f'{list_html}'
        '<div class="field"><label class="lbl" for="custom_repos">Additional repo filter (optional, comma-separated)</label>'
        '<input type="text" id="custom_repos" name="custom_repos" placeholder="owner/repo, owner/*">'
        '<small>Leave unchecked and empty to allow all server-permitted repositories.</small></div>'
    )


def create_app(
    *,
    logs_dir: Path,
    public_state_dir: Path | None = None,
    state_dir: Path | None = None,
    meta_dir: Path | None = None,
    inbox_dir: Path | None = None,
    mcp_auth_dir: Path | None = None,
    mcp_enabled: bool = False,
    public_url: str | None = None,
    admin_password: str | None = None,
    webhook_secret: str | None = None,
    allowed_hosts: Iterable[str] | None = None,
) -> Starlette:
    """Create the unified credential-free ASGI app for dashboard, autoresearch UI/API, OAuth consent/sessions, and MCP."""
    logs_path = Path(logs_dir)
    autoresearch_ui_enabled = state_dir is not None or meta_dir is not None
    reviews_ui_enabled = public_state_dir is not None and inbox_dir is not None
    admin_secret = admin_password if isinstance(admin_password, str) and admin_password != "" else None
    admin_key = (
        hmac.new(b"arondir-admin-session-v1", admin_secret.encode("utf-8"), hashlib.sha256).digest()
        if admin_secret is not None
        else None
    )
    csrf_key = secrets.token_bytes(32)
    logo_bytes = Path(dashboard.__file__).with_name("logo.png").read_bytes()

    inbox: InboxClient | None = None
    auth_provider: ArondirOAuthProvider | None = None
    mcp = None
    mcp_app: Starlette | None = None
    nav = [("Activity", "/")]
    if reviews_ui_enabled:
        nav.append(("Reviews", "/reviews"))
    if autoresearch_ui_enabled:
        nav.append(("Autoresearch", "/autoresearch"))
    if mcp_enabled:
        nav.append(("MCP Sessions", "/mcp/sessions"))
    nav_links = nav if len(nav) > 1 else None
    dashboard_app = DashboardApp(
        logs_path,
        state=state_dir,
        meta=meta_dir,
        inbox=inbox_dir,
        allowed_hosts=allowed_hosts,
        nav_links=nav_links,
    )

    if mcp_enabled:
        if public_state_dir is None or inbox_dir is None or mcp_auth_dir is None:
            raise ValueError("public_state_dir, inbox_dir, and mcp_auth_dir are required when mcp_enabled=True")
        if not isinstance(public_url, str) or not public_url.strip():
            raise ValueError("public_url is required when mcp_enabled=True")
        inbox = InboxClient(Path(inbox_dir), Path(public_state_dir), logs_path)
        auth_provider = ArondirOAuthProvider(Path(mcp_auth_dir))
        mcp = create_mcp_server(
            inbox=inbox,
            auth_provider=auth_provider,
            public_url=public_url.strip(),
        )
        mcp_app = mcp.streamable_http_app(
            streamable_http_path="/mcp",
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )

    # ---- Admin session helpers ----

    def _issue_admin_cookie() -> str:
        assert admin_key is not None
        payload = json.dumps(
            {"exp": int(time.time()) + ADMIN_SESSION_TTL_SECONDS, "sid": secrets.token_urlsafe(16)},
            separators=(",", ":"),
        ).encode("utf-8")
        encoded = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
        sig = hmac.new(admin_key, encoded.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{encoded}.{sig}"

    def _is_admin_authenticated(request: Request) -> bool:
        if admin_key is None:
            return True
        raw = request.cookies.get(ADMIN_COOKIE_NAME, "")
        if not raw or "." not in raw:
            return False
        encoded, sig = raw.split(".", 1)
        expected = hmac.new(admin_key, encoded.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        try:
            padded = encoded + ("=" * (-len(encoded) % 4))
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
        exp = data.get("exp")
        return isinstance(exp, (int, float)) and exp > time.time()

    def _require_admin(request: Request) -> RedirectResponse | None:
        if admin_key is None or _is_admin_authenticated(request):
            return None
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        next_param = quote(_safe_next_url(target), safe="")
        return RedirectResponse(
            f"/login?next={next_param}",
            status_code=303,
            headers={"Cache-Control": "no-store"},
        )

    # ---- CSRF helpers ----

    def _get_or_create_csrf_cookie(request: Request) -> tuple[str, bool]:
        existing = request.cookies.get(CSRF_COOKIE_NAME, "")
        if isinstance(existing, str) and len(existing) >= 16:
            return existing, False
        return secrets.token_urlsafe(24), True

    public_is_https = bool(public_url and urlsplit(public_url).scheme == "https")

    def _cookie_secure(request: Request) -> bool:
        return public_is_https or request.url.scheme == "https"

    def _set_csrf_cookie(response: Response, request: Request, cookie_val: str) -> None:
        response.set_cookie(
            CSRF_COOKIE_NAME,
            cookie_val,
            httponly=True,
            samesite="lax",
            path="/",
            secure=_cookie_secure(request),
        )

    def _csrf_sig(cookie_val: str, purpose: str) -> str:
        return hmac.new(csrf_key, f"{cookie_val}:{purpose}".encode("utf-8"), hashlib.sha256).hexdigest()

    def _make_consent_csrf(cookie_val: str, request_id: str, pending_csrf: str) -> str:
        sig = _csrf_sig(cookie_val, f"consent:{request_id}:{pending_csrf}")
        return f"{pending_csrf}.{sig}"

    def _verify_consent_csrf(cookie_val: str, request_id: str, submitted: str) -> str | None:
        if not cookie_val or not request_id or not submitted or "." not in submitted:
            return None
        pending_csrf, sig = submitted.rsplit(".", 1)
        if not pending_csrf or not sig:
            return None
        expected = _csrf_sig(cookie_val, f"consent:{request_id}:{pending_csrf}")
        if not hmac.compare_digest(sig, expected):
            return None
        return pending_csrf

    def _make_sessions_csrf(cookie_val: str) -> str:
        return _csrf_sig(cookie_val, "sessions")

    def _verify_sessions_csrf(cookie_val: str, submitted: str) -> bool:
        if not cookie_val or not submitted:
            return False
        expected = _make_sessions_csrf(cookie_val)
        return hmac.compare_digest(submitted, expected)

    # ---- Always-present endpoints ----

    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    async def logo(_request: Request) -> Response:
        return Response(logo_bytes, media_type="image/png")

    def _to_header_message(request: Request) -> Message:
        msg = Message()
        for raw_name, raw_value in request.headers.raw:
            msg.add_header(raw_name.decode("latin-1"), raw_value.decode("latin-1"))
        return msg

    async def _dashboard_post_body(request: Request, headers_msg: Message) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                raise _HttpError(413, f"Request body exceeds {MAX_BODY_BYTES} byte limit")
            chunks.append(chunk)
        raw_body = b"".join(chunks)
        if not headers_msg.get_all("Content-Length") and not headers_msg.get_all("Transfer-Encoding"):
            headers_msg.add_header("Content-Length", str(len(raw_body)))
        return raw_body

    async def reviews_endpoint(request: Request) -> Response:
        assert public_state_dir is not None and inbox_dir is not None
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        headers = _to_header_message(request)
        try:
            if request.method == "POST":
                raw = await _dashboard_post_body(request, headers)
                form = dashboard_app._parse_html_form_post(headers, io.BytesIO(raw))
                dashboard_reviews.enqueue(public_state_dir, inbox_dir, form)
                return RedirectResponse("/reviews?queued=1", status_code=303, headers={"Cache-Control": "no-store"})

            token, cookie = dashboard_app._resolve_page_csrf(headers)
            body = dashboard_reviews.render(public_state_dir, token, queued=request.query_params.get("queued") == "1")
            response = _html_page(
                title="Reviews", body_html=body, reviews_enabled=True, autoresearch_enabled=autoresearch_ui_enabled,
                mcp_enabled=mcp_enabled, admin_enabled=admin_secret is not None, authenticated=True,
            )
            response.headers["Set-Cookie"] = cookie + ("; Secure" if _cookie_secure(request) else "")
            return response
        except _HttpError as exc:
            return PlainTextResponse(exc.message, status_code=exc.status, headers={"Cache-Control": "no-store"})
        except (OSError, ValueError):
            return PlainTextResponse("Review state unavailable", status_code=503, headers={"Cache-Control": "no-store"})

    def _build_ar_response(status: int, content_type: str, body: bytes, extra_headers: list[tuple[str, str]]) -> Response:
        resp = Response(content=body, status_code=status, media_type=content_type)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        if content_type != "image/png":
            resp.headers["Cache-Control"] = "no-store"
        if content_type.startswith("text/html"):
            resp.headers["Content-Security-Policy"] = dashboard.STRICT_CSP
        for name, value in extra_headers:
            resp.headers.append(name, value)
        return resp

    def _ar_error_response(route: str, status: int, message: str) -> Response:
        if route.startswith("/api/"):
            body = json.dumps({"error": message}).encode("utf-8")
            return _build_ar_response(status, "application/json; charset=utf-8", body, [])
        if status in {400, 403, 404, 409, 411, 413, 415} and route.startswith("/autoresearch"):
            page = dashboard_app._render_error_page(status, message)
            return _build_ar_response(status, "text/html; charset=utf-8", page.encode("utf-8"), [])
        return PlainTextResponse(message, status_code=status, headers={"Cache-Control": "no-store"})

    async def autoresearch_endpoint(request: Request) -> Response:
        route = request.url.path
        if route.startswith("/api/"):
            if admin_key is not None and not _is_admin_authenticated(request):
                return _build_ar_response(
                    401,
                    "application/json; charset=utf-8",
                    json.dumps({"error": "Authentication required"}).encode("utf-8"),
                    [],
                )
        else:
            redirect = _require_admin(request)
            if redirect is not None:
                return redirect

        headers_msg = _to_header_message(request)
        try:
            if request.method == "GET":
                status, content_type, body, extra = dashboard_app.handle_get(route, headers_msg)
            else:
                raw_body = await _dashboard_post_body(request, headers_msg)
                status, content_type, body, extra = dashboard_app.handle_post(route, headers_msg, io.BytesIO(raw_body))
        except _HttpError as exc:
            return _ar_error_response(route, exc.status, exc.message)
        except OSError:
            return PlainTextResponse("Internal Server Error", status_code=500)
        return _build_ar_response(status, content_type, body, extra)

    async def dashboard_index(request: Request) -> Response:
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        try:
            page = dashboard.render(logs_path, "/", nav_links=nav_links)
        except OSError:
            return PlainTextResponse("Internal Server Error", status_code=500)
        if page is None:
            return PlainTextResponse("Not Found", status_code=404)
        return HTMLResponse(
            page,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": dashboard.CSP_HEADER,
            },
        )

    async def dashboard_run(request: Request) -> Response:
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        run_id = request.path_params.get("run_id", "")
        try:
            page = dashboard.render(logs_path, f"/runs/{run_id}", nav_links=nav_links)
        except OSError:
            return PlainTextResponse("Internal Server Error", status_code=500)
        if page is None:
            return PlainTextResponse("Not Found", status_code=404)
        return HTMLResponse(
            page,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": dashboard.CSP_HEADER,
            },
        )

    # ---- Admin login / logout ----

    def _render_login(next_url: str, *, error: str | None = None, status_code: int = 200) -> HTMLResponse:
        err_html = f'<div class="banner error">{dashboard.escape(error)}</div>' if error else ""
        body = (
            '<h1>Sign in</h1>'
            '<div class="card">'
            f'{err_html}'
            '<form method="post" action="/login">'
            f'<input type="hidden" name="next" value="{dashboard.escape(next_url)}">'
            '<div class="field"><label class="lbl" for="password">Admin password</label>'
            '<input type="password" id="password" name="password" autocomplete="current-password" required autofocus></div>'
            '<div class="actions"><button type="submit">Sign in</button></div>'
            '</form></div>'
        )
        return _html_page(
            title="Sign in",
            body_html=body,
            mcp_enabled=mcp_enabled,
            admin_enabled=True,
            authenticated=False,
            status_code=status_code,
        )

    async def login_endpoint(request: Request) -> Response:
        assert admin_secret is not None
        if request.method == "GET":
            next_url = _safe_next_url(request.query_params.get("next"))
            if _is_admin_authenticated(request):
                return RedirectResponse(next_url, status_code=303, headers={"Cache-Control": "no-store"})
            return _render_login(next_url)

        form = await request.form()
        next_url = _safe_next_url(str(form.get("next") or "/"))
        submitted = str(form.get("password") or "")
        if not hmac.compare_digest(submitted.encode("utf-8"), admin_secret.encode("utf-8")):
            return _render_login(next_url, error="Invalid password.", status_code=401)
        resp = RedirectResponse(next_url, status_code=303, headers={"Cache-Control": "no-store"})
        resp.set_cookie(
            ADMIN_COOKIE_NAME,
            _issue_admin_cookie(),
            httponly=True,
            samesite="lax",
            path="/",
            max_age=ADMIN_SESSION_TTL_SECONDS,
            secure=_cookie_secure(request),
        )
        return resp

    async def logout_endpoint(request: Request) -> Response:
        resp = RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(
            ADMIN_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(request),
        )
        return resp

    # ---- MCP OAuth Consent & Sessions UI ----

    async def oauth_consent_endpoint(request: Request) -> Response:
        assert auth_provider is not None and inbox is not None
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect

        if request.method == "GET":
            request_id = request.query_params.get("request", "")
            pending = auth_provider.get_pending_consent(request_id)
            if pending is None:
                return _html_page(
                    title="Invalid consent request",
                    body_html='<h1>Authorization request unavailable</h1><div class="banner error">This authorization request is unknown, expired, or has already been used.</div>',
                    mcp_enabled=True,
                    admin_enabled=admin_secret is not None,
                    authenticated=True,
                    status_code=400,
                )
            cookie_val, is_new_cookie = _get_or_create_csrf_cookie(request)
            csrf_token = _make_consent_csrf(cookie_val, request_id, pending["csrf_token"])
            caps = inbox.capabilities()
            max_scopes = list(caps.get("max_scopes", list(MCP_SCOPES)))
            allow_auto_merge = bool(caps.get("allow_auto_merge", False))
            allowed_repos = list(caps.get("allowed_repos", []))
            requested_scopes = set(pending.get("requested_scopes", []))

            scopes_html = _render_scope_checkboxes(
                max_scopes=max_scopes,
                allow_auto_merge=allow_auto_merge,
                checked_scopes=requested_scopes,
            )
            repos_html = _render_repo_controls(allowed_repos)

            body = (
                '<h1>Authorize MCP Client</h1>'
                '<div class="card">'
                '<dl class="meta-grid">'
                f'<dt>Client</dt><dd>{dashboard.escape(pending["client_name"])} '
                f'<small class="id">({dashboard.escape(pending["client_id"])})</small></dd>'
                f'<dt>Redirect URI</dt><dd class="id">{dashboard.escape(pending["redirect_uri"])}</dd>'
                '</dl>'
                '<form method="post" action="/oauth/consent">'
                f'<input type="hidden" name="request_id" value="{dashboard.escape(request_id)}">'
                f'<input type="hidden" name="csrf_token" value="{dashboard.escape(csrf_token)}">'
                '<h2>Scopes</h2>'
                f'{scopes_html}'
                '<h2>Repository access (optional restriction)</h2>'
                f'{repos_html}'
                '<div class="actions">'
                '<button type="submit" name="action" value="approve">Approve access</button>'
                '<button type="submit" name="action" value="deny" class="secondary">Deny</button>'
                '</div></form></div>'
            )
            resp = _html_page(
                title="Authorize MCP Client",
                body_html=body,
                mcp_enabled=True,
                admin_enabled=admin_secret is not None,
                authenticated=True,
                form_page=False,
            )
            if is_new_cookie:
                _set_csrf_cookie(resp, request, cookie_val)
            return resp

        form = await request.form()
        request_id = str(form.get("request_id") or request.query_params.get("request") or "")
        submitted_csrf = str(form.get("csrf_token") or "")
        cookie_val = request.cookies.get(CSRF_COOKIE_NAME, "")
        consent_csrf = _verify_consent_csrf(cookie_val, request_id, submitted_csrf)
        if consent_csrf is None:
            return _html_page(
                title="Forbidden",
                body_html='<h1>Forbidden</h1><div class="banner error">Invalid or missing CSRF token.</div>',
                mcp_enabled=True,
                admin_enabled=admin_secret is not None,
                authenticated=True,
                status_code=403,
            )

        action = str(form.get("action") or "approve").strip().lower()
        try:
            if action == "deny":
                redirect_url = auth_provider.deny_consent(request_id, csrf_token=consent_csrf)
            elif action == "approve":
                selected_scopes = _parse_scopes(form.getlist("scopes"))
                selected_repos = _parse_repos(form.getlist("repos"), str(form.get("custom_repos") or ""))
                caps = inbox.capabilities()
                redirect_url = auth_provider.approve_consent(
                    request_id,
                    csrf_token=consent_csrf,
                    selected_scopes=selected_scopes,
                    selected_repos=selected_repos,
                    max_scopes=list(caps.get("max_scopes", list(MCP_SCOPES))),
                    allow_auto_merge=bool(caps.get("allow_auto_merge", False)),
                )
            else:
                return _html_page(
                    title="Bad Request",
                    body_html='<h1>Bad Request</h1><div class="banner error">Unsupported consent action.</div>',
                    mcp_enabled=True,
                    admin_enabled=admin_secret is not None,
                    authenticated=True,
                    status_code=400,
                )
        except ConsentError as exc:
            status = 403 if "csrf" in str(exc).lower() else 400
            return _html_page(
                title="Authorization error",
                body_html=f'<h1>Authorization error</h1><div class="banner error">{dashboard.escape(exc)}</div>',
                mcp_enabled=True,
                admin_enabled=admin_secret is not None,
                authenticated=True,
                status_code=status,
            )

        return RedirectResponse(redirect_url, status_code=303, headers={"Cache-Control": "no-store"})

    def _render_sessions_page(
        *,
        csrf_token: str,
        created_token: dict[str, Any] | None = None,
        error: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        assert auth_provider is not None and inbox is not None
        assert mcp is not None and mcp.settings.auth is not None
        caps = inbox.capabilities()
        max_scopes = list(caps.get("max_scopes", list(MCP_SCOPES)))
        allow_auto_merge = bool(caps.get("allow_auto_merge", False))
        allowed_repos = list(caps.get("allowed_repos", []))
        sessions = auth_provider.list_sessions()

        banners: list[str] = []
        if error:
            banners.append(f'<div class="banner error">{dashboard.escape(error)}</div>')
        if created_token:
            repos_display = ", ".join(created_token["repos"]) if created_token.get("repos") else "All allowed repos"
            banners.append(
                '<div class="banner token">'
                '<strong>Static token created — copy it now; it will not be shown again.</strong>'
                f'<div class="secret-box">{dashboard.escape(created_token["token"])}</div>'
                f'<small>Session <span class="id">{dashboard.escape(created_token["session_id"])}</span> · '
                f'Scopes: {dashboard.escape(", ".join(created_token["scopes"]))} · '
                f'Repos: {dashboard.escape(repos_display)}</small></div>'
            )

        session_rows: list[str] = []
        for sess in sessions:
            sid = str(sess.get("session_id") or "")
            label = str(sess.get("label") or sess.get("client_id") or sid)
            kind = str(sess.get("kind") or "oauth")
            scopes = ", ".join(sess.get("scopes") or [])
            repos = ", ".join(sess["repos"]) if sess.get("repos") else "All allowed repos"
            active = bool(sess.get("active", False))
            pill_cls = "" if active else "attention"
            pill_label = "Active" if active else "Revoked"
            revoke_form = ""
            if active:
                revoke_form = (
                    '<form method="post" action="/mcp/sessions">'
                    f'<input type="hidden" name="csrf_token" value="{dashboard.escape(csrf_token)}">'
                    '<input type="hidden" name="action" value="revoke">'
                    f'<input type="hidden" name="session_id" value="{dashboard.escape(sid)}">'
                    '<button type="submit" class="danger">Revoke</button></form>'
                )
            session_rows.append(
                '<div class="sess-row">'
                '<div class="sess-info">'
                f'<strong>{dashboard.escape(label)}</strong> '
                f'<span class="pill {pill_cls}">{pill_label}</span>'
                '<div class="sess-meta">'
                f'<span>ID: <span class="id">{dashboard.escape(sid)}</span></span>'
                f'<span>Type: {dashboard.escape(kind)}</span>'
                f'<span>Scopes: {dashboard.escape(scopes)}</span>'
                f'<span>Repos: {dashboard.escape(repos)}</span>'
                f'<span>Created: {dashboard.escape(sess.get("created_at") or "")}</span>'
                f'<span>Last used: {dashboard.escape(sess.get("last_used_at") or "never")}</span>'
                '</div></div>'
                f'<div>{revoke_form}</div></div>'
            )
        sessions_html = "".join(session_rows) or '<p class="empty">No MCP sessions yet.</p>'

        scopes_html = _render_scope_checkboxes(
            max_scopes=max_scopes,
            allow_auto_merge=allow_auto_merge,
            checked_scopes={"jobs:read"},
        )
        repos_html = _render_repo_controls(allowed_repos)

        body = (
            '<h1>MCP Sessions</h1>'
            f'{"".join(banners)}'
            f'{_render_connection_guide(str(mcp.settings.auth.resource_server_url))}'
            '<div class="card">'
            '<h2>Static token for clients without OAuth</h2>'
            '<p>Keep <code>jobs:read</code> selected and create a token below. Copy it immediately. '
            'For the server URL above, set this header in your client and replace <code>&lt;token&gt;</code> '
            'with the value you copied.</p>'
            '<code class="diag">Authorization: Bearer &lt;token&gt;</code>'
            '<form method="post" action="/mcp/sessions">'
            f'<input type="hidden" name="csrf_token" value="{dashboard.escape(csrf_token)}">'
            '<input type="hidden" name="action" value="create">'
            '<div class="field"><label class="lbl" for="label">Label</label>'
            '<input type="text" id="label" name="label" placeholder="Claude Desktop / CI helper" required></div>'
            '<div class="field"><label class="lbl">Scopes</label>'
            f'{scopes_html}</div>'
            '<div class="field"><label class="lbl">Repository access (optional restriction)</label>'
            f'{repos_html}</div>'
            '<div class="actions"><button type="submit">Create static token</button></div>'
            '</form></div>'
            '<h2>Active &amp; revoked sessions</h2>'
            f'<div class="panel">{sessions_html}</div>'
        )
        return _html_page(
            title="MCP Sessions",
            body_html=body,
            mcp_enabled=True,
            autoresearch_enabled=autoresearch_ui_enabled,
            reviews_enabled=reviews_ui_enabled,
            admin_enabled=admin_secret is not None,
            authenticated=True,
            status_code=status_code,
        )

    async def mcp_sessions_endpoint(request: Request) -> Response:
        assert auth_provider is not None and inbox is not None
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect

        if request.method == "GET":
            cookie_val, is_new_cookie = _get_or_create_csrf_cookie(request)
            csrf_token = _make_sessions_csrf(cookie_val)
            resp = _render_sessions_page(csrf_token=csrf_token)
            if is_new_cookie:
                _set_csrf_cookie(resp, request, cookie_val)
            return resp

        form = await request.form()
        cookie_val = request.cookies.get(CSRF_COOKIE_NAME, "")
        submitted_csrf = str(form.get("csrf_token") or "")
        if not _verify_sessions_csrf(cookie_val, submitted_csrf):
            return _html_page(
                title="Forbidden",
                body_html='<h1>Forbidden</h1><div class="banner error">Invalid or missing CSRF token.</div>',
                mcp_enabled=True,
                admin_enabled=admin_secret is not None,
                authenticated=True,
                status_code=403,
            )

        csrf_token = _make_sessions_csrf(cookie_val)
        action = str(form.get("action") or "").strip().lower()
        if action == "create":
            label = str(form.get("label") or "").strip()
            scopes = _parse_scopes(form.getlist("scopes"))
            repos = _parse_repos(form.getlist("repos"), str(form.get("custom_repos") or ""))
            caps = inbox.capabilities()
            try:
                created = auth_provider.create_static_token(
                    label,
                    scopes,
                    repos,
                    max_scopes=list(caps.get("max_scopes", list(MCP_SCOPES))),
                    allow_auto_merge=bool(caps.get("allow_auto_merge", False)),
                )
            except ValueError as exc:
                return _render_sessions_page(csrf_token=csrf_token, error=str(exc), status_code=400)
            return _render_sessions_page(csrf_token=csrf_token, created_token=created, status_code=200)

        if action == "revoke":
            session_id = str(form.get("session_id") or "").strip()
            auth_provider.revoke_session(session_id)
            return RedirectResponse("/mcp/sessions", status_code=303, headers={"Cache-Control": "no-store"})

        return _render_sessions_page(csrf_token=csrf_token, error="Unsupported session action.", status_code=400)

    # ---- Assemble unified Starlette application ----

    routes: list[BaseRoute] = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/logo.png", logo, methods=["GET"]),
        Route("/", dashboard_index, methods=["GET"]),
        Route("/runs/{run_id:str}", dashboard_run, methods=["GET"]),
    ]

    if reviews_ui_enabled:
        routes.append(Route("/reviews", reviews_endpoint, methods=["GET", "POST"]))

    if webhook_secret and inbox_dir is not None:
        routes.append(Route("/hooks/github", review_webhook(Path(inbox_dir), webhook_secret), methods=["POST"]))

    if autoresearch_ui_enabled:
        routes.extend(
            [
                Route("/autoresearch", autoresearch_endpoint, methods=["GET"]),
                Route("/autoresearch/new", autoresearch_endpoint, methods=["POST"]),
                Route("/autoresearch/{job_id:str}", autoresearch_endpoint, methods=["GET"]),
                Route("/autoresearch/{job_id:str}/cancel", autoresearch_endpoint, methods=["POST"]),
                Route("/autoresearch/{job_id:str}/retry", autoresearch_endpoint, methods=["POST"]),
                Route("/api/autoresearch/jobs", autoresearch_endpoint, methods=["GET", "POST"]),
                Route("/api/autoresearch/jobs/{job_id:str}", autoresearch_endpoint, methods=["GET"]),
                Route("/api/autoresearch/jobs/{job_id:str}/cancel", autoresearch_endpoint, methods=["POST"]),
                Route("/api/autoresearch/jobs/{job_id:str}/retry", autoresearch_endpoint, methods=["POST"]),
            ]
        )

    if admin_secret is not None:
        routes.extend(
            [
                Route("/login", login_endpoint, methods=["GET", "POST"]),
                Route("/logout", logout_endpoint, methods=["POST"]),
            ]
        )

    middleware = []
    if mcp_app is not None:
        routes.extend(
            [
                Route("/oauth/consent", oauth_consent_endpoint, methods=["GET", "POST"]),
                Route("/mcp/sessions", mcp_sessions_endpoint, methods=["GET", "POST"]),
            ]
        )
        routes.extend(mcp_app.routes)
        existing_paths = {getattr(r, "path", None) for r in routes}
        if "/.well-known/oauth-protected-resource" not in existing_paths:
            for r in mcp_app.routes:
                path = getattr(r, "path", None)
                if isinstance(path, str) and path.startswith("/.well-known/oauth-protected-resource/"):
                    routes.append(
                        Route(
                            "/.well-known/oauth-protected-resource",
                            endpoint=r.endpoint,
                            methods=["GET", "OPTIONS"],
                        )
                    )
                    break
        middleware = list(mcp_app.user_middleware)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        if mcp is not None:
            async with mcp.session_manager.run():
                yield
        else:
            yield

    return Starlette(
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs", type=Path, required=True)
    parser.add_argument("--public-state", type=Path, default=None)
    parser.add_argument("--state", type=Path, default=None)
    parser.add_argument("--meta", type=Path, default=None)
    parser.add_argument("--inbox", type=Path, default=None)
    parser.add_argument("--mcp-auth", type=Path, default=None)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--mcp-enabled", action="store_true", default=None)
    parser.add_argument("--public-url", default=None)
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        help="Allowed Host header hostname for mutating autoresearch and review routes (repeatable; defaults to loopback when --bind is loopback)",
    )
    args = parser.parse_args()

    if args.allowed_host:
        allowed_hosts = args.allowed_host
    elif args.bind.strip().lower().strip("[]") in LOOPBACK_HOSTS:
        allowed_hosts = LOOPBACK_HOSTS
    else:
        allowed_hosts = None

    mcp_enabled = (
        args.mcp_enabled
        if args.mcp_enabled is not None
        else _parse_bool_env(os.environ.get("ARONDIR_MCP_ENABLED"))
    )
    raw_public_url = args.public_url if args.public_url is not None else os.environ.get("ARONDIR_MCP_PUBLIC_URL")
    public_url = raw_public_url.strip() if isinstance(raw_public_url, str) and raw_public_url.strip() else None
    raw_admin_pw = os.environ.get("ARONDIR_ADMIN_PASSWORD")
    admin_password = raw_admin_pw if raw_admin_pw else None

    try:
        app = create_app(
            logs_dir=args.logs,
            public_state_dir=args.public_state,
            state_dir=args.state,
            meta_dir=args.meta,
            inbox_dir=args.inbox,
            mcp_auth_dir=args.mcp_auth,
            mcp_enabled=mcp_enabled,
            public_url=public_url,
            admin_password=admin_password,
            webhook_secret=os.environ.get("ARONDIR_REVIEW_WEBHOOK_SECRET"),
            allowed_hosts=allowed_hosts,
        )
    except ValueError as exc:
        parser.error(str(exc))
    uvicorn.run(
        app,
        host=args.bind,
        port=args.port,
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
