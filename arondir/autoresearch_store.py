"""Shared volume store contract and experiment log parser for autoresearch."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
import uuid
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from .config import REPO_NAME

JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
_INBOX_JOB_RE = re.compile(r"job-([0-9a-f]{32})\.json\Z")
_CANCEL_FILE_RE = re.compile(r"cancel-([0-9a-f]{32})\.json\Z")
_STATE_FILE_RE = re.compile(r"([0-9a-f]{32})\.json\Z")
_ACTIVE_STATUSES = frozenset({"queued", "researching", "verifying"})
_MAX_GOAL_BYTES = 32 * 1024
_MAX_CMD_BYTES = 4096
_MAX_PROMPT_BYTES = 64 * 1024
_MAX_LOG_BYTES = 8 * 1024 * 1024
_FORBIDDEN_REF_CHARS = frozenset(" ~^:?*[\\")

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_PRIVATE_KEY_HEADER_RE = re.compile(r"BEGIN [A-Z ]*PRIVATE KEY")
# Start at the delimiter to avoid rescanning long unbroken tool output for a scheme.
_CREDENTIAL_URL_RE = re.compile(r"(://)[^\s/:@]+(?::[^\s/@]*)?@")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[^\s,;\"']+")
_TOKEN_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_)[A-Za-z0-9_-]{8,}")
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])((?:api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|token|secret)\s*[:=]\s*)"
    r"(?:[^\s,;\"']+|\"[^\"]*\"|'[^']*')"
)
# Tool output can contain shell assignments, quoted JSON fields and incomplete
# credentials while streaming. Scrub before clipping to a display-sized tail.
_SENSITIVE_NAME = r"(?:password|passwd|secret|token|api[_-]?key|authorization|cookie)"
_COMMAND_CREDENTIAL_PREFIX = (
    rf"""(?i)(?:(?<![\w-])[\w-]*{_SENSITIVE_NAME}["']?[ \t]*[:=]|--[\w-]{{0,64}}{_SENSITIVE_NAME}[ \t]"""
    r"""|\b(?:bearer|basic)[ \t]|\b(?:gh[pousr]_|github_pat_|sk-))"""
)
COMMAND_CREDENTIAL_RE = re.compile(_COMMAND_CREDENTIAL_PREFIX + r"[^\n]*")
# Preserve labels and context around assignments and Bearer values already masked
# by the precise patterns, while still checking later credentials on the same line.
_UNMASKED_COMMAND_CREDENTIAL_RE = re.compile(
    _COMMAND_CREDENTIAL_PREFIX + r"(?![ \t]*\[redacted\](?=[\s,;]|$))[^\n]*"
)
_LOCAL_PATH_RE = re.compile(r"(?i)(?:/home/|/Users/|/tmp/arondir-|/run/user/)[^\s:\"'<>|;,()\[\]{}]*")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def contains_credentials(text: str) -> bool:
    """Reuse the diagnostic redaction patterns without treating paths as credentials."""
    return any(pattern.search(text) for pattern in (
        _PRIVATE_KEY_HEADER_RE, _CREDENTIAL_URL_RE, _BEARER_RE, _TOKEN_PREFIX_RE,
        _SK_TOKEN_RE, _AWS_KEY_RE, _SECRET_ASSIGN_RE,
    ))


def command_contains_credentials(text: str) -> bool:
    """Apply the session log's stricter shell and quoted-field rules to scripts sent to Pi."""
    return contains_credentials(text) or COMMAND_CREDENTIAL_RE.search(text) is not None


def sanitize_diagnostic_text(text: str | None, *, max_chars: int = 2000, keep_tail: bool = True) -> str:
    """Strip ANSI/control chars, redact secrets and local paths, and bound length."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _ANSI_OSC_RE.sub("", cleaned)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _CTRL_CHARS_RE.sub("", cleaned)
    cleaned = _PRIVATE_KEY_BLOCK_RE.sub("[redacted-key]", cleaned)
    cleaned = _PRIVATE_KEY_HEADER_RE.sub("[redacted]", cleaned)
    cleaned = _CREDENTIAL_URL_RE.sub(r"\1[redacted]@", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [redacted]", cleaned)
    cleaned = _TOKEN_PREFIX_RE.sub("[redacted]", cleaned)
    cleaned = _SK_TOKEN_RE.sub("[redacted]", cleaned)
    cleaned = _AWS_KEY_RE.sub("[redacted]", cleaned)
    cleaned = _SECRET_ASSIGN_RE.sub(r"\1[redacted]", cleaned)
    cleaned = _UNMASKED_COMMAND_CREDENTIAL_RE.sub("[redacted]", cleaned)
    cleaned = _LOCAL_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = cleaned.strip()
    if max_chars <= 0:
        return ""
    if len(cleaned) > max_chars:
        return cleaned[-max_chars:] if keep_tail else cleaned[:max_chars]
    return cleaned


def _open_regular_nofollow(target: Path | str, *, dir_fd: int | None = None, label: str = "") -> int:
    """Open a regular file non-blocking without following symlinks; reject FIFOs/sockets/dirs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    display = label or str(target)
    try:
        fd = os.open(target, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symbolic link: {display}") from exc
        if exc.errno == errno.EISDIR:
            raise ValueError(f"expected file, got directory: {display}") from exc
        if exc.errno == errno.ENOTDIR:
            raise ValueError(f"expected directory in path: {display}") from exc
        raise
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f"expected regular file: {display}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_prompt_summary(work_dir: Path, *, max_chars: int = 1500) -> str:
    """Read work_dir/.auto/prompt.md safely without following symlinks and sanitize it."""
    root = Path(work_dir)
    _check_not_symlink(root)
    if not root.exists() or not root.is_dir():
        return ""
    auto_dir = root / ".auto"
    _check_not_symlink(auto_dir)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(auto_dir, os.O_RDONLY | os.O_DIRECTORY | nofollow)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symbolic link: {auto_dir}") from exc
        if exc.errno == errno.ENOTDIR:
            raise ValueError(f"expected directory: {auto_dir}") from exc
        raise
    try:
        try:
            file_fd = _open_regular_nofollow("prompt.md", dir_fd=dir_fd, label=str(auto_dir / "prompt.md"))
        except FileNotFoundError:
            return ""
    finally:
        os.close(dir_fd)
    with os.fdopen(file_fd, "rb") as stream:
        raw = stream.read(_MAX_PROMPT_BYTES)
    return sanitize_diagnostic_text(raw.decode("utf-8", errors="replace"), max_chars=max_chars, keep_tail=False)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _require_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        raise ValueError("invalid job_id: expected 32 lowercase hex characters")
    return job_id


def _check_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symbolic link: {path}")


def _ensure_dir(directory: Path) -> Path:
    _check_not_symlink(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_not_symlink(directory)
    if not directory.is_dir():
        raise ValueError(f"expected directory: {directory}")
    os.chmod(directory, 0o700)
    return directory


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_json(directory: Path, filename: str, payload: dict, *, exclusive: bool = False) -> Path:
    _ensure_dir(directory)
    target = directory / filename
    _check_not_symlink(target)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=directory,
        prefix=f".{filename}.",
        suffix=".tmp",
        delete=False,
    ) as tmp:
        tmp_path = Path(tmp.name)
        try:
            os.chmod(tmp_path, 0o600)
            json.dump(payload, tmp, sort_keys=True, default=str, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            _check_not_symlink(target)
            if exclusive:
                os.link(tmp_path, target)
            else:
                os.replace(tmp_path, target)
            _fsync_dir(directory)
        finally:
            tmp_path.unlink(missing_ok=True)
    return target


def _read_json_file(path: Path, *, missing_ok: bool = False) -> dict | None:
    _check_not_symlink(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symbolic link: {path}") from exc
        if exc.errno == errno.EISDIR:
            raise ValueError(f"expected file, got directory: {path}") from exc
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"expected JSON object in {path}")
    return data


@dataclass(frozen=True)
class ExperimentSessionRow:
    """Only the last complete Pi attempt can receive a learning note."""

    timestamp: int | float | str
    row_id: int
    fingerprint: int


@dataclass
class ExperimentLogCursor:
    """Source identity and session numbering for one observed log generation."""

    source: tuple[int, int]
    mtime_ns: int
    ctime_ns: int
    size: int
    fingerprint: bytes
    offset: int = -1  # Start of the last complete attempt, independent of session logging.
    change: Literal["new", "append", "rewrite"] = "new"
    count: int = 0
    session_row: ExperimentSessionRow | None = None
    # The session counter can span multiple windows. Only a full log gives an exact total.
    total_attempts: int | None = None
    first_attempt: tuple | None = None

    def incomplete_rewrite_of(self, previous: ExperimentLogCursor) -> bool:
        """A new first run can establish a genuinely shorter history in the same file."""
        if (self.first_attempt is not None and previous.first_attempt is not None
                and self.first_attempt != previous.first_attempt):
            return False
        if self.total_attempts is None or previous.total_attempts is None:
            # Pi edits the last run in place. Its start stays fixed as the
            # note grows or shrinks, even when the visible window moves.
            return self.offset < previous.offset
        # A partial learning note can already exceed the old file size, while
        # a fully written replacement note can be shorter than its predecessor.
        return self.total_attempts < previous.total_attempts


@dataclass(frozen=True)
class _LogWindow:
    head: bytes
    offset: int
    tail: bytes

    @property
    def header(self) -> bytes:
        return self.head[:self.head.find(b"\n") + 1]

    def lines(self) -> Iterator[tuple[int, str]]:
        if header := self.header:
            yield 0, header.decode("utf-8", errors="replace")
        offset = self.offset
        for raw in self.tail.splitlines(keepends=True):
            yield offset, raw.decode("utf-8", errors="replace")
            offset += len(raw)

    def fingerprint(self) -> bytes:
        digest = hashlib.sha256(self.head)
        digest.update(self.tail)
        return digest.digest()


def _read_log_window(fd: int, size: int) -> _LogWindow:
    """Read the bounded header and tail at a fixed end position on the same file."""
    if size <= _MAX_LOG_BYTES:
        return _LogWindow(b"", 0, os.pread(fd, size, 0))
    head = os.pread(fd, min(size, 4096), 0)
    # Start one byte earlier so a line exactly at the boundary survives.
    start = size - _MAX_LOG_BYTES - 1
    raw = os.pread(fd, _MAX_LOG_BYTES + 1, start)
    newline = raw.find(b"\n")
    offset = newline + 1 if newline >= 0 else len(raw)
    return _LogWindow(head, start + offset, raw[offset:])


def _open_experiment_log_fd(root: Path) -> int | None:
    _check_not_symlink(root)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    auto_dir = root / ".auto"
    _check_not_symlink(auto_dir)
    try:
        dir_fd = os.open(auto_dir, os.O_RDONLY | os.O_DIRECTORY | nofollow)
    except FileNotFoundError:
        dir_fd = None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symbolic link: {auto_dir}") from exc
        if exc.errno == errno.ENOTDIR:
            raise ValueError(f"expected directory: {auto_dir}") from exc
        raise
    if dir_fd is not None:
        try:
            return _open_regular_nofollow("log.jsonl", dir_fd=dir_fd, label=str(auto_dir / "log.jsonl"))
        except FileNotFoundError:
            pass
        finally:
            os.close(dir_fd)

    legacy_log = root / "autoresearch.jsonl"
    _check_not_symlink(legacy_log)
    try:
        return _open_regular_nofollow(legacy_log, label=str(legacy_log))
    except FileNotFoundError:
        return None


def _valid_branch(branch: str) -> bool:
    if not isinstance(branch, str) or not branch or branch == "@" or len(branch.encode("utf-8")) > 255:
        return False
    if branch.startswith("-") or branch.startswith("/") or branch.endswith("/") or "//" in branch:
        return False
    if branch.endswith(".") or ".." in branch or "@{" in branch:
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c in _FORBIDDEN_REF_CHARS for c in branch):
        return False
    for part in branch.split("/"):
        if not part or part in {".", ".."} or part.startswith(".") or part.endswith(".") or part.endswith(".lock"):
            return False
    return True


def _validate_optional_text(value: object, field: str, *, max_bytes: int, allow_newlines: bool) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    if "\x00" in value:
        raise ValueError(f"{field} must not contain NUL bytes")
    if not allow_newlines and any(ord(c) < 32 for c in value):
        raise ValueError(f"{field} must not contain control characters")
    if len(value.encode("utf-8")) > max_bytes:
        raise ValueError(f"{field} exceeds {max_bytes} bytes")
    stripped = value.strip()
    return stripped or None


def _require_positive_int(value: object, field: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{field} must be a positive integer")
    return value


def write_meta(data_dir: Path, config: dict) -> Path:
    """Atomically write meta/allowed-repos.json from operator configuration."""
    root = Path(data_dir)
    _check_not_symlink(root)
    ar = config.get("autoresearch") or {}
    payload = {
        "allowed_repos": list(config["allowed_repos"]),
        "enabled": bool(ar.get("enabled", True)),
        "default_max_iterations": _require_positive_int(
            ar.get("default_max_iterations", 25), "default_max_iterations"
        ),
        "max_iterations_limit": _require_positive_int(
            ar.get("max_iterations_limit", 100), "max_iterations_limit"
        ),
        "default_max_minutes": _require_positive_int(
            ar.get("default_max_minutes", 60), "default_max_minutes"
        ),
        "max_minutes_limit": _require_positive_int(
            ar.get("max_minutes_limit", 480), "max_minutes_limit"
        ),
        "default_open_pr": bool(ar.get("default_open_pr", True)),
        "updated_at": _now(),
    }
    return _atomic_write_json(root / "meta", "allowed-repos.json", payload)


def read_meta(meta_dir: Path) -> dict:
    """Read meta/allowed-repos.json, returning closed defaults if absent."""
    directory = Path(meta_dir)
    _check_not_symlink(directory)
    data = _read_json_file(directory / "allowed-repos.json", missing_ok=True)
    if data is None:
        return {
            "allowed_repos": [],
            "enabled": False,
            "default_max_iterations": 25,
            "max_iterations_limit": 100,
            "default_max_minutes": 60,
            "max_minutes_limit": 480,
            "default_open_pr": True,
        }
    return data


def validate_submission(payload: dict, meta: dict) -> dict:
    """Validate and normalize an autoresearch job submission against metadata."""
    if not isinstance(payload, dict):
        raise ValueError("submission payload must be a JSON object")
    if not isinstance(meta, dict):
        raise ValueError("meta must be a mapping")
    ar_meta = meta.get("autoresearch") if isinstance(meta.get("autoresearch"), dict) else meta
    if meta.get("enabled") is False or ar_meta.get("enabled") is False:
        raise ValueError("autoresearch is disabled")

    raw_repo = payload.get("repo") if "repo" in payload else payload.get("target_repo")
    if (
        not isinstance(raw_repo, str)
        or "*" in raw_repo
        or not REPO_NAME.fullmatch(raw_repo)
        or raw_repo.split("/")[1] in {".", ".."}
    ):
        raise ValueError("repo must be a valid owner/repository")
    repo_lower = raw_repo.lower()
    allowed = {item.lower() for item in meta.get("allowed_repos", []) if isinstance(item, str)}
    owner = repo_lower.split("/")[0]
    if repo_lower not in allowed and f"{owner}/*" not in allowed:
        raise ValueError(f"repository {raw_repo} is outside allowed_repos")

    goal = payload.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("goal must be a non-empty string")
    if "\x00" in goal:
        raise ValueError("goal must not contain NUL bytes")
    if len(goal.encode("utf-8")) > _MAX_GOAL_BYTES:
        raise ValueError("goal exceeds 32 KiB limit")

    base_branch = payload.get("base_branch")
    norm_branch = None
    if base_branch is None or base_branch == "":
        norm_branch = None
    elif _valid_branch(base_branch):
        norm_branch = base_branch
    else:
        raise ValueError("invalid base_branch ref name")

    iter_limit = _require_positive_int(ar_meta.get("max_iterations_limit", 100), "max_iterations_limit")
    iter_default = min(
        _require_positive_int(ar_meta.get("default_max_iterations", 25), "default_max_iterations"),
        iter_limit,
    )
    min_limit = _require_positive_int(ar_meta.get("max_minutes_limit", 480), "max_minutes_limit")
    min_default = min(
        _require_positive_int(ar_meta.get("default_max_minutes", 60), "default_max_minutes"),
        min_limit,
    )
    open_pr_default = bool(ar_meta.get("default_open_pr", True))

    raw_iters = payload.get("max_iterations")
    if raw_iters is None:
        max_iterations = iter_default
    elif type(raw_iters) is not int or raw_iters < 1 or raw_iters > iter_limit:
        raise ValueError(f"max_iterations must be an integer between 1 and {iter_limit}")
    else:
        max_iterations = raw_iters

    raw_mins = payload.get("max_minutes")
    if raw_mins is None:
        max_minutes = min_default
    elif type(raw_mins) is not int or raw_mins < 1 or raw_mins > min_limit:
        raise ValueError(f"max_minutes must be an integer between 1 and {min_limit}")
    else:
        max_minutes = raw_mins

    raw_open_pr = payload.get("open_pr")
    if raw_open_pr is None:
        open_pr = open_pr_default
    elif type(raw_open_pr) is not bool:
        raise ValueError("open_pr must be a boolean")
    else:
        open_pr = raw_open_pr

    metric_direction = payload.get("metric_direction")
    if metric_direction is None or metric_direction == "":
        norm_direction = None
    elif metric_direction in {"lower", "higher"}:
        norm_direction = metric_direction
    else:
        raise ValueError("metric_direction must be 'lower' or 'higher'")

    return {
        "repo": raw_repo,
        "base_branch": norm_branch,
        "goal": goal.strip(),
        "public_title": _validate_optional_text(
            payload.get("public_title"), "public_title", max_bytes=256, allow_newlines=False
        ),
        "max_iterations": max_iterations,
        "max_minutes": max_minutes,
        "open_pr": open_pr,
        "measure_cmd": _validate_optional_text(
            payload.get("measure_cmd"), "measure_cmd", max_bytes=_MAX_CMD_BYTES, allow_newlines=True
        ),
        "checks_cmd": _validate_optional_text(
            payload.get("checks_cmd"), "checks_cmd", max_bytes=_MAX_CMD_BYTES, allow_newlines=True
        ),
        "metric_name": _validate_optional_text(
            payload.get("metric_name"), "metric_name", max_bytes=128, allow_newlines=False
        ),
        "metric_unit": _validate_optional_text(
            payload.get("metric_unit"), "metric_unit", max_bytes=64, allow_newlines=False
        ),
        "metric_direction": norm_direction,
    }


def enqueue_job(inbox_dir: Path, payload: dict, meta: dict) -> dict:
    """Validate payload and atomically enqueue inbox/job-<job_id>.json."""
    validated = validate_submission(payload, meta)
    job_id = uuid.uuid4().hex
    record = {
        "job_id": job_id,
        "created_at": _now(),
        **validated,
    }
    _atomic_write_json(Path(inbox_dir), f"job-{job_id}.json", record)
    return record


def request_cancel(inbox_dir: Path, job_id: str) -> Path:
    """Atomically write inbox/cancel-<job_id>.json."""
    _require_job_id(job_id)
    return _atomic_write_json(
        Path(inbox_dir),
        f"cancel-{job_id}.json",
        {"job_id": job_id, "requested_at": _now()},
    )


def is_cancelled(inbox_dir: Path, job_id: str) -> bool:
    """Return True if an operator cancel marker exists for job_id."""
    _require_job_id(job_id)
    directory = Path(inbox_dir)
    _check_not_symlink(directory)
    path = directory / f"cancel-{job_id}.json"
    _check_not_symlink(path)
    return path.is_file()


def list_inbox_jobs(inbox_dir: Path) -> list[dict]:
    """List pending inbox jobs sorted oldest-first."""
    directory = Path(inbox_dir)
    _check_not_symlink(directory)
    if not directory.exists():
        return []
    if not directory.is_dir():
        raise ValueError(f"expected directory: {directory}")
    items = []
    for entry in directory.iterdir():
        match = _INBOX_JOB_RE.fullmatch(entry.name)
        if not match or entry.is_symlink():
            continue
        try:
            mtime_ns = entry.stat(follow_symlinks=False).st_mtime_ns
            data = _read_json_file(entry)
        except (FileNotFoundError, ValueError, json.JSONDecodeError):
            continue
        data.setdefault("job_id", match[1])
        if data.get("job_id") != match[1]:
            continue
        items.append(((str(data.get("created_at") or ""), mtime_ns, match[1]), data))
    items.sort(key=lambda pair: pair[0])
    return [data for _, data in items]


def consume_inbox_job(inbox_dir: Path, job_id: str) -> dict | None:
    """Read and remove inbox/job-<job_id>.json, returning None if absent."""
    _require_job_id(job_id)
    directory = Path(inbox_dir)
    _check_not_symlink(directory)
    path = directory / f"job-{job_id}.json"
    data = _read_json_file(path, missing_ok=True)
    if data is None:
        return None
    path.unlink(missing_ok=True)
    _fsync_dir(directory)
    return data


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def _sanitize_timestamp(value: object) -> int | float | str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if abs(value) <= 10**20 else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped[:64] if stripped else None
    return None


def _normalize_status(raw: object) -> str:
    if not isinstance(raw, str):
        return "discard"
    val = raw.strip().lower()
    if val in {"keep", "kept", "pass", "passed", "improved"}:
        return "keep"
    if val in {"crash", "crashed", "error", "failed", "fail", "timeout"}:
        return "crash"
    if val in {"discard", "discarded", "revert", "reverted", "regress", "regressed", "no_improvement"}:
        return "discard"
    return val or "discard"


def _normalize_direction(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    val = raw.strip().lower()
    if val in {"lower", "min", "minimize", "smaller"}:
        return "lower"
    if val in {"higher", "max", "maximize", "larger"}:
        return "higher"
    return None


def _metric_field(field, values, normalize=lambda s: s.strip() if isinstance(s, str) else None):
    supplied = [normalize(value) for value in values if value is not None]
    if not supplied:
        return None
    if None in supplied or len(set(supplied)) != 1:
        raise ValueError(f"Invalid or conflicting metric {field}.")
    return supplied[0]


def _extract_metric_value(
    record: dict, known_name: str | None
) -> tuple[float | None, str | None, str | None, str | None]:
    raw = record.get("metric")
    nested = raw if isinstance(raw, dict) else {}
    name = _metric_field("name", [record.get("metric_name"), record.get("metricName"), nested.get("name")])
    unit = _metric_field("unit", [
        record.get("metric_unit"), record.get("metricUnit"), record.get("unit"), nested.get("unit"),
    ])
    higher = record.get("higher_is_better")
    direction = _metric_field("direction", [
        record.get("direction"), record.get("metric_direction"), record.get("bestDirection"),
        nested.get("direction"), ("higher" if higher else "lower") if isinstance(higher, bool) else None,
    ], _normalize_direction)
    if name == "" or (name and known_name and name != known_name):
        raise ValueError("The primary metric name changed.")

    # Pi stores the primary scalar separately from its secondary metrics. A
    # missing or malformed primary cannot be repaired using a different score.
    if "metric" in record:
        num = _finite_number(raw)
        if nested:
            num = _finite_number(next((nested[k] for k in ("value", "val", "score") if k in nested), None))
    elif "metrics" in record:
        metrics = record["metrics"]
        if not isinstance(metrics, dict):
            raise ValueError("Expected a mapping of metric names to values.")
        name = known_name or name
        if not name and len(metrics) == 1:
            name = next(iter(metrics))
        num = _finite_number(metrics.get(name)) if name else None
    else:
        # Legacy scalar aliases are ambiguous once a different primary has
        # been declared. Require the row itself to identify their metric.
        num = _finite_number(record.get("value", record.get("score"))) if name or not known_name else None
    return num, name, unit, direction


def parse_experiment_log(
    work_dir: Path, *, default_direction: str | None = None, source_offsets: list[int] | None = None,
) -> dict:
    """Optionally collect each experiment's byte offset outside the public snapshot."""
    fd = _open_experiment_log_fd(Path(work_dir))
    window = None
    if fd is not None:
        try:
            window = _read_log_window(fd, os.fstat(fd).st_size)
        finally:
            os.close(fd)
    return _parse_log_window(window, default_direction, source_offsets)


def poll_experiment_log(
    work_dir: Path, previous: ExperimentLogCursor | None, *,
    default_direction: str | None = None, source_offsets: list[int] | None = None,
) -> tuple[ExperimentLogCursor | None, dict | None]:
    """Keep the cursor and the parsed bytes tied to one open file."""
    fd = _open_experiment_log_fd(Path(work_dir))
    if fd is None:
        return previous, None
    try:
        st = os.fstat(fd)
        source = (st.st_dev, st.st_ino)
        if previous is not None and previous.source != source:
            previous = None
        # Pi truncates the mirror before rewriting it with prev_learning.
        if previous is not None and st.st_size == 0:
            return previous, None
        if (previous is not None and previous.size == st.st_size
                and previous.mtime_ns == st.st_mtime_ns and previous.ctime_ns == st.st_ctime_ns):
            return previous, None
        window = _read_log_window(fd, st.st_size)
        # A rewrite can also finish between fstat and pread. A full-length
        # read at the old size would then end in the middle of the new row.
        end = os.fstat(fd)
        if (window.offset + len(window.tail) != st.st_size or end.st_size != st.st_size
                or end.st_mtime_ns != st.st_mtime_ns or end.st_ctime_ns != st.st_ctime_ns):
            return previous, None
        cursor = ExperimentLogCursor(source, st.st_mtime_ns, st.st_ctime_ns, st.st_size, window.fingerprint())
        appended = False
        if previous is not None and previous.size <= st.st_size:
            # A truncate-and-rewrite can grow past the last size between polls.
            # Verify only the bytes visible in the previous bounded window.
            if st.st_size == previous.size:
                prefix = cursor.fingerprint
            elif window.offset == 0:
                prefix = hashlib.sha256(memoryview(window.tail)[:previous.size]).digest()
            else:
                prefix = _read_log_window(fd, previous.size).fingerprint()
            appended = prefix == previous.fingerprint
            if appended:
                if st.st_size == previous.size:
                    return replace(previous, mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns), None
                cursor.offset = previous.offset
    finally:
        os.close(fd)
    # Stage offsets until we know the snapshot is complete. A verified append
    # may shift the bounded window and legitimately show fewer experiments.
    offsets = [] if source_offsets is not None else deque(maxlen=1)
    parsed = _parse_log_window(window, default_direction, offsets)
    if offsets:
        cursor.offset = max(cursor.offset, offsets[-1])
    attempts = parsed["experiments"]
    if window.offset > len(window.header):
        # A first poll can already be missing the start of the history. Use
        # the bounded header read to recognize a restart, without replaying it.
        if appended and previous.first_attempt is not None:
            cursor.first_attempt = previous.first_attempt
        else:
            start = _LogWindow(b"", 0, window.head)
            attempts = _parse_log_window(start, default_direction, None)["experiments"]
    else:
        cursor.total_attempts = len(attempts)
    if cursor.first_attempt is None and attempts:
        first = attempts[0]
        cursor.first_attempt = (first["timestamp"], first["commit"], first["metric"], first["status"])
    if previous is not None:
        if appended:
            cursor.change = "append"
        elif cursor.incomplete_rewrite_of(previous):
            return previous, None
        elif cursor.first_attempt == previous.first_attempt:
            cursor.change = "rewrite"
    if source_offsets is not None:
        source_offsets.extend(offsets)
    return cursor, parsed


def classify_experiments(experiments: list[dict]) -> dict[str, int]:
    """Mark the leading setup failures and first usable keep, preserving Pi's attempt numbers."""
    counts = dict(setup_count=0, kept_count=0, discarded_count=0, crashed_count=0)
    baseline_seen = False
    for pos, exp in enumerate(experiments):
        status = exp.get("status")
        if status == "crash":
            # Pi records a placeholder zero even when the benchmark never produced a score.
            exp["metric"] = None
        if pos == counts["setup_count"] and status in ("crash", "checks_failed"):
            exp["phase"] = "setup"
            counts["setup_count"] += 1
            continue
        exp["phase"] = "experiment"
        if status == "keep":
            counts["kept_count"] += 1
            if not baseline_seen and _finite_number(exp.get("metric")) is not None:
                exp["phase"] = "baseline"
                baseline_seen = True
        elif status == "crash":
            counts["crashed_count"] += 1
        else:
            counts["discarded_count"] += 1
    return counts


def _summarize_metric(experiments: list[dict], direction: str) -> tuple[dict, str | None]:
    """Derive scores and a winning commit from classified log or snapshot rows."""
    kept = []
    first_discard = None
    for row in experiments:
        value = _finite_number(row.get("metric"))
        if value is None:
            continue
        if row.get("status") == "keep":
            kept.append((value, row.get("commit")))
        elif row.get("status") == "discard" and first_discard is None:
            first_discard = value

    if not kept:
        return {"baseline": first_discard, "best": None, "delta_pct": None}, None

    baseline = kept[0][0]
    chooser = min if direction == "lower" else max
    best, best_commit = chooser(kept, key=lambda pair: pair[0])
    if best_commit is None:
        best_commit = next((sha for score, sha in reversed(kept) if score == best and sha), None)
    if baseline == 0.0:
        delta_pct = 0.0 if best == 0.0 else None
    else:
        pct = round(((best - baseline) / abs(baseline)) * 100.0, 2)
        delta_pct = pct if math.isfinite(pct) else None
    return {"baseline": baseline, "best": best, "delta_pct": delta_pct}, best_commit


def _experiment_diagnostic(record: dict, status: str) -> str:
    for key in ("error", "stderr", "output_tail", "output", "reason"):
        raw = record.get(key)
        if isinstance(raw, str) and (text := sanitize_diagnostic_text(raw, max_chars=500)):
            return text
    asi = record.get("asi")
    if status not in ("crash", "checks_failed") or not isinstance(asi, dict):
        return ""
    # Pi may add the explanation to the previous run when the next experiment starts.
    parts = [asi.get("rollback_reason"), asi.get("learning")]
    return sanitize_diagnostic_text(
        "\n".join(part for part in parts if isinstance(part, str)), max_chars=500, keep_tail=False
    )


def _parse_log_window(
    window: _LogWindow | None, default_direction: str | None, source_offsets: list[int] | deque[int] | None,
) -> dict:
    metric_name: str | None = None
    metric_unit: str | None = None
    direction: str | None = None
    metric_error = None
    invalid_header = False
    baseline_seen = False
    experiments: list[dict] = []

    if window is not None:
        for offset, line in window.lines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue

            rec_type = str(record.get("type") or "").strip().lower()
            header = rec_type in {"config", "session", "header", "init"} and not (
                "status" in record or "verdict" in record
            )
            status = _normalize_status(record.get("status", record.get("verdict")))
            try:
                val, rec_name, rec_unit, rec_dir = _extract_metric_value(record, metric_name)
                if metric_unit is not None and rec_unit is not None and rec_unit != metric_unit:
                    raise ValueError("The primary metric unit changed.")
                if direction and rec_dir and rec_dir != direction:
                    raise ValueError("The primary metric direction changed.")
                if invalid_header or (baseline_seen and (
                    (rec_name is not None and metric_name is None)
                    or (rec_unit is not None and metric_unit is None)
                    or (rec_dir and not direction and rec_dir != (_normalize_direction(default_direction) or "lower"))
                )):
                    raise ValueError("The benchmark definition changed.")
                if not header and status == "keep" and val is None:
                    raise ValueError("A kept run has no finite value for the primary metric.")
                metric_name = metric_name or rec_name
                metric_unit = rec_unit if metric_unit is None else metric_unit
                direction = direction or rec_dir
                baseline_seen |= status == "keep"
            except ValueError as exc:
                metric_error = metric_error or str(exc)
                invalid_header |= header
                val = None
                if status == "keep":
                    status = "invalid_metric"

            if header or not any(
                k in record for k in ("status", "verdict", "metric", "metrics", "value", "score")
            ):
                continue

            raw_commit = record.get("commit") if "commit" in record else record.get("sha")
            commit = raw_commit.strip() if isinstance(raw_commit, str) and raw_commit.strip() else None

            raw_desc = record.get("description") if "description" in record else record.get("summary")
            description = raw_desc.strip() if isinstance(raw_desc, str) else ""

            duration_ms = _finite_number(record.get("duration_ms"))
            if duration_ms is None:
                duration_ms = _finite_number(record.get("duration"))

            timing = record.get("timing")
            if duration_ms is None and isinstance(timing, dict):
                seconds = _finite_number(timing.get("runSeconds"))
                if seconds is not None and 0 <= seconds <= 86400:
                    duration_ms = round(seconds * 1000)

            if source_offsets is not None:
                source_offsets.append(offset)
            experiments.append(
                {
                    "index": len(experiments) + 1,
                    "status": status,
                    "metric": val,
                    "commit": commit,
                    "description": description,
                    "duration_ms": duration_ms,
                    "timestamp": _sanitize_timestamp(record.get("timestamp")),
                    "diagnostic": metric_error if status == "invalid_metric" else _experiment_diagnostic(record, status),
                }
            )

    counts = classify_experiments(experiments)
    effective_direction = direction or _normalize_direction(default_direction) or "lower"
    summary, best_commit = _summarize_metric(experiments, effective_direction)
    return {
        "experiments": experiments,
        "metric": {
            "name": metric_name,
            "unit": metric_unit,
            "direction": effective_direction,
            **summary,
        },
        **counts,
        **({"metric_error": metric_error} if metric_error else {}),
        "best_commit": best_commit,
    }


def write_state(state_dir: Path, job_id: str, snapshot: dict) -> Path:
    """Atomically write autoresearch-state/<job_id>.json."""
    _require_job_id(job_id)
    if not isinstance(snapshot, dict):
        raise ValueError("state snapshot must be a mapping")
    payload = dict(snapshot)
    payload["job_id"] = job_id
    payload.setdefault("updated_at", _now())
    return _atomic_write_json(Path(state_dir), f"{job_id}.json", payload)


def _classify_legacy_snapshot(data: dict) -> None:
    """Derive phases from complete pre-upgrade histories without rewriting state files."""
    rows = data.get("experiments")
    if ("setup_count" in data or not isinstance(rows, list) or not rows
            or data.get("iterations_completed", len(rows)) != len(rows)
            or not all(isinstance(row, dict) and row.get("index", i) == i for i, row in enumerate(rows, 1))):
        return
    counts = classify_experiments(rows)
    if counts["setup_count"]:
        data.update(counts)
        metric = data.get("metric")
        if isinstance(metric, dict):
            summary, _ = _summarize_metric(rows, _normalize_direction(metric.get("direction")) or "lower")
            metric.update(summary)


def read_state(state_dir: Path, job_id: str) -> dict | None:
    """Read autoresearch-state/<job_id>.json, rejecting symlinks."""
    _require_job_id(job_id)
    directory = Path(state_dir)
    _check_not_symlink(directory)
    data = _read_json_file(directory / f"{job_id}.json", missing_ok=True)
    if data:
        _classify_legacy_snapshot(data)
    return data


def list_state_ids(state_dir: Path) -> set[str]:
    """Return job IDs present in autoresearch-state without opening files."""
    directory = Path(state_dir)
    _check_not_symlink(directory)
    if not directory.exists():
        return set()
    if not directory.is_dir():
        raise ValueError(f"expected directory: {directory}")
    ids: set[str] = set()
    for entry in directory.iterdir():
        match = _STATE_FILE_RE.fullmatch(entry.name)
        if not match or entry.is_symlink():
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        ids.add(match[1])
    return ids


def list_states(state_dir: Path, limit: int = 50) -> list[dict]:
    """List state snapshots ordered newest-first up to limit."""
    directory = Path(state_dir)
    _check_not_symlink(directory)
    if not directory.exists() or limit < 1:
        return []
    if not directory.is_dir():
        raise ValueError(f"expected directory: {directory}")
    entries = []
    for entry in directory.iterdir():
        match = _STATE_FILE_RE.fullmatch(entry.name)
        if not match or entry.is_symlink():
            continue
        try:
            mtime_ns = entry.stat(follow_symlinks=False).st_mtime_ns
            data = _read_json_file(entry)
        except (FileNotFoundError, ValueError, json.JSONDecodeError):
            continue
        data.setdefault("job_id", match[1])
        _classify_legacy_snapshot(data)
        stamp = str(data.get("updated_at") or data.get("finished_at") or data.get("started_at") or "")
        entries.append(((stamp, mtime_ns, match[1]), data))
    entries.sort(key=lambda pair: pair[0], reverse=True)
    return [data for _, data in entries[:limit]]


def prune_states(state_dir: Path, retention_days: int) -> int:
    """Delete terminal state snapshots older than retention_days."""
    if type(retention_days) is not int or retention_days < 0:
        raise ValueError("retention_days must be a non-negative integer")
    directory = Path(state_dir)
    _check_not_symlink(directory)
    if not directory.exists():
        return 0
    if not directory.is_dir():
        raise ValueError(f"expected directory: {directory}")
    cutoff = time.time() - retention_days * 86400
    removed = 0
    for entry in directory.iterdir():
        if not _STATE_FILE_RE.fullmatch(entry.name) or entry.is_symlink():
            continue
        try:
            stat = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.st_mtime >= cutoff:
            continue
        status = ""
        try:
            data = _read_json_file(entry)
            status = str(data.get("status") or "").lower()
        except (FileNotFoundError, ValueError):
            continue
        if status in _ACTIVE_STATUSES:
            continue
        entry.unlink(missing_ok=True)
        removed += 1
    return removed


def prune_cancel_markers(inbox_dir: Path, state_dir: Path, retention_days: int) -> int:
    """Delete stale cancel-<job_id>.json markers older than retention_days for non-active jobs."""
    if type(retention_days) is not int or retention_days < 0:
        raise ValueError("retention_days must be a non-negative integer")
    directory = Path(inbox_dir)
    _check_not_symlink(directory)
    if not directory.exists():
        return 0
    if not directory.is_dir():
        raise ValueError(f"expected directory: {directory}")
    cutoff = time.time() - retention_days * 86400
    removed = 0
    for entry in directory.iterdir():
        match = _CANCEL_FILE_RE.fullmatch(entry.name)
        if not match or entry.is_symlink():
            continue
        try:
            stat = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.st_mtime >= cutoff:
            continue
        job_id = match[1]
        if (directory / f"job-{job_id}.json").exists():
            continue
        try:
            snapshot = read_state(state_dir, job_id)
        except ValueError:
            continue
        if snapshot and str(snapshot.get("status") or "").lower() in _ACTIVE_STATUSES:
            continue
        entry.unlink(missing_ok=True)
        removed += 1
    return removed


def format_metric_number(value) -> str:
    """Format a finite numeric metric value cleanly for CLI, PR, and dashboard display."""
    if value is None or isinstance(value, bool):
        return "-"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "-"
        if value.is_integer():
            return str(int(value))
        return f"{value:.6g}"
    return str(value)


def format_delta_pct(delta_pct) -> str:
    """Format a finite percentage delta with a leading sign."""
    if delta_pct is None or isinstance(delta_pct, bool) or not isinstance(delta_pct, (int, float)):
        return ""
    if not math.isfinite(delta_pct):
        return ""
    if round(delta_pct, 1) == round(delta_pct, 2):
        return f"{delta_pct:+.1f}%"
    return f"{delta_pct:+.2f}%"
