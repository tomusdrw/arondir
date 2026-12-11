"""MCP OAuth 2.1 provider, scoped sessions, static tokens, and SQLite WAL auth store."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from arondir.config import MCP_SCOPES
from arondir.inbox import is_session_revoked

CONSENT_TTL_SECONDS = 600
AUTH_CODE_TTL_SECONDS = 300
ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
STATIC_CLIENT_ID = "arondir-static"

__all__ = [
    "ACCESS_TOKEN_TTL_SECONDS",
    "AUTH_CODE_TTL_SECONDS",
    "ArondirOAuthProvider",
    "AuthStore",
    "CONSENT_TTL_SECONDS",
    "ConsentError",
    "REFRESH_TOKEN_TTL_SECONDS",
    "STATIC_CLIENT_ID",
    "is_session_revoked",
]


class ConsentError(ValueError):
    """Raised when an OAuth consent approval or denial fails validation."""


def _now_ts() -> float:
    return time.time()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _new_secret() -> str:
    return secrets.token_urlsafe(32)


def _mkdir_private(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    _mkdir_private(path.parent)
    text = json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n"
    tmp_name: str | None = None
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tmp:
        tmp_name = tmp.name
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, path)
            _fsync_dir(path.parent)
        finally:
            if tmp_name:
                Path(tmp_name).unlink(missing_ok=True)


def _json_dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _json_loads_list(raw: str | None) -> list[str]:
    if raw is None:
        return []
    data = json.loads(raw)
    return list(data) if isinstance(data, list) else []


def _json_loads_optional_list(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    data = json.loads(raw)
    return list(data) if isinstance(data, list) else None


def _intersect_scopes(
    selected_scopes: list[str],
    *,
    max_scopes: list[str],
    allow_auto_merge: bool,
) -> list[str]:
    if not isinstance(selected_scopes, list) or not all(isinstance(s, str) for s in selected_scopes):
        raise ValueError("selected_scopes must be a list of scope strings")
    allowed = {s for s in max_scopes if isinstance(s, str) and s in MCP_SCOPES}
    if not allow_auto_merge:
        allowed.discard("jobs:merge")
    effective: list[str] = []
    for scope in selected_scopes:
        if scope in allowed and scope not in effective:
            effective.append(scope)
    return effective


def _normalize_repos(repos: list[str] | None) -> list[str] | None:
    if repos is None:
        return None
    if not isinstance(repos, list) or not all(isinstance(r, str) and r.strip() for r in repos):
        raise ValueError("repos must be a list of non-empty repo patterns or None")
    return list(dict.fromkeys(r.strip() for r in repos))


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS clients (
        client_id TEXT PRIMARY KEY,
        data_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS consents (
        request_id TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        client_name TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        redirect_uri_provided_explicitly INTEGER NOT NULL,
        code_challenge TEXT NOT NULL,
        state TEXT,
        requested_scopes_json TEXT NOT NULL,
        resource TEXT,
        csrf_token TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_consents_expires_at ON consents (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS auth_codes (
        code_hash TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        client_name TEXT NOT NULL,
        scopes_json TEXT NOT NULL,
        repos_json TEXT,
        expires_at REAL NOT NULL,
        code_challenge TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        redirect_uri_provided_explicitly INTEGER NOT NULL,
        resource TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_auth_codes_expires_at ON auth_codes (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        client_id TEXT NOT NULL,
        label TEXT NOT NULL,
        scopes_json TEXT NOT NULL,
        repos_json TEXT,
        resource TEXT,
        created_at TEXT NOT NULL,
        last_used_at TEXT,
        revoked_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_created_at ON sessions (created_at DESC, session_id DESC)",
    """
    CREATE TABLE IF NOT EXISTS access_tokens (
        token_hash TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
        client_id TEXT NOT NULL,
        scopes_json TEXT NOT NULL,
        repos_json TEXT,
        resource TEXT,
        expires_at INTEGER,
        kind TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_access_tokens_session_id ON access_tokens (session_id)",
    """
    CREATE INDEX IF NOT EXISTS idx_access_tokens_expires_at
    ON access_tokens (expires_at) WHERE expires_at IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS refresh_tokens (
        token_hash TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
        client_id TEXT NOT NULL,
        scopes_json TEXT NOT NULL,
        repos_json TEXT,
        resource TEXT,
        expires_at INTEGER,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_refresh_tokens_session_id ON refresh_tokens (session_id)",
    """
    CREATE INDEX IF NOT EXISTS idx_refresh_tokens_expires_at
    ON refresh_tokens (expires_at) WHERE expires_at IS NOT NULL
    """,
)


class _DbSession:
    """Class-based SQLite connection/transaction context manager.

    Avoids contextlib generator __traceback__ mutation on frozen exceptions (TokenError, etc.).
    """

    def __init__(self, store: AuthStore, *, write: bool = False) -> None:
        self._store = store
        self._write = write
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        conn = self._store._open_connection()
        self._conn = conn
        if self._write:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except Exception:
                conn.close()
                self._conn = None
                raise
        return conn

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        conn = self._conn
        self._conn = None
        if conn is None:
            return
        try:
            if self._write and conn.in_transaction:
                if exc_type is None:
                    conn.execute("COMMIT")
                else:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
            if exc_type is None:
                self._store._chmod_db_files()
        finally:
            conn.close()


class AuthStore:
    """SQLite WAL-backed auth store with atomic revoked.json mirror for read-only workers."""

    def __init__(self, mcp_auth_dir: Path) -> None:
        self.mcp_auth_dir = Path(mcp_auth_dir)
        _mkdir_private(self.mcp_auth_dir)
        self._db_path = self.mcp_auth_dir / "auth.db"
        self._revoked_path = self.mcp_auth_dir / "revoked.json"
        self._init_db()

    def _ensure_db_file(self) -> None:
        _mkdir_private(self.mcp_auth_dir)
        if self._db_path.is_symlink():
            raise ValueError("auth.db must not be a symlink")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._db_path, flags, 0o600)
        try:
            os.chmod(self._db_path, 0o600)
        finally:
            os.close(fd)

    def _chmod_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            path = self.mcp_auth_dir / f"auth.db{suffix}"
            try:
                if not path.is_symlink():
                    os.chmod(path, 0o600)
            except FileNotFoundError:
                pass

    def _open_connection(self) -> sqlite3.Connection:
        self._ensure_db_file()
        conn = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
        except Exception:
            conn.close()
            raise
        return conn

    def _init_db(self) -> None:
        conn = self._open_connection()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in _SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            self._chmod_db_files()
        finally:
            conn.close()

    def _read(self) -> _DbSession:
        return _DbSession(self, write=False)

    def _write(self) -> _DbSession:
        return _DbSession(self, write=True)

    @staticmethod
    def _prune_expired_consents(conn: sqlite3.Connection, now: float) -> None:
        conn.execute("DELETE FROM consents WHERE expires_at <= ?", (now,))

    @staticmethod
    def _prune_expired_codes(conn: sqlite3.Connection, now: float) -> None:
        conn.execute("DELETE FROM auth_codes WHERE expires_at <= ?", (now,))

    @staticmethod
    def _prune_expired_tokens(conn: sqlite3.Connection, now: float) -> None:
        conn.execute(
            "DELETE FROM access_tokens WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        )
        conn.execute(
            "DELETE FROM refresh_tokens WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        )

    def _load_revoked_set(self) -> set[str]:
        if self._revoked_path.is_symlink():
            raise ValueError("corrupt revoked.json")
        if not self._revoked_path.exists():
            return set()
        try:
            data = json.loads(self._revoked_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("corrupt revoked.json") from exc
        if not isinstance(data, dict) or not isinstance(data.get("revoked_sessions"), list):
            raise ValueError("corrupt revoked.json")
        return {s for s in data["revoked_sessions"] if isinstance(s, str) and s}

    def _save_revoked_set(self, revoked: set[str]) -> None:
        _atomic_write_json(self._revoked_path, {"revoked_sessions": sorted(revoked)})

    # ---- OAuth clients ----

    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not isinstance(client_id, str) or not client_id:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT data_json FROM clients WHERE client_id = ?",
                (client_id,),
            ).fetchone()
        if row is None:
            return None
        record = json.loads(row["data_json"])
        if not isinstance(record, dict):
            return None
        return OAuthClientInformationFull.model_validate(record)

    def save_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise RegistrationError("invalid_client_metadata", "client_id is required")
        data_json = _json_dumps(client_info.model_dump(mode="json"))
        now_iso = _now_iso()
        with self._write() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO clients (client_id, data_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (client_info.client_id, data_json, now_iso),
            )

    # ---- Pending consent requests ----

    def create_pending_consent(
        self,
        *,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
        requested_scopes: list[str],
    ) -> dict[str, Any]:
        now = _now_ts()
        now_iso = _now_iso()
        request_id = _new_secret()
        csrf_token = _new_secret()
        expires_at = now + CONSENT_TTL_SECONDS
        client_name = client.client_name or client.client_id
        redirect_uri = str(params.redirect_uri)
        redirect_explicit = bool(params.redirect_uri_provided_explicitly)
        scopes_list = list(requested_scopes)

        with self._write() as conn:
            self._prune_expired_consents(conn, now)
            conn.execute(
                """
                INSERT INTO consents (
                    request_id, client_id, client_name, redirect_uri,
                    redirect_uri_provided_explicitly, code_challenge, state,
                    requested_scopes_json, resource, csrf_token, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    client.client_id,
                    client_name,
                    redirect_uri,
                    int(redirect_explicit),
                    params.code_challenge,
                    params.state,
                    _json_dumps(scopes_list),
                    params.resource,
                    csrf_token,
                    now_iso,
                    expires_at,
                ),
            )

        return {
            "request_id": request_id,
            "client_id": client.client_id,
            "client_name": client_name,
            "redirect_uri": redirect_uri,
            "redirect_uri_provided_explicitly": redirect_explicit,
            "code_challenge": params.code_challenge,
            "state": params.state,
            "requested_scopes": scopes_list,
            "resource": params.resource,
            "csrf_token": csrf_token,
            "created_at": now_iso,
            "expires_at": expires_at,
        }

    def get_pending_consent(self, request_id: str) -> dict[str, Any] | None:
        if not isinstance(request_id, str) or not request_id:
            return None
        now = _now_ts()
        with self._read() as conn:
            row = conn.execute(
                """
                SELECT
                    request_id, client_id, client_name, redirect_uri,
                    requested_scopes_json, csrf_token, expires_at, state, resource
                FROM consents
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
        if row is None:
            return None
        if float(row["expires_at"]) <= now:
            with self._write() as conn:
                conn.execute(
                    "DELETE FROM consents WHERE request_id = ? AND expires_at <= ?",
                    (request_id, now),
                )
            return None
        return {
            "request_id": row["request_id"],
            "client_id": row["client_id"],
            "client_name": row["client_name"],
            "redirect_uri": row["redirect_uri"],
            "requested_scopes": _json_loads_list(row["requested_scopes_json"]),
            "csrf_token": row["csrf_token"],
            "expires_at": row["expires_at"],
            "state": row["state"],
            "resource": row["resource"],
        }

    def approve_consent(
        self,
        request_id: str,
        *,
        csrf_token: str,
        selected_scopes: list[str],
        selected_repos: list[str] | None,
        max_scopes: list[str],
        allow_auto_merge: bool,
    ) -> str:
        if not isinstance(request_id, str) or not request_id:
            raise ConsentError("invalid consent request")
        now = _now_ts()
        now_iso = _now_iso()
        with self._write() as conn:
            row = conn.execute(
                """
                SELECT
                    client_id, client_name, redirect_uri, redirect_uri_provided_explicitly,
                    code_challenge, state, resource, csrf_token, expires_at
                FROM consents
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if row is None:
                raise ConsentError("unknown or already used consent request")
            if float(row["expires_at"]) <= now:
                conn.execute("DELETE FROM consents WHERE request_id = ?", (request_id,))
                self._prune_expired_consents(conn, now)
                conn.execute("COMMIT")
                raise ConsentError("consent request has expired")
            expected_csrf = row["csrf_token"] or ""
            if not isinstance(csrf_token, str) or not hmac.compare_digest(csrf_token, expected_csrf):
                raise ConsentError("invalid CSRF token")

            try:
                effective_scopes = _intersect_scopes(
                    selected_scopes,
                    max_scopes=max_scopes,
                    allow_auto_merge=allow_auto_merge,
                )
                clean_repos = _normalize_repos(selected_repos)
            except ValueError as exc:
                raise ConsentError(str(exc)) from exc

            if not effective_scopes:
                raise ConsentError("no permitted scopes remain after applying server policy")

            raw_code = _new_secret()
            code_hash = _hash_secret(raw_code)
            self._prune_expired_codes(conn, now)
            self._prune_expired_consents(conn, now)
            conn.execute(
                """
                INSERT INTO auth_codes (
                    code_hash, client_id, client_name, scopes_json, repos_json,
                    expires_at, code_challenge, redirect_uri,
                    redirect_uri_provided_explicitly, resource, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    code_hash,
                    row["client_id"],
                    row["client_name"],
                    _json_dumps(effective_scopes),
                    _json_dumps(clean_repos) if clean_repos is not None else None,
                    now + AUTH_CODE_TTL_SECONDS,
                    row["code_challenge"],
                    row["redirect_uri"],
                    int(bool(row["redirect_uri_provided_explicitly"])),
                    row["resource"],
                    now_iso,
                ),
            )
            conn.execute("DELETE FROM consents WHERE request_id = ?", (request_id,))
            redirect_uri = row["redirect_uri"]
            state = row["state"]

        return construct_redirect_uri(redirect_uri, code=raw_code, state=state)

    def deny_consent(self, request_id: str, *, csrf_token: str) -> str:
        if not isinstance(request_id, str) or not request_id:
            raise ConsentError("invalid consent request")
        now = _now_ts()
        with self._write() as conn:
            row = conn.execute(
                """
                SELECT redirect_uri, state, csrf_token, expires_at
                FROM consents
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if row is None:
                raise ConsentError("unknown or already used consent request")
            if float(row["expires_at"]) <= now:
                conn.execute("DELETE FROM consents WHERE request_id = ?", (request_id,))
                self._prune_expired_consents(conn, now)
                conn.execute("COMMIT")
                raise ConsentError("consent request has expired")
            expected_csrf = row["csrf_token"] or ""
            if not isinstance(csrf_token, str) or not hmac.compare_digest(csrf_token, expected_csrf):
                raise ConsentError("invalid CSRF token")
            conn.execute("DELETE FROM consents WHERE request_id = ?", (request_id,))
            self._prune_expired_consents(conn, now)
            redirect_uri = row["redirect_uri"]
            state = row["state"]

        return construct_redirect_uri(redirect_uri, error="access_denied", state=state)

    # ---- Authorization codes ----

    def load_authorization_code(self, client_id: str, raw_code: str) -> dict[str, Any] | None:
        if not isinstance(raw_code, str) or not raw_code:
            return None
        code_hash = _hash_secret(raw_code)
        now = _now_ts()
        with self._read() as conn:
            row = conn.execute(
                """
                SELECT
                    code_hash, client_id, client_name, scopes_json, repos_json,
                    expires_at, code_challenge, redirect_uri,
                    redirect_uri_provided_explicitly, resource, created_at
                FROM auth_codes
                WHERE code_hash = ?
                """,
                (code_hash,),
            ).fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(str(row["code_hash"]), code_hash):
            return None
        if row["client_id"] != client_id:
            return None
        if float(row["expires_at"]) <= now:
            with self._write() as conn:
                conn.execute(
                    "DELETE FROM auth_codes WHERE code_hash = ? AND expires_at <= ?",
                    (code_hash, now),
                )
            return None
        return {
            "code_hash": row["code_hash"],
            "client_id": row["client_id"],
            "client_name": row["client_name"],
            "scopes": _json_loads_list(row["scopes_json"]),
            "repos": _json_loads_optional_list(row["repos_json"]),
            "expires_at": float(row["expires_at"]),
            "code_challenge": row["code_challenge"],
            "redirect_uri": row["redirect_uri"],
            "redirect_uri_provided_explicitly": bool(row["redirect_uri_provided_explicitly"]),
            "resource": row["resource"],
            "created_at": row["created_at"],
        }

    def exchange_authorization_code(self, client_id: str, raw_code: str) -> OAuthToken:
        if not isinstance(raw_code, str) or not raw_code:
            raise TokenError("invalid_grant", "invalid authorization code")
        code_hash = _hash_secret(raw_code)
        now = _now_ts()
        now_iso = _now_iso()
        with self._write() as conn:
            row = conn.execute(
                """
                SELECT
                    code_hash, client_id, client_name, scopes_json, repos_json,
                    expires_at, resource
                FROM auth_codes
                WHERE code_hash = ?
                """,
                (code_hash,),
            ).fetchone()
            if row is None:
                raise TokenError("invalid_grant", "invalid or already used authorization code")
            conn.execute("DELETE FROM auth_codes WHERE code_hash = ?", (code_hash,))
            if row["client_id"] != client_id or float(row["expires_at"]) <= now:
                self._prune_expired_codes(conn, now)
                conn.execute("COMMIT")
                raise TokenError("invalid_grant", "expired or mismatched authorization code")

            session_id = f"sess-{secrets.token_urlsafe(18)}"
            scopes = _json_loads_list(row["scopes_json"])
            repos = _json_loads_optional_list(row["repos_json"])
            resource = row["resource"]
            scopes_json = _json_dumps(scopes)
            repos_json = _json_dumps(repos) if repos is not None else None

            raw_access = _new_secret()
            raw_refresh = _new_secret()
            access_hash = _hash_secret(raw_access)
            refresh_hash = _hash_secret(raw_refresh)
            access_exp = int(now) + ACCESS_TOKEN_TTL_SECONDS
            refresh_exp = int(now) + REFRESH_TOKEN_TTL_SECONDS

            self._prune_expired_codes(conn, now)
            self._prune_expired_tokens(conn, now)

            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, kind, client_id, label, scopes_json, repos_json,
                    resource, created_at, last_used_at, revoked_at
                ) VALUES (?, 'oauth', ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    session_id,
                    client_id,
                    row["client_name"] or client_id,
                    scopes_json,
                    repos_json,
                    resource,
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO access_tokens (
                    token_hash, session_id, client_id, scopes_json, repos_json,
                    resource, expires_at, kind, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'oauth', ?)
                """,
                (
                    access_hash,
                    session_id,
                    client_id,
                    scopes_json,
                    repos_json,
                    resource,
                    access_exp,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO refresh_tokens (
                    token_hash, session_id, client_id, scopes_json, repos_json,
                    resource, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    refresh_hash,
                    session_id,
                    client_id,
                    scopes_json,
                    repos_json,
                    resource,
                    refresh_exp,
                    now_iso,
                ),
            )

        return OAuthToken(
            access_token=raw_access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=raw_refresh,
        )

    # ---- Refresh tokens ----

    def load_refresh_token(self, client_id: str, raw_refresh: str) -> dict[str, Any] | None:
        if not isinstance(raw_refresh, str) or not raw_refresh:
            return None
        refresh_hash = _hash_secret(raw_refresh)
        now = _now_ts()
        with self._read() as conn:
            row = conn.execute(
                """
                SELECT
                    rt.token_hash, rt.session_id, rt.client_id, rt.scopes_json,
                    rt.repos_json, rt.resource, rt.expires_at, rt.created_at,
                    s.revoked_at AS session_revoked_at
                FROM refresh_tokens rt
                JOIN sessions s ON s.session_id = rt.session_id
                WHERE rt.token_hash = ?
                """,
                (refresh_hash,),
            ).fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(str(row["token_hash"]), refresh_hash):
            return None
        if row["client_id"] != client_id:
            return None
        if row["expires_at"] is not None and float(row["expires_at"]) <= now:
            return None
        session_id = row["session_id"]
        if row["session_revoked_at"] is not None or is_session_revoked(self.mcp_auth_dir, session_id):
            return None
        return {
            "token_hash": row["token_hash"],
            "session_id": session_id,
            "client_id": row["client_id"],
            "scopes": _json_loads_list(row["scopes_json"]),
            "repos": _json_loads_optional_list(row["repos_json"]),
            "resource": row["resource"],
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
        }

    def exchange_refresh_token(
        self,
        client_id: str,
        raw_refresh: str,
        requested_scopes: list[str],
    ) -> OAuthToken:
        if not isinstance(raw_refresh, str) or not raw_refresh:
            raise TokenError("invalid_grant", "invalid refresh token")
        refresh_hash = _hash_secret(raw_refresh)
        now = _now_ts()
        now_iso = _now_iso()
        with self._write() as conn:
            row = conn.execute(
                """
                SELECT
                    rt.token_hash, rt.session_id, rt.client_id, rt.scopes_json,
                    rt.repos_json, rt.resource, rt.expires_at,
                    s.session_id AS existing_session_id,
                    s.revoked_at AS session_revoked_at
                FROM refresh_tokens rt
                LEFT JOIN sessions s ON s.session_id = rt.session_id
                WHERE rt.token_hash = ?
                """,
                (refresh_hash,),
            ).fetchone()
            if row is None or row["client_id"] != client_id:
                raise TokenError("invalid_grant", "invalid or already rotated refresh token")
            if row["expires_at"] is not None and float(row["expires_at"]) <= now:
                conn.execute("DELETE FROM refresh_tokens WHERE token_hash = ?", (refresh_hash,))
                self._prune_expired_tokens(conn, now)
                conn.execute("COMMIT")
                raise TokenError("invalid_grant", "refresh token has expired")

            session_id = row["session_id"]
            if row["existing_session_id"] is None or row["session_revoked_at"] is not None:
                conn.execute("DELETE FROM refresh_tokens WHERE token_hash = ?", (refresh_hash,))
                self._prune_expired_tokens(conn, now)
                conn.execute("COMMIT")
                raise TokenError("invalid_grant", "session has been revoked")
            if is_session_revoked(self.mcp_auth_dir, session_id):
                raise TokenError("invalid_grant", "session has been revoked")

            granted_scopes = _json_loads_list(row["scopes_json"])
            if requested_scopes:
                for scope in requested_scopes:
                    if scope not in granted_scopes:
                        raise TokenError("invalid_scope", f"scope {scope!r} exceeds refresh token grant")
                effective_scopes = list(dict.fromkeys(requested_scopes))
            else:
                effective_scopes = granted_scopes

            # Rotate atomically: delete old refresh token and issue new access + refresh tokens
            conn.execute("DELETE FROM refresh_tokens WHERE token_hash = ?", (refresh_hash,))
            self._prune_expired_tokens(conn, now)

            repos = _json_loads_optional_list(row["repos_json"])
            resource = row["resource"]
            scopes_json = _json_dumps(effective_scopes)
            repos_json = _json_dumps(repos) if repos is not None else None

            raw_new_access = _new_secret()
            raw_new_refresh = _new_secret()
            new_access_hash = _hash_secret(raw_new_access)
            new_refresh_hash = _hash_secret(raw_new_refresh)
            access_exp = int(now) + ACCESS_TOKEN_TTL_SECONDS
            refresh_exp = int(now) + REFRESH_TOKEN_TTL_SECONDS

            conn.execute(
                """
                INSERT INTO access_tokens (
                    token_hash, session_id, client_id, scopes_json, repos_json,
                    resource, expires_at, kind, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'oauth', ?)
                """,
                (
                    new_access_hash,
                    session_id,
                    client_id,
                    scopes_json,
                    repos_json,
                    resource,
                    access_exp,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO refresh_tokens (
                    token_hash, session_id, client_id, scopes_json, repos_json,
                    resource, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_refresh_hash,
                    session_id,
                    client_id,
                    scopes_json,
                    repos_json,
                    resource,
                    refresh_exp,
                    now_iso,
                ),
            )
            conn.execute(
                """
                UPDATE sessions
                SET scopes_json = ?, last_used_at = ?
                WHERE session_id = ?
                """,
                (scopes_json, now_iso, session_id),
            )

        return OAuthToken(
            access_token=raw_new_access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(effective_scopes) if effective_scopes else None,
            refresh_token=raw_new_refresh,
        )

    # ---- Access tokens & session context ----

    def load_access_token_record(self, raw_token: str, *, touch: bool = True) -> dict[str, Any] | None:
        if not isinstance(raw_token, str) or not raw_token:
            return None
        token_hash = _hash_secret(raw_token)
        now = _now_ts()
        with self._read() as conn:
            row = conn.execute(
                """
                SELECT
                    at.token_hash, at.session_id, at.client_id, at.scopes_json,
                    at.repos_json, at.resource, at.expires_at, at.kind, at.created_at,
                    s.last_used_at AS session_last_used_at,
                    s.revoked_at AS session_revoked_at
                FROM access_tokens at
                JOIN sessions s ON s.session_id = at.session_id
                WHERE at.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(str(row["token_hash"]), token_hash):
            return None
        if row["expires_at"] is not None and float(row["expires_at"]) <= now:
            return None
        session_id = row["session_id"]
        if not isinstance(session_id, str) or not session_id:
            return None
        if row["session_revoked_at"] is not None:
            return None
        if is_session_revoked(self.mcp_auth_dir, session_id):
            return None

        last_used_at = row["session_last_used_at"]
        entry = {
            "token_hash": row["token_hash"],
            "session_id": session_id,
            "client_id": row["client_id"],
            "scopes": _json_loads_list(row["scopes_json"]),
            "repos": _json_loads_optional_list(row["repos_json"]),
            "resource": row["resource"],
            "expires_at": row["expires_at"],
            "kind": row["kind"],
            "created_at": row["created_at"],
        }

        if touch:
            now_iso = _now_iso()
            if last_used_at != now_iso:
                with self._write() as conn:
                    conn.execute(
                        """
                        UPDATE sessions
                        SET last_used_at = ?
                        WHERE session_id = ?
                          AND revoked_at IS NULL
                          AND (last_used_at IS NULL OR last_used_at != ?)
                        """,
                        (now_iso, session_id, now_iso),
                    )
        return entry

    def get_session_context(self, token: str) -> dict[str, Any] | None:
        record = self.load_access_token_record(token, touch=False)
        if record is None:
            return None
        repos = record.get("repos")
        return {
            "session_id": record["session_id"],
            "scopes": list(record.get("scopes", [])),
            "repos": list(repos) if repos is not None else None,
        }

    # ---- Static tokens & revocation ----

    def create_static_token(
        self,
        label: str,
        scopes: list[str],
        repos: list[str] | None,
        *,
        max_scopes: list[str],
        allow_auto_merge: bool,
    ) -> dict[str, Any]:
        if not isinstance(label, str) or not label.strip():
            raise ValueError("label must be a non-empty string")
        effective_scopes = _intersect_scopes(
            scopes,
            max_scopes=max_scopes,
            allow_auto_merge=allow_auto_merge,
        )
        if not effective_scopes:
            raise ValueError("no permitted scopes remain after applying server policy")
        clean_repos = _normalize_repos(repos)
        session_id = f"sess-{secrets.token_urlsafe(18)}"
        raw_token = f"arondir_{_new_secret()}"
        token_hash = _hash_secret(raw_token)
        now_iso = _now_iso()
        clean_label = label.strip()
        scopes_json = _json_dumps(effective_scopes)
        repos_json = _json_dumps(clean_repos) if clean_repos is not None else None

        with self._write() as conn:
            self._prune_expired_tokens(conn, _now_ts())
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, kind, client_id, label, scopes_json, repos_json,
                    resource, created_at, last_used_at, revoked_at
                ) VALUES (?, 'static', ?, ?, ?, ?, NULL, ?, NULL, NULL)
                """,
                (
                    session_id,
                    STATIC_CLIENT_ID,
                    clean_label,
                    scopes_json,
                    repos_json,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO access_tokens (
                    token_hash, session_id, client_id, scopes_json, repos_json,
                    resource, expires_at, kind, created_at
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL, 'static', ?)
                """,
                (
                    token_hash,
                    session_id,
                    STATIC_CLIENT_ID,
                    scopes_json,
                    repos_json,
                    now_iso,
                ),
            )

        return {
            "token": raw_token,
            "session_id": session_id,
            "kind": "static",
            "label": clean_label,
            "scopes": effective_scopes,
            "repos": list(clean_repos) if clean_repos is not None else None,
            "created_at": now_iso,
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT
                    session_id, kind, client_id, label, scopes_json, repos_json,
                    created_at, last_used_at, revoked_at
                FROM sessions
                ORDER BY created_at DESC, session_id DESC
                """
            ).fetchall()
            revoked = self._load_revoked_set()
        items: list[dict[str, Any]] = []
        for row in rows:
            sid = row["session_id"]
            is_revoked = row["revoked_at"] is not None or sid in revoked
            items.append(
                {
                    "session_id": sid,
                    "kind": row["kind"],
                    "client_id": row["client_id"],
                    "label": row["label"],
                    "scopes": _json_loads_list(row["scopes_json"]),
                    "repos": _json_loads_optional_list(row["repos_json"]),
                    "created_at": row["created_at"],
                    "last_used_at": row["last_used_at"],
                    "revoked_at": row["revoked_at"],
                    "active": not is_revoked,
                }
            )
        return items

    def _revoke_session_in_tx(self, conn: sqlite3.Connection, session_id: str) -> bool:
        row = conn.execute(
            "SELECT revoked_at FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return False

        # Persist worker-readable revocation mirror first so worker & MCP fail closed even on partial crash.
        revoked = self._load_revoked_set()
        db_revoked = {
            r["session_id"]
            for r in conn.execute("SELECT session_id FROM sessions WHERE revoked_at IS NOT NULL").fetchall()
        }
        updated_revoked = revoked | db_revoked | {session_id}
        if updated_revoked != revoked or not self._revoked_path.exists():
            self._save_revoked_set(updated_revoked)

        if row["revoked_at"] is None:
            conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE session_id = ?",
                (_now_iso(), session_id),
            )
        conn.execute("DELETE FROM access_tokens WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM refresh_tokens WHERE session_id = ?", (session_id,))
        self._prune_expired_tokens(conn, _now_ts())
        return True

    def revoke_session(self, session_id: str) -> bool:
        if not isinstance(session_id, str) or not session_id:
            return False
        with self._write() as conn:
            return self._revoke_session_in_tx(conn, session_id)

    def revoke_token_by_raw(self, raw_token: str) -> bool:
        if not isinstance(raw_token, str) or not raw_token:
            return False
        token_hash = _hash_secret(raw_token)
        with self._write() as conn:
            row = conn.execute(
                "SELECT session_id FROM access_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT session_id FROM refresh_tokens WHERE token_hash = ?",
                    (token_hash,),
                ).fetchone()
            if row is None:
                return False
            session_id = row["session_id"]
            if not isinstance(session_id, str) or not session_id:
                return False
            return self._revoke_session_in_tx(conn, session_id)


class ArondirOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """OAuth 2.1 authorization server provider with interactive consent, PKCE, and static tokens."""

    def __init__(self, store: AuthStore | Path) -> None:
        self.store = store if isinstance(store, AuthStore) else AuthStore(Path(store))

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.store.get_client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.save_client(client_info)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not client.client_id:
            raise AuthorizeError("unauthorized_client", "client_id is required")
        if not isinstance(params.code_challenge, str) or not params.code_challenge.strip():
            raise AuthorizeError("invalid_request", "PKCE S256 code_challenge is required")
        if params.scopes is not None:
            unknown = [s for s in params.scopes if s not in MCP_SCOPES]
            if unknown:
                raise AuthorizeError("invalid_scope", f"unsupported scope(s): {', '.join(unknown)}")
            requested_scopes = list(dict.fromkeys(params.scopes))
        else:
            requested_scopes = list(MCP_SCOPES)
        record = self.store.create_pending_consent(
            client=client,
            params=params,
            requested_scopes=requested_scopes,
        )
        return f"/oauth/consent?request={record['request_id']}"

    def get_pending_consent(self, request_id: str) -> dict[str, Any] | None:
        return self.store.get_pending_consent(request_id)

    def approve_consent(
        self,
        request_id: str,
        *,
        csrf_token: str,
        selected_scopes: list[str],
        selected_repos: list[str] | None,
        max_scopes: list[str],
        allow_auto_merge: bool,
    ) -> str:
        return self.store.approve_consent(
            request_id,
            csrf_token=csrf_token,
            selected_scopes=selected_scopes,
            selected_repos=selected_repos,
            max_scopes=max_scopes,
            allow_auto_merge=allow_auto_merge,
        )

    def deny_consent(self, request_id: str, *, csrf_token: str) -> str:
        return self.store.deny_consent(request_id, csrf_token=csrf_token)

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> AuthorizationCode | None:
        if not client.client_id:
            return None
        entry = self.store.load_authorization_code(client.client_id, authorization_code)
        if entry is None:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=list(entry.get("scopes", [])),
            expires_at=float(entry["expires_at"]),
            client_id=entry["client_id"],
            code_challenge=entry["code_challenge"],
            redirect_uri=AnyUrl(entry["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(entry["redirect_uri_provided_explicitly"]),
            resource=entry.get("resource"),
        )

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        if not client.client_id:
            raise TokenError("invalid_client", "client_id is required")
        return self.store.exchange_authorization_code(client.client_id, authorization_code.code)

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> RefreshToken | None:
        if not client.client_id:
            return None
        entry = self.store.load_refresh_token(client.client_id, refresh_token)
        if entry is None:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=entry["client_id"],
            scopes=list(entry.get("scopes", [])),
            expires_at=int(entry["expires_at"]) if entry.get("expires_at") is not None else None,
            resource=entry.get("resource"),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if not client.client_id:
            raise TokenError("invalid_client", "client_id is required")
        return self.store.exchange_refresh_token(client.client_id, refresh_token.token, scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        entry = self.store.load_access_token_record(token)
        if entry is None:
            return None
        return AccessToken(
            token=token,
            client_id=entry["client_id"],
            scopes=list(entry.get("scopes", [])),
            expires_at=int(entry["expires_at"]) if entry.get("expires_at") is not None else None,
            resource=entry.get("resource"),
        )

    def get_session_context(self, token: str) -> dict[str, Any] | None:
        return self.store.get_session_context(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.store.revoke_token_by_raw(token.token)

    def create_static_token(
        self,
        label: str,
        scopes: list[str],
        repos: list[str] | None,
        *,
        max_scopes: list[str],
        allow_auto_merge: bool,
    ) -> dict[str, Any]:
        return self.store.create_static_token(
            label,
            scopes,
            repos,
            max_scopes=max_scopes,
            allow_auto_merge=allow_auto_merge,
        )

    def list_sessions(self) -> list[dict[str, Any]]:
        return self.store.list_sessions()

    def revoke_session(self, session_id: str) -> bool:
        return self.store.revoke_session(session_id)
