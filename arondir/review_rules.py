"""Read advisory review criteria from Git objects at the PR's verified base."""

import json
import os
import re
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

from .github import SHA
from .targetgit import TargetGit, TargetGitError

_YAML = (".coderabbit.yaml", ".coderabbit.yml")
_DOCS = ".coderabbit/instructions/"
_MAX_PROMPT = 24 * 1024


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
            if (isinstance(doc_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,49}", doc_id)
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


def _base_documents(target, base, paths):
    candidates = {"AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md", *_YAML}
    for path in paths:
        for i in range(1, len(path)):
            if len(candidates) >= 128:
                break
            candidates.add("/".join(path[:i]) + "/AGENTS.md")

    tree = target.text("--literal-pathspecs", "ls-tree", "-rlz", base, "--", *sorted(candidates), _DOCS)
    blobs = {}
    for entry in tree.split("\0"):
        info, _, name = entry.partition("\t")
        document = (name.startswith(_DOCS) and name.endswith(".md") and Path(name).name.lower() != "readme.md")
        if name not in candidates and not (document and len(blobs) < 64):
            continue
        mode, kind, oid, size = info.split()
        if mode not in {"100644", "100755"} or kind != "blob" or not SHA.fullmatch(oid):
            continue
        blobs[name] = (oid, int(size))

    remaining = 128 * 1024
    for name in sorted(blobs, key=lambda n: (n.startswith(_DOCS), n.count("/"), n))[:64]:
        oid, size = blobs[name]
        if not 0 < size <= min(remaining, 64 * 1024):
            continue
        remaining -= size
        text = target.text("cat-file", "blob", oid)
        if text and "\0" not in text:
            yield name, text


def project_rules(target, base, head):
    """Return bounded JSON guidance. Read regular blobs by ID, never through the PR checkout."""
    # NUL-delimited status/name pairs preserve whitespace even though text() strips its output.
    changes = target.text("diff", "--name-status", "--no-renames", "-z", f"{base}...{head}", "--")
    paths = [name.split("/") for name in changes.split("\0")[1:2048:2] if name and len(name) <= 1024]
    rules = []
    remaining = _MAX_PROMPT - 2
    for name, text in _base_documents(target, base, paths):
        for rule in _applicable_rules(name, text, paths):
            encoded = json.dumps(rule)
            if len(encoded) + 1 <= remaining:
                rules.append(encoded)
                remaining -= len(encoded) + 1
    return "[" + ",".join(rules) + "]"
