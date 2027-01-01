"""Unified credential-free ASGI web server for dashboard, OAuth 2.1 consent/sessions UI, and Streamable HTTP MCP."""

from __future__ import annotations

import argparse
import asyncio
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
from urllib.parse import parse_qs, quote, urlsplit

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from arondir import dashboard, dashboard_chat, dashboard_config, dashboard_queue, dashboard_reviews, ui
from arondir.config import MCP_SCOPES
from arondir.config_socket import MAX_REQUEST_BYTES, request_editor
from arondir.dashboard import DashboardApp
from arondir.dashboard_autoresearch import LOOPBACK_HOSTS, MAX_BODY_BYTES, _HttpError, request_body_length
from arondir.inbox import InboxClient, publish_dashboard_url
from arondir.mcp_auth import ArondirOAuthProvider, ConsentError
from arondir.mcp_server import create_mcp_server
from arondir.review_hook import review_webhook
from arondir.ui import count_badge, escape, format_time, icon, page_heading, render_page, section_heading, status_pill

ADMIN_COOKIE_NAME = "arondir_admin_session"
# OAuth and session management use a different token format and SameSite policy from dashboard forms.
CSRF_COOKIE_NAME = "arondir_mcp_csrf"
ADMIN_SESSION_TTL_SECONDS = 12 * 3600
ADMIN_REMEMBER_DAYS = 30

FORM_CSP_HEADER = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'"
)

_SCOPE_DESCRIPTIONS: dict[str, str] = {
    "jobs:read": "Read capabilities, job statuses, events, artifacts, and sanitized job logs",
    "jobs:submit": "Draft tasks with the agent and submit implementation, autoresearch, review and PR maintenance jobs",
    "jobs:steer": "Answer clarifications, steer active jobs, and cancel jobs",
    "jobs:merge": "Enable auto-merge on pull requests when checks and reviews pass",
}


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


def _is_refresh(request: Request) -> bool:
    return request.headers.get("X-Arondir-Refresh") == "1"


def _html_page(
    *,
    title: str,
    body_html: str,
    nav_links: list[tuple[str, str]] | None = None,
    active_href: str | None = None,
    show_logout: bool = False,
    logout_csrf: str = "",
    status_code: int = 200,
    form_page: bool = True,
    main_class: str = "",
    refresh_seconds: int = 0,
    fragment: bool = False,
) -> HTMLResponse:
    doc = render_page(
        title,
        body_html,
        nav_links=nav_links,
        active_href=active_href,
        show_logout=show_logout,
        logout_csrf=logout_csrf,
        main_class=main_class,
        refresh_seconds=refresh_seconds,
        fragment=fragment,
    )
    response = HTMLResponse(doc, status_code=status_code, headers={"Cache-Control": "no-store"})
    base = FORM_CSP_HEADER if form_page else dashboard.CSP_HEADER
    response.headers["Content-Security-Policy"] = ui.page_csp(base, response.body)
    return response


def _render_connection_guide(endpoint: str, *, open_by_default: bool = False) -> str:
    command = shlex.join(["codex", "mcp", "add", "arondir", "--url", endpoint])
    open_attr = " open" if open_by_default else ""
    chevron = icon("down", cls="ui-icon ui-chevron")
    return (
        f'<details class="connect"{open_attr}>'
        f'<summary>{icon("link")}Connect an MCP client{chevron}</summary>'
        '<div class="ui-card-pad">'
        '<ol><li>In your client, add a <strong>Streamable HTTP</strong> server named '
        '<code>arondir</code> with this URL.'
        f'<code class="diag">{escape(endpoint)}</code>'
        f'<details><summary>Use the Codex CLI {chevron}</summary>'
        f'<code class="diag">{escape(command)}</code>'
        '<p class="help">If the browser doesn’t open, run <code>codex mcp login arondir</code>.</p></details></li>'
        '<li>Connect with <strong>OAuth</strong>. In the browser, keep <code>jobs:read</code> selected, '
        'choose any additional scopes and repositories, then select <strong>Approve access</strong>.</li>'
        '<li>Ask your client to run <code>arondir_capabilities</code> to check your permissions and worker status.</li>'
        '</ol></div></details>'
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
        classes = ["ui-choice"]
        if is_merge:
            classes.append("high-privilege")
        if not permitted:
            classes.append("disabled")
        attrs = ['type="checkbox"', 'name="scopes"', f'value="{escape(scope)}"']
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
            f'<span class="choice-meta"><span class="choice-name mono">{escape(scope)}{badge}</span>'
            f'<span class="choice-desc">{escape(desc)}</span></span></label>'
        )
    return f'<div class="ui-choice-stack">{"".join(items)}</div>'


def _render_repo_controls(allowed_repos: list[str]) -> str:
    checkboxes: list[str] = []
    for repo in allowed_repos:
        checkboxes.append(
            f'<label class="ui-choice" data-key="{escape(repo)}"><input type="checkbox" name="repos" value="{escape(repo)}">'
            f'<span class="choice-name mono">{escape(repo)}</span></label>'
        )
    list_html = f'<div class="ui-choice-grid">{"".join(checkboxes)}</div>' if checkboxes else ""
    return (
        '<p class="help">All server-permitted repositories are allowed unless you restrict them below.</p>'
        f'{list_html}'
        '<div class="field"><label for="custom_repos">'
        'Additional repo filter (optional, comma-separated)</label>'
        '<input type="text" id="custom_repos" name="custom_repos" placeholder="owner/repo, owner/*"></div>'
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
    config_socket: Path | None = None,
    config_trust_proxy: bool = False,
    webhook_secret: str | None = None,
    allowed_hosts: Iterable[str] | None = None,
) -> Starlette:
    """Create the unified credential-free ASGI app for dashboard, autoresearch UI/API, OAuth consent/sessions, and MCP."""
    logs_path = Path(logs_dir)
    inbox_ui_enabled = public_state_dir is not None and inbox_dir is not None
    admin_secret = admin_password if isinstance(admin_password, str) and admin_password != "" else None
    if config_socket is not None and not (admin_secret or config_trust_proxy):
        raise ValueError("Config requires an admin password or an explicitly trusted authentication proxy")
    admin_key = (
        hmac.new(b"arondir-admin-session-v1", admin_secret.encode("utf-8"), hashlib.sha256).digest()
        if admin_secret is not None
        else None
    )
    csrf_key = secrets.token_bytes(32)
    logo_bytes = Path(dashboard.__file__).with_name("logo.png").read_bytes()

    inbox = InboxClient(Path(inbox_dir), Path(public_state_dir), logs_path) if inbox_ui_enabled else None
    nav = ui.primary_links(chat=inbox_ui_enabled, config=config_socket is not None, mcp=mcp_enabled)
    settings_href = "/config" if config_socket is not None else "/mcp/sessions"
    auth_provider: ArondirOAuthProvider | None = None
    mcp = None
    mcp_app: Starlette | None = None
    # Reviews and MCP also use the inbox. Preserve their existing scope when
    # the operator hasn't mounted any Autoresearch data alongside public state.
    autoresearch_inbox = inbox_dir
    if inbox_ui_enabled and state_dir is None and meta_dir is None:
        autoresearch_inbox = None
    dashboard_app = DashboardApp(
        logs_path,
        state=state_dir,
        meta=meta_dir,
        inbox=autoresearch_inbox,
        inbox_client=inbox,
        nav_links=nav,
        allowed_hosts=allowed_hosts,
        show_logout=admin_secret is not None,
    )
    if mcp_enabled:
        if public_state_dir is None or inbox_dir is None or mcp_auth_dir is None:
            raise ValueError("public_state_dir, inbox_dir, and mcp_auth_dir are required when mcp_enabled=True")
        if not isinstance(public_url, str) or not public_url.strip():
            raise ValueError("public_url is required when mcp_enabled=True")
        assert inbox is not None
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

    def _issue_admin_cookie(ttl_seconds: int) -> str:
        assert admin_key is not None
        payload = json.dumps(
            {"exp": int(time.time()) + ttl_seconds, "sid": secrets.token_urlsafe(16)},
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

    def _require_admin(request: Request) -> Response | None:
        if _is_admin_authenticated(request):
            return None
        if request.url.path.startswith("/api/") or _is_refresh(request):
            return _dashboard_error(request.url.path, 401, "Authentication required")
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

    def _logout_csrf(request: Request) -> str:
        if admin_key is None:
            return ""
        raw = request.cookies.get(ADMIN_COOKIE_NAME, "")
        return _csrf_sig(raw, "logout") if raw else ""

    def _verify_logout_csrf(request: Request, submitted: str) -> bool:
        expected = _logout_csrf(request)
        return bool(
            expected
            and submitted
            and hmac.compare_digest(submitted.encode("utf-8"), expected.encode("utf-8"))
        )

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

    async def _dashboard_post_body(request: Request, headers_msg: Message, *, limit=MAX_BODY_BYTES) -> bytes:
        length = request_body_length(headers_msg, limit=limit)
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                raise _HttpError(413, f"Request body exceeds {limit} byte limit")
            chunks.append(chunk)
        if total != length:
            raise _HttpError(400, "Incorrect request body length")
        return b"".join(chunks)

    async def chat_endpoint(request: Request) -> Response:
        assert inbox is not None
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        headers = _to_header_message(request)
        cid = request.path_params.get("conversation_id")
        kind = request.path_params.get("kind")
        token, cookie = dashboard_app._resolve_page_csrf(headers)
        refresh = 0
        try:
            if request.method == "POST":
                dashboard_app._check_html_same_origin(headers)
                raw = await _dashboard_post_body(request, headers)
                form = await dashboard_chat.parse_form(request, raw)
                dashboard_app._verify_csrf(headers, form.get("_csrf"))
                if cid is None and "draft" in form:
                    kind = form.get("job_type")
                try:
                    location = await run_in_threadpool(dashboard_chat.post, inbox, cid, form)
                except ValueError as exc:
                    body, status = dashboard_chat.error_page(exc, cid, kind=kind)
                    if status == 400:
                        body += await run_in_threadpool(dashboard_chat.correction_form, inbox, cid, form, token)
                    elif status == 409:
                        body += dashboard_chat.unsaved_edits(form)
                else:
                    return RedirectResponse(location, status_code=303, headers={"Cache-Control": "no-store"})
            elif kind:
                caps = await run_in_threadpool(inbox.capabilities)
                body = dashboard_chat.new_draft(caps, kind, token)
                status = 200
            else:
                body, refresh = await run_in_threadpool(
                    dashboard_chat.render, inbox, cid, token,
                    show_research=dashboard_app.autoresearch_enabled,
                    saved=request.query_params.get("saved") == "1",
                )
                status = 200
        except Exception as exc:
            body, status = dashboard_chat.error_page(exc, cid, kind=kind)
        response = _html_page(
            title="New task" if kind else "Chat", body_html=body, status_code=status, nav_links=nav,
            active_href="/" if kind else "/chat",
            show_logout=admin_secret is not None, logout_csrf=_logout_csrf(request), refresh_seconds=refresh,
            fragment=_is_refresh(request),
        )
        response.headers["Set-Cookie"] = cookie + ("; Secure" if _cookie_secure(request) else "")
        return response

    async def config_page(request: Request) -> Response:
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        headers = _to_header_message(request)
        token, cookie = dashboard_app._resolve_page_csrf(headers)

        def render(body, **options):
            response = _html_page(
                title="Configuration", body_html=body, nav_links=nav, active_href="/config",
                fragment=_is_refresh(request),
                show_logout=admin_secret is not None, logout_csrf=_logout_csrf(request), **options,
            )
            response.headers["Set-Cookie"] = cookie + ("; Secure" if _cookie_secure(request) else "")
            return response

        try:
            dashboard_app._check_json_origin(headers)
            form = None
            if request.method == "POST":
                dashboard_app._check_html_same_origin(headers)
                if headers.get_content_type() != "application/x-www-form-urlencoded":
                    raise _HttpError(415, "Expected URL-encoded form data.")
                async with asyncio.timeout(30):
                    raw = await _dashboard_post_body(request, headers, limit=MAX_REQUEST_BYTES)
                fields = parse_qs(raw.decode(), keep_blank_values=True, max_num_fields=12, errors="strict")
                if any(len(values) != 1 for values in fields.values()):
                    raise _HttpError(400, "Ambiguous form fields.")
                form = {key: values[0] for key, values in fields.items()}
                dashboard_app._verify_csrf(headers, form.get("_csrf"))
            return await dashboard_config.page(config_socket, token, form, request.query_params, render, mcp=mcp_enabled)
        except _HttpError as exc:
            return _dashboard_error("/config", exc.status, exc.message)
        except TimeoutError:
            return _dashboard_error("/config", 408, "Request timed out.")
        except (ValueError, KeyError):
            return _dashboard_error("/config", 400, "Invalid configuration request.")

    async def config_api(request: Request) -> Response:
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if not _is_admin_authenticated(request):
            return JSONResponse({"error": "Sign in again to continue."}, 401, headers)
        msg = _to_header_message(request)
        try:
            dashboard_app._check_json_origin(msg)
            action = request.scope["route"].name
            body = {}
            if request.method == "POST":
                dashboard_app._check_html_same_origin(msg)
                dashboard_app._verify_csrf(msg, request.headers.get("x-arondir-csrf"))
                if msg.get_content_type() != "application/json":
                    raise _HttpError(415, "Expected application/json.")
                async with asyncio.timeout(30):
                    raw = await _dashboard_post_body(request, msg, limit=MAX_REQUEST_BYTES)
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError
                if action == "conversation":
                    action = "message"
            elif action == "schema":
                return JSONResponse(dashboard_config.SCHEMA, headers=headers)
            elif action == "conversation":
                body = {"known": request.query_params.get("known", ""), "before": int(request.query_params.get("before", 0))}
            status, data = await request_editor(config_socket, action, body)
            return JSONResponse(data, status, headers)
        except _HttpError as exc:
            return JSONResponse({"error": exc.message}, exc.status, headers)
        except TimeoutError:
            return JSONResponse({"error": "Request timed out."}, 408, headers)
        except (ValueError, RecursionError):
            return JSONResponse({"error": "Invalid configuration request."}, 400, headers)

    async def overview_endpoint(request: Request) -> Response:
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        headers = _to_header_message(request)
        research = dashboard_app.autoresearch_enabled
        status, error = 200, ""
        route = request.url.path
        # A stale POST retains its URL. Polling that URL must keep the same tab.
        if route == "/queue" and request.query_params.get("monitoring") == "1":
            route = "/monitoring"
        try:
            if request.method == "POST":
                assert inbox is not None
                if route == "/queue":
                    route = "/"
                raw = await _dashboard_post_body(request, headers)
                form = dashboard_app._parse_html_form_post(headers, io.BytesIO(raw))
                try:
                    action = await run_in_threadpool(dashboard_queue.edit, inbox, form, research=research)
                except _HttpError as exc:
                    if exc.status != 409:
                        raise
                    status, error = exc.status, exc.message
                else:
                    focus = quote(form["ref"][0])
                    location = f"{route}?updated={action}&focus={focus}"
                    view = request.query_params.get("view")
                    if view in ("running", "waiting", "attention"):
                        location += f"&view={view}"
                    return RedirectResponse(location, status_code=303, headers={"Cache-Control": "no-store"})
            token, cookie = dashboard_app._resolve_page_csrf(headers) if inbox else ("", "")
            title, body = await run_in_threadpool(
                dashboard_app.overview, route, request.query_params, token=token,
                config=config_socket is not None, error=error,
            )
            response = _html_page(
                title=title, body_html=body, status_code=status, nav_links=nav,
                active_href="/",
                fragment=_is_refresh(request), refresh_seconds=15, form_page=inbox is not None,
                show_logout=admin_secret is not None, logout_csrf=_logout_csrf(request),
            )
            response.headers["X-Content-Type-Options"] = "nosniff"
            if cookie:
                response.headers["Set-Cookie"] = cookie + ("; Secure" if _cookie_secure(request) else "")
            return response
        except _HttpError as exc:
            return _dashboard_error("/queue", exc.status, exc.message)
        except (OSError, ValueError):
            if inbox is None:
                return _dashboard_error(route, 500, "Internal Server Error")
            return _dashboard_error("/queue", 503, "Queue state unavailable")

    async def reviews_endpoint(request: Request) -> Response:
        assert public_state_dir is not None and inbox_dir is not None
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        headers = _to_header_message(request)
        status, error = 200, ""
        try:
            if request.method == "POST":
                raw = await _dashboard_post_body(request, headers)
                form = dashboard_app._parse_html_form_post(headers, io.BytesIO(raw))
                try:
                    dashboard_reviews.enqueue(public_state_dir, inbox_dir, form)
                except _HttpError as exc:
                    if exc.status != 409:
                        raise
                    status, error = exc.status, exc.message
                else:
                    return RedirectResponse("/reviews?queued=1", status_code=303, headers={"Cache-Control": "no-store"})

            token, cookie = dashboard_app._resolve_page_csrf(headers)
            body, refresh_seconds = await run_in_threadpool(
                dashboard_reviews.render_view, public_state_dir, token, task_navigation=dashboard_app.task_navigation,
                queued=not error and request.query_params.get("queued") == "1",
                webhook_enabled=bool(webhook_secret),
                error=error,
            )
            response = _html_page(
                title="Reviews",
                fragment=_is_refresh(request),
                body_html=body,
                status_code=status,
                nav_links=nav,
                active_href="/",
                refresh_seconds=refresh_seconds,
                show_logout=admin_secret is not None,
                logout_csrf=_logout_csrf(request),
            )
            response.headers["Set-Cookie"] = cookie + ("; Secure" if _cookie_secure(request) else "")
            return response
        except _HttpError as exc:
            return PlainTextResponse(exc.message, status_code=exc.status, headers={"Cache-Control": "no-store"})
        except (OSError, ValueError):
            return PlainTextResponse("Review state unavailable", status_code=503, headers={"Cache-Control": "no-store"})

    def _dashboard_response(status: int, content_type: str, body: bytes, extra_headers: list[tuple[str, str]]) -> Response:
        resp = Response(content=body, status_code=status, media_type=content_type)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "no-store"
        if content_type.startswith("text/html"):
            resp.headers["Content-Security-Policy"] = ui.page_csp(dashboard.STRICT_CSP, body)
        for name, value in extra_headers:
            resp.headers.append(name, value)
        return resp

    def _dashboard_error(route: str, status: int, message: str, *, logout_csrf: str = "") -> Response:
        if route.startswith("/api/"):
            body = json.dumps({"error": message}).encode("utf-8")
            return _dashboard_response(status, "application/json; charset=utf-8", body, [])
        if status in {400, 403, 404, 409, 411, 413, 415} and route.startswith("/autoresearch"):
            page = dashboard_app._render_error_page(status, message, logout_csrf=logout_csrf)
            return _dashboard_response(status, "text/html; charset=utf-8", page.encode("utf-8"), [])
        return PlainTextResponse(message, status_code=status, headers={"Cache-Control": "no-store"})

    async def dashboard_endpoint(request: Request) -> Response:
        auth_error = _require_admin(request)
        if auth_error is not None:
            return auth_error

        route = request.url.path
        headers_msg = _to_header_message(request)
        logout_csrf = _logout_csrf(request)
        try:
            if request.method in {"GET", "HEAD"}:
                status, content_type, body, extra = dashboard_app.handle_get(
                    route, headers_msg, logout_csrf=logout_csrf, query=request.query_params,
                    fragment=_is_refresh(request),
                )
            else:
                raw_body = await _dashboard_post_body(request, headers_msg)
                status, content_type, body, extra = dashboard_app.handle_post(
                    route, headers_msg, io.BytesIO(raw_body), logout_csrf=logout_csrf,
                )
        except _HttpError as exc:
            return _dashboard_error(route, exc.status, exc.message, logout_csrf=logout_csrf)
        except OSError:
            return PlainTextResponse("Internal Server Error", status_code=500)
        if _cookie_secure(request):
            extra = [(name, value + "; Secure" if name == "Set-Cookie" else value) for name, value in extra]
        return _dashboard_response(status, content_type, body, extra)

    # ---- Admin login / logout ----

    def _render_login(
        next_url: str, *, remember: bool = False, error: str | None = None, status_code: int = 200,
    ) -> HTMLResponse:
        err_html = f'<div class="banner error" role="alert">{escape(error)}</div>' if error else ""
        checked = " checked" if remember else ""
        body = (
            page_heading("Sign in", meta_html=f'{icon("lock")}<span>Operator access required</span>')
            + err_html
            + '<div class="ui-card ui-card-pad">'
            '<form method="post" action="/login">'
            f'<input type="hidden" name="next" value="{escape(next_url)}">'
            '<div class="field"><label for="password">Admin password</label>'
            '<input type="password" id="password" name="password" autocomplete="current-password" required autofocus></div>'
            f'<label class="ui-choice"><input type="checkbox" name="remember" value="1"{checked}>'
            f'<span class="choice-meta"><span class="choice-name">Remember me for {ADMIN_REMEMBER_DAYS} days</span>'
            '<span class="choice-desc">Use only on a device you trust.</span></span></label>'
            '<div class="actions"><button type="submit">Sign in</button></div>'
            '</form></div>'
        )
        return _html_page(
            title="Sign in",
            body_html=body,
            nav_links=None,
            show_logout=False,
            status_code=status_code,
            main_class="ui-main-narrow",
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
        remember = form.get("remember") == "1"
        submitted = str(form.get("password") or "")
        if not hmac.compare_digest(submitted.encode("utf-8"), admin_secret.encode("utf-8")):
            return _render_login(next_url, remember=remember, error="Invalid password.", status_code=401)
        ttl_seconds = ADMIN_REMEMBER_DAYS * 24 * 3600 if remember else ADMIN_SESSION_TTL_SECONDS
        resp = RedirectResponse(next_url, status_code=303, headers={"Cache-Control": "no-store"})
        resp.set_cookie(
            ADMIN_COOKIE_NAME,
            _issue_admin_cookie(ttl_seconds),
            httponly=True,
            samesite="lax",
            path="/",
            max_age=ttl_seconds,
            secure=_cookie_secure(request),
        )
        return resp

    async def logout_endpoint(request: Request) -> Response:
        if _is_admin_authenticated(request):
            chunks: list[bytes] = []
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    return PlainTextResponse(
                        f"Request body exceeds {MAX_BODY_BYTES} byte limit",
                        status_code=413,
                        headers={"Cache-Control": "no-store"},
                    )
                chunks.append(chunk)
            parsed = parse_qs(b"".join(chunks).decode("utf-8", "replace"), keep_blank_values=True)
            vals = parsed.get("logout_csrf") or []
            submitted = vals[0] if len(vals) == 1 else ""
            if not _verify_logout_csrf(request, submitted):
                return _html_page(
                    title="Forbidden",
                    body_html=page_heading("Forbidden") + '<div class="banner error" role="alert">Invalid or missing CSRF token.</div>',
                    nav_links=nav,
                    show_logout=True,
                    logout_csrf=_logout_csrf(request),
                    status_code=403,
                )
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
        logout_csrf = _logout_csrf(request)

        if request.method == "GET":
            request_id = request.query_params.get("request", "")
            pending = auth_provider.get_pending_consent(request_id)
            if pending is None:
                return _html_page(
                    title="Invalid consent request",
                    body_html=(
                        page_heading("Authorization request unavailable", back=("/mcp/sessions", "MCP Sessions"))
                        + '<div class="banner error" role="alert">This authorization request is unknown, expired, or has already been used.</div>'
                    ),
                    nav_links=nav,
                    active_href=settings_href,
                    show_logout=admin_secret is not None,
                    logout_csrf=logout_csrf,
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

            consent_meta = (
                f'{icon("shield")}<span>{escape(pending["client_name"])}</span>'
                f'<span class="mono">{escape(pending["client_id"])}</span>'
            )
            body = (
                page_heading("Authorize MCP Client", meta_html=consent_meta)
                + '<div class="ui-card ui-card-pad">'
                '<dl class="meta-grid">'
                f'<dt>Redirect URI</dt><dd class="mono">{escape(pending["redirect_uri"])}</dd>'
                '</dl>'
                '<form method="post" action="/oauth/consent">'
                f'<input type="hidden" name="request_id" value="{escape(request_id)}">'
                f'<input type="hidden" name="csrf_token" value="{escape(csrf_token)}">'
                f'<section class="ui-section">{section_heading("Scopes")}{scopes_html}</section>'
                f'<section class="ui-section">{section_heading("Repository access (optional restriction)")}{repos_html}</section>'
                '<div class="actions">'
                '<button type="submit" name="action" value="approve">Approve access</button>'
                '<button type="submit" name="action" value="deny" class="ui-btn-secondary">Deny</button>'
                '</div></form></div>'
            )
            resp = _html_page(
                title="Authorize MCP Client",
                body_html=body,
                nav_links=nav,
                active_href=settings_href,
                show_logout=admin_secret is not None,
                logout_csrf=logout_csrf,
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
                body_html=page_heading("Forbidden") + '<div class="banner error" role="alert">Invalid or missing CSRF token.</div>',
                nav_links=nav,
                active_href=settings_href,
                show_logout=admin_secret is not None,
                logout_csrf=logout_csrf,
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
                    body_html=page_heading("Bad Request") + '<div class="banner error" role="alert">Unsupported consent action.</div>',
                    nav_links=nav,
                    active_href=settings_href,
                    show_logout=admin_secret is not None,
                    logout_csrf=logout_csrf,
                    status_code=400,
                )
        except ConsentError as exc:
            status = 403 if "csrf" in str(exc).lower() else 400
            return _html_page(
                title="Authorization error",
                body_html=page_heading("Authorization error") + f'<div class="banner error" role="alert">{escape(exc)}</div>',
                nav_links=nav,
                active_href=settings_href,
                show_logout=admin_secret is not None,
                logout_csrf=logout_csrf,
                status_code=status,
            )

        return RedirectResponse(redirect_url, status_code=303, headers={"Cache-Control": "no-store"})

    def _render_sessions_page(
        *,
        csrf_token: str,
        logout_csrf: str = "",
        created_token: dict[str, Any] | None = None,
        revoked: bool = False,
        error: str | None = None,
        status_code: int = 200,
        fragment: bool = False,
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
            banners.append(f'<div class="banner error" role="alert">{escape(error)}</div>')
        elif revoked:
            banners.append('<div class="banner token" role="status">Session revoked.</div>')
        if created_token:
            repos_display = ", ".join(created_token["repos"]) if created_token.get("repos") else "All allowed repos"
            banners.append(
                '<div class="banner token" role="status" id="created-token">'
                '<strong>Static token created — copy it now; it will not be shown again.</strong>'
                f'<div class="secret-box">{escape(created_token["token"])}</div>'
                f'<div class="ui-meta"><span>Session <span class="mono">{escape(created_token["session_id"])}</span></span>'
                f'<span>Scopes: {escape(", ".join(created_token["scopes"]))}</span>'
                f'<span>Repos: {escape(repos_display)}</span></div></div>'
            )

        active_rows: list[str] = []
        revoked_rows: list[str] = []
        for sess in sessions:
            sid = str(sess.get("session_id") or "")
            label = str(sess.get("label") or sess.get("client_id") or sid)
            kind = str(sess.get("kind") or "oauth")
            scopes = ", ".join(sess.get("scopes") or [])
            repos = ", ".join(sess["repos"]) if sess.get("repos") else "All allowed repos"
            active = bool(sess.get("active", False))
            pill_cls = "" if active else "attention"
            pill_label = "Active" if active else "Revoked"
            mark_cls = "ui-mark" if active else "ui-mark ui-mark-muted"
            row_icon = "key" if kind == "static" else "link"
            revoke_form = ""
            if active:
                revoke_form = (
                    '<form method="post" action="/mcp/sessions">'
                    f'<input type="hidden" name="csrf_token" value="{escape(csrf_token)}">'
                    '<input type="hidden" name="action" value="revoke">'
                    f'<input type="hidden" name="session_id" value="{escape(sid)}">'
                    '<button type="submit" class="ui-btn-text">Revoke</button></form>'
                )
            created_disp = format_time(sess.get("created_at"))
            last_used_raw = sess.get("last_used_at")
            last_used_disp = format_time(last_used_raw) if last_used_raw else "never"
            row_html = (
                f'<div class="ui-row ui-list-row" id="session-{escape(sid)}">'
                f'<span class="{mark_cls}">{icon(row_icon)}</span>'
                '<span class="ui-info">'
                f'<span class="ui-title">{escape(label)}</span>'
                '<span class="ui-meta">'
                f'<span>{escape(kind.upper() if kind == "oauth" else kind.capitalize())}</span>'
                f'<span>{escape(scopes)}</span>'
                f'<span>{escape(repos)}</span>'
                f'<span>Last used {last_used_disp}</span>'
                f'<span class="mono" title="{escape(sid)}">{escape(sid[:8])}</span>'
                + (f'<span>Created {created_disp}</span>' if created_disp else "")
                + '</span></span>'
                f'<span class="ui-side">{status_pill(pill_label, pill_cls)}{revoke_form}</span></div>'
            )
            if active:
                active_rows.append(row_html)
            else:
                revoked_rows.append(row_html)

        active_html = "".join(active_rows) or '<p class="ui-empty">No active MCP sessions yet.</p>'

        scopes_html = _render_scope_checkboxes(
            max_scopes=max_scopes,
            allow_auto_merge=allow_auto_merge,
            checked_scopes={"jobs:read"},
        )
        repos_html = _render_repo_controls(allowed_repos)
        chevron = icon("down", cls="ui-icon ui-chevron")
        refresh_link = ui.refresh_link("/mcp/sessions")
        token_open = " open" if error else ""

        heading_meta = (
            f'{icon("link")}<span>OAuth 2.1 &amp; static bearer tokens</span>'
            f'<span>{len(active_rows)} active · {len(revoked_rows)} revoked</span>'
        )
        revoked_block = (
            f'<details><summary>{icon("ignored")}Revoked sessions {count_badge(len(revoked_rows))}{chevron}</summary>'
            f'{"".join(revoked_rows)}</details>'
            if revoked_rows
            else ""
        )
        body = (
            ui.settings_heading("/mcp/sessions", both=config_socket is not None, meta_html=heading_meta)
            + "".join(banners)
            + f'<section>{section_heading("Active sessions", count=len(active_rows), action_html=refresh_link)}'
            f'<div class="ui-card">{active_html}</div></section>'
            '<div class="ui-card ui-settings">'
            f'{_render_connection_guide(str(mcp.settings.auth.resource_server_url), open_by_default=len(active_rows) == 0)}'
            f'<details{token_open}><summary>{icon("key")}Static token for clients without OAuth{chevron}</summary>'
            '<div class="ui-card-pad">'
            '<p>Keep <code>jobs:read</code> selected and create a token below. Copy it immediately. '
            'For the server URL above, set this header in your client and replace <code>&lt;token&gt;</code> '
            'with the value you copied.</p>'
            '<code class="diag">Authorization: Bearer &lt;token&gt;</code>'
            '<form method="post" action="/mcp/sessions">'
            f'<input type="hidden" name="csrf_token" value="{escape(csrf_token)}">'
            '<input type="hidden" name="action" value="create">'
            '<div class="field"><label for="label">Label</label>'
            '<input type="text" id="label" name="label" placeholder="Claude Desktop / CI helper" required></div>'
            '<div class="field"><span class="field-label">Scopes</span>'
            f'{scopes_html}</div>'
            '<div class="field"><span class="field-label">Repository access (optional restriction)</span>'
            f'{repos_html}</div>'
            '<div class="actions"><button type="submit">Create static token</button></div>'
            '</form></div></details>'
            f'{revoked_block}'
            '</div>'
        )
        return _html_page(
            title="MCP Sessions",
            fragment=fragment,
            body_html=body,
            nav_links=nav,
            active_href=settings_href,
            show_logout=admin_secret is not None,
            logout_csrf=logout_csrf,
            status_code=status_code,
        )

    async def mcp_sessions_endpoint(request: Request) -> Response:
        assert auth_provider is not None and inbox is not None
        redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        logout_csrf = _logout_csrf(request)

        if request.method == "GET":
            cookie_val, is_new_cookie = _get_or_create_csrf_cookie(request)
            csrf_token = _make_sessions_csrf(cookie_val)
            resp = _render_sessions_page(
                csrf_token=csrf_token, logout_csrf=logout_csrf,
                revoked=request.query_params.get("revoked") == "1",
                fragment=_is_refresh(request),
            )
            if is_new_cookie:
                _set_csrf_cookie(resp, request, cookie_val)
            return resp

        form = await request.form()
        cookie_val = request.cookies.get(CSRF_COOKIE_NAME, "")
        submitted_csrf = str(form.get("csrf_token") or "")
        if not _verify_sessions_csrf(cookie_val, submitted_csrf):
            return _html_page(
                title="Forbidden",
                body_html=page_heading("Forbidden") + '<div class="banner error" role="alert">Invalid or missing CSRF token.</div>',
                nav_links=nav,
                active_href=settings_href,
                show_logout=admin_secret is not None,
                logout_csrf=logout_csrf,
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
                return _render_sessions_page(
                    csrf_token=csrf_token, logout_csrf=logout_csrf, error=str(exc), status_code=400,
                )
            return _render_sessions_page(
                csrf_token=csrf_token, logout_csrf=logout_csrf, created_token=created, status_code=200,
            )

        if action == "revoke":
            session_id = str(form.get("session_id") or "").strip()
            auth_provider.revoke_session(session_id)
            return RedirectResponse("/mcp/sessions?revoked=1", status_code=303, headers={"Cache-Control": "no-store"})

        return _render_sessions_page(
            csrf_token=csrf_token, logout_csrf=logout_csrf, error="Unsupported session action.", status_code=400,
        )

    # ---- Assemble unified Starlette application ----

    routes: list[BaseRoute] = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/logo.png", logo, methods=["GET"]),
        Route("/", overview_endpoint, methods=["GET"]),
        Route("/monitoring", overview_endpoint, methods=["GET"]),
        Route("/runs/{run_id:str}", dashboard_endpoint, methods=["GET", "POST"] if inbox else ["GET"]),
    ]

    if inbox_ui_enabled:
        routes.append(Route("/tasks/new/{kind:str}", chat_endpoint, methods=["GET"]))
        routes.append(Route("/chat", chat_endpoint, methods=["GET", "POST"]))
        routes.append(Route("/chat/{conversation_id:str}", chat_endpoint, methods=["GET", "POST"]))
        routes.append(Route("/queue", overview_endpoint, methods=["GET", "POST"]))
        routes.append(Route("/reviews", reviews_endpoint, methods=["GET", "POST"]))

    if config_socket is not None:
        routes.extend([
            Route("/config", config_page, methods=["GET", "POST"]),
            Route("/api/config", config_api, name="read", methods=["GET"]),
            Route("/api/config/schema", config_api, name="schema", methods=["GET"]),
            Route("/api/config/status", config_api, name="status", methods=["GET"]),
            Route("/api/config/conversation", config_api, name="conversation", methods=["GET", "POST"]),
            Route("/api/config/save", config_api, name="save", methods=["POST"]),
            Route("/api/config/apply", config_api, name="apply", methods=["POST"]),
        ])

    if webhook_secret and inbox_dir is not None:
        routes.append(
            Route(
                "/hooks/github",
                review_webhook(
                    Path(inbox_dir),
                    webhook_secret,
                    meta_dir=Path(meta_dir) if meta_dir is not None else None,
                ),
                methods=["POST"],
            )
        )

    if dashboard_app.autoresearch_enabled:
        routes.extend(
            [
                Route("/autoresearch", dashboard_endpoint, methods=["GET"]),
                Route("/autoresearch/new", dashboard_endpoint, methods=["GET", "POST"]),
                Route("/autoresearch/{job_id:str}", dashboard_endpoint, methods=["GET"]),
                Route("/autoresearch/{job_id:str}/cancel", dashboard_endpoint, methods=["POST"]),
                Route("/autoresearch/{job_id:str}/retry", dashboard_endpoint, methods=["POST"]),
                Route("/api/autoresearch/jobs", dashboard_endpoint, methods=["GET", "POST"]),
                Route("/api/autoresearch/jobs/{job_id:str}", dashboard_endpoint, methods=["GET"]),
                Route("/api/autoresearch/jobs/{job_id:str}/cancel", dashboard_endpoint, methods=["POST"]),
                Route("/api/autoresearch/jobs/{job_id:str}/retry", dashboard_endpoint, methods=["POST"]),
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
        if inbox_dir is not None:
            publish_dashboard_url(inbox_dir, public_url)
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


_WEB_DIRS = {
    "logs": "logs",
    "public_state": "public-state",
    "state": "autoresearch-state",
    "meta": "meta",
    "inbox": "inbox",
    "mcp_auth": "mcp-auth",
}


def _web_paths(args: argparse.Namespace) -> dict[str, Path | None]:
    paths = {name: getattr(args, name) for name in _WEB_DIRS}
    if args.web_dir is None:
        if paths["logs"] is None:
            raise ValueError("Specify --web-dir for the full dashboard or --logs for explicit paths")
        return paths

    # Older Nori scripts pass the complete set explicitly. Never silently turn
    # a limited set of paths into access to additional data or a writable inbox.
    explicit = any(path is not None for path in paths.values())
    for name, directory in _WEB_DIRS.items():
        path = args.web_dir / directory
        if explicit and paths[name] != path:
            flag = name.replace("_", "-")
            raise ValueError(f"Expected --{flag} {path} for the full dashboard. Check the deployment script.")
        access = os.R_OK | os.X_OK
        if name in {"inbox", "mcp_auth"}:
            access |= os.W_OK
        if path.is_symlink() or not path.is_dir() or not os.access(path, access):
            raise ValueError(f"Missing or inaccessible dashboard directory {path}. Check the volume mounts.")
        paths[name] = path
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--web-dir", type=Path, default=os.environ.get("ARONDIR_WEB_DIR") or None,
        help="Full dashboard directory with all six subdirectories (default: ARONDIR_WEB_DIR)",
    )
    for name in _WEB_DIRS:
        parser.add_argument("--" + name.replace("_", "-"), type=Path)
    parser.add_argument("--config-socket", type=Path, default=os.environ.get("ARONDIR_CONFIG_SOCKET") or None)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--mcp-enabled", action="store_true", default=None)
    parser.add_argument("--public-url", default=None,
                        help="Dashboard origin for email links and OAuth (default: ARONDIR_MCP_PUBLIC_URL)")
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        help="Allowed Host header hostname for mutating dashboard routes (repeatable; defaults to loopback when --bind is loopback)",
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
        paths = _web_paths(args)
        app = create_app(
            logs_dir=paths["logs"],
            public_state_dir=paths["public_state"],
            state_dir=paths["state"],
            meta_dir=paths["meta"],
            inbox_dir=paths["inbox"],
            mcp_auth_dir=paths["mcp_auth"],
            mcp_enabled=mcp_enabled,
            public_url=public_url,
            admin_password=admin_password,
            config_socket=args.config_socket,
            config_trust_proxy=_parse_bool_env(os.environ.get("ARONDIR_CONFIG_TRUST_PROXY")),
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
