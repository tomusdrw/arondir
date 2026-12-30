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


class GitHubError(RuntimeError):
    pass


def app_for(config, task):
    settings = config.get("github", {})
    if settings.get(task, settings.get("default", "user")) == "user":
        return None
    app = settings["app"]
    return _installation(app["id"], app["installation_id"], app.get("private_key_file"),
                         config.get("github_timeout", 90))


@lru_cache(maxsize=4)
def _installation(app_id, installation_id, key_file, timeout):
    # A new workflow is built for every poll. Reuse tokens only in this process.
    return GitHubApp(app_id, installation_id, key_file, timeout)


def github_env(app=None, *, remote=True):
    env = os.environ.copy()
    env.pop(APP_KEY_ENV, None)
    if not remote or app:
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
    if remote:
        env.update(GH_PROMPT_DISABLED="1", GH_HOST="github.com")
        if app:
            env["GH_TOKEN"] = app.token()
    return env


class GitHubApp:
    def __init__(self, app_id, installation_id, key_file, timeout):
        self.app_id = app_id
        self.installation_id = installation_id
        self.key_file = key_file
        self.timeout = timeout
        # The worker and the configuration editor can use this installation concurrently.
        self._lock = RLock()
        self._login = None
        self._token = None
        self._expires_at = 0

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

    def token(self):
        with self._lock:
            if not self._token or self._expires_at <= time.time() + 120:
                self._refresh()
            return self._token

    def _refresh(self):
        bearer = self._jwt()
        app = self._request("GET", "/app", bearer)
        slug = app.get("slug")
        if (app.get("id") != self.app_id or not isinstance(slug, str)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", slug)):
            raise GitHubError("Cannot verify the configured GitHub App identity")
        login = f"{slug}[bot]"
        if self._login and self._login != login:
            raise GitHubError("GitHub App identity changed during the run")
        result = self._request("POST", f"/app/installations/{self.installation_id}/access_tokens", bearer)
        try:
            expiry = datetime.fromisoformat(result["expires_at"])
        except (ValueError, KeyError, TypeError):
            raise GitHubError("Missing or invalid GitHub App installation token expiry") from None
        token = result.get("token")
        if (expiry.tzinfo is None or expiry.timestamp() <= time.time() + 120
                or not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token)):
            raise GitHubError("Invalid or expiring GitHub App installation token")
        self._login, self._token, self._expires_at = login, token, expiry.timestamp()

    def login(self):
        self.token()
        return self._login

    def invalidate(self, rejected):
        # A slow request may fail after another thread has refreshed the token.
        with self._lock:
            if self._token == rejected:
                self._token = None

    @cached_property
    def commit_email(self):
        login = self.login()
        bot = self._request("GET", f"/users/{quote(login)}", self.token())
        if (bot.get("login") != login or bot.get("type") != "Bot"
                or type(bot.get("id")) is not int or bot["id"] <= 0):
            raise GitHubError("Cannot verify the GitHub App bot account")
        return f'{bot["id"]}+{login}@users.noreply.github.com'
