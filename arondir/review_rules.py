"""Read built-in, global host, and base-commit repository review rules."""

from collections.abc import Collection
from dataclasses import dataclass, replace
import hashlib
from importlib import resources
import json
import os
import re
import stat
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

import yaml

from .github import SHA
from .targetgit import TargetGit, TargetGitError

_YAML = (".coderabbit.yaml", ".coderabbit.yml")
_DOCS = ".coderabbit/instructions/"
_STYLE_DOC_NAMES = ("CODESTYLE.md", "STYLEGUIDE.md")
_MD_REF_RE = re.compile(r"(?<![A-Za-z0-9_./-])(?:\./)?([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.md)(?![A-Za-z0-9_./-])")
_MAX_REFERENCED_DOCS = 8
_MAX_STYLE_DOC_BYTES = 32 * 1024
_ARONDIR_TOML = ".arondir/review.toml"
_ARONDIR_DOCS = ".arondir/reviews/"
_MAX_PROMPT = 24 * 1024
_MAX_RULE_FILES = 64
_MAX_MD_BYTES = 64 * 1024
_MAX_TOML_BYTES = 16 * 1024
_MAX_REPO_INSTRUCTIONS_BYTES = 8 * 1024
_BUILTIN_ORDER = (
    "defects",
    "closing-issues",
    "docs-sync",
    "consistency",
    "logging-naming",
    "api-encapsulation",
    "duplication",
    "repo-fit",
    "alternatives",
    "test-quality",
)
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,49}")
_PASS_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_SEVERITIES = {"blocking", "advisory"}
_SCOPES = {"diff", "pr"}
_GLOBAL_TOML_KEYS = {"enabled", "severity", "pass", "locked", "paths", "exclude", "model"}
_REPO_TOML_KEYS = {"enabled", "severity", "pass", "paths", "exclude", "model"}
_MD_FRONTMATTER_KEYS = {
    "id", "title", "enabled", "severity", "scope", "pass", "paths", "exclude", "requires_issues", "locked", "model",
}


@dataclass
class ReviewRule:
    id: str
    title: str
    enabled: bool
    severity: Literal["blocking", "advisory"]
    scope: Literal["diff", "pr"]
    pass_name: str
    paths: list[str]
    exclude: list[str]
    locked: bool
    requires_issues: bool
    body: str
    trusted: bool
    source: str
    repo_addendum: str = ""
    model: str | None = None


@dataclass
class ResolvedRules:
    rules: list[ReviewRule]
    repo_instructions: str
    legacy_guidance: list[dict]
    private_texts: list[str]
    warnings: list[tuple[str, dict]]


def hide_head_instructions(target, checkout):
    # OpenCode 2.2.5's read tool can inject nested AGENTS.md independently
    # of project-config discovery. Only modify the disposable review copy.
    if not isinstance(target, TargetGit):
        return
    if checkout != target.work or checkout.is_symlink():
        raise TargetGitError("Expected a disposable review checkout")

    def unreadable(error):
        raise TargetGitError("Could not inspect review checkout") from error

    for directory, _, files in os.walk(checkout, onerror=unreadable, followlinks=False):
        for name in ("AGENTS.md", "CLAUDE.md"):
            if name in files:
                (Path(directory) / name).unlink()


class _RulesLoader(yaml.SafeLoader):
    depth = 0

    def compose_node(self, parent, index):
        event = self.peek_event()
        if self.depth >= 24 or getattr(event, "anchor", None) or getattr(event, "tag", None):
            raise yaml.YAMLError("Unsupported tag, alias or nesting in review rules")
        self.depth += 1
        node = super().compose_node(parent, index)
        self.depth -= 1
        return node


def _load_yaml(text):
    try:
        data = yaml.load(text, Loader=_RulesLoader)
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_yaml_strict(text):
    try:
        data = yaml.load(text, Loader=_RulesLoader)
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("Malformed YAML frontmatter") from exc
    if not isinstance(data, dict):
        raise ValueError("YAML frontmatter must be a mapping")
    return data


def _matches(path, pattern):
    # Match each component separately. A globstar consumes zero or more
    # components. Track reachable offsets to avoid exponential backtracking.
    offsets = {0}
    for component in pattern.removeprefix("./").split("/"):
        if component == "**":
            offsets = range(min(offsets), len(path) + 1)
        else:
            offsets = {i + 1 for i in offsets if i < len(path) and fnmatchcase(path[i], component)}
        if not offsets:
            return False
    return len(path) in offsets


def _globs(patterns):
    if not isinstance(patterns, list) or len(patterns) > 64:
        return None
    result = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not 0 < len(pattern) <= 256:
            return None
        # Support common extension lists such as **/*.{js,ts,tsx}.
        brace = re.fullmatch(r"([^{}]*)\{([^{}]*)\}([^{}]*)", pattern)
        if brace:
            result.extend(brace[1] + part + brace[3] for part in brace[2].split(","))
        else:
            result.append(pattern)
        if len(result) > 64:
            return None
    return result


def _validate_rule_field(key: str, value, *, allow_locked: bool) -> tuple[str, object] | None:
    if key == "title":
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ValueError("Rule title must be a single-line string")
        cleaned = value.strip()
        if not 0 < len(cleaned) <= 120:
            raise ValueError("Rule title must be between 1 and 120 characters")
        return "title", cleaned
    if key == "enabled":
        if type(value) is not bool:
            raise ValueError("Rule enabled must be a boolean")
        return "enabled", value
    if key == "severity":
        if not isinstance(value, str) or value not in _SEVERITIES:
            raise ValueError("Rule severity must be 'blocking' or 'advisory'")
        return "severity", value
    if key == "scope":
        if not isinstance(value, str) or value not in _SCOPES:
            raise ValueError("Rule scope must be 'diff' or 'pr'")
        return "scope", value
    if key == "pass":
        if not isinstance(value, str) or not _PASS_RE.fullmatch(value):
            raise ValueError("Rule pass must match [a-z0-9][a-z0-9_-]{0,31}")
        return "pass_name", value
    if key == "paths":
        include = _globs(value)
        if not include:
            raise ValueError("Rule paths must be a non-empty list of valid globs")
        return "paths", include
    if key == "exclude":
        exclude = _globs(value)
        if exclude is None:
            raise ValueError("Rule exclude must be a list of valid globs")
        return "exclude", exclude
    if key == "requires_issues":
        if type(value) is not bool:
            raise ValueError("Rule requires_issues must be a boolean")
        return "requires_issues", value
    if key == "locked":
        if not allow_locked:
            return None
        if type(value) is not bool:
            raise ValueError("Rule locked must be a boolean")
        return "locked", value
    if key == "model":
        if not isinstance(value, str):
            raise ValueError("Rule model must match [a-z0-9][a-z0-9_-]{0,31} or be empty")
        if value == "":
            return "model", None
        if not _PASS_RE.fullmatch(value):
            raise ValueError("Rule model must match [a-z0-9][a-z0-9_-]{0,31} or be empty")
        return "model", value
    return None


def _parse_rule_markdown(
    text: str,
    *,
    allow_locked: bool,
    warnings: list[tuple[str, dict]] | None = None,
    source: str = "",
) -> tuple[str, dict, str]:
    if not isinstance(text, str) or "\0" in text:
        raise ValueError("Rule markdown must be valid text without NUL bytes")
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise ValueError("Rule markdown must start with YAML frontmatter")
    header, sep, body = normalized.removeprefix("---\n").partition("\n---\n")
    if not sep:
        raise ValueError("Rule markdown is missing closing frontmatter delimiter")
    meta = _load_yaml_strict(header)
    rule_id = meta.get("id")
    if not isinstance(rule_id, str) or not _ID_RE.fullmatch(rule_id):
        raise ValueError("Rule id is missing or invalid")
    body_text = body.strip()
    if not body_text:
        raise ValueError("Rule body must not be empty")
    unknown_keys = sorted(str(k) for k in meta.keys() - _MD_FRONTMATTER_KEYS)
    if unknown_keys and warnings is not None:
        warnings.append((
            "review_rules_warning",
            {"path": source, "rule_id": rule_id, "reason": f"unsupported frontmatter keys: {unknown_keys}"},
        ))
    fields: dict[str, object] = {}
    for key in ("title", "enabled", "severity", "scope", "pass", "paths", "exclude", "requires_issues", "locked", "model"):
        if key not in meta:
            continue
        if key == "title" and meta[key] is None:
            continue
        validated = _validate_rule_field(key, meta[key], allow_locked=allow_locked)
        if validated is not None:
            attr, val = validated
            fields[attr] = val
    return rule_id, fields, body_text


def _new_rule(rule_id: str, fields: dict, body: str, *, trusted: bool, source: str) -> ReviewRule:
    return ReviewRule(
        id=rule_id,
        title=fields.get("title", rule_id),
        enabled=fields.get("enabled", True),
        severity=fields.get("severity", "advisory"),
        scope=fields.get("scope", "diff"),
        pass_name=fields.get("pass_name", "default"),
        paths=list(fields.get("paths", ["**"])),
        exclude=list(fields.get("exclude", [])),
        locked=bool(fields.get("locked", False)),
        requires_issues=bool(fields.get("requires_issues", False)),
        body=body,
        trusted=trusted,
        source=source,
        model=fields.get("model"),
    )


def _apply_fields(rule: ReviewRule, fields: dict, *, allowed_attrs: tuple[str, ...] | None = None) -> None:
    for attr, value in fields.items():
        if allowed_attrs is not None and attr not in allowed_attrs:
            continue
        if isinstance(value, list):
            value = list(value)
        setattr(rule, attr, value)


def load_builtin_rules() -> list[ReviewRule]:
    """Load the packaged built-in review rules in canonical order."""
    package_dir = resources.files("arondir").joinpath("default_rules")
    rules: list[ReviewRule] = []
    for name in _BUILTIN_ORDER:
        filename = f"{name}.md"
        text = package_dir.joinpath(filename).read_text(encoding="utf-8")
        rule_id, fields, body = _parse_rule_markdown(text, allow_locked=False)
        rules.append(_new_rule(rule_id, fields, body, trusted=True, source=f"builtin:{filename}"))
    return rules


def _read_host_fd(dir_fd: int, dir_path: Path, name: str, max_bytes: int, warnings: list[tuple[str, dict]]) -> bytes | None:
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | getattr(os, "O_CLOEXEC", 0)
    entry_path = str(dir_path / name)
    try:
        fd = os.open(name, file_flags, dir_fd=dir_fd)
    except OSError as exc:
        warnings.append(("review_rules_warning", {"path": entry_path, "reason": type(exc).__name__}))
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            warnings.append(("review_rules_warning", {"path": entry_path, "reason": "not a regular file"}))
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, max_bytes + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            warnings.append(("review_rules_warning", {"path": entry_path, "reason": f"exceeds {max_bytes} bytes"}))
            return None
        return data
    except OSError as exc:
        warnings.append(("review_rules_warning", {"path": entry_path, "reason": type(exc).__name__}))
        return None
    finally:
        os.close(fd)


def _read_host_rules_dir(rules_dir: str, *, rules_dir_explicit: bool) -> tuple[bytes | None, list[tuple[str, bytes]], list[tuple[str, dict]]]:
    warnings: list[tuple[str, dict]] = []
    if not rules_dir:
        return None, [], warnings
    dir_path = Path(rules_dir).expanduser()
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        dir_fd = os.open(dir_path, dir_flags)
    except FileNotFoundError:
        if rules_dir_explicit:
            warnings.append(("review_rules_warning", {"path": str(dir_path), "reason": "missing rules_dir"}))
        return None, [], warnings
    except OSError as exc:
        warnings.append(("review_rules_warning", {"path": str(dir_path), "reason": type(exc).__name__}))
        return None, [], warnings
    try:
        entries = sorted(os.listdir(dir_fd))
        toml_bytes = None
        if "review.toml" in entries:
            toml_bytes = _read_host_fd(dir_fd, dir_path, "review.toml", _MAX_TOML_BYTES, warnings)
        md_names = [name for name in entries if name.endswith(".md") and name.lower() != "readme.md"]
        if len(md_names) > _MAX_RULE_FILES:
            warnings.append((
                "review_rules_warning",
                {"path": str(dir_path), "reason": f"exceeds {_MAX_RULE_FILES} rule files"},
            ))
            md_names = md_names[:_MAX_RULE_FILES]
        md_files: list[tuple[str, bytes]] = []
        for name in md_names:
            raw = _read_host_fd(dir_fd, dir_path, name, _MAX_MD_BYTES, warnings)
            if raw is not None:
                md_files.append((name, raw))
        return toml_bytes, md_files, warnings
    finally:
        os.close(dir_fd)


def global_rules_digest(rules_dir: str) -> str:
    """Return a SHA-256 hex digest of regular review.toml and *.md files in rules_dir, or ''."""
    toml_bytes, md_files, _ = _read_host_rules_dir(rules_dir, rules_dir_explicit=False)
    items: list[tuple[str, bytes]] = []
    if toml_bytes is not None:
        items.append(("review.toml", toml_bytes))
    items.extend(md_files)
    if not items:
        return ""
    digest = hashlib.sha256()
    for name, raw in sorted(items, key=lambda pair: pair[0]):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(raw)).encode("ascii"))
        digest.update(b"\0")
        digest.update(raw)
        digest.update(b"\0")
    return digest.hexdigest()


def _apply_toml_overrides(
    text: str,
    rules_by_id: dict[str, ReviewRule],
    warnings: list[tuple[str, dict]],
    *,
    source: str,
    trusted_layer: bool,
) -> str:
    if "\0" in text:
        warnings.append(("review_rules_warning", {"path": source, "reason": "NUL byte in TOML"}))
        return ""
    try:
        doc = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError) as exc:
        warnings.append(("review_rules_warning", {"path": source, "reason": type(exc).__name__}))
        return ""
    if not isinstance(doc, dict):
        return ""
    allowed_top = {"rules"} if trusted_layer else {"review", "rules"}
    unknown_top = doc.keys() - allowed_top
    if unknown_top:
        warnings.append((
            "review_rules_warning",
            {"path": source, "reason": f"unsupported top-level tables: {sorted(unknown_top)}"},
        ))

    instructions = ""
    if "review" in doc and not trusted_layer:
        review_tbl = doc["review"]
        if not isinstance(review_tbl, dict):
            warnings.append(("review_rules_warning", {"path": source, "reason": "[review] must be a table"}))
        else:
            unknown_review = review_tbl.keys() - {"instructions"}
            if unknown_review:
                warnings.append((
                    "review_rules_warning",
                    {"path": source, "reason": f"unsupported [review] keys: {sorted(unknown_review)}"},
                ))
            if "instructions" in review_tbl:
                raw_instr = review_tbl["instructions"]
                if (
                    not isinstance(raw_instr, str)
                    or "\0" in raw_instr
                    or len(raw_instr.encode("utf-8")) > _MAX_REPO_INSTRUCTIONS_BYTES
                ):
                    warnings.append((
                        "review_rules_warning",
                        {"path": source, "reason": "invalid [review].instructions"},
                    ))
                else:
                    cleaned = raw_instr.strip()
                    if cleaned:
                        instructions = cleaned

    if "rules" in doc:
        rules_tbl = doc["rules"]
        if not isinstance(rules_tbl, dict):
            warnings.append(("review_rules_warning", {"path": source, "reason": "[rules] must be a table"}))
            return instructions
        allowed_keys = _GLOBAL_TOML_KEYS if trusted_layer else _REPO_TOML_KEYS
        for rule_id, spec in rules_tbl.items():
            if not isinstance(rule_id, str) or not _ID_RE.fullmatch(rule_id) or not isinstance(spec, dict):
                warnings.append((
                    "review_rules_warning",
                    {"path": source, "rule_id": str(rule_id), "reason": "invalid rule override"},
                ))
                continue
            target_rule = rules_by_id.get(rule_id)
            if target_rule is None:
                warnings.append((
                    "review_rules_warning",
                    {"path": source, "rule_id": rule_id, "reason": "unknown rule_id"},
                ))
                continue
            if not trusted_layer and target_rule.locked:
                warnings.append(("review_rule_locked_override_ignored", {"rule_id": rule_id}))
                continue
            unknown_keys = spec.keys() - allowed_keys
            if unknown_keys:
                warnings.append((
                    "review_rules_warning",
                    {"path": source, "rule_id": rule_id, "reason": f"unsupported keys: {sorted(unknown_keys)}"},
                ))
            for key in allowed_keys:
                if key not in spec:
                    continue
                try:
                    validated = _validate_rule_field(key, spec[key], allow_locked=trusted_layer)
                except ValueError as exc:
                    warnings.append((
                        "review_rules_warning",
                        {"path": source, "rule_id": rule_id, "reason": str(exc)},
                    ))
                    continue
                if validated is not None:
                    attr, val = validated
                    setattr(target_rule, attr, list(val) if isinstance(val, list) else val)
    return instructions


def _load_repo_arondir_blobs(
    target, base: str, warnings: list[tuple[str, dict]],
) -> tuple[str | None, list[tuple[str, str]]]:
    tree = target.text("--literal-pathspecs", "ls-tree", "-rlz", base, "--", _ARONDIR_TOML, _ARONDIR_DOCS)
    toml_blob = None
    md_blobs: list[tuple[str, str, int]] = []
    for entry in tree.split("\0"):
        if not entry or "\t" not in entry:
            continue
        info, _, name = entry.partition("\t")
        parts = info.split()
        if len(parts) != 4:
            continue
        mode, kind, oid, size_str = parts
        if mode not in {"100644", "100755"} or kind != "blob" or not SHA.fullmatch(oid):
            warnings.append(("review_rules_warning", {"path": name, "reason": "unsupported git object"}))
            continue
        size = int(size_str)
        if name == _ARONDIR_TOML:
            toml_blob = (oid, size)
        elif name.startswith(_ARONDIR_DOCS) and name.endswith(".md") and Path(name).name.lower() != "readme.md":
            md_blobs.append((name, oid, size))

    toml_text = None
    if toml_blob is not None:
        oid, size = toml_blob
        if size > _MAX_TOML_BYTES:
            warnings.append((
                "review_rules_warning",
                {"path": _ARONDIR_TOML, "reason": f"exceeds {_MAX_TOML_BYTES} bytes"},
            ))
        elif size > 0:
            text = target.text("cat-file", "blob", oid)
            if "\0" in text:
                warnings.append(("review_rules_warning", {"path": _ARONDIR_TOML, "reason": "NUL byte in file"}))
            elif text:
                toml_text = text

    md_blobs.sort(key=lambda item: item[0])
    if len(md_blobs) > _MAX_RULE_FILES:
        warnings.append((
            "review_rules_warning",
            {"path": _ARONDIR_DOCS, "reason": f"exceeds {_MAX_RULE_FILES} rule files"},
        ))
        md_blobs = md_blobs[:_MAX_RULE_FILES]

    md_texts: list[tuple[str, str]] = []
    for name, oid, size in md_blobs:
        if size > _MAX_MD_BYTES:
            warnings.append((
                "review_rules_warning",
                {"path": name, "reason": f"exceeds {_MAX_MD_BYTES} bytes"},
            ))
            continue
        if size <= 0:
            continue
        text = target.text("cat-file", "blob", oid)
        if "\0" in text:
            warnings.append(("review_rules_warning", {"path": name, "reason": "NUL byte in file"}))
            continue
        if text:
            md_texts.append((name, text))
    return toml_text, md_texts


def _changed_paths(target, base: str, head: str) -> list[list[str]]:
    # NUL-delimited status/name pairs preserve whitespace even though text() strips its output.
    changes = target.text("diff", "--name-status", "--no-renames", "-z", f"{base}...{head}", "--")
    return [name.split("/") for name in changes.split("\0")[1:2048:2] if name and len(name) <= 1024]


def rule_matches_path(rule: ReviewRule, path: str) -> bool:
    """Return True if a relative POSIX path matches a rule's paths and not its excludes."""
    parts = [part for part in path.split("/") if part]
    if not parts:
        return False
    return any(_matches(parts, p) for p in rule.paths) and not any(_matches(parts, p) for p in rule.exclude)


def _rule_matches_paths(rule: ReviewRule, paths: list[list[str]]) -> bool:
    for path in paths:
        if any(_matches(path, p) for p in rule.paths) and not any(_matches(path, p) for p in rule.exclude):
            return True
    return False


def _is_coderabbit_source(source: str) -> bool:
    return source in _YAML or source.startswith(_DOCS)


def resolve_review_rules(
    target,
    base: str,
    head: str,
    *,
    rules_dir: str = "",
    rules_dir_explicit: bool = False,
    has_closing_issues: bool = False,
    available_models: Collection[str] | None = None,
) -> ResolvedRules:
    """Resolve active rules across built-in, global host, and base-commit repo layers."""
    rules = load_builtin_rules()
    rules_by_id = {rule.id: rule for rule in rules}
    private_texts: list[str] = []

    toml_bytes, md_files, warnings = _read_host_rules_dir(rules_dir, rules_dir_explicit=rules_dir_explicit)
    for name, raw in md_files:
        entry_path = str(Path(rules_dir).expanduser() / name)
        try:
            text = raw.decode("utf-8")
            rule_id, fields, body = _parse_rule_markdown(
                text, allow_locked=True, warnings=warnings, source=entry_path,
            )
        except (UnicodeDecodeError, ValueError) as exc:
            warnings.append(("review_rules_warning", {"path": entry_path, "reason": str(exc)}))
            continue
        private_texts.append(body)
        source = f"global:{name}"
        if rule_id in rules_by_id:
            existing = rules_by_id[rule_id]
            _apply_fields(existing, fields)
            existing.body = body
            existing.trusted = True
            existing.source = source
        else:
            rule = _new_rule(rule_id, fields, body, trusted=True, source=source)
            rules.append(rule)
            rules_by_id[rule_id] = rule

    if toml_bytes is not None:
        toml_path = str(Path(rules_dir).expanduser() / "review.toml")
        try:
            toml_text = toml_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            warnings.append(("review_rules_warning", {"path": toml_path, "reason": str(exc)}))
        else:
            _apply_toml_overrides(
                toml_text, rules_by_id, warnings,
                source=toml_path, trusted_layer=True,
            )

    repo_toml_text, repo_md_texts = _load_repo_arondir_blobs(target, base, warnings)
    for name, text in repo_md_texts:
        try:
            rule_id, fields, body = _parse_rule_markdown(
                text, allow_locked=False, warnings=warnings, source=name,
            )
        except ValueError as exc:
            warnings.append(("review_rules_warning", {"path": name, "reason": str(exc)}))
            continue
        existing = rules_by_id.get(rule_id)
        if existing is not None and existing.trusted:
            if existing.locked:
                warnings.append(("review_rule_locked_override_ignored", {"rule_id": rule_id}))
                continue
            existing.repo_addendum = f"{existing.repo_addendum}\n\n{body}" if existing.repo_addendum else body
        elif existing is not None:
            _apply_fields(existing, fields)
            existing.body = body
            existing.source = name
        else:
            rule = _new_rule(rule_id, fields, body, trusted=False, source=name)
            rules.append(rule)
            rules_by_id[rule_id] = rule

    repo_instructions = ""
    if repo_toml_text is not None:
        repo_instructions = _apply_toml_overrides(
            repo_toml_text, rules_by_id, warnings,
            source=_ARONDIR_TOML, trusted_layer=False,
        )

    paths = _changed_paths(target, base, head)
    active_rules = [
        rule for rule in rules
        if rule.enabled
        and (not rule.requires_issues or has_closing_issues)
        and _rule_matches_paths(rule, paths)
    ]

    if available_models is not None:
        known = set(available_models)
        for rule in active_rules:
            if rule.model is not None and rule.model not in known:
                warnings.append((
                    "review_rules_warning",
                    {
                        "path": rule.source,
                        "rule_id": rule.id,
                        "reason": f"unknown model label '{rule.model}'",
                    },
                ))
                rule.model = None

    legacy_guidance: list[dict] = []
    for doc_name, doc_text, is_style_doc in _base_documents(
        target, base, paths, extra_texts=(repo_instructions,) if repo_instructions else ()
    ):
        for entry in _applicable_rules(doc_name, doc_text, paths):
            if is_style_doc:
                entry = {**entry, "kind": "style_doc"}
            legacy_guidance.append(entry)
    legacy_guidance.sort(key=lambda item: (
        _is_coderabbit_source(item.get("source", "")),
        item.get("kind") == "style_doc",
    ))

    return ResolvedRules(
        rules=active_rules,
        repo_instructions=repo_instructions,
        legacy_guidance=legacy_guidance,
        private_texts=private_texts,
        warnings=warnings,
    )


def plan_review_passes(
    rules: list[ReviewRule], *, max_passes: int = 4, default_model: str | None = None,
) -> tuple[list[tuple[str, list[ReviewRule]]], bool]:
    """Group enabled rules into ordered (pass_name, effective_model) passes, capping overflow into 'default'."""
    groups: dict[tuple[str, str | None], list[ReviewRule]] = {}
    for rule in rules:
        if not rule.enabled:
            continue
        effective_model = rule.model if (rule.model is not None and rule.model != default_model) else default_model
        groups.setdefault((rule.pass_name, effective_model), []).append(rule)
    if not groups:
        return [], False

    def _sort_key(item: tuple[str, str | None]) -> tuple[int, str, int, str]:
        pname, model = item
        return (
            0 if pname == "default" else 1,
            pname,
            0 if model == default_model else 1,
            model or "",
        )

    ordered_keys = sorted(groups, key=_sort_key)
    limit = max(1, max_passes)
    if len(ordered_keys) <= limit:
        return [(pname, groups[(pname, model)]) for pname, model in ordered_keys], False

    default_key = ("default", default_model)
    kept_other = [key for key in ordered_keys if key != default_key][: limit - 1]
    kept_set = set(kept_other) | {default_key}
    default_rules = list(groups.get(default_key, []))
    for key in ordered_keys:
        if key not in kept_set:
            default_rules.extend(replace(rule, model=None) for rule in groups[key])
    result = [("default", default_rules)] + [(pname, groups[(pname, model)]) for pname, model in kept_other]
    return result, True


def _encode_bounded_list(entries: list[dict], budget: int) -> tuple[str, bool]:
    if budget < 2:
        return "[]", bool(entries)
    encoded_items: list[str] = []
    remaining = budget - 2
    truncated = False
    for entry in entries:
        encoded = json.dumps(entry, ensure_ascii=False)
        cost = len(encoded.encode("utf-8")) + (1 if encoded_items else 0)
        if cost <= remaining:
            encoded_items.append(encoded)
            remaining -= cost
        else:
            truncated = True
    return "[" + ",".join(encoded_items) + "]", truncated


def render_pass_rules(
    pass_rules: list[ReviewRule],
    *,
    repo_instructions: str = "",
    legacy_guidance: list[dict] = (),
    trusted_budget: int = 32 * 1024,
    untrusted_budget: int = 24 * 1024,
) -> tuple[str, str, bool]:
    """Serialize trusted and untrusted rule payloads for a single pass within UTF-8 byte budgets."""
    trusted_entries: list[dict] = []
    arondir_entries: list[dict] = []

    if repo_instructions:
        arondir_entries.append({
            "source": _ARONDIR_TOML,
            "kind": "instructions",
            "guidance": repo_instructions,
        })

    for rule in pass_rules:
        if rule.trusted:
            trusted_entries.append({
                "id": rule.id,
                "title": rule.title,
                "severity": rule.severity,
                "scope": rule.scope,
                "body": rule.body,
            })
            if rule.repo_addendum:
                arondir_entries.append({
                    "id": rule.id,
                    "title": rule.title,
                    "severity": rule.severity,
                    "scope": rule.scope,
                    "kind": "addendum",
                    "addendum": rule.repo_addendum,
                })
        else:
            arondir_entries.append({
                "id": rule.id,
                "title": rule.title,
                "severity": rule.severity,
                "scope": rule.scope,
                "body": rule.body,
            })

    primary_legacy = [
        item for item in legacy_guidance
        if not _is_coderabbit_source(item.get("source", "")) and item.get("kind") != "style_doc"
    ]
    style_docs = [
        item for item in legacy_guidance
        if not _is_coderabbit_source(item.get("source", "")) and item.get("kind") == "style_doc"
    ]
    coderabbit_legacy = [item for item in legacy_guidance if _is_coderabbit_source(item.get("source", ""))]
    untrusted_entries = arondir_entries + primary_legacy + style_docs + coderabbit_legacy

    trusted_json, trusted_truncated = _encode_bounded_list(trusted_entries, trusted_budget)
    untrusted_json, untrusted_truncated = _encode_bounded_list(untrusted_entries, untrusted_budget)
    return trusted_json, untrusted_json, trusted_truncated or untrusted_truncated


def _instructions(name, text):
    if name in _YAML:
        reviews = _load_yaml(text).get("reviews")
        entries = reviews.get("path_instructions") if isinstance(reviews, dict) else None
        if isinstance(entries, list):
            for entry in entries[:128]:
                if isinstance(entry, dict):
                    yield [entry.get("path")], [], entry.get("instructions")
    elif name.startswith(_DOCS):
        text = text.replace("\r\n", "\n")
        header, sep, body = text.removeprefix("---\n").partition("\n---\n")
        if sep and text.startswith("---\n"):
            meta = _load_yaml(header)
            doc_id = meta.get("id")
            if (isinstance(doc_id, str) and _ID_RE.fullmatch(doc_id)
                    and meta.get("enabled", True) is True):
                yield meta.get("paths", ["**"]), meta.get("exclude", []), body


def _applicable_rules(name, text, paths):
    if name not in _YAML and not name.startswith(_DOCS):
        yield {"source": name, "guidance": text}
        return
    for includes, excludes, body in _instructions(name, text):
        if not isinstance(body, str) or not body.strip():
            continue
        include, exclude = _globs(includes), _globs(excludes)
        if not include or exclude is None:
            continue
        for path in paths:
            if any(_matches(path, p) for p in include) and not any(_matches(path, p) for p in exclude):
                yield {"source": name, "paths": include, "exclude": exclude, "guidance": body.strip()}
                break


def _extract_referenced_md_paths(texts, existing):
    refs = []
    seen = set(existing)
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        for match in _MD_REF_RE.finditer(text):
            rel = match.group(1)
            if (
                not rel
                or len(rel) > 256
                or rel.startswith("/")
                or ".." in rel.split("/")
                or any(part.lower() == ".git" for part in rel.split("/"))
                or Path(rel).name.lower() == "readme.md"
                or rel in seen
            ):
                continue
            seen.add(rel)
            refs.append(rel)
            if len(refs) >= _MAX_REFERENCED_DOCS:
                return refs
    return refs


def _base_documents(target, base, paths, *, extra_texts=()):
    candidates = {"AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md", *_STYLE_DOC_NAMES, *_YAML}
    for path in paths:
        for i in range(1, len(path)):
            if len(candidates) >= 128:
                break
            candidates.add("/".join(path[:i]) + "/AGENTS.md")

    tree = target.text("--literal-pathspecs", "ls-tree", "-rlz", base, "--", *sorted(candidates), _DOCS)
    blobs = {}
    for entry in tree.split("\0"):
        info, _, name = entry.partition("\t")
        if not name or not info:
            continue
        document = (name.startswith(_DOCS) and name.endswith(".md") and Path(name).name.lower() != "readme.md")
        if name not in candidates and not (document and len(blobs) < 64):
            continue
        mode, kind, oid, size = info.split()
        if mode not in {"100644", "100755"} or kind != "blob" or not SHA.fullmatch(oid):
            continue
        blobs[name] = (oid, int(size))

    loaded = []
    ref_sources = list(extra_texts)
    remaining = 128 * 1024
    for name in sorted(blobs, key=lambda n: (n.startswith(_DOCS), n in _STYLE_DOC_NAMES, n.count("/"), n))[:64]:
        oid, size = blobs[name]
        cap = _MAX_STYLE_DOC_BYTES if name in _STYLE_DOC_NAMES else 64 * 1024
        if not 0 < size <= min(remaining, cap):
            continue
        remaining -= size
        text = target.text("cat-file", "blob", oid)
        if text and "\0" not in text:
            if name in _YAML:
                for _, _, body in _instructions(name, text):
                    if isinstance(body, str):
                        ref_sources.append(body)
            loaded.append((name, text, name in _STYLE_DOC_NAMES))

    ref_paths = _extract_referenced_md_paths(ref_sources, set(blobs))
    if ref_paths and remaining > 0:
        ref_tree = target.text("--literal-pathspecs", "ls-tree", "-lz", base, "--", *ref_paths)
        ref_blobs = {}
        ref_set = set(ref_paths)
        for entry in ref_tree.split("\0"):
            info, _, name = entry.partition("\t")
            if not name or not info or name not in ref_set:
                continue
            mode, kind, oid, size = info.split()
            if mode not in {"100644", "100755"} or kind != "blob" or not SHA.fullmatch(oid):
                continue
            ref_blobs[name] = (oid, int(size))
        for name in ref_paths:
            if name not in ref_blobs:
                continue
            oid, size = ref_blobs[name]
            if not 0 < size <= min(remaining, _MAX_STYLE_DOC_BYTES):
                continue
            remaining -= size
            text = target.text("cat-file", "blob", oid)
            if text and "\0" not in text:
                loaded.append((name, text, True))

    return loaded


def project_rules(target, base, head):
    """Return bounded JSON guidance. Read regular blobs by ID, never through the PR checkout."""
    paths = _changed_paths(target, base, head)
    rules = []
    remaining = _MAX_PROMPT - 2
    for name, text, _ in _base_documents(target, base, paths):
        for rule in _applicable_rules(name, text, paths):
            encoded = json.dumps(rule)
            if len(encoded) + 1 <= remaining:
                rules.append(encoded)
                remaining -= len(encoded) + 1
    return "[" + ",".join(rules) + "]"
