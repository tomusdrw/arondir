import base64
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from arondir import ui


def _write_capabilities(public_state_dir: Path, **overrides) -> None:
    public_state_dir.mkdir(parents=True, exist_ok=True)
    caps = {
        "schema_version": 1,
        "allowed_repos": ["acme/app"],
        "supported_job_types": ["implementation", "pr_review", "pr_maintenance"],
        "allow_auto_merge": True,
        "auto_merge_require_checks": True,
        "allow_pr_maintenance": True,
        "merge_check_settle_seconds": 60,
        "allowed_merge_methods": ["squash", "merge", "rebase"],
        "default_merge_method": "squash",
        "max_scopes": ["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
        "worker_busy": False,
        "worker_ready": True,
    }
    caps.update(overrides)
    (public_state_dir / "capabilities.json").write_text(json.dumps(caps), encoding="utf-8")


def _extract_input_value(html_text: str, name: str) -> str:
    patterns = [
        rf'<input[^>]*name="{re.escape(name)}"[^>]*value="([^"]*)"',
        rf'<input[^>]*value="([^"]*)"[^>]*name="{re.escape(name)}"',
    ]
    for pattern in patterns:
        match = re.search(pattern, html_text)
        if match:
            return match.group(1)
    raise AssertionError(f"Could not find input name={name!r} in HTML:\n{html_text}")


def _parse_mcp_response(resp) -> dict:
    content_type = resp.headers.get("content-type", "")
    if "application/json" in content_type:
        return resp.json()
    messages = []
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            raw = line[len("data:"):].strip()
            if raw:
                messages.append(json.loads(raw))
    assert messages, f"Expected JSON-RPC payload in SSE response, got:\n{resp.text}"
    return messages[-1]


def _mcp_headers(token: str, session_id: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if session_id:
        headers["mcp-session-id"] = session_id
    return headers


def _mcp_initialize(client: TestClient, token: str) -> str:
    init_resp = client.post(
        "/mcp",
        headers=_mcp_headers(token),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        },
    )
    assert init_resp.status_code == 200, init_resp.text
    payload = _parse_mcp_response(init_resp)
    assert "result" in payload
    session_id = init_resp.headers.get("mcp-session-id")
    assert session_id

    notif_resp = client.post(
        "/mcp",
        headers=_mcp_headers(token, session_id),
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notif_resp.status_code in (200, 202), notif_resp.text
    return session_id


def _mcp_call_tool(client: TestClient, token: str, session_id: str, req_id: int, name: str, arguments: dict) -> dict:
    resp = client.post(
        "/mcp",
        headers=_mcp_headers(token, session_id),
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    payload = _parse_mcp_response(resp)
    assert "result" in payload, payload
    result = payload["result"]
    assert not result.get("isError", False), result
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    content = result.get("content", [])
    assert content and content[0]["type"] == "text"
    return json.loads(content[0]["text"])


def _pkce_pair() -> tuple[str, str]:
    verifier = "test-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _register_client(client: TestClient, redirect_uri: str = "http://127.0.0.1:43210/callback") -> dict:
    resp = client.post(
        "/register",
        json={
            "client_name": "Test MCP Client",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_dashboard_routes_and_healthz_preserved(tmp_path):
    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    run_id = "a" * 32
    (logs_dir / f"run-{run_id}.jsonl").write_text(
        json.dumps({"command": "run", "event": "run.finished", "repo": "acme/app", "stage": "done", "success": True})
        + "\n",
        encoding="utf-8",
    )

    app = create_app(logs_dir=logs_dir, mcp_enabled=False)
    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"ok": True}

        index = client.get("/")
        assert index.status_code == 200
        assert "acme/app" in index.text
        assert index.headers.get("cache-control") == "no-store"
        assert "default-src 'none'" in index.headers.get("content-security-policy", "")
        assert "frame-ancestors 'none'" in index.headers.get("content-security-policy", "")
        assert "/mcp/sessions" not in index.text

        run_page = client.get(f"/runs/{run_id}")
        assert run_page.status_code == 200
        assert run_id in run_page.text
        assert run_page.headers.get("cache-control") == "no-store"
        assert "default-src 'none'" in run_page.headers.get("content-security-policy", "")

        missing = client.get("/runs/" + ("b" * 32))
        assert missing.status_code == 404

        logo = client.get("/logo.png")
        assert logo.status_code == 200
        assert logo.headers["content-type"].startswith("image/png")
        assert logo.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_dashboard_links_to_mcp_connection_guide_with_public_endpoint(tmp_path):
    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_capabilities(tmp_path / "public-state")
    mcp_app = create_app(
        logs_dir=logs_dir,
        public_state_dir=tmp_path / "public-state",
        inbox_dir=tmp_path / "inbox",
        mcp_auth_dir=tmp_path / "mcp-auth",
        mcp_enabled=True,
        public_url="https://arondir.example.ts.net/",
    )
    with TestClient(mcp_app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert 'href="/mcp/sessions"' in index.text

        # A proxy can serve the dashboard under a different host than the MCP endpoint.
        endpoint = client.get("/.well-known/oauth-protected-resource/mcp").json()["resource"]
        assert endpoint == "https://arondir.example.ts.net/mcp"
        sessions = client.get("/mcp/sessions")
        assert sessions.status_code == 200
        assert "Streamable HTTP" in sessions.text
        assert f">{endpoint}</code>" in sessions.text
        assert f"codex mcp add arondir --url {endpoint}" in sessions.text
        assert "OAuth" in sessions.text
        assert "arondir_capabilities" in sessions.text
        assert "Authorization: Bearer" in sessions.text


@pytest.mark.parametrize(
    ("fields", "ttl"),
    [
        ({}, 12 * 3600),
        ({"remember": "0"}, 12 * 3600),
        ({"remember": "1"}, 30 * 24 * 3600),
    ],
)
def test_admin_session_lifetime(tmp_path, monkeypatch, fields, ttl):
    from arondir import web

    # Advance only the server clock so the client still presents the expired cookie.
    now = 1_800_000_000
    monkeypatch.setattr(web, "time", SimpleNamespace(time=lambda: now))
    app = web.create_app(logs_dir=tmp_path, admin_password="secret")
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        login = client.post("/login", data={"password": "secret", **fields})
        assert login.status_code == 303
        assert f"Max-Age={ttl};" in login.headers["set-cookie"]

        now += ttl - 1
        assert client.get("/").status_code == 200
        now += 1
        expired = client.get("/")
        assert expired.status_code == 303
        assert expired.headers["location"] == "/login?next=%2F"


def test_admin_password_gates_browser_routes_not_healthz_or_mcp_metadata(tmp_path):
    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    run_id = "a" * 32
    (logs_dir / f"run-{run_id}.jsonl").write_text(
        json.dumps({"command": "run", "event": "run.finished", "repo": "acme/private"}) + "\n",
        encoding="utf-8",
    )
    _write_capabilities(tmp_path / "public-state")

    app = create_app(
        logs_dir=logs_dir,
        public_state_dir=tmp_path / "public-state",
        inbox_dir=tmp_path / "inbox",
        mcp_auth_dir=tmp_path / "mcp-auth",
        mcp_enabled=True,
        public_url="https://arondir.example.ts.net",
        admin_password="secret",
    )

    with TestClient(app, base_url="https://arondir.example.ts.net") as client:
        # Browser routes redirect to /login.
        for path in ("/", "/monitoring", f"/runs/{run_id}"):
            for method in ("GET", "HEAD"):
                response = client.request(method, path, follow_redirects=False)
                assert response.status_code == 303
                location = urlsplit(response.headers["location"])
                assert location.path == "/login"
                assert parse_qs(location.query) == {"next": [path]}
                assert "acme/private" not in response.text

        r_sessions = client.get("/mcp/sessions", follow_redirects=False)
        assert r_sessions.status_code in (302, 303)
        assert r_sessions.headers["location"].startswith("/login")

        r_consent = client.get("/oauth/consent?request=abc", follow_redirects=False)
        assert r_consent.status_code in (302, 303)
        assert r_consent.headers["location"].startswith("/login")

        # Non-browser / OAuth / MCP endpoints MUST NOT redirect to /login.
        health = client.get("/healthz", follow_redirects=False)
        assert health.status_code == 200
        assert health.json() == {"ok": True}

        meta = client.get("/.well-known/oauth-authorization-server", follow_redirects=False)
        assert meta.status_code == 200
        assert meta.json()["issuer"].rstrip("/") == "https://arondir.example.ts.net"

        pr_meta = client.get("/.well-known/oauth-protected-resource", follow_redirects=False)
        assert pr_meta.status_code == 200

        pr_mcp_meta = client.get("/.well-known/oauth-protected-resource/mcp", follow_redirects=False)
        assert pr_mcp_meta.status_code == 200

        mcp_unauth = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            follow_redirects=False,
        )
        assert mcp_unauth.status_code == 401
        assert "www-authenticate" in {k.lower() for k in mcp_unauth.headers}

        # A failed login preserves the choice without issuing a session.
        bad_login = client.post(
            "/login", data={"password": "wrong", "next": "/mcp/sessions", "remember": "1"}, follow_redirects=False,
        )
        assert bad_login.status_code == 401
        assert "set-cookie" not in bad_login.headers
        assert 'name="remember" value="1" checked' in bad_login.text

        # Open redirect in next is rejected (falls back to "/").
        good_open = client.post(
            "/login",
            data={"password": "secret", "next": "//evil.example/steal"},
            follow_redirects=False,
        )
        assert good_open.status_code in (302, 303)
        assert good_open.headers["location"] == "/"
        set_cookie = good_open.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie
        assert "samesite=lax" in set_cookie
        assert "secure" in set_cookie

        # Authenticated session can access protected browser routes without redirect.
        for path in ("/", f"/runs/{run_id}"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 200
            assert "acme/private" in response.text
        assert client.get("/mcp/sessions", follow_redirects=False).status_code == 200

        # Logout rejects missing, forged, non-ASCII, or oversized payloads without clearing session.
        assert client.post("/logout", follow_redirects=False).status_code == 403
        assert client.post("/logout", data={"logout_csrf": "forged"}, follow_redirects=False).status_code == 403
        assert client.post("/logout", data={"logout_csrf": "café"}, follow_redirects=False).status_code == 403
        assert client.post("/logout", data={"logout_csrf": "a" * 70000}, follow_redirects=False).status_code == 413
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200
        logout_csrf = _extract_input_value(home.text, "logout_csrf")

        # Valid CSRF token logs out and clears session cookie.
        out = client.post("/logout", data={"logout_csrf": logout_csrf}, follow_redirects=False)
        assert out.status_code in (302, 303)
        assert client.get("/", follow_redirects=False).status_code in (302, 303)


def test_full_oauth_pkce_consent_and_streamable_http_mcp_call(tmp_path):
    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    inbox_dir = tmp_path / "inbox"
    public_state_dir = tmp_path / "public-state"
    mcp_auth_dir = tmp_path / "mcp-auth"
    _write_capabilities(public_state_dir, allow_auto_merge=True)

    app = create_app(
        logs_dir=logs_dir,
        public_state_dir=public_state_dir,
        inbox_dir=inbox_dir,
        mcp_auth_dir=mcp_auth_dir,
        mcp_enabled=True,
        public_url="https://arondir.example.ts.net",
    )

    with TestClient(app, base_url="https://arondir.example.ts.net") as client:
        redirect_uri = "http://127.0.0.1:43210/callback"
        reg = _register_client(client, redirect_uri=redirect_uri)
        client_id = reg["client_id"]
        client_secret = reg.get("client_secret")

        verifier, challenge = _pkce_pair()
        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "xyz-state",
                "scope": "jobs:read jobs:submit jobs:merge",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302, auth_resp.text
        consent_location = auth_resp.headers["location"]
        assert consent_location.startswith("/oauth/consent?request=")

        consent_page = client.get(consent_location)
        assert consent_page.status_code == 200
        # Consent POST redirects 303 to an external OAuth redirect_uri; CSP must not emit form-action 'self'.
        assert "form-action" not in consent_page.headers.get("content-security-policy", "").lower()
        assert "Test MCP Client" in consent_page.text
        assert redirect_uri in consent_page.text

        # Verify jobs:merge checkbox is present, unchecked by default, and marked high-privilege.
        merge_input = re.search(r'<input[^>]*value="jobs:merge"[^>]*>', consent_page.text)
        assert merge_input is not None, consent_page.text
        assert "checked" not in merge_input.group(0).lower()
        assert "high" in consent_page.text.lower() or "privilege" in consent_page.text.lower()

        request_id = _extract_input_value(consent_page.text, "request_id")
        csrf_token = _extract_input_value(consent_page.text, "csrf_token")

        approve_resp = client.post(
            "/oauth/consent",
            data={
                "request_id": request_id,
                "csrf_token": csrf_token,
                "action": "approve",
                "scopes": ["jobs:read", "jobs:submit"],
            },
            follow_redirects=False,
        )
        assert approve_resp.status_code in (302, 303), approve_resp.text
        callback_url = urlsplit(approve_resp.headers["location"])
        assert f"{callback_url.scheme}://{callback_url.netloc}{callback_url.path}" == redirect_uri
        qs = parse_qs(callback_url.query)
        assert qs["state"] == ["xyz-state"]
        auth_code = qs["code"][0]

        token_data = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        }
        if client_secret:
            token_data["client_secret"] = client_secret
        token_resp = client.post("/token", data=token_data)
        assert token_resp.status_code == 200, token_resp.text
        access_token = token_resp.json()["access_token"]
        assert access_token

        session_id = _mcp_initialize(client, access_token)
        caps = _mcp_call_tool(client, access_token, session_id, 2, "arondir_capabilities", {})
        assert caps["scopes"] == ["jobs:read", "jobs:submit"]
        assert caps["allowed_repos"] == ["acme/app"]
        assert caps["auto_merge_available"] is False

        submitted = _mcp_call_tool(
            client,
            access_token,
            session_id,
            3,
            "submit_implementation",
            {"target_repo": "acme/app", "spec": "# Build feature X\nAdd tests.", "title": "Feature X"},
        )
        assert submitted["status"] == "queued"
        pending_files = list((inbox_dir / "pending").glob("*.json"))
        assert len(pending_files) == 1
        envelope = json.loads(pending_files[0].read_text(encoding="utf-8"))
        assert envelope["job_id"] == submitted["job_id"]
        assert envelope["payload"]["target_repo"] == "acme/app"


def test_consent_post_rejects_missing_or_invalid_csrf(tmp_path):
    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    public_state_dir = tmp_path / "public-state"
    mcp_auth_dir = tmp_path / "mcp-auth"
    _write_capabilities(public_state_dir, allow_auto_merge=False)

    app = create_app(
        logs_dir=logs_dir,
        public_state_dir=public_state_dir,
        inbox_dir=tmp_path / "inbox",
        mcp_auth_dir=mcp_auth_dir,
        mcp_enabled=True,
        public_url="https://arondir.example.ts.net",
    )

    with TestClient(app, base_url="https://arondir.example.ts.net") as client:
        redirect_uri = "http://127.0.0.1:43210/callback"
        reg = _register_client(client, redirect_uri=redirect_uri)
        _, challenge = _pkce_pair()
        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "csrf-test",
                "scope": "jobs:read jobs:merge",
            },
            follow_redirects=False,
        )
        consent_url = auth_resp.headers["location"]
        consent_page = client.get(consent_url)
        assert consent_page.status_code == 200
        request_id = _extract_input_value(consent_page.text, "request_id")

        # When allow_auto_merge=False, jobs:merge checkbox must be disabled or omitted.
        merge_input = re.search(r'<input[^>]*value="jobs:merge"[^>]*>', consent_page.text)
        if merge_input is not None:
            assert "disabled" in merge_input.group(0).lower()
            assert "checked" not in merge_input.group(0).lower()

        # Missing CSRF token is rejected.
        missing_csrf = client.post(
            "/oauth/consent",
            data={"request_id": request_id, "action": "approve", "scopes": ["jobs:read"]},
            follow_redirects=False,
        )
        assert missing_csrf.status_code in (400, 403)
        auth_db = mcp_auth_dir / "auth.db"
        with sqlite3.connect(auth_db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM auth_codes").fetchone()[0] == 0

        # Invalid CSRF token is rejected.
        bad_csrf = client.post(
            "/oauth/consent",
            data={
                "request_id": request_id,
                "csrf_token": "not-the-real-token",
                "action": "approve",
                "scopes": ["jobs:read"],
            },
            follow_redirects=False,
        )
        assert bad_csrf.status_code in (400, 403)
        with sqlite3.connect(auth_db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM auth_codes").fetchone()[0] == 0

        # Deny with valid CSRF redirects back with access_denied and issues no code.
        valid_csrf = _extract_input_value(consent_page.text, "csrf_token")
        denied = client.post(
            "/oauth/consent",
            data={
                "request_id": request_id,
                "csrf_token": valid_csrf,
                "action": "deny",
            },
            follow_redirects=False,
        )
        assert denied.status_code in (302, 303)
        qs = parse_qs(urlsplit(denied.headers["location"]).query)
        assert qs["error"] == ["access_denied"]
        assert qs["state"] == ["csrf-test"]
        assert "code" not in qs


def test_consent_with_admin_login_redirect_and_repo_restriction(tmp_path):
    from starlette.middleware.base import BaseHTTPMiddleware

    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    public_state_dir = tmp_path / "public-state"
    _write_capabilities(public_state_dir, allowed_repos=["acme/app", "acme/other"])

    app = create_app(
        logs_dir=logs_dir,
        public_state_dir=public_state_dir,
        inbox_dir=tmp_path / "inbox",
        mcp_auth_dir=tmp_path / "mcp-auth",
        mcp_enabled=True,
        public_url="https://arondir.example.ts.net",
        admin_password="secret",
    )
    assert all(m.cls is not BaseHTTPMiddleware for m in app.user_middleware)

    with TestClient(app, base_url="https://arondir.example.ts.net") as client:
        redirect_uri = "http://127.0.0.1:43210/callback"
        # /register is never gated by admin_password.
        reg = _register_client(client, redirect_uri=redirect_uri)
        verifier, challenge = _pkce_pair()
        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "login-next",
                "scope": "jobs:read",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302
        consent_url = auth_resp.headers["location"]

        # Unauthenticated browser hitting /oauth/consent redirects to /login?next=...
        unauth = client.get(consent_url, follow_redirects=False)
        assert unauth.status_code == 303
        assert unauth.headers["location"].startswith("/login?next=")

        login_page = client.get(unauth.headers["location"])
        assert login_page.status_code == 200
        next_val = _extract_input_value(login_page.text, "next")
        assert next_val == consent_url

        # Logging in redirects straight back to the consent page.
        logged_in = client.post(
            "/login",
            data={"password": "secret", "next": next_val},
            follow_redirects=False,
        )
        assert logged_in.status_code == 303
        assert logged_in.headers["location"] == consent_url

        consent_page = client.get(consent_url)
        assert consent_page.status_code == 200
        request_id = _extract_input_value(consent_page.text, "request_id")
        csrf_token = _extract_input_value(consent_page.text, "csrf_token")

        approve = client.post(
            "/oauth/consent",
            data={
                "request_id": request_id,
                "csrf_token": csrf_token,
                "action": "approve",
                "scopes": ["jobs:read"],
                "repos": ["acme/app"],
            },
            follow_redirects=False,
        )
        assert approve.status_code == 303
        code = parse_qs(urlsplit(approve.headers["location"]).query)["code"][0]

        # /token and /revoke work without any browser admin cookie.
        client.cookies.clear()
        token_data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": reg["client_id"],
            "code_verifier": verifier,
        }
        if reg.get("client_secret"):
            token_data["client_secret"] = reg["client_secret"]
        tok = client.post("/token", data=token_data)
        assert tok.status_code == 200, tok.text
        access_token = tok.json()["access_token"]

        sid = _mcp_initialize(client, access_token)
        caps = _mcp_call_tool(client, access_token, sid, 2, "arondir_capabilities", {})
        assert caps["allowed_repos"] == ["acme/app"]

        revoke_data = {"token": access_token, "client_id": reg["client_id"]}
        if reg.get("client_secret"):
            revoke_data["client_secret"] = reg["client_secret"]
        rev = client.post("/revoke", data=revoke_data)
        assert rev.status_code == 200, rev.text

        after_rev = client.post(
            "/mcp",
            headers=_mcp_headers(access_token, sid),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "arondir_capabilities", "arguments": {}},
            },
        )
        assert after_rev.status_code == 401


def test_sessions_ui_creates_and_revokes_static_token(tmp_path):
    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    public_state_dir = tmp_path / "public-state"
    mcp_auth_dir = tmp_path / "mcp-auth"
    _write_capabilities(public_state_dir, allow_auto_merge=False)

    app = create_app(
        logs_dir=logs_dir,
        public_state_dir=public_state_dir,
        inbox_dir=tmp_path / "inbox",
        mcp_auth_dir=mcp_auth_dir,
        mcp_enabled=True,
        public_url="https://arondir.example.ts.net",
    )

    with TestClient(app, base_url="https://arondir.example.ts.net") as client:
        page = client.get("/mcp/sessions")
        assert page.status_code == 200
        csrf_token = _extract_input_value(page.text, "csrf_token")

        # Reject missing CSRF.
        no_csrf = client.post(
            "/mcp/sessions",
            data={"action": "create", "label": "NoCSRF", "scopes": ["jobs:read"]},
            follow_redirects=False,
        )
        assert no_csrf.status_code in (400, 403)

        # Create static token.
        created = client.post(
            "/mcp/sessions",
            data={
                "action": "create",
                "csrf_token": csrf_token,
                "label": "CLI Helper",
                "scopes": ["jobs:read", "jobs:submit"],
            },
        )
        assert created.status_code == 200
        token_match = re.search(r"arondir_[A-Za-z0-9_-]{20,}", created.text)
        assert token_match is not None, created.text
        static_token = token_match.group(0)

        sid_match = re.search(r"sess-[A-Za-z0-9_-]{10,}", created.text)
        assert sid_match is not None, created.text
        session_id_val = sid_match.group(0)

        # Static token works against Streamable HTTP /mcp.
        mcp_sid = _mcp_initialize(client, static_token)
        caps = _mcp_call_tool(client, static_token, mcp_sid, 2, "arondir_capabilities", {})
        assert caps["session_id"] == session_id_val
        assert caps["scopes"] == ["jobs:read", "jobs:submit"]

        # A scoped HTTP client can turn a file into a job without a dashboard login.
        draft = _mcp_call_tool(client, static_token, mcp_sid, 3, "start_conversation", {
            "job_type": "implementation", "spec": "---\ntarget_repo: acme/app\n---\n# Add export",
        })
        ref = {"conversation_id": draft["conversation_id"], "revision": draft["revision"]}
        result = _mcp_call_tool(client, static_token, mcp_sid, 4, "submit_conversation", ref)
        assert _mcp_call_tool(client, static_token, mcp_sid, 5, "get_job", {
            "job_id": result["job_id"],
        })["status"] == "queued"
        assert client.get("/chat/" + ref["conversation_id"]).status_code == 404
        # Opening a draft form in another tab must preserve the session revocation form.
        chat_form = client.get("/chat")
        assert "arondir_csrf" in chat_form.cookies

        # Revoke session via UI.
        revoke_csrf = _extract_input_value(created.text, "csrf_token")
        revoked = client.post(
            "/mcp/sessions",
            data={
                "action": "revoke",
                "csrf_token": revoke_csrf,
                "session_id": session_id_val,
            },
        )
        assert revoked.status_code == 200
        assert "Session revoked." in revoked.text and 'role="status"' in revoked.text

        # /mcp immediately rejects revoked token with 401.
        rejected = client.post(
            "/mcp",
            headers=_mcp_headers(static_token),
            json={"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}},
        )
        assert rejected.status_code == 401


@pytest.mark.parametrize("source", ["image", "nori", "local", "legacy-command"])
def test_web_directory_serves_one_complete_dashboard(tmp_path, monkeypatch, source):
    from arondir import dashboard, web

    for subdir in ("logs", "public-state", "autoresearch-state", "meta", "inbox", "mcp-auth"):
        (tmp_path / subdir).mkdir()
    module = dashboard if source == "legacy-command" else web
    argv = [module.__name__]
    if source in {"local", "legacy-command"}:
        argv.extend(["--web-dir", str(tmp_path)])
    else:
        monkeypatch.setenv("ARONDIR_WEB_DIR", str(tmp_path))
    if source == "nori":
        # Existing installations pass paths explicitly so older images can still be rolled back.
        argv.extend([
            "--logs", str(tmp_path / "logs"), "--public-state", str(tmp_path / "public-state"),
            "--state", str(tmp_path / "autoresearch-state"), "--meta", str(tmp_path / "meta"),
            "--inbox", str(tmp_path / "inbox"), "--mcp-auth", str(tmp_path / "mcp-auth"),
        ])
    monkeypatch.setattr("sys.argv", argv)
    apps = []
    monkeypatch.setattr(web.uvicorn, "run", lambda app, **kwargs: apps.append(app))
    module.main()
    with TestClient(apps[0]) as client:
        assert client.get("/healthz").json() == {"ok": True}
        for path in ("/", "/reviews", "/autoresearch"):
            page = client.get(path)
            assert page.status_code == 200
            assert 'href="/reviews"' in page.text and 'href="/autoresearch"' in page.text
            assert 'href="/mcp/sessions"' not in page.text
        # An empty install has no worker policy or enabled research metadata yet.
        assert 'id="task-picker"' not in client.get("/autoresearch").text
        (tmp_path / "meta/allowed-repos.json").write_text(json.dumps({"enabled": True, "allowed_repos": ["acme/app"]}))
        assert 'href="/autoresearch/new"' in client.get("/autoresearch").text
        assert 'action="/autoresearch/new"' in client.get("/autoresearch/new").text
        assert client.get("/api/autoresearch/jobs").status_code == 200
        assert client.get("/mcp/sessions").status_code == 404


@pytest.mark.parametrize("problem", ["legacy-logs-only", "partial", "missing", "symlink"])
def test_web_image_rejects_incomplete_deployment_before_startup(tmp_path, monkeypatch, capsys, problem):
    from arondir import dashboard, web

    for subdir in ("logs", "public-state", "meta", "inbox", "mcp-auth"):
        (tmp_path / subdir).mkdir()
    argv = ["arondir.dashboard"]
    if problem == "legacy-logs-only":
        argv.extend(["--logs", "/logs"])
    if problem == "partial":
        (tmp_path / "autoresearch-state").mkdir()
        argv.extend(["--logs", str(tmp_path / "logs")])
    if problem == "symlink":
        (tmp_path / "autoresearch-state").symlink_to(tmp_path / "logs")
    monkeypatch.setenv("ARONDIR_WEB_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr(web.uvicorn, "run", lambda *a, **k: pytest.fail("partial panel started"))
    with pytest.raises(SystemExit) as exc:
        dashboard.main()
    assert exc.value.code == 2
    expected = {"legacy-logs-only": "--logs", "partial": "--public-state"}.get(problem, "autoresearch-state")
    assert expected in capsys.readouterr().err.split("error:")[-1]


def test_cli_main_reads_env_and_disables_proxy_headers(tmp_path, monkeypatch):
    from arondir import web

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_capabilities(tmp_path / "public-state")

    captured = {}

    def fake_uvicorn_run(app, **kwargs):
        captured["app"] = app
        captured["kwargs"] = kwargs

    monkeypatch.setattr(web.uvicorn, "run", fake_uvicorn_run)
    monkeypatch.setenv("ARONDIR_MCP_ENABLED", "true")
    monkeypatch.setenv("ARONDIR_MCP_PUBLIC_URL", "https://arondir.example.ts.net")
    monkeypatch.setenv("ARONDIR_ADMIN_PASSWORD", "pw-123")
    monkeypatch.setattr(
        "sys.argv",
        [
            "arondir.web",
            "--logs",
            str(logs_dir),
            "--public-state",
            str(tmp_path / "public-state"),
            "--inbox",
            str(tmp_path / "inbox"),
            "--mcp-auth",
            str(tmp_path / "mcp-auth"),
            "--bind",
            "0.0.0.0",
            "--port",
            "8765",
        ],
    )

    web.main()
    assert captured["kwargs"]["host"] == "0.0.0.0"
    assert captured["kwargs"]["port"] == 8765
    assert captured["kwargs"]["proxy_headers"] is False
    with TestClient(captured["app"]) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/.well-known/oauth-authorization-server").status_code == 200
        assert client.get("/", follow_redirects=False).status_code in (302, 303)


def test_end_to_end_http_mcp_to_worker_and_logs_back(tmp_path):
    """Full vertical slice: OAuth consent -> Streamable HTTP /mcp handoff_pr -> Store + cli.process_job + Workflow auto-merge -> get_job + get_job_logs."""
    from arondir import cli
    from arondir.coordination import Store, WORK_TYPES
    from arondir.inbox import InboxWorker
    from arondir.telemetry import Alerts, Trace
    from arondir.web import create_app
    from arondir.workflow import Workflow

    data_dir = tmp_path / "state"
    data_dir.mkdir(mode=0o700)
    worker_inbox = InboxWorker(data_dir)
    worker_inbox.ensure_dirs()

    config = {
        "data_dir": str(data_dir),
        "owner": "worker-bot",
        "specs_url": "",
        "specs_branch": "main",
        "allowed_repos": ["acme/app"],
        "endpoints": {"default": {"url": "http://127.0.0.1:8000/v1"}},
        "models": {"default": {"endpoint": "default", "model": "test-model", "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": 60,
        "retention_days": 7,
        "scan_limit": 20,
        "project_cache_limit_mib": 1024,
        "auto_prepare": False,
        "checks": {"*": ["true"]},
        "email": {"enabled": False},
        "mcp": {
            "enabled": True,
            "allow_auto_merge": True,
            "auto_merge_require_checks": True,
            "merge_check_settle_seconds": 0,
            "allow_pr_maintenance": True,
            "default_merge_method": "squash",
            "allowed_merge_methods": ["squash", "merge", "rebase"],
            "max_scopes": ["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
            "monitor_interval_seconds": 60,
        },
    }
    worker_inbox.write_capabilities(config, sorted(WORK_TYPES), worker_busy=False)

    app = create_app(
        logs_dir=data_dir / "logs",
        public_state_dir=data_dir / "public-state",
        inbox_dir=data_dir / "inbox",
        mcp_auth_dir=data_dir / "mcp-auth",
        mcp_enabled=True,
        public_url="https://arondir.tailnet.ts.net",
    )

    head_sha = "a" * 40
    base_sha = "b" * 40

    class _FakeE2EGitHub:
        def __init__(self):
            self.merged_at = None
            self.merge_calls = []

        def login(self):
            return "worker-bot"

        def pull(self, repo, number):
            return {
                "html_url": f"https://github.com/{repo}/pull/{number}",
                "state": "closed" if self.merged_at else "open",
                "draft": False,
                "merged": bool(self.merged_at),
                "merged_at": self.merged_at,
                "mergeable": True,
                "labels": [],
                "user": {"login": "alice"},
                "head": {"ref": "feature/e2e", "sha": head_sha, "repo": {"full_name": repo}},
                "base": {"ref": "main", "sha": base_sha, "repo": {"full_name": repo}},
            }

        def checks(self, repo, sha):
            return [{"name": "ci", "status": "completed", "conclusion": "success"}]

        def required_checks(self, repo, number):
            return ["ci"]

        def decision(self, repo, number):
            return {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}

        def reviews(self, repo, number):
            return []

        def review_comments(self, repo, number):
            return []

        def review_threads(self, repo, number):
            return []

        def comments(self, repo, number):
            return [{"id": 101, "body": "Pre-handoff author note", "user": {"login": "alice"}, "author_association": "OWNER"}]

        def merge_pull(self, repo, number, *, sha, method="squash"):
            self.merge_calls.append((repo, number, sha, method))
            self.merged_at = "2026-12-11T12:00:00Z"
            return {"merged": True, "sha": sha}

    with TestClient(app, base_url="https://arondir.tailnet.ts.net") as client:
        # 1. Dynamic client registration + OAuth 2.1 PKCE consent granting jobs:merge.
        redirect_uri = "http://127.0.0.1:49999/cb"
        reg = client.post(
            "/register",
            json={
                "client_name": "E2E Agent",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg.status_code == 201
        client_id = reg.json()["client_id"]
        verifier = "e2e-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "e2e-state",
                "scope": "jobs:read jobs:submit jobs:steer jobs:merge",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302
        consent = client.get(auth_resp.headers["location"])
        assert consent.status_code == 200
        approve = client.post(
            "/oauth/consent",
            data={
                "request_id": _extract_input_value(consent.text, "request_id"),
                "csrf_token": _extract_input_value(consent.text, "csrf_token"),
                "action": "approve",
                "scopes": ["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
            },
            follow_redirects=False,
        )
        assert approve.status_code in (302, 303)
        code = parse_qs(urlsplit(approve.headers["location"]).query)["code"][0]
        token_resp = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        assert token_resp.status_code == 200
        access_token = token_resp.json()["access_token"]

        # 2. Submit handoff_pr(auto_merge=True) over Streamable HTTP /mcp.
        mcp_sid = _mcp_initialize(client, access_token)
        submitted = _mcp_call_tool(
            client,
            access_token,
            mcp_sid,
            2,
            "handoff_pr",
            {
                "pr_url": "https://github.com/acme/app/pull/55",
                "context": "Preserve public HTTP API.",
                "auto_merge": True,
                "merge_method": "squash",
            },
        )
        job_id = submitted["job_id"]
        assert submitted["status"] == "queued"

        # 3. Worker ingests inbox and runs cli.process_job -> Workflow._maintain -> guarded auto-merge.
        trace = Trace(data_dir, "run", 7, [])
        alerts = Alerts(data_dir, config["email"], trace)
        events = cli.QueueEvents(trace, alerts)
        store = Store(config, events)
        fake_gh = _FakeE2EGitHub()
        workflow = Workflow(config, None, events, github=fake_gh)

        job = store.next_job(inbox_only=True, eligible=workflow.eligible)
        assert job is not None
        assert job.mcp_id == job_id
        assert cli.process_job(job, workflow.run, trace, alerts) is True
        assert fake_gh.merge_calls == [("acme/app", 55, head_sha, "squash")]

        # 4. External agent reads back merged projection and worker trace logs over /mcp.
        fetched = _mcp_call_tool(client, access_token, mcp_sid, 3, "get_job", {"job_id": job_id})
        assert fetched["status"] == "completed"
        assert fetched["stage"] == "merged"
        assert fetched["pr_url"] == "https://github.com/acme/app/pull/55"
        assert fetched["branch"] == "feature/e2e"
        assert fetched["head_sha"] == head_sha

        logs = _mcp_call_tool(client, access_token, mcp_sid, 4, "get_job_logs", {"job_id": job_id, "tail": 50})
        event_names = [entry.get("event") for entry in logs["entries"]]
        assert "job.started" in event_names
        assert "job.finished" in event_names


def test_cookies_mark_secure_when_public_url_is_https_even_over_http_transport(tmp_path):
    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_capabilities(tmp_path / "public-state")

    https_app = create_app(
        logs_dir=logs_dir,
        public_state_dir=tmp_path / "public-state",
        inbox_dir=tmp_path / "inbox",
        mcp_auth_dir=tmp_path / "mcp-auth-https",
        mcp_enabled=True,
        public_url="https://arondir.example.ts.net",
        admin_password="secret",
    )
    # Simulate internal plain-HTTP hop behind a TLS-terminating proxy (proxy_headers=False).
    with TestClient(https_app, base_url="http://testserver") as http_client:
        login_resp = http_client.post(
            "/login",
            data={"password": "secret", "next": "/"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        assert "secure" in login_resp.headers.get("set-cookie", "").lower()

    https_open_app = create_app(
        logs_dir=logs_dir,
        public_state_dir=tmp_path / "public-state",
        inbox_dir=tmp_path / "inbox",
        mcp_auth_dir=tmp_path / "mcp-auth-https-open",
        mcp_enabled=True,
        public_url="https://arondir.example.ts.net",
    )
    with TestClient(https_open_app, base_url="http://testserver") as http_client:
        sessions_resp = http_client.get("/mcp/sessions")
        assert sessions_resp.status_code == 200
        assert "secure" in sessions_resp.headers.get("set-cookie", "").lower()

    http_app = create_app(
        logs_dir=logs_dir,
        public_state_dir=tmp_path / "public-state",
        inbox_dir=tmp_path / "inbox",
        mcp_auth_dir=tmp_path / "mcp-auth-http",
        mcp_enabled=True,
        public_url="http://127.0.0.1:8765",
        admin_password="secret",
    )
    with TestClient(http_app, base_url="http://testserver") as http_client:
        login_resp = http_client.post(
            "/login",
            data={"password": "secret", "next": "/"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        assert "secure" not in login_resp.headers.get("set-cookie", "").lower()


def test_unified_web_serves_autoresearch_ui_api_with_mcp_and_admin_auth(tmp_path):
    from arondir.autoresearch_store import write_meta
    from arondir.web import create_app

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    state_dir = tmp_path / "autoresearch-state"
    state_dir.mkdir()
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    write_meta(tmp_path, {"allowed_repos": ["acme/app"], "autoresearch": {"enabled": True}})
    _write_capabilities(tmp_path / "public-state")

    app = create_app(
        logs_dir=logs_dir,
        public_state_dir=tmp_path / "public-state",
        state_dir=state_dir,
        meta_dir=tmp_path / "meta",
        inbox_dir=inbox_dir,
        mcp_auth_dir=tmp_path / "mcp-auth",
        mcp_enabled=True,
        public_url="http://127.0.0.1:8765",
        admin_password="secret",
        allowed_hosts={"testserver"},
    )

    with TestClient(app, base_url="http://testserver") as client:
        # Public health/OAuth endpoints work without admin login; autoresearch HTML/API require admin login.
        assert client.get("/healthz").status_code == 200
        assert client.get("/.well-known/oauth-authorization-server").status_code == 200
        unauth_html = client.get("/autoresearch", follow_redirects=False)
        assert unauth_html.status_code == 303
        assert unauth_html.headers["location"] == "/login?next=%2Fautoresearch"
        unauth_api = client.get("/api/autoresearch/jobs", follow_redirects=False)
        assert unauth_api.status_code == 401
        assert unauth_api.json() == {"error": "Authentication required"}
        assert "location" not in unauth_api.headers

        # Log in as admin.
        login = client.post("/login", data={"password": "secret", "next": "/autoresearch"}, follow_redirects=False)
        assert login.status_code == 303

        # Dashboard navigation links all three sections.
        root_page = client.get("/")
        assert root_page.status_code == 200
        assert 'href="/autoresearch"' in root_page.text
        assert 'href="/mcp/sessions"' in root_page.text

        ar_page = client.get("/autoresearch")
        assert ar_page.status_code == 200
        assert 'href="/mcp/sessions"' in ar_page.text
        assert ar_page.headers["content-security-policy"] == (
            f"default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'; {ui.REFRESH_CSP}"
        )

        # JSON API creates, inspects, and cancels an autoresearch job through the unified web app.
        created = client.post(
            "/api/autoresearch/jobs",
            json={"repo": "acme/app", "goal": "Reduce memory footprint"},
            headers={"Origin": "http://testserver"},
        )
        assert created.status_code == 201
        job_id = created.json()["job_id"]
        assert (inbox_dir / f"job-{job_id}.json").is_file()

        listed = client.get("/api/autoresearch/jobs")
        assert listed.status_code == 200
        assert any(item["job_id"] == job_id for item in listed.json()["jobs"])

        cancelled = client.post(
            f"/api/autoresearch/jobs/{job_id}/cancel",
            json={},
            headers={"Origin": "http://testserver"},
        )
        assert cancelled.status_code == 202
        assert (inbox_dir / f"cancel-{job_id}.json").is_file()

        # DNS rebinding Host rejected by unified app's Host allowlist.
        rebind = client.post(
            "/api/autoresearch/jobs",
            json={"repo": "acme/app", "goal": "Rebind attempt"},
            headers={"Host": "evil.example", "Origin": "http://evil.example"},
        )
        assert rebind.status_code == 403
