"""Prepare Pi's checks and privately reuse offline measurement scripts."""

import hashlib
import json
import math
import os
import re
import shlex
import tempfile
import time
from pathlib import Path

from .autoresearch_store import _atomic_write_json, _open_regular_nofollow, command_contains_credentials
from .sandbox import HarnessError

_MAX_BYTES = 128 * 1024
_MAX_FILES = 16
_SCRIPT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(?:sh|bash|js|mjs|cjs|ts|py|rb)")
_CACHE_DIR = "autoresearch-benchmarks"
_CHECKS_START = b"#!/bin/bash\n# Arondir publication checks\n"
_CHECKS_END = b"# End Arondir publication checks\n"


def prepare_checks(work: Path, base_commands: list[str], extra: str | None) -> list[str]:
    """Run current checks before any custom Pi checks, including on restart."""
    commands = [cmd for cmd in base_commands if not command_contains_credentials(cmd)]
    if extra and extra not in commands and not command_contains_credentials(extra):
        commands.append(extra)
    auto = work / ".auto"
    if auto.is_symlink():
        raise HarnessError("The checkout has a symbolic link at .auto")
    checks = auto / "checks.sh"
    try:
        fd = _open_regular_nofollow(checks, label=".auto/checks.sh")
    except FileNotFoundError:
        original = b""
    except (ValueError, OSError) as exc:
        raise HarnessError("Cannot safely open .auto/checks.sh") from exc
    else:
        with os.fdopen(fd, "rb") as stream:
            original = stream.read(_MAX_BYTES + 1)
        if len(original) > _MAX_BYTES:
            # Keep oversized project scripts intact. Pi still gets the commands in its prompt.
            return commands

    custom = original
    if original.startswith(_CHECKS_START) and b"\n" + _CHECKS_END in original:
        custom = original.partition(b"\n" + _CHECKS_END)[2]
    script = custom
    if commands:
        # Fail fast without changing the custom script's shell options or working directory.
        generated = "".join(f"/bin/bash -c {shlex.quote(cmd)} || exit $?\n" for cmd in commands)
        script = _CHECKS_START + generated.encode() + _CHECKS_END + custom
    elif custom != original and not custom.startswith(b"#!"):
        script = b"#!/bin/bash\n" + custom
    if script != original:
        auto.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=auto) as tmp:
            staged = Path(tmp) / "checks.sh"
            staged.write_bytes(script)
            staged.chmod(0o700)
            staged.replace(checks)
    return commands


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


def read_scripts(work):
    # The sandbox can still be writing. Open relative to a pinned directory and bound every read.
    directory = os.open(work / ".auto", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    scripts = {}
    remaining = _MAX_BYTES
    try:
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 128:
                    raise ValueError("Too many or oversized benchmark helpers.")
                name = entry.name
                if not _SCRIPT.fullmatch(name) or name == "checks.sh":
                    continue
                if len(scripts) >= _MAX_FILES:
                    raise ValueError("Too many or oversized benchmark helpers.")
                fd = _open_regular_nofollow(name, dir_fd=directory, label=name)
                with os.fdopen(fd, "rb") as stream:
                    raw = stream.read(remaining + 1)
                remaining -= len(raw)
                if remaining < 0:
                    raise ValueError("Too many or oversized benchmark helpers.")
                scripts[name] = raw.decode()
    finally:
        os.close(directory)
    if not _valid_scripts(scripts):
        raise ValueError("Expected a bounded, credential-free .auto/measure.sh and regular helper scripts.")
    return scripts


def write_scripts(directory: Path, scripts: dict[str, str]):
    if not _valid_scripts(scripts) or directory.is_symlink():
        raise ValueError("Unsafe benchmark script bundle.")
    directory.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        for name, text in scripts.items():
            script = Path(tmp) / name
            script.write_text(text, encoding="utf-8")
            script.chmod(0o700)
            script.replace(directory / name)


def remember(path, work, baseline, log, *, frozen=None):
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
        scripts = frozen if frozen is not None else read_scripts(work)
        metric = (log.get("metric") or {}).get("name") or ""
        if not re.fullmatch(r"[A-Za-z0-9_.-]{0,128}", metric):
            metric = ""
        _atomic_write_json(path.parent, path.name, {"scripts": scripts, "metric": metric})
    except (OSError, ValueError):
        # A cache miss or an unsafe helper must never invalidate a successful experiment.
        return


def restore(path, work, *, retention_days: int) -> str | None:
    """Stage untrusted scripts in an empty checkout. The worker never executes them."""
    auto = work / ".auto"
    if not path or path.parent.is_symlink() or auto.is_symlink() or auto.exists():
        return None
    try:
        fd = _open_regular_nofollow(path, dir_fd=None, label=str(path))
        with os.fdopen(fd, "rb") as stream:
            if os.fstat(fd).st_mtime < time.time() - retention_days * 86400:
                return None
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
            write_scripts(stage, data["scripts"])
            stage.rename(auto)
        return metric
    except (OSError, ValueError, RecursionError):
        return None
