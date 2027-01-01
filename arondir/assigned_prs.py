"""Private, revocable PR maintenance assignments discovered by the full monitor."""
import time
from copy import deepcopy
from pathlib import Path
from threading import Lock

from .autoresearch_store import _atomic_write_json, _read_json_file
from .coordination import PR_MAINTENANCE
from .github import GitHubError, SOURCE
from .inbox import _repo_allowed
from .repo_backoff import (
    PERMANENT_KINDS,
    RepoBackoff,
    classify_repository_error,
    clear_repo_alert,
    context_digest,
    prune_scanner_backoff,
    unavailable_reason,
)


def _repository(pull, side):
    return (((pull.get(side) or {}).get("repo") or {}).get("full_name") or "").lower()


class AssignmentChanged(Exception):
    """Stop the current pass before a stale write reaches GitHub."""


class AssignedPull:
    """Only live GitHub discovery creates this job. Specs and MCP cannot opt into its authority."""

    source = "github_assignment"

    def __init__(self, worker, state, repo, number, *, state_lock):
        from .workflow import digest

        self.worker = worker
        self.state = state
        self._state_lock = state_lock
        self.repo = repo
        self.number = number
        self.url = f"https://github.com/{repo}/pull/{number}"
        self.key = digest([self.source, worker.owner.lower(), self.url])
        self.body = (f"Maintain pull request {self.url}. Preserve the author's intended changes. "
                     "Include a reply for each inline fix so the worker can resolve the review thread.")
        row = deepcopy(state["pulls"].get(self.url, {}))
        self.meta = {
            "status": "in_progress", "implementation_status": "pr_open", **row.get("meta", {}),
            "work_type": PR_MAINTENANCE, "target_repo": repo, "source_pr_url": self.url,
        }
        self.local = row.get("local", {})

    def save_local(self):
        # A concurrent monitor must only persist other jobs' saved checkpoints.
        with self._state_lock:
            if self.meta["status"] in {"completed", "withdrawn"}:
                if self.state["pulls"].pop(self.url, None) is None:
                    return
            else:
                self.state["pulls"][self.url] = deepcopy({"meta": self.meta, "local": self.local})
            _atomic_write_json(Path(self.worker.config["data_dir"]), "assigned-prs.json", self.state)

    def update(self, **fields):
        if all(self.meta.get(key) == value for key, value in fields.items()):
            return
        self.meta.update(fields)
        self.save_local()

    def enabled(self):
        config = self.worker.config
        return (_repo_allowed(self.repo, config.get("pr_maintenance", {}).get("auto_merge_assigned_prs", []))
                and _repo_allowed(self.repo, config["allowed_repos"])
                and config.get("mcp", {}).get("allow_pr_maintenance", True)
                and self.state["owner"] == self.worker.owner.lower())

    def _assigned(self, pull):
        return (self.enabled() and pull.get("state") == "open" and not pull.get("merged")
                and not pull.get("merged_at") and pull.get("number") == self.number
                and pull.get("html_url", "").lower() == self.url
                and type(pull.get("id")) is int
                and _repository(pull, "base") == self.repo
                and any(person.get("login", "").lower() == self.state["owner"]
                        for person in pull.get("assignees", [])))

    @staticmethod
    def _target(pull):
        return [pull["id"], pull["head"]["ref"], pull["base"]["ref"]]

    def observe(self, pull):
        """Discovery is a hint. Bind this pass to a live assignment and immutable revision."""
        if not self._assigned(pull):
            self.update(status="withdrawn", implementation_status="withdrawn")
            return "PR closed, outside its repository or no longer assigned"
        head_repo = _repository(pull, "head")
        if not head_repo:
            return "available PR head repository"
        if head_repo != self.repo:
            self.local.clear()
            self.update(status="ignored_fork", implementation_status="ignored_fork")
            return "same-repository PR"
        if pull.get("draft") is not False:
            return "PR ready for review"
        target = self._target(pull)
        if self.local.setdefault("target", target) != target:
            return "assignment to the original PR and branches"
        self.head = self.worker._pull_head(pull)
        self.base = pull["base"]["sha"]
        pending = self.local.get("pending", {})
        if (pending.get("kind") == "push" and pending["head"] != self.head
                and self.local.get("base_sha") != self.base):
            # The merge result was verified against a different base. An already
            # published push still needs normal reply and thread recovery.
            self.local.pop("pending")
            self.local.pop("maintenance_actions", None)
        self.local["base_sha"] = self.base
        return None

    def assert_current(self, *, head=None):
        if not self.enabled():
            raise AssignmentChanged("PR maintenance is no longer authorized")
        pull = self.worker.github.pull(self.repo, self.number)
        if not self._assigned(pull) or _repository(pull, "head") != self.repo:
            self.update(status="withdrawn", implementation_status="withdrawn")
            raise AssignmentChanged("PR is no longer assigned or open")
        if (pull.get("draft") is not False or self._target(pull) != self.local["target"]
                or self.worker._pull_head(pull) != (head or self.head) or pull["base"]["sha"] != self.base):
            raise AssignmentChanged("PR changed before publication")


def assigned_jobs(worker, managed_prs):
    """Discover assigned PRs under worker.lock, held through the entire monitor pass."""
    from .workflow import WorkflowError

    config = worker.config
    scoped = [repo for repo in config.get("pr_maintenance", {}).get("auto_merge_assigned_prs", [])
             if _repo_allowed(repo, config["allowed_repos"])]
    root = Path(config["data_dir"]) if config.get("data_dir") else None
    if not scoped or not config.get("mcp", {}).get("allow_pr_maintenance", True):
        prune_scanner_backoff(root, "assigned_prs", [], worker.emit)
        return
    state = _read_json_file(root / "assigned-prs.json", missing_ok=True) or {}
    state_lock = Lock()
    if state.get("owner") != worker.owner.lower():
        state = {"owner": worker.owner.lower(), "pulls": {}}
    with worker.github_task(PR_MAINTENANCE):
        try:
            worker._login()
        except (GitHubError, WorkflowError) as error:
            worker.emit("assignment_deferred", assignment="assigned-prs", reason=str(error))
            return
        yielded = set()

        def discover_repo(repo, numbers):
            expired = []
            for url, row in state["pulls"].items():
                match = SOURCE.fullmatch(url)
                if not match or match["repo"] != repo:
                    continue
                number = int(match["number"])
                if row["meta"]["status"] == "ignored_fork":
                    # Keep known forks out of the rotation until closure or unassignment.
                    if number not in numbers:
                        expired.append(url)
                    numbers.discard(number)
                else:
                    # An accepted merge can disappear from discovery before the response arrives.
                    numbers.add(number)
            if expired:
                for url in expired:
                    del state["pulls"][url]
                _atomic_write_json(root, "assigned-prs.json", state)
            for number in numbers:
                if type(number) is int and number > 0:
                    job = AssignedPull(worker, state, repo, number, state_lock=state_lock)
                    if job.url not in managed_prs and job.url not in yielded:
                        yielded.add(job.url)
                        yield job

        backoff = RepoBackoff(root, "assigned_prs", context_key=context_digest(worker.owner, worker.github_app))
        now = time.time()
        try:
            stale_repos = backoff.prune(scoped)
            if stale_repos:
                backoff.save()
                for stale in stale_repos:
                    clear_repo_alert(worker.emit, "assigned_prs", stale)
            for entry in scoped:
                if entry.endswith("/*"):
                    try:
                        urls = worker.github.assigned_issue_urls(entry, worker.owner)
                    except GitHubError as error:
                        worker.emit("assignment_deferred", assignment=entry, reason=str(error))
                        continue
                    by_repo = {}
                    # Seed tracked repos so discover_repo reconciles (expiry and
                    # accepted-merge reporting) even when the search has no hits.
                    for url in state["pulls"]:
                        match = SOURCE.fullmatch(url)
                        if match and match["kind"] == "pull" and _repo_allowed(match["repo"], [entry]) \
                                and _repo_allowed(match["repo"], config["allowed_repos"]):
                            by_repo.setdefault(match["repo"].lower(), set())
                    for url in urls:
                        match = SOURCE.fullmatch(url)
                        if not match or match["kind"] != "pull":
                            continue
                        repo = match["repo"].lower()
                        if not _repo_allowed(repo, config["allowed_repos"]):
                            continue
                        by_repo.setdefault(repo, set()).add(int(match["number"]))
                    for repo, numbers in by_repo.items():
                        yield from discover_repo(repo, numbers)
                    continue
                if deferred := backoff.is_deferred(entry, now):
                    worker.emit(
                        "repo_backoff_skipped",
                        scanner="assigned_prs",
                        assignment=entry,
                        kind=deferred["kind"],
                        retry_in_seconds=max(0, int(deferred["next_retry_at"] - now)),
                    )
                    continue
                try:
                    numbers = set(worker.github.assigned_pull_numbers(entry, worker.owner))
                except GitHubError as error:
                    kind, target = classify_repository_error(worker.github, entry, error)
                    if kind in PERMANENT_KINDS:
                        record = backoff.record_unavailable(entry, kind, target, now=now)
                        backoff.save()
                        fields = {
                            "scanner": "assigned_prs",
                            "assignment": entry,
                            "kind": kind,
                            "reason": unavailable_reason(entry, kind, target),
                            "backoff_seconds": record["backoff_seconds"],
                        }
                        if target:
                            fields["renamed_to"] = target
                        worker.emit("repo_unavailable", **fields)
                    else:
                        worker.emit("assignment_deferred", assignment=entry, reason=str(error))
                    continue
                if backoff.record_success(entry):
                    backoff.save()
                    clear_repo_alert(worker.emit, "assigned_prs", entry)
                yield from discover_repo(entry, numbers)
        finally:
            backoff.save()
