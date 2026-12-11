"""Tests for MCP OAuth 2.1 provider, scoped sessions, static tokens, and revocation."""

from __future__ import annotations

import asyncio
import json
import stat
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.auth.provider import (
    AuthorizationParams,
    AuthorizeError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from arondir.inbox import is_session_revoked as inbox_is_session_revoked
from arondir.mcp_auth import (
    ACCESS_TOKEN_TTL_SECONDS,
    ArondirOAuthProvider,
    AuthStore,
    ConsentError,
    is_session_revoked,
)


def _make_client(client_id: str = "client-test-1") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        client_name="Claude Desktop",
        redirect_uris=[AnyUrl("http://127.0.0.1:43210/callback")],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
    )


def _all_text_under(directory: Path) -> str:
    chunks: list[str] = []
    for path in directory.rglob("*"):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


def test_oauth_pkce_consent_scope_narrowing_and_refresh_rotation(tmp_path: Path) -> None:
    mcp_auth_dir = tmp_path / "mcp-auth"
    store = AuthStore(mcp_auth_dir)
    provider = ArondirOAuthProvider(store)
    client = _make_client()

    asyncio.run(provider.register_client(client))
    loaded_client = asyncio.run(provider.get_client(client.client_id))
    assert loaded_client is not None
    assert loaded_client.client_id == client.client_id
    assert loaded_client.client_name == "Claude Desktop"

    params = AuthorizationParams(
        state="state-xyz-123",
        scopes=["jobs:read", "jobs:submit", "jobs:merge"],
        code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        redirect_uri=AnyUrl("http://127.0.0.1:43210/callback"),
        redirect_uri_provided_explicitly=True,
        resource="https://mcp.example.com/mcp",
    )
    consent_url = asyncio.run(provider.authorize(client, params))
    parsed_consent = urlparse(consent_url)
    assert parsed_consent.path == "/oauth/consent"
    request_id = parse_qs(parsed_consent.query)["request"][0]

    pending = provider.get_pending_consent(request_id)
    assert pending is not None
    assert pending["client_name"] == "Claude Desktop"
    assert pending["redirect_uri"] == "http://127.0.0.1:43210/callback"
    assert pending["requested_scopes"] == ["jobs:read", "jobs:submit", "jobs:merge"]
    assert pending["csrf_token"]

    # Approve with narrowed scopes (omitting jobs:merge) and repo restriction
    redirect_back = provider.approve_consent(
        request_id,
        csrf_token=pending["csrf_token"],
        selected_scopes=["jobs:read", "jobs:submit"],
        selected_repos=["org/repo-a"],
        max_scopes=["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
        allow_auto_merge=True,
    )
    parsed_cb = urlparse(redirect_back)
    cb_qs = parse_qs(parsed_cb.query)
    assert parsed_cb.scheme == "http"
    assert parsed_cb.netloc == "127.0.0.1:43210"
    assert parsed_cb.path == "/callback"
    assert cb_qs["state"] == ["state-xyz-123"]
    raw_code = cb_qs["code"][0]

    # Pending consent is consumed after approval
    assert provider.get_pending_consent(request_id) is None

    # Exchange authorization code
    auth_code = asyncio.run(provider.load_authorization_code(client, raw_code))
    assert auth_code is not None
    assert auth_code.scopes == ["jobs:read", "jobs:submit"]
    assert auth_code.resource == "https://mcp.example.com/mcp"

    token_resp = asyncio.run(provider.exchange_authorization_code(client, auth_code))
    assert token_resp.token_type == "Bearer"
    assert token_resp.expires_in == ACCESS_TOKEN_TTL_SECONDS
    assert token_resp.scope == "jobs:read jobs:submit"
    assert token_resp.refresh_token is not None

    # Authorization code is single-use
    assert asyncio.run(provider.load_authorization_code(client, raw_code)) is None
    with pytest.raises(TokenError):
        asyncio.run(provider.exchange_authorization_code(client, auth_code))

    # Validate access token and session context
    access = asyncio.run(provider.load_access_token(token_resp.access_token))
    assert access is not None
    assert access.client_id == client.client_id
    assert access.scopes == ["jobs:read", "jobs:submit"]
    assert access.resource == "https://mcp.example.com/mcp"

    ctx = provider.get_session_context(token_resp.access_token)
    assert ctx is not None
    assert ctx["scopes"] == ["jobs:read", "jobs:submit"]
    assert ctx["repos"] == ["org/repo-a"]
    session_id = ctx["session_id"]
    assert session_id

    # Raw secrets must NEVER appear in plaintext anywhere under mcp_auth_dir
    disk_dump = _all_text_under(mcp_auth_dir)
    assert raw_code not in disk_dump
    assert token_resp.access_token not in disk_dump
    assert token_resp.refresh_token not in disk_dump

    # Directory mode 0o700 and json files mode 0o600
    assert stat.S_IMODE(mcp_auth_dir.stat().st_mode) == 0o700
    for json_file in mcp_auth_dir.glob("*.json"):
        assert stat.S_IMODE(json_file.stat().st_mode) == 0o600

    # Rotate refresh token
    loaded_rt = asyncio.run(provider.load_refresh_token(client, token_resp.refresh_token))
    assert loaded_rt is not None
    assert loaded_rt.scopes == ["jobs:read", "jobs:submit"]

    rotated = asyncio.run(provider.exchange_refresh_token(client, loaded_rt, ["jobs:read"]))
    assert rotated.access_token != token_resp.access_token
    assert rotated.refresh_token is not None
    assert rotated.refresh_token != token_resp.refresh_token
    assert rotated.scope == "jobs:read"

    # Old refresh token is immediately rejected
    assert asyncio.run(provider.load_refresh_token(client, token_resp.refresh_token)) is None
    with pytest.raises(TokenError):
        asyncio.run(provider.exchange_refresh_token(client, loaded_rt, ["jobs:read"]))

    # New access token works, preserves session_id & repos, and reflects narrowed scope
    new_access = asyncio.run(provider.load_access_token(rotated.access_token))
    assert new_access is not None
    assert new_access.scopes == ["jobs:read"]
    assert new_access.resource == "https://mcp.example.com/mcp"

    new_ctx = provider.get_session_context(rotated.access_token)
    assert new_ctx is not None
    assert new_ctx["session_id"] == session_id
    assert new_ctx["scopes"] == ["jobs:read"]
    assert new_ctx["repos"] == ["org/repo-a"]

    # Raw rotated secrets also never stored in plaintext
    disk_dump_after = _all_text_under(mcp_auth_dir)
    assert rotated.access_token not in disk_dump_after
    assert rotated.refresh_token not in disk_dump_after


def test_consent_rejects_bad_csrf_expired_request_and_disallowed_merge(tmp_path: Path) -> None:
    mcp_auth_dir = tmp_path / "mcp-auth"
    provider = ArondirOAuthProvider(mcp_auth_dir)
    client = _make_client("client-consent")
    asyncio.run(provider.register_client(client))

    # Missing PKCE code_challenge is rejected
    with pytest.raises(AuthorizeError):
        asyncio.run(
            provider.authorize(
                client,
                AuthorizationParams(
                    state="s1",
                    scopes=["jobs:read"],
                    code_challenge="",
                    redirect_uri=AnyUrl("http://127.0.0.1:43210/callback"),
                    redirect_uri_provided_explicitly=True,
                ),
            )
        )

    params = AuthorizationParams(
        state="state-csrf",
        scopes=["jobs:read", "jobs:merge"],
        code_challenge="challenge-abc",
        redirect_uri=AnyUrl("http://127.0.0.1:43210/callback"),
        redirect_uri_provided_explicitly=True,
    )
    consent_url = asyncio.run(provider.authorize(client, params))
    req_id = parse_qs(urlparse(consent_url).query)["request"][0]
    pending = provider.get_pending_consent(req_id)
    assert pending is not None

    # 1) Wrong CSRF token rejected
    with pytest.raises(ConsentError):
        provider.approve_consent(
            req_id,
            csrf_token="wrong-csrf-token",
            selected_scopes=["jobs:read"],
            selected_repos=None,
            max_scopes=["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
            allow_auto_merge=True,
        )

    # 2) Only jobs:merge requested when allow_auto_merge=False -> rejected (empty scopes)
    with pytest.raises(ConsentError):
        provider.approve_consent(
            req_id,
            csrf_token=pending["csrf_token"],
            selected_scopes=["jobs:merge"],
            selected_repos=None,
            max_scopes=["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
            allow_auto_merge=False,
        )

    # 3) jobs:read + jobs:merge when allow_auto_merge=False -> strips jobs:merge
    redirect_uri = provider.approve_consent(
        req_id,
        csrf_token=pending["csrf_token"],
        selected_scopes=["jobs:read", "jobs:merge"],
        selected_repos=None,
        max_scopes=["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
        allow_auto_merge=False,
    )
    raw_code = parse_qs(urlparse(redirect_uri).query)["code"][0]
    auth_code = asyncio.run(provider.load_authorization_code(client, raw_code))
    assert auth_code is not None
    assert auth_code.scopes == ["jobs:read"]

    # 4) Expired consent request rejected
    consent_url_2 = asyncio.run(provider.authorize(client, params))
    req_id_2 = parse_qs(urlparse(consent_url_2).query)["request"][0]
    pending_2 = provider.get_pending_consent(req_id_2)
    assert pending_2 is not None

    consents_path = mcp_auth_dir / "consents.json"
    consents_data = json.loads(consents_path.read_text(encoding="utf-8"))
    consents_data["requests"][req_id_2]["expires_at"] = time.time() - 5
    consents_path.write_text(json.dumps(consents_data), encoding="utf-8")

    with pytest.raises(ConsentError, match="expired"):
        provider.approve_consent(
            req_id_2,
            csrf_token=pending_2["csrf_token"],
            selected_scopes=["jobs:read"],
            selected_repos=None,
            max_scopes=["jobs:read"],
            allow_auto_merge=False,
        )
    assert provider.get_pending_consent(req_id_2) is None

    # 5) Deny consent returns access_denied redirect with state
    consent_url_3 = asyncio.run(provider.authorize(client, params))
    req_id_3 = parse_qs(urlparse(consent_url_3).query)["request"][0]
    pending_3 = provider.get_pending_consent(req_id_3)
    assert pending_3 is not None

    with pytest.raises(ConsentError):
        provider.deny_consent(req_id_3, csrf_token="bad-csrf")

    denied_redirect = provider.deny_consent(req_id_3, csrf_token=pending_3["csrf_token"])
    denied_qs = parse_qs(urlparse(denied_redirect).query)
    assert denied_qs["error"] == ["access_denied"]
    assert denied_qs["state"] == ["state-csrf"]
    assert provider.get_pending_consent(req_id_3) is None


def test_static_token_and_session_revocation_updates_worker_revoked_list(tmp_path: Path) -> None:
    mcp_auth_dir = tmp_path / "mcp-auth"
    provider = ArondirOAuthProvider(mcp_auth_dir)

    # Static token with allow_auto_merge=False strips jobs:merge
    narrowed_static = provider.create_static_token(
        label="ci-readonly",
        scopes=["jobs:read", "jobs:merge"],
        repos=["org/*"],
        max_scopes=["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
        allow_auto_merge=False,
    )
    assert narrowed_static["scopes"] == ["jobs:read"]

    # Static token with jobs:merge enabled
    created = provider.create_static_token(
        label="codex-cli",
        scopes=["jobs:read", "jobs:submit", "jobs:merge"],
        repos=["org/repo-1"],
        max_scopes=["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
        allow_auto_merge=True,
    )
    raw_token = created["token"]
    session_id = created["session_id"]
    assert created["scopes"] == ["jobs:read", "jobs:submit", "jobs:merge"]
    assert created["repos"] == ["org/repo-1"]

    # Plaintext static token never persisted to disk
    assert raw_token not in _all_text_under(mcp_auth_dir)

    # Validated via load_access_token and get_session_context
    access = asyncio.run(provider.load_access_token(raw_token))
    assert access is not None
    assert access.scopes == ["jobs:read", "jobs:submit", "jobs:merge"]
    assert access.expires_at is None

    ctx = provider.get_session_context(raw_token)
    assert ctx == {
        "session_id": session_id,
        "scopes": ["jobs:read", "jobs:submit", "jobs:merge"],
        "repos": ["org/repo-1"],
    }

    sessions = provider.list_sessions()
    assert any(s["session_id"] == session_id and s["active"] for s in sessions)
    assert is_session_revoked(mcp_auth_dir, session_id) is False
    assert inbox_is_session_revoked(mcp_auth_dir, session_id) is False

    # Revoke session
    assert provider.revoke_session(session_id) is True
    assert provider.revoke_session("nonexistent-session") is False

    assert asyncio.run(provider.load_access_token(raw_token)) is None
    assert provider.get_session_context(raw_token) is None
    assert is_session_revoked(mcp_auth_dir, session_id) is True
    assert inbox_is_session_revoked(mcp_auth_dir, session_id) is True

    revoked_json = json.loads((mcp_auth_dir / "revoked.json").read_text(encoding="utf-8"))
    assert session_id in revoked_json["revoked_sessions"]

    # RFC 7009 revoke_token revokes both access and refresh tokens + updates revoked.json
    client = _make_client("client-revoke")
    asyncio.run(provider.register_client(client))
    consent_url = asyncio.run(
        provider.authorize(
            client,
            AuthorizationParams(
                state="st",
                scopes=["jobs:read"],
                code_challenge="chal",
                redirect_uri=AnyUrl("http://127.0.0.1:43210/callback"),
                redirect_uri_provided_explicitly=True,
            ),
        )
    )
    req_id = parse_qs(urlparse(consent_url).query)["request"][0]
    pending = provider.get_pending_consent(req_id)
    assert pending is not None
    cb_url = provider.approve_consent(
        req_id,
        csrf_token=pending["csrf_token"],
        selected_scopes=["jobs:read"],
        selected_repos=None,
        max_scopes=["jobs:read"],
        allow_auto_merge=False,
    )
    raw_code = parse_qs(urlparse(cb_url).query)["code"][0]
    auth_code = asyncio.run(provider.load_authorization_code(client, raw_code))
    assert auth_code is not None
    oauth_tok = asyncio.run(provider.exchange_authorization_code(client, auth_code))
    oauth_ctx = provider.get_session_context(oauth_tok.access_token)
    assert oauth_ctx is not None
    oauth_session_id = oauth_ctx["session_id"]

    loaded_access = asyncio.run(provider.load_access_token(oauth_tok.access_token))
    assert loaded_access is not None
    asyncio.run(provider.revoke_token(loaded_access))

    assert asyncio.run(provider.load_access_token(oauth_tok.access_token)) is None
    assert asyncio.run(provider.load_refresh_token(client, oauth_tok.refresh_token)) is None
    assert is_session_revoked(mcp_auth_dir, oauth_session_id) is True
