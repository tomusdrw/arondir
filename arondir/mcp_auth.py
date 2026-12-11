"""MCP OAuth 2.1 provider, scoped sessions, static tokens, and atomic file-backed auth store."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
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


def _read_json_dict(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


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


class _FileLock:
    """Class-based exclusive file lock (avoids contextlib generator __traceback__ mutation on frozen exceptions)."""

    def __init__(self, directory: Path, lock_path: Path) -> None:
        self._directory = directory
        self._lock_path = lock_path
        self._fd: int | None = None

    def __enter__(self) -> None:
        _mkdir_private(self._directory)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.chmod(self._lock_path, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:
            os.close(fd)
            raise
        self._fd = fd

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


class AuthStore:
    """File-backed atomic auth store guarded by mcp-auth/.lock."""

    def __init__(self, mcp_auth_dir: Path) -> None:
        self.mcp_auth_dir = Path(mcp_auth_dir)
        _mkdir_private(self.mcp_auth_dir)
        self._lock_path = self.mcp_auth_dir / ".lock"
        self._clients_path = self.mcp_auth_dir / "clients.json"
        self._consents_path = self.mcp_auth_dir / "consents.json"
        self._codes_path = self.mcp_auth_dir / "codes.json"
        self._sessions_path = self.mcp_auth_dir / "sessions.json"
        self._tokens_path = self.mcp_auth_dir / "tokens.json"
        self._revoked_path = self.mcp_auth_dir / "revoked.json"

    def _locked(self) -> _FileLock:
        return _FileLock(self.mcp_auth_dir, self._lock_path)

    def _load_clients(self) -> dict[str, dict[str, Any]]:
        raw = _read_json_dict(self._clients_path).get("clients")
        return dict(raw) if isinstance(raw, dict) else {}

    def _save_clients(self, clients: dict[str, dict[str, Any]]) -> None:
        _atomic_write_json(self._clients_path, {"clients": clients})

    def _load_consents(self) -> dict[str, dict[str, Any]]:
        raw = _read_json_dict(self._consents_path).get("requests")
        return dict(raw) if isinstance(raw, dict) else {}

    def _save_consents(self, requests: dict[str, dict[str, Any]]) -> None:
        _atomic_write_json(self._consents_path, {"requests": requests})

    def _load_codes(self) -> dict[str, dict[str, Any]]:
        raw = _read_json_dict(self._codes_path).get("codes")
        return dict(raw) if isinstance(raw, dict) else {}

    def _save_codes(self, codes: dict[str, dict[str, Any]]) -> None:
        _atomic_write_json(self._codes_path, {"codes": codes})

    def _load_sessions(self) -> dict[str, dict[str, Any]]:
        raw = _read_json_dict(self._sessions_path).get("sessions")
        return dict(raw) if isinstance(raw, dict) else {}

    def _save_sessions(self, sessions: dict[str, dict[str, Any]]) -> None:
        _atomic_write_json(self._sessions_path, {"sessions": sessions})

    def _load_tokens(self) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        data = _read_json_dict(self._tokens_path)
        access = data.get("access_tokens")
        refresh = data.get("refresh_tokens")
        return (
            dict(access) if isinstance(access, dict) else {},
            dict(refresh) if isinstance(refresh, dict) else {},
        )

    def _save_tokens(
        self,
        access_tokens: dict[str, dict[str, Any]],
        refresh_tokens: dict[str, dict[str, Any]],
    ) -> None:
        now = _now_ts()
        live_access = {
            k: v
            for k, v in access_tokens.items()
            if isinstance(v, dict) and (v.get("expires_at") is None or float(v["expires_at"]) > now)
        }
        live_refresh = {
            k: v
            for k, v in refresh_tokens.items()
            if isinstance(v, dict) and (v.get("expires_at") is None or float(v["expires_at"]) > now)
        }
        _atomic_write_json(
            self._tokens_path,
            {"access_tokens": live_access, "refresh_tokens": live_refresh},
        )

    def _load_revoked_set(self) -> set[str]:
        if not self._revoked_path.exists():
            return set()
        data = json.loads(self._revoked_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("revoked_sessions"), list):
            raise ValueError("corrupt revoked.json")
        return {s for s in data["revoked_sessions"] if isinstance(s, str) and s}

    def _save_revoked_set(self, revoked: set[str]) -> None:
        _atomic_write_json(self._revoked_path, {"revoked_sessions": sorted(revoked)})

    # ---- OAuth clients ----

    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not isinstance(client_id, str) or not client_id:
            return None
        with self._locked():
            record = self._load_clients().get(client_id)
        if not isinstance(record, dict):
            return None
        return OAuthClientInformationFull.model_validate(record)

    def save_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise RegistrationError("invalid_client_metadata", "client_id is required")
        with self._locked():
            clients = self._load_clients()
            clients[client_info.client_id] = client_info.model_dump(mode="json")
            self._save_clients(clients)

    # ---- Pending consent requests ----

    def create_pending_consent(
        self,
        *,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
        requested_scopes: list[str],
    ) -> dict[str, Any]:
        now = _now_ts()
        request_id = _new_secret()
        csrf_token = _new_secret()
        record = {
            "request_id": request_id,
            "client_id": client.client_id,
            "client_name": client.client_name or client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": bool(params.redirect_uri_provided_explicitly),
            "code_challenge": params.code_challenge,
            "state": params.state,
            "requested_scopes": list(requested_scopes),
            "resource": params.resource,
            "csrf_token": csrf_token,
            "created_at": _now_iso(),
            "expires_at": now + CONSENT_TTL_SECONDS,
        }
        with self._locked():
            requests = self._load_consents()
            requests = {k: v for k, v in requests.items() if float(v.get("expires_at", 0)) > now}
            requests[request_id] = record
            self._save_consents(requests)
        return dict(record)

    def get_pending_consent(self, request_id: str) -> dict[str, Any] | None:
        if not isinstance(request_id, str) or not request_id:
            return None
        now = _now_ts()
        with self._locked():
            requests = self._load_consents()
            record = requests.get(request_id)
            if not isinstance(record, dict):
                return None
            if float(record.get("expires_at", 0)) <= now:
                requests.pop(request_id, None)
                self._save_consents(requests)
                return None
            return {
                "request_id": record["request_id"],
                "client_id": record["client_id"],
                "client_name": record["client_name"],
                "redirect_uri": record["redirect_uri"],
                "requested_scopes": list(record.get("requested_scopes", [])),
                "csrf_token": record["csrf_token"],
                "expires_at": record["expires_at"],
                "state": record.get("state"),
                "resource": record.get("resource"),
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
        with self._locked():
            requests = self._load_consents()
            record = requests.get(request_id)
            if not isinstance(record, dict):
                raise ConsentError("unknown or already used consent request")
            if float(record.get("expires_at", 0)) <= now:
                requests.pop(request_id, None)
                self._save_consents(requests)
                raise ConsentError("consent request has expired")
            expected_csrf = record.get("csrf_token", "")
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
            codes = self._load_codes()
            codes = {k: v for k, v in codes.items() if float(v.get("expires_at", 0)) > now}
            codes[code_hash] = {
                "code_hash": code_hash,
                "client_id": record["client_id"],
                "client_name": record["client_name"],
                "scopes": effective_scopes,
                "repos": clean_repos,
                "expires_at": now + AUTH_CODE_TTL_SECONDS,
                "code_challenge": record["code_challenge"],
                "redirect_uri": record["redirect_uri"],
                "redirect_uri_provided_explicitly": bool(record["redirect_uri_provided_explicitly"]),
                "resource": record.get("resource"),
                "created_at": _now_iso(),
            }
            requests.pop(request_id, None)
            self._save_codes(codes)
            self._save_consents(requests)

            return construct_redirect_uri(
                record["redirect_uri"],
                code=raw_code,
                state=record.get("state"),
            )

    def deny_consent(self, request_id: str, *, csrf_token: str) -> str:
        if not isinstance(request_id, str) or not request_id:
            raise ConsentError("invalid consent request")
        now = _now_ts()
        with self._locked():
            requests = self._load_consents()
            record = requests.get(request_id)
            if not isinstance(record, dict):
                raise ConsentError("unknown or already used consent request")
            if float(record.get("expires_at", 0)) <= now:
                requests.pop(request_id, None)
                self._save_consents(requests)
                raise ConsentError("consent request has expired")
            expected_csrf = record.get("csrf_token", "")
            if not isinstance(csrf_token, str) or not hmac.compare_digest(csrf_token, expected_csrf):
                raise ConsentError("invalid CSRF token")
            requests.pop(request_id, None)
            self._save_consents(requests)
            return construct_redirect_uri(
                record["redirect_uri"],
                error="access_denied",
                state=record.get("state"),
            )

    # ---- Authorization codes ----

    def load_authorization_code(self, client_id: str, raw_code: str) -> dict[str, Any] | None:
        if not isinstance(raw_code, str) or not raw_code:
            return None
        code_hash = _hash_secret(raw_code)
        now = _now_ts()
        with self._locked():
            codes = self._load_codes()
            entry = codes.get(code_hash)
            if not isinstance(entry, dict):
                return None
            if not hmac.compare_digest(str(entry.get("code_hash", "")), code_hash):
                return None
            if entry.get("client_id") != client_id:
                return None
            if float(entry.get("expires_at", 0)) <= now:
                codes.pop(code_hash, None)
                self._save_codes(codes)
                return None
            return dict(entry)

    def exchange_authorization_code(self, client_id: str, raw_code: str) -> OAuthToken:
        if not isinstance(raw_code, str) or not raw_code:
            raise TokenError("invalid_grant", "invalid authorization code")
        code_hash = _hash_secret(raw_code)
        now = _now_ts()
        now_iso = _now_iso()
        with self._locked():
            codes = self._load_codes()
            entry = codes.pop(code_hash, None)
            if not isinstance(entry, dict):
                raise TokenError("invalid_grant", "invalid or already used authorization code")
            self._save_codes(codes)
            if entry.get("client_id") != client_id or float(entry.get("expires_at", 0)) <= now:
                raise TokenError("invalid_grant", "expired or mismatched authorization code")

            session_id = f"sess-{secrets.token_urlsafe(18)}"
            scopes = list(entry.get("scopes", []))
            repos = list(entry["repos"]) if entry.get("repos") is not None else None
            resource = entry.get("resource")

            raw_access = _new_secret()
            raw_refresh = _new_secret()
            access_hash = _hash_secret(raw_access)
            refresh_hash = _hash_secret(raw_refresh)
            access_exp = int(now) + ACCESS_TOKEN_TTL_SECONDS
            refresh_exp = int(now) + REFRESH_TOKEN_TTL_SECONDS

            sessions = self._load_sessions()
            sessions[session_id] = {
                "session_id": session_id,
                "kind": "oauth",
                "client_id": client_id,
                "label": entry.get("client_name") or client_id,
                "scopes": scopes,
                "repos": repos,
                "resource": resource,
                "created_at": now_iso,
                "last_used_at": now_iso,
                "revoked_at": None,
            }
            access_tokens, refresh_tokens = self._load_tokens()
            access_tokens[access_hash] = {
                "token_hash": access_hash,
                "session_id": session_id,
                "client_id": client_id,
                "scopes": scopes,
                "repos": repos,
                "resource": resource,
                "expires_at": access_exp,
                "kind": "oauth",
                "created_at": now_iso,
            }
            refresh_tokens[refresh_hash] = {
                "token_hash": refresh_hash,
                "session_id": session_id,
                "client_id": client_id,
                "scopes": scopes,
                "repos": repos,
                "resource": resource,
                "expires_at": refresh_exp,
                "created_at": now_iso,
            }
            self._save_sessions(sessions)
            self._save_tokens(access_tokens, refresh_tokens)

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
        with self._locked():
            _, refresh_tokens = self._load_tokens()
            entry = refresh_tokens.get(refresh_hash)
            if not isinstance(entry, dict):
                return None
            if not hmac.compare_digest(str(entry.get("token_hash", "")), refresh_hash):
                return None
            if entry.get("client_id") != client_id:
                return None
            if entry.get("expires_at") is not None and float(entry["expires_at"]) <= now:
                return None
            session_id = entry.get("session_id")
            sessions = self._load_sessions()
            revoked = self._load_revoked_set()
            session = sessions.get(session_id) if isinstance(session_id, str) else None
            if not isinstance(session, dict) or session.get("revoked_at") is not None or session_id in revoked:
                return None
            return dict(entry)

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
        with self._locked():
            access_tokens, refresh_tokens = self._load_tokens()
            entry = refresh_tokens.get(refresh_hash)
            if not isinstance(entry, dict) or entry.get("client_id") != client_id:
                raise TokenError("invalid_grant", "invalid or already rotated refresh token")
            if entry.get("expires_at") is not None and float(entry["expires_at"]) <= now:
                refresh_tokens.pop(refresh_hash, None)
                self._save_tokens(access_tokens, refresh_tokens)
                raise TokenError("invalid_grant", "refresh token has expired")

            session_id = entry.get("session_id")
            sessions = self._load_sessions()
            revoked = self._load_revoked_set()
            session = sessions.get(session_id) if isinstance(session_id, str) else None
            if not isinstance(session, dict) or session.get("revoked_at") is not None or session_id in revoked:
                refresh_tokens.pop(refresh_hash, None)
                self._save_tokens(access_tokens, refresh_tokens)
                raise TokenError("invalid_grant", "session has been revoked")

            granted_scopes = list(entry.get("scopes", []))
            if requested_scopes:
                for scope in requested_scopes:
                    if scope not in granted_scopes:
                        raise TokenError("invalid_scope", f"scope {scope!r} exceeds refresh token grant")
                effective_scopes = list(dict.fromkeys(requested_scopes))
            else:
                effective_scopes = granted_scopes

            # Rotate: invalidate old refresh token immediately
            refresh_tokens.pop(refresh_hash, None)

            repos = list(entry["repos"]) if entry.get("repos") is not None else None
            resource = entry.get("resource")
            raw_new_access = _new_secret()
            raw_new_refresh = _new_secret()
            new_access_hash = _hash_secret(raw_new_access)
            new_refresh_hash = _hash_secret(raw_new_refresh)
            access_exp = int(now) + ACCESS_TOKEN_TTL_SECONDS
            refresh_exp = int(now) + REFRESH_TOKEN_TTL_SECONDS

            access_tokens[new_access_hash] = {
                "token_hash": new_access_hash,
                "session_id": session_id,
                "client_id": client_id,
                "scopes": effective_scopes,
                "repos": repos,
                "resource": resource,
                "expires_at": access_exp,
                "kind": "oauth",
                "created_at": now_iso,
            }
            refresh_tokens[new_refresh_hash] = {
                "token_hash": new_refresh_hash,
                "session_id": session_id,
                "client_id": client_id,
                "scopes": effective_scopes,
                "repos": repos,
                "resource": resource,
                "expires_at": refresh_exp,
                "created_at": now_iso,
            }
            session["scopes"] = effective_scopes
            session["last_used_at"] = now_iso
            sessions[session_id] = session
            self._save_sessions(sessions)
            self._save_tokens(access_tokens, refresh_tokens)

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
        with self._locked():
            access_tokens, _ = self._load_tokens()
            entry = access_tokens.get(token_hash)
            if not isinstance(entry, dict):
                return None
            if not hmac.compare_digest(str(entry.get("token_hash", "")), token_hash):
                return None
            if entry.get("expires_at") is not None and float(entry["expires_at"]) <= now:
                return None
            session_id = entry.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                return None
            if is_session_revoked(self.mcp_auth_dir, session_id):
                return None
            sessions = self._load_sessions()
            session = sessions.get(session_id)
            if not isinstance(session, dict) or session.get("revoked_at") is not None:
                return None
            if touch:
                now_iso = _now_iso()
                if session.get("last_used_at") != now_iso:
                    session["last_used_at"] = now_iso
                    sessions[session_id] = session
                    self._save_sessions(sessions)
            return dict(entry)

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

        with self._locked():
            sessions = self._load_sessions()
            sessions[session_id] = {
                "session_id": session_id,
                "kind": "static",
                "client_id": STATIC_CLIENT_ID,
                "label": label.strip(),
                "scopes": effective_scopes,
                "repos": clean_repos,
                "resource": None,
                "created_at": now_iso,
                "last_used_at": None,
                "revoked_at": None,
            }
            access_tokens, refresh_tokens = self._load_tokens()
            access_tokens[token_hash] = {
                "token_hash": token_hash,
                "session_id": session_id,
                "client_id": STATIC_CLIENT_ID,
                "scopes": effective_scopes,
                "repos": clean_repos,
                "resource": None,
                "expires_at": None,
                "kind": "static",
                "created_at": now_iso,
            }
            self._save_sessions(sessions)
            self._save_tokens(access_tokens, refresh_tokens)

        return {
            "token": raw_token,
            "session_id": session_id,
            "kind": "static",
            "label": label.strip(),
            "scopes": effective_scopes,
            "repos": list(clean_repos) if clean_repos is not None else None,
            "created_at": now_iso,
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._locked():
            sessions = self._load_sessions()
            revoked = self._load_revoked_set()
        items: list[dict[str, Any]] = []
        for sid, entry in sessions.items():
            if not isinstance(entry, dict):
                continue
            is_revoked = entry.get("revoked_at") is not None or sid in revoked
            items.append(
                {
                    "session_id": sid,
                    "kind": entry.get("kind"),
                    "client_id": entry.get("client_id"),
                    "label": entry.get("label"),
                    "scopes": list(entry.get("scopes", [])),
                    "repos": list(entry["repos"]) if entry.get("repos") is not None else None,
                    "created_at": entry.get("created_at"),
                    "last_used_at": entry.get("last_used_at"),
                    "revoked_at": entry.get("revoked_at"),
                    "active": not is_revoked,
                }
            )
        items.sort(key=lambda item: (item.get("created_at") or "", item.get("session_id") or ""), reverse=True)
        return items

    def _revoke_session_locked(self, session_id: str) -> bool:
        sessions = self._load_sessions()
        session = sessions.get(session_id)
        if not isinstance(session, dict):
            return False

        # Persist revocation list first so worker & MCP fail closed even on partial crash.
        revoked = self._load_revoked_set()
        if session_id not in revoked:
            revoked.add(session_id)
            self._save_revoked_set(revoked)

        if session.get("revoked_at") is None:
            session["revoked_at"] = _now_iso()
            sessions[session_id] = session
            self._save_sessions(sessions)

        access_tokens, refresh_tokens = self._load_tokens()
        new_access = {k: v for k, v in access_tokens.items() if v.get("session_id") != session_id}
        new_refresh = {k: v for k, v in refresh_tokens.items() if v.get("session_id") != session_id}
        if len(new_access) != len(access_tokens) or len(new_refresh) != len(refresh_tokens):
            self._save_tokens(new_access, new_refresh)
        return True

    def revoke_session(self, session_id: str) -> bool:
        if not isinstance(session_id, str) or not session_id:
            return False
        with self._locked():
            return self._revoke_session_locked(session_id)

    def revoke_token_by_raw(self, raw_token: str) -> bool:
        if not isinstance(raw_token, str) or not raw_token:
            return False
        token_hash = _hash_secret(raw_token)
        with self._locked():
            access_tokens, refresh_tokens = self._load_tokens()
            entry = access_tokens.get(token_hash) or refresh_tokens.get(token_hash)
            if not isinstance(entry, dict):
                return False
            session_id = entry.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                return False
            return self._revoke_session_locked(session_id)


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
