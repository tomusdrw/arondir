"""Unified diff parsing, oversized data-file filtering, and package-aware chunking for PR reviews."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re

DEFAULT_MAX_DATA_FILE_BYTES = 32_768
DEFAULT_MAX_DATA_LINE_BYTES = 4_096
DEFAULT_MAX_ANY_FILE_BYTES = 128_000
DEFAULT_CHUNK_TRIGGER_BYTES = 38_000
DEFAULT_TARGET_CHUNK_BYTES = 34_000
DEFAULT_MAX_DIFF_CHUNKS = 3
MAX_DIFF_CHUNKS = 6
DEFAULT_PASS2_MAX_DIFF_BYTES = 96_000

_LOCKFILE_NAMES = frozenset({
    "package-lock.json",
    "npm-shrinkwrap.json",
    "shrinkwrap.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "cargo.lock",
    "poetry.lock",
    "go.sum",
    "gemfile.lock",
    "composer.lock",
    "bun.lock",
    "bun.lockb",
    "flake.lock",
})

_MINIFIED_SUFFIXES = (".min.js", ".min.mjs", ".min.cjs", ".min.css", ".js.map", ".css.map")

_DATA_EXTS = frozenset({
    ".json",
    ".jsonl",
    ".ndjson",
    ".csv",
    ".tsv",
    ".svg",
    ".snap",
    ".map",
    ".wasm",
    ".bin",
    ".hex",
    ".txt",
    ".lock",
})

_MONOREPO_ROOTS = frozenset({"packages", "crates", "apps", "libs", "services", "modules"})
_TWO_LEVEL_ROOTS = frozenset({"bin", "extensions", "src", "tests", "test", "benchmarks", "tools", "scripts", "docs"})

_OCTAL_RE = re.compile(r"\\([0-7]{3}|[abfnrtv\\\"])")
_SIMPLE_ESCAPES = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
}


@dataclass(frozen=True)
class DiffFile:
    """Single file entry extracted from a unified git diff."""

    path: str
    text: str
    byte_len: int
    added_lines: int
    removed_lines: int
    max_line_bytes: int
    is_binary: bool


def _unquote_git_path(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        out = bytearray()
        pos = 0
        for match in _OCTAL_RE.finditer(inner):
            out.extend(inner[pos:match.start()].encode("utf-8"))
            token = match.group(1)
            if token in _SIMPLE_ESCAPES:
                out.extend(_SIMPLE_ESCAPES[token])
            else:
                out.append(int(token, 8))
            pos = match.end()
        out.extend(inner[pos:].encode("utf-8"))
        value = out.decode("utf-8", errors="replace")
    if value.startswith(("a/", "b/")):
        return value[2:]
    return value


def _extract_path_from_section(lines: list[str]) -> str:
    plus_path = None
    minus_path = None
    rename_to = None
    for line in lines[1:12]:
        if line.startswith("+++ "):
            raw = line[4:].split("\t", 1)[0].strip()
            if raw != "/dev/null":
                plus_path = _unquote_git_path(raw)
        elif line.startswith("--- "):
            raw = line[4:].split("\t", 1)[0].strip()
            if raw != "/dev/null":
                minus_path = _unquote_git_path(raw)
        elif line.startswith("rename to "):
            rename_to = _unquote_git_path(line[len("rename to "):].strip())
        elif line.startswith("@@ "):
            break
    if plus_path:
        return plus_path
    if rename_to:
        return rename_to
    if minus_path:
        return minus_path
    header = lines[0][len("diff --git "):].strip()
    if header.endswith('"'):
        quoted = re.findall(r'"(?:\\.|[^"\\])*"', header)
        if quoted:
            return _unquote_git_path(quoted[-1])
    if header.startswith('"'):
        parts = re.findall(r'"(?:\\.|[^"\\])*"|\S+', header)
        if len(parts) >= 2:
            return _unquote_git_path(parts[-1])
    if " b/" in header:
        return _unquote_git_path("b/" + header.rsplit(" b/", 1)[1])
    parts = header.split()
    return _unquote_git_path(parts[-1]) if parts else ""


def split_unified_diff(patch: str) -> list[DiffFile]:
    """Split a unified git diff into per-file sections.

    Returns an empty list if ``patch`` does not contain standard ``diff --git ``
    headers (for example, synthetic diff snippets in minimal unit tests).
    """
    if not patch:
        return []
    raw_lines = patch.splitlines(keepends=True)
    starts = [idx for idx, line in enumerate(raw_lines) if line.startswith("diff --git ")]
    if not starts:
        return []

    files: list[DiffFile] = []
    for pos, start in enumerate(starts):
        end = starts[pos + 1] if pos + 1 < len(starts) else len(raw_lines)
        section_lines = raw_lines[start:end]
        text = "".join(section_lines)
        stripped_lines = [line.rstrip("\r\n") for line in section_lines]
        path = _extract_path_from_section(stripped_lines)
        added = 0
        removed = 0
        max_line_bytes = 0
        is_binary = False
        for line in stripped_lines:
            llen = len(line.encode("utf-8"))
            if llen > max_line_bytes:
                max_line_bytes = llen
            if line.startswith(("Binary files ", "GIT binary patch")):
                is_binary = True
            elif line.startswith("+") and not line.startswith("+++ "):
                added += 1
            elif line.startswith("-") and not line.startswith("--- "):
                removed += 1
        files.append(
            DiffFile(
                path=path,
                text=text,
                byte_len=len(text.encode("utf-8")),
                added_lines=added,
                removed_lines=removed,
                max_line_bytes=max_line_bytes,
                is_binary=is_binary,
            )
        )
    return files


def _omission_reason(
    item: DiffFile,
    *,
    max_data_file_bytes: int,
    max_data_line_bytes: int,
    max_any_file_bytes: int,
) -> str | None:
    lower_path = item.path.lower()
    name = Path(lower_path).name
    ext = Path(lower_path).suffix
    if name in _LOCKFILE_NAMES:
        return "lockfile"
    if any(lower_path.endswith(suffix) for suffix in _MINIFIED_SUFFIXES):
        return "minified/generated asset"
    if item.is_binary:
        return "binary file"
    if ext in _DATA_EXTS and (item.byte_len > max_data_file_bytes or item.max_line_bytes > max_data_line_bytes):
        return "oversized data/fixture file"
    if item.byte_len > max_any_file_bytes:
        return "oversized file diff"
    return None


def filter_prompt_diff(
    files: list[DiffFile],
    *,
    max_data_file_bytes: int = DEFAULT_MAX_DATA_FILE_BYTES,
    max_data_line_bytes: int = DEFAULT_MAX_DATA_LINE_BYTES,
    max_any_file_bytes: int = DEFAULT_MAX_ANY_FILE_BYTES,
) -> tuple[list[DiffFile], list[str]]:
    """Separate reviewable code diffs from oversized generated/data/lockfile diffs."""
    kept: list[DiffFile] = []
    omitted: list[str] = []
    for item in files:
        reason = _omission_reason(
            item,
            max_data_file_bytes=max_data_file_bytes,
            max_data_line_bytes=max_data_line_bytes,
            max_any_file_bytes=max_any_file_bytes,
        )
        if reason is not None:
            size_kib = max(1, round(item.byte_len / 1024))
            omitted.append(
                f"- {item.path} (~{size_kib} KiB, +{item.added_lines}/-{item.removed_lines} lines — {reason})"
            )
        else:
            kept.append(item)
    return kept, omitted


def _group_key(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 3 and parts[0] in _MONOREPO_ROOTS:
        return "/".join(parts[:3])
    if len(parts) >= 2 and parts[0] in _TWO_LEVEL_ROOTS:
        return "/".join(parts[:2])
    if len(parts) >= 2:
        return "/".join(parts[:-1])
    return ""


def chunk_diff_files(
    files: list[DiffFile],
    *,
    trigger_bytes: int = DEFAULT_CHUNK_TRIGGER_BYTES,
    target_chunk_bytes: int = DEFAULT_TARGET_CHUNK_BYTES,
    max_chunks: int = DEFAULT_MAX_DIFF_CHUNKS,
) -> list[list[DiffFile]]:
    """Split large diffs into balanced package/directory-cohesive chunks."""
    if not files:
        return []
    total_bytes = sum(item.byte_len for item in files)
    if max_chunks <= 1 or len(files) <= 1 or total_bytes <= trigger_bytes:
        return [list(files)]

    desired = min(max_chunks, max(2, math.ceil(total_bytes / max(1, target_chunk_bytes))))
    per_chunk = total_bytes / desired

    # Preserve deterministic order while grouping adjacent files in the same package/directory.
    groups: list[list[DiffFile]] = []
    group_map: dict[str, list[DiffFile]] = {}
    for item in files:
        key = _group_key(item.path)
        bucket = group_map.get(key)
        if bucket is None:
            bucket = []
            group_map[key] = bucket
            groups.append(bucket)
        bucket.append(item)

    # Flatten oversized single-directory groups into individual files so one huge folder
    # cannot starve the remaining chunks, while keeping normal folders atomic.
    units: list[list[DiffFile]] = []
    for grp in groups:
        grp_bytes = sum(f.byte_len for f in grp)
        if len(grp) > 1 and grp_bytes > per_chunk * 1.1:
            units.extend([f] for f in grp)
        else:
            units.append(grp)

    chunks: list[list[DiffFile]] = []
    current: list[DiffFile] = []
    current_bytes = 0
    remaining_bytes = total_bytes
    for idx, unit in enumerate(units):
        unit_bytes = sum(f.byte_len for f in unit)
        remaining_chunks = desired - len(chunks)
        target = remaining_bytes / max(1, remaining_chunks)
        units_left = len(units) - idx
        if (
            current
            and remaining_chunks > 1
            and units_left >= remaining_chunks - 1
            and abs((current_bytes + unit_bytes) - target) > abs(current_bytes - target)
        ):
            chunks.append(current)
            remaining_bytes -= current_bytes
            current = list(unit)
            current_bytes = unit_bytes
        else:
            current.extend(unit)
            current_bytes += unit_bytes
    if current:
        chunks.append(current)
    return chunks


def format_file_manifest(files: list[DiffFile], *, limit: int = 120) -> str:
    """Format a compact PR-wide file manifest for chunked or rule-filtered passes."""
    if not files:
        return ""
    lines = [f"- {item.path} (+{item.added_lines}/-{item.removed_lines})" for item in files[:limit]]
    if len(files) > limit:
        lines.append(f"- ... (+{len(files) - limit} more files)")
    return "\n".join(lines)


def render_prompt_patch(
    chunk_files: list[DiffFile],
    *,
    omitted_summaries: list[str] = (),
    all_files: list[DiffFile] = (),
    include_manifest: bool = False,
) -> str:
    """Render the unified diff text for a review pass or chunk."""
    header_parts: list[str] = []
    if include_manifest and all_files:
        header_parts.append(
            "Pull request changed files manifest (all files in PR, for context):\n"
            + format_file_manifest(all_files)
        )
    if omitted_summaries:
        header_parts.append(
            "Omitted oversized or generated file diffs (inspect in checkout only if relevant):\n"
            + "\n".join(omitted_summaries)
        )
    body = "".join(item.text for item in chunk_files)
    if not body and header_parts:
        header_parts.append("(No remaining inline code diffs in this section.)")
    if header_parts:
        return "\n\n".join(header_parts) + ("\n\n" + body if body else "")
    return body


def prioritize_patch_for_files(
    files: list[DiffFile],
    omitted_summaries: list[str],
    priority_paths: set[str],
    *,
    max_bytes: int = DEFAULT_PASS2_MAX_DIFF_BYTES,
) -> str:
    """Build a bounded verification diff placing candidate blocker files first."""
    ordered = [item for item in files if item.path in priority_paths] + [
        item for item in files if item.path not in priority_paths
    ]
    selected: list[DiffFile] = []
    used = 0
    extra_omitted = list(omitted_summaries)
    for item in ordered:
        if selected and used + item.byte_len > max_bytes and item.path not in priority_paths:
            extra_omitted.append(
                f"- {item.path} (~{max(1, round(item.byte_len / 1024))} KiB — omitted from verification diff budget; inspect in checkout if needed)"
            )
            continue
        selected.append(item)
        used += item.byte_len
    return render_prompt_patch(
        selected,
        omitted_summaries=extra_omitted,
        all_files=files,
        include_manifest=bool(extra_omitted),
    )


def prepare_pass_diff_chunks(
    raw_patch: str,
    diff_files: list[DiffFile],
    filtered_files: list[DiffFile],
    omitted_summaries: list[str],
    pass_rules,
    *,
    rule_matches_path_fn,
    max_diff_chunks: int = DEFAULT_MAX_DIFF_CHUNKS,
) -> list[tuple[str, list[str]]]:
    """Build per-chunk (patch_text, chunk_paths) pairs for a single review pass."""
    if not diff_files:
        return [(raw_patch, [])]

    if pass_rules and all(rule.scope == "diff" for rule in pass_rules):
        pass_files = [
            item for item in filtered_files
            if any(rule_matches_path_fn(rule, item.path) for rule in pass_rules)
        ]
    else:
        pass_files = list(filtered_files)

    # Chunk only passes containing blocking diff-scoped rules (e.g. defects).
    # Advisory-only passes stay single-pass (still benefiting from oversized-file
    # and excluded-path filtering) so chunking never multiplies advisory nitpicks.
    chunkable = any(rule.scope == "diff" and rule.severity == "blocking" for rule in pass_rules)
    chunks = chunk_diff_files(pass_files, max_chunks=max_diff_chunks if chunkable else 1)
    if not chunks:
        return [(
            render_prompt_patch(
                [],
                omitted_summaries=omitted_summaries,
                all_files=diff_files,
                include_manifest=True,
            ),
            [],
        )]

    if len(chunks) == 1 and not omitted_summaries and len(pass_files) == len(diff_files):
        return [(raw_patch, [item.path for item in chunks[0]])]

    include_manifest = (len(chunks) > 1) or (len(pass_files) < len(diff_files))
    return [
        (
            render_prompt_patch(
                chunk,
                omitted_summaries=omitted_summaries,
                all_files=diff_files,
                include_manifest=include_manifest,
            ),
            [item.path for item in chunk],
        )
        for chunk in chunks
    ]

