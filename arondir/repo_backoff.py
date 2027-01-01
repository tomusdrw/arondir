"""Persistent per-repository backoff for renamed or missing repositories."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from .autoresearch_store import _atomic_write_json, _check_not_symlink, _read_json_file
from .github import REPO
from .github_auth import MissingInstallationError
from .telemetry import Alerts

BACKOFF_STEPS: tuple[int, ...] = (1800, 3600, 21600, 86400)
FILENAME = "repo-backoff.json"
PERMANENT_KINDS = frozenset({"renamed", "not_found"})
_TRANSIENT_MARKERS = ("timed out", "rate limit", "HTTP 401", "HTTP 403", "HTTP 429")
_HTTP_5XX_RE = re.compile(r"\bHTTP 5[0-9]{2}\b")


def _is_exact_repo(value: object) -> bool:
    if not isinstance(value, str) or value.endswith("/*") or not REPO.fullmatch(value):
        return False
    return value.split("/", 1)[1] not in {".", ".."}


def _valid_target(target: object) -> str | None:
    return target if _is_exact_repo(target) else None


def context_digest(owner: str, app=None) -> str:
    """Hash the scanning identity so account or installation changes reset backoff."""
    payload = [owner.lower(), app.scope_key if app else None]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def alert_source(scanner: str, repo: str) -> str:
    """Return a non-queue alert key so monitor scans cannot clear repo backoff alerts."""
    return f"repo:{scanner}:{repo.lower()}"


def clear_repo_alert(emit_or_alerts, scanner: str, repo: str) -> None:
    """Clear a persisted repo alert when given an Alerts object or event sink holding one."""
    target = emit_or_alerts if isinstance(emit_or_alerts, Alerts) else getattr(emit_or_alerts, "alerts", None)
    if isinstance(target, Alerts):
        target.clear(alert_source(scanner, repo))


def should_probe_repository(scope: str, error: Exception) -> bool:
    """Only probe exact repositories when the original failure is not obviously transient."""
    if not _is_exact_repo(scope) or isinstance(error, MissingInstallationError):
        return False
    message = str(error)
    if any(marker in message for marker in _TRANSIENT_MARKERS):
        return False
    return _HTTP_5XX_RE.search(message) is None


def classify_repository_error(client, scope: str, error: Exception) -> tuple[str, str | None]:
    """Probe the repository to distinguish renames/404s from transient scan failures."""
    if not should_probe_repository(scope, error):
        return "transient", None
    probe = getattr(client, "probe_repository", None)
    if not callable(probe):
        return "transient", None
    result = probe(scope)
    if not isinstance(result, tuple) or len(result) != 2:
        return "transient", None
    kind, target = result
    if kind not in PERMANENT_KINDS:
        return "transient", None
    clean_target = _valid_target(target)
    if kind == "renamed":
        if not clean_target:
            return "transient", None
        return "renamed", clean_target
    return "not_found", None


def unavailable_reason(repo: str, kind: str, target: str | None = None) -> str:
    """Return a concise operator-facing explanation for a permanent repository error."""
    clean_target = _valid_target(target)
    if kind == "renamed" and clean_target:
        return f"Repository {repo} was renamed to {clean_target}; update your configuration"
    return f"Repository {repo} was not found or is inaccessible (HTTP 404); update your configuration"


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _valid_entry(entry: object) -> dict | None:
    if not isinstance(entry, dict):
        return None
    kind = entry.get("kind")
    attempts = entry.get("attempts")
    backoff_seconds = entry.get("backoff_seconds")
    last_checked = _finite_number(entry.get("last_checked"))
    next_retry_at = _finite_number(entry.get("next_retry_at"))
    raw_target = entry.get("target")
    if (
        kind not in PERMANENT_KINDS
        or type(attempts) is not int or attempts < 1
        or type(backoff_seconds) is not int or backoff_seconds <= 0
        or last_checked is None
        or next_retry_at is None
    ):
        return None
    if raw_target is not None:
        if not _is_exact_repo(raw_target):
            return None
        target = raw_target
    else:
        target = None
    if kind == "renamed" and target is None:
        return None
    return {
        "kind": kind,
        "target": target,
        "attempts": attempts,
        "backoff_seconds": backoff_seconds,
        "last_checked": last_checked,
        "next_retry_at": next_retry_at,
    }


def _read_store(path: Path) -> tuple[dict, bool]:
    """Read repo-backoff.json, tolerating corrupt JSON while rejecting symlinks."""
    _check_not_symlink(path)
    try:
        data = _read_json_file(path, missing_ok=True)
    except (json.JSONDecodeError, ValueError):
        # Preserve symlink rejections; only recover from corrupt JSON content.
        if path.is_symlink():
            raise
        return {"version": 1, "scanners": {}}, True
    if data is None:
        return {"version": 1, "scanners": {}}, False
    scanners = data.get("scanners")
    if data.get("version") != 1 or not isinstance(scanners, dict):
        return {"version": 1, "scanners": {}}, True
    return {"version": 1, "scanners": scanners}, False


class RepoBackoff:
    """Track per-repository backoff state for one scanner without touching disk unless dirty."""

    def __init__(self, root: Path | None, scanner: str, *, context_key: str = ""):
        self.root = Path(root) if root is not None else None
        self.scanner = scanner
        self.context_key = context_key
        self._repos: dict[str, dict] = {}
        self._reset_repos: list[str] = []
        self._dirty = False

        if self.root is None:
            return
        data, corrupt = _read_store(self.root / FILENAME)
        if corrupt:
            self._dirty = True
            return
        raw_scanner = data["scanners"].get(scanner)
        if raw_scanner is None:
            return
        if not isinstance(raw_scanner, dict):
            self._dirty = True
            return
        raw_repos = raw_scanner.get("repos")
        if not isinstance(raw_repos, dict):
            self._dirty = True
            return
        if raw_scanner.get("context") != context_key:
            self._reset_repos = sorted(k.lower() for k in raw_repos if isinstance(k, str))
            self._dirty = True
            return
        for repo, raw_entry in raw_repos.items():
            if not _is_exact_repo(repo):
                self._dirty = True
                continue
            valid = _valid_entry(raw_entry)
            if valid is None:
                self._dirty = True
                continue
            self._repos[repo.lower()] = valid

    def is_deferred(self, repo: str, now: float) -> dict | None:
        entry = self._repos.get(repo.lower())
        if entry is None:
            return None
        remaining = entry["next_retry_at"] - now
        if 0 < remaining <= BACKOFF_STEPS[-1]:
            return dict(entry)
        return None

    def record_unavailable(
        self, repo: str, kind: str, target: str | None = None, *, now: float,
    ) -> dict:
        if kind not in PERMANENT_KINDS:
            raise ValueError(f"Unsupported repository error kind: {kind}")
        clean_target = _valid_target(target) if kind == "renamed" else None
        if kind == "renamed" and clean_target is None:
            raise ValueError("Renamed repository requires a valid target owner/repo")
        key = repo.lower()
        prev = self._repos.get(key)
        if prev and prev["kind"] == kind and (prev["target"] or "").lower() == (clean_target or "").lower():
            attempts = prev["attempts"] + 1
        else:
            attempts = 1
        delay = BACKOFF_STEPS[min(attempts - 1, len(BACKOFF_STEPS) - 1)]
        entry = {
            "kind": kind,
            "target": clean_target,
            "attempts": attempts,
            "backoff_seconds": delay,
            "last_checked": float(now),
            "next_retry_at": float(now) + delay,
        }
        self._repos[key] = entry
        self._dirty = True
        return dict(entry)

    def record_success(self, repo: str) -> bool:
        if self._repos.pop(repo.lower(), None) is None:
            return False
        self._dirty = True
        return True

    def prune(self, active_repos) -> list[str]:
        keep = {repo.lower() for repo in active_repos if _is_exact_repo(repo)}
        removed = set(self._reset_repos)
        self._reset_repos = []
        for repo in list(self._repos):
            if repo not in keep:
                del self._repos[repo]
                removed.add(repo)
                self._dirty = True
        return sorted(removed)

    def save(self) -> None:
        if self.root is None or not self._dirty:
            return
        path = self.root / FILENAME
        data, _ = _read_store(path)
        scanners = dict(data["scanners"])
        if self._repos:
            scanners[self.scanner] = {
                "context": self.context_key,
                "repos": dict(self._repos),
            }
        else:
            scanners.pop(self.scanner, None)
        _atomic_write_json(self.root, FILENAME, {"version": 1, "scanners": scanners})
        self._dirty = False


def prune_scanner_backoff(
    root: Path | None, scanner: str, active_repos, alerts=None, *, context_key: str = "",
) -> list[str]:
    """Prune stale backoff entries and alerts for a scanner without creating a file."""
    if root is None:
        return []
    path = Path(root) / FILENAME
    _check_not_symlink(path)
    if not path.exists():
        return []
    backoff = RepoBackoff(root, scanner, context_key=context_key)
    removed = backoff.prune(active_repos)
    for repo in removed:
        clear_repo_alert(alerts, scanner, repo)
    backoff.save()
    return removed
