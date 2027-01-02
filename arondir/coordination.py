"""Git-backed assignments and private local recovery records."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from time import time
from urllib.parse import urlsplit

import yaml

from .autoresearch_store import (
    JOB_ID_RE,
    _atomic_write_json,
    _check_not_symlink,
    _read_json_file,
    _require_positive_int,
    _valid_branch,
    consume_inbox_job,
    is_cancelled,
    list_inbox_jobs,
)
from .config import MERGE_METHODS
from .job_queue import GitQueue, QueueOrder, queue_lock
from .repo_backoff import (
    PERMANENT_KINDS,
    RepoBackoff,
    classify_repository_error,
    clear_repo_alert,
    context_digest,
    prune_scanner_backoff,
    unavailable_reason,
)
from arondir.github_auth import GitHubError, app_for, github_env
from arondir.inbox import InboxWorker, _repo_allowed
from arondir.mcp_store import McpStoreMixin

READY = "ready_for_implementation"
ACTIVE = "in_progress"
REVIEW = "pr_review"
AUTORESEARCH = "autoresearch"
PR_MAINTENANCE = "pr_maintenance"
WORK_TYPES = {"implementation", REVIEW, PR_MAINTENANCE, AUTORESEARCH}
UNSUPPORTED = "unsupported work type"
TECHNICAL_BLOCKER = "Technical failure. See the private run log."
RETRY_DELAY = 900
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", re.ASCII)
SOURCE = re.compile(
    r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/(issues|pull)/([1-9][0-9]*)/?",
    re.IGNORECASE | re.ASCII,
)
_SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
SPEC_PATH = re.compile(r"[^./][^/]*/requirements/[^/]+\.md")
CONTROL = (
    "status", "claimed_by", "claimed_at", "implementation_status", "implementation_pr",
    "review_url", "review_head", "review_head_sha", "reviewed_head_sha", "reviewed_sha", "review_outcome",
    "review_history", "review_round", "reviewed_at", "merged_at", "last_checked_at", "blocker",
    "delivery_mode", "delivery_stage", "stage_round", "merged_prs",
    "beta_comment_id", "last_seen_comment_id", "auto_merge",
)
TERMINAL = {"completed", "merged", "reviewed", "cancelled", "canceled", "withdrawn"}
_INBOX_META_FIELDS = (
    "created_at",
    "base_branch",
    "public_title",
    "max_iterations",
    "max_minutes",
    "open_pr",
    "measure_cmd",
    "checks_cmd",
    "metric_name",
    "metric_unit",
    "metric_direction",
)


def _initial_stage(work_type):
    if work_type == REVIEW:
        return "reviewing"
    if work_type == AUTORESEARCH:
        return "researching"
    return "planning"


def _validate_text(value, field, *, max_bytes, allow_newlines=False):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid {field}")
    if "\x00" in value:
        raise ValueError(f"{field} must not contain NUL bytes")
    if not allow_newlines and any(ord(c) < 32 for c in value):
        raise ValueError(f"{field} must not contain control characters")
    if len(value.encode("utf-8")) > max_bytes:
        raise ValueError(f"{field} exceeds {max_bytes} bytes")
    return value.strip()


def _now():
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha(value: str):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _repo(value):
    if not isinstance(value, str) or not REPO.fullmatch(value) or value.split("/")[1] in {".", ".."}:
        raise ValueError("expected a GitHub owner/repository")
    return value


def _source(value, expected):
    match = SOURCE.fullmatch(value) if isinstance(value, str) else None
    if not match or match[2].lower() != expected:
        raise ValueError(f"expected a canonical GitHub {expected} URL")
    return f"https://github.com/{_repo(match[1]).lower()}/{expected}/{match[3]}"


def _sanitize_issue_title(raw):
    text = raw if isinstance(raw, str) else ""
    cleaned = "".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in text)
    return " ".join(cleaned.split())[:256] or "Untitled issue"


def _validate_merged_prs(value, repo):
    if not isinstance(value, list):
        raise ValueError("invalid merged_prs")
    prefix = f"https://github.com/{repo}/pull/"
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("invalid merged_prs")
        rnd = item.get("round")
        if type(rnd) is not int or rnd < 1:
            raise ValueError("invalid merged_prs")
        url = _source(item.get("url"), "pull")
        if not url.startswith(prefix):
            raise ValueError("merged_prs URL is outside the target repository")
        number = item.get("number")
        if type(number) is not int or number < 1 or str(number) != url.rsplit("/", 1)[-1]:
            raise ValueError("invalid merged_prs")
        head_sha = item.get("head_sha")
        if not isinstance(head_sha, str) or not _SHA.fullmatch(head_sha):
            raise ValueError("invalid merged_prs")
        merge_commit_sha = item.get("merge_commit_sha")
        if merge_commit_sha is not None and (
            not isinstance(merge_commit_sha, str) or not _SHA.fullmatch(merge_commit_sha)
        ):
            raise ValueError("invalid merged_prs")
        merged_at = item.get("merged_at")
        if not isinstance(merged_at, (str, datetime)) or (isinstance(merged_at, str) and not merged_at.strip()):
            raise ValueError("invalid merged_prs")
        title = item.get("title")
        if not isinstance(title, str) or "\x00" in title:
            raise ValueError("invalid merged_prs")
        merge_method = item.get("merge_method")
        if merge_method is not None and (not isinstance(merge_method, str) or merge_method not in MERGE_METHODS):
            raise ValueError("invalid merged_prs")


class _UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ValueError("duplicate frontmatter key")
        return result


@dataclass
class _Spec:
    raw: dict
    body: str
    header: str
    opening: str
    closing: str

    @classmethod
    def read(cls, contents, *, allow_aliases=True):
        lines = contents.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            raise ValueError("missing YAML frontmatter")
        for end, line in enumerate(lines[1:], start=1):
            if line.rstrip("\r\n") == "---":
                break
        else:
            raise ValueError("missing YAML frontmatter closing marker")
        header = "".join(lines[1:end])
        if not allow_aliases and any(isinstance(t, yaml.tokens.AliasToken) for t in yaml.scan(header)):
            raise ValueError("YAML aliases are not supported")
        raw = yaml.load(header, Loader=_UniqueLoader)
        if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
            raise ValueError("frontmatter must be a mapping with string keys")
        return cls(raw, "".join(lines[end + 1:]), header, lines[0], lines[end])

    def changed(self, changes):
        """Edit only changed YAML entries, preserving other YAML and Markdown verbatim."""
        newline = "\r\n" if self.opening.endswith("\r\n") else "\n"
        tree = yaml.compose(self.header, Loader=yaml.SafeLoader)
        starts = [key.start_mark.line for key, _ in tree.value]
        lines = self.header.splitlines(keepends=True)
        if tree.flow_style or len(starts) != len(set(starts)) or any(
            key.start_mark.column != 0 for key, _ in tree.value
        ):
            updated = {**self.raw, **changes}
            updated = {key: value for key, value in updated.items() if key not in changes or value is not None}
            header = yaml.safe_dump(updated, sort_keys=False).replace("\n", newline)
            return self.opening + header + self.closing + self.body

        edits = []
        for key_node, value_node in tree.value:
            key = key_node.value
            if key not in changes:
                continue
            value_end = value_node.end_mark.line + bool(value_node.end_mark.column)
            edits.append((key_node.start_mark.line, max(key_node.start_mark.line + 1, value_end), key))
        for start, end, key in reversed(edits):
            lines[start:end] = [_dump_field(key, changes[key], newline)]
        for key, value in changes.items():
            if key not in self.raw:
                lines.append(_dump_field(key, value, newline))
        return self.opening + "".join(lines) + self.closing + self.body


def _dump_field(key, value, newline):
    if value is None:
        return ""
    return yaml.safe_dump({key: value}, sort_keys=False).replace("\n", newline)


def _reason(error):
    if isinstance(error, yaml.YAMLError):
        mark = getattr(error, "problem_mark", None)
        return f"invalid YAML frontmatter at line {mark.line + 2}" if mark else "invalid YAML frontmatter"
    return str(error)


@contextmanager
def specs_git(config, *, timeout=None):
    """Isolate each assignment or configuration operation in a fresh bare repository."""
    with tempfile.TemporaryDirectory(prefix="coordination-", dir=config["data_dir"]) as directory:
        url = config["specs_url"]
        yield _Git(directory, url, config.get("specs_branch", "main"),
                   timeout or config.get("github_timeout", 90),
                   app=app_for(config, "specs") if url.startswith("https://") else None)


def _github_repo_from_url(url):
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    parsed = urlsplit(url)
    if parsed.netloc.lower() != "github.com":
        return None
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        return None
    owner, name = parts
    if name.endswith(".git"):
        name = name[:-4]
    if not owner or not name:
        return None
    return f"{owner}/{name}"


class _Git:
    def __init__(self, directory, url, branch, timeout, *, app=None):
        self.directory = directory
        self.url = url
        self.repo = _github_repo_from_url(url)
        self.ref = f"refs/heads/{branch}"
        self.timeout = timeout
        self.app = app
        self.head = None
        self.run("check-ref-format", self.ref)
        self.run("init", "--bare", "--template=")
        self.fetch()

    def run(self, *args, data=None, required=True):
        # Use a bare repository with no checkout, template, hooks or repo-controlled config.
        command = ["git", "-C", str(self.directory), "-c", "core.hooksPath=/dev/null",
                   "-c", "protocol.ext.allow=never", "-c", "protocol.https.allow=always",
                   "-c", "protocol.file.allow=always", "-c", "protocol.http.allow=never"]
        remote = self.url.startswith("https://") and args[0] in {"fetch", "push"}
        env = github_env(self.app, remote=remote, repo=self.repo)
        name, email = "Arondir", "arondir@example.invalid"
        if self.app:
            env = {key: value for key, value in env.items() if not key.startswith("GIT_")}
            env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
            command.extend(["-c", "http.followRedirects=false", "-c", "credential.helper=",
                            "-c", "credential.https://github.com.helper=!gh auth git-credential"])
            if args[0] == "commit-tree":
                name, email = self.app.login(), self.app.commit_email
        try:
            completed = subprocess.run(
                [*command, *args], input=data, capture_output=True, timeout=self.timeout, check=False,
                env={**env, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true",
                     "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                     "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email},
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"coordination git {args[0]} failed") from error
        if remote and self.app and completed.returncode and b"authentication failed" in completed.stderr.lower():
            self.app.invalidate(env["GH_TOKEN"])
        if required and completed.returncode:
            raise self.error(args[0], completed)
        return completed

    @staticmethod
    def error(operation, result):
        # Git diagnostics may include credentials and repository paths.
        stderr = result.stderr.lower()
        reason = next((label for token, label in (
            (b"couldn't find remote ref", "configured branch was not found"),
            (b"could not resolve host", "remote host could not be resolved"),
            (b"authentication failed", "remote authentication failed"),
            (b"could not read username", "remote credentials are unavailable"),
            (b"not appear to be a git repository", "remote repository is unavailable"),
            (b"protected branch", "branch protection rejected the update"),
            (b"hook declined", "remote rejected the update"),
        ) if token in stderr), "check the configured remote and branch")
        return RuntimeError(f"coordination git {operation} failed (exit {result.returncode}): {reason}")

    def fetch(self):
        self.run("fetch", "--no-tags", "--depth=1", "--", self.url, self.ref)
        self.head = self.run("rev-parse", "FETCH_HEAD").stdout.decode().strip()
        self.fetched_head = self.head

    def specs(self):
        tree = self.run("ls-tree", "-rz", "--full-tree", self.head).stdout
        for entry in tree.split(b"\0"):
            if not entry:
                continue
            record, _, filename = entry.partition(b"\t")
            path = os.fsdecode(filename)
            if record.startswith(b"100644 blob ") and SPEC_PATH.fullmatch(path):
                yield path

    def read(self, path):
        result = self.run("show", f"{self.head}:{path}", required=False)
        if result.returncode:
            raise ValueError("spec disappeared")
        return _Spec.read(result.stdout.decode("utf-8"))

    def read_text(self, path, limit):
        entry = self.run("ls-tree", "-z", self.head, "--", path).stdout
        if not entry:
            return None
        record, _, name = entry.removesuffix(b"\0").partition(b"\t")
        if not record.startswith(b"100644 blob ") or os.fsdecode(name) != path:
            raise ValueError("Expected a regular file in the specifications repository")
        oid = record.split()[2].decode("ascii")
        if int(self.run("cat-file", "-s", oid).stdout) > limit:
            raise ValueError("File in the specifications repository exceeds the size limit")
        return self.run("cat-file", "blob", oid).stdout.decode("utf-8")

    def write(self, path, content, *, message="Update assignment state", create=False):
        blob = self.run("hash-object", "-w", "--stdin", data=content.encode("utf-8")).stdout.decode().strip()
        self.run("read-tree", self.head)
        self.run("update-index", *(["--add"] if create else []), "--cacheinfo", "100644", blob, path)
        tree = self.run("write-tree").stdout.decode().strip()
        commit = self.run("commit-tree", tree, "-p", self.head, "-m", message)
        commit = commit.stdout.decode().strip()
        push = self.run("push", "--", self.url, f"{commit}:{self.ref}", required=False)
        if push.returncode == 0:
            self.head = commit
            return True
        previous = self.head
        self.fetch()
        if self.head == previous:
            raise self.error("push", push)
        return False


class Job:
    """One authoritative assignment and its private recovery ledger."""

    def __init__(self, store, key, meta, body, path=None, record=None, source=None):
        self.store = store
        self.key = key
        self.meta = meta
        self.body = body
        self.path = path
        self.record = record if record is not None else store._record(key)
        self.local = self.record.setdefault("local", {})
        if source is not None:
            self.source = source
        elif path is not None:
            self.source = "queue"
        elif self.record.get("inbox"):
            self.source = "inbox"
        else:
            self.source = "manual"

    @property
    def is_mcp(self) -> bool:
        return self.record.get("source") == "mcp"

    @property
    def mcp_id(self) -> str | None:
        mcp = self.record.get("mcp")
        return mcp.get("job_id") if isinstance(mcp, dict) else None

    @property
    def is_manual(self):
        return self.path is None and not self.is_mcp

    def save_local(self, *, exclusive=False):
        saved = self.store._save(self.key, self.record, exclusive=exclusive)
        if saved and self.is_mcp:
            self.store.project_job(self)
        return saved

    def update(self, **fields):
        self.store._update(self, fields)

    def assert_current(self):
        """Check that ownership and state still permit an external action."""
        self.store._assert_current(self)

    @property
    def technical_failure(self):
        failure = self.local.get("technical_failure")
        if failure and self.meta.get("blocker") == failure.get("blocker", TECHNICAL_BLOCKER):
            return failure
        return None

    def record_failure(self, *, blocker=TECHNICAL_BLOCKER):
        if (
            not self.store._owned(self) or self.store._is_terminal(self) or self.local.get("pending")
            or self.meta.get("status") == "needs_clarification"
            or self.meta.get("implementation_status") == "blocked" and not self.technical_failure
        ):
            return
        self.assert_current()
        if (
            self.meta.get("work_type") == AUTORESEARCH
            and self.local.get("pi_started")
            and not self.meta.get("implementation_pr")
            and not self.local.get("head")
        ):
            if self.local.pop("technical_failure", None) is not None:
                self.save_local()
            self.update(status="failed", implementation_status="failed", blocker=blocker)
            return
        stage = self.technical_failure["stage"] if self.technical_failure else self.meta.get("implementation_status")
        self.local["technical_failure"] = {"stage": stage, "retry_at": time() + RETRY_DELAY, "blocker": blocker}
        self.save_local()
        self.update(implementation_status="blocked", blocker=blocker)

    def finish_work(self):
        if not self.local.get("technical_failure"):
            return
        failure = self.technical_failure
        if failure and not self.store._is_terminal(self):
            self.update(implementation_status=failure["stage"], blocker=None)
        self.local.pop("technical_failure")
        self.save_local()


class _QueueChanged(Exception):
    """A dashboard edit invalidated a pending research claim during eligibility checks."""


class Store(McpStoreMixin):
    def __init__(self, config: dict, emit: Callable):
        self.config = config
        self.owner = config["owner"]
        self.owners = {self.owner}
        self.url = config.get("specs_url", "")
        if self.url and not (self.url.startswith("https://") or Path(self.url).is_absolute()):
            raise ValueError("specs_url must be an HTTPS URL or an absolute Git repository path")
        data_dir = Path(config["data_dir"])
        _check_not_symlink(data_dir)
        self.records = data_dir / "assignments"
        self.records.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_not_symlink(self.records)
        self.records.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.records, 0o700)
        self.attachments_dir = data_dir / "attachments"
        self.inbox = InboxWorker(data_dir)
        self.inbox_dir = self.inbox.inbox_dir
        self.registered_work_types: set[str] = set(WORK_TYPES)
        self.allowed = {pattern.lower() for pattern in config["allowed_repos"]}
        self.emit = emit
        self.known_issue_urls = set()
        self.managed_prs = set()
        # A single supervisor selects work. Its jobs share the two on-disk indexes.
        self.in_flight = set()
        self.queue = QueueOrder()
        self._index_lock = RLock()
        # Keep Git retries for external writers. All local claims and updates
        # advance the same specs branch, even for unrelated target repositories.
        self._specs_lock = RLock()

    def _git(self):
        return specs_git(self.config)

    def _record(self, key):
        _check_not_symlink(self.records)
        record = _read_json_file(self.records / f"{key}.json", missing_ok=True)
        if record is None:
            return {}
        if not isinstance(record.get("local", {}), dict):
            raise ValueError("invalid recovery record")
        return record

    def _save(self, key, record, *, exclusive=False):
        with self._index_lock:
            try:
                _atomic_write_json(self.records, f"{key}.json", record, exclusive=exclusive)
            except FileExistsError:
                if exclusive:
                    return False
                raise
            self._note_record_saved(key, record)
        return True

    def _validate_autoresearch_meta(self, meta, work_type):
        """Validate optional autoresearch fields and apply operator config defaults/ceilings."""
        base_branch = meta.get("base_branch")
        if base_branch is not None and (
            not isinstance(base_branch, str) or not _valid_branch(base_branch) or base_branch == "@"
        ):
            raise ValueError("invalid base_branch")
        for field, max_bytes, allow_newlines in (
            ("public_title", 256, False),
            ("measure_cmd", 4096, True),
            ("checks_cmd", 4096, True),
            ("metric_name", 128, False),
            ("metric_unit", 64, False),
        ):
            value = meta.get(field)
            if value is not None:
                meta[field] = _validate_text(value, field, max_bytes=max_bytes, allow_newlines=allow_newlines)
        direction = meta.get("metric_direction")
        if direction is not None and direction not in {"lower", "higher"}:
            raise ValueError("metric_direction must be 'lower' or 'higher'")
        job_id = meta.get("job_id")
        if job_id is not None and (not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id)):
            raise ValueError("invalid job_id")
        for field in ("max_iterations", "max_minutes"):
            value = meta.get(field)
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"{field} must be a positive integer")
        open_pr = meta.get("open_pr")
        if open_pr is not None and type(open_pr) is not bool:
            raise ValueError("open_pr must be a boolean")
        if work_type != AUTORESEARCH:
            return
        ar = self.config.get("autoresearch") or {}
        iter_limit = _require_positive_int(ar.get("max_iterations_limit", 100), "max_iterations_limit")
        iter_default = min(
            _require_positive_int(ar.get("default_max_iterations", 25), "default_max_iterations"),
            iter_limit,
        )
        min_limit = _require_positive_int(ar.get("max_minutes_limit", 480), "max_minutes_limit")
        min_default = min(
            _require_positive_int(ar.get("default_max_minutes", 60), "default_max_minutes"),
            min_limit,
        )
        open_pr_default = bool(ar.get("default_open_pr", True))
        meta["max_iterations"] = (
            iter_default if meta.get("max_iterations") is None else min(meta["max_iterations"], iter_limit)
        )
        meta["max_minutes"] = (
            min_default if meta.get("max_minutes") is None else min(meta["max_minutes"], min_limit)
        )
        if meta.get("open_pr") is None:
            meta["open_pr"] = open_pr_default

    def _meta(self, raw):
        meta = dict(raw)
        work_type = raw.get("work_type", "implementation")
        if not isinstance(work_type, str) or not work_type:
            raise ValueError("invalid work_type")
        if work_type == "review":
            work_type = REVIEW
        issue_url = raw.get("source_issue_url")
        pr_url = raw.get("source_pr_url")
        source_repo = _repo(raw["source_repo"]).lower() if raw.get("source_repo") is not None else None
        for field, kind, url in (("source_issue", "issues", issue_url), ("source_pr", "pull", pr_url)):
            number = raw.get(field)
            if number is None:
                continue
            if isinstance(number, bool) or not re.fullmatch(r"[1-9][0-9]*", str(number)):
                raise ValueError(f"invalid {field}")
            if not source_repo and not url:
                raise ValueError(f"{field} requires source_repo or a source URL")
            if url:
                if _source(url, kind).rsplit("/", 1)[-1] != str(number):
                    raise ValueError(f"{field} disagrees with source URL")
            elif kind == "issues":
                issue_url = f"https://github.com/{source_repo}/{kind}/{number}"
            else:
                pr_url = f"https://github.com/{source_repo}/{kind}/{number}"
        if issue_url is not None:
            meta["source_issue_url"] = _source(issue_url, "issues")
            source = SOURCE.fullmatch(meta["source_issue_url"])[1]
            self._check_allowed(source, "source")
        if pr_url is not None:
            meta["source_pr_url"] = _source(pr_url, "pull")
        if source_repo is not None and any(
            not meta[field].startswith(f"https://github.com/{source_repo}/")
            for field in ("source_issue_url", "source_pr_url") if field in meta
        ):
            raise ValueError("source repository disagrees with source URL")
        repo = raw.get("target_repo") or raw.get("repository") or raw.get("repo")
        if not repo and work_type in {REVIEW, PR_MAINTENANCE} and pr_url:
            repo = meta["source_pr_url"].split("/pull/")[0].split("github.com/")[1]
        repo = _repo(repo).lower()
        self._check_allowed(repo, "target")
        if work_type == REVIEW and (not pr_url or not meta["source_pr_url"].startswith(
            f"https://github.com/{repo}/pull/"
        )):
            raise ValueError("review requires a source PR in its target repository")
        if work_type == PR_MAINTENANCE and (not pr_url or not meta["source_pr_url"].startswith(
            f"https://github.com/{repo}/pull/"
        )):
            raise ValueError("pr_maintenance requires a source PR in its target repository")
        request_url = raw.get("review_request_url")
        if request_url is not None:
            if work_type != REVIEW or not isinstance(request_url, str):
                raise ValueError("review_request_url requires a review assignment")
            pull, _, anchor = request_url.partition("#")
            if _source(pull, "pull") != meta["source_pr_url"] or not re.fullmatch(
                r"issuecomment-[1-9][0-9]*", anchor,
            ):
                raise ValueError("review request must link to a comment on its source PR")
            meta["review_request_url"] = f"{meta['source_pr_url']}#{anchor}"
        for field in CONTROL:
            value = meta.get(field)
            if value is None:
                continue
            if field == "review_history":
                valid = isinstance(value, list) and all(isinstance(item, dict) for item in value)
            elif field == "review_round":
                valid = type(value) is int and value >= 0
            elif field in {"claimed_at", "reviewed_at", "merged_at", "last_checked_at"}:
                valid = isinstance(value, (str, datetime))
            elif field == "delivery_mode":
                valid = isinstance(value, str) and value in {"standard", "staged"}
            elif field == "delivery_stage":
                valid = isinstance(value, str) and value in {"beta", "release"}
            elif field in {"stage_round", "beta_comment_id", "last_seen_comment_id"}:
                valid = type(value) is int and value >= 1
            elif field == "auto_merge":
                valid = type(value) is bool
            elif field == "merged_prs":
                _validate_merged_prs(value, repo)
                valid = True
            else:
                valid = isinstance(value, str)
            if not valid:
                raise ValueError(f"invalid {field}")
        if meta.get("delivery_stage") is not None and meta.get("delivery_mode") != "staged":
            raise ValueError("delivery_stage requires delivery_mode: staged")
        if "publish_review" in meta and not isinstance(meta["publish_review"], bool):
            raise ValueError("publish_review must be a boolean")
        if meta.get("implementation_pr") and not _source(meta["implementation_pr"], "pull").startswith(
            f"https://github.com/{repo}/pull/"
        ):
            raise ValueError("implementation PR is outside the target repository")
        self._validate_autoresearch_meta(meta, work_type)
        meta["target_repo"] = repo
        meta["work_type"] = work_type
        return meta

    def _check_allowed(self, repo, role):
        if repo not in self.allowed and f"{repo.split('/')[0]}/*" not in self.allowed:
            raise ValueError(f"{role} repository {repo} is outside allowed_repos")

    @staticmethod
    def _identity(meta):
        if meta["work_type"] == REVIEW:
            # Keep follow-up rounds tied to one PR unless intake identifies a distinct request.
            request = meta.get("review_request_id") or meta.get("source_review_request_id") or ""
            if not isinstance(request, (str, int)) or isinstance(request, bool):
                raise ValueError("invalid review request identity")
            if meta.get("review_request_url"):
                request = meta["review_request_url"].split("#", 1)[1]
            return f"review:{meta['source_pr_url']}:{request}"
        if meta["work_type"] == PR_MAINTENANCE:
            return f"pr_maintenance:{meta['source_pr_url']}"
        if meta.get("source_issue_url"):
            return f"issue:{meta['source_issue_url']}"
        return None

    def _queued(self, git, identity_index=None):
        jobs = []
        counts = Counter()
        self.known_issue_urls.clear()
        for path in git.specs():
            try:
                spec = git.read(path)
                meta = self._meta(spec.raw)
                linked = self._identity(meta)
                key = _sha(linked or f"queue:{path}")
                job = Job(self, key, meta, spec.body, path)
                # Bind operator decisions to this exact private file, even
                # when a new assignment reuses the same path or issue.
                job.queue_ref = "git:" + _sha("\0".join((
                    self.url, self.config.get("specs_branch", "main"), self.owner, path,
                    spec.opening, spec.header, spec.closing, spec.body,
                )))
                if linked and identity_index is not None:
                    identity_index.setdefault(key, []).append(job)
                if not spec.body.strip():
                    raise ValueError("assignment body is empty")
                if meta.get("source_issue_url"):
                    self.known_issue_urls.add(meta["source_issue_url"])
            except (ValueError, yaml.YAMLError) as error:
                self.emit("invalid_spec", path=path, reason=_reason(error))
                continue
            jobs.append(job)
            if not self._is_terminal(job):
                counts[key] += 1
        for job in jobs:
            if counts[job.key] > 1:
                self.emit("identity_conflict", path=job.path, reason="multiple active queue records")
                continue
            if (
                self._owned(job) and job.meta["work_type"] not in self.registered_work_types
                and job.meta.get("implementation_status") == "blocked"
            ):
                self._report_unsupported(job)
            yield job

    def _report_unsupported(self, job):
        self.emit("assignment_blocked", path=job.path, assignment=job.key, reason=UNSUPPORTED)

    @staticmethod
    def _is_followup(job):
        if getattr(job, "is_mcp", False) and not bool(job.meta.get("publish_review")):
            return False
        return job.meta["work_type"] == REVIEW and str(job.meta.get("review_outcome", "")).lower().replace(
            "-", "_",
        ) in {"changes_requested", "request_changes"}

    @classmethod
    def _is_terminal(cls, job):
        status = job.meta.get("status")
        stage = job.meta.get("implementation_status")
        if cls._is_followup(job) and (status in {"reviewed", "blocked"} or stage in {"reviewed", "blocked"}):
            return False
        if job.meta.get("work_type") == AUTORESEARCH and (status == "failed" or stage == "failed"):
            return True
        return status in TERMINAL or stage in TERMINAL or stage == "review_not_needed"

    @staticmethod
    def _sort(job):
        date = job.meta.get("claimed_at") or job.meta.get("created_at") or ""
        return str(date), job.path or job.key

    def _owned(self, job):
        return job.meta.get("claimed_by") in self.owners

    @classmethod
    def _monitorable(cls, job):
        work_types = job.store.registered_work_types if getattr(job, "store", None) else WORK_TYPES
        stage = (job.technical_failure["stage"] if job.technical_failure
                 else job.meta.get("implementation_status"))
        status = job.meta.get("status")
        return job.meta["work_type"] in work_types and not cls._is_terminal(job) and (
            stage in {"pr_open", "merge_ready", "review_followup"}
            or (stage == "in_beta" and job.meta.get("delivery_mode") == "staged")
            or cls._is_followup(job)
            or bool(job.meta.get("implementation_pr"))
            or job.meta["work_type"] == PR_MAINTENANCE
            or job.meta["work_type"] == REVIEW
            and (status == "needs_clarification" or status == ACTIVE and stage == "blocked")
        )

    def _discover_intake_candidates(self, github, auto_intake, *, backoff=None, now=None):
        candidates: dict[str, tuple[str, int, dict | None]] = {}
        clock = time() if now is None else float(now)
        for scope in auto_intake:
            if backoff is not None and (deferred := backoff.is_deferred(scope, clock)):
                self.emit(
                    "repo_backoff_skipped",
                    scanner="issue_intake",
                    assignment=scope,
                    kind=deferred["kind"],
                    retry_in_seconds=max(0, int(deferred["next_retry_at"] - clock)),
                )
                continue
            try:
                if scope.endswith("/*"):
                    for raw_url in github.assigned_issue_urls(scope, self.owner):
                        match = SOURCE.fullmatch(raw_url.rstrip("/")) if isinstance(raw_url, str) else None
                        if not match or match[2].lower() != "issues":
                            continue
                        repo = _repo(match[1]).lower()
                        if not _repo_allowed(repo, self.allowed):
                            continue
                        number = int(match[3])
                        candidates.setdefault(f"https://github.com/{repo}/issues/{number}", (repo, number, None))
                else:
                    repo = _repo(scope).lower()
                    if not _repo_allowed(repo, self.allowed):
                        continue
                    for item in github.assigned(repo, self.owner):
                        if not isinstance(item, dict) or "pull_request" in item:
                            continue
                        number = item.get("number")
                        if type(number) is not int or number < 1:
                            continue
                        url = f"https://github.com/{repo}/issues/{number}"
                        existing = candidates.get(url)
                        if existing is None or existing[2] is None:
                            candidates[url] = (repo, number, item)
            except GitHubError as error:
                if backoff is not None:
                    kind, target = classify_repository_error(github, scope, error)
                    if kind in PERMANENT_KINDS:
                        entry = backoff.record_unavailable(scope, kind, target, now=clock)
                        backoff.save()
                        reason = unavailable_reason(scope, kind, target)
                        fields = {
                            "scanner": "issue_intake",
                            "assignment": scope,
                            "kind": kind,
                            "reason": reason,
                            "backoff_seconds": entry["backoff_seconds"],
                        }
                        if target:
                            fields["renamed_to"] = target
                        self.emit("repo_unavailable", **fields)
                        continue
                self.emit("intake_deferred", scope=scope, reason=str(error))
                continue
            except ValueError as error:
                self.emit("intake_deferred", scope=scope, reason=str(error))
                continue
            if backoff is not None and backoff.record_success(scope):
                backoff.save()
                clear_repo_alert(self.emit, "issue_intake", scope)
        return candidates

    def sync_issue_intake(self, github, *, now=None) -> list[str]:
        """Create spec files for newly assigned issues in auto_intake_repos."""
        issues_cfg = self.config.get("issues") or {}
        auto_intake = [p.lower() for p in (issues_cfg.get("auto_intake_repos") or [])]
        scan_limit = int(self.config.get("scan_limit", 20))
        root = Path(self.config["data_dir"]) if self.config.get("data_dir") else None
        ctx = context_digest(self.owner, getattr(github, "app", None))
        if not self.url or not auto_intake or scan_limit < 1:
            prune_scanner_backoff(root, "issue_intake", [], self.emit, context_key=ctx)
            return []
        clock = time() if now is None else float(now)
        backoff = RepoBackoff(root, "issue_intake", context_key=ctx)
        try:
            stale_repos = backoff.prune(auto_intake)
            if stale_repos:
                backoff.save()
                for stale in stale_repos:
                    clear_repo_alert(self.emit, "issue_intake", stale)
            candidates = self._discover_intake_candidates(github, auto_intake, backoff=backoff, now=clock)
        finally:
            backoff.save()
        if not candidates:
            return []
        staged_repos = [p.lower() for p in (issues_cfg.get("staged_repos") or [])]
        auto_merge_repos = [p.lower() for p in (issues_cfg.get("auto_merge_repos") or [])]
        owner_low = self.owner.lower()
        created: list[str] = []
        with self._specs_lock, self._git() as git:
            list(self._queued(git))
            existing_paths = set(git.specs())
            unknown = []
            for url, (repo, number, prefetched) in candidates.items():
                owner, name = repo.split("/", 1)
                path = f"{owner}--{name}/requirements/issue-{number}.md"
                if url in self.known_issue_urls or path in existing_paths:
                    continue
                unknown.append((url, repo, number, path, prefetched))
            batch = unknown[:scan_limit]
            # Batch-fetch details per repository for wildcard candidates lacking inline issue dicts.
            batched_by_repo: dict[str, dict[int, dict]] = {}
            missing_repos = sorted({repo for _, repo, _, _, prefetched in batch if prefetched is None})
            for repo in missing_repos:
                try:
                    assigned_items = github.assigned(repo, self.owner)
                except GitHubError as error:
                    self.emit("intake_deferred", scope=repo, reason=str(error))
                    continue
                by_num: dict[int, dict] = {}
                for item in assigned_items:
                    if isinstance(item, dict) and "pull_request" not in item and type(item.get("number")) is int:
                        by_num[item["number"]] = item
                batched_by_repo[repo] = by_num

            for url, repo, number, path, prefetched in batch:
                if url in self.known_issue_urls or path in existing_paths:
                    continue
                issue = prefetched
                if issue is None:
                    repo_items = batched_by_repo.get(repo)
                    if repo_items is not None:
                        issue = repo_items.get(number)
                    if issue is None:
                        try:
                            issue = github.issue(repo, number)
                        except GitHubError as error:
                            self.emit("intake_deferred", scope=repo, issue=url, reason=str(error))
                            continue
                if not isinstance(issue, dict) or str(issue.get("state") or "").lower() != "open":
                    continue
                if "pull_request" in issue:
                    continue
                assignees = {
                    str(entry.get("login") or "").lower()
                    for entry in (issue.get("assignees") or [])
                    if isinstance(entry, dict)
                }
                if owner_low not in assignees:
                    continue
                title = _sanitize_issue_title(issue.get("title"))
                frontmatter = {
                    "work_type": "implementation",
                    "target_repo": repo,
                    "source_issue_url": url,
                    "status": READY,
                }
                if _repo_allowed(repo, staged_repos):
                    frontmatter["delivery_mode"] = "staged"
                    frontmatter["delivery_stage"] = "beta"
                    frontmatter["stage_round"] = 1
                if _repo_allowed(repo, auto_merge_repos):
                    frontmatter["auto_merge"] = True
                self._meta(frontmatter)
                content = f"---\n{yaml.safe_dump(frontmatter, sort_keys=False)}---\nImplement GitHub issue #{number}: {title}.\n"
                for _ in range(4):
                    if git.write(path, content, message=f"Intake {repo}#{number}", create=True):
                        self.known_issue_urls.add(url)
                        existing_paths.add(path)
                        created.append(path)
                        self.emit("intake_created", path=path, repo=repo, issue=url)
                        break
                    list(self._queued(git))
                    existing_paths = set(git.specs())
                    if url in self.known_issue_urls or path in existing_paths:
                        break
                else:
                    self.emit(
                        "intake_deferred",
                        scope=repo,
                        issue=url,
                        reason="coordination branch changed repeatedly during intake",
                    )
                    break
        return created

    def _ready(self, job):
        return job.meta.get("status") == READY and (
            not job.meta.get("claimed_by") or self._owned(job)
        )

    @staticmethod
    def _staged_beta_summary(job) -> dict:
        meta = job.meta
        repo = meta["target_repo"]
        issue_url = meta.get("source_issue_url") or ""
        merged_prs = []
        for item in meta.get("merged_prs") or []:
            if not isinstance(item, dict):
                continue
            merged_prs.append({
                "round": int(item.get("round") or 1),
                "number": int(item["number"]),
                "url": str(item["url"]),
                "title": str(item.get("title") or "")[:256],
                "merged_at": str(item.get("merged_at") or ""),
            })
        title = ""
        if merged_prs and merged_prs[-1]["title"]:
            title = merged_prs[-1]["title"]
        elif issue_url:
            title = f"Issue #{issue_url.rstrip('/').rsplit('/', 1)[-1]}"
        else:
            title = f"Staged issue ({repo})"
        updated_at = meta.get("last_checked_at") or (merged_prs[-1]["merged_at"] if merged_prs else "") or meta.get("claimed_at") or ""
        return {
            "key": job.key,
            "repo": repo,
            "issue_url": issue_url,
            "title": title[:256],
            "stage_round": int(meta.get("stage_round") or 1),
            "updated_at": str(updated_at),
            "merged_prs": merged_prs,
        }

    def _publish_staged_issues(self, jobs) -> None:
        rows = [
            self._staged_beta_summary(job)
            for job in jobs
            if self._owned(job)
            and not self._is_terminal(job)
            and job.meta.get("delivery_mode") == "staged"
            and job.meta.get("implementation_status") == "in_beta"
        ]
        public_dir = self.inbox.public_state_dir
        path = public_dir / "staged-issues.json"
        with self._specs_lock:
            self.inbox_dir.mkdir(parents=True, exist_ok=True)
            with queue_lock(self.inbox_dir):
                if not rows and not path.exists():
                    return
                public_dir.mkdir(parents=True, exist_ok=True)
                _atomic_write_json(public_dir, "staged-issues.json", {"issues": rows})

    def _git_queue(self, jobs):
        self._publish_staged_issues(jobs)
        return GitQueue(self.inbox, [job for job in jobs if self._ready(job)])

    def _apply_git_cancellations(self, git, jobs, queue):
        # A conflicting push refreshes the Git snapshot. Recompute the file
        # identities before applying any remaining decisions.
        for job in queue.jobs:
            if job.queue_ref not in queue.order.cancelling:
                continue
            changes = {"status": "cancelled", "implementation_status": "cancelled", "last_checked_at": _now()}
            if not self._write(git, job.path, git.read(job.path), changes):
                return None
            job.meta.update(changes)
        return self._git_queue(jobs)

    def _runnable(self, job):
        return (
            job.meta["work_type"] in self.registered_work_types and self._owned(job)
            and not self._is_terminal(job) and not self._monitorable(job)
            and job.meta.get("status") in {ACTIVE, "needs_clarification"}
        )

    def _claim(self, git, job):
        stage = _initial_stage(job.meta["work_type"])
        fields = dict(status=ACTIVE, claimed_by=self.owner, claimed_at=_now(), implementation_status=stage)
        if job.meta["work_type"] not in self.registered_work_types:
            fields.update(status="blocked", implementation_status="blocked", blocker=UNSUPPORTED)
        if job.record.get("manual") and fields["status"] == ACTIVE:
            manual = job.record["manual"]["meta"]
            for field in CONTROL:
                if field not in {"claimed_by", "claimed_at", "last_checked_at"} and field in manual:
                    fields[field] = manual[field]
        fields["last_checked_at"] = _now()
        spec = git.read(job.path)
        if not self._write(git, job.path, spec, fields):
            return False
        job.meta.update(fields)
        self.emit("assignment_claimed", path=job.path, assignment=job.key, stage=fields["implementation_status"])
        if job.meta["work_type"] not in self.registered_work_types:
            self._report_unsupported(job)
        return True

    def _manual_can_transfer(self, candidate):
        manual = candidate.record.get("manual")
        if not manual:
            return True
        job = Job(self, candidate.key, manual["meta"], manual["body"], record=candidate.record)
        try:
            return not self._is_terminal(job) and not self._check_manual_file(job, manual)
        except (RuntimeError, ValueError) as error:
            self.emit("assignment_deferred", assignment=candidate.key, reason=str(error))
            return False

    def _prepare_inbox_job(self, payload, *, claiming=False):
        """Build a validated inbox-backed Job without modifying disk state."""
        if not isinstance(payload, dict):
            raise ValueError("inbox payload must be a JSON object")
        job_id = payload.get("job_id")
        if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
            raise ValueError("invalid job_id")
        goal = payload.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("assignment body is empty")
        if "\x00" in goal:
            raise ValueError("goal must not contain NUL bytes")
        work_type = payload.get("work_type")
        if work_type is not None and work_type != AUTORESEARCH:
            raise ValueError("inbox jobs must have work_type autoresearch")
        raw_meta = {
            "target_repo": payload.get("target_repo") or payload.get("repository") or payload.get("repo"),
            "work_type": AUTORESEARCH,
            "job_id": job_id,
        }
        for field in _INBOX_META_FIELDS:
            if field in payload:
                raw_meta[field] = payload[field]
        meta = self._meta(raw_meta)
        if claiming:
            meta.update(
                status=ACTIVE,
                claimed_by=self.owner,
                claimed_at=_now(),
                implementation_status="researching",
                last_checked_at=_now(),
            )
        else:
            meta.setdefault("status", READY)
            meta.setdefault("implementation_status", "researching")
        key = _sha(f"inbox:{job_id}")
        body = goal.strip()
        record = {
            "inbox": {
                "job_id": job_id,
                "created_at": payload.get("created_at"),
                "meta": meta,
                "body": body,
            },
            "local": {},
        }
        return Job(self, key, meta, body, record=record, source="inbox")

    def _claim_inbox_entry(self, job_id, eligible, *, revision=None):
        """Validate eligibility, persist assignments/<key>.json durably, then remove inbox/job-<id>.json."""
        _check_not_symlink(self.inbox_dir)
        fresh = _read_json_file(self.inbox_dir / f"job-{job_id}.json", missing_ok=True)
        if fresh is None:
            return None
        normalized = dict(fresh)
        normalized.setdefault("job_id", job_id)
        if normalized["job_id"] != job_id:
            raise ValueError("inbox job_id mismatch")
        candidate = self._prepare_inbox_job(normalized)
        if not eligible(candidate):
            return None
        with queue_lock(self.inbox_dir):
            current = QueueOrder.read(self.inbox_dir)
            if revision is not None and revision != current.revision:
                raise _QueueChanged
            if f"research:{job_id}" in current.paused and not is_cancelled(self.inbox_dir, job_id):
                return None
            job = self._prepare_inbox_job(normalized, claiming=True)
            if not job.save_local(exclusive=True):
                return None
            consume_inbox_job(self.inbox_dir, job_id)
        self.emit("assignment_claimed", path=None, assignment=job.key, stage=job.meta["implementation_status"])
        return job

    def _next_inbox_job(self, mcp_jobs, eligible):
        """Select an eligible assignment in the same order displayed by Queue."""
        candidates = []
        for job in mcp_jobs:
            if self._mcp_actionable(job) and not job.technical_failure:
                ref = f"mcp:{job.mcp_id}"
                candidates.append((self.queue.key(ref, job.record["mcp"].get("created_at")), job))
        # Preserve the indexed MCP fast path. Only interrupted experiments
        # need a scan of the private recovery records.
        if not any(ref.startswith("research:") and (self.inbox_dir / f"job-{ref[9:]}.json").is_file()
                   for ref in self.queue.positions):
            for _, job in sorted(candidates, key=lambda pair: pair[0]):
                if eligible(job):
                    return job
            candidates.clear()
        local = sorted(self._inbox_jobs(), key=self._sort)
        for job in local:
            if self._runnable(job) and not job.technical_failure:
                candidates.append(((len(self.queue.positions), True, "", job.key), job))
        for payload in list_inbox_jobs(self.inbox_dir):
            job_id = payload.get("job_id")
            if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
                self.emit("invalid_spec", path=str(self.inbox_dir), reason="invalid job_id")
                continue
            ref = f"research:{job_id}"
            if ref not in self.queue.paused or is_cancelled(self.inbox_dir, job_id):
                candidates.append((self.queue.key(ref, payload.get("created_at")), job_id))
        for _, candidate in sorted(candidates, key=lambda pair: pair[0]):
            if isinstance(candidate, Job):
                if eligible(candidate):
                    return candidate
                continue
            job_id = candidate
            inbox_path = self.inbox_dir / f"job-{job_id}.json"
            if not inbox_path.is_file():
                self.emit("invalid_spec", path=str(self.inbox_dir), reason="inbox job_id mismatch")
                continue
            key = _sha(f"inbox:{job_id}")
            try:
                existing = self._record(key)
                if existing:
                    if existing.get("inbox", {}).get("job_id") == job_id:
                        # Recover from a crash after save_local() and before inbox file removal.
                        consume_inbox_job(self.inbox_dir, job_id)
                        continue
                    self.emit("identity_conflict", path=str(inbox_path),
                              reason="inbox job already has an assignment record")
                    continue
                claimed = self._claim_inbox_entry(job_id, eligible, revision=self.queue.revision)
            except ValueError as error:
                self.emit("invalid_spec", path=str(inbox_path), reason=_reason(error))
                continue
            if claimed is not None:
                return claimed
        retries = sorted(
            (job for job in local if self._runnable(job) and job.technical_failure and self._retry_due(job)),
            key=lambda job: job.technical_failure["retry_at"],
        )
        return next((job for job in retries if eligible(job)), None)

    def claim_inbox_job(self, job_id: str, eligible: Callable = lambda job: True):
        """Claim and return a specific inbox job by job_id (or resume if already claimed)."""
        if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
            raise ValueError("invalid job_id: expected 32 lowercase hex characters")
        key = _sha(f"inbox:{job_id}")
        existing = self._record(key)
        if existing.get("inbox"):
            inbox = existing["inbox"]
            if inbox.get("job_id") == job_id:
                _check_not_symlink(self.inbox_dir)
                if (self.inbox_dir / f"job-{job_id}.json").exists():
                    consume_inbox_job(self.inbox_dir, job_id)
            job = Job(self, key, inbox["meta"], inbox["body"], record=existing, source="inbox")
            if self._runnable(job) and (not job.technical_failure or self._retry_due(job)) and eligible(job):
                return job
            return None
        return self._claim_inbox_entry(job_id, eligible)

    def next_job(self, manual: Path | None = None, eligible=lambda job: True, *, inbox_only: bool = False):
        if manual is not None:
            return self._manual(Path(manual), eligible)
        while True:
            self.queue = QueueOrder.read(self.inbox_dir)
            self.ingest_inbox()
            mcp_jobs = [job for job in self._mcp_jobs(active_only=True)
                        if f"mcp:{job.mcp_id}" not in self.queue.paused]
            try:
                inbox_job = self._next_inbox_job(mcp_jobs, eligible)
                break
            except _QueueChanged:
                continue
        if inbox_job is not None:
            return inbox_job
        mcp_retries = sorted(
            (job for job in mcp_jobs if self._mcp_actionable(job) and job.technical_failure and self._retry_due(job)),
            key=lambda job: job.technical_failure["retry_at"],
        )
        if inbox_only or not self.url:
            return next((job for job in mcp_retries if eligible(job)), None)
        # Each operation has an isolated Git checkout. Other workers can
        # finish a push while eligibility waits for GitHub. A stale claim
        # refreshes the snapshot and retries just like an external update.
        with self._git() as git:
            for _ in range(5):
                jobs = sorted(self._queued(git), key=self._sort)
                queue = self._git_queue(jobs)
                if queue.order.cancelling:
                    with self._specs_lock:
                        queue = self._apply_git_cancellations(git, jobs, queue)
                if queue is None or queue.order.cancelling:
                    continue
                for job in jobs:
                    if self._runnable(job) and not job.technical_failure and eligible(job):
                        return job
                for job in queue.jobs:
                    if job.queue_ref in queue.order.paused or not self._manual_can_transfer(job) or not eligible(job):
                        continue
                    with self._specs_lock:
                        if not queue.reserve(job) or not self._claim(git, job):
                            break
                    if self._runnable(job):
                        return job
                else:
                    retries = sorted(
                        (job for job in jobs if self._runnable(job) and job.technical_failure and self._retry_due(job)),
                        key=lambda job: job.technical_failure["retry_at"],
                    )
                    return next((job for job in (*retries, *mcp_retries) if eligible(job)), None)
        raise RuntimeError("coordination branch changed repeatedly during claim")

    def _update(self, job, fields):
        fields.pop("last_checked_at", None)
        if not fields:
            return
        if job.is_mcp:
            if not self._owned(job):
                raise RuntimeError("MCP assignment owner changed")
            if all(job.meta.get(key) == value for key, value in fields.items()):
                return
            fields = {**fields, "claimed_by": self.owner, "last_checked_at": _now()}
            updated = {**job.meta, **fields}
            job.meta = {key: value for key, value in updated.items() if key not in fields or value is not None}
            job.record["meta"] = job.meta
            job.save_local()
            return
        if job.path is None:
            if not self._owned(job):
                raise RuntimeError("manual assignment owner changed")
            if all(job.meta.get(key) == value for key, value in fields.items()):
                return
            fields = {**fields, "claimed_by": self.owner, "last_checked_at": _now()}
            updated = {**job.meta, **fields}
            job.meta = {key: value for key, value in updated.items() if key not in fields or value is not None}
            if job.record.get("inbox") is not None:
                job.record["inbox"]["meta"] = job.meta
            else:
                job.record["manual"]["meta"] = job.meta
            job.save_local()
            return
        with self._specs_lock, self._git() as git:
            for _ in range(5):
                spec, meta = self._same_assignment(git, job, fields)
                changes = {key: value for key, value in fields.items() if spec.raw.get(key) != value}
                if not changes:
                    job.meta = meta
                    return
                if self._owned(job):
                    changes["claimed_by"] = self.owner
                changes["last_checked_at"] = _now()
                if self._write(git, job.path, spec, changes):
                    updated = {**spec.raw, **changes}
                    job.meta = self._meta({
                        key: value for key, value in updated.items() if key not in changes or value is not None
                    })
                    if job.meta.get("delivery_mode") == "staged" or "delivery_mode" in changes:
                        self._publish_staged_issues(sorted(self._queued(git), key=self._sort))
                    return
        raise RuntimeError("coordination branch changed repeatedly during update")

    def _write(self, git, path, spec, changes):
        contents = spec.changed(changes)
        try:
            self._meta(_Spec.read(contents).raw)
        except (ValueError, yaml.YAMLError) as error:
            raise ValueError(f"{path}: {_reason(error)}") from error
        return git.write(path, contents)

    def _same_assignment(self, git, job, fields=()):
        spec = git.read(job.path)
        meta = self._meta(spec.raw)
        identity = self._identity(meta) or f"queue:{job.path}"
        if _sha(identity) != job.key or (
            meta["target_repo"], meta["work_type"],
        ) != (job.meta["target_repo"], job.meta["work_type"]):
            raise RuntimeError(f"assignment identity changed for {job.path}")
        for key in set(CONTROL).union(fields):
            if meta.get(key) != job.meta.get(key):
                raise RuntimeError(f"assignment {key} changed for {job.path}")
        if meta.get("claimed_by") not in self.owners:
            raise RuntimeError(f"assignment owner changed for {job.path}")
        return spec, meta

    def _assert_current(self, job):
        if job.is_mcp:
            if not self._owned(job):
                raise RuntimeError("MCP assignment owner changed")
            disk = self._record(job.key)
            disk_meta = disk.get("meta") if isinstance(disk.get("meta"), dict) else job.meta
            if (
                disk_meta.get("status") in {"cancelled", "canceled"}
                or job.meta.get("status") in {"cancelled", "canceled"}
            ):
                raise RuntimeError("MCP job was cancelled")
            if self._is_terminal(Job(self, job.key, disk_meta, job.body, record=disk)):
                raise RuntimeError("MCP job is no longer active")
            if job.mcp_id and self.inbox.has_pending_control(job.mcp_id)["cancel"]:
                raise RuntimeError("MCP job was cancelled")
            self._meta(job.meta)
            return
        if job.path:
            with self._git() as git:
                spec, _ = self._same_assignment(git, job)
                if spec.body != job.body:
                    raise RuntimeError(f"assignment requirements changed for {job.path}")
                if self._identity(job.meta) and any(
                    other.path != job.path and not self._is_terminal(other)
                    for other in self._queued_for_identity(git, job.key)
                ):
                    raise RuntimeError(f"assignment identity conflict for {job.path}")
            return
        if job.record.get("inbox") is not None:
            if not self._owned(job):
                raise RuntimeError("inbox assignment owner changed")
            self._meta(job.meta)
            return
        manual = job.record["manual"]
        if not self._owned(job):
            raise RuntimeError("manual assignment owner changed")
        self._meta(job.meta)
        if self._check_manual_file(job, manual):
            raise RuntimeError("manual assignment was withdrawn")
        if self._identity(job.meta) and self.url:
            with self._git() as git:
                if any(not self._is_terminal(other) for other in self._queued_for_identity(git, job.key)):
                    raise RuntimeError("manual assignment now has a coordination record; rerun to reconcile")

    def _match_manual(self, git, job, eligible, matching=None):
        for _ in range(5):
            # Inspect the records directly so a duplicate cannot become authorization.
            if matching is None:
                matching = list(self._queued_for_identity(git, job.key))
            if not matching:
                return job
            if len(matching) > 1:
                raise RuntimeError(f"manual assignment identity conflict with {matching[0].path}")
            candidate = matching[0]
            if self._owned(candidate) and candidate.record.get("manual"):
                if candidate.meta.get("status") != READY:
                    return candidate
            if not self._ready(candidate) or not candidate.record.get("manual"):
                raise RuntimeError(f"manual assignment identity conflict with {candidate.path}")
            if not eligible(candidate):
                return None
            if self._claim(git, candidate):
                return candidate
            matching = None  # A rejected claim fetched a new snapshot.
        raise RuntimeError("coordination branch changed repeatedly during manual adoption")

    def _queued_for_identity(self, git, key):
        for path in git.specs():
            try:
                spec = git.read(path)
                meta = self._meta(spec.raw)
                identity = self._identity(meta)
                if identity and _sha(identity) == key:
                    yield Job(self, key, meta, spec.body, path)
            except (ValueError, yaml.YAMLError):
                continue

    def _manual(self, path, eligible):
        path = path.resolve()
        try:
            contents = path.read_bytes().decode("utf-8")
            spec = _Spec.read(contents)
            meta = self._meta(spec.raw)
            if meta["work_type"] not in self.registered_work_types:
                raise ValueError(UNSUPPORTED)
            if not spec.body.strip():
                raise ValueError("assignment body is empty")
            identity = self._identity(meta)
        except (ValueError, yaml.YAMLError) as error:
            raise ValueError(f"{path}: {_reason(error)}") from error
        key = _sha(identity or f"manual:{path}")
        record = self._record(key)
        existing = record.get("manual")
        if existing:
            job = Job(self, key, existing["meta"], existing["body"], record=record)
            if path != Path(existing["path"]):
                raise RuntimeError(f"manual assignment identity conflict with {existing['path']}")
            if self._check_manual_file(job, existing, contents, meta, revision=spec):
                return None
        else:
            if meta.get("status") == "withdrawn" or meta.get("withdrawn") is True:
                return None
            for previous in self._manual_jobs():
                if previous.record["manual"]["path"] == str(path) and not self._is_terminal(previous):
                    raise RuntimeError(f"active manual assignment changed: {path}")
            meta.update(status=ACTIVE, claimed_by=self.owner, claimed_at=_now(),
                        implementation_status=_initial_stage(meta["work_type"]),
                        last_checked_at=_now())
            digest = _sha(contents)
            record["manual"] = {"path": str(path), "digest": digest, "original": contents,
                                "original_digest": digest, "meta": meta, "body": spec.body}
            job = Job(self, key, meta, spec.body, record=record)
        if identity and self.url:
            with self._git() as git:
                job = self._match_manual(git, job, eligible)
                if job is None:
                    return None
        if (self._runnable(job) or self._monitorable(job)) and eligible(job):
            if job.path is None:
                job.save_local()
            return job
        return None

    def _check_manual_file(self, job, manual, contents=None, meta=None, *, revision=None):
        path = Path(manual["path"])
        if contents is None:
            try:
                contents = path.read_bytes().decode("utf-8")
            except FileNotFoundError:
                # The private copy remains authoritative when an input file is moved.
                return False
        digest = _sha(contents)
        if digest == manual["digest"]:
            return False
        if self._is_terminal(job):
            return True
        if meta is None:
            try:
                meta = self._meta(_Spec.read(contents).raw)
            except (ValueError, yaml.YAMLError) as error:
                raise ValueError(f"{path}: {_reason(error)}") from error
        if job.meta["work_type"] == REVIEW and self._identity(meta) == self._identity(job.meta) and (
            meta.get("status") == "withdrawn" or meta.get("withdrawn") is True
        ):
            job.update(status="completed", implementation_status="review_not_needed",
                       review_not_needed_reason="manual assignment withdrawn")
            self.emit("assignment_withdrawn", assignment=job.key)
            return True
        if revision is not None and self._accept_clarification(job, manual, revision, contents, digest):
            return False
        raise RuntimeError(f"active manual assignment changed: {path}")

    def _accept_clarification(self, job, manual, revision, contents, digest):
        if (
            not self._owned(job) or job.meta["work_type"] != "implementation" or self._identity(job.meta)
            or job.meta.get("status") != "needs_clarification"
            or job.meta.get("implementation_status") != "blocked"
            or job.local.get("pending") or job.local.get("head") or job.meta.get("implementation_pr")
        ):
            return False
        original = _Spec.read(manual["original"])
        if (revision.opening, revision.header, revision.closing) != (
            original.opening, original.header, original.closing,
        ):
            return False
        manual.setdefault("original_digest", _sha(manual["original"]))
        manual.setdefault("revisions", []).append({"input": contents, "digest": digest, "accepted_at": _now()})
        manual.update(digest=digest, body=revision.body)
        job.body = revision.body
        job.save_local()
        self.emit("assignment_clarified", assignment=job.key)
        return True

    def _local_records(self):
        _check_not_symlink(self.records)
        for path in sorted(self.records.glob("*.json")):
            if not re.fullmatch(r"[0-9a-f]{64}", path.stem):
                continue
            yield path.stem, self._record(path.stem)

    def _manual_jobs(self):
        for key, record in self._local_records():
            manual = record.get("manual")
            if manual:
                yield Job(self, key, manual["meta"], manual["body"], record=record, source="manual")

    def _inbox_jobs(self):
        for key, record in self._local_records():
            inbox = record.get("inbox")
            if inbox:
                yield Job(self, key, inbox["meta"], inbox["body"], record=record, source="inbox")

    @staticmethod
    def _retry_due(job):
        return not job.technical_failure or job.local.get("pending") or time() >= job.technical_failure["retry_at"]

    def monitor_jobs(self, *, mcp_only: bool = False):
        # Explicit maintenance takes precedence even while blocked, backing off,
        # or claimed by another worker. A review alone does not own the branch.
        self.managed_prs.clear()

        def reserve(job):
            if job.meta["work_type"] == REVIEW or self._is_terminal(job):
                return
            url = job.meta.get("implementation_pr")
            if job.meta["work_type"] == PR_MAINTENANCE:
                url = url or job.meta.get("source_pr_url")
            if url:
                self.managed_prs.add(url.lower().rstrip("/"))

        self.queue = QueueOrder.read(self.inbox_dir)
        self.ingest_inbox()
        urgent_mcp: list[Job] = []
        regular_mcp: list[Job] = []
        for job in sorted(self._mcp_jobs(active_only=True), key=self._sort):
            reserve(job)
            ref = f"mcp:{job.mcp_id}"
            if ref in self.queue.paused or not self._monitorable(job) or not self._owned(job):
                continue
            # Initial PR maintenance can run in either pass. A manually
            # ordered entry must first take its turn in the assignment queue.
            if ref in self.queue.positions and self._mcp_actionable(job):
                continue
            if self._mcp_has_urgent_update(job):
                urgent_mcp.append(job)
            elif self._retry_due(job):
                regular_mcp.append(job)
        yield from urgent_mcp
        yield from regular_mcp
        if mcp_only:
            return
        queued_keys = set()
        manuals = list(self._manual_jobs())
        inboxes = list(self._inbox_jobs())
        for job in manuals + inboxes:
            reserve(job)
        if self.url:
            try:
                with self._git() as git:
                    identity_index = {}
                    queued = list(self._queued(git, identity_index))
                    snapshot = git.fetched_head
                    for manual in manuals:
                        if not self._monitorable(manual) or not self._identity(manual.meta):
                            continue
                        try:
                            matching = identity_index.get(manual.key)
                            if matching:
                                queued_keys.add(manual.key)
                                if not self._manual_can_transfer(matching[0]):
                                    continue
                                adopted = self._match_manual(git, manual, lambda job: True, matching=matching)
                                queued = [job for job in queued if job.key != adopted.key] + [adopted]
                        except RuntimeError as error:
                            self.emit("assignment_deferred", assignment=manual.key, reason=str(error))
                        if git.fetched_head != snapshot:
                            # A competing push can change other assignments in the index.
                            identity_index.clear()
                            queued = list(self._queued(git, identity_index))
                            snapshot = git.fetched_head
                    queued_keys.update(identity_index)
                    queued_keys.update(job.key for job in queued)
                    for matches in identity_index.values():
                        for job in matches:
                            reserve(job)
                    queued.sort(key=self._sort)
                    self._git_queue(queued)
                    for job in queued:
                        reserve(job)
                        if self._monitorable(job) and self._owned(job) and self._retry_due(job):
                            yield job
            except RuntimeError as error:
                self.emit("coordination_unavailable", reason=str(error))
                queued_keys.update(job.key for job in manuals if self._identity(job.meta))
        for job in manuals:
            if job.key in queued_keys or not self._monitorable(job) or not self._owned(job) or not self._retry_due(job):
                continue
            try:
                if not self._check_manual_file(job, job.record["manual"]):
                    yield job
            except (RuntimeError, ValueError) as error:
                self.emit("assignment_deferred", assignment=job.key, reason=str(error))
        for job in inboxes:
            if job.key in queued_keys or not self._monitorable(job) or not self._owned(job) or not self._retry_due(job):
                continue
            yield job
