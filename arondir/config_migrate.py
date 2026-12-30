"""Rewrite pre-cleanup configuration text to the canonical layout.

`config.load` and the configuration editor run this before parsing, so old
files are migrated (and persisted) instead of being accepted as aliases.
`config.parse` itself rejects every shape handled here. The rewrite is
idempotent and verifies its result against the parsed document.
"""

import json
import re
import tomllib

from .models import DEFAULT_REASONING_EFFORT, MODEL_ID_RE, REASONING_EFFORTS
from .sandbox import HarnessError, _endpoint

_OLD_MODEL_KEYS = frozenset({"endpoint", "model", "reasoning_effort"})
_NEW_MODEL_KEYS = {"endpoints", "models", "routing"}
_PR_MAINTENANCE_KEYS = ("auto_merge_assigned_prs", "trusted_review_bots")
_TOP_RENAMES = (
    ("timeout", "task_timeout"),
    ("git_timeout", "github_timeout"),
    ("monitor_limit", "scan_limit"),
)
_REVIEW_RENAMES = (
    ("auto_review_owner", "owner"),
    ("auto_review_self", "self"),
    ("auto_review_bots", "bots"),
    ("auto_review_drafts", "drafts"),
    ("config_repo", "policy_repo"),
    ("config_branch", "policy_branch"),
    ("config_path", "policy_path"),
)
_HEADER_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")


def _key_pattern(key):
    return re.compile(rf'^(\s*["\']?{re.escape(key)}["\']?\s*=)(.*)$')


def _replace_key(line, old, new):
    ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
    body = line[:-len(ending)] if ending else line
    match = _key_pattern(old).match(body)
    if not match:
        return None
    return body[:match.start(1)] + match.group(1).replace(old, new, 1) + body[match.end(1):] + ending


def _assignment_key(line, keys):
    body = line.rstrip("\r\n")
    for key in keys:
        if _key_pattern(key).match(body):
            return key
    return None


def _rename_review_key(line, old, new):
    """Rename a reviews key written plainly, as `reviews.<key>`, or inside `reviews = {...}`."""
    renamed = _replace_key(line, old, new)
    if renamed is not None:
        return renamed
    dotted = re.match(
        rf'^(\s*["\']?reviews["\']?\s*\.\s*["\']?){re.escape(old)}(["\']?\s*=)', line.rstrip("\r\n")
    )
    if dotted:
        return line[:dotted.end(1)] + new + line[dotted.start(2):]
    start = line.find("{")
    if start >= 0 and re.match(r'^\s*["\']?reviews["\']?\s*=\s*\{', line.rstrip("\r\n")):
        head, body = line[:start], line[start:]
        pattern = re.compile(r"([{,]\s*[\"']?)" + re.escape(old) + r"([\"']?\s*=)")
        if pattern.search(body):
            return head + pattern.sub(lambda m: m.group(1) + new + m.group(2), body, count=1)
    return None


def _assignment_end(lines, start):
    """Index just past the assignment starting at `start`, including multiline values."""
    depth = 0
    quote = None
    triple = False
    for index in range(start, len(lines)):
        line = lines[index]
        pos = 0
        while pos < len(line):
            char = line[pos]
            if quote:
                if triple and line.startswith(quote * 3, pos):
                    quote = None
                    triple = False
                    pos += 3
                    continue
                if char == "\\" and not triple and quote == '"':
                    pos += 2
                    continue
                if char == quote and not triple:
                    quote = None
                pos += 1
                continue
            if char == "#":
                break  # Rest of the line is a comment; brackets in it do not count.
            if line.startswith('"""', pos) or line.startswith("'''", pos):
                quote = line[pos]
                triple = True
                pos += 3
                continue
            if char in "\"'":
                quote = char
                pos += 1
                continue
            if char in "[{(":
                depth += 1
            elif char in "]})":
                depth -= 1
            pos += 1
        if depth <= 0 and quote is None:
            return index + 1
    return len(lines)


def _string_continuations(lines):
    """Indices of lines that continue a multiline (triple-quoted) string.

    Rename and header handling must not touch these lines: a `key = ...` or
    `[table]` inside a string is content, not configuration.
    """
    continuations = set()
    quote = None
    triple = False
    for index, line in enumerate(lines):
        if quote is not None:
            continuations.add(index)
        pos = 0
        while pos < len(line):
            char = line[pos]
            if quote:
                if triple and line.startswith(quote * 3, pos):
                    quote = None
                    triple = False
                    pos += 3
                    continue
                if char == "\\" and not triple and quote == '"':
                    pos += 2
                    continue
                if char == quote and not triple:
                    quote = None
                pos += 1
                continue
            if char == "#":
                break
            if line.startswith('"""', pos) or line.startswith("'''", pos):
                quote = line[pos]
                triple = True
                pos += 3
                continue
            if char in "\"'":
                quote = char
                pos += 1
                continue
            pos += 1
    return continuations


def _validate_old_model(raw):
    endpoint_url = raw.get("endpoint")
    model_id = raw.get("model")
    reasoning_effort = raw.get("reasoning_effort", DEFAULT_REASONING_EFFORT)
    if not isinstance(endpoint_url, str) or not endpoint_url.strip():
        raise ValueError("old configuration requires a non-empty top-level endpoint")
    try:
        _endpoint(endpoint_url)
    except HarnessError as exc:
        raise ValueError("old endpoint must be a loopback HTTP(S) or remote HTTPS URL") from exc
    if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
        raise ValueError("old model must be a valid model identifier")
    if reasoning_effort not in REASONING_EFFORTS:
        raise ValueError(f"reasoning_effort must be one of {', '.join(REASONING_EFFORTS)}")
    return endpoint_url, model_id, reasoning_effort


def migrate_config_text(text: str) -> tuple[str, bool]:
    """Migrate old configuration shapes to the canonical layout."""
    raw = tomllib.loads(text)
    old_model = _OLD_MODEL_KEYS & raw.keys()
    if old_model and _NEW_MODEL_KEYS & raw.keys():
        raise ValueError(
            "cannot mix old top-level endpoint/model/reasoning_effort "
            "with [endpoints]/[models]/[routing]"
        )
    pr_top = [key for key in _PR_MAINTENANCE_KEYS if key in raw]
    if pr_top and "pr_maintenance" in raw:
        raise ValueError("cannot mix top-level pr_maintenance keys with [pr_maintenance]")
    for old, new in _TOP_RENAMES:
        if old in raw and new in raw:
            raise ValueError(f"cannot mix {old} with {new}")
    reviews = raw.get("reviews")
    reviews = reviews if isinstance(reviews, dict) else {}
    for old, new in _REVIEW_RENAMES:
        if old in reviews and new in reviews:
            raise ValueError(f"cannot mix reviews.{old} with reviews.{new}")
    if not old_model and not pr_top and "legacy_owner" not in raw \
            and not any(old in raw for old, _ in _TOP_RENAMES) \
            and not any(old in reviews for old, _ in _REVIEW_RENAMES):
        return text, False

    endpoint_url = model_id = reasoning_effort = None
    if old_model:
        endpoint_url, model_id, reasoning_effort = _validate_old_model(raw)
    for key in pr_top:
        if not isinstance(raw[key], list) or not all(isinstance(item, str) for item in raw[key]):
            raise ValueError("Could not safely migrate config.toml automatically; fix pr_maintenance values manually.")

    expected = dict(raw)
    if old_model:
        for key in _OLD_MODEL_KEYS:
            expected.pop(key, None)
        expected["endpoints"] = {"default": {"url": endpoint_url}}
        expected["models"] = {"default": {
            "endpoint": "default", "model": model_id, "reasoning_effort": reasoning_effort,
        }}
        expected["routing"] = {"default": "default"}
    for old, new in _TOP_RENAMES:
        if old in raw:
            expected[new] = expected.pop(old)
    expected.pop("legacy_owner", None)
    if pr_top:
        for key in pr_top:
            expected.pop(key)
        expected["pr_maintenance"] = {key: raw[key] for key in _PR_MAINTENANCE_KEYS if key in raw}
    if reviews:
        expected["reviews"] = {dict(_REVIEW_RENAMES).get(key, key): value for key, value in reviews.items()}

    drop_top = set(_OLD_MODEL_KEYS) | set(_PR_MAINTENANCE_KEYS) | {"legacy_owner"}
    lines = text.splitlines(keepends=True)
    continuations = _string_continuations(lines)
    kept = []
    index = 0
    in_table = False
    while index < len(lines):
        line = lines[index]
        if index in continuations:
            kept.append(line)
            index += 1
            continue
        if _HEADER_RE.match(line.rstrip("\r\n")):
            in_table = True
            kept.append(line)
            index += 1
            continue
        if not in_table and _assignment_key(line, drop_top) is not None:
            index = _assignment_end(lines, index)
            continue
        if not in_table:
            for old, new in _TOP_RENAMES:
                renamed = _replace_key(line, old, new)
                if renamed is not None:
                    line = renamed
                    break
        for old, new in _REVIEW_RENAMES:
            renamed = _rename_review_key(line, old, new)
            if renamed is not None:
                line = renamed
        kept.append(line)
        index += 1

    blocks = []
    if old_model:
        blocks += [
            "[endpoints.default]",
            f"url = {json.dumps(endpoint_url)}",
            "",
            "[models.default]",
            'endpoint = "default"',
            f"model = {json.dumps(model_id)}",
            f"reasoning_effort = {json.dumps(reasoning_effort)}",
            "",
            "[routing]",
            'default = "default"',
            "",
        ]
    if pr_top:
        blocks += ["[pr_maintenance]"] + [
            f"{key} = {json.dumps(raw[key])}"
            for key in _PR_MAINTENANCE_KEYS if key in raw
        ] + [""]
    migrated = "".join(kept)
    if blocks:
        line_ending = "\r\n" if "\r\n" in text else "\n"
        if migrated and not migrated.endswith(("\n", "\r")):
            migrated += line_ending
        if migrated and not migrated.endswith((line_ending * 2, "\n\n")):
            migrated += line_ending
        migrated += line_ending.join(blocks)
    try:
        migrated_raw = tomllib.loads(migrated)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            "Could not safely migrate config.toml automatically; "
            "convert it to the current layout manually."
        ) from exc
    if migrated_raw != expected:
        raise ValueError(
            "Could not safely migrate config.toml automatically; "
            "convert it to the current layout manually."
        )
    return migrated, True
