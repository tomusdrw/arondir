"""Tests for MCP OAuth 2.1 provider, scoped sessions, static tokens, and revocation."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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


def _all_bytes_under(directory: Path) -> bytes:
    chunks: list[bytes] = []
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            chunks.append(path.read_bytes())
    return b"\n".join(chunks)


def _issue_oauth_tokens(
    provider: ArondirOAuthProvider,
    client: OAuthClientInformationFull,
    *,
    scopes: list[str] | None = None,
    repos: list[str] | None = None,
) -> tuple[str, str, str]:
    granted = scopes or ["jobs:read", "jobs:submit"]
    consent_url = asyncio.run(
        provider.authorize(
            client,
            AuthorizationParams(
                state="st",
                scopes=granted,
                code_challenge="chal-pkce",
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
        selected_scopes=granted,
        selected_repos=repos,
        max_scopes=["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
        allow_auto_merge=True,
    )
    raw_code = parse_qs(urlparse(cb_url).query)["code"][0]
    auth_code = asyncio.run(provider.load_authorization_code(client, raw_code))
    assert auth_code is not None
    tok = asyncio.run(provider.exchange_authorization_code(client, auth_code))
    assert tok.refresh_token is not None
    ctx = provider.get_session_context(tok.access_token)
    assert ctx is not None
    return ctx["session_id"], tok.access_token, tok.refresh_token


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

    # Raw secrets must NEVER appear in plaintext anywhere under mcp_auth_dir (including auth.db*)
    disk_dump = _all_bytes_under(mcp_auth_dir)
    assert raw_code.encode("utf-8") not in disk_dump
    assert token_resp.access_token.encode("utf-8") not in disk_dump
    assert token_resp.refresh_token.encode("utf-8") not in disk_dump

    # SQLite WAL storage + directory mode 0o700 and file modes 0o600
    db_path = mcp_auth_dir / "auth.db"
    assert db_path.is_file()
    for legacy_name in ("clients.json", "consents.json", "codes.json", "sessions.json", "tokens.json"):
        assert not (mcp_auth_dir / legacy_name).exists()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert stat.S_IMODE(mcp_auth_dir.stat().st_mode) == 0o700
    for auth_file in list(mcp_auth_dir.glob("auth.db*")) + list(mcp_auth_dir.glob("*.json")):
        assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600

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

    # Raw rotated secrets also never stored in plaintext (binary scan of auth.db*)
    disk_dump_after = _all_bytes_under(mcp_auth_dir)
    assert rotated.access_token.encode("utf-8") not in disk_dump_after
    assert rotated.refresh_token.encode("utf-8") not in disk_dump_after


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

    db_path = mcp_auth_dir / "auth.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE consents SET expires_at = ? WHERE request_id = ?",
            (time.time() - 5, req_id_2),
        )
        conn.commit()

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

    # Plaintext static token never persisted to disk (binary scan of auth.db*)
    assert raw_token.encode("utf-8") not in _all_bytes_under(mcp_auth_dir)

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

    revoked_path = mcp_auth_dir / "revoked.json"
    assert stat.S_IMODE(revoked_path.stat().st_mode) == 0o600
    revoked_json = json.loads(revoked_path.read_text(encoding="utf-8"))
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


def test_sqlite_wal_permissions_touch_throttling_and_expired_pruning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import arondir.mcp_auth as mcp_auth_mod

    mcp_auth_dir = tmp_path / "mcp-auth"
    store = AuthStore(mcp_auth_dir)
    provider = ArondirOAuthProvider(store)
    client = _make_client("client-prune")
    asyncio.run(provider.register_client(client))

    db_path = mcp_auth_dir / "auth.db"
    # Keep a reader open during a write so -wal and -shm files stay live for permission checks.
    reader = sqlite3.connect(db_path)
    try:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        sess_exp, raw_access_exp, raw_refresh_exp = _issue_oauth_tokens(provider, client)
        static_tok = provider.create_static_token(
            label="keep-alive",
            scopes=["jobs:read"],
            repos=None,
            max_scopes=["jobs:read"],
            allow_auto_merge=False,
        )

        # Directory is 0o700 and auth.db / auth.db-wal / auth.db-shm are 0o600
        assert stat.S_IMODE(mcp_auth_dir.stat().st_mode) == 0o700
        for suffix in ("", "-wal", "-shm"):
            p = mcp_auth_dir / f"auth.db{suffix}"
            if p.exists():
                assert stat.S_IMODE(p.stat().st_mode) == 0o600

        # Binary scan while -wal is live: zero plaintext secrets anywhere under mcp_auth_dir
        raw_disk = _all_bytes_under(mcp_auth_dir)
        assert raw_access_exp.encode("utf-8") not in raw_disk
        assert raw_refresh_exp.encode("utf-8") not in raw_disk
        assert static_tok["token"].encode("utf-8") not in raw_disk
    finally:
        reader.close()

    # get_session_context() passes touch=False so static token last_used_at stays None
    assert provider.get_session_context(static_tok["token"]) is not None
    sessions = {s["session_id"]: s for s in provider.list_sessions()}
    assert sessions[static_tok["session_id"]]["last_used_at"] is None

    # load_access_token_record(..., touch=True) updates last_used_at once per second and skips redundant writes
    monkeypatch.setattr(mcp_auth_mod, "_now_iso", lambda: "2026-12-11T12:00:00Z")
    write_calls = 0
    orig_write = store._write

    def counting_write():
        nonlocal write_calls
        write_calls += 1
        return orig_write()

    monkeypatch.setattr(store, "_write", counting_write)
    assert store.load_access_token_record(static_tok["token"], touch=True) is not None
    assert write_calls == 1
    assert store.load_access_token_record(static_tok["token"], touch=True) is not None
    assert write_calls == 1  # Same second -> skipped UPDATE
    monkeypatch.setattr(store, "_write", orig_write)
    monkeypatch.undo()
    sessions_after = {s["session_id"]: s for s in provider.list_sessions()}
    assert sessions_after[static_tok["session_id"]]["last_used_at"] == "2026-12-11T12:00:00Z"

    # Create an extra pending consent and auth code, then expire them and the OAuth tokens in auth.db
    consent_url = asyncio.run(
        provider.authorize(
            client,
            AuthorizationParams(
                state="s-exp",
                scopes=["jobs:read"],
                code_challenge="chal-exp",
                redirect_uri=AnyUrl("http://127.0.0.1:43210/callback"),
                redirect_uri_provided_explicitly=True,
            ),
        )
    )
    stale_req_id = parse_qs(urlparse(consent_url).query)["request"][0]

    past = time.time() - 10
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE access_tokens SET expires_at = ? WHERE session_id = ?", (int(past), sess_exp))
        conn.execute("UPDATE refresh_tokens SET expires_at = ? WHERE session_id = ?", (int(past), sess_exp))
        conn.execute("UPDATE consents SET expires_at = ? WHERE request_id = ?", (past, stale_req_id))
        conn.commit()

    # Trigger subsequent writes -> expired rows must be pruned, non-expired/static token must remain
    provider.create_static_token(
        label="trigger-prune",
        scopes=["jobs:read"],
        repos=None,
        max_scopes=["jobs:read"],
        allow_auto_merge=False,
    )
    asyncio.run(
        provider.authorize(
            client,
            AuthorizationParams(
                state="s-live",
                scopes=["jobs:read"],
                code_challenge="chal-live",
                redirect_uri=AnyUrl("http://127.0.0.1:43210/callback"),
                redirect_uri_provided_explicitly=True,
            ),
        )
    )

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM access_tokens WHERE session_id = ?", (sess_exp,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM refresh_tokens WHERE session_id = ?", (sess_exp,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM consents WHERE request_id = ?", (stale_req_id,)).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM access_tokens WHERE session_id = ?",
            (static_tok["session_id"],),
        ).fetchone()[0] == 1

    # Corrupt revoked.json fails closed on both reads and revocation writes (never silently clobbered)
    revoked_path = mcp_auth_dir / "revoked.json"
    revoked_path.write_text("{not-valid-json", encoding="utf-8")
    assert is_session_revoked(mcp_auth_dir, static_tok["session_id"]) is True
    assert store.load_access_token_record(static_tok["token"]) is None
    with pytest.raises(ValueError, match="corrupt revoked.json"):
        store.revoke_session(static_tok["session_id"])
    assert revoked_path.read_text(encoding="utf-8") == "{not-valid-json"


def test_concurrent_threads_read_rotate_and_revoke_without_lock_errors(tmp_path: Path) -> None:
    mcp_auth_dir = tmp_path / "mcp-auth"
    store = AuthStore(mcp_auth_dir)
    provider = ArondirOAuthProvider(store)
    client = _make_client("client-concurrent")
    asyncio.run(provider.register_client(client))

    # Prepare one long-lived static token for concurrent reads,
    # several OAuth sessions for concurrent rotations,
    # one shared OAuth session to race double-rotation,
    # and several static sessions to concurrently revoke.
    shared_static = provider.create_static_token(
        label="shared-reader",
        scopes=["jobs:read", "jobs:submit"],
        repos=["org/repo-a"],
        max_scopes=["jobs:read", "jobs:submit"],
        allow_auto_merge=False,
    )
    rotate_sessions = [_issue_oauth_tokens(provider, client) for _ in range(6)]
    race_session_id, _, race_refresh = _issue_oauth_tokens(provider, client)
    revoke_sessions = [
        provider.create_static_token(
            label=f"revoke-me-{idx}",
            scopes=["jobs:read"],
            repos=None,
            max_scopes=["jobs:read"],
            allow_auto_merge=False,
        )["session_id"]
        for idx in range(8)
    ]

    barrier = threading.Barrier(12)
    errors: list[BaseException] = []
    race_successes: list[str] = []
    race_rejections: list[str] = []
    race_lock = threading.Lock()

    def reader_worker(worker_idx: int) -> None:
        barrier.wait()
        try:
            for i in range(25):
                rec = store.load_access_token_record(shared_static["token"], touch=(i % 2 == 0))
                assert rec is not None
                assert rec["session_id"] == shared_static["session_id"]
                ctx = store.get_session_context(shared_static["token"])
                assert ctx is not None
                assert ctx["repos"] == ["org/repo-a"]
                if i % 5 == 0:
                    store.list_sessions()
        except BaseException as exc:
            errors.append(exc)

    def rotator_worker(idx: int) -> None:
        _, _, current_refresh = rotate_sessions[idx]
        barrier.wait()
        try:
            for _ in range(4):
                rotated = store.exchange_refresh_token(client.client_id, current_refresh, ["jobs:read"])
                assert rotated.refresh_token is not None
                assert store.load_access_token_record(rotated.access_token) is not None
                current_refresh = rotated.refresh_token
        except BaseException as exc:
            errors.append(exc)

    def revoker_worker(sids: list[str]) -> None:
        barrier.wait()
        try:
            for sid in sids:
                assert store.revoke_session(sid) is True
                assert is_session_revoked(mcp_auth_dir, sid) is True
        except BaseException as exc:
            errors.append(exc)

    def race_rotator_worker() -> None:
        barrier.wait()
        try:
            rotated = store.exchange_refresh_token(client.client_id, race_refresh, ["jobs:read"])
            with race_lock:
                race_successes.append(rotated.access_token)
        except TokenError as exc:
            with race_lock:
                race_rejections.append(exc.error)
        except BaseException as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [
            pool.submit(reader_worker, 0),
            pool.submit(reader_worker, 1),
            *[pool.submit(rotator_worker, i) for i in range(6)],
            pool.submit(revoker_worker, revoke_sessions[:4]),
            pool.submit(revoker_worker, revoke_sessions[4:]),
            pool.submit(race_rotator_worker),
            pool.submit(race_rotator_worker),
        ]
        for fut in futures:
            fut.result()

    assert errors == [], f"Unexpected concurrent errors: {errors!r}"
    # Exactly one of the two racing refresh-token rotations must win; the other must get invalid_grant
    assert len(race_successes) == 1
    assert race_rejections == ["invalid_grant"]
    assert store.get_session_context(race_successes[0])["session_id"] == race_session_id

    # Every concurrently revoked session is reflected in both auth.db and revoked.json
    revoked_json = json.loads((mcp_auth_dir / "revoked.json").read_text(encoding="utf-8"))
    for sid in revoke_sessions:
        assert sid in revoked_json["revoked_sessions"]
        assert is_session_revoked(mcp_auth_dir, sid) is True
    assert is_session_revoked(mcp_auth_dir, shared_static["session_id"]) is False
