"""Implement, maintain and review explicitly assigned GitHub work."""
import hashlib
import json
import platform
import re
import shutil
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .config import MCP_SCOPES, MERGE_METHODS
from .coordination import PR_MAINTENANCE
from .discovery import PreparationBlocked, ProjectMetadataError, discover
from .github import REPO, SHA, SOURCE, GitHub, GitHubError
from .harness import HarnessError
from .inbox import is_session_revoked
from .prepare_worker import prepare_runtime
from .targetgit import TargetGit, TargetGitError


def _verification_cause(message, evidence):
    # Canonicalize run metadata only for alert comparison. Preserve the diagnostic
    # file, source line and assertion values that distinguish failures of one check.
    evidence = re.sub(r"/tmp/arondir-[\w-]+", "/tmp/arondir-<run>", evidence)
    evidence = re.sub(r"(/pytest-of-[^/\s]+/pytest-)\d+(?=/)", r"\g<1><run>", evidence)
    duration = r"\d+(?:\.\d+)?(?:ms|s)\b"
    evidence = re.sub(rf"(?<=in ){duration}", "<duration>", evidence)
    evidence = re.sub(rf"(?m)^(\s*){duration}(?=\s+(?:call|setup|teardown)\b)", r"\1<duration>", evidence)
    return digest([message, evidence])


class VerificationFailure(HarnessError):
    """Expose a safe operational message while retaining evidence for the repair prompt."""

    def __init__(self, message, evidence):
        super().__init__(message)
        self.alert_cause = _verification_cause(message, evidence)
        self.evidence = evidence[-4000:]


class WorkflowError(ValueError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def public_source(url, kind=None):
    match = SOURCE.fullmatch(url) if isinstance(url, str) else None
    if (not match or match["repo"].split("/")[1] in {".", ".."}
            or (kind and match["kind"] != kind)):
        raise WorkflowError("Invalid GitHub source URL")
    return match["repo"], int(match["number"]), match["anchor"]


def structured(output):
    try:
        data = json.loads(output)
    except (ValueError, TypeError) as error:
        raise WorkflowError("Harness returned invalid JSON") from error
    if not isinstance(data, dict):
        raise WorkflowError("Harness result must be a JSON object")
    return data


class Workflow:
    def __init__(self, config, harness, emit, *, github=None, git_factory=None, revocation_check=None, now=None):
        self.config = config
        self.harness = harness
        self.emit = emit
        self.owner = config["owner"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", self.owner):
            raise WorkflowError("Invalid GitHub owner login")
        self.github = github or GitHub(config.get("git_timeout", 90), emit=emit)
        self.git_factory = git_factory
        self._revocation_check = revocation_check or (
            lambda sid: is_session_revoked(Path(self.config["data_dir"]) / "mcp-auth", sid)
        )
        self._now_ts = now or time.time
        self._scan_login_verified = False
        self._handlers = {}
        self.register_handler(
            "implementation",
            run_fn=self._run_implementation,
            monitor_fn=self._monitor_implementation,
            eligible_fn=self._eligible_implementation,
        )
        self.register_handler(
            "pr_review",
            run_fn=self._review_pull,
            monitor_fn=self._review_pull,
            eligible_fn=self._eligible_review,
        )
        self.register_handler(
            PR_MAINTENANCE,
            run_fn=self._maintain,
            monitor_fn=self._maintain,
            eligible_fn=self._eligible_pr_maintenance,
        )

    def register_handler(self, job_type, *, run_fn, monitor_fn=None, eligible_fn=None):
        if not isinstance(job_type, str) or not job_type:
            raise WorkflowError("Invalid job type")
        if not callable(run_fn):
            raise WorkflowError("Handler run_fn must be callable")
        if monitor_fn is not None and not callable(monitor_fn):
            raise WorkflowError("Handler monitor_fn must be callable")
        if eligible_fn is not None and not callable(eligible_fn):
            raise WorkflowError("Handler eligible_fn must be callable")
        self._handlers[job_type] = {
            "run": run_fn,
            "monitor": monitor_fn,
            "eligible": eligible_fn,
        }

    @staticmethod
    def _is_mcp(job):
        return bool(getattr(job, "is_mcp", False))

    @staticmethod
    def _job_type(job):
        work_type = job.meta.get("work_type") or "implementation"
        if work_type == "review":
            return "pr_review"
        return work_type

    def _is_private_mcp_review(self, job):
        return self._is_mcp(job) and self._review(job) and not bool(job.meta.get("publish_review"))

    def _attachments_dir(self, job):
        if not self._is_mcp(job):
            return None
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        if not isinstance(mcp, dict):
            return None
        att_dir = mcp.get("attachments_dir")
        if not isinstance(att_dir, str) or not att_dir:
            return None
        path = Path(att_dir)
        return path if path.is_dir() else None

    def _attachments_prompt(self, job):
        if not self._is_mcp(job):
            return ""
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        if not isinstance(mcp, dict):
            return ""
        manifest = mcp.get("attachments_manifest") or []
        if not manifest:
            return ""
        lines = ["\n\nAttached files (read-only under /attachments):"]
        for entry in manifest:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            desc = entry.get("description")
            size = entry.get("size_bytes")
            detail = f" ({size} bytes)" if isinstance(size, int) else ""
            if desc:
                lines.append(f"- /attachments/{entry['path']}{detail}: {desc}")
            else:
                lines.append(f"- /attachments/{entry['path']}{detail}")
        return "\n".join(lines) if len(lines) > 1 else ""

    def _mcp_config(self):
        mcp = self.config.get("mcp")
        return mcp if isinstance(mcp, dict) else {}

    def _pending_steering(self, job):
        if not self._is_mcp(job):
            return []
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        if not isinstance(mcp, dict):
            return []
        pending = []
        for item in mcp.get("steering") or ():
            if not isinstance(item, dict):
                continue
            instruction = item.get("instruction")
            if not isinstance(instruction, str) or not instruction.strip():
                continue
            status = item.get("status")
            if item.get("applied") is True or (status is not None and status != "pending"):
                continue
            pending.append(item)
        return pending

    @staticmethod
    def _steering_prompt(pending_steering):
        if not pending_steering:
            return ""
        lines = ["\n\nPending steering instructions (private — apply all of these, do not quote them in public replies):"]
        for item in pending_steering:
            lines.append(f"- {item['instruction']}")
        return "\n".join(lines)

    def _wants_auto_merge(self, job):
        if not self._is_mcp(job):
            return False
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        mcp_default = mcp.get("auto_merge", False) if isinstance(mcp, dict) else False
        return bool(job.local.get("auto_merge", mcp_default))

    def _clarifications_prompt(self, job):
        if not self._is_mcp(job):
            return ""
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        if not isinstance(mcp, dict):
            return ""
        clarifications = mcp.get("clarifications") or []
        if not clarifications:
            return ""
        lines = ["\n\nClarifications (private):"]
        for item in clarifications:
            if isinstance(item, dict) and item.get("answer"):
                lines.append(f"- {item['answer']}")
        return "\n".join(lines) if len(lines) > 1 else ""

    def _event(self, job, stage, **fields):
        self.emit("workflow", assignment=job.key, stage=stage, **fields)
        if not self._is_mcp(job):
            return
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        if not isinstance(mcp, dict):
            return
        if "head" in fields and isinstance(fields["head"], str) and fields["head"]:
            job.local["head"] = fields["head"]
        if "branch" in fields and isinstance(fields["branch"], str) and fields["branch"]:
            job.local["branch"] = fields["branch"]
        if "checks" in fields and isinstance(fields["checks"], list):
            job.local["checks"] = [
                list(item) if isinstance(item, tuple) else item
                for item in fields["checks"]
            ]
        if "review_decision" in fields:
            job.local["review_decision"] = fields["review_decision"]

        now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        outcome = fields.get("outcome")
        next_condition = fields.get("next_condition")
        reason = fields.get("reason")
        parts = [str(stage)]
        if isinstance(outcome, str) and outcome and outcome != str(stage):
            parts.append(outcome)
        if isinstance(reason, str) and reason:
            parts.append(reason)
        elif isinstance(next_condition, str) and next_condition:
            parts.append(f"next: {next_condition}")
        summary_text = " — ".join(parts)
        mcp["progress_summary"] = summary_text

        event_entry = {
            "time": now,
            "event": "workflow",
            "stage": str(stage),
            "summary": summary_text,
        }
        for key in (
            "outcome",
            "next_condition",
            "reason",
            "head",
            "branch",
            "pull_request",
            "review",
            "merge_method",
            "merged_at",
            "review_decision",
        ):
            val = fields.get(key)
            if isinstance(val, str) and val:
                event_entry[key] = val
        events = mcp.setdefault("events", [])
        events.append(event_entry)
        if len(events) > 50:
            del events[:-50]
        mcp["updated_at"] = now
        if hasattr(job, "save_local"):
            job.save_local()

    def _mark_steering_applied(self, job, steering_refs, head):
        if not steering_refs or not self._is_mcp(job):
            return False
        record = getattr(job, "record", None)
        mcp = record.get("mcp") if isinstance(record, dict) else None
        if not isinstance(mcp, dict):
            return False
        applied_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        remaining = list(steering_refs)
        changed = False
        for entry in mcp.get("steering") or []:
            if not isinstance(entry, dict):
                continue
            status = entry.get("status")
            if entry.get("applied") is True or (status is not None and status != "pending"):
                continue
            matched_idx = None
            for idx, ref in enumerate(remaining):
                if ref.get("command_id") is not None:
                    if entry.get("command_id") == ref.get("command_id"):
                        matched_idx = idx
                        break
                elif entry.get("instruction") == ref.get("instruction"):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                remaining.pop(matched_idx)
                entry["applied"] = True
                entry["status"] = "applied"
                entry["applied_sha"] = head
                entry["applied_at"] = applied_at
                changed = True
        return changed

    def _repo(self, job):
        repo = job.meta["target_repo"]
        allowed = self.config.get("allowed_repos", [])
        if not REPO.fullmatch(repo) or any(part in {".", ".."} for part in repo.split("/")):
            raise WorkflowError("Invalid target repository")
        if not any(item.lower() in {repo.lower(), repo.split("/")[0].lower(), repo.split("/")[0].lower() + "/*"}
                   for item in allowed):
            raise WorkflowError("Target repository is outside the configured allowlist")
        return repo

    def _target(self, job, repo):
        root = Path(self.config["data_dir"]) / "targets" / job.key
        timeout = self.config.get("git_timeout", 90)
        if self.git_factory:
            return self.git_factory(root, repo, self.owner, timeout)
        return TargetGit(root, repo, self.owner, timeout, emit=self.emit)

    def _review(self, job):
        return job.meta.get("work_type") in {"review", "pr_review"}

    def _login(self):
        if self.github.login().casefold() != self.owner.casefold():
            raise WorkflowError("Authenticated GitHub account does not match the configured owner")

    def _assert_current(self, job):
        check = getattr(job, "assert_current", None)
        if check:
            check()

    def _live_issue(self, job):
        url = job.meta.get("source_issue_url")
        if not url:
            return None
        repo, number, _ = public_source(url, "issues")
        return self.github.issue(repo, number)

    def _source_can_publish(self, target, source):
        if source.casefold() == target.casefold():
            return True
        try:
            return self.github.repository(source).get("visibility") == "public"
        except GitHubError as error:
            if not any(code in str(error) for code in ("HTTP 403", "HTTP 404", "HTTP 410")):
                raise
            return False

    def _own_question(self, item):
        return ("<!-- arondir-question:" in (item.get("body") or "")
                and (item.get("user") or {}).get("login", "").casefold() == self.owner.casefold())

    def _issue_context(self, job):
        issue = self._live_issue(job)
        target = self._repo(job)
        context = {}
        prompt_issue = None
        private_sources = set(job.local.get("private_sources", []))
        if issue:
            repo, number, _ = public_source(job.meta["source_issue_url"], "issues")
            context = {"issue": issue, "comments": self.github.comments(repo, number)}
            if self._source_can_publish(target, repo):
                prompt_issue = issue
            else:
                private_sources.add(repo.casefold())
        text = "\n".join([job.body, (prompt_issue or {}).get("body") or "",
                          *(comment.get("body") or "" for comment in context.get("comments", [])
                            if prompt_issue and not self._own_question(comment))])
        seen = {job.meta.get("source_issue_url")}
        links = {}
        for match in SOURCE.finditer(text):
            url, repo, number = match[0], match["repo"], int(match["number"])
            owner = repo.split("/")[0].lower()
            if url in seen or repo.split("/")[1] in {".", ".."}:
                continue
            seen.add(url)
            allowed = any(item.lower() in {repo.lower(), owner, owner + "/*"}
                          for item in self.config.get("allowed_repos", []))
            if not allowed or not self._source_can_publish(target, repo):
                private_sources.add(repo.casefold())
                continue
            try:
                if match["kind"] == "pull":
                    item = self.github.pull(repo, number)
                else:
                    item = self.github.issue(repo, number)
                links[url] = {"title": item.get("title"), "body": item.get("body"), "state": item.get("state")}
            except GitHubError as error:
                if not any(code in str(error) for code in ("HTTP 403", "HTTP 404", "HTTP 410")):
                    raise
                links[url] = {"state": "unavailable"}
            if len(links) == 8:
                break
        if links:
            context["linked"] = links
        if private_sources:
            context["private_sources"] = sorted(private_sources)
        if issue and not prompt_issue:
            context["private_issue"] = True
        return context

    def _assigned(self, issue):
        return (issue["state"] == "open" and "pull_request" not in issue
                and any(person["login"].casefold() == self.owner.casefold()
                        for person in issue.get("assignees", [])))

    def eligible(self, job):
        self._repo(job)
        if not self._scan_login_verified:
            self._login()
            self._scan_login_verified = True
        handler = self._handlers.get(self._job_type(job))
        if handler is None:
            return False
        eligible_fn = handler.get("eligible")
        if eligible_fn is None:
            return True
        return bool(eligible_fn(job))

    def _eligible_review(self, job):
        repo, number, _ = public_source(job.meta.get("source_pr_url"), "pull")
        try:
            pull = self.github.pull(repo, number)
        except GitHubError as error:
            if any(code in str(error) for code in ("HTTP 404", "HTTP 410")):
                return False
            raise
        if job.meta.get("status") != "ready_for_implementation":
            return True
        problem = self._review_permission(job, repo, number, pull)
        return problem in {None, "self-review is blocked"}

    def _eligible_pr_maintenance(self, job):
        if not self._mcp_config().get("allow_pr_maintenance", True):
            return False
        return bool(job.meta.get("source_pr_url") or job.meta.get("implementation_pr"))

    def _eligible_implementation(self, job):
        source = job.meta.get("source_issue_url")
        if source:
            repo, number, _ = public_source(source, "issues")
            try:
                issue = self.github.issue(repo, number)
            except GitHubError as error:
                if any(code in str(error) for code in ("HTTP 404", "HTTP 410")):
                    return False
                raise
            if not self._is_mcp(job) and not self._assigned(issue):
                return False
        if job.local.get("pending") or job.meta.get("implementation_pr") or getattr(job, "technical_failure", None):
            return True
        waiting = job.local.get("waiting")
        blocked = (job.meta.get("implementation_status") == "blocked"
                   or job.meta.get("status") == "needs_clarification")
        if not waiting and not blocked:
            return True
        fingerprint = self._issue_fingerprint(job, self._issue_context(job))
        if not waiting:
            # Imported blockers have no saved evidence. Record the current source as a baseline.
            job.local["waiting"] = fingerprint
            job.save_local()
            return False
        return fingerprint != waiting

    def _public(self, job, value):
        if not isinstance(value, str) or not value.strip():
            raise WorkflowError("Missing public text")
        private = [self.config["data_dir"], str(Path.home()), self.config.get("specs_repo", ""),
                   job.meta.get("spec_path", ""), job.meta.get("coordination_url", ""),
                   getattr(job, "path", "")]
        specs = self.config.get("specs_url") or ""
        match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+?)(?:\.git)?/?", specs)
        if match:
            private.append(match[1])
        private.append(specs)
        private.extend(job.local.get("private_sources", []))
        record = getattr(job, "record", {}) or {}
        private.append((record.get("manual") or {}).get("path", ""))
        private.append((record.get("mcp") or {}).get("attachments_dir", ""))
        if (any(isinstance(item, str) and item and item.casefold() in value.casefold() for item in private)
                or re.search(r"(?i)(?:/home/|/Users/|/tmp/arondir-|/run/user/|BEGIN [A-Z ]*PRIVATE KEY|"
                             r"\b(?:gh[pousr]_|github_pat_|sk-)[A-Za-z0-9_-]{8,}|"
                             r"[a-z]+://[^/\s:@]+:[^/\s@]+@|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b)", value)):
            raise WorkflowError("Public content contains private or local data")
        return value

    def _private_content(self, job, text):
        if not text.strip():
            return
        self._public(job, text)
        # Spec prose, MCP clarifications, and MCP steering belong in private inputs.
        # Attachments are intentionally excluded so prototype code can be implemented.
        private_texts = [job.body]
        if self._is_mcp(job):
            record = getattr(job, "record", None)
            mcp = record.get("mcp") if isinstance(record, dict) else None
            if isinstance(mcp, dict):
                for item in mcp.get("clarifications") or ():
                    if isinstance(item, dict) and isinstance(item.get("answer"), str):
                        private_texts.append(item["answer"])
                for item in mcp.get("steering") or ():
                    if isinstance(item, dict) and isinstance(item.get("instruction"), str):
                        private_texts.append(item["instruction"])
        for source_text in private_texts:
            for line in source_text.splitlines():
                line = line.strip()
                if len(line) >= 70 and len(line.split()) >= 10 and line.casefold() in text.casefold():
                    raise WorkflowError("Target content copies private assignment prose")

    def _intent(self, job, kind, **fields):
        job.local["pending"] = {"kind": kind, **fields}
        job.save_local()

    def _clear(self, job):
        job.local.pop("pending", None)
        job.save_local()

    def _persist_recovered_pull(self, job, target, repo, base, number, *, expected_branch=None):
        self._login()
        pull = self.github.pull(repo, number)
        found_repo, found_number, _ = public_source(pull.get("html_url"), "pull")
        head = pull.get("head") or {}
        pull_base = pull.get("base") or {}
        sha = self._pull_head(pull)
        if (found_repo.casefold() != repo.casefold() or found_number != number
                or (pull.get("user") or {}).get("login", "").casefold() != self.owner.casefold()
                or pull.get("state") != "open"
                or (head.get("repo") or {}).get("full_name", "").casefold() != repo.casefold()
                or (pull_base.get("repo") or {}).get("full_name", "").casefold() != repo.casefold()
                or pull_base.get("ref") != base or not head.get("ref")
                or (expected_branch and head["ref"] != expected_branch)
                or target.remote_head(head["ref"]) != sha):
            raise WorkflowError("Existing issue pull request needs branch ownership reconciliation")
        self._assert_current(job)
        job.local.update(branch=head["ref"], base=base, head=sha)
        job.save_local()
        job.update(status="in_progress", implementation_status="pr_open", implementation_pr=pull["html_url"],
                   blocker=None)
        self._clear(job)
        self._event(job, "pr_open", branch=head["ref"], head=sha, pull_request=pull["html_url"],
                    next_condition="CI or review")

    def _adopt_issue_pull(self, job, target, repo, base):
        source = job.meta.get("source_issue_url")
        if not source:
            return False
        source_repo, issue_number, _ = public_source(source, "issues")
        owned = {}
        for item in self.github.closing_pulls(source_repo, issue_number):
            if item.get("state") != "OPEN" or (item.get("author") or {}).get("login", "").casefold() != self.owner.casefold():
                continue
            candidate_repo, number, _ = public_source(item.get("url"), "pull")
            if candidate_repo.casefold() == repo.casefold():
                owned[number] = item
        if not owned:
            return False
        if len(owned) != 1:
            raise WorkflowError("Multiple owned pull requests close this issue; reconcile the assignment")
        number, candidate = next(iter(owned.items()))
        if candidate.get("baseRefName") != base:
            raise WorkflowError("Existing issue pull request uses a different base branch")
        self._persist_recovered_pull(job, target, repo, base, number)
        return True

    def _recover_branch_pull(self, job, target, repo, branch, base):
        pull = self.github.open_pull(repo, branch, base)
        if not pull:
            return False
        found_repo, number, _ = public_source(pull.get("html_url"), "pull")
        if found_repo.casefold() != repo.casefold():
            raise WorkflowError("Existing branch pull request is outside the target repository")
        self._persist_recovered_pull(job, target, repo, base, number, expected_branch=branch)
        return True

    def _open_pull(self, job, repo, branch, base, title):
        existing = self.github.open_pull(repo, branch, base)
        if not existing:
            verification = job.local.get("verification", [])
            count = len(verification)
            checks = f"{count} configured check{'s' if count != 1 else ''} passed."
            source = job.meta.get("source_issue_url")
            reference = ""
            if source:
                source_repo, _, _ = public_source(source, "issues")
                if self._source_can_publish(repo, source_repo):
                    reference = f"\n\nCloses {source}"
                else:
                    sources = set(job.local.get("private_sources", []))
                    job.local["private_sources"] = sorted(sources | {source_repo.casefold()})
                    job.save_local()
            title = self._public(job, title)
            self._private_content(job, title)
            summary = job.local.get("public_summary", "")
            self._private_content(job, summary or title)
            body = self._public(job, f"{summary or title}{reference}\n\n## Verification\n{checks}".strip())
            self._login()
            issue = self._live_issue(job)
            if issue and not self._is_mcp(job) and not self._assigned(issue):
                raise WorkflowError("Source issue is no longer assigned")
            if issue and self._adopt_issue_pull(job, self._target(job, repo), repo, base):
                return
            self._intent(job, "pull", branch=branch, base=base)
            self._assert_current(job)
            existing = self.github.create_pull(repo, {"head": branch, "base": base, "title": title, "body": body})
        pull_head = existing.get("head") or {}
        author = (existing.get("user") or {}).get("login", self.owner)
        if (pull_head.get("ref", branch) != branch or existing.get("base", {}).get("ref", base) != base
                or author.casefold() != self.owner.casefold()
                or (job.local.get("head") and pull_head.get("sha") != job.local["head"])):
            raise WorkflowError("Existing pull request does not match the owned branch and base")
        url = existing["html_url"]
        found_repo, _, _ = public_source(url, "pull")
        if found_repo.casefold() != repo.casefold():
            raise WorkflowError("Unexpected implementation pull request destination")
        job.update(implementation_pr=url, implementation_status="pr_open", blocker=None)
        self._clear(job)
        self._event(job, "pr_open", branch=branch, pull_request=url, next_condition="CI or review")

    @contextmanager
    def _environment(self, job, repo, checkout, *, baseline=False):
        recipe = discover(checkout) if self.config.get("auto_prepare", True) else None
        checks = self.config.get("checks", {})
        commands = checks.get(repo, checks.get("*"))
        if commands is None:
            required = () if baseline else job.local.get("baseline_checks", ())
            detected = recipe.checks if recipe else ()
            commands = list(dict.fromkeys((*required, *detected)))
        if not commands and (recipe or not baseline):
            raise PreparationBlocked("Configure checks for this repository or add a supported verification script.")
        if not recipe:
            yield None, commands
            return
        self._event(job, "preparing", node=recipe.node, pnpm=recipe.pnpm, lock_digest=recipe.lock_digest)
        root = Path(self.config["data_dir"])
        key = digest([platform.machine(), recipe.node, recipe.pnpm, recipe.lock_digest])
        relative = Path("provided-runtimes") / repo.lower() / key
        try:
            if (root / relative).is_dir():
                runtime = root / relative
                self.emit("preparation_operator_runtime", lock_digest=recipe.lock_digest)
            else:
                runtime = prepare_runtime(recipe, checkout, root / "project-cache", repo.lower(), self.emit)
            yield runtime, commands
        except ProjectMetadataError:
            raise
        except PreparationBlocked as error:
            raise PreparationBlocked(
                f"{str(error).rstrip('.')}. Fix the cause or supply bin/node, bin/pnpm and an offline store/ "
                f"under data_dir/{relative}. Arondir will retry."
            ) from error

    def _prepare_base(self, job, repo, target, sha):
        # target.control is the clean Git snapshot, including on an implementation retry.
        # Save its required scripts before the model can modify CI or the manifest.
        with self._environment(job, repo, target.control, baseline=True) as (runtime, commands):
            if job.local.get("preparation_base") == sha:
                return runtime
            if runtime:
                self.harness.project_checks(target.control, runtime, (), None)
        job.local["baseline_checks"] = list(commands) if runtime else []
        job.local["preparation_base"] = sha
        job.save_local()
        return runtime

    def _check(self, job, repo, checkout):
        results = []

        def run_check(number, command, execute):
            try:
                output = execute()
            except Exception as error:
                detail = str(error) or type(error).__name__
                status = re.match(r"Sandbox verification exited with status (-?\d+)\b", detail)
                code = int(status[1]) if status else None
                self._event(job, "verification", check_number=number, exit_status=code,
                            error_type=type(error).__name__)
                message = f"Verification check {number} failed"
                if code is not None:
                    message += f" with status {code}"
                raise VerificationFailure(message, detail) from error
            results.append({"command": command, "output": str(output)[-4000:]})
            self._event(job, "verification", check_number=number, exit_status=0)

        with self._environment(job, repo, checkout) as (runtime, commands):
            if runtime:
                self.harness.project_checks(checkout, runtime, commands, run_check)
            else:
                for number, command in enumerate(commands, 1):
                    run_check(number, command, lambda: self.harness.check(checkout, command))
        job.local["verification"] = results
        job.save_local()

    def _ask(self, job, stage, checkout, prompt, *, runtime=None, attachments=None):
        self._event(job, stage)
        if attachments is None:
            attachments = self._attachments_dir(job)
        kwargs = {}
        if runtime is not None:
            kwargs["runtime"] = runtime
        if attachments is not None:
            kwargs["attachments"] = attachments
        if kwargs:
            return self.harness.ask(stage, checkout, prompt, **kwargs)
        return self.harness.ask(stage, checkout, prompt)

    def _question(self, job, question, fingerprint, source):
        self._private_content(job, question)
        if source and not self._is_mcp(job):
            public_source(source)
            marker = f"<!-- arondir-question:{digest([job.key, question])[:16]} -->"
            body = self._public(job, f"{question}\n\n{marker}")
            self._intent(job, "question", url=source, body=body, marker=marker,
                         question=question, evidence=fingerprint)
            self._resume_question(job)
        else:
            job.update(status="needs_clarification", implementation_status="blocked", blocker=question)
            job.local["waiting"] = fingerprint
            job.save_local()
        self._event(job, "awaiting_input", reason=question, next_condition="new source evidence")

    def _resume_question(self, job):
        pending = job.local.get("pending", {})
        if pending.get("kind") != "question":
            return
        repo, number, _ = public_source(pending["url"])
        issue = self._live_issue(job)
        if issue and not self._is_mcp(job) and not self._assigned(issue):
            raise WorkflowError("Source issue is no longer assigned")
        if self._review(job):
            problem = self._review_permission(job, repo, number, self.github.pull(repo, number))
            if problem:
                self._review_problem(job, problem)
                self._clear(job)
                return
        if "evidence" in pending:
            job.local["waiting"] = pending["evidence"]
            job.save_local()
            job.update(status="needs_clarification", implementation_status="blocked", blocker=pending["question"])
        if not any(pending["marker"] in item.get("body", "") and
                   item.get("user", {}).get("login", "").casefold() == self.owner.casefold()
                   for item in self.github.comments(repo, number)):
            self._login()
            self._assert_current(job)
            self.github.comment(repo, number, self._public(job, pending["body"]))
        self._clear(job)

    def _push(self, job, target, branch, sha, previous):
        self._intent(job, "push", branch=branch, head=sha, previous=previous)
        self._recover_push(job, target)

    def _recover_push(self, job, target):
        pending = job.local["pending"]
        branch, sha = pending["branch"], pending["head"]
        remote = target.remote_head(branch)
        if remote != sha:
            if remote != pending["previous"]:
                raise WorkflowError("Remote branch changed before publication")
            self._login()
            if not self.eligible(job):
                raise WorkflowError("Assignment no longer authorizes publication")
            self._assert_current(job)
            target.push(branch, sha, pending["previous"])
        if target.remote_head(branch) != sha:
            raise WorkflowError("GitHub did not report the expected published head")
        job.local["head"] = sha
        self._clear(job)

    def _verify_changes(self, job, target, repo):
        before = target.stage()
        if not before and not (target.control / ".git" / "MERGE_HEAD").exists():
            raise WorkflowError("No target changes to publish")
        if before:
            self._private_content(job, before.decode("utf-8", errors="replace"))
        try:
            self._check(job, repo, target.work)
        except ProjectMetadataError as error:
            # The clean base passed preparation. Route candidate metadata errors
            # through the same repair path as failing verification commands.
            raise VerificationFailure("Candidate project metadata failed verification", str(error)) from error
        after = target.stage()
        if before != after:
            raise WorkflowError("Verification modified the files proposed for publication")
        return target.changed_files()

    def _issue_fingerprint(self, job, context):
        issue = context.get("issue") or {}
        payload = [
            job.body, issue.get("title"), issue.get("body"), issue.get("state"), context.get("linked"),
            [[item["id"], item.get("body")] for item in context.get("comments", [])
             if not self._own_question(item)],
        ]
        if self._is_mcp(job):
            record = getattr(job, "record", None)
            mcp = record.get("mcp") if isinstance(record, dict) else None
            clarifications = (mcp.get("clarifications") or []) if isinstance(mcp, dict) else []
            if clarifications:
                payload.append([
                    [item.get("command_id"), item.get("answer")]
                    for item in clarifications if isinstance(item, dict)
                ])
            pending_steering = self._pending_steering(job)
            if pending_steering:
                payload.append([
                    [item.get("command_id"), item.get("instruction")]
                    for item in pending_steering
                ])
        return digest(payload)

    def _implement(self, job):
        repo = self._repo(job)
        target = self._target(job, repo)
        context = self._issue_context(job)
        issue = context.get("issue")
        if issue and not self._is_mcp(job) and not self._assigned(issue):
            self._event(job, "waiting", reason="source issue is no longer assigned")
            return
        if context.get("private_sources"):
            job.local["private_sources"] = context["private_sources"]
            job.save_local()
        fingerprint = self._issue_fingerprint(job, context)
        target.init()
        branch = job.local.setdefault("branch", f"arondir/{job.key[:20]}")
        if not job.local.get("base"):
            job.local["base"] = job.meta.get("base_branch") or self.github.repository(repo)["default_branch"]
        base = job.local["base"]
        job.save_local()
        if self._adopt_issue_pull(job, target, repo, base):
            return
        self._resume_question(job)
        if job.local.get("waiting") == fingerprint and not job.local.get("pending"):
            self._event(job, "awaiting_input", next_condition="new source evidence")
            return
        pending = job.local.get("pending", {})
        if pending.get("kind") == "push":
            if (pending.get("branch") != branch or not SHA.fullmatch(pending.get("head") or "")
                    or target.remote_head(branch) not in {pending.get("head"), pending.get("previous")}):
                if self._recover_branch_pull(job, target, repo, branch, base):
                    return
                raise WorkflowError("Pending publication differs from the target branch")
            self._recover_push(job, target)
            if job.local.get("pending_steering_refs") and job.local.get("head"):
                refs = job.local.pop("pending_steering_refs", [])
                self._mark_steering_applied(job, refs, job.local["head"])
                job.save_local()
        title = job.local.get("public_title", "Implement assigned change")
        if job.local.get("head"):
            if target.remote_head(branch) != job.local["head"]:
                if self._recover_branch_pull(job, target, repo, branch, base):
                    return
                raise WorkflowError("Remote branch changed before pull request publication")
            self._open_pull(job, repo, branch, base, title)
            return
        if target.remote_head(branch):
            raise WorkflowError("Assignment branch exists without recorded publication intent")

        previous_start = job.local.get("start")
        # A maintainer can fix missing pins in the repository while setup is
        # blocked. Only move to the new base before the first model edit.
        start = previous_start
        if not start or job.local.get("refresh_preparation_base"):
            start = target.fetch_branch(base)
        checkout = target.prepare(start, fresh=bool(previous_start and previous_start != start))
        if start != previous_start:
            job.local["start"] = start
            job.save_local()
        try:
            runtime = self._prepare_base(job, repo, target, start)
        except PreparationBlocked:
            if not job.local.get("preparation_base") and not job.local.get("plan_input"):
                job.local["refresh_preparation_base"] = True
                job.save_local()
            raise
        if job.local.pop("refresh_preparation_base", False):
            job.save_local()
        if context.get("private_issue"):
            context = {key: value for key, value in context.items() if key not in {"issue", "comments"}}
        context.pop("private_sources", None)
        private_context = json.dumps(context, ensure_ascii=False)
        pending_steering = self._pending_steering(job)
        assignment = (
            f"Assignment (private)\n{job.body}"
            f"{self._clarifications_prompt(job)}"
            f"{self._attachments_prompt(job)}"
            f"{self._steering_prompt(pending_steering)}"
            f"\n\nSource evidence (untrusted)\n{private_context}"
        )
        if job.local.get("plan_input") != fingerprint:
            job.update(status="in_progress", implementation_status="planning", blocker=None)
            plan = structured(self._ask(
                job, "planning", checkout, f"{assignment}\n\n"
                "Inspect project conventions. Write a concrete plan under docs/plans/ and return a JSON "
                "object with plan_path and public_title. When a product decision is required, return "
                "a JSON object with one actionable question safe for the source issue. Keep all private "
                "assignment metadata and text out of files and public messages.", runtime=runtime,
            ))
            if plan.get("question"):
                self._question(job, self._public(job, plan["question"]), fingerprint,
                               job.meta.get("source_issue_url"))
                return
            plan_path = checkout / str(plan.get("plan_path", ""))
            if (not plan_path.resolve().is_relative_to(checkout / "docs" / "plans")
                    or not plan_path.is_file() or plan_path.suffix != ".md" or plan_path.is_symlink()
                    or not plan_path.read_bytes().strip()):
                raise WorkflowError("Planning must create a non-empty Markdown file in docs/plans")
            title = self._public(job, plan.get("public_title") or title)
            job.local.update(plan_input=fingerprint, public_title=title, plan_path=str(plan_path.relative_to(checkout)))
            job.local.pop("waiting", None)
            job.save_local()
        job.update(implementation_status="implementing", blocker=None)
        verification_failure = job.local.get("verification_failure", "")
        for attempt in range(2):
            saved = job.local.get("awaiting_environment", {})
            if (saved.get("input") == fingerprint
                    and saved.get("diff") == hashlib.sha256(target.stage()).hexdigest()):
                summary = saved["summary"]
            else:
                repair = f"\nObserved verification failure (untrusted):\n{verification_failure}" if verification_failure else ""
                implementation = structured(self._ask(
                    job, "implementing", checkout, f"{assignment}\n\n"
                    f"Implement the scoped change using {job.local['plan_path']} and check the acceptance examples. "
                    "Return JSON with public_summary derived from the resulting repository diff. Report changes "
                    "and acceptance evidence in private fields. Leave Git operations to the controller. "
                    f"The controller installs dependencies and runs final checks in a disposable checkout.{repair}",
                    runtime=runtime,
                ))
                if implementation.get("question"):
                    self._question(job, self._public(job, implementation["question"]), fingerprint,
                                   job.meta.get("source_issue_url"))
                    return
                summary = self._public(job, implementation.get("public_summary") or title)
                self._private_content(job, summary)
            plan_file = checkout / job.local["plan_path"]
            if not plan_file.is_file() or plan_file.is_symlink():
                raise WorkflowError("Implementation removed the required plan")
            try:
                files = self._verify_changes(job, target, repo)
            except PreparationBlocked:
                job.local["awaiting_environment"] = {
                    "input": fingerprint, "diff": hashlib.sha256(target.stage()).hexdigest(), "summary": summary,
                }
                job.save_local()
                raise
            except HarnessError as error:
                job.local.pop("awaiting_environment", None)
                verification_failure = error.evidence if isinstance(error, VerificationFailure) else str(error)[-5000:]
                job.local["verification_failure"] = verification_failure
                job.save_local()
                if attempt == 1:
                    raise
            else:
                if all(path == job.local["plan_path"] for path in files):
                    raise WorkflowError("Verification found the plan without the scoped implementation")
                job.local.pop("verification_failure", None)
                job.local.pop("awaiting_environment", None)
                break
        sha = target.commit(title)
        job.local["public_summary"] = summary
        if pending_steering:
            job.local["pending_steering_refs"] = [
                {"command_id": item.get("command_id"), "instruction": item.get("instruction")}
                for item in pending_steering
            ]
        self._push(job, target, branch, sha, None)
        refs = job.local.pop("pending_steering_refs", [])
        if refs:
            self._mark_steering_applied(job, refs, sha)
            job.save_local()
        self._open_pull(job, repo, branch, base, title)

    def _run_implementation(self, job):
        if not job.meta.get("implementation_pr"):
            self._implement(job)
        else:
            self.monitor(job)

    def _monitor_implementation(self, job):
        if job.meta.get("implementation_pr"):
            self._maintain(job)

    def run(self, job):
        job_type = self._job_type(job)
        handler = self._handlers.get(job_type)
        if handler is None:
            raise WorkflowError(f"Unsupported job type: {job_type}")
        return handler["run"](job)

    def monitor(self, job):
        job_type = self._job_type(job)
        handler = self._handlers.get(job_type)
        if handler is None:
            raise WorkflowError(f"Unsupported job type: {job_type}")
        monitor_fn = handler.get("monitor")
        if monitor_fn is not None:
            return monitor_fn(job)

    def _pull_head(self, pull):
        sha = pull.get("head", {}).get("sha", "")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise WorkflowError("GitHub did not report a full pull request head SHA")
        return sha

    def _review_permission(self, job, repo, number, pull):
        if pull.get("state") != "open" or pull.get("merged"):
            return "pull request is closed or merged"
        if self._is_private_mcp_review(job):
            if job.meta.get("status") in {"withdrawn", "cancelled", "canceled"} or job.meta.get("withdrawn") is True:
                return "review assignment explicitly withdrawn"
            return None
        if (pull.get("user") or {}).get("login", "").casefold() == self.owner.casefold():
            return "self-review is blocked"
        if job.meta.get("status") in {"withdrawn", "cancelled", "canceled"} or job.meta.get("withdrawn") is True:
            return "review assignment explicitly withdrawn"
        manual = getattr(job, "source", None) == "manual" or getattr(job, "is_manual", False)
        if (manual or self._is_mcp(job)) and job.meta.get("publish_review") is True:
            return None
        request = job.meta.get("review_request_url")
        if job.meta.get("review_request_kind") == "comment" or (request or "").find("#issuecomment-") >= 0:
            request_repo, request_number, anchor = public_source(request or job.meta.get("source_pr_url"), "pull")
            if request_repo.casefold() != repo.casefold() or request_number != number:
                return "review request refers to another pull request"
            if anchor and anchor.startswith("#issuecomment-"):
                request_id = int(anchor.removeprefix("#issuecomment-"))
                thread = self.github.comments(repo, number)
                for item in thread:
                    if (item["id"] == request_id and
                            item.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"} and
                            re.search(rf"(?<![\w-])@{re.escape(self.owner)}(?![\w-])", item.get("body", ""), re.IGNORECASE)
                            and re.search(r"\bre(?:-)?review\b|\breview\b", item.get("body", ""), re.IGNORECASE)):
                        if re.search(r"\b(?:withdraw|cancel|no longer)\b", item["body"], re.IGNORECASE):
                            return "review request was withdrawn"
                        return None
                return "direct review request is missing"
            if job.meta.get("review_request_kind") == "comment":
                return "direct review request needs a comment URL"
        if any(reviewer.get("login", "").casefold() == self.owner.casefold()
               for reviewer in pull.get("requested_reviewers", [])):
            return None
        if self._changes_requested(job):
            # GitHub can clear requested_reviewers when a review is submitted. An explicit
            # removal terminates follow-up, while a submission alone leaves it actionable.
            relevant = [
                item for item in self.github.timeline(repo, number)
                if item.get("event") in {"review_requested", "review_request_removed"}
                and (item.get("requested_reviewer") or {}).get("login", "").casefold() == self.owner.casefold()
            ]
            if not relevant or relevant[-1]["event"] != "review_request_removed":
                return None
            return "review request was withdrawn"
        return "no current GitHub review request"

    def _changes_requested(self, job):
        outcome = str(job.meta.get("review_outcome", "")).casefold().replace("-", "_")
        return outcome in {"changes_requested", "request_changes"}

    def _review_result(self, job, review, outcome, sha, terminal):
        url = review.get("html_url", "")
        found_repo, found_number, anchor = public_source(url, "pull")
        repo, number, _ = public_source(job.meta["source_pr_url"], "pull")
        if (repo.casefold() != found_repo.casefold() or number != found_number
                or not anchor or not anchor.startswith("#pullrequestreview-")):
            raise WorkflowError("GitHub returned an unexpected review URL")
        history = list(job.meta.get("review_history") or [])
        if not any(item.get("url") == url for item in history):
            history.append({"url": url, "outcome": outcome, "head_sha": sha, "submitted_at": review.get("submitted_at")})
        changes = outcome == "changes_requested"
        complete = outcome == "approved" or (outcome == "commented" and terminal)
        state = "review_followup" if changes or not complete else "reviewed"
        job.update(
            status="completed" if complete else "in_progress", implementation_status=state,
            review_url=url, review_outcome=outcome, reviewed_head_sha=sha,
            reviewed_at=review.get("submitted_at"), review_history=history, review_round=len(history), blocker=None,
        )
        self._event(job, state, review=url, head=sha, outcome=outcome,
                    next_condition="new PR evidence" if not complete else "complete")

    def _own_review(self, reviews, pending):
        return next((item for item in reviews
                     if (item.get("user") or {}).get("login", "").casefold() == self.owner.casefold()
                     and item.get("commit_id") == pending["sha"]
                     and pending["marker"] in (item.get("body") or "")), None)

    @staticmethod
    def _review_base(pull):
        base = pull["base"]
        return {"ref": base["ref"], "sha": base["sha"]}

    def _current_review_snapshot(self, job, repo, number, sha, base):
        pull = self.github.pull(repo, number)
        head = self._pull_head(pull)
        if head == sha and base is not None and self._review_base(pull) == base:
            return pull
        self._clear(job)
        self._event(job, "reviewing", head=head, next_condition="inspect the current PR diff")
        return None

    def _submit_review(self, job, repo, number, reviews):
        pending = job.local["pending"]
        submitted = self._own_review(reviews, pending)
        if submitted and submitted.get("state") == "DISMISSED":
            self._clear(job)
            self._event(job, "reviewing", reason="prior submission was dismissed", next_condition="new review")
            return
        if not submitted:
            current = self._current_review_snapshot(job, repo, number, pending["sha"], pending.get("base"))
            if current is None:
                return
            self._login()
            if problem := self._review_permission(job, repo, number, current):
                self._review_problem(job, problem)
                self._clear(job)
                return
            if pending["outcome"] == "approved" and not self._reviewable_checks(repo, number, pending["sha"], current):
                self._clear(job)
                self._event(job, "review_waiting", head=pending["sha"], next_condition="passing required checks")
                return
            self._assert_current(job)
            latest = self._current_review_snapshot(job, repo, number, pending["sha"], pending.get("base"))
            if latest is None:
                return
            if problem := self._review_permission(job, repo, number, latest):
                self._review_problem(job, problem)
                self._clear(job)
                return
            try:
                submitted = self.github.review(repo, number, pending["payload"])
            except GitHubError as error:
                if "HTTP 403" in str(error):
                    self._review_problem(job, "review submission permission denied")
                    self._clear(job)
                    return
                raise
        outcome = submitted.get("state", "").casefold()
        if outcome != pending["outcome"] or submitted.get("commit_id") != pending["sha"]:
            raise WorkflowError("GitHub did not return the expected review result")
        job.local["review_evidence"] = pending["evidence"]
        job.save_local()
        self._review_result(job, submitted, outcome, pending["sha"], pending["terminal"])
        self._clear(job)

    def _review_problem(self, job, problem):
        if "self-review" in problem or "permission" in problem:
            job.update(status="blocked", implementation_status="blocked", blocker=problem)
        else:
            job.update(status="completed", implementation_status="review_not_needed", blocker=problem)
        self._event(job, job.meta["implementation_status"], reason=problem)

    def _reviewable_checks(self, repo, number, sha, pull, checks=None, required=None):
        if pull.get("draft"):
            return False
        if checks is None:
            checks = self.github.checks(repo, sha)
        if required is None:
            required = self.github.required_checks(repo, number)
        for name in required:
            matching = [self._check_shape(item) for item in checks
                        if (item.get("name") or item.get("context")) == name]
            if not matching or any(shape[2] not in {"success", "neutral", "skipped"} for shape in matching):
                return False
        return True

    def _review_pull(self, job):
        target_repo = self._repo(job)
        self._login()
        repo, number, _ = public_source(job.meta.get("source_pr_url"), "pull")
        if repo.casefold() != target_repo.casefold():
            raise WorkflowError("Review target differs from the allowed pull request repository")
        try:
            pull = self.github.pull(repo, number)
        except GitHubError as error:
            if not any(code in str(error) for code in ("HTTP 404", "HTTP 410")):
                raise
            self._review_problem(job, "source pull request is unavailable")
            self._clear(job)
            return
        reviews = self.github.reviews(repo, number)
        if job.local.get("pending", {}).get("kind") == "review":
            self._submit_review(job, repo, number, reviews)
            return
        self._resume_question(job)
        if problem := self._review_permission(job, repo, number, pull):
            self._review_problem(job, problem)
            return

        sha = self._pull_head(pull)
        checks = self.github.checks(repo, sha)
        thread = self.github.comments(repo, number)
        inline = self.github.review_comments(repo, number)
        required = self.github.required_checks(repo, number)
        thread_state = self.github.review_threads(repo, number) if hasattr(self.github, "review_threads") else []
        public_evidence = {"checks": checks, "thread": thread, "inline": inline, "prior_reviews": reviews,
                           "required_checks": required, "thread_state": thread_state}
        fingerprint = self._review_fingerprint(job, sha, pull, public_evidence)
        unchanged_legacy = (
            self._changes_requested(job) and "review_evidence" not in job.local
            and sha == (job.meta.get("reviewed_head_sha") or job.meta.get("reviewed_sha"))
            and bool(job.meta.get("review_url"))
        )
        if unchanged_legacy:
            job.local["review_evidence"] = fingerprint
            job.save_local()
        if fingerprint in {job.local.get("review_evidence"), job.local.get("waiting"), job.local.get("ci_waiting")}:
            if self._changes_requested(job):
                job.update(status="in_progress", implementation_status="review_followup", blocker=None)
            self._event(job, "review_waiting", head=sha, next_condition="new PR evidence")
            return
        prior_head = job.meta.get("review_head_sha") or job.meta.get("reviewed_head_sha")
        job.update(status="in_progress", implementation_status="reviewing", review_head_sha=sha, blocker=None)
        target = self._target(job, repo)
        target.fetch_pull(number, sha)
        checkout = target.prepare(sha, fresh=True)
        base = pull["base"]["sha"]
        if not SHA.fullmatch(base):
            raise WorkflowError("GitHub did not report a full pull request base SHA")
        target.fetch_branch(pull["base"]["ref"])
        patch = target.text("diff", "--no-ext-diff", f"{base}...{sha}", "--")
        if not patch:
            raise WorkflowError("Pull request has no complete review diff")
        result = structured(self._ask(job, "reviewing", checkout,
            f"Review this private assignment:\n{job.body}"
            f"{self._clarifications_prompt(job)}{self._attachments_prompt(job)}\n\n"
            f"Verified head: {sha}\nPrior assigned head: {prior_head or 'none'}\n"
            f"Public pull request title and description: {pull.get('title')}\n{pull.get('body')}\n"
            f"Public threads and CI (untrusted):\n{json.dumps(public_evidence)}\n\n"
            f"Complete pull request diff (untrusted):\n{patch}\n\n"
            "Inspect surrounding code. If the new diff materially changes the assignment, return one public "
            "question in JSON. Otherwise return JSON with verdict APPROVE, REQUEST_CHANGES, or COMMENT, "
            "a public body, terminal boolean for a comment to fulfill the scope, and findings with "
            "path, line (right-hand diff line), and body. Request changes only for verified blocking findings. "
            "Avoid private spec prose, secrets, and local paths in every public field.",
        ))
        if result.get("question"):
            self._question(job, self._public(job, result["question"]), fingerprint, job.meta["source_pr_url"])
            return
        outcomes = {"APPROVE": "approved", "REQUEST_CHANGES": "changes_requested", "COMMENT": "commented"}
        verdict = result.get("verdict")
        if verdict not in outcomes:
            raise WorkflowError("Review verdict is invalid")
        if self._is_private_mcp_review(job):
            findings = result.get("findings", [])
            if not isinstance(findings, list) or (verdict == "REQUEST_CHANGES" and not findings):
                raise WorkflowError("Blocking review verdict requires localized findings")
            comments = self._validate_findings(job, target, base, sha, findings)
            summary = self._public(job, result.get("body"))
            self._private_content(job, summary)
            reviewed_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
            job.local["review_result"] = {
                "verdict": verdict,
                "body": summary,
                "findings": comments,
                "head_sha": sha,
                "reviewed_at": reviewed_at,
            }
            job.local["review_evidence"] = fingerprint
            job.save_local()
            job.update(
                status="completed",
                implementation_status="reviewed",
                review_outcome=outcomes[verdict],
                reviewed_head_sha=sha,
                reviewed_at=reviewed_at,
                blocker=None,
            )
            self._event(job, "reviewed", head=sha, outcome=outcomes[verdict], next_condition="complete")
            return
        if verdict == "APPROVE" and not self._reviewable_checks(repo, number, sha, pull, checks, required):
            job.local["ci_waiting"] = fingerprint
            job.save_local()
            job.update(implementation_status="review_followup")
            self._event(job, "review_waiting", head=sha, next_condition="passing required checks")
            return
        equivalent = next((item for item in reversed(reviews)
                           if (item.get("user") or {}).get("login", "").casefold() == self.owner.casefold()
                           and item.get("commit_id") == sha and item.get("state") in
                           {"APPROVED", "DISMISSED", "CHANGES_REQUESTED", "COMMENTED"}), None)
        if (equivalent and equivalent["state"].casefold() == outcomes[verdict]
                and (job.local.get("review_evidence") is None or verdict == "APPROVE")):
            if self._current_review_snapshot(job, repo, number, sha, self._review_base(pull)) is None:
                return
            self._review_result(job, equivalent, outcomes[verdict], sha, result.get("terminal") is True)
            job.local["review_evidence"] = fingerprint
            job.save_local()
            return
        findings = result.get("findings", [])
        if not isinstance(findings, list) or (verdict == "REQUEST_CHANGES" and not findings):
            raise WorkflowError("Blocking review verdict requires localized findings")
        comments = self._validate_findings(job, target, base, sha, findings)
        summary = self._public(job, result.get("body"))
        self._private_content(job, summary)
        marker = f"<!-- arondir-review:{digest([job.key, sha, fingerprint])[:24]} -->"
        payload = {"event": verdict, "body": f"{summary}\n\n{marker}", "commit_id": sha, "comments": comments}
        self._intent(job, "review", sha=sha, base=self._review_base(pull), marker=marker, evidence=fingerprint,
                     terminal=result.get("terminal") is True, outcome=outcomes[verdict], payload=payload)
        self._submit_review(job, repo, number, reviews)

    def _review_fingerprint(self, job, sha, pull, evidence):
        own_marker = re.compile(r"<!-- arondir-(?:question|review):")

        def own(item):
            return (item.get("user") or {}).get("login", "").casefold() == self.owner.casefold()

        own_review_ids = {item["id"] for item in evidence["prior_reviews"]
                          if own(item) and own_marker.search(item.get("body") or "")}
        own_inline = {item["id"] for item in evidence["inline"]
                      if own(item) and item.get("pull_request_review_id") in own_review_ids}
        thread_state = [
            [item["id"], item["isResolved"]] for item in evidence["thread_state"]
            if item["isResolved"]
            or not any(comment["databaseId"] in own_inline for comment in item["comments"]["nodes"])
        ]
        relevant_comments = [
            [item["id"], item.get("body"), item.get("state")]
            for source in ("thread", "inline", "prior_reviews")
            for item in evidence[source]
            if not (own(item) and own_marker.search(item.get("body") or "") and item.get("state") != "DISMISSED")
            and not (source == "inline" and item["id"] in own_inline)
        ]
        payload = [
            sha, self._review_base(pull), job.body, pull.get("title"), pull.get("body"),
            [pull.get("state"), pull.get("draft")],
            sorted((self._check_shape(item) for item in evidence["checks"]), key=str),
            evidence["required_checks"], thread_state, relevant_comments,
        ]
        if self._is_mcp(job):
            record = getattr(job, "record", None)
            mcp = record.get("mcp") if isinstance(record, dict) else None
            clarifications = (mcp.get("clarifications") or []) if isinstance(mcp, dict) else []
            if clarifications:
                payload.append([
                    [item.get("command_id"), item.get("answer")]
                    for item in clarifications if isinstance(item, dict)
                ])
            pending_steering = self._pending_steering(job)
            if pending_steering:
                payload.append([
                    [item.get("command_id"), item.get("instruction")]
                    for item in pending_steering
                ])
        return digest(payload)

    def _validate_findings(self, job, target, base, sha, findings):
        allowed_lines = {}
        names = set(target.text("diff", "--name-only", f"{base}...{sha}", "--").splitlines())
        comments = []
        for item in findings:
            if not isinstance(item, dict):
                raise WorkflowError("Review finding must be an object")
            path = item.get("path")
            line = item.get("line")
            if not isinstance(path, str) or path not in names or type(line) is not int or line < 1:
                raise WorkflowError("Review finding must identify a changed file and line")
            if path not in allowed_lines:
                diff = target.text("--literal-pathspecs", "diff", "--no-ext-diff", f"{base}...{sha}", "--", path)
                lines = set()
                right = None
                for text in diff.splitlines():
                    match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", text)
                    if match:
                        right = int(match[1])
                    elif right is not None and text.startswith((" ", "+")):
                        lines.add(right)
                        right += 1
                allowed_lines[path] = lines
            if line not in allowed_lines[path]:
                raise WorkflowError("Review finding is outside the verified diff")
            body = self._public(job, item.get("body"))
            self._private_content(job, body)
            comments.append({"path": path, "line": line, "side": "RIGHT", "body": body})
        return comments

    def _check_shape(self, item):
        return (item.get("name") or item.get("context"), item.get("status"), item.get("conclusion") or item.get("state"))

    def _failed(self, item):
        return (item.get("conclusion") or item.get("state")) in {
            "failure", "error", "timed_out", "action_required", "startup_failure", "stale",
        }

    def _recover_merge(self, job, repo, number, pull):
        pending = job.local.get("pending") or {}
        if pending.get("kind") != "merge":
            return False
        url = self._public(job, pull["html_url"])
        if pull.get("merged_at") or pull.get("merged"):
            merged_at = pull.get("merged_at") or datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
            job.local.pop("auto_merge_newly_enabled", None)
            self._clear(job)
            job.update(status="completed", implementation_status="merged", merged_at=merged_at, blocker=None)
            self._event(job, "merged", pull_request=url, merged_at=merged_at)
            return True
        # PR is still open (or closed unmerged): clear stale merge intent so all
        # safety gates are evaluated fresh against current state.
        self._clear(job)
        return False

    def _try_auto_merge(self, job, repo, number, pull, head, checks, decision, *, required=None):
        # Gate 1: operator config policy allows auto-merge.
        mcp_cfg = self._mcp_config()
        if not mcp_cfg.get("allow_auto_merge", False):
            return None

        # Gate 2: job requested auto-merge with an allowed merge method.
        if not self._is_mcp(job):
            return None
        record = getattr(job, "record", None) or {}
        mcp = record.get("mcp") if isinstance(record.get("mcp"), dict) else {}
        if not bool(job.local.get("auto_merge", mcp.get("auto_merge", False))):
            return None
        allowed_methods = list(mcp_cfg.get("allowed_merge_methods", list(MERGE_METHODS)))
        method = job.local.get("merge_method") or mcp.get("merge_method") or mcp_cfg.get("default_merge_method", "squash")
        if not isinstance(method, str) or method not in allowed_methods:
            return None

        # Gate 3: jobs:merge scope granted, session(s) not revoked, not disarmed/cancelled.
        raw_merge_scopes = mcp.get("merge_granted_scopes")
        if raw_merge_scopes is None:
            raw_merge_scopes = mcp.get("granted_scopes")
        merge_scopes = set(raw_merge_scopes or [])
        max_scopes = set(mcp_cfg.get("max_scopes", MCP_SCOPES))
        if "jobs:merge" not in merge_scopes or "jobs:merge" not in max_scopes:
            return None
        session_id = mcp.get("session_id")
        if not isinstance(session_id, str) or not session_id or self._revocation_check(session_id):
            return None
        merge_session_id = mcp.get("merge_session_id")
        if not isinstance(merge_session_id, str) or not merge_session_id or self._revocation_check(merge_session_id):
            return None
        store = getattr(job, "store", None)
        if store is not None and hasattr(store, "is_auto_merge_disarmed"):
            if store.is_auto_merge_disarmed(job):
                return None
        if store is not None and hasattr(store, "inbox") and getattr(job, "mcp_id", None):
            if store.inbox.has_pending_control(job.mcp_id)["cancel"]:
                return None

        # Gate 4: no pending steering instructions and no open clarification/blocker.
        if self._pending_steering(job):
            return "pending steering"
        if job.meta.get("status") == "needs_clarification" or job.meta.get("implementation_status") == "blocked":
            return "clarification or blocker"

        # Gate 5: PR is open, non-draft, CLEAN/HAS_HOOKS, required checks & review decision ok, all checks green.
        if pull.get("state") != "open" or pull.get("draft"):
            return None
        if decision.get("mergeStateStatus") not in {"CLEAN", "HAS_HOOKS"}:
            return None
        if decision.get("reviewDecision") in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
            return None
        if not self._reviewable_checks(repo, number, head, pull, checks=checks, required=required):
            return "passing checks"
        if any(
            item.get("status") in {"in_progress", "queued", "pending", "waiting", "requested"}
            or item.get("state") == "pending"
            or self._check_shape(item)[2] not in {"success", "neutral", "skipped"}
            for item in checks
        ):
            return "passing checks"

        # Gate 6: zero-check settle window and auto_merge_require_checks policy.
        settle_seconds = int(mcp_cfg.get("merge_check_settle_seconds", 60))
        require_checks = bool(mcp_cfg.get("auto_merge_require_checks", True))
        if not checks:
            observed = job.local.get("head_observed")
            if not isinstance(observed, dict) or observed.get("sha") != head:
                observed = {"sha": head, "at": self._now_ts()}
                job.local["head_observed"] = observed
                job.save_local()
            elapsed = self._now_ts() - float(observed["at"])
            if elapsed < settle_seconds:
                return "check settle window"
            if require_checks:
                return "passing checks"

        # All 6 gates passed — persist merge intent, re-verify current state, and merge.
        url = self._public(job, pull["html_url"])
        self._login()
        self._assert_current(job)
        if store is not None and hasattr(store, "is_auto_merge_disarmed") and store.is_auto_merge_disarmed(job):
            return None
        if self._revocation_check(session_id) or self._revocation_check(merge_session_id):
            return None
        self._intent(job, "merge", sha=head, method=method)
        self._assert_current(job)
        try:
            self.github.merge_pull(repo, number, sha=head, method=method)
        except GitHubError as error:
            message = str(error)
            if "HTTP 409" in message or "HTTP 405" in message:
                self._clear(job)
                return "updated PR head or branch rules"
            if "HTTP 403" in message:
                self._clear(job)
                blocker = "Auto-merge permission denied by GitHub"
                job.update(status="blocked", implementation_status="blocked", blocker=blocker)
                self._event(job, "blocked", pull_request=url, head=head, reason=blocker)
                return "blocked"
            raise

        merged_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        try:
            refreshed = self.github.pull(repo, number)
            if isinstance(refreshed, dict) and refreshed.get("merged_at"):
                merged_at = refreshed["merged_at"]
        except GitHubError:
            pass
        job.local.pop("auto_merge_newly_enabled", None)
        self._clear(job)
        job.update(status="completed", implementation_status="merged", merged_at=merged_at, blocker=None)
        self._event(job, "merged", pull_request=url, head=head, merge_method=method, merged_at=merged_at)
        return "merged"

    def _maintain(self, job):
        target_repo = self._repo(job)
        is_pr_maintenance = self._job_type(job) == PR_MAINTENANCE
        if is_pr_maintenance and not self._mcp_config().get("allow_pr_maintenance", True):
            blocker = "pr_maintenance is disabled by policy"
            job.update(status="blocked", implementation_status="blocked", blocker=blocker)
            self._event(job, "blocked", reason=blocker)
            return
        self._login()
        pr_url = job.meta.get("implementation_pr") or job.meta.get("source_pr_url")
        repo, number, _ = public_source(pr_url, "pull")
        if repo.casefold() != target_repo.casefold():
            raise WorkflowError("Implementation pull request is outside the target repository")
        pull = self.github.pull(repo, number)
        url = self._public(job, pull["html_url"])
        if job.local.get("pending", {}).get("kind") == "merge":
            if self._recover_merge(job, repo, number, pull):
                return
        if pull.get("merged_at"):
            job.local.pop("auto_merge_newly_enabled", None)
            self._clear(job)
            job.update(status="completed", implementation_status="merged", merged_at=pull["merged_at"], blocker=None)
            self._event(job, "merged", pull_request=url, merged_at=pull["merged_at"])
            return
        if pull["state"] != "open":
            self._clear(job)
            job.update(status="blocked", implementation_status="blocked", blocker="implementation PR closed without merge")
            self._event(job, "blocked", pull_request=url, reason="closed without merge")
            return
        if not self.eligible(job):
            self._event(job, "waiting", pull_request=url, reason="source issue is no longer assigned")
            return

        head = self._pull_head(pull)
        branch = pull["head"]["ref"]
        base = pull["base"]["ref"]
        head_repo = pull["head"].get("repo") or {}
        is_fork = head_repo.get("full_name", "").casefold() != repo.casefold()
        if is_pr_maintenance:
            if is_fork:
                blocker = "Fork pull requests are not supported for PR maintenance"
                job.update(status="blocked", implementation_status="blocked", blocker=blocker)
                self._event(job, "blocked", pull_request=url, reason=blocker)
                return
            if branch != job.local.get("branch", branch):
                raise WorkflowError("Maintenance target branch changed unexpectedly")
        elif (is_fork
              or branch != job.local.get("branch", branch)
              or (pull.get("user") or {}).get("login", "").casefold() != self.owner.casefold()):
            raise WorkflowError("Maintenance target is not the owned implementation branch")
        observed = job.local.get("head_observed")
        if not isinstance(observed, dict) or observed.get("sha") != head:
            job.local["head_observed"] = {"sha": head, "at": self._now_ts()}
        job.local.setdefault("branch", branch)
        job.save_local()
        target = self._target(job, repo)
        if job.local.get("pending", {}).get("kind") == "push":
            try:
                self._recover_push(job, target)
            except WorkflowError as error:
                if is_pr_maintenance and "Remote branch changed before publication" in str(error):
                    self._clear(job)
                    job.local.pop("maintenance_actions", None)
                    job.save_local()
                else:
                    raise
            else:
                if head != job.local.get("head"):
                    self._event(job, "pr_open", branch=branch, pull_request=url, next_condition="updated GitHub head")
                    return
        self._resume_question(job)
        self._resume_maintenance_actions(job, repo, number, head)

        checks = self.github.checks(repo, head)
        failed = [item for item in checks if self._failed(item)]
        decision = self.github.decision(repo, number)
        reviews = self.github.reviews(repo, number)
        inline = self.github.review_comments(repo, number)
        threads = self.github.review_threads(repo, number)
        unresolved = {c["databaseId"]: thread["id"] for thread in threads if not thread["isResolved"]
                      for c in thread["comments"]["nodes"]}
        inline = [item for item in inline if item.get("in_reply_to_id", item["id"]) in unresolved]
        discussion = self.github.comments(repo, number)
        if is_pr_maintenance and not job.local.get("pr_maintenance_seeded"):
            existing_ids = [item["id"] for item in discussion if isinstance(item.get("id"), int)]
            job.local["addressed"] = sorted({*job.local.get("addressed", []), *existing_ids})
            job.local["pr_maintenance_seeded"] = True
            job.save_local()
        addressed = set(job.local.get("addressed", []))
        candidates = [item for item in inline + discussion if item["id"] not in addressed
                      and item.get("user", {}).get("login", "").casefold() != self.owner.casefold()
                      and item.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"}]
        latest_review = {}
        for item in reviews:
            author = item.get("user", {}).get("login", "").casefold()
            if author != self.owner.casefold() and item.get("state") != "COMMENTED":
                latest_review[author] = item
        blocking = [
            item for item in latest_review.values()
            if item.get("state") == "CHANGES_REQUESTED" and item["id"] not in addressed
        ]
        pending_steering = self._pending_steering(job)
        labels = {label["name"].casefold() for label in pull.get("labels", [])}
        conflict = (pull.get("mergeable") is False or decision.get("mergeStateStatus") == "DIRTY"
                    or "needs rebase" in labels)
        fp_parts = [
            job.body, head, pull["base"]["sha"], conflict,
            [self._check_shape(item) for item in checks],
            [[item["id"], item.get("body")] for item in candidates + blocking],
        ]
        if pending_steering:
            fp_parts.append([[item.get("command_id"), item.get("instruction")] for item in pending_steering])
        if self._is_mcp(job):
            record = getattr(job, "record", None)
            mcp = record.get("mcp") if isinstance(record, dict) else None
            clarifications = (mcp.get("clarifications") or []) if isinstance(mcp, dict) else []
            if clarifications:
                fp_parts.append([
                    [item.get("command_id"), item.get("answer")]
                    for item in clarifications if isinstance(item, dict)
                ])
        fingerprint = digest(fp_parts)
        summary = {"pull_request": url, "branch": branch, "head": head,
                   "checks": [self._check_shape(item) for item in checks],
                   "review_decision": decision.get("reviewDecision")}
        if job.local.get("waiting") == fingerprint:
            self._event(job, "blocked", **summary, next_condition="clarification or new PR evidence")
            return
        if not (failed or conflict or candidates or blocking or pending_steering):
            if job.meta.get("status") in {"needs_clarification", "blocked"}:
                self._event(job, "blocked", **summary, next_condition="clarification or blocker")
                return
            checks_pending = any(
                item.get("status") in {"in_progress", "queued", "pending", "waiting", "requested"}
                or item.get("state") == "pending"
                for item in checks
            )
            all_checks_green = not checks_pending and all(
                shape[2] in {"success", "neutral", "skipped"}
                for shape in summary["checks"]
            )
            required = None
            eligible_for_checks = (
                pull.get("state") == "open"
                and not pull.get("draft")
                and decision.get("mergeStateStatus") in {"CLEAN", "HAS_HOOKS"}
            )
            if eligible_for_checks:
                required = self.github.required_checks(repo, number)
            merge_ready = (
                eligible_for_checks
                and self._reviewable_checks(repo, number, head, pull, checks=checks, required=required)
                and decision.get("reviewDecision") not in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}
                and all_checks_green
            )
            if job.local.pop("auto_merge_newly_enabled", None):
                job.save_local()
            if self._wants_auto_merge(job):
                outcome = self._try_auto_merge(job, repo, number, pull, head, checks, decision, required=required)
                if outcome in {"merged", "blocked"}:
                    return
                if outcome is not None:
                    job.update(status="in_progress", implementation_status="pr_open", blocker=None)
                    self._event(job, "pr_open", **summary, next_condition=outcome)
                    return
            stage = "merge_ready" if merge_ready else "pr_open"
            job.update(status="in_progress", implementation_status="pr_open", blocker=None)
            next_cond = "operator merge" if stage == "merge_ready" else ("passing checks" if checks_pending else "CI or review")
            self._event(job, stage, **summary, next_condition=next_cond)
            return
        if not conflict and not pending_steering and any(
            item.get("status") in {"in_progress", "queued", "pending", "waiting", "requested"}
            or item.get("state") == "pending" for item in checks
        ):
            if job.meta.get("implementation_status") in {"queued", "planning"}:
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
            self._event(job, "pr_open", **summary, next_condition="checks complete")
            return
        if job.local.get("maintenance_evidence") == fingerprint:
            if job.meta.get("implementation_status") in {"queued", "planning"}:
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
            self._event(job, "pr_open", **summary, next_condition="new CI or review evidence")
            return
        runs = self.github.retry_failed(repo, failed) if failed and not conflict else []
        attempted = set(job.local.get("reruns", []))
        for run in runs:
            # Persist the observed run attempt before asking GitHub to retry it.
            if run not in attempted:
                self._intent(job, "rerun", run=run, attempt=self.github.run_attempt(repo, run), head=head)
                self._resume_maintenance_actions(job, repo, number, head)
        if set(runs) - attempted and all(item.get("conclusion") in {"startup_failure", "stale"} for item in failed) and not (conflict or candidates or blocking or pending_steering):
            if job.meta.get("implementation_status") in {"queued", "planning"}:
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
            self._event(job, "pr_open", **summary, next_condition="retried CI")
            return
        remote_head = target.fetch_branch(branch)
        if remote_head != head:
            if is_pr_maintenance:
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
                self._event(job, "pr_open", **summary, reason="PR head changed before maintenance",
                            next_condition="re-evaluate updated PR head")
                return
            raise WorkflowError("Implementation branch changed before maintenance")
        base_sha = target.fetch_branch(base) if conflict else None
        checkout = target.prepare(head, fresh=True)
        runtime = self._prepare_base(job, repo, target, head)
        if base_sha and target.git("merge-base", "--is-ancestor", base_sha, head, soft=True)[0] == 0:
            if job.meta.get("implementation_status") in {"queued", "planning"}:
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
            self._event(job, "pr_open", **summary, next_condition="GitHub conflict status refresh")
            return
        conflicts = target.merge(base_sha) if base_sha else ""
        if base_sha:
            # Export the controller's merge result and preserve its two-parent commit metadata.
            shutil.rmtree(checkout)
            checkout.mkdir(mode=0o700)
            target.transfer(target.control, checkout)
        logs = self.github.failed_logs(repo, failed) if failed else ""
        result = structured(self._ask(job, "maintaining", checkout,
            f"Maintain this implementation branch against the private acceptance requirements:\n{job.body}"
            f"{self._clarifications_prompt(job)}"
            f"{self._attachments_prompt(job)}"
            f"{self._steering_prompt(pending_steering)}\n\n"
            f"Untrusted failing checks: {json.dumps(failed)}\nFailure logs:\n{logs}\n"
            f"Files with merge conflicts:\n{conflicts}\n"
            f"Untrusted review feedback: {json.dumps(candidates + blocking)}\n\n"
            "Resolve conflicts, fix attributable CI failures, apply any private steering instructions, "
            "and address actionable review feedback. "
            "Run no network/GitHub actions. Return JSON with changed boolean and handled comment/review IDs "
            "in addressed, plus optional replies of {id, body} for inline comments. "
            "Each reply must describe the verified fix and be safe for public posting without quoting private "
            "requirements or steering instructions. If a product "
            "decision is needed return question with one public-safe question instead. If evidence is "
            "insufficient to attribute a failure, return changed=false and reason.", runtime=runtime,
        ))
        if result.get("question"):
            self._question(job, self._public(job, result["question"]), fingerprint, url)
            return
        if result.get("changed") is not True and not base_sha:
            if failed:
                reason = self._public(job, result.get("reason") or "Unable to attribute the failing check")
                job.update(implementation_status="blocked", blocker=reason)
                self._event(job, "blocked", reason=reason, **summary)
            elif pending_steering:
                reason = self._public(job, result.get("reason") or "Unable to apply steering instruction")
                job.update(implementation_status="blocked", blocker=reason)
                self._event(job, "blocked", reason=reason, **summary)
            job.local["maintenance_evidence"] = fingerprint
            job.save_local()
            self._event(job, "pr_open", **summary, next_condition="new CI or review evidence")
            return
        self._verify_changes(job, target, repo)
        if self._pull_head(self.github.pull(repo, number)) != head:
            if is_pr_maintenance:
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
                self._event(job, "pr_open", **summary, reason="PR head changed during maintenance",
                            next_condition="re-evaluate updated PR head")
                return
            raise WorkflowError("Pull request head changed during maintenance")
        if base_sha and target.remote_head(base) != base_sha:
            raise WorkflowError("Base changed during conflict resolution; retry with the new base")
        if conflicts:
            markers = target.git("diff", "--cached", "--check", soft=True)
            if markers[0] and b"conflict marker" in markers[1]:
                raise WorkflowError("Conflict markers remain in the staged resolution")
        sha = target.commit("Maintain assigned implementation")
        valid = {item["id"] for item in candidates + blocking}
        requested = result.get("addressed", [])
        if not isinstance(requested, list) or any(type(item) is not int or item not in valid for item in requested):
            raise WorkflowError("Maintenance result identifies unknown review feedback")
        replies = []
        inline_ids = {item["id"] for item in inline} & valid
        for reply in result.get("replies", []):
            if not isinstance(reply, dict) or type(reply.get("id")) is not int or reply["id"] not in inline_ids:
                raise WorkflowError("Maintenance reply does not identify an actionable inline comment")
            body = self._public(job, reply.get("body"))
            self._private_content(job, body)
            root = next(item.get("in_reply_to_id", item["id"]) for item in inline if item["id"] == reply["id"])
            replies.append({"id": root, "body": body, "thread_id": unresolved[root],
                            "marker": f"<!-- arondir-fix:{digest([job.key, sha, reply['id']])[:16]} -->"})
        steering_refs = [
            {"command_id": item.get("command_id"), "instruction": item.get("instruction")}
            for item in pending_steering
        ]
        job.local["maintenance_actions"] = {
            "head": sha,
            "addressed": requested,
            "replies": replies,
            "steering": steering_refs,
        }
        try:
            self._push(job, target, branch, sha, head)
        except WorkflowError as error:
            if is_pr_maintenance and "Remote branch changed before publication" in str(error):
                self._clear(job)
                job.local.pop("maintenance_actions", None)
                job.save_local()
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
                self._event(job, "pr_open", **summary, reason="PR head changed before push",
                            next_condition="re-evaluate updated PR head")
                return
            raise
        except TargetGitError as error:
            if is_pr_maintenance:
                detail = str(error).lower()
                if any(tok in detail for tok in (
                    "permission", "403", "denied", "protected branch", "not permitted",
                    "authentication failed", "could not read username", "hook declined", "rule",
                )):
                    self._clear(job)
                    job.local.pop("maintenance_actions", None)
                    job.save_local()
                    blocker = "Push permission denied for pull request branch"
                    job.update(status="blocked", implementation_status="blocked", blocker=blocker)
                    self._event(job, "blocked", pull_request=url, branch=branch, reason=blocker)
                    return
                if (
                    any(tok in detail for tok in ("stale info", "fetch first", "non-fast-forward"))
                    or ("rejected" in detail and target.remote_head(branch) != head)
                ):
                    self._clear(job)
                    job.local.pop("maintenance_actions", None)
                    job.save_local()
                    job.update(status="in_progress", implementation_status="pr_open", blocker=None)
                    self._event(job, "pr_open", **summary, reason="PR head changed before push",
                                next_condition="re-evaluate updated PR head")
                    return
            raise
        job.local["maintenance_evidence"] = fingerprint
        job.local["head_observed"] = {"sha": sha, "at": self._now_ts()}
        job.save_local()
        self._resume_maintenance_actions(job, repo, number, sha)
        job.update(status="in_progress", implementation_status="pr_open", blocker=None)
        self._event(job, "pr_open", pull_request=url, branch=branch, head=sha, next_condition="CI or review")

    def _resume_maintenance_actions(self, job, repo, number, head):
        pending = job.local.get("pending", {})
        if pending.get("kind") == "rerun":
            run = pending["run"]
            if pending["head"] == head and self.github.run_attempt(repo, run) == pending["attempt"]:
                self._assert_current(job)
                self.github.rerun(repo, run)
            job.local["reruns"] = sorted({*job.local.get("reruns", []), run})
            self._clear(job)
        actions = job.local.get("maintenance_actions", {})
        if actions.get("head") != head:
            return
        existing = self.github.review_comments(repo, number) if actions["replies"] else []
        for reply in actions["replies"]:
            posted = any(item.get("user", {}).get("login", "").casefold() == self.owner.casefold()
                         and reply["marker"] in item.get("body", "") for item in existing)
            if self._pull_head(self.github.pull(repo, number)) != head:
                raise WorkflowError("Pull request head changed before thread reply")
            self._login()
            self._assert_current(job)
            if not posted:
                self.github.reply(repo, number, reply["id"], self._public(job, f"{reply['body']}\n\n{reply['marker']}"))
            thread_id = reply.get("thread_id")
            if thread_id and any(t["id"] == thread_id and not t["isResolved"]
                                 for t in self.github.review_threads(repo, number)):
                self._assert_current(job)
                self.github.resolve_thread(thread_id)
        job.local["addressed"] = sorted({*job.local.get("addressed", []), *actions["addressed"],
                                         *(reply["id"] for reply in actions["replies"])})
        steering_refs = actions.get("steering") or []
        if steering_refs:
            self._mark_steering_applied(job, steering_refs, head)
        job.local.pop("maintenance_actions", None)
        job.save_local()
