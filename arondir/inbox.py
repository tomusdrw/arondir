"""Shared volume-subpath inbox, attachments, and public-state protocol."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from arondir.config import MCP_SCOPES, MERGE_METHODS

SCHEMA_VERSION = 1
MAX_ATTACHMENTS = 20
MAX_ATTACHMENT_BYTES = 131072
MAX_TOTAL_ATTACHMENT_BYTES = 524288
MAX_COMMAND_BYTES = 1024 * 1024
MAX_QUEUE_INDEX_BYTES = 8 * 1024 * 1024
MAX_LOG_READ_BYTES = 256 * 1024
MAX_LOG_FILES_SCAN = 50
DEFER_BASE_SECONDS = 5.0
DEFER_MAX_SECONDS = 300.0

_VALID_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
_COMMAND_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")
_RUN_LOG_RE = re.compile(r"^run-([0-9a-f]{32})\.jsonl\Z")
_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
_PR_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/pull/[1-9][0-9]*/?\Z",
    re.IGNORECASE | re.ASCII,
)


class InboxError(ValueError):
    """Raised when an inbox command, job identifier, or attachment fails validation."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_private(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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


def _atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    _atomic_write_text(
        path,
        json.dumps(data, sort_keys=True, ensure_ascii=False, default=str) + "\n",
        mode=mode,
    )


def _read_json(path: Path, *, max_bytes: int = MAX_COMMAND_BYTES) -> Any | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        if path.lstat().st_size > max_bytes:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _dashboard_origin(value: object) -> str:
    """Only accept an HTTP(S) origin, including an optional port and trailing slash."""
    if not isinstance(value, str) or not re.fullmatch(
        r"https?://(?:[a-z0-9][a-z0-9.-]*|\[[a-f0-9:.]+\])(?::[0-9]{1,5})?/?", value, re.I | re.ASCII,
    ):
        return ""
    try:
        return value.rstrip("/") if urlsplit(value).port != 0 else ""
    except ValueError:
        return ""


def publish_dashboard_url(inbox_dir: Path, public_url: str | None) -> None:
    """Share the web container's configured address, never a request's Host header."""
    if inbox_dir.is_symlink():
        return
    path = inbox_dir / "dashboard-url.json"
    if origin := _dashboard_origin(public_url):
        _atomic_write_json(path, origin)
    else:
        path.unlink(missing_ok=True)


def dashboard_url(inbox_dir: Path) -> str:
    if value := os.environ.get("ARONDIR_MCP_PUBLIC_URL"):
        return _dashboard_origin(value.strip())
    if inbox_dir.is_symlink():
        return ""
    value = _read_json(inbox_dir / "dashboard-url.json", max_bytes=512)
    return _dashboard_origin(value)


def _is_valid_id(value: object) -> bool:
    return isinstance(value, str) and bool(_VALID_ID.fullmatch(value))


def _validate_id(value: object, field: str = "job_id") -> str:
    if not _is_valid_id(value):
        raise InboxError(f"invalid {field}")
    return str(value)


def _repo_from_pr_url(pr_url: object) -> str | None:
    if not isinstance(pr_url, str):
        return None
    match = _PR_URL_RE.fullmatch(pr_url)
    return match.group(1) if match else None


def _repo_allowed(repo: str | None, patterns: list[str]) -> bool:
    if not isinstance(repo, str) or "/" not in repo:
        return False
    repo_low = repo.lower()
    owner_low = repo_low.split("/", 1)[0]
    for pattern in patterns:
        if not isinstance(pattern, str):
            continue
        pat_low = pattern.lower()
        if pat_low == repo_low:
            return True
        if pat_low.endswith("/*") and pat_low[:-2] == owner_low:
            return True
    return False


def _normalize_attachment_path(raw_path: object) -> str:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path or "\\" in raw_path:
        raise InboxError("attachment path must be a non-empty relative POSIX path")
    if raw_path.startswith("/") or raw_path.endswith("/"):
        raise InboxError(f"attachment path must be a relative file path: {raw_path!r}")
    parts: list[str] = []
    for segment in raw_path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise InboxError(f"attachment path cannot traverse parent directories: {raw_path!r}")
        parts.append(segment)
    if not parts:
        raise InboxError(f"attachment path must name a file: {raw_path!r}")
    return "/".join(parts)


def validate_attachments(attachments: list[dict] | None) -> list[dict]:
    """Validate attachment metadata, relative POSIX paths, and size/count bounds."""
    if attachments is None:
        return []
    if not isinstance(attachments, list):
        raise InboxError("attachments must be a list")
    if len(attachments) > MAX_ATTACHMENTS:
        raise InboxError(f"at most {MAX_ATTACHMENTS} attachments are allowed")

    validated: list[dict] = []
    seen_paths: set[str] = set()
    total_bytes = 0

    for item in attachments:
        if not isinstance(item, dict):
            raise InboxError("each attachment must be an object")
        norm_path = _normalize_attachment_path(item.get("path"))
        if norm_path in seen_paths:
            raise InboxError(f"duplicate attachment path: {norm_path}")

        content = item.get("content")
        if not isinstance(content, str):
            raise InboxError(f"attachment {norm_path!r} content must be a UTF-8 string")
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise InboxError(f"attachment {norm_path!r} is not valid UTF-8") from exc

        size = len(encoded)
        if size > MAX_ATTACHMENT_BYTES:
            raise InboxError(
                f"attachment {norm_path!r} exceeds {MAX_ATTACHMENT_BYTES} bytes"
            )
        total_bytes += size
        if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
            raise InboxError(
                f"total attachment size exceeds {MAX_TOTAL_ATTACHMENT_BYTES} bytes"
            )

        description = item.get("description")
        if description is not None and not isinstance(description, str):
            raise InboxError(f"attachment {norm_path!r} description must be a string")

        seen_paths.add(norm_path)
        entry: dict[str, Any] = {"path": norm_path, "content": content}
        if description is not None:
            entry["description"] = description
        validated.append(entry)

    # Reject file/directory prefix collisions such as "a" alongside "a/b.txt".
    for path in seen_paths:
        prefix = path
        while "/" in prefix:
            prefix = prefix.rsplit("/", 1)[0]
            if prefix in seen_paths:
                raise InboxError(f"attachment path conflicts with directory prefix: {prefix}")

    return validated


def is_session_revoked(mcp_auth_dir: Path, session_id: str) -> bool:
    """Safely check whether session_id is listed in <mcp_auth_dir>/revoked.json."""
    if not isinstance(session_id, str) or not session_id:
        return False
    revoked_path = Path(mcp_auth_dir) / "revoked.json"
    if revoked_path.is_symlink():
        return True
    try:
        raw = revoked_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError):
        return True
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return True
    if not isinstance(data, dict):
        return True
    revoked = data.get("revoked_sessions", [])
    if not isinstance(revoked, list):
        return True
    return session_id in revoked


def _job_summary(entry: dict) -> dict:
    summary = {
        "job_id": entry.get("job_id"),
        "job_type": entry.get("job_type"),
        "status": entry.get("status"),
        "stage": entry.get("stage"),
        "target_repo": entry.get("target_repo"),
        "title": entry.get("title"),
        "pr_url": entry.get("pr_url"),
        "source_issue_url": entry.get("source_issue_url"),
        "auto_merge": bool(entry.get("auto_merge", False)),
        "merge_method": entry.get("merge_method"),
        "blocker": entry.get("blocker"),
        "progress_summary": entry.get("progress_summary"),
        "progress": entry.get("progress") if isinstance(entry.get("progress"), dict) else {},
        "artifacts": entry.get("artifacts") if isinstance(entry.get("artifacts"), list) else [],
        "created_at": entry.get("created_at"),
        "updated_at": entry.get("updated_at"),
        "idempotency_key": entry.get("idempotency_key"),
        "command_id": entry.get("command_id"),
    }
    if "pending_commands" in entry:
        summary["pending_commands"] = entry["pending_commands"]
    return summary


def _waiting_job(job: dict) -> bool:
    return (job.get("status") in ("queued", "in_progress") and not job.get("blocker")
            and job.get("stage") in ("waiting_for_dependency", "queued", "planning", "implementing",
                                     "reviewing", "researching"))


def _pending_submit_projection(cmd: dict) -> dict:
    payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
    target_repo = payload.get("target_repo") or _repo_from_pr_url(payload.get("pr_url"))
    created_at = cmd.get("created_at")
    plan = cmd.get("plan") if isinstance(cmd.get("plan"), dict) else {}
    waiting = bool(plan.get("depends_on"))
    return {
        "schema_version": SCHEMA_VERSION,
        "job_id": cmd.get("job_id"),
        "job_type": payload.get("job_type", "implementation"),
        "status": "queued",
        "stage": "waiting_for_dependency" if waiting else "queued",
        "target_repo": target_repo,
        "title": payload.get("title"),
        "pr_url": payload.get("pr_url"),
        "source_issue_url": payload.get("source_issue_url"),
        "auto_merge": bool(payload.get("auto_merge", False)),
        "merge_method": payload.get("merge_method"),
        "blocker": None,
        "progress_summary": "Waiting for earlier tasks" if waiting else "Queued in inbox",
        "progress": {},
        "artifacts": [],
        "events": [],
        "attachments_manifest": cmd.get("attachments_manifest") or [],
        "idempotency_key": cmd.get("idempotency_key"),
        "command_id": cmd.get("command_id"),
        "created_at": created_at,
        "updated_at": created_at,
    }


def _sorted_json_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        p for p in directory.iterdir()
        if p.is_file() and not p.is_symlink() and p.name.endswith(".json") and not p.name.startswith(".")
    )


def _pending_files(directory: Path) -> list[Path]:
    """Ordinary commands and atomically published plans share the same ordering."""
    files = _sorted_json_files(directory)
    for group in directory.glob("plan-*"):
        if not group.is_symlink() and re.fullmatch(r"plan-[a-f0-9]{32}", group.name):
            try:
                files.extend(_sorted_json_files(group))
            except FileNotFoundError:
                pass  # The worker just drained the group.
    return sorted(files, key=lambda p: p.name)


class InboxClient:
    """Credential-free client for reading public-state/logs and submitting inbox commands."""

    def __init__(self, inbox_dir: Path, public_state_dir: Path, logs_dir: Path) -> None:
        self.inbox_dir = Path(inbox_dir)
        self.pending_dir = self.inbox_dir / "pending"
        self.attachments_dir = self.inbox_dir / "attachments"
        self.public_state_dir = Path(public_state_dir)
        self.jobs_dir = self.public_state_dir / "jobs"
        self.submissions_dir = self.public_state_dir / "submissions"
        self.logs_dir = Path(logs_dir)

    def capabilities(self) -> dict:
        """Read non-secret policy from public-state/capabilities.json and derive worker_busy."""
        caps = _read_json(self.public_state_dir / "capabilities.json")
        if not isinstance(caps, dict):
            caps = {
                "schema_version": SCHEMA_VERSION,
                "allowed_repos": [],
                "supported_job_types": [],
                "allow_auto_merge": False,
                "auto_merge_require_checks": True,
                "allow_pr_maintenance": False,
                "merge_check_settle_seconds": 60,
                "allowed_merge_methods": list(MERGE_METHODS),
                "default_merge_method": "squash",
                "max_scopes": list(MCP_SCOPES),
                "autoresearch": {
                    "enabled": False,
                    "default_max_iterations": 25,
                    "max_iterations_limit": 100,
                    "default_max_minutes": 60,
                    "max_minutes_limit": 480,
                    "default_open_pr": True,
                },
                "worker_busy": False,
                "worker_ready": False,
            }
        else:
            caps = dict(caps)
            caps.setdefault("worker_ready", True)
            if not isinstance(caps.get("autoresearch"), dict):
                caps["autoresearch"] = {
                    "enabled": "autoresearch" in (caps.get("supported_job_types") or []),
                    "default_max_iterations": 25,
                    "max_iterations_limit": 100,
                    "default_max_minutes": 60,
                    "max_minutes_limit": 480,
                    "default_open_pr": True,
                }
        status = _read_json(self.public_state_dir / "worker-status.json")
        if isinstance(status, dict) and isinstance(status.get("worker_busy"), bool):
            caps["worker_busy"] = status["worker_busy"]
        else:
            caps["worker_busy"] = bool(caps.get("worker_busy", False))
        caps.setdefault("workers", 1)
        caps["active_workers"] = status.get("active_workers", 0) if isinstance(status, dict) else 0
        return caps

    def _pending_command_repo(self, cmd: dict) -> str | None:
        payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
        repo = payload.get("target_repo") or _repo_from_pr_url(
            payload.get("pr_url") or payload.get("source_pr_url")
        )
        if isinstance(repo, str) and repo:
            return repo
        job_id = cmd.get("job_id")
        if not _is_valid_id(job_id):
            return None
        job_data = _read_json(self.jobs_dir / f"{job_id}.json")
        if isinstance(job_data, dict) and isinstance(job_data.get("target_repo"), str):
            return job_data["target_repo"]
        for other_path in _pending_files(self.pending_dir):
            other = _read_json(other_path)
            if isinstance(other, dict) and other.get("command_type") == "submit" and other.get("job_id") == job_id:
                other_payload = other.get("payload") if isinstance(other.get("payload"), dict) else {}
                other_repo = other_payload.get("target_repo") or _repo_from_pr_url(
                    other_payload.get("pr_url") or other_payload.get("source_pr_url")
                )
                if isinstance(other_repo, str) and other_repo:
                    return other_repo
        return None

    def _find_by_idempotency_key(
        self,
        idempotency_key: str,
        command_type: str,
        session_repos: list[str] | None = None,
    ) -> dict | None:
        if command_type == "submit":
            for path in _sorted_json_files(self.jobs_dir):
                if not _is_valid_id(path.stem):
                    continue
                data = _read_json(path)
                if isinstance(data, dict):
                    if session_repos is not None and not _repo_allowed(data.get("target_repo"), session_repos):
                        continue
                    mcp_meta = data.get("mcp") if isinstance(data.get("mcp"), dict) else {}
                    if data.get("idempotency_key") == idempotency_key or mcp_meta.get("idempotency_key") == idempotency_key:
                        job_id = data.get("job_id")
                        if _is_valid_id(job_id):
                            return {
                                "command_id": data.get("command_id"),
                                "job_id": job_id,
                                "status": data.get("status", "queued"),
                                "deduplicated": True,
                            }
        for path in _pending_files(self.pending_dir):
            cmd = _read_json(path)
            if (
                isinstance(cmd, dict)
                and cmd.get("idempotency_key") == idempotency_key
                and cmd.get("command_type") == command_type
                and _is_valid_id(cmd.get("job_id"))
            ):
                if session_repos is not None and not _repo_allowed(self._pending_command_repo(cmd), session_repos):
                    continue
                return {
                    "command_id": cmd.get("command_id"),
                    "job_id": cmd.get("job_id"),
                    "status": "queued",
                    "deduplicated": True,
                }
        return None

    def enqueue_command(
        self,
        command_type: str,
        *,
        job_id: str,
        session_id: str,
        granted_scopes: list[str],
        session_repos: list[str] | None,
        payload: dict,
        idempotency_key: str | None = None,
        attachments: list[dict] | None = None,
    ) -> dict:
        """Validate attachments/inputs, deduplicate idempotency_key, and enqueue command atomically."""
        if not isinstance(command_type, str) or not _COMMAND_TYPE_RE.fullmatch(command_type):
            raise InboxError("invalid command_type")
        clean_job_id = _validate_id(job_id, "job_id")
        if not isinstance(session_id, str) or not session_id:
            raise InboxError("invalid session_id")
        if not isinstance(granted_scopes, list) or not all(isinstance(s, str) for s in granted_scopes):
            raise InboxError("granted_scopes must be a list of strings")
        if session_repos is not None and (
            not isinstance(session_repos, list) or not all(isinstance(r, str) for r in session_repos)
        ):
            raise InboxError("session_repos must be a list of strings or None")
        if not isinstance(payload, dict):
            raise InboxError("payload must be an object")
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key):
            raise InboxError("idempotency_key must be a non-empty string or None")

        clean_attachments = validate_attachments(attachments)

        if idempotency_key is not None:
            existing = self._find_by_idempotency_key(
                idempotency_key,
                command_type,
                session_repos=session_repos,
            )
            if existing is not None:
                return existing

        _mkdir_private(self.pending_dir)
        _mkdir_private(self.attachments_dir)

        attachments_manifest: list[dict[str, Any]] = []
        created_att_dir = False
        job_att_dir = self.attachments_dir / clean_job_id
        if job_att_dir.is_symlink():
            raise InboxError("invalid job attachment directory")
        if clean_attachments:
            _mkdir_private(job_att_dir)
            created_att_dir = True
            base_resolved = job_att_dir.resolve()
            try:
                for att in clean_attachments:
                    dest = job_att_dir / att["path"]
                    if not dest.resolve().is_relative_to(base_resolved):
                        raise InboxError(f"attachment escapes job directory: {att['path']}")
                    _atomic_write_text(dest, att["content"], mode=0o600)
                    entry: dict[str, Any] = {
                        "path": att["path"],
                        "size_bytes": len(att["content"].encode("utf-8")),
                    }
                    if "description" in att:
                        entry["description"] = att["description"]
                    attachments_manifest.append(entry)
            except Exception:
                shutil.rmtree(job_att_dir, ignore_errors=True)
                raise

        try:
            return self._write_command(
                self.pending_dir, command_type, clean_job_id, session_id, granted_scopes,
                session_repos, payload, idempotency_key, attachments_manifest,
            )
        except Exception:
            if created_att_dir:
                shutil.rmtree(job_att_dir, ignore_errors=True)
            raise

    def enqueue_plan(self, plan_id: str, jobs: list[dict], session_id: str, session_repos: list[str] | None) -> None:
        """Publish all confirmed commands with a single rename. Job IDs are allocated by Chat."""
        if not re.fullmatch(r"[a-f0-9]{32}", plan_id):
            raise InboxError("invalid plan_id")
        _mkdir_private(self.pending_dir)
        with tempfile.TemporaryDirectory(dir=self.pending_dir, prefix=".plan-") as tmp:
            for job in jobs:
                job_id = _validate_id(job["job_id"])
                self._write_command(
                    Path(tmp), "submit", job_id, session_id, ["jobs:submit"], session_repos,
                    job["payload"], job_id, [], plan={"id": plan_id, **job["dependencies"]},
                )
            os.rename(tmp, self.pending_dir / f"plan-{plan_id}")
            _fsync_dir(self.pending_dir)

    @staticmethod
    def _write_command(
        directory: Path, command_type: str, job_id: str, session_id: str, granted_scopes: list[str],
        session_repos: list[str] | None, payload: dict, idempotency_key: str | None,
        attachments_manifest: list[dict], *, plan: dict | None = None,
    ) -> dict:
        command_id = f"cmd-{uuid.uuid4().hex[:24]}"
        created = datetime.now(UTC)
        stamp = created.strftime("%Y%m%dT%H%M%S%fZ")
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "command_id": command_id,
            "command_type": command_type,
            "created_at": created.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "job_id": job_id,
            "session_id": session_id,
            "granted_scopes": list(granted_scopes),
            "session_repos": list(session_repos) if session_repos is not None else None,
            "idempotency_key": idempotency_key,
            "payload": payload,
            "attachments_manifest": attachments_manifest,
        }
        if plan is not None:
            envelope["plan"] = plan
        _atomic_write_json(directory / f"{stamp}-{uuid.uuid4().hex[:12]}.json", envelope)
        return {
            "command_id": command_id,
            "job_id": job_id,
            "status": "queued",
            "deduplicated": False,
        }

    def queue_jobs(self, running_ids: set[str]) -> dict[str, dict]:
        """Read only waiting rows and live monitors, plus commands awaiting ingestion."""
        path = self.public_state_dir / "queue-jobs.json"
        jobs = _read_json(path, max_bytes=MAX_QUEUE_INDEX_BYTES)
        if jobs is None and not path.exists():
            jobs = {}
        if not isinstance(jobs, dict) or not all(
            _is_valid_id(key) and isinstance(job, dict) and _waiting_job(job) for key, job in jobs.items()
        ):
            raise InboxError("Invalid queue index")
        # A PR monitor can run after its assignment left the waiting queue.
        for job_id in running_ids - jobs.keys():
            if _is_valid_id(job_id):
                row = _read_json(self.jobs_dir / f"{job_id}.json")
                if isinstance(row, dict) and row.get("job_id") == job_id:
                    jobs[job_id] = row
        return self._merge_pending(jobs)

    def _collect_jobs(self) -> dict[str, dict]:
        jobs: dict[str, dict] = {}
        for path in _sorted_json_files(self.jobs_dir):
            if not _is_valid_id(path.stem):
                continue
            data = _read_json(path)
            if isinstance(data, dict) and data.get("job_id") == path.stem:
                jobs[path.stem] = dict(data)

        for path in _sorted_json_files(self.submissions_dir):
            if not _is_valid_id(path.stem):
                continue
            data = _read_json(path)
            if not isinstance(data, dict):
                continue
            job_id = data.get("job_id")
            if data.get("command_type") in (None, "submit") and _is_valid_id(job_id) and job_id not in jobs:
                jobs[job_id] = dict(data)

        return self._merge_pending(jobs)

    def _merge_pending(self, jobs: dict[str, dict]) -> dict[str, dict]:
        for path in _pending_files(self.pending_dir):
            cmd = _read_json(path)
            if not isinstance(cmd, dict):
                continue
            job_id = cmd.get("job_id")
            if not _is_valid_id(job_id):
                continue
            if cmd.get("command_type") == "submit" and job_id not in jobs:
                jobs[job_id] = _pending_submit_projection(cmd)
            if job_id in jobs:
                jobs[job_id].setdefault("pending_commands", []).append({
                    "command_id": cmd.get("command_id"),
                    "command_type": cmd.get("command_type"),
                    "created_at": cmd.get("created_at"),
                })

        return jobs

    def list_jobs(
        self,
        *,
        status: str | None = None,
        job_type: str | None = None,
        target_repo: str | None = None,
        allowed_repos: list[str] | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """List MCP jobs merging public projections, pending submits, and submission rejections."""
        if limit <= 0:
            return []
        bounded_limit = min(int(limit), 100)
        results: list[dict] = []
        for entry in self._collect_jobs().values():
            repo = entry.get("target_repo")
            if allowed_repos is not None and not _repo_allowed(repo, allowed_repos):
                continue
            if status is not None and entry.get("status") != status:
                continue
            if job_type is not None and entry.get("job_type") != job_type:
                continue
            if target_repo is not None and (repo or "").lower() != target_repo.lower():
                continue
            results.append(_job_summary(entry))

        results.sort(
            key=lambda item: (item.get("updated_at") or item.get("created_at") or "", item.get("job_id") or ""),
            reverse=True,
        )
        return results[:bounded_limit]

    def get_job(
        self,
        job_id: str,
        *,
        include_events: bool = True,
        include_artifacts: bool = False,
    ) -> dict | None:
        """Return full sanitized projection for an MCP job, or None if invalid/unknown."""
        if not _is_valid_id(job_id):
            return None
        pending_cmds: list[dict] = []
        pending_submit: dict | None = None
        for path in _pending_files(self.pending_dir):
            cmd = _read_json(path)
            if isinstance(cmd, dict) and cmd.get("job_id") == job_id:
                pending_cmds.append({
                    "command_id": cmd.get("command_id"),
                    "command_type": cmd.get("command_type"),
                    "created_at": cmd.get("created_at"),
                })
                if pending_submit is None and cmd.get("command_type") == "submit":
                    pending_submit = _pending_submit_projection(cmd)

        entry: dict | None = None
        proj_path = self.jobs_dir / f"{job_id}.json"
        data = _read_json(proj_path)
        if isinstance(data, dict) and data.get("job_id") == job_id:
            entry = dict(data)
        elif pending_submit is not None:
            entry = pending_submit
        else:
            sub = _read_json(self.submissions_dir / f"{job_id}.json")
            if isinstance(sub, dict) and sub.get("job_id") == job_id:
                entry = dict(sub)

        if entry is None:
            return None

        if pending_cmds:
            entry["pending_commands"] = pending_cmds

        if include_events:
            if not isinstance(entry.get("events"), list):
                entry["events"] = []
        else:
            entry.pop("events", None)

        if include_artifacts:
            if not isinstance(entry.get("artifacts"), list):
                entry["artifacts"] = []
        else:
            entry.pop("artifacts", None)

        return entry

    def get_job_logs(
        self,
        job_id: str,
        *,
        run_id: str | None = None,
        tail: int = 100,
    ) -> list[dict]:
        """Return JSONL trace entries strictly matching a known MCP job_id."""
        if not _is_valid_id(job_id):
            return []
        job_proj = self.get_job(job_id, include_events=False, include_artifacts=False)
        if job_proj is None:
            return []
        if (
            isinstance(tail, bool)
            or not isinstance(tail, (int, float))
            or (isinstance(tail, float) and (not math.isfinite(tail) or not tail.is_integer()))
            or tail <= 0
            or not self.logs_dir.is_dir()
        ):
            return []
        bounded_tail = max(1, min(int(tail), 500))

        if run_id is not None:
            if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
                return []
            candidate = self.logs_dir / f"run-{run_id}.jsonl"
            log_paths = [candidate] if candidate.is_file() and not candidate.is_symlink() else []
        else:
            entries_by_name: dict[str, tuple[int, str, Path]] = {}
            for path in self.logs_dir.iterdir():
                if not _RUN_LOG_RE.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                    continue
                try:
                    entries_by_name[path.name] = (path.stat().st_mtime_ns, path.name, path)
                except FileNotFoundError:
                    continue
            # Scan newest files first (bounded by MAX_LOG_FILES_SCAN) and always include
            # known run files recorded on this job so idle serve() passes never hide them.
            selected: dict[str, tuple[int, str, Path]] = {
                name: entry
                for entry in sorted(entries_by_name.values(), reverse=True)[:MAX_LOG_FILES_SCAN]
                for name in (entry[1],)
            }
            raw_run_ids = job_proj.get("run_ids")
            if isinstance(raw_run_ids, list):
                for rid in raw_run_ids[-MAX_LOG_FILES_SCAN:]:
                    if not isinstance(rid, str) or not _RUN_ID_RE.fullmatch(rid):
                        continue
                    fname = f"run-{rid}.jsonl"
                    if fname in selected:
                        continue
                    if fname in entries_by_name:
                        selected[fname] = entries_by_name[fname]
            log_paths = [path for _, _, path in sorted(selected.values(), reverse=True)]

        collected: list[dict] = []
        for path in log_paths:
            if len(collected) >= bounded_tail:
                break
            try:
                with path.open("rb") as stream:
                    end = stream.seek(0, os.SEEK_END)
                    start = max(0, end - MAX_LOG_READ_BYTES)
                    stream.seek(start)
                    if start > 0:
                        # Skip only a partial leading line; keep it when start is line-aligned.
                        stream.seek(start - 1)
                        aligned = stream.read(1) == b"\n"
                        stream.seek(start)
                        if not aligned:
                            stream.readline(end - start)
                    chunk = stream.read(MAX_LOG_READ_BYTES)
            except OSError:
                continue
            for raw_line in reversed(chunk.splitlines()):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and (
                    record.get("job") == job_id or record.get("job_id") == job_id
                ):
                    collected.append(record)
                    if len(collected) >= bounded_tail:
                        break

        collected.reverse()
        return collected


class InboxWorker:
    """Worker-side inbox consumer and public-state projection writer."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.inbox_dir = self.data_dir / "inbox"
        self.pending_dir = self.inbox_dir / "pending"
        self.processed_dir = self.inbox_dir / "processed"
        self.rejected_dir = self.inbox_dir / "rejected"
        self.attachments_dir = self.inbox_dir / "attachments"
        self.public_state_dir = self.data_dir / "public-state"
        self.jobs_dir = self.public_state_dir / "jobs"
        self.submissions_dir = self.public_state_dir / "submissions"
        self.mcp_auth_dir = self.data_dir / "mcp-auth"
        self.logs_dir = self.data_dir / "logs"
        self._projection_lock = Lock()

    def ensure_dirs(self) -> None:
        """Create shared inbox, public-state, mcp-auth, and logs directories with mode 0o700."""
        for directory in (
            self.data_dir,
            self.inbox_dir,
            self.pending_dir,
            self.processed_dir,
            self.rejected_dir,
            self.attachments_dir,
            self.public_state_dir,
            self.jobs_dir,
            self.submissions_dir,
            self.mcp_auth_dir,
            self.logs_dir,
        ):
            _mkdir_private(directory)

    def write_capabilities(
        self,
        config: dict,
        supported_job_types: list[str],
        *,
        worker_busy: bool = False,
    ) -> None:
        """Atomically write non-secret policy to public-state/capabilities.json."""
        _mkdir_private(self.public_state_dir)
        mcp_cfg = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
        ar_cfg = config.get("autoresearch") if isinstance(config.get("autoresearch"), dict) else {}
        caps = {
            "schema_version": SCHEMA_VERSION,
            "enabled": bool(mcp_cfg.get("enabled", False)),
            "run_diagnosis": True,
            "git_queue": bool(config.get("specs_url")),
            "allowed_repos": list(config.get("allowed_repos", [])),
            "supported_job_types": list(supported_job_types),
            "allow_auto_merge": bool(mcp_cfg.get("allow_auto_merge", False)),
            "auto_merge_require_checks": bool(mcp_cfg.get("auto_merge_require_checks", True)),
            "allow_pr_maintenance": bool(mcp_cfg.get("allow_pr_maintenance", True)),
            "merge_check_settle_seconds": int(mcp_cfg.get("merge_check_settle_seconds", 60)),
            "allowed_merge_methods": list(mcp_cfg.get("allowed_merge_methods", list(MERGE_METHODS))),
            "default_merge_method": str(mcp_cfg.get("default_merge_method", "squash")),
            "max_scopes": list(mcp_cfg.get("max_scopes", list(MCP_SCOPES))),
            "autoresearch": {
                "enabled": bool(ar_cfg.get("enabled", True)),
                "default_max_iterations": ar_cfg.get("default_max_iterations", 25),
                "max_iterations_limit": ar_cfg.get("max_iterations_limit", 100),
                "default_max_minutes": ar_cfg.get("default_max_minutes", 60),
                "max_minutes_limit": ar_cfg.get("max_minutes_limit", 480),
                "default_open_pr": bool(ar_cfg.get("default_open_pr", True)),
            },
            "worker_busy": bool(worker_busy),
            "workers": config.get("workers", 1),
            "updated_at": _now(),
        }
        # Recover an interrupted publication or upgrade before advertising readiness.
        with self._projection_lock:
            self._publish_queue(self._job_summaries())
        _atomic_write_json(self.public_state_dir / "capabilities.json", caps)
        self.set_worker_busy(worker_busy)

    def set_worker_busy(self, busy: bool, *, command=None, run_id=None, work_type=None, repo=None,
                        url=None, running=None) -> None:
        """Atomically update public-state/worker-status.json."""
        _mkdir_private(self.public_state_dir)
        details = {"command": command, "run_id": run_id, "work_type": work_type, "repo": repo, "url": url}
        _atomic_write_json(
            self.public_state_dir / "worker-status.json",
            {
                "schema_version": SCHEMA_VERSION,
                "worker_busy": bool(busy),
                "active_workers": len(running) if running is not None else int(bool(work_type)),
                "running": running or [],
                "updated_at": _now(),
                **{k: v for k, v in details.items() if busy and v},
            },
        )

    def pending_files(self) -> list[Path]:
        """Return sorted pending command file paths."""
        return _pending_files(self.pending_dir)

    @staticmethod
    def _is_deferred(cmd: dict, now_ts: float) -> bool:
        retry_after = cmd.get("retry_after_ts")
        return (
            isinstance(retry_after, (int, float))
            and not isinstance(retry_after, bool)
            and (not isinstance(retry_after, float) or math.isfinite(retry_after))
            and now_ts < retry_after
        )

    def due_pending_files(self, now_ts: float | None = None, *, busy_ids=()) -> list[Path]:
        """Return pending command files that are ready to process (excluding backed-off deferrals)."""
        current = time.time() if now_ts is None else float(now_ts)
        due: list[Path] = []
        for path in self.pending_files():
            data = _read_json(path)
            if isinstance(data, dict):
                if self._is_deferred(data, current) or (
                    isinstance(data.get("job_id"), str) and data["job_id"] in busy_ids
                ):
                    continue
            due.append(path)
        return due

    def _quarantine(self, path: Path, rejection: dict, sub_key: str) -> None:
        _mkdir_private(self.rejected_dir)
        _mkdir_private(self.submissions_dir)
        safe_key = sub_key if _is_valid_id(sub_key) else f"rej-{uuid.uuid4().hex[:24]}"
        _atomic_write_json(self.submissions_dir / f"{safe_key}.json", rejection)
        os.replace(path, self.rejected_dir / path.name)
        _fsync_dir(self.rejected_dir)

    def cancel_waiting_task(self, job_id: str, check_target: Callable[[str], None]) -> bool:
        """A deferred submission has an ID before it has an assignment record."""
        for path in self.pending_files():
            cmd = _read_json(path)
            if not isinstance(cmd, dict) or cmd.get("command_type") != "submit" or cmd.get("job_id") != job_id:
                continue
            entry = _pending_submit_projection(cmd)
            check_target(entry["target_repo"].lower())
            summary = "Cancelled while waiting for earlier tasks"
            entry.update(status="cancelled", stage="cancelled", progress_summary=summary, updated_at=_now())
            self.write_job_projection(entry)
            os.replace(path, self.processed_dir / path.name)
            _fsync_dir(self.processed_dir)
            staged = self.attachments_dir / job_id
            if staged.is_dir() and not staged.is_symlink():
                shutil.rmtree(staged, ignore_errors=True)
            return True
        return False

    def drain_pending(self, handler: Callable[[dict], tuple[bool | None, str | None]], *, busy_ids=()) -> int:
        """Drain pending commands, quarantining malformed JSON or rejected commands."""
        _mkdir_private(self.processed_dir)
        _mkdir_private(self.rejected_dir)
        _mkdir_private(self.submissions_dir)
        accepted_count = 0

        pending = self.pending_files()
        for path in pending:
            try:
                if path.lstat().st_size > MAX_COMMAND_BYTES:
                    self._quarantine(
                        path,
                        {
                            "schema_version": SCHEMA_VERSION,
                            "status": "rejected",
                            "stage": "rejected",
                            "blocker": f"command exceeds maximum size of {MAX_COMMAND_BYTES} bytes",
                            "reason": f"command exceeds maximum size of {MAX_COMMAND_BYTES} bytes",
                            "command_file": path.name,
                            "rejected_at": _now(),
                        },
                        path.stem,
                    )
                    continue
                raw = path.read_text(encoding="utf-8")
                cmd = json.loads(raw)
            except FileNotFoundError:
                continue  # A cancellation may have consumed a later command.
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._quarantine(
                    path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "status": "rejected",
                        "stage": "rejected",
                        "blocker": f"malformed command JSON: {exc}",
                        "reason": f"malformed command JSON: {exc}",
                        "command_file": path.name,
                        "rejected_at": _now(),
                    },
                    path.stem,
                )
                continue

            if not isinstance(cmd, dict):
                self._quarantine(
                    path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "status": "rejected",
                        "stage": "rejected",
                        "blocker": "command envelope must be a JSON object",
                        "reason": "command envelope must be a JSON object",
                        "command_file": path.name,
                        "rejected_at": _now(),
                    },
                    path.stem,
                )
                continue

            # Keep controls visible to the running job's pre-write checks. An
            # in-memory checkpoint must never overwrite a consumed cancellation.
            if isinstance(cmd.get("job_id"), str) and cmd["job_id"] in busy_ids:
                continue
            now_ts = time.time()
            if self._is_deferred(cmd, now_ts):
                continue

            try:
                accepted, reason = handler(cmd)
            except ValueError as exc:
                accepted, reason = False, str(exc)
            except Exception as exc:
                accepted, reason = False, f"handler failed: {type(exc).__name__}: {exc}"

            if accepted is True:
                os.replace(path, self.processed_dir / path.name)
                _fsync_dir(self.processed_dir)
                accepted_count += 1
            elif accepted is None:
                # Transient deferral (e.g. coordination store unavailable): stamp exponential
                # backoff and leave in pending/ so serve() does not spin on a failing remote.
                raw_attempts = cmd.get("defer_attempts")
                attempts = (raw_attempts + 1) if (type(raw_attempts) is int and raw_attempts >= 0) else 1
                delay = min(DEFER_MAX_SECONDS, DEFER_BASE_SECONDS * (2 ** min(attempts - 1, 10)))
                cmd["defer_attempts"] = attempts
                cmd["retry_after_ts"] = time.time() + delay
                if isinstance(reason, str) and reason:
                    cmd["last_defer_reason"] = reason
                _atomic_write_json(path, cmd)
                continue
            else:
                payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
                ctype = cmd.get("command_type")
                if ctype in (None, "submit") and _is_valid_id(cmd.get("job_id")):
                    sub_key = cmd["job_id"]
                elif _is_valid_id(cmd.get("command_id")):
                    sub_key = cmd["command_id"]
                else:
                    sub_key = path.stem
                target_repo = payload.get("target_repo") or _repo_from_pr_url(payload.get("pr_url"))
                now = _now()
                self._quarantine(
                    path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "job_id": cmd.get("job_id"),
                        "command_id": cmd.get("command_id"),
                        "command_type": ctype,
                        "job_type": payload.get("job_type"),
                        "target_repo": target_repo,
                        "title": payload.get("title"),
                        "pr_url": payload.get("pr_url"),
                        "source_issue_url": payload.get("source_issue_url"),
                        "auto_merge": bool(payload.get("auto_merge", False)),
                        "merge_method": payload.get("merge_method"),
                        "status": "rejected",
                        "stage": "rejected",
                        "blocker": reason or "command rejected",
                        "reason": reason or "command rejected",
                        "idempotency_key": cmd.get("idempotency_key"),
                        "created_at": cmd.get("created_at"),
                        "updated_at": now,
                        "rejected_at": now,
                    },
                    sub_key,
                )

        for group in {path.parent for path in pending if path.parent != self.pending_dir}:
            try:
                group.rmdir()
            except OSError:
                pass  # Deferred commands still live here.
        return accepted_count

    def has_pending_control(self, job_id: str) -> dict[str, bool]:
        """Scan pending commands without consuming them for mid-pass cancel or auto-merge disarm."""
        cancel = False
        disable_auto_merge = False
        if not _is_valid_id(job_id):
            return {"cancel": False, "disable_auto_merge": False}

        for path in self.pending_files():
            cmd = _read_json(path)
            if not isinstance(cmd, dict) or cmd.get("job_id") != job_id:
                continue
            ctype = cmd.get("command_type")
            if ctype == "cancel":
                cancel = True
            elif ctype == "steer":
                payload = cmd.get("payload")
                if isinstance(payload, dict) and payload.get("auto_merge") is False:
                    disable_auto_merge = True

        return {"cancel": cancel, "disable_auto_merge": disable_auto_merge}

    def write_job_projection(self, projection: dict) -> None:
        """Publish the job and refresh both public indexes under a single writer lock."""
        with self._projection_lock:
            self._publish_job(projection)

    def _job_summaries(self):
        for path in _sorted_json_files(self.jobs_dir):
            if _is_valid_id(path.stem):
                data = _read_json(path)
                if isinstance(data, dict) and data.get("job_id") == path.stem:
                    yield _job_summary(data)

    def _publish_queue(self, summaries) -> None:
        fields = ("job_type", "status", "stage", "target_repo", "created_at", "pr_url", "source_issue_url")
        jobs = {
            job["job_id"]: {**{key: job.get(key) for key in fields}, "title": str(job.get("title") or "")[:256]}
            for job in summaries if _waiting_job(job)
        }
        path = self.public_state_dir / "queue-jobs.json"
        if _read_json(path, max_bytes=MAX_QUEUE_INDEX_BYTES) != jobs:
            _atomic_write_json(path, jobs)

    def _publish_job(self, projection: dict) -> None:
        if not isinstance(projection, dict):
            raise InboxError("projection must be an object")
        job_id = _validate_id(projection.get("job_id"), "job_id")
        _mkdir_private(self.jobs_dir)

        record = dict(projection)
        record.setdefault("schema_version", SCHEMA_VERSION)
        _atomic_write_json(self.jobs_dir / f"{job_id}.json", record)

        summaries = list(self._job_summaries())
        self._publish_queue(summaries)
        summaries.sort(
            key=lambda item: (item.get("updated_at") or item.get("created_at") or "", item.get("job_id") or ""),
            reverse=True,
        )
        _atomic_write_json(
            self.public_state_dir / "index.json",
            {
                "schema_version": SCHEMA_VERSION,
                "updated_at": _now(),
                "jobs": summaries,
            },
        )

    def claim_attachments(self, job_id: str, dest_dir: Path) -> list[dict]:
        """Move validated attachments from inbox/attachments/<job_id>/ to worker-private storage."""
        clean_job_id = _validate_id(job_id, "job_id")
        src_dir = self.attachments_dir / clean_job_id
        if src_dir.is_symlink() or not src_dir.is_dir():
            return []

        src_resolved = src_dir.resolve()
        collected: list[tuple[str, str, int]] = []
        total_bytes = 0

        for root, dirnames, filenames in os.walk(src_dir, followlinks=False):
            root_path = Path(root)
            dirnames[:] = sorted(d for d in dirnames if not (root_path / d).is_symlink())
            for fname in sorted(filenames):
                file_path = root_path / fname
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                if not file_path.resolve().is_relative_to(src_resolved):
                    raise InboxError("attachment symlink escape detected")
                rel_posix = file_path.relative_to(src_dir).as_posix()
                norm_path = _normalize_attachment_path(rel_posix)
                try:
                    stat_size = file_path.lstat().st_size
                except OSError as exc:
                    raise InboxError(f"cannot stat attachment {norm_path!r}") from exc
                if stat_size > MAX_ATTACHMENT_BYTES:
                    raise InboxError(f"attachment {norm_path!r} exceeds {MAX_ATTACHMENT_BYTES} bytes")
                try:
                    text = file_path.read_text(encoding="utf-8")
                except UnicodeDecodeError as exc:
                    raise InboxError(f"attachment {norm_path!r} is not valid UTF-8") from exc
                size = len(text.encode("utf-8"))
                if size > MAX_ATTACHMENT_BYTES:
                    raise InboxError(f"attachment {norm_path!r} exceeds {MAX_ATTACHMENT_BYTES} bytes")
                total_bytes += size
                if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
                    raise InboxError(f"total attachment size exceeds {MAX_TOTAL_ATTACHMENT_BYTES} bytes")
                if len(collected) >= MAX_ATTACHMENTS:
                    raise InboxError(f"at most {MAX_ATTACHMENTS} attachments are allowed")
                collected.append((norm_path, text, size))

        dest_base = Path(dest_dir)
        _mkdir_private(dest_base)
        dest_resolved = dest_base.resolve()
        manifest: list[dict[str, Any]] = []
        for norm_path, text, size in sorted(collected, key=lambda item: item[0]):
            target = dest_base / norm_path
            if not target.resolve().is_relative_to(dest_resolved):
                raise InboxError(f"attachment target escapes destination: {norm_path}")
            _atomic_write_text(target, text, mode=0o600)
            manifest.append({"path": norm_path, "size_bytes": size})

        shutil.rmtree(src_dir, ignore_errors=True)
        return manifest
