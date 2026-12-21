"""Private, best-effort reuse of Pi's offline measurement scripts."""

import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

from .autoresearch_store import _atomic_write_json, _open_regular_nofollow, command_contains_credentials

_MAX_BYTES = 128 * 1024
_MAX_FILES = 16
_SCRIPT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(?:sh|bash|js|mjs|cjs|ts|py|rb)")
_CACHE_DIR = "autoresearch-benchmarks"


def cache_path(data_dir, job, repo, commands) -> Path | None:
    """Match the measurement contract across revisions. Explicit measurements always win."""
    if job.meta.get("measure_cmd"):
        return None
    source = job.source
    if job.record.get("source") == "mcp":
        session = job.record["mcp"].get("session_id")
        if not session:
            return None
        source = f"mcp:{session}"
    identity = [
        source, repo.casefold(), job.local.get("base"), job.body.strip(), commands,
        *(job.meta.get(key) for key in ("metric_name", "metric_unit", "metric_direction", "checks_cmd")),
    ]
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return Path(data_dir) / _CACHE_DIR / f"{digest}.json"


def prune_benchmarks(data_dir: Path, retention_days: int) -> None:
    """Expire worker-generated script bundles alongside old research snapshots."""
    directory = data_dir / _CACHE_DIR
    if directory.is_symlink() or not directory.is_dir():
        return
    cutoff = time.time() - retention_days * 86400
    with os.scandir(directory) as entries:
        for entry in entries:
            if not re.fullmatch(r"[a-f0-9]{64}\.json", entry.name) or not entry.is_file(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                Path(entry.path).unlink(missing_ok=True)


def _valid_scripts(scripts) -> bool:
    return (
        isinstance(scripts, dict)
        and 0 < len(scripts) <= _MAX_FILES
        and bool(scripts.get("measure.sh"))
        and all(
            _SCRIPT.fullmatch(name) and name != "checks.sh"
            and isinstance(text, str) and "\x00" not in text and not command_contains_credentials(text)
            for name, text in scripts.items()
        )
        and sum(len(text.encode()) for text in scripts.values()) <= _MAX_BYTES
    )


def remember(path, work, baseline, log):
    """Snapshot only the scripts present when Pi reports a passing, unchanged baseline."""
    rows = log.get("experiments") or []
    if not path or not baseline or not rows:
        return
    row = rows[-1]
    commit = row.get("commit")
    value = row.get("metric")
    if (row.get("phase") != "baseline" or row.get("status") != "keep"
            or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{7,40}", commit)
            or not baseline.startswith(commit)
            or type(value) not in (int, float) or not math.isfinite(value)):
        return
    try:
        # The sandbox can still be writing. Open relative to a pinned directory and bound every read.
        directory = os.open(work / ".auto", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        scripts = {}
        remaining = _MAX_BYTES
        try:
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if index >= 128:
                        return
                    name = entry.name
                    if not _SCRIPT.fullmatch(name) or name == "checks.sh":
                        continue
                    if len(scripts) >= _MAX_FILES:
                        return
                    fd = _open_regular_nofollow(name, dir_fd=directory, label=name)
                    with os.fdopen(fd, "rb") as stream:
                        raw = stream.read(remaining + 1)
                    remaining -= len(raw)
                    if remaining < 0:
                        return
                    scripts[name] = raw.decode()
        finally:
            os.close(directory)
        if _valid_scripts(scripts):
            metric = (log.get("metric") or {}).get("name") or ""
            if not re.fullmatch(r"[A-Za-z0-9_.-]{0,128}", metric):
                metric = ""
            _atomic_write_json(path.parent, path.name, {"scripts": scripts, "metric": metric})
    except (OSError, ValueError):
        # A cache miss or an unsafe helper must never invalidate a successful experiment.
        return


def restore(path, work) -> str | None:
    """Stage untrusted scripts in an empty checkout. The worker never executes them."""
    auto = work / ".auto"
    if not path or path.parent.is_symlink() or auto.is_symlink() or auto.exists():
        return None
    try:
        fd = _open_regular_nofollow(path, dir_fd=None, label=str(path))
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(8 * _MAX_BYTES + 1)
        if len(raw) > 8 * _MAX_BYTES:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or not _valid_scripts(data.get("scripts")):
            return None
        metric = data.get("metric")
        if not isinstance(metric, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{0,128}", metric):
            return None
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            stage = Path(tmp) / "scripts"
            stage.mkdir(mode=0o700)
            for name, text in data["scripts"].items():
                script = stage / name
                script.write_text(text, encoding="utf-8")
                script.chmod(0o700)
            stage.rename(auto)
        return metric
    except (OSError, ValueError, RecursionError):
        return None
