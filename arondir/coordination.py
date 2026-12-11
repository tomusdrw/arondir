"""Git-backed assignments and private local recovery records."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import time

import yaml

from arondir.config import MCP_SCOPES, MERGE_METHODS
from arondir.inbox import SCHEMA_VERSION, InboxError, InboxWorker, _is_valid_id, _repo_allowed, is_session_revoked

READY = "ready_for_implementation"
ACTIVE = "in_progress"
REVIEW = "pr_review"
PR_MAINTENANCE = "pr_maintenance"
WORK_TYPES = {"implementation", REVIEW, PR_MAINTENANCE}
UNSUPPORTED = "unsupported work type"
TECHNICAL_BLOCKER = "Technical failure. See the private run log."
RETRY_DELAY = 900
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", re.ASCII)
SOURCE = re.compile(
    r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/(issues|pull)/([1-9][0-9]*)/?",
    re.IGNORECASE | re.ASCII,
)
SPEC_PATH = re.compile(r"[^./][^/]*/requirements/[^/]+\.md")
CONTROL = (
    "status", "claimed_by", "claimed_at", "implementation_status", "implementation_pr",
    "review_url", "review_head", "review_head_sha", "reviewed_head_sha", "reviewed_sha", "review_outcome",
    "review_history", "review_round", "reviewed_at", "merged_at", "last_checked_at", "blocker",
)
TERMINAL = {"completed", "merged", "reviewed", "cancelled", "canceled", "withdrawn"}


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
    def read(cls, contents):
        lines = contents.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            raise ValueError("missing YAML frontmatter")
        for end, line in enumerate(lines[1:], start=1):
            if line.rstrip("\r\n") == "---":
                break
        else:
            raise ValueError("missing YAML frontmatter closing marker")
        header = "".join(lines[1:end])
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


class _Git:
    def __init__(self, directory, url, branch, timeout):
        self.directory = directory
        self.url = url
        self.ref = f"refs/heads/{branch}"
        self.timeout = timeout
        self.head = None
        self.run("check-ref-format", self.ref)
        self.run("init", "--bare", "--template=")
        self.fetch()

    def run(self, *args, data=None, required=True):
        # Use a bare repository with no checkout, template, hooks or repo-controlled config.
        command = ["git", "-C", str(self.directory), "-c", "core.hooksPath=/dev/null",
                   "-c", "protocol.ext.allow=never", "-c", "protocol.https.allow=always",
                   "-c", "protocol.file.allow=always", "-c", "protocol.http.allow=never", *args]
        try:
            completed = subprocess.run(
                command, input=data, capture_output=True, timeout=self.timeout, check=False,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true",
                     "GIT_AUTHOR_NAME": "Arondir", "GIT_AUTHOR_EMAIL": "arondir@example.invalid",
                     "GIT_COMMITTER_NAME": "Arondir", "GIT_COMMITTER_EMAIL": "arondir@example.invalid"},
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"coordination git {args[0]} failed") from error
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

    def write(self, path, content):
        blob = self.run("hash-object", "-w", "--stdin", data=content.encode("utf-8")).stdout.decode().strip()
        self.run("read-tree", self.head)
        self.run("update-index", "--cacheinfo", "100644", blob, path)
        tree = self.run("write-tree").stdout.decode().strip()
        commit = self.run("commit-tree", tree, "-p", self.head, "-m", "Update assignment state")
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

    def __init__(self, store, key, meta, body, path=None, record=None):
        self.store = store
        self.key = key
        self.meta = meta
        self.body = body
        self.path = path
        self.record = record if record is not None else store._record(key)
        self.local = self.record.setdefault("local", {})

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

    def save_local(self):
        self.store._save(self.key, self.record)
        if self.is_mcp:
            self.store.project_job(self)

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


class Store:
    def __init__(self, config: dict, emit: Callable):
        self.config = config
        self.owner = config["owner"]
        self.owners = {self.owner}
        if config.get("legacy_owner"):
            self.owners.add(config["legacy_owner"])
        self.url = config.get("specs_url", "")
        if self.url and not (self.url.startswith("https://") or Path(self.url).is_absolute()):
            raise ValueError("specs_url must be an HTTPS URL or an absolute Git repository path")
        self.records = Path(config["data_dir"]) / "assignments"
        self.records.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.records.mkdir(mode=0o700, exist_ok=True)
        self.attachments_dir = Path(config["data_dir"]) / "attachments"
        self.inbox = InboxWorker(Path(config["data_dir"]))
        self.registered_work_types: set[str] = set(WORK_TYPES)
        self.allowed = {pattern.lower() for pattern in config["allowed_repos"]}
        self.emit = emit
        self.known_issue_urls = set()

    @contextmanager
    def _git(self):
        with tempfile.TemporaryDirectory(prefix="coordination-", dir=self.records.parent) as directory:
            yield _Git(directory, self.url, self.config.get("specs_branch", "main"),
                       self.config.get("git_timeout", 60))

    def _record(self, key):
        try:
            raw = (self.records / f"{key}.json").read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        record = json.loads(raw)
        if not isinstance(record, dict) or not isinstance(record.get("local", {}), dict):
            raise ValueError("invalid recovery record")
        return record

    def _save(self, key, record):
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.records, delete=False,
        ) as temporary:
            try:
                json.dump(record, temporary, sort_keys=True, default=str)
                temporary.flush()
                os.fsync(temporary.fileno())
                os.replace(temporary.name, self.records / f"{key}.json")
                fd = os.open(self.records, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                Path(temporary.name).unlink(missing_ok=True)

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
            else:
                valid = isinstance(value, str)
            if not valid:
                raise ValueError(f"invalid {field}")
        if "publish_review" in meta and not isinstance(meta["publish_review"], bool):
            raise ValueError("publish_review must be a boolean")
        if meta.get("implementation_pr") and not _source(meta["implementation_pr"], "pull").startswith(
            f"https://github.com/{repo}/pull/"
        ):
            raise ValueError("implementation PR is outside the target repository")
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
            or cls._is_followup(job)
            or bool(job.meta.get("implementation_pr"))
            or job.meta["work_type"] == PR_MAINTENANCE
            or job.meta["work_type"] == REVIEW
            and (status == "needs_clarification" or status == ACTIVE and stage == "blocked")
        )

    def _ready(self, job):
        return job.meta.get("status") == READY and (
            not job.meta.get("claimed_by") or self._owned(job)
        )

    def _runnable(self, job):
        return (
            job.meta["work_type"] in self.registered_work_types and self._owned(job)
            and not self._is_terminal(job) and not self._monitorable(job)
            and job.meta.get("status") in {ACTIVE, "needs_clarification"}
        )

    def _claim(self, git, job):
        review = job.meta["work_type"] == REVIEW
        stage = "reviewing" if review else "planning"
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

    def _mcp_config(self) -> dict:
        mcp = self.config.get("mcp")
        return mcp if isinstance(mcp, dict) else {}

    def _check_mcp_repo(self, repo: str, session_repos: list[str] | None, role: str = "target") -> None:
        self._check_allowed(repo, role)
        if session_repos is not None:
            allowed_session = {p.lower() for p in session_repos if isinstance(p, str)}
            if repo not in allowed_session and f"{repo.split('/')[0]}/*" not in allowed_session:
                raise ValueError(f"{role} repository {repo} is outside session_repos")

    def _mcp_jobs(self):
        for path in sorted(self.records.glob("*.json")):
            if not re.fullmatch(r"[0-9a-f]{64}", path.stem):
                continue
            record = self._record(path.stem)
            if record.get("source") == "mcp" and isinstance(record.get("meta"), dict):
                yield Job(self, path.stem, record["meta"], record.get("body", ""), record=record)

    def _find_mcp_job(self, job_id: str) -> Job | None:
        for job in self._mcp_jobs():
            if job.mcp_id == job_id or job.key == job_id:
                return job
        return None

    def _mcp_actionable(self, job: Job) -> bool:
        if not job.is_mcp or not self._owned(job) or self._is_terminal(job):
            return False
        if job.meta["work_type"] not in self.registered_work_types:
            return False
        if job.meta["work_type"] == PR_MAINTENANCE:
            return (
                job.meta.get("status") == ACTIVE
                and job.meta.get("implementation_status") in {"queued", "planning"}
            )
        return self._runnable(job)

    @staticmethod
    def _mcp_has_urgent_update(job: Job) -> bool:
        if not job.is_mcp:
            return False
        mcp = job.record.get("mcp") if isinstance(job.record.get("mcp"), dict) else {}
        if any(isinstance(item, dict) and not item.get("applied") for item in (mcp.get("steering") or [])):
            return True
        return bool(job.local.get("auto_merge_newly_enabled"))

    def project_job(self, job: Job) -> None:
        """Project sanitized MCP job state to public-state/ (no-op for non-MCP jobs)."""
        if not job.is_mcp:
            return
        mcp = job.record.get("mcp")
        if not isinstance(mcp, dict):
            return
        job_id = mcp.get("job_id")
        if not _is_valid_id(job_id):
            return
        now = _now()
        mcp["updated_at"] = now
        steering_history = [
            {
                "command_id": item.get("command_id"),
                "status": item.get("status") or ("applied" if item.get("applied") else "pending"),
                "created_at": item.get("created_at"),
                "applied_sha": item.get("applied_sha"),
                "applied_at": item.get("applied_at"),
            }
            for item in (mcp.get("steering") or [])
            if isinstance(item, dict)
        ]
        verification_list = job.local.get("verification")
        passed_count = len(verification_list) if isinstance(verification_list, list) else 0
        checks_list = job.local.get("checks")
        projection = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "job_type": job.meta.get("work_type", "implementation"),
            "status": job.meta.get("status"),
            "stage": job.meta.get("implementation_status"),
            "target_repo": job.meta.get("target_repo"),
            "title": job.meta.get("title"),
            "pr_url": job.meta.get("implementation_pr") or job.meta.get("source_pr_url"),
            "branch": job.local.get("branch"),
            "head_sha": job.local.get("head") or job.meta.get("reviewed_head_sha") or job.meta.get("review_head_sha"),
            "checks": list(checks_list) if isinstance(checks_list, list) else [],
            "review_decision": job.local.get("review_decision"),
            "steering": steering_history,
            "verification": {"passed_count": passed_count},
            "source_issue_url": job.meta.get("source_issue_url"),
            "auto_merge": bool(mcp.get("auto_merge", False)),
            "merge_method": mcp.get("merge_method"),
            "publish_review": bool(mcp.get("publish_review", False)),
            "blocker": job.meta.get("blocker"),
            "progress_summary": mcp.get("progress_summary") or job.meta.get("implementation_status"),
            "progress": dict(mcp.get("progress") or {}),
            "artifacts": list(mcp.get("artifacts") or []),
            "events": list(mcp.get("events") or []),
            "attachments_manifest": list(mcp.get("attachments_manifest") or []),
            "pending_steering_count": sum(
                1 for item in (mcp.get("steering") or [])
                if isinstance(item, dict) and not item.get("applied")
            ),
            "clarifications_count": len(mcp.get("clarifications") or []),
            "review_result": job.local.get("review_result"),
            "idempotency_key": mcp.get("idempotency_key"),
            "command_id": mcp.get("command_id"),
            "created_at": mcp.get("created_at") or job.meta.get("created_at"),
            "updated_at": now,
        }
        self.inbox.write_job_projection(projection)

    def ingest_inbox(self) -> int:
        """Drain inbox/pending/, validate commands, update MCP jobs, and write projections."""
        if not self.inbox.pending_files():
            return 0
        return self.inbox.drain_pending(self._handle_inbox_command)

    def _handle_inbox_command(self, cmd: dict) -> tuple[bool, str | None]:
        if not self._mcp_config().get("enabled", False):
            job_id = cmd.get("job_id")
            if cmd.get("command_type") == "submit" and _is_valid_id(job_id):
                staged = self.inbox.attachments_dir / job_id
                if staged.exists() and not staged.is_symlink():
                    shutil.rmtree(staged, ignore_errors=True)
            return False, "MCP is disabled by configuration"

        session_id = cmd.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return False, "missing or invalid session_id"
        if is_session_revoked(self.inbox.mcp_auth_dir, session_id):
            return False, "session has been revoked"

        job_id = cmd.get("job_id")
        if not _is_valid_id(job_id):
            return False, "invalid job_id"

        granted_scopes = cmd.get("granted_scopes")
        if not isinstance(granted_scopes, list) or not all(isinstance(s, str) for s in granted_scopes):
            return False, "granted_scopes must be a list of strings"

        session_repos = cmd.get("session_repos")
        if session_repos is not None and (
            not isinstance(session_repos, list) or not all(isinstance(r, str) for r in session_repos)
        ):
            return False, "session_repos must be a list of strings or null"

        payload = cmd.get("payload")
        if not isinstance(payload, dict):
            return False, "payload must be an object"

        max_scopes = set(self._mcp_config().get("max_scopes", MCP_SCOPES))
        effective_scopes = set(granted_scopes) & max_scopes

        command_type = cmd.get("command_type")
        if command_type == "submit":
            try:
                accepted, reason = self._apply_inbox_submit(cmd, effective_scopes)
            except (ValueError, InboxError) as exc:
                accepted, reason = False, str(exc)
            if not accepted:
                staged = self.inbox.attachments_dir / job_id
                if staged.exists() and not staged.is_symlink():
                    shutil.rmtree(staged, ignore_errors=True)
            return accepted, reason
        if command_type == "clarify":
            return self._apply_inbox_clarify(cmd, effective_scopes)
        if command_type == "steer":
            return self._apply_inbox_steer(cmd, effective_scopes)
        if command_type == "cancel":
            return self._apply_inbox_cancel(cmd, effective_scopes)
        return False, f"unsupported command_type: {command_type}"

    def _apply_inbox_submit(
        self,
        cmd: dict,
        effective_scopes: set[str],
    ) -> tuple[bool, str | None]:
        if "jobs:submit" not in effective_scopes:
            return False, "missing required scope: jobs:submit"

        payload = cmd["payload"]
        job_id = cmd["job_id"]
        session_repos = cmd.get("session_repos")
        mcp_cfg = self._mcp_config()

        job_type = payload.get("job_type", "implementation")
        if job_type == "review":
            job_type = REVIEW
        elif job_type == "handoff_pr":
            job_type = PR_MAINTENANCE
        if not isinstance(job_type, str) or job_type not in self.registered_work_types:
            return False, f"unsupported job_type: {job_type}"
        if job_type == PR_MAINTENANCE and not mcp_cfg.get("allow_pr_maintenance", True):
            return False, "pr_maintenance is disabled by policy"

        idempotency_key = cmd.get("idempotency_key")
        for existing in self._mcp_jobs():
            if existing.mcp_id == job_id:
                if idempotency_key and existing.record.get("mcp", {}).get("idempotency_key") == idempotency_key:
                    return True, None
                return False, f"duplicate job_id: {job_id}"
            if idempotency_key and existing.record.get("mcp", {}).get("idempotency_key") == idempotency_key:
                if session_repos is None or _repo_allowed(existing.meta.get("target_repo"), session_repos):
                    return True, None

        raw_auto_merge = payload.get("auto_merge", False)
        if type(raw_auto_merge) is not bool:
            return False, "auto_merge must be a boolean"
        auto_merge = raw_auto_merge
        if auto_merge:
            if "jobs:merge" not in effective_scopes:
                return False, "auto_merge requires jobs:merge scope"
            if not mcp_cfg.get("allow_auto_merge", False):
                return False, "auto_merge is disabled by policy"

        allowed_methods = list(mcp_cfg.get("allowed_merge_methods", list(MERGE_METHODS)))
        default_method = str(mcp_cfg.get("default_merge_method", "squash"))
        merge_method = payload.get("merge_method")
        if merge_method is None:
            merge_method = default_method
        elif not isinstance(merge_method, str) or merge_method not in allowed_methods:
            return False, f"merge_method {merge_method!r} is not allowed"

        publish_review = payload.get("publish_review", False)
        if type(publish_review) is not bool:
            return False, "publish_review must be a boolean"

        raw_meta: dict = {"work_type": job_type}
        if payload.get("target_repo") is not None:
            raw_meta["target_repo"] = payload["target_repo"]
        if payload.get("source_issue_url") is not None:
            raw_meta["source_issue_url"] = payload["source_issue_url"]
        pr_url = payload.get("pr_url") or payload.get("source_pr_url")
        if pr_url is not None:
            raw_meta["source_pr_url"] = pr_url
        if payload.get("title") is not None:
            if not isinstance(payload["title"], str):
                return False, "title must be a string"
            raw_meta["title"] = payload["title"]
        if payload.get("base_branch") is not None:
            if not isinstance(payload["base_branch"], str) or not payload["base_branch"].strip():
                return False, "base_branch must be a non-empty string"
            raw_meta["base_branch"] = payload["base_branch"].strip()
        if job_type == REVIEW:
            raw_meta["publish_review"] = publish_review
            if payload.get("review_request_url") is not None:
                raw_meta["review_request_url"] = payload["review_request_url"]
            if payload.get("review_request_id") is not None:
                raw_meta["review_request_id"] = payload["review_request_id"]

        meta = self._meta(raw_meta)
        self._check_mcp_repo(meta["target_repo"], session_repos, "target")
        if meta.get("source_issue_url"):
            source_repo = SOURCE.fullmatch(meta["source_issue_url"])[1].lower()
            self._check_mcp_repo(source_repo, session_repos, "source")

        now = _now()
        steering: list[dict] = []
        if job_type == "implementation":
            body = payload.get("spec") if payload.get("spec") is not None else payload.get("body", "")
            if not isinstance(body, str) or not body.strip():
                return False, "implementation spec must be a non-empty string"
        elif job_type == REVIEW:
            body = (
                payload.get("scope") or payload.get("context") or payload.get("spec")
                or f"Review pull request {meta['source_pr_url']}."
            )
            if not isinstance(body, str) or not body.strip():
                return False, "review context must be a string"
        else:  # PR_MAINTENANCE
            body = payload.get("context") or payload.get("spec") or f"Maintain pull request {meta['source_pr_url']}."
            if not isinstance(body, str) or not body.strip():
                return False, "pr_maintenance context must be a string"
            initial_instruction = payload.get("initial_instruction")
            if initial_instruction is not None:
                if not isinstance(initial_instruction, str) or not initial_instruction.strip():
                    return False, "initial_instruction must be a non-empty string"
                steering.append({
                    "command_id": cmd.get("command_id"),
                    "instruction": initial_instruction.strip(),
                    "created_at": cmd.get("created_at") or now,
                    "applied": False,
                    "applied_at": None,
                })

        identity = self._identity(meta)
        key = _sha(identity or f"mcp:{job_id}")

        # Identity conflict checks against existing local MCP and manual jobs
        existing_record = self._record(key)
        if existing_record.get("source") == "mcp" and isinstance(existing_record.get("meta"), dict):
            existing_job = Job(self, key, existing_record["meta"], existing_record.get("body", ""), record=existing_record)
            if not self._is_terminal(existing_job):
                return False, f"identity conflict with active MCP job {existing_job.mcp_id or key}"
        if existing_record.get("manual"):
            manual = existing_record["manual"]
            manual_job = Job(self, key, manual["meta"], manual["body"], record=existing_record)
            if not self._is_terminal(manual_job):
                return False, f"identity conflict with active manual assignment {key}"

        if job_type == PR_MAINTENANCE:
            target_pr = meta["source_pr_url"]
            for active in (*self._mcp_jobs(), *self._manual_jobs()):
                if not self._is_terminal(active) and active.meta.get("implementation_pr") == target_pr:
                    return False, f"identity conflict with active job targeting {target_pr}"

        if identity and self.url:
            try:
                with self._git() as git:
                    for other in self._queued_for_identity(git, key):
                        if not self._is_terminal(other):
                            return False, f"identity conflict with active queue record {other.path}"
                    if job_type == PR_MAINTENANCE:
                        target_pr = meta["source_pr_url"]
                        for other in self._queued(git):
                            if not self._is_terminal(other) and other.meta.get("implementation_pr") == target_pr:
                                return False, f"identity conflict with active queue record {other.path}"
            except RuntimeError as error:
                self.emit("coordination_unavailable", reason=str(error))

        att_dest = self.attachments_dir / key
        if att_dest.is_symlink():
            att_dest.unlink()
        elif att_dest.exists():
            shutil.rmtree(att_dest)
        try:
            claimed_manifest = self.inbox.claim_attachments(job_id, att_dest)
        except InboxError as exc:
            return False, str(exc)

        desc_by_path = {
            item["path"]: item["description"]
            for item in (cmd.get("attachments_manifest") or [])
            if isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("description"), str)
        }
        for entry in claimed_manifest:
            if entry["path"] in desc_by_path:
                entry["description"] = desc_by_path[entry["path"]]

        stage = "reviewing" if job_type == REVIEW else ("queued" if job_type == PR_MAINTENANCE else "planning")
        meta.update(
            status=ACTIVE,
            claimed_by=self.owner,
            claimed_at=now,
            implementation_status=stage,
            last_checked_at=now,
        )
        meta.setdefault("created_at", cmd.get("created_at") or now)
        if job_type == PR_MAINTENANCE:
            meta["implementation_pr"] = meta["source_pr_url"]

        record = {
            "source": "mcp",
            "meta": meta,
            "body": body,
            "local": {
                "auto_merge": auto_merge,
                "merge_method": merge_method,
            },
            "mcp": {
                "job_id": job_id,
                "command_id": cmd.get("command_id"),
                "session_id": cmd["session_id"],
                "granted_scopes": sorted(effective_scopes),
                "session_repos": list(session_repos) if session_repos is not None else None,
                "idempotency_key": idempotency_key,
                "auto_merge": auto_merge,
                "merge_session_id": cmd["session_id"] if auto_merge else None,
                "merge_granted_scopes": sorted(effective_scopes) if auto_merge else None,
                "merge_method": merge_method,
                "publish_review": publish_review if job_type == REVIEW else False,
                "steering": steering,
                "clarifications": [],
                "attachments_manifest": claimed_manifest,
                "attachments_dir": str(att_dest) if claimed_manifest else None,
                "created_at": cmd.get("created_at") or now,
                "updated_at": now,
                "events": [
                    {
                        "time": now,
                        "event": "submitted",
                        "stage": stage,
                        "summary": f"Accepted {job_type} job via MCP",
                    }
                ],
                "artifacts": [],
                "progress": {},
                "progress_summary": f"Accepted ({stage})",
            },
        }
        job = Job(self, key, meta, body, record=record)
        job.save_local()
        self.emit("mcp_job_submitted", assignment=key, job_id=job_id, work_type=job_type)
        return True, None

    def _apply_inbox_clarify(self, cmd: dict, effective_scopes: set[str]) -> tuple[bool, str | None]:
        if "jobs:steer" not in effective_scopes:
            return False, "missing required scope: jobs:steer"
        job = self._find_mcp_job(cmd["job_id"])
        if job is None:
            return False, f"unknown job_id: {cmd['job_id']}"
        self._check_mcp_repo(job.meta["target_repo"], cmd.get("session_repos"), "target")
        if self._is_terminal(job):
            return False, "cannot clarify a terminal job"

        payload = cmd["payload"]
        answer = payload.get("answer") or payload.get("clarification") or payload.get("message")
        if not isinstance(answer, str) or not answer.strip():
            return False, "clarify requires a non-empty answer"

        now = _now()
        mcp = job.record["mcp"]
        mcp.setdefault("clarifications", []).append({
            "command_id": cmd.get("command_id"),
            "answer": answer.strip(),
            "created_at": cmd.get("created_at") or now,
        })
        events = mcp.setdefault("events", [])
        events.append({
            "time": now,
            "event": "clarified",
            "summary": "Clarification received via MCP",
        })
        if len(events) > 50:
            del events[:-50]
        mcp["updated_at"] = now
        job.local.pop("waiting", None)
        job.local.pop("technical_failure", None)

        updates: dict = {}
        if job.meta.get("blocker") is not None:
            updates["blocker"] = None
        if job.meta.get("status") == "needs_clarification" or job.meta.get("implementation_status") == "blocked":
            updates["status"] = ACTIVE
            if job.meta.get("implementation_status") == "blocked":
                if job.meta["work_type"] == REVIEW:
                    updates["implementation_status"] = "reviewing"
                elif job.meta.get("implementation_pr"):
                    updates["implementation_status"] = "pr_open"
                else:
                    updates["implementation_status"] = "planning"
        if updates:
            job.update(**updates)
        else:
            job.save_local()
        self.emit("mcp_job_clarified", assignment=job.key, job_id=job.mcp_id)
        return True, None

    def _apply_inbox_steer(self, cmd: dict, effective_scopes: set[str]) -> tuple[bool, str | None]:
        if "jobs:steer" not in effective_scopes:
            return False, "missing required scope: jobs:steer"
        job = self._find_mcp_job(cmd["job_id"])
        if job is None:
            return False, f"unknown job_id: {cmd['job_id']}"
        self._check_mcp_repo(job.meta["target_repo"], cmd.get("session_repos"), "target")
        if self._is_terminal(job):
            return False, "cannot steer a terminal job"

        payload = cmd["payload"]
        instruction = payload.get("instruction")
        has_auto_merge = "auto_merge" in payload and payload["auto_merge"] is not None
        auto_merge = payload.get("auto_merge") if has_auto_merge else None
        has_merge_method = "merge_method" in payload and payload["merge_method"] is not None
        merge_method = payload.get("merge_method") if has_merge_method else None

        if instruction is None and not has_auto_merge and not has_merge_method:
            return False, "steer requires instruction, auto_merge, or merge_method"
        if instruction is not None and (not isinstance(instruction, str) or not instruction.strip()):
            return False, "instruction must be a non-empty string"

        mcp_cfg = self._mcp_config()
        if has_auto_merge:
            if type(auto_merge) is not bool:
                return False, "auto_merge must be a boolean"
            if auto_merge:
                if "jobs:merge" not in effective_scopes:
                    return False, "enabling auto_merge requires jobs:merge scope"
                if not mcp_cfg.get("allow_auto_merge", False):
                    return False, "auto_merge is disabled by policy"

        if has_merge_method:
            allowed_methods = list(mcp_cfg.get("allowed_merge_methods", list(MERGE_METHODS)))
            if not isinstance(merge_method, str) or merge_method not in allowed_methods:
                return False, f"merge_method {merge_method!r} is not allowed"

        now = _now()
        mcp = job.record["mcp"]
        if instruction is not None:
            mcp.setdefault("steering", []).append({
                "command_id": cmd.get("command_id"),
                "instruction": instruction.strip(),
                "created_at": cmd.get("created_at") or now,
                "applied": False,
                "applied_at": None,
            })
        if has_auto_merge:
            prev = bool(mcp.get("auto_merge", False))
            mcp["auto_merge"] = auto_merge
            job.local["auto_merge"] = auto_merge
            if auto_merge:
                mcp["merge_session_id"] = cmd["session_id"]
                mcp["merge_granted_scopes"] = sorted(effective_scopes)
                if not prev:
                    job.local["auto_merge_newly_enabled"] = True
            else:
                mcp["merge_session_id"] = None
                mcp["merge_granted_scopes"] = None
                job.local.pop("auto_merge_newly_enabled", None)
        if has_merge_method:
            mcp["merge_method"] = merge_method
            job.local["merge_method"] = merge_method

        mcp["updated_at"] = now
        events = mcp.setdefault("events", [])
        events.append({
            "time": now,
            "event": "steered",
            "summary": "Steering update applied via MCP",
        })
        if len(events) > 50:
            del events[:-50]
        job.save_local()
        self.emit("mcp_job_steered", assignment=job.key, job_id=job.mcp_id)
        return True, None

    def _apply_inbox_cancel(self, cmd: dict, effective_scopes: set[str]) -> tuple[bool, str | None]:
        if "jobs:steer" not in effective_scopes:
            return False, "missing required scope: jobs:steer"
        job = self._find_mcp_job(cmd["job_id"])
        if job is None:
            return False, f"unknown job_id: {cmd['job_id']}"
        self._check_mcp_repo(job.meta["target_repo"], cmd.get("session_repos"), "target")
        if self._is_terminal(job):
            if job.meta.get("status") in {"cancelled", "canceled"}:
                return True, None
            return False, f"job is already terminal ({job.meta.get('status')})"

        now = _now()
        reason = cmd["payload"].get("reason")
        mcp = job.record["mcp"]
        mcp["auto_merge"] = False
        mcp["merge_session_id"] = None
        mcp["merge_granted_scopes"] = None
        job.local["auto_merge"] = False
        job.local.pop("auto_merge_newly_enabled", None)
        mcp["updated_at"] = now
        events = mcp.setdefault("events", [])
        events.append({
            "time": now,
            "event": "cancelled",
            "summary": reason.strip() if isinstance(reason, str) and reason.strip() else "Cancelled via MCP",
        })
        if len(events) > 50:
            del events[:-50]
        fields: dict = {"status": "cancelled", "implementation_status": "cancelled"}
        if isinstance(reason, str) and reason.strip():
            fields["blocker"] = reason.strip()
        job.update(**fields)
        self.emit("mcp_job_cancelled", assignment=job.key, job_id=job.mcp_id)
        return True, None

    def is_auto_merge_disarmed(self, job: Job) -> bool:
        """Return True if auto_merge is disabled on the job (in memory or on disk) or a pending disarm steer exists."""
        if not job.is_mcp:
            return True
        mcp = job.record.get("mcp") if isinstance(job.record.get("mcp"), dict) else {}
        if not bool(job.local.get("auto_merge", mcp.get("auto_merge", False))):
            return True
        disk = self._record(job.key)
        disk_mcp = disk.get("mcp") if isinstance(disk.get("mcp"), dict) else {}
        disk_local = disk.get("local") if isinstance(disk.get("local"), dict) else {}
        if disk and not bool(disk_local.get("auto_merge", disk_mcp.get("auto_merge", False))):
            return True
        if job.mcp_id and self.inbox.has_pending_control(job.mcp_id)["disable_auto_merge"]:
            return True
        return False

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

    def next_job(self, manual: Path | None = None, eligible=lambda job: True, *, inbox_only: bool = False):
        if manual is not None:
            return self._manual(Path(manual), eligible)
        self.ingest_inbox()
        mcp_jobs = sorted(self._mcp_jobs(), key=self._sort)
        for job in mcp_jobs:
            if self._mcp_actionable(job) and not job.technical_failure and eligible(job):
                return job
        mcp_retries = sorted(
            (job for job in mcp_jobs if self._mcp_actionable(job) and job.technical_failure and self._retry_due(job)),
            key=lambda job: job.technical_failure["retry_at"],
        )
        if inbox_only or not self.url:
            return next((job for job in mcp_retries if eligible(job)), None)
        with self._git() as git:
            for _ in range(5):
                jobs = sorted(self._queued(git), key=self._sort)
                for job in jobs:
                    if self._runnable(job) and not job.technical_failure and eligible(job):
                        return job
                for job in jobs:
                    if self._ready(job) and self._manual_can_transfer(job) and eligible(job):
                        if self._claim(git, job):
                            if self._runnable(job):
                                return job
                            continue
                        break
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
            job.record["manual"]["meta"] = job.meta
            job.save_local()
            return
        with self._git() as git:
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
                        implementation_status="reviewing" if meta["work_type"] == REVIEW else "planning",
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

    def _manual_jobs(self):
        for path in sorted(self.records.glob("*.json")):
            if not re.fullmatch(r"[0-9a-f]{64}", path.stem):
                continue
            record = self._record(path.stem)
            manual = record.get("manual")
            if manual:
                yield Job(self, path.stem, manual["meta"], manual["body"], record=record)

    @staticmethod
    def _retry_due(job):
        return not job.technical_failure or job.local.get("pending") or time() >= job.technical_failure["retry_at"]

    def monitor_jobs(self, *, mcp_only: bool = False):
        self.ingest_inbox()
        urgent_mcp: list[Job] = []
        regular_mcp: list[Job] = []
        for job in sorted(self._mcp_jobs(), key=self._sort):
            if not self._monitorable(job) or not self._owned(job):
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
                    for job in sorted(queued, key=self._sort):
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
