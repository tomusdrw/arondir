"""Recognize complete Prettier reports and limit repairs to changed source files."""

import re
import stat
from pathlib import Path

from .sandbox import HarnessError

_SUMMARY = re.compile(
    r"\[warn\] Code style issues found in (?:the above file|([1-9][0-9]*) files)\. "
    r"Run Prettier with --write to fix\."
)
_SOURCE = re.compile(r"[\w./ -]+\.(?:[cm]?[jt]sx?|css|scss|less|vue|svelte|html|graphql|mdx?)")
_MAX_FILES = 32
_MAX_BYTES = 2 * 1024 * 1024


def prettier_paths(evidence):
    """Treat diagnostics as untrusted text. Never interpret a suggested command."""
    lines = re.sub(r"\x1b\[[0-9;]*m", "", evidence).strip().splitlines()
    if not lines or lines[0] != "Sandbox verification exited with status 1":
        return []
    warnings = [line for line in lines[1:] if line.startswith("[warn] ")]
    if not 2 <= len(warnings) <= _MAX_FILES + 1:
        return []
    summary = _SUMMARY.fullmatch(warnings[-1])
    if not summary or (summary[1] or "1") != str(len(warnings) - 1):
        return []
    paths = [line[7:].removeprefix("./") for line in warnings[:-1]]
    for name in paths:
        if not _SOURCE.fullmatch(name) or any(
            not part or part.startswith(".") or part == "node_modules" for part in name.split("/")
        ):
            return []
    return paths if len(set(paths)) == len(paths) else []


def source_files(root: Path, paths):
    """Both the candidate and the disposable installation can contain symlinks."""
    sources = {}
    remaining = _MAX_BYTES
    for name in paths:
        path = root
        for part in name.split("/"):
            path = path / part
            if part in ("", ".", "..") or path.is_symlink():
                raise HarnessError("Invalid formatting target")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > remaining:
            raise HarnessError("Cannot safely format this file")
        data = path.read_bytes()
        if b"\0" in data:
            raise HarnessError("Cannot format binary data")
        data.decode("utf-8")
        sources[name] = data
        remaining -= len(data)
    return sources
