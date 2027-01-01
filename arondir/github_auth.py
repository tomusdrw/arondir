"""Controller credentials for GitHub.com, scoped to a single task and subprocess."""
import http.client
import json
import os
import re
import time
from datetime import datetime
from functools import cached_property, lru_cache
from pathlib import Path
from threading import RLock
from urllib.parse import quote

import jwt

APP_KEY_ENV = "ARONDIR_GITHUB_APP_PRIVATE_KEY"
_OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\Z")


class GitHubError(RuntimeError):
    pass


class MissingInstallationError(GitHubError):
    pass


def _normalize_installations(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise GitHubError("Invalid github.app.installations configuration")
    validated = {}
    for owner, inst_id in raw.items():
        if not isinstance(owner, str) or not _OWNER_RE.fullmatch(owner):
            raise GitHubError("Invalid GitHub App installation owner")
        if type(inst_id) is not int or inst_id <= 0:
            raise GitHubError(f"Invalid GitHub App installation ID for {owner}")
        key = owner.lower()
        if key in validated:
            raise GitHubError(f"Duplicate GitHub App installation owner: {owner}")
        validated[key] = inst_id
    return validated


def app_for(config, task):
    settings = config.get("github", {})
    if settings.get(task, settings.get("default", "user")) == "user":
        return None
    app = settings["app"]
    validated = _normalize_installations(app.get("installations"))
    installations = tuple(sorted(validated.items()))
    return _installation(
        app["id"],
        app.get("installation_id"),
        app.get("private_key_file"),
        config.get("github_timeout", 90),
        installations,
    )


@lru_cache(maxsize=8)
def _installation(app_id, installation_id, key_file, timeout, installations=()):
    # A new workflow is built for every poll. Reuse tokens only in this process.
    return GitHubApp(app_id, installation_id, key_file, timeout, installations=dict(installations))


def github_env(app=None, *, remote=True, repo=None, owner=None, installation_id=None):
    env = os.environ.copy()
    env.pop(APP_KEY_ENV, None)
    if not remote or app:
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
    if remote:
        env.update(GH_PROMPT_DISABLED="1", GH_HOST="github.com")
        if app:
            target = repo if repo is not None else owner
            if installation_id is not None:
                env["GH_TOKEN"] = app.token(installation_id=installation_id)
            elif target is not None:
                env["GH_TOKEN"] = app.token(target)
            else:
                env["GH_TOKEN"] = app.token()
    return env


class GitHubApp:
    def __init__(self, app_id, installation_id, key_file, timeout, *, installations=None):
        if type(app_id) is not int or app_id <= 0:
            raise GitHubError("Invalid GitHub App ID")
        if installation_id is not None and (type(installation_id) is not int or installation_id <= 0):
            raise GitHubError("Invalid GitHub App installation ID")
        self.app_id = app_id
        self.installation_id = installation_id
        self.installations = _normalize_installations(installations)
        self.key_file = key_file
        self.timeout = timeout
        # The worker and the configuration editor can use these installations concurrently.
        self._lock = RLock()
        self._login = None
        self._tokens = {}

    @property
    def scope_key(self):
        if not self.installations:
            return [self.app_id, self.installation_id]
        return [
            self.app_id,
            self.installation_id,
            [[owner, inst_id] for owner, inst_id in sorted(self.installations.items())],
        ]

    @staticmethod
    def _extract_owner(repo_or_owner):
        if not isinstance(repo_or_owner, str):
            return None
        owner = repo_or_owner.strip().split("/", 1)[0].lower()
        return owner or None

    def all_installation_ids(self):
        ids = []
        if self.installation_id is not None:
            ids.append(self.installation_id)
        for owner in sorted(self.installations):
            inst_id = self.installations[owner]
            if inst_id not in ids:
                ids.append(inst_id)
        return ids

    def installation_id_for(self, repo_or_owner=None):
        owner = self._extract_owner(repo_or_owner)
        if owner is not None and owner in self.installations:
            return self.installations[owner]
        if self.installation_id is not None:
            return self.installation_id
        if owner is None:
            ids = self.all_installation_ids()
            if len(ids) == 1:
                return ids[0]
            if not ids:
                raise MissingInstallationError("No GitHub App installation configured")
            raise MissingInstallationError("No GitHub App installation selected for an owner-less request")
        raise MissingInstallationError(f"No GitHub App installation configured for {owner}")

    def _jwt(self):
        now = int(time.time())
        try:
            if self.key_file:
                key = Path(self.key_file).read_bytes()
            else:
                key = os.environ.get(APP_KEY_ENV, "").replace("\\n", "\n").encode()
            if not key:
                raise GitHubError(f"Set {APP_KEY_ENV} or github.app.private_key_file")
            return jwt.encode({"iss": str(self.app_id), "iat": now - 60, "exp": now + 540},
                              key, algorithm="RS256")
        except (OSError, ValueError, TypeError, jwt.PyJWTError):
            raise GitHubError("Cannot sign with the configured GitHub App private key") from None

    def _request(self, method, path, bearer):
        # Keep the app JWT out of argv, CLI logs, redirects and exception messages.
        conn = http.client.HTTPSConnection("api.github.com", timeout=self.timeout)
        try:
            conn.request(method, path, headers={"Authorization": f"Bearer {bearer}",
                                               "User-Agent": "arondir", "Accept": "application/vnd.github+json"})
            response = conn.getresponse()
            if response.status not in (200, 201):
                # Keep these distinct from HTTP errors for the actual issue or PR operation.
                status = response.status
                if status == 401:
                    self.invalidate(bearer)
                if status == 429 or (status == 403 and (
                    response.getheader("Retry-After") or response.getheader("X-RateLimit-Remaining") == "0"
                )):
                    reason = "rate limit exceeded"
                elif 500 <= status < 600:
                    reason = "service unavailable"
                else:
                    reason = {401: "authentication failed", 403: "access denied",
                              404: "resource not found or inaccessible"}.get(status, "request failed")
                raise GitHubError(f"GitHub App {reason} (status {status})")
            data = json.loads(response.read())
            if not isinstance(data, dict):
                raise GitHubError("Invalid GitHub App authentication response")
            return data
        except (http.client.HTTPException, OSError, ValueError):
            raise GitHubError("Could not read GitHub App authentication response") from None
        finally:
            conn.close()

    def token(self, repo_or_owner=None, *, installation_id=None):
        inst_id = installation_id if installation_id is not None else self.installation_id_for(repo_or_owner)
        with self._lock:
            cached = self._tokens.get(inst_id)
            if not cached or cached[1] <= time.time() + 120:
                return self._refresh(inst_id)
            return cached[0]

    def _refresh(self, inst_id):
        bearer = self._jwt()
        app = self._request("GET", "/app", bearer)
        slug = app.get("slug")
        if (app.get("id") != self.app_id or not isinstance(slug, str)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", slug)):
            raise GitHubError("Cannot verify the configured GitHub App identity")
        login = f"{slug}[bot]"
        if self._login and self._login != login:
            raise GitHubError("GitHub App identity changed during the run")
        result = self._request("POST", f"/app/installations/{inst_id}/access_tokens", bearer)
        try:
            expiry = datetime.fromisoformat(result["expires_at"])
        except (ValueError, KeyError, TypeError):
            raise GitHubError("Missing or invalid GitHub App installation token expiry") from None
        token = result.get("token")
        if (expiry.tzinfo is None or expiry.timestamp() <= time.time() + 120
                or not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token)):
            raise GitHubError("Invalid or expiring GitHub App installation token")
        self._login = login
        self._tokens[inst_id] = (token, expiry.timestamp())
        return token

    def _app_token(self):
        ids = self.all_installation_ids()
        if not ids:
            raise MissingInstallationError("No GitHub App installation configured")
        return self.token(installation_id=ids[0])

    def login(self):
        self._app_token()
        return self._login

    def invalidate(self, rejected):
        # A slow request may fail after another thread has refreshed the token.
        with self._lock:
            for inst_id, (tok, _) in list(self._tokens.items()):
                if tok == rejected:
                    del self._tokens[inst_id]

    @cached_property
    def commit_email(self):
        login = self.login()
        bot = self._request("GET", f"/users/{quote(login)}", self._app_token())
        if (bot.get("login") != login or bot.get("type") != "Bot"
                or type(bot.get("id")) is not int or bot["id"] <= 0):
            raise GitHubError("Cannot verify the GitHub App bot account")
        return f'{bot["id"]}+{login}@users.noreply.github.com'
