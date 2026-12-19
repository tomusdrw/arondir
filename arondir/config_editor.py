"""Worker-side configuration editor. The specs repository is authoritative, the host file is the bootstrap."""

import hashlib
import http.client
import json
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import config
from .autoresearch_store import _ensure_dir, _fsync_dir, contains_credentials
from .config_schema import SCHEMA
from .coordination import specs_git
from .github import REPO, GitHub
from .github_auth import APP_KEY_ENV, app_for
from .sandbox import _endpoint

CONFIG_PATH = "arondir/config.toml"
MAX_CONFIG_BYTES = 64 * 1024
MAX_MESSAGE_CHARS = 4000
CHAT_HISTORY_PAIRS = 5
_MAX_REPLY_BYTES = 512 * 1024
_CONFLICT = "The repository changed. Copy your draft before reloading the saved file."
_PROMPT = """Help the operator edit Arondir TOML. Reply in the user's language.
Return only a JSON object with "reply" (brief explanation) and "text" (the entire
proposed TOML, or null for a question). The latest draft is authoritative.
Preserve unrelated settings, formatting and comments. Make the smallest requested
change. Ask for missing information. Never put credentials into TOML. For repair,
fix the reported error. Preserve owner, data_dir, specs_url, specs_branch and [github.app],
which are set on the host. The operator reviews and saves separately. You cannot
save, run tools, or change the deployment. The schema describes available fields:
""" + json.dumps(SCHEMA)


class EditorError(ValueError):
    def __init__(self, status, message, line=None):
        super().__init__(message)
        self.status = status
        self.line = line


def _error_line(text, message):
    if match := re.search(r"\(at line (\d+), column \d+\)", message):
        return int(match[1])
    if "(at end of document)" in message:
        return text.count("\n") + 1
    field = message.removeprefix("set ").split(" ", 1)[0]
    section = ""
    for line, source in enumerate(text.splitlines(), 1):
        if match := re.match(r"\s*\[([^\]]+)\]", source):
            section = match[1].strip()
            if section == field:
                return line
        elif match := re.match(r"""\s*["']?([\w.-]+)["']?\s*=""", source):
            if (section + "." if section else "") + match[1] == field:
                return line
    return None


def _smtp_settings(email):
    security = email.get("security", "starttls")
    return {
        "username": email.get("username"),
        "host": email.get("host"),
        "security": security,
        "port": email.get("port", 465 if security == "tls" else 587),
    }


def _complete(active, messages):
    # Only the active loopback endpoint can receive a draft. Never follow redirects.
    scheme, host, port, path = _endpoint(active["endpoint"])
    connection = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    timeout = min(active["timeout"], 900)
    deadline = time.monotonic() + timeout
    client = connection(host, port=port, timeout=timeout)
    data = {"model": active["model"], "messages": messages, "stream": False}
    try:
        client.request("POST", path, json.dumps(data), {"Content-Type": "application/json"})
        with client.getresponse() as response:
            if response.status != 200:
                raise EditorError(502, f"The local model returned HTTP {response.status}.")
            raw = bytearray()
            while chunk := response.read1(65536):
                raw.extend(chunk)
                if len(raw) > _MAX_REPLY_BYTES:
                    raise ValueError
                if time.monotonic() >= deadline:
                    raise TimeoutError
        choice = json.loads(raw)["choices"][0]
        if choice.get("finish_reason") not in (None, "stop"):
            raise ValueError
        content = choice["message"]["content"].strip()
        if content.startswith(("```json\n", "```\n")) and content.endswith("```"):
            content = content.partition("\n")[2][:-3]
        answer = json.loads(content)
        reply, proposal = answer["reply"], answer["text"]
        if not isinstance(reply, str) or not reply.strip() or (proposal is not None and not isinstance(proposal, str)):
            raise ValueError
        return reply.strip()[:MAX_MESSAGE_CHARS], proposal
    except EditorError:
        raise
    except TimeoutError:
        raise EditorError(504, "The local model timed out. Try again.") from None
    except (OSError, http.client.HTTPException):
        raise EditorError(502, "Cannot reach the active local model. Try again.") from None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise EditorError(502, "The model returned an incomplete or unreadable proposal.") from None
    finally:
        client.close()


class ConfigEditor:
    def __init__(self, path, bootstrap):
        from .config_chat import EditorChat

        self.path = path.expanduser().absolute()
        self.bootstrap = bootstrap
        url = bootstrap["specs_url"]
        if not url:
            raise EditorError(400, "Set specs_url before enabling configuration sync.")
        branch = bootstrap["specs_branch"]
        remote = urlsplit(url)
        self.github_repo = None
        if remote.hostname == "github.com":
            repo = remote.path.strip("/").removesuffix(".git")
            if not REPO.fullmatch(repo) or repo.split("/")[1] in {".", ".."} or remote.port:
                raise EditorError(400, "Invalid GitHub specifications URL.")
            self.github_repo = repo
        label = self.github_repo or ((remote.hostname or "") + remote.path.removesuffix(".git"))
        self.source = {"config_repo": label, "config_branch": branch, "config_path": CONFIG_PATH,
                       "github": bool(self.github_repo)}
        self.scope = hashlib.sha256(f"{url}\0{branch}\0{CONFIG_PATH}".encode()).hexdigest()
        self.directory = Path(bootstrap["data_dir"]) / "worker-config"
        self.mirror = self.directory / f"{self.scope}.toml"
        self.chat = EditorChat(self.directory / "conversation.sqlite", self.scope)
        self.git_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.pending = None
        self.active = bootstrap
        self.active_text = ""
        email = bootstrap["email"]
        self.secrets = {
            value for name, value in os.environ.items()
            if value and (re.search("password|secret|token|api[_-]?key", name, re.IGNORECASE)
                          or name in (APP_KEY_ENV, email.get("password_env"), email.get("resend_api_key_env")))
        }

    def _check_text(self, text):
        try:
            if not isinstance(text, str) or len(text.encode()) > MAX_CONFIG_BYTES:
                raise UnicodeError
        except UnicodeError:
            raise EditorError(400, "Expected UTF-8 TOML up to 64 KiB.") from None
        if contains_credentials(text) or any(secret in text for secret in self.secrets):
            raise EditorError(400, "Remove credentials first. Use environment variable names only.")

    def validate(self, text):
        self._check_text(text)
        try:
            draft = config.parse(text, self.path, strict=True)
            for key in ("owner", "data_dir", "specs_url", "specs_branch"):
                if draft[key] != self.bootstrap[key]:
                    raise ValueError(f"{key} must match the deployment")
            if draft["rules_file"] and draft["rules_file"] != self.bootstrap["rules_file"]:
                raise ValueError("rules_file must match the host path or be empty")
            for key in ("pi_bin", "extension_path"):
                if draft["autoresearch"][key] != self.bootstrap["autoresearch"][key]:
                    raise ValueError(f"autoresearch.{key} must match the deployment")
            # A change in the repository must never redirect an existing host secret.
            if "app" in draft["github"] and draft["github"]["app"] != self.bootstrap["github"].get("app"):
                raise ValueError("github.app must match the deployment")
            email = draft["email"]
            original = self.bootstrap["email"]
            for key, default in (("password_env", None), ("resend_api_key_env", "RESEND_API_KEY")):
                if email.get(key, default) != original.get(key, default):
                    raise ValueError(f"email.{key} must match the deployment")
            if original.get("username") or email.get("username"):
                deployed = _smtp_settings(original)
                for key, value in _smtp_settings(email).items():
                    if value != deployed[key]:
                        raise ValueError(f"email.{key} for authenticated SMTP must match the deployment")
            return draft
        except (ValueError, TypeError, RuntimeError, OSError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "Invalid configuration or file path."
            raise EditorError(422, message, _error_line(text, message)) from None

    def _revision(self, text, initial=False):
        # Claims and status updates share this branch. Only a change to this file invalidates the draft.
        return hashlib.sha256(f"{self.scope}\0{initial}\0{text}".encode()).hexdigest()

    @contextmanager
    def _repository(self):
        try:
            if self.github_repo:
                repo = GitHub(timeout=8, app=app_for(self.bootstrap, "specs")).repository(self.github_repo)
                if (not isinstance(repo, dict) or repo.get("private") is not True
                        or str(repo.get("full_name")).lower() != self.github_repo.lower()):
                    raise EditorError(403, "Use a private GitHub specifications repository.")
            with specs_git(self.bootstrap, timeout=10) as git:
                yield git
        except EditorError:
            raise
        except (RuntimeError, ValueError, OSError):
            raise EditorError(502, "Cannot verify the specifications repository. Check access and branch.") from None

    def _snapshot(self, git):
        try:
            text = git.read_text(CONFIG_PATH, MAX_CONFIG_BYTES)
        except ValueError:
            raise EditorError(409, f"{CONFIG_PATH} must be a regular UTF-8 file of up to 64 KiB.") from None
        initial = text is None
        if initial:
            if self.mirror.exists():
                raise EditorError(409, "The configuration was removed. Restore it in the specifications repository.")
            text = self.path.read_bytes().decode()
        self._check_text(text)
        return {"text": text, "head": git.head, "initial": initial,
                "revision": self._revision(text, initial)}

    def _store(self, text):
        # The bootstrap may be a read-only bind mount. Keep a private, atomic copy.
        _ensure_dir(self.directory)
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as out:
            tmp = Path(out.name)
            try:
                out.write(text.encode())
                out.flush()
                os.fsync(out.fileno())
                out.close()
                os.replace(tmp, self.mirror)
                _fsync_dir(self.directory)
            finally:
                tmp.unlink(missing_ok=True)

    def start(self, *, persist=True):
        with self._repository() as git:
            saved = self._snapshot(git)
        self.active = self.validate(saved["text"])
        self.active_text = saved["text"]
        if persist:
            _ensure_dir(self.directory)
            if not saved["initial"]:
                self._store(self.active_text)
        return self.active

    def status(self):
        with self.state_lock:
            return {"active": hashlib.sha256(self.active_text.encode()).hexdigest(), "pending": self.pending is not None}

    def inspect(self, body):
        """Describe a submitted draft without fetching Git or changing the user's base revision."""
        text, revision = body.get("text"), body.get("revision")
        if not isinstance(text, str) or not isinstance(revision, str):
            raise EditorError(400, "Missing configuration text or revision.")
        if body.get("validate"):
            self.validate(text)
        return self.source | self.status() | {
            "saved": revision == self._revision(text),
            "initial": revision == self._revision(text, initial=True),
            "digest": hashlib.sha256(text.encode()).hexdigest(),
        }

    @contextmanager
    def _git_operation(self):
        # Never queue slow Git requests behind each other or hold the worker state lock across I/O.
        if not self.git_lock.acquire(blocking=False):
            raise EditorError(409, "Another configuration operation is in progress. Try again.")
        try:
            yield
        finally:
            self.git_lock.release()

    def read(self):
        with self._git_operation(), self._repository() as git:
            saved = self._snapshot(git)
            return saved | self.source | self.status() | {"digest": hashlib.sha256(saved["text"].encode()).hexdigest()}

    def _commit(self, git, text, revision):
        # A concurrent assignment may advance the branch between fetch and push.
        failure = None
        for attempt in range(3):
            saved = self._snapshot(git)
            if not saved["initial"] and saved["text"] == text:
                return git.head
            if revision != saved["revision"]:
                raise EditorError(409, _CONFLICT)
            if failure:
                raise failure
            if attempt == 2:
                break
            try:
                if git.write(CONFIG_PATH, text, message="Update Arondir configuration", create=saved["initial"]):
                    return git.head
                # write() already fetched the new head. Check the file again before retrying.
            except RuntimeError:
                # A lost response can mean the server accepted the push. Read back before reporting failure.
                git.fetch()
                failure = EditorError(502, "Git did not confirm the save. Check branch permissions.")
        raise EditorError(409, "The queue is changing rapidly. Retry Save with the same draft.")

    def save(self, body):
        text = body.get("text")
        self.validate(text)
        if not isinstance(body.get("revision"), str):
            raise EditorError(400, "Missing configuration revision.")
        with self._git_operation():
            if self.status()["pending"]:
                raise EditorError(409, "Wait for the worker to finish applying the configuration.")
            with self._repository() as git:
                head = self._commit(git, text, body["revision"])
            try:
                self._store(text)
            except OSError:
                raise EditorError(503, "Saved in Git. Local copy failed. Retry Save to synchronize.") from None
            return {"revision": self._revision(text), "head": head,
                    "digest": hashlib.sha256(text.encode()).hexdigest(), **self.status()}

    def apply(self, body):
        with self._git_operation():
            with self._repository() as git:
                saved = self._snapshot(git)
            if saved["initial"] or self.status()["pending"] or body.get("revision") != saved["revision"]:
                raise EditorError(409, _CONFLICT)
            if "text" in body and body["text"] != saved["text"]:
                raise EditorError(409, "Save your edits before applying the configuration.")
            draft = self.validate(saved["text"])
            self._store(saved["text"])
            with self.state_lock:
                self.pending = (draft, saved["text"])
            return self.status()

    def activate(self):
        """Called only by the supervisor between passes, never by a request thread."""
        with self.state_lock:
            self.active, self.active_text = self.pending
            self.pending = None
            return self.active

    def prepare_chat(self, body):
        if not isinstance(body, dict):
            raise EditorError(400, "Expected a configuration request.")
        text = body.get("text")
        self._check_text(text)
        messages = body.get("messages")
        if not isinstance(messages, list) or not 1 <= len(messages) <= 2 * CHAT_HISTORY_PAIRS + 1:
            raise EditorError(400, "Invalid configuration conversation length.")
        for turn in messages:
            if (not isinstance(turn, dict) or set(turn) != {"role", "content"}
                    or turn.get("role") not in ("user", "assistant")):
                raise EditorError(400, "Invalid configuration message.")
            value = turn.get("content")
            if not isinstance(value, str) or not value.strip() or len(value) > MAX_MESSAGE_CHARS:
                raise EditorError(400, "Enter a message of up to 4,000 characters.")
            self._check_text(value)
        error = None
        try:
            self.validate(text)
        except EditorError as exc:
            error = str(exc)
        repair = body.get("repair") is True
        if repair and not error:
            raise EditorError(400, "The draft is already valid.")
        prompt = {"request": messages[-1]["content"], "draft": text, "repair": repair, "validation_error": error}
        turns = [{"role": "system", "content": _PROMPT}, *messages[:-1],
                 {"role": "user", "content": json.dumps(prompt)}]
        with self.state_lock:
            active = self.active

        def finish():
            reply, proposal = _complete(active, turns)
            self._check_text(reply)
            if proposal is not None:
                self.validate(proposal)
            elif repair:
                raise EditorError(502, "The model did not return a repaired draft.")
            return {"reply": reply, "text": proposal if proposal != text else None}

        return finish
