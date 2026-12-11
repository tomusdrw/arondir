"""Implement, maintain and review explicitly assigned GitHub work."""
import hashlib
import json
import platform
import re
import shutil
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .autoresearch_store import JOB_ID_RE, is_cancelled, parse_experiment_log, read_state, write_state
from .coordination import AUTORESEARCH
from .discovery import PreparationBlocked, ProjectMetadataError, discover
from .github import REPO, SHA, SOURCE, GitHub, GitHubError
from .harness import HarnessError
from .pi_harness import PiHarness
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
    def __init__(self, config, harness, emit, *, github=None, git_factory=None, pi_harness=None):
        self.config = config
        self.harness = harness
        self.emit = emit
        self.owner = config["owner"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", self.owner):
            raise WorkflowError("Invalid GitHub owner login")
        self.github = github or GitHub(config.get("git_timeout", 90), emit=emit)
        self.git_factory = git_factory
        self.pi_harness = pi_harness
        self._scan_login_verified = False

    def _pi(self):
        if self.pi_harness is None:
            self.pi_harness = PiHarness(self.config, self.harness, self.emit)
        return self.pi_harness

    def _event(self, job, stage, **fields):
        self.emit("workflow", assignment=job.key, stage=stage, **fields)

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

    def _autoresearch_check(self, job):
        return job.meta.get("work_type") == AUTORESEARCH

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
        if self._review(job):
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
        if self._autoresearch_check(job):
            ar = self.config.get("autoresearch") or {}
            if ar.get("enabled") is False and not (
                job.local.get("pending") or job.meta.get("implementation_pr") or job.local.get("pi_started")
            ):
                return False
            if job.local.get("pending") or job.meta.get("implementation_pr") or getattr(job, "technical_failure", None):
                return True
            return job.meta.get("implementation_status") != "blocked" and job.meta.get("status") != "needs_clarification"
        source = job.meta.get("source_issue_url")
        if source:
            repo, number, _ = public_source(source, "issues")
            try:
                issue = self.github.issue(repo, number)
            except GitHubError as error:
                if any(code in str(error) for code in ("HTTP 404", "HTTP 410")):
                    return False
                raise
            if not self._assigned(issue):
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
        private.append((getattr(job, "record", {}).get("manual") or {}).get("path", ""))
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
        # Spec prose belongs in the private input. Detect copied paragraphs before publication.
        for line in job.body.splitlines():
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
            self._private_content(job, body)
            self._login()
            issue = self._live_issue(job)
            if issue and not self._assigned(issue):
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
    def _recipe_runtime(self, job, repo, checkout, recipe):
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
            yield runtime
        except ProjectMetadataError:
            raise
        except PreparationBlocked as error:
            raise PreparationBlocked(
                f"{str(error).rstrip('.')}. Fix the cause or supply bin/node, bin/pnpm and an offline store/ "
                f"under data_dir/{relative}. Arondir will retry."
            ) from error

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
        with self._recipe_runtime(job, repo, checkout, recipe) as runtime:
            yield runtime, commands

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

    def _run_checks(self, job, checkout, runtime, commands):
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

        if runtime:
            self.harness.project_checks(checkout, runtime, commands, run_check)
        else:
            for number, command in enumerate(commands, 1):
                run_check(number, command, lambda command=command: self.harness.check(checkout, command))
        job.local["verification"] = results
        job.save_local()
        return results

    def _check(self, job, repo, checkout):
        with self._environment(job, repo, checkout) as (runtime, commands):
            self._run_checks(job, checkout, runtime, commands)

    def _ask(self, job, stage, checkout, prompt, *, runtime=None):
        self._event(job, stage)
        if runtime is not None:
            return self.harness.ask(stage, checkout, prompt, runtime=runtime)
        return self.harness.ask(stage, checkout, prompt)

    def _question(self, job, question, fingerprint, source):
        self._private_content(job, question)
        if source:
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
        if issue and not self._assigned(issue):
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
        return digest([job.body, issue.get("title"), issue.get("body"), issue.get("state"), context.get("linked"),
                       [[item["id"], item.get("body")] for item in context.get("comments", [])
                        if not self._own_question(item)]])

    def _implement(self, job):
        repo = self._repo(job)
        target = self._target(job, repo)
        context = self._issue_context(job)
        issue = context.get("issue")
        if issue and not self._assigned(issue):
            self._event(job, "waiting", reason="source issue is no longer assigned")
            return
        if context.get("private_sources"):
            job.local["private_sources"] = context["private_sources"]
            job.save_local()
        fingerprint = self._issue_fingerprint(job, context)
        target.init()
        branch = job.local.setdefault("branch", f"arondir/{job.key[:20]}")
        if not job.local.get("base"):
            job.local["base"] = self.github.repository(repo)["default_branch"]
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
        assignment = f"Assignment (private)\n{job.body}\n\nSource evidence (untrusted)\n{private_context}"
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
        self._push(job, target, branch, sha, None)
        self._open_pull(job, repo, branch, base, title)

    @staticmethod
    def _utc_now():
        return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    def _autoresearch_job_id(self, job):
        job_id = job.meta.get("job_id")
        if isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id):
            return job_id
        candidate = str(getattr(job, "key", ""))[:32]
        if JOB_ID_RE.fullmatch(candidate):
            return candidate
        return hashlib.sha256(str(getattr(job, "key", "")).encode("utf-8")).hexdigest()[:32]

    def _run_id(self, job):
        for candidate in (
            job.local.get("run_id"),
            getattr(self.emit, "run_id", None),
            getattr(getattr(self.emit, "trace", None), "run_id", None),
            getattr(getattr(self.emit, "__self__", None), "run_id", None),
        ):
            if isinstance(candidate, str) and candidate:
                return candidate
        return ""

    def _autoresearch_state_dirs(self):
        root = Path(self.config["data_dir"])
        return root / "autoresearch-state", root / "inbox"

    def _autoresearch_limits(self, job):
        ar = self.config.get("autoresearch") or {}
        iter_limit = int(ar.get("max_iterations_limit", 100))
        iter_default = min(int(ar.get("default_max_iterations", 25)), iter_limit)
        min_limit = int(ar.get("max_minutes_limit", 480))
        min_default = min(int(ar.get("default_max_minutes", 60)), min_limit)
        open_pr_default = bool(ar.get("default_open_pr", True))

        raw_iters = job.meta.get("max_iterations")
        if raw_iters is None:
            max_iterations = iter_default
        elif isinstance(raw_iters, bool) or not isinstance(raw_iters, int):
            raise WorkflowError("max_iterations must be a positive integer")
        else:
            max_iterations = max(1, min(raw_iters, iter_limit))

        raw_mins = job.meta.get("max_minutes")
        if raw_mins is None:
            max_minutes = min_default
        elif isinstance(raw_mins, bool) or not isinstance(raw_mins, int):
            raise WorkflowError("max_minutes must be a positive integer")
        else:
            max_minutes = max(1, min(raw_mins, min_limit))

        raw_open_pr = job.meta.get("open_pr")
        open_pr = open_pr_default if raw_open_pr is None else bool(raw_open_pr)
        return max_iterations, max_minutes, open_pr

    @staticmethod
    def _empty_autoresearch_log(default_direction=None):
        direction = default_direction if default_direction in {"lower", "higher"} else "lower"
        return {
            "experiments": [],
            "metric": {
                "name": None,
                "unit": None,
                "direction": direction,
                "baseline": None,
                "best": None,
                "delta_pct": None,
            },
            "kept_count": 0,
            "discarded_count": 0,
            "crashed_count": 0,
            "best_commit": None,
        }

    def _safe_parse_work_log(self, work_dir, *, default_direction=None):
        if not Path(work_dir).is_dir():
            return self._empty_autoresearch_log(default_direction=default_direction)
        try:
            return parse_experiment_log(work_dir, default_direction=default_direction)
        except ValueError:
            return self._empty_autoresearch_log(default_direction=default_direction)

    def _enriched_metric(self, job, log):
        raw_metric = dict((log or {}).get("metric") or {})
        return {
            "name": raw_metric.get("name") or job.meta.get("metric_name"),
            "unit": raw_metric.get("unit") or job.meta.get("metric_unit"),
            "direction": raw_metric.get("direction") or job.meta.get("metric_direction") or "lower",
            "baseline": raw_metric.get("baseline"),
            "best": raw_metric.get("best"),
            "delta_pct": raw_metric.get("delta_pct"),
        }

    @staticmethod
    def _format_metric_number(value):
        if value is None:
            return "-"
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        if isinstance(value, float):
            return f"{value:.6g}"
        return str(value)

    @staticmethod
    def _format_delta_pct(delta_pct):
        if delta_pct is None:
            return ""
        if round(delta_pct, 1) == round(delta_pct, 2):
            return f"{delta_pct:+.1f}%"
        return f"{delta_pct:+.2f}%"

    def _autoresearch_snapshot(
        self,
        job,
        job_id,
        repo,
        base_branch,
        *,
        max_iterations,
        max_minutes,
        status,
        stop_reason=None,
        started_at=None,
        finished_at=None,
        log=None,
        branch=None,
        head=None,
        pr_url=None,
        verification_summary=None,
        merged_at=None,
    ):
        raw_log = log or {}
        raw_experiments = raw_log.get("experiments") or []
        experiments = [
            {
                "index": exp.get("index"),
                "status": exp.get("status"),
                "metric": exp.get("metric"),
                "commit": exp.get("commit"),
                "description": str(exp.get("description") or "")[:500],
                "duration_ms": exp.get("duration_ms"),
                "timestamp": exp.get("timestamp"),
            }
            for exp in raw_experiments[-500:]
        ]
        snapshot = {
            "job_id": job_id,
            "repo": repo,
            "base_branch": base_branch,
            "goal_summary": " ".join((job.body or "").split())[:240],
            "status": status,
            "stop_reason": stop_reason,
            "started_at": started_at,
            "finished_at": finished_at,
            "iterations_completed": len(raw_experiments),
            "max_iterations": max_iterations,
            "max_minutes": max_minutes,
            "metric": self._enriched_metric(job, raw_log),
            "kept_count": int(raw_log.get("kept_count") or 0),
            "discarded_count": int(raw_log.get("discarded_count") or 0),
            "crashed_count": int(raw_log.get("crashed_count") or 0),
            "experiments": experiments,
            "branch": branch,
            "head": head,
            "pr_url": pr_url,
            "verification_summary": verification_summary,
            "run_id": self._run_id(job),
        }
        if merged_at is not None:
            snapshot["merged_at"] = merged_at
        return snapshot

    def _sync_autoresearch_pr_state(
        self,
        state_dir,
        job,
        job_id,
        repo,
        *,
        status,
        pr_url=None,
        head=None,
        branch=None,
        stop_reason_default=None,
        finished_at=None,
        merged_at=None,
    ):
        existing = read_state(state_dir, job_id)
        if existing is None:
            max_iterations, max_minutes, open_pr = self._autoresearch_limits(job)
            base = job.local.get("base") or job.meta.get("base_branch") or ""
            snapshot = self._autoresearch_snapshot(
                job,
                job_id,
                repo,
                base,
                max_iterations=max_iterations,
                max_minutes=max_minutes,
                status=status,
                stop_reason=job.local.get("stop_reason") or stop_reason_default,
                started_at=job.local.get("started_at"),
                finished_at=finished_at,
                branch=branch or (job.local.get("branch") if open_pr else None),
                head=head or job.local.get("head"),
                pr_url=pr_url,
                verification_summary=job.local.get("verification_summary"),
                merged_at=merged_at,
            )
        else:
            snapshot = dict(existing)
            snapshot["status"] = status
            snapshot["updated_at"] = self._utc_now()
            if pr_url is not None:
                snapshot["pr_url"] = pr_url
            if head is not None:
                snapshot["head"] = head
            if branch is not None:
                snapshot["branch"] = branch
            if stop_reason_default is not None and not snapshot.get("stop_reason"):
                snapshot["stop_reason"] = stop_reason_default
            if finished_at is not None and not snapshot.get("finished_at"):
                snapshot["finished_at"] = finished_at
            if merged_at is not None:
                snapshot["merged_at"] = merged_at
            run_id = self._run_id(job)
            if run_id:
                snapshot["run_id"] = run_id
        write_state(state_dir, job_id, snapshot)

    @contextmanager
    def _autoresearch_environment(self, job, repo, checkout, *, baseline=False):
        max_iterations, max_minutes, open_pr = self._autoresearch_limits(job)
        recipe = discover(checkout) if self.config.get("auto_prepare", True) else None
        checks = self.config.get("checks", {})
        commands = checks.get(repo, checks.get("*"))
        if commands is not None:
            commands = list(commands)
        else:
            required = () if baseline else job.local.get("baseline_checks", ())
            detected = recipe.checks if recipe else ()
            commands = list(dict.fromkeys((*required, *detected)))
            if not commands and job.meta.get("checks_cmd"):
                commands = [job.meta["checks_cmd"]]
        if open_pr and not commands:
            job_id = self._autoresearch_job_id(job)
            state_dir, _ = self._autoresearch_state_dirs()
            base = job.local.get("base") or job.meta.get("base_branch") or ""
            now = self._utc_now()
            msg = "Autoresearch with open_pr=true requires configured [checks], auto-discovered checks, or checks_cmd."
            snapshot = self._autoresearch_snapshot(
                job,
                job_id,
                repo,
                base,
                max_iterations=max_iterations,
                max_minutes=max_minutes,
                status="failed",
                stop_reason="missing_checks",
                started_at=job.local.get("started_at") or now,
                finished_at=now,
            )
            write_state(state_dir, job_id, snapshot)
            job.update(status="failed", implementation_status="failed", blocker=msg)
            raise WorkflowError(msg)
        if not recipe:
            yield None, commands
            return
        with self._recipe_runtime(job, repo, checkout, recipe) as runtime:
            yield runtime, commands

    @staticmethod
    def _autoresearch_prompt(job, max_iterations, max_minutes):
        parts = [job.body.strip()]
        hints = []
        if job.meta.get("measure_cmd"):
            hints.append(f"Measurement command: {job.meta['measure_cmd']}")
        if job.meta.get("checks_cmd"):
            hints.append(f"Correctness guardrail command (for .auto/checks.sh): {job.meta['checks_cmd']}")
        if job.meta.get("metric_name"):
            metric_hint = f"Primary metric: {job.meta['metric_name']}"
            if job.meta.get("metric_unit"):
                metric_hint += f" ({job.meta['metric_unit']})"
            if job.meta.get("metric_direction"):
                metric_hint += f", direction: {job.meta['metric_direction']} is better"
            hints.append(metric_hint)
        elif job.meta.get("metric_direction"):
            hints.append(f"Metric direction: {job.meta['metric_direction']} is better")
        hints.append(f"Budgets: max_iterations={max_iterations}, max_minutes={max_minutes}.")
        hints.append("Work inside /workspace using the local Git repository and record experiments in .auto/log.jsonl.")
        return "\n\n".join([*parts, "\n".join(hints)])

    def _autoresearch_pr_title(self, job, log):
        explicit = job.meta.get("public_title")
        if explicit:
            return " ".join(str(explicit).splitlines()).strip()
        metric = self._enriched_metric(job, log)
        name = metric.get("name")
        baseline = metric.get("baseline")
        best = metric.get("best")
        unit = metric.get("unit") or ""
        kept = int((log or {}).get("kept_count") or 0)
        if name and baseline is not None and best is not None:
            b_str = f"{self._format_metric_number(baseline)}{unit}"
            best_str = f"{self._format_metric_number(best)}{unit}"
            delta = self._format_delta_pct(metric.get("delta_pct"))
            delta_part = f", {delta}" if delta else ""
            title = f"Autoresearch: optimize {name} ({b_str} → {best_str}{delta_part})"
            return " ".join(title.split())[:250]
        return f"Autoresearch optimization ({kept} kept experiment{'s' if kept != 1 else ''})"

    def _autoresearch_pr_summary(self, job, log):
        metric = self._enriched_metric(job, log)
        experiments = (log or {}).get("experiments") or []
        kept_list = [exp for exp in experiments if exp.get("status") == "keep"]
        kept = int((log or {}).get("kept_count") or len(kept_list))
        discarded = int((log or {}).get("discarded_count") or 0)
        crashed = int((log or {}).get("crashed_count") or 0)
        unit = metric.get("unit") or ""

        lines = ["## Autoresearch Summary"]
        if metric.get("name"):
            direction = metric.get("direction") or "lower"
            lines.append(f"- **Metric:** {metric['name']} ({direction} is better)")
        baseline = metric.get("baseline")
        best = metric.get("best")
        if baseline is not None and best is not None:
            b_str = f"{self._format_metric_number(baseline)}{unit}"
            best_str = f"{self._format_metric_number(best)}{unit}"
            delta = self._format_delta_pct(metric.get("delta_pct"))
            delta_part = f" ({delta})" if delta else ""
            lines.append(f"- **Baseline → Best:** {b_str} → {best_str}{delta_part}")
        lines.append(f"- **Experiments:** {len(experiments)} run ({kept} kept, {discarded} discarded, {crashed} crashed)")

        if kept_list:
            lines.extend([
                "",
                "## Kept Experiments",
                "| # | Metric | Duration | Description |",
                "| --- | --- | --- | --- |",
            ])
            for exp in kept_list[:50]:
                idx = exp.get("index", "-")
                val = exp.get("metric")
                m_str = f"{self._format_metric_number(val)}{unit}" if val is not None else "-"
                dur = exp.get("duration_ms")
                dur_str = f"{int(round(dur))}ms" if dur is not None else "-"
                desc = " ".join(str(exp.get("description") or "-").replace("|", "\\|").split()) or "-"
                lines.append(f"| {idx} | {m_str} | {dur_str} | {desc} |")
            if len(kept_list) > 50:
                lines.append(f"\n_{len(kept_list) - 50} additional kept experiments omitted._")
        return "\n".join(lines)

    def _fail_autoresearch(self, job, save_snapshot, *, stop_reason, blocker, log=None):
        save_snapshot("failed", stop_reason=stop_reason, finished_at=self._utc_now(), log=log, branch_val=None)
        job.update(status="failed", implementation_status="failed", blocker=blocker)
        self._event(job, "failed", stop_reason=stop_reason)

    def _recover_autoresearch_publication(self, job, target, repo, branch, base, state_dir, job_id):
        pending = job.local.get("pending", {})
        if pending.get("kind") == "push":
            if (
                pending.get("branch") != branch
                or not SHA.fullmatch(pending.get("head") or "")
                or target.remote_head(branch) not in {pending.get("head"), pending.get("previous")}
            ):
                if self._recover_branch_pull(job, target, repo, branch, base):
                    self._sync_autoresearch_pr_state(
                        state_dir, job, job_id, repo, status="pr_open",
                        pr_url=job.meta.get("implementation_pr"), head=job.local.get("head"),
                        branch=job.local.get("branch"), finished_at=self._utc_now(),
                    )
                    return True
                raise WorkflowError("Pending publication differs from the target branch")
            self._recover_push(job, target)
        title = job.local.get("public_title", "Autoresearch optimization")
        if job.local.get("head"):
            if target.remote_head(branch) != job.local["head"]:
                if self._recover_branch_pull(job, target, repo, branch, base):
                    self._sync_autoresearch_pr_state(
                        state_dir, job, job_id, repo, status="pr_open",
                        pr_url=job.meta.get("implementation_pr"), head=job.local.get("head"),
                        branch=job.local.get("branch"), finished_at=self._utc_now(),
                    )
                    return True
                raise WorkflowError("Remote branch changed before pull request publication")
            self._open_pull(job, repo, branch, base, title)
            self._sync_autoresearch_pr_state(
                state_dir, job, job_id, repo, status="pr_open",
                pr_url=job.meta.get("implementation_pr"), head=job.local.get("head"),
                branch=branch, finished_at=self._utc_now(),
            )
            return True
        return False

    def _resume_interrupted_autoresearch(self, job, target, inbox_dir, job_id, save_snapshot):
        direction = job.meta.get("metric_direction")
        if is_cancelled(inbox_dir, job_id) or job.local.get("pi_stop_reason") == "cancelled":
            log = self._safe_parse_work_log(target.work, default_direction=direction)
            save_snapshot("cancelled", stop_reason="cancelled", finished_at=self._utc_now(), log=log, branch_val=None)
            job.update(status="cancelled", implementation_status="cancelled", blocker=None)
            self._event(job, "cancelled", stop_reason="cancelled", kept_count=log["kept_count"])
            return None
        if job.local.get("pi_stop_reason") == "error":
            log = self._safe_parse_work_log(target.work, default_direction=direction)
            self._fail_autoresearch(job, save_snapshot, stop_reason="error", blocker="Autoresearch failed", log=log)
            return None
        if job.local.get("start"):
            target.reset(job.local["start"])
        try:
            log = (
                parse_experiment_log(target.work, default_direction=direction)
                if target.work.is_dir()
                else self._empty_autoresearch_log(default_direction=direction)
            )
        except ValueError:
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="interrupted", blocker="Autoresearch experiment log is invalid",
            )
            return None
        best_commit = log.get("best_commit")
        if not best_commit:
            if job.local.get("pi_stop_reason") in {"completed", "max_iterations", "timeout"}:
                return log, None, job.local["pi_stop_reason"]
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="interrupted",
                blocker="Autoresearch was interrupted before keeping any improvements", log=log,
            )
            return None
        return log, best_commit, job.local.get("pi_stop_reason") or "interrupted_finalized"

    def _run_autoresearch_loop(
        self, job, target, repo, base, inbox_dir, job_id, max_iterations, max_minutes, open_pr, save_snapshot,
    ):
        previous_start = job.local.get("start")
        start = previous_start
        if not start or job.local.get("refresh_preparation_base"):
            start = target.fetch_branch(base)
        target.reset(start)
        if start != previous_start:
            job.local["start"] = start
            job.save_local()
        try:
            with self._autoresearch_environment(job, repo, target.control, baseline=True) as (runtime, base_commands):
                if (
                    runtime
                    and self.harness is not None
                    and hasattr(self.harness, "project_checks")
                    and job.local.get("preparation_base") != start
                ):
                    self.harness.project_checks(target.control, runtime, (), None)
        except PreparationBlocked:
            save_snapshot("blocked", stop_reason="preparation_blocked", branch_val=None)
            if not job.local.get("preparation_base"):
                job.local["refresh_preparation_base"] = True
                job.save_local()
            raise
        if job.local.pop("refresh_preparation_base", False):
            job.save_local()
        checks_cfg = self.config.get("checks", {})
        if runtime and checks_cfg.get(repo, checks_cfg.get("*")) is None:
            job.local["baseline_checks"] = [cmd for cmd in base_commands if cmd.startswith("pnpm ")]
        else:
            job.local["baseline_checks"] = []
        job.local["preparation_base"] = start
        if open_pr and job.meta.get("public_title"):
            try:
                checked_title = self._public(job, job.meta["public_title"])
                self._private_content(job, checked_title)
            except WorkflowError:
                self._fail_autoresearch(
                    job, save_snapshot, stop_reason="error", blocker="Public title contains private or local data",
                )
                raise
        if is_cancelled(inbox_dir, job_id):
            save_snapshot("cancelled", stop_reason="cancelled", finished_at=self._utc_now(), branch_val=None)
            job.update(status="cancelled", implementation_status="cancelled", blocker=None)
            self._event(job, "cancelled", stop_reason="cancelled", kept_count=0)
            return None
        checkout = target.prepare(start, fresh=True)
        target.init_disposable_git()
        job.local["pi_started"] = True
        job.save_local()
        job.update(status="in_progress", implementation_status="researching", blocker=None)
        save_snapshot("researching")
        self._event(job, "researching", job_id=job_id)

        direction = job.meta.get("metric_direction")
        prompt = self._autoresearch_prompt(job, max_iterations, max_minutes)
        try:
            result = self._pi().run(
                checkout,
                prompt,
                max_iterations=max_iterations,
                max_minutes=max_minutes,
                runtime=runtime,
                on_progress=lambda parsed: save_snapshot("researching", log=parsed),
                is_cancelled=lambda: is_cancelled(inbox_dir, job_id),
                default_direction=direction,
            )
        except Exception:
            log = self._safe_parse_work_log(target.work, default_direction=direction)
            self._fail_autoresearch(job, save_snapshot, stop_reason="error", blocker="Autoresearch harness failed", log=log)
            raise

        log = result.log or self._empty_autoresearch_log(default_direction=direction)
        stop_reason = result.stop_reason
        job.local["pi_stop_reason"] = stop_reason
        job.save_local()
        if stop_reason == "cancelled":
            save_snapshot("cancelled", stop_reason="cancelled", finished_at=self._utc_now(), log=log, branch_val=None)
            job.update(status="cancelled", implementation_status="cancelled", blocker=None)
            self._event(job, "cancelled", stop_reason="cancelled", kept_count=log.get("kept_count", 0))
            return None
        if stop_reason == "error":
            blocker = (result.error_detail or "Autoresearch failed").splitlines()[0][:500]
            self._fail_autoresearch(job, save_snapshot, stop_reason="error", blocker=blocker, log=log)
            return None
        return log, result.best_commit, stop_reason

    def _verify_and_publish_autoresearch(
        self, job, target, repo, branch, base, job_id, log, diff, stop_reason, save_snapshot,
    ):
        try:
            self._private_content(job, diff.decode("utf-8", errors="replace"))
        except WorkflowError:
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="error", blocker="Diff contains private or local data", log=log,
            )
            raise

        job.update(status="in_progress", implementation_status="verifying", blocker=None)
        save_snapshot("verifying", stop_reason=stop_reason, log=log)
        self._event(job, "verifying", job_id=job_id)

        try:
            with tempfile.TemporaryDirectory(prefix="arondir-verify-", dir="/tmp") as directory:
                verify_checkout = Path(directory) / "workspace"
                verify_checkout.mkdir(mode=0o700)
                target.transfer(target.control, verify_checkout)
                with self._autoresearch_environment(job, repo, verify_checkout) as (verify_runtime, verify_commands):
                    results = self._run_checks(job, verify_checkout, verify_runtime, verify_commands)
        except (HarnessError, PreparationBlocked) as error:
            blocker = (
                str(error)
                if isinstance(error, (VerificationFailure, ProjectMetadataError))
                else "Autoresearch verification failed"
            )
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="verification_failed", blocker=blocker, log=log,
            )
            return

        count = len(results)
        verification_summary = f"{count} configured check{'s' if count != 1 else ''} passed."
        try:
            title = self._public(job, self._autoresearch_pr_title(job, log))
            self._private_content(job, title)
            summary = self._public(job, self._autoresearch_pr_summary(job, log))
            self._private_content(job, summary)
        except WorkflowError:
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="error", blocker="PR content failed privacy validation", log=log,
            )
            raise

        finished_at = self._utc_now()
        job.local["public_title"] = title
        job.local["public_summary"] = summary
        job.local["stop_reason"] = stop_reason
        job.local["verification_summary"] = verification_summary
        job.save_local()
        save_snapshot(
            "verifying",
            stop_reason=stop_reason,
            finished_at=finished_at,
            log=log,
            verification_summary=verification_summary,
        )

        sha = target.commit(title)
        self._push(job, target, branch, sha, None)
        self._open_pull(job, repo, branch, base, title)
        save_snapshot(
            "pr_open",
            stop_reason=stop_reason,
            finished_at=finished_at,
            log=log,
            head=job.local.get("head"),
            pr_url=job.meta.get("implementation_pr"),
            verification_summary=verification_summary,
        )

    def _autoresearch(self, job):
        repo = self._repo(job)
        job_id = self._autoresearch_job_id(job)
        state_dir, inbox_dir = self._autoresearch_state_dirs()
        max_iterations, max_minutes, open_pr = self._autoresearch_limits(job)
        initial_base = job.local.get("base") or job.meta.get("base_branch") or ""
        base = initial_base
        branch = job.local.get("branch") or (f"arondir/autoresearch-{job_id[:12]}" if open_pr else None)
        started_at = job.local.setdefault("started_at", self._utc_now())

        def save_snapshot(
            status,
            *,
            stop_reason=None,
            finished_at=None,
            log=None,
            branch_val=...,
            head=None,
            pr_url=None,
            verification_summary=None,
        ):
            current_base = job.local.get("base") or base
            resolved_branch = (
                branch
                if (branch_val is ... and open_pr)
                else (None if branch_val is ... else branch_val)
            )
            snapshot = self._autoresearch_snapshot(
                job,
                job_id,
                repo,
                current_base,
                max_iterations=max_iterations,
                max_minutes=max_minutes,
                status=status,
                stop_reason=stop_reason,
                started_at=started_at,
                finished_at=finished_at,
                log=log,
                branch=resolved_branch,
                head=head,
                pr_url=pr_url,
                verification_summary=verification_summary,
            )
            write_state(state_dir, job_id, snapshot)

        if (
            not job.local.get("pi_started")
            and not job.local.get("head")
            and not job.meta.get("implementation_pr")
            and is_cancelled(inbox_dir, job_id)
        ):
            job.save_local()
            save_snapshot("cancelled", stop_reason="cancelled", finished_at=self._utc_now(), branch_val=None)
            job.update(status="cancelled", implementation_status="cancelled", blocker=None)
            self._event(job, "cancelled", stop_reason="cancelled", kept_count=0)
            return

        is_terminal = (
            job.meta.get("status") in {"completed", "failed", "cancelled"}
            or job.meta.get("implementation_status") in {"completed", "failed", "cancelled", "merged"}
        )
        wrote_initial = False
        if not is_terminal and read_state(state_dir, job_id) is None:
            save_snapshot("researching")
            wrote_initial = True

        target = self._target(job, repo)
        target.init()
        if open_pr:
            job.local.setdefault("branch", branch)
        if not job.local.get("base"):
            job.local["base"] = job.meta.get("base_branch") or self.github.repository(repo)["default_branch"]
        base = job.local["base"]
        job.save_local()
        if wrote_initial and base != initial_base:
            save_snapshot("researching")

        if self._recover_autoresearch_publication(job, target, repo, branch, base, state_dir, job_id):
            return
        if open_pr and not job.local.get("pi_started") and target.remote_head(branch):
            raise WorkflowError("Assignment branch exists without recorded publication intent")

        if job.local.get("pi_started"):
            outcome = self._resume_interrupted_autoresearch(job, target, inbox_dir, job_id, save_snapshot)
        else:
            outcome = self._run_autoresearch_loop(
                job, target, repo, base, inbox_dir, job_id, max_iterations, max_minutes, open_pr, save_snapshot,
            )
        if outcome is None:
            return
        log, best_commit, stop_reason = outcome

        if not best_commit:
            save_snapshot("completed", stop_reason="no_improvement", finished_at=self._utc_now(), log=log, branch_val=None)
            job.update(status="completed", implementation_status="completed", blocker=None)
            self._event(job, "completed", stop_reason="no_improvement")
            return

        try:
            target.reset_work_commit(best_commit)
            diff = target.stage_autoresearch()
        except TargetGitError:
            self._fail_autoresearch(
                job, save_snapshot, stop_reason="error",
                blocker="Failed to stage winning autoresearch commit", log=log,
            )
            raise

        if not diff:
            save_snapshot("completed", stop_reason="no_improvement", finished_at=self._utc_now(), log=log, branch_val=None)
            job.update(status="completed", implementation_status="completed", blocker=None)
            self._event(job, "completed", stop_reason="no_improvement")
            return

        if not open_pr:
            final_reason = "interrupted_finalized" if stop_reason == "interrupted_finalized" else "completed_no_pr"
            save_snapshot("completed", stop_reason=final_reason, finished_at=self._utc_now(), log=log, branch_val=None)
            job.update(status="completed", implementation_status="completed", blocker=None)
            self._event(job, "completed", stop_reason=final_reason, kept_count=log.get("kept_count", 0))
            return

        self._verify_and_publish_autoresearch(
            job, target, repo, branch, base, job_id, log, diff, stop_reason, save_snapshot,
        )

    def _monitor_autoresearch_pr(self, job):
        target_repo = self._repo(job)
        self._login()
        repo, number, _ = public_source(job.meta["implementation_pr"], "pull")
        if repo.casefold() != target_repo.casefold():
            raise WorkflowError("Implementation pull request is outside the target repository")
        pull = self.github.pull(repo, number)
        url = self._public(job, pull["html_url"])
        job_id = self._autoresearch_job_id(job)
        state_dir, _ = self._autoresearch_state_dirs()
        if pull.get("merged_at"):
            job.update(status="completed", implementation_status="merged", merged_at=pull["merged_at"], blocker=None)
            self._sync_autoresearch_pr_state(
                state_dir,
                job,
                job_id,
                repo,
                status="completed",
                pr_url=url,
                stop_reason_default="merged",
                finished_at=pull["merged_at"],
                merged_at=pull["merged_at"],
            )
            self._event(job, "merged", pull_request=url, merged_at=pull["merged_at"])
            return
        if pull["state"] != "open":
            job.update(status="blocked", implementation_status="blocked", blocker="implementation PR closed without merge")
            self._sync_autoresearch_pr_state(
                state_dir,
                job,
                job_id,
                repo,
                status="blocked",
                pr_url=url,
                stop_reason_default="pr_closed",
                finished_at=self._utc_now(),
            )
            self._event(job, "blocked", pull_request=url, reason="closed without merge")
            return
        head = self._pull_head(pull)
        branch = (pull.get("head") or {}).get("ref") or job.local.get("branch")
        job.update(status="in_progress", implementation_status="pr_open", blocker=None)
        self._sync_autoresearch_pr_state(
            state_dir,
            job,
            job_id,
            repo,
            status="pr_open",
            pr_url=url,
            head=head,
            branch=branch,
        )
        self._event(job, "pr_open", pull_request=url, branch=branch, head=head, next_condition="operator merge")

    def run(self, job):
        if self._review(job):
            self._review_pull(job)
        elif self._autoresearch_check(job):
            if job.meta.get("implementation_pr"):
                self._monitor_autoresearch_pr(job)
            else:
                self._autoresearch(job)
        elif not job.meta.get("implementation_pr"):
            self._implement(job)
        else:
            self.monitor(job)

    def monitor(self, job):
        if self._review(job):
            self._review_pull(job)
        elif self._autoresearch_check(job):
            if job.meta.get("implementation_pr"):
                self._monitor_autoresearch_pr(job)
        elif job.meta.get("implementation_pr"):
            self._maintain(job)

    def _pull_head(self, pull):
        sha = pull.get("head", {}).get("sha", "")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise WorkflowError("GitHub did not report a full pull request head SHA")
        return sha

    def _review_permission(self, job, repo, number, pull):
        if pull.get("state") != "open" or pull.get("merged"):
            return "pull request is closed or merged"
        if (pull.get("user") or {}).get("login", "").casefold() == self.owner.casefold():
            return "self-review is blocked"
        if job.meta.get("status") in {"withdrawn", "cancelled", "canceled"} or job.meta.get("withdrawn") is True:
            return "review assignment explicitly withdrawn"
        manual = getattr(job, "source", None) == "manual" or getattr(job, "is_manual", False)
        if manual and job.meta.get("publish_review") is True:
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
            f"Review this private assignment:\n{job.body}\n\n"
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
        return digest([
            sha, self._review_base(pull), job.body, pull.get("title"), pull.get("body"),
            [pull.get("state"), pull.get("draft")],
            sorted((self._check_shape(item) for item in evidence["checks"]), key=str),
            evidence["required_checks"], thread_state, relevant_comments,
        ])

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

    def _maintain(self, job):
        target_repo = self._repo(job)
        self._login()
        repo, number, _ = public_source(job.meta["implementation_pr"], "pull")
        if repo.casefold() != target_repo.casefold():
            raise WorkflowError("Implementation pull request is outside the target repository")
        pull = self.github.pull(repo, number)
        url = self._public(job, pull["html_url"])
        if pull.get("merged_at"):
            job.update(status="completed", implementation_status="merged", merged_at=pull["merged_at"], blocker=None)
            self._event(job, "merged", pull_request=url, merged_at=pull["merged_at"])
            return
        if pull["state"] != "open":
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
        if (head_repo.get("full_name", "").casefold() != repo.casefold()
                or branch != job.local.get("branch", branch)
                or pull.get("user", {}).get("login", "").casefold() != self.owner.casefold()):
            raise WorkflowError("Maintenance target is not the owned implementation branch")
        job.local.setdefault("branch", branch)
        job.save_local()
        target = self._target(job, repo)
        if job.local.get("pending", {}).get("kind") == "push":
            self._recover_push(job, target)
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
        labels = {label["name"].casefold() for label in pull.get("labels", [])}
        conflict = (pull.get("mergeable") is False or decision.get("mergeStateStatus") == "DIRTY"
                    or "needs rebase" in labels)
        fingerprint = digest([job.body, head, pull["base"]["sha"], conflict, [self._check_shape(item) for item in checks],
                              [[item["id"], item.get("body")] for item in candidates + blocking]])
        summary = {"pull_request": url, "branch": branch, "head": head,
                   "checks": [self._check_shape(item) for item in checks],
                   "review_decision": decision.get("reviewDecision")}
        if job.local.get("waiting") == fingerprint:
            self._event(job, "blocked", **summary, next_condition="clarification or new PR evidence")
            return
        if not (failed or conflict or candidates or blocking):
            stage = "merge_ready" if (decision.get("mergeStateStatus") in {"CLEAN", "HAS_HOOKS"}
                                      and self._reviewable_checks(repo, number, head, pull, checks=checks) and
                                      decision.get("reviewDecision") not in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}
                                      and all(shape[2] in {"success", "neutral", "skipped"}
                                              for shape in summary["checks"])) else "pr_open"
            job.update(status="in_progress", implementation_status="pr_open", blocker=None)
            self._event(job, stage, **summary, next_condition="operator merge" if stage == "merge_ready" else "CI or review")
            return
        if not conflict and any(item.get("status") in {"in_progress", "queued", "pending", "waiting", "requested"}
                                or item.get("state") == "pending" for item in checks):
            self._event(job, "pr_open", **summary, next_condition="checks complete")
            return
        if job.local.get("maintenance_evidence") == fingerprint:
            self._event(job, "pr_open", **summary, next_condition="new CI or review evidence")
            return
        runs = self.github.retry_failed(repo, failed) if failed and not conflict else []
        attempted = set(job.local.get("reruns", []))
        for run in runs:
            # Persist the observed run attempt before asking GitHub to retry it.
            if run not in attempted:
                self._intent(job, "rerun", run=run, attempt=self.github.run_attempt(repo, run), head=head)
                self._resume_maintenance_actions(job, repo, number, head)
        if set(runs) - attempted and all(item.get("conclusion") in {"startup_failure", "stale"} for item in failed) and not (conflict or candidates or blocking):
            self._event(job, "pr_open", **summary, next_condition="retried CI")
            return
        remote_head = target.fetch_branch(branch)
        if remote_head != head:
            raise WorkflowError("Implementation branch changed before maintenance")
        base_sha = target.fetch_branch(base) if conflict else None
        checkout = target.prepare(head, fresh=True)
        runtime = self._prepare_base(job, repo, target, head)
        if base_sha and target.git("merge-base", "--is-ancestor", base_sha, head, soft=True)[0] == 0:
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
            f"Maintain this implementation branch against the private acceptance requirements:\n{job.body}\n\n"
            f"Untrusted failing checks: {json.dumps(failed)}\nFailure logs:\n{logs}\n"
            f"Files with merge conflicts:\n{conflicts}\n"
            f"Untrusted review feedback: {json.dumps(candidates + blocking)}\n\n"
            "Resolve conflicts, fix attributable CI failures and address actionable review feedback. "
            "Run no network/GitHub actions. Return JSON with changed boolean and handled comment/review IDs "
            "in addressed, plus optional replies of {id, body} for inline comments. "
            "Each reply must describe the verified fix and be safe for public posting. If a product "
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
            job.local["maintenance_evidence"] = fingerprint
            job.save_local()
            self._event(job, "pr_open", **summary, next_condition="new CI or review evidence")
            return
        self._verify_changes(job, target, repo)
        if self._pull_head(self.github.pull(repo, number)) != head:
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
        job.local["maintenance_actions"] = {"head": sha, "addressed": requested, "replies": replies}
        job.local["maintenance_evidence"] = fingerprint
        self._push(job, target, branch, sha, head)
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
        job.local.pop("maintenance_actions", None)
        job.save_local()
