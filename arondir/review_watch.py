"""Discover GitHub requests and supervise consent and repeat reviews under worker.lock."""
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import review_checks
from .autoresearch_store import _atomic_write_json, _check_not_symlink, _read_json_file
from .github import GitHubError, REPO, SOURCE, _REVIEW_PAGE_SIZE
from .github_auth import MissingInstallationError
from .inbox import _read_json, _repo_allowed
from .repo_backoff import (
    PERMANENT_KINDS,
    RepoBackoff,
    clear_repo_alert,
    context_digest,
    prune_scanner_backoff,
    unavailable_reason,
)
from .review_commands import acknowledge, clear_pr_reaction, command_text, latest_command, remember_command, stopped
from .review_config import effective_reviews
from .review_hook import queue_review_refresh
from .review_help import pending_help
from .workflow import digest

_RETRY_SECONDS = 300
_DISCOVERY_SECONDS = 120
_REFRESH_SECONDS = 300
_AUTO_BACKLOG_LIMIT = 2000  # Uninspected PRs per repository
_SCAN_HISTORY = 30
_PR_HISTORY = 100
_PENDING_MARKER = "<!-- arondir-pending-review -->"
_PENDING_REACTION_CONTENTS = {"rocket", "eyes"}
_PENDING_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def _utc_stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _epoch(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _requested(pull, owner):
    return any(user.get("login", "").lower() == owner for user in pull.get("requested_reviewers", []))


def _request_event(github, repo, number, owner):
    return next((event for event in reversed(github.timeline(repo, number))
                 if event.get("event") in {"review_requested", "review_request_removed"}
                 and (event.get("requested_reviewer") or {}).get("login", "").lower() == owner), {})


def _bot(user):
    return user.get("type") == "Bot" or (user.get("login") or "").lower().endswith("[bot]")


def _discussion(owner, author, thread, inline, reviews, slug):
    """Only new or edited human messages can start a round. Deletions and bot activity cannot."""
    result = {}
    for kind, items in (("comment", thread), ("inline", inline), ("review", reviews)):
        for item in items:
            if kind == "comment" and command_text(slug, item):
                # Commands have a separate permission check and trigger, including for the owner.
                continue
            user = item.get("user") or {}
            login = user.get("login", "").lower()
            if (not login or login == owner or _bot(user)
                    or not (item.get("body") or "").strip()):
                continue
            if login == author.lower() or item.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"}:
                result[f'{kind} {item["id"]}'] = digest(item["body"])
    return result


def _open_pull(pull, repo, number):
    return (pull.get("state") == "open" and not pull.get("merged") and pull.get("number") == number
            and ((pull.get("base") or {}).get("repo") or {}).get("full_name", "").lower() == repo
            and type(pull.get("id")) is int and type(pull["base"]["repo"].get("id")) is int
            and bool((pull.get("user") or {}).get("login")))


def _valid_pull(pull, repo, number, owner, actor, *, auto_review):
    return (_open_pull(pull, repo, number)
            and (auto_review or pull["user"]["login"].lower() not in {owner, actor.lower()}))


def _job_key(row):
    return digest(["github_review", row["id"]])


class ReviewJob:
    """A local pr_review assignment. Never imported into the manual, specs or MCP queues."""
    source = "github_review"
    path = None

    def __init__(self, watch, row):
        self.watch = watch
        self.row = row
        self.auto_review = watch.auto_granted(row)
        self.outcome = None
        self.key = _job_key(row)
        self.body = watch.policy["instructions"] or "Review this pull request and follow up on fixes and questions."
        if row.get("command", {}).get("action") == "review security":
            self.body += "\nPrioritize security issues, including authorization, data exposure and unsafe input handling."
        self.local = row.setdefault("local", {})
        self.local["private_sources"] = [watch.policy["policy_repo"]]
        self.meta = row.setdefault("meta", {
            "work_type": "pr_review", "target_repo": row["repo"], "status": "in_progress",
            "source_pr_url": f'https://github.com/{row["repo"]}/pull/{row["number"]}',
        })

    def save_local(self):
        self.watch.save()

    @property
    def own_pr(self):
        return bool(self.local["review_event"].get("own_pr"))

    @property
    def comment_only(self):
        return self.own_pr or bool(self.local["review_event"].get("draft"))

    def capture_discussion(self, thread, inline, reviews):
        # A message can arrive between deciding to run and collecting the model input.
        self.row["discussion"] = self.local["review_event"]["discussion"] = _discussion(
            self.watch.owner, self.row["author"], thread, inline, reviews, self.watch.slug,
        )

    def update(self, **fields):
        self.meta.update(fields)
        # A previous attempt's status can still be in meta when this attempt fails.
        if fields.get("review_url"):
            outcome = fields.get("review_outcome")
            self.outcome = outcome if outcome in {"approved", "commented", "changes_requested"} else "submitted"
            self.row["handled"] = self.local["review_event"]
            self.row.pop("changed_diff", None)
            self.local.pop("ci_waiting", None)
        elif fields.get("implementation_status") in {"blocked", "review_not_needed"}:
            self.outcome = "stopped"
        if self.outcome:
            self.watch.record(self.outcome, self.row["repo"], self.row["number"])
            review_checks.finish(self.row, self.outcome, fields.get("review_url"))
        if fields.get("review_url"):
            self.watch._close_pending_notice(self.row, fields["review_url"])
        self.save_local()

    def retry_detail(self):
        if self.local.get("pending"):
            return "Review submission unconfirmed. Retrying automatically."
        if self.meta.get("blocker") == "review submission permission denied":
            return "GitHub denied permission to submit this review."
        return "Review failed. Retrying automatically."

    def set_progress(self, text: str) -> None:
        cleaned = " ".join(str(text or "").split())[:120]
        self.watch._active_progress = cleaned
        self.watch.publish(reviewing=self.row)

    def run(self, process):
        watch, row = self.watch, self.row
        repo, number = row["repo"], row["number"]
        watch.record("reviewing", repo, number)
        watch.save()
        watch._active_progress = "Starting review"
        watch.publish(reviewing=row)
        try:
            try:
                success = process(self)
            except Exception:
                # A log or alert can fail after GitHub has already confirmed the verdict.
                if not self.outcome:
                    watch.record("interrupted", repo, number)
                self._settle_check(False)
                raise
            self._settle_check(success)
        finally:
            watch._active_progress = ""
        if not success:
            if not self.outcome:
                watch.record("unconfirmed" if self.local.get("pending") else "failed", repo, number)
            watch.scan["errors"] += 1
            row.update(status="blocked", detail=self.retry_detail(), retry_at=watch.clock() + _RETRY_SECONDS)
        elif self.local.get("ci_waiting"):
            watch.record("checks", repo, number)
            delay = min(300, row.get("ci_delay", 15) * 2)
            row.update(ci_delay=delay, ci_retry_at=watch.now + delay, detail="Waiting for required checks")
        else:
            row.pop("retry_at", None)

    def _settle_check(self, success):
        if not self.outcome and not self.local.get("pending") and not self.local.get("ci_waiting"):
            review_checks.finish(self.row, "stopped" if success else "failed")
        review_checks.reconcile(self.watch, self.row, fresh_only=True)
        clear_pr_reaction(self.watch, self.row)

    def assert_current(self):
        # Called immediately before a GitHub write, including recovery of a saved intent.
        self.watch.decisions()
        if (not self.watch.authorized(self.row)
                or effective_reviews(self.watch.config, self.watch.github) != self.watch.policy):
            raise RuntimeError("Review authorization or policy changed")

    def permission(self, pull):
        watch, row = self.watch, self.row
        repo, number = row["repo"], row["number"]
        if self.local["review_policy"] != digest(watch.policy):
            return "review policy changed since inspection"
        if not watch.matches_review(row, pull, self.local["review_event"]):
            return "pull request is no longer ready for this review"
        if self.comment_only and (pending := self.local.get("pending")):
            # A saved intent bypasses the model and verdict selection on restart.
            if pending.get("outcome") != "commented" or pending.get("payload", {}).get("event") != "COMMENT":
                return "only review comments are allowed on this pull request"
        watch.decisions()
        if not watch.authorized(row):
            return "automatic review stopped by operator"
        expected = self.local["review_event"].get("command")
        if watch.slug or expected:
            # Re-read even for a direct request: a stop may have arrived during model execution.
            live = watch.read_command(repo, row, watch.github.comments(repo, number))
            if live != expected:
                # The submission path still needs the old marker to check for a late receipt.
                remember_command(watch, row, live)
                return "review command changed or was withdrawn"
            if live:
                return None
        if not self.auto_review and not watch.request_active(row, pull):
            return "review request was withdrawn"
        return None


class ReviewWatch:
    def __init__(self, config, worker, policy, now):
        self.config = config
        self.policy = policy
        self.root = Path(config["data_dir"])
        self.worker = worker
        self.github = worker.github
        self.owner = config["owner"].lower()
        self.slug = None
        self.run_id = None
        self._active_progress = ""
        self.clock = time.time if now is None else lambda: now
        self.now = self.clock()
        self.state = _read_json_file(self.root / "review-watch.json", missing_ok=True) or {}
        if self.state.get("owner") != self.owner:
            for key in list(self.state.get("requests", {})):
                self.remove(key)
            self.state = {"owner": self.owner, "requests": {}, "trusted_repos": {}}
        self.rows = self.state["requests"]
        self.trusted = self.state["trusted_repos"]
        # New credentials can see different PRs, even for the same owner and allowlist.
        app = worker.github_app
        # Discovery and unsolicited publication are local grants, even when a
        # separate repository controls the effective review instructions.
        local = config.get("reviews", {})
        self.auto_patterns = list(dict.fromkeys(
            pattern.lower() for pattern in local.get("auto_review_repos", [])
            if isinstance(pattern, str) and self._within_ceiling(pattern)
        )) if app else []
        # Exact entries only until discover() expands owner/* patterns.
        self.auto_repos = [pattern for pattern in self.auto_patterns if not pattern.endswith("/*")]
        self.auto_owner = local.get("owner", True) is True
        self.auto_self = local.get("self", True) is True
        self.auto_bots = local.get("bots") is True
        self.auto_drafts = local.get("drafts") is True
        self.publish_checks = bool(app) and local.get("publish_checks") is True
        scope = digest([config["allowed_repos"], app.scope_key if app else None])
        if self.state.get("scope") != scope:
            self.state["scope"] = scope
            self.state.pop("discovery", None)
            self.state.pop("auto_scan", None)
            self.state.pop("ledger", None)
            self.state.pop("auto_expansion", None)
            for row in self.rows.values():
                row.pop("idle", None)
                row.pop("change", None)
                row.pop("last_event", None)
        filters = [self.auto_owner, self.auto_self, self.auto_bots, self.auto_drafts, self.publish_checks]
        if (self.state.get("auto_review_repos", []) != self.auto_repos
                or self.state.get("auto_patterns") != self.auto_patterns
                or self.state.get("auto_filters") != filters):
            self.state["auto_review_repos"] = self.auto_repos
            self.state["auto_patterns"] = self.auto_patterns
            self.state["auto_filters"] = filters
            self.state.pop("discovery", None)
            self.state.pop("auto_scan", None)
            self.state.pop("auto_expansion", None)
            for row in self.rows.values():
                row.pop("idle", None)
                row.pop("change", None)
        for key, row in list(self.rows.items()):
            if not self.allowed(row["repo"]):
                self.remove(key)
            else:
                review_checks.bound_updates(row)
        for repo in list(self.trusted):
            if not self.allowed(repo):
                del self.trusted[repo]
        self.ledger = self.state.setdefault("ledger", {"scans": [], "events": []})
        self._reaction_cache = {}

    def record(self, kind, repo, number=None):
        """Only record transitions. Never copy PR content, exception text or job state into history."""
        events = self.ledger["events"]
        # A watched PR can outlive its entry in the bounded history.
        row = self.rows.get(f"{repo}#{number}")
        if row is not None:
            previous = row.get("last_event")
            row["last_event"] = kind
        else:
            previous = next((e["kind"] for e in events if e["repo"] == repo and e["number"] == number), None)
        if previous == kind:
            return
        event = {"at": self.clock(), "kind": kind, "repo": repo, "number": number}
        if self.run_id and kind in {"failed", "read_failed", "stopped", "unconfirmed", "interrupted"}:
            event["run_id"] = self.run_id
        events.insert(0, event)
        del events[_PR_HISTORY:]

    def begin_scan(self, source, run_id):
        self.run_id = run_id
        self._reaction_cache = {}
        self.scan = {"at": self.now, "source": source, "total": 0, "selected": 0, "errors": 0}
        scans = self.ledger["scans"]
        scans.insert(0, self.scan)
        del scans[_SCAN_HISTORY:]

    def remove(self, key):
        row = self.state["requests"].pop(key, None)
        if row:
            targets = self.root / "targets"
            _check_not_symlink(targets)
            directory = targets / _job_key(row)
            _check_not_symlink(directory)
            if directory.is_dir():
                shutil.rmtree(directory)

    def retire(self, key):
        """A PR leaving the watch can still have an unfinished remote check."""
        if row := self.rows.get(key):
            review_checks.reconcile(self, row, cancel=True)
            clear_pr_reaction(self, row)
            if row.get("check_updates"):
                row["check_cleanup"] = True
                return
        self.remove(key)

    def allowed(self, repo):
        return (isinstance(repo, str) and REPO.fullmatch(repo) and repo.split("/")[1] not in {".", ".."}
                and _repo_allowed(repo, self.config["allowed_repos"]))

    def auto_granted(self, row):
        return self.is_auto_repo(row["repo"]) and not row.get("request_only")

    def is_auto_repo(self, repo):
        return _repo_allowed(repo, self.auto_patterns)

    def _within_ceiling(self, pattern):
        # Exact repos match a ceiling pattern; owner/* requires the same
        # wildcard in the ceiling.
        if not isinstance(pattern, str) or "/" not in pattern:
            return False
        if pattern.endswith("/*"):
            return pattern in {c.lower() for c in self.config.get("allowed_repos", [])}
        return _repo_allowed(pattern, self.config.get("allowed_repos", []))

    def request_active(self, row, pull):
        # GitHub can clear the reviewer on submission. A later explicit
        # withdrawal still ends the grant for follow-up and check retries.
        if _requested(pull, self.owner):
            return True
        if not row.get("meta", {}).get("review_url"):
            return False
        event = _request_event(self.github, row["repo"], row["number"], self.owner)
        return event.get("event") != "review_request_removed"

    def checks_enabled(self, row, check):
        # Older checks could only be created under a repository opt-in.
        return self.publish_checks and (
            not check or not check.get("auto_review", True) or self.auto_granted(row)
        )

    def authorized(self, row):
        repo = row["repo"]
        return (self.policy["enabled"] and self.allowed(repo) and not row.get("ignored") and not stopped(row)
                and not row.get("author_paused")
                and (row.get("approved") or self.auto_granted(row) or _repo_allowed(repo, self.policy["trusted_repos"])
                     or self.trusted.get(repo) == row["repo_id"]))

    def own_pr(self, pull):
        return pull["user"]["login"].casefold() == self.worker.actor.casefold()

    def request_only(self, repo, pull):
        # A filtered bot still supports the normal request and operator-consent flow.
        return (self.is_auto_repo(repo) and not self.auto_bots and _bot(pull["user"])
                and not self.own_pr(pull))

    def excluded(self, repo, pull):
        """Only a local repository grant can change the normal draft and author rules."""
        if self.is_auto_repo(repo):
            user = pull["user"]
            if self.own_pr(pull):
                if not self.auto_self:
                    return "author"
            elif not self.auto_owner and user["login"].lower() == self.owner:
                return "author"
            if self.auto_drafts and not self.request_only(repo, pull):
                return None
        return "draft" if pull.get("draft") else None

    def matches_review(self, row, pull, snapshot):
        repo = row["repo"]
        return (_valid_pull(pull, repo, row["number"], self.owner, self.worker.actor, auto_review=self.is_auto_repo(repo))
                and pull["id"] == row["pull_id"] and pull["base"]["repo"]["id"] == row["repo_id"]
                and self.request_only(repo, pull) == bool(row.get("request_only"))
                and not self.excluded(repo, pull) and pull["head"]["sha"] == snapshot["head"]
                and self.own_pr(pull) == bool(snapshot.get("own_pr"))
                and bool(pull.get("draft")) == bool(snapshot.get("draft")))

    def can_recreate_check(self, row, check):
        """A missing receipt is not a grant. Recheck after the potentially paginated lookup."""
        repo, number = row["repo"], row["number"]
        if not self.checks_enabled(row, check):
            return False
        pull = self.github.pull(repo, number)
        if not self.matches_review(row, pull, check):
            return False
        command = self.read_command(repo, row, self.github.comments(repo, number))
        self.decisions()
        if command != row.get("command"):
            remember_command(self, row, command)
            return False
        if "command" in check and check["command"] != command:
            return False
        if not command and not check.get("auto_review", True) and not self.request_active(row, pull):
            return False
        return self.authorized(row) and effective_reviews(self.config, self.github) == self.policy

    def save(self):
        _atomic_write_json(self.root, "review-watch.json", self.state)

    def _review_after(self, row):
        return row["changed_at"] + self.policy["delay_seconds"]

    def _installation_missing(self):
        """Exact opted-in repos invisible to the App installation (warning only)."""
        if not getattr(self.worker, "github_app", None):
            return []
        cache = self.state.get("installation_check")
        exact = [repo for repo in dict.fromkeys(
            pattern.lower() for pattern in self.policy["trusted_repos"] + self.auto_patterns
            if not pattern.endswith("/*")) if self.allowed(repo)]
        app = getattr(self.worker, "github_app", None)
        key = digest([exact, self.config.get("allowed_repos"), app.scope_key if app else None])
        if (isinstance(cache, dict) and cache.get("key") == key
                and isinstance(cache.get("missing"), list)
                and 0 <= self.now - cache.get("at", -1) < _DISCOVERY_SECONDS):
            return [repo for repo in cache["missing"] if self._valid_repo(repo)]
        try:
            visible = set()
            for owner in dict.fromkeys(repo.split("/")[0] for repo in exact):
                try:
                    visible.update(repo.lower() for repo in self.github.owner_repos(owner))
                except MissingInstallationError:
                    # Unconfigured owner: leave its exact repos out of visible so they show up as missing.
                    continue
        except GitHubError:
            if isinstance(cache, dict) and cache.get("key") == key and isinstance(cache.get("missing"), list):
                return [repo for repo in cache["missing"] if self._valid_repo(repo)]
            return []
        missing = [repo for repo in exact if repo not in visible]
        self.state["installation_check"] = {"at": self.now, "missing": missing, "key": key}
        self.save()
        return missing

    @staticmethod
    def _valid_repo(value):
        return isinstance(value, str) and REPO.fullmatch(value) and value.split("/")[1] not in {".", ".."}

    def publish(self, *, reviewing=None):
        requests = []
        for row in self.rows.values():
            item = {key: row[key] for key in ("id", "repo", "number", "title", "author")}
            item["status"] = "ignored" if row.get("ignored") or stopped(row) else "pending"
            if row.get("check_cleanup"):
                item.update(status="blocked", detail="Waiting for GitHub review check cleanup.")
            elif row.get("author_paused") and item["status"] != "ignored":
                item.update(status="watching", detail="Automatic reviews paused by the author filter.")
            elif self.authorized(row):
                item["status"] = "reviewing" if row is reviewing else row.get("status", "watching")
                if row is reviewing and isinstance(self.run_id, str) and self.run_id:
                    item["run_id"] = self.run_id
                if row is reviewing and isinstance(self._active_progress, str) and self._active_progress:
                    item["progress"] = self._active_progress
                if item["status"] == "delayed":
                    item["review_after"] = self._review_after(row)
                if row.get("detail"):
                    item["detail"] = row["detail"]
                if row.get("check_warning"):
                    item["detail"] = " ".join(filter(None, (item.get("detail"), row["check_warning"])))
                if dropped := row.get("check_dropped"):
                    warning = f'{dropped["count"]} older check updates exceeded the retry queue limit.'
                    item["detail"] = " ".join(filter(None, (item.get("detail"), warning)))
                meta = row.get("meta", {})
                if url := meta.get("review_url"):
                    item["review_url"] = url
                    if meta.get("review_outcome") in {"approved", "commented", "changes_requested"}:
                        item["review_outcome"] = meta["review_outcome"]
                    if type(meta.get("review_round")) is int:
                        item["review_round"] = meta["review_round"]
            requests.append(item)
        _atomic_write_json(self.root / "public-state", "reviews.json", {
            "enabled": self.policy["enabled"], "requests": requests,
            "delay_seconds": self.policy["delay_seconds"],
            "ledger": {
                **self.ledger, "owner": self.owner, "allowed_repos": self.config["allowed_repos"],
                "poll_seconds": self.policy["poll_seconds"], "cache_seconds": _DISCOVERY_SECONDS,
                "last_search_at": self.state.get("discovery", {}).get("at"),
            },
            "paused_by_policy": not self.policy["enabled"] and self.config.get("reviews", {}).get("enabled", False),
            "trusted_repos": sorted(self.trusted),
            "configured_repos": list(dict.fromkeys(
                pattern for pattern in self.policy["trusted_repos"] + self.auto_patterns
                if not pattern.endswith("/*"))),
            "configured_patterns": list(dict.fromkeys(
                pattern for pattern in self.policy["trusted_repos"] + self.auto_patterns
                if pattern.endswith("/*"))),
            "installation_missing": self._installation_missing(),
        })

    def decisions(self):
        """Resolve only opaque IDs created by this worker. Save before acknowledging a command."""
        for path in _messages(self.root, "reviews"):
            data = _read_json(path, max_bytes=1024)
            if isinstance(data, dict):
                action = data.get("action")
                if action == "revoke" and isinstance(data.get("repo"), str):
                    if self.trusted.pop(data["repo"], None) is not None:
                        self.record("revoke", data["repo"])
                elif isinstance(data.get("id"), str) and action in ("approve", "trust", "ignore"):
                    for row in self.rows.values():
                        if row["id"] != data["id"]:
                            continue
                        if action == "ignore":
                            self.record("ignored", row["repo"], row["number"])
                            row["ignored"] = True
                            row.pop("approved", None)
                        elif (not row.get("ignored") and not stopped(row) and not row.get("author_paused")
                              and not self.authorized(row)):
                            if action == "approve":
                                row["approved"] = True
                            else:
                                self.trusted[row["repo"]] = row["repo_id"]
                            self.record("grant" if action == "approve" else "trust", row["repo"], row["number"])
                            # The current batch may be full or already reviewing a different PR.
                            queue_review_refresh(self.root / "inbox", row["repo"], row["number"])
                        break
            self.save()
            path.unlink(missing_ok=True)

    def _expand_auto(self):
        """Expand owner/* auto patterns to exact repos, cached per discovery window."""
        exact = [pattern for pattern in self.auto_patterns if not pattern.endswith("/*")]
        wildcards = [pattern for pattern in self.auto_patterns if pattern.endswith("/*")]
        if not wildcards:
            self.auto_repos = exact
            return True
        cache = self.state.get("auto_expansion")
        if (isinstance(cache, dict) and cache.get("patterns") == wildcards
                and isinstance(cache.get("repos"), list) and 0 <= self.now - cache.get("at", -1) < _DISCOVERY_SECONDS):
            self.auto_repos = list(dict.fromkeys(exact + cache["repos"]))
            return True
        try:
            expanded = []
            missing_owners = []
            for wildcard in wildcards:
                owner = wildcard.split("/")[0]
                try:
                    owner_repos = self.github.owner_repos(owner)
                except MissingInstallationError:
                    missing_owners.append(owner)
                    continue
                for repo in owner_repos:
                    if _repo_allowed(repo, [wildcard]) and repo.lower() not in expanded:
                        expanded.append(repo.lower())
        except GitHubError:
            self.auto_repos = exact
            self.scan["errors"] += 1
            self.worker.emit("review_discovery_failed", reason="Cannot list owner repositories for auto-review expansion")
            return False
        if missing_owners:
            self.scan["errors"] += len(missing_owners)
            self.worker.emit(
                "review_discovery_failed",
                reason=f"No GitHub App installation configured for {', '.join(missing_owners)}",
            )
            self.auto_repos = list(dict.fromkeys(exact + expanded))
            return False
        self.state["auto_expansion"] = {"patterns": wildcards, "at": self.now, "repos": expanded}
        self.auto_repos = list(dict.fromkeys(exact + expanded))
        return True

    def _repo_backoff(self):
        return RepoBackoff(self.root, "reviews", context_key=context_digest(self.owner, self.worker.github_app))

    def _discover_auto(self, found, *, prune=True):
        """Resume a repository only when there is room for the next page of hints."""
        progress = self.state.setdefault("auto_scan", {})
        capacity = dict.fromkeys(self.auto_repos, _AUTO_BACKLOG_LIMIT)
        backlog, overflow = {}, set()

        def remember(repo, number):
            key = f"{repo}#{number}"
            if repo not in capacity or key in backlog:
                return
            if key in self.rows:
                found[key] = [repo, number]
            elif capacity[repo]:
                backlog[key] = [repo, number]
                capacity[repo] -= 1
            else:
                overflow.add(repo)

        for repo, number in progress.get("backlog", {}).values():
            remember(repo, number)
        backoff = self._repo_backoff()
        try:
            if prune:
                stale_repos = backoff.prune(self.auto_repos)
                if stale_repos:
                    backoff.save()
                    for stale in stale_repos:
                        clear_repo_alert(self.worker.emit, "reviews", stale)
            due_repos = []
            for repo in self.auto_repos:
                if deferred := backoff.is_deferred(repo, self.now):
                    self.worker.emit(
                        "repo_backoff_skipped",
                        scanner="reviews",
                        assignment=repo,
                        kind=deferred["kind"],
                        retry_in_seconds=max(0, int(deferred["next_retry_at"] - self.now)),
                    )
                    continue
                due_repos.append(repo)
            repo_issues = {}
            if due_repos:
                pulls, failed = self.github.open_review_pulls(
                    due_repos, progress=progress, capacity=capacity, repo_issues=repo_issues,
                )
            else:
                pulls, failed = [], set()
            recovered = [
                repo for repo in due_repos
                if capacity.get(repo, 0) >= _REVIEW_PAGE_SIZE and repo not in failed and backoff.record_success(repo)
            ]
            if recovered:
                backoff.save()
                for repo in recovered:
                    clear_repo_alert(self.worker.emit, "reviews", repo)
            permanent = sorted(
                repo for repo in failed if repo in repo_issues and repo_issues[repo][0] in PERMANENT_KINDS
            )
            transient = failed - set(permanent)
            pending_events = []
            for repo in permanent:
                kind, target = repo_issues[repo]
                entry = backoff.record_unavailable(repo, kind, target, now=self.now)
                reason = unavailable_reason(repo, kind, target)
                self.scan["errors"] += 1
                fields = {
                    "scanner": "reviews",
                    "assignment": repo,
                    "kind": kind,
                    "reason": reason,
                    "backoff_seconds": entry["backoff_seconds"],
                }
                if target:
                    fields["renamed_to"] = target
                pending_events.append(fields)
            if pending_events:
                backoff.save()
                for fields in pending_events:
                    self.worker.emit("repo_unavailable", **fields)
        finally:
            backoff.save()
        for url in pulls:
            match = SOURCE.fullmatch(url)
            if match and match["kind"] == "pull":
                remember(match["repo"].lower(), int(match["number"]))
        progress["backlog"] = backlog
        found.update(backlog)
        if overflow:
            # Only legacy state or an oversized response can exceed the reservation.
            for repo in overflow:
                progress.get("cursors", {}).pop(repo, None)
            self.scan["errors"] += len(overflow)
            self.worker.emit("review_discovery_failed", reason="Review backlog limit exceeded", count=len(overflow))
        if transient:
            self.scan["errors"] += len(transient)
            self.worker.emit("review_discovery_failed", reason="Cannot list open PRs", count=len(transient))

    def discover(self, *, force):
        """Keep the entire allowed search page so later rotations can reach the remaining PRs."""
        cache = self.state.get("discovery")
        if force or not cache or not 0 <= self.now - cache["at"] < _DISCOVERY_SECONDS:
            searches = [(self.github.review_requests, self.config["owner"])]
            if self.slug:
                searches.append((self.github.review_command_pulls, self.slug))
            urls = []
            for search, target in searches:
                try:
                    urls.extend(search(target))
                except GitHubError as exc:
                    # Preserve results from independent sources when one is unavailable.
                    self.scan["errors"] += 1
                    self.worker.emit("review_discovery_failed", reason=str(exc))
            found = {}
            excluded = 0
            for url in dict.fromkeys(urls):
                match = SOURCE.fullmatch(url)
                if not match or match["kind"] != "pull":
                    continue
                if not self.allowed(match["repo"]):
                    excluded += 1
                    continue
                repo, number = match["repo"].lower(), int(match["number"])
                found[f"{repo}#{number}"] = [repo, number]
            if self.slug and self.auto_patterns:
                expansion_complete = self._expand_auto()
                self._discover_auto(found, prune=expansion_complete)
            elif not self.auto_patterns:
                prune_scanner_backoff(self.root, "reviews", [], self.worker.emit)
            if self.scan["errors"]:
                self.scan.update(source="search_failed", found=len(found), excluded=excluded)
                return found
            cache = self.state["discovery"] = {"at": self.now, "pulls": found, "excluded": excluded}
            self.scan["source"] = "github"
        self.scan.update(found=len(cache["pulls"]), excluded=cache.get("excluded", 0))
        return cache["pulls"]

    def idle(self, key):
        row = self.rows.get(key)
        if not row or not (idle := row.get("idle")):
            return None
        notice = row.get("pending_notice")
        if (isinstance(notice, dict) and type(notice.get("comment_id")) is int
                and self.policy.get("pending_notice", True)
                and self._pending_notice_accelerated(row, notice["comment_id"], report=False)):
            # A reaction accelerated the pending re-review; inspect without the pull budget shortcut.
            return None
        check = row.get("check")
        pr_reaction = row.get("pr_reaction")
        own_reaction = (
            isinstance(pr_reaction, dict)
            and (pr_reaction.get("actor") or "").casefold() == self.worker.actor.casefold()
        )
        if (own_reaction
                or (check and (not self.publish_checks or "retry_at" in check and self.now >= check["retry_at"]))
                or any(self.now >= item.get("retry_at", 0) for item in row.get("check_updates", []))):
            return None
        if not 0 < idle["until"] - self.now <= _REFRESH_SECONDS or idle["authorized"] != bool(self.authorized(row)):
            return None
        if row.get("status") == "delayed" and self.now >= self._review_after(row):
            return None
        return idle

    def unchanged(self, keys, hints):
        """Skip only idle rows whose live GitHub metadata still matches the last full read."""
        probes = {}
        for key in keys:
            if key not in hints and (idle := self.idle(key)):
                probes[key] = idle
        if not probes:
            return set()
        app = getattr(self.worker, "github_app", None)
        multi = bool(app and len(app.all_installation_ids()) > 1)
        if not multi:
            try:
                activity = self.github.review_activity([entry["id"] for entry in probes.values()], self.owner)
            except GitHubError:
                return set()
        else:
            groups = {}
            for key, entry in probes.items():
                row = self.rows.get(key)
                if not row:
                    continue
                try:
                    inst_id = app.installation_id_for(row["repo"])
                except MissingInstallationError:
                    continue
                groups.setdefault(inst_id, []).append(entry["id"])
            activity = {}
            for inst_id, group_ids in groups.items():
                try:
                    activity.update(self.github.review_activity(group_ids, self.owner, installation_id=inst_id))
                except GitHubError:
                    continue
        return {key for key, entry in probes.items() if activity.get(entry["id"]) == entry["signal"]}

    def _recover_before_cleanup(self, row, pull, *, command=None):
        """Return whether a matching receipt settled the original submission."""
        repo, number = row["repo"], row["number"]
        pending = row["local"]["pending"]
        if (pending.get("kind") != "review" or not _open_pull(pull, repo, number)
                or pull["id"] != row["pull_id"] or pull["base"]["repo"]["id"] != row["repo_id"]):
            return False
        accepted = self.worker._own_review(self.github.reviews(repo, number), pending)
        if not accepted:
            return False
        # Save a newly observed stop with the receipt, without replacing the
        # original review_event. Its verdict must settle the original check.
        remember_command(self, row, command)
        self.worker._record_review_submission(ReviewJob(self, row), accepted)
        row.update(status="watching", detail="")
        row.pop("retry_at", None)
        return True

    def inspect(self, repo, number, *, force):
        key = f"{repo}#{number}"
        if key in self.rows:
            self.rows[key].pop("idle", None)
        try:
            pull = self.github.pull(repo, number)
        except GitHubError as exc:
            if "HTTP 404" in str(exc):
                # Loss of visibility does not prove closure. In particular, keep an operator's stop.
                self.record("unavailable", repo, number)
                if key in self.rows:
                    self.rows[key].update(status="blocked", detail="PR unavailable. Check GitHub access.")
                return
            if "HTTP 410" not in str(exc):
                raise
            self.record("gone", repo, number)
            self.retire(key)
            return
        # Switching to the PR author must not erase a different account's pending review.
        row = self.rows.get(key)
        pending = row and row.get("local", {}).get("pending")
        had_pending = bool(pending)
        if (pending and pull.get("state") == "open" and pull.get("id") == row["pull_id"]
                and not self.worker._owns_intent(pending)):
            self.record("identity_changed", repo, number)
            row.update(status="blocked", detail="Restore the previous GitHub identity to reconcile the pending review.")
            return
        valid = _valid_pull(pull, repo, number, self.owner, self.worker.actor, auto_review=self.is_auto_repo(repo))
        excluded = self.excluded(repo, pull) if valid else None
        paused = valid and (excluded == "author" or bool(row and row.get("ignored")))
        if paused and row and row.get("pr_reaction"):
            clear_pr_reaction(self, row)
        if pending and paused:
            check = row.get("check")
            revoked = check and not self.checks_enabled(row, check)
            scope = [self.auto_granted(row), self.publish_checks]
            # A delay applies only to the grants in force at the last lookup.
            # A revoked check still needs a final read if that lookup failed.
            if revoked or pending.get("receipt_scope") != scope or self.now >= pending.get("receipt_retry_at", 0):
                pending.update(receipt_scope=scope, receipt_retry_at=self.clock() + _RETRY_SECONDS)
                self._recover_before_cleanup(row, pull)
            elif check:
                # The last lookup failed before cancellation. Preserve the
                # active check until we can confirm the review's outcome.
                return
        if not valid:
            if pending:
                # Retirement still needs a final lookup after a recent pause.
                self._recover_before_cleanup(row, pull)
            if pull.get("state") == "closed" or pull.get("merged"):
                kind = "closed"
            elif (pull.get("user") or {}).get("login", "").lower() in {self.owner, self.worker.actor.lower()}:
                kind = "self_review"
            else:
                kind = "invalid"
            self.record(kind, repo, number)
            self.retire(key)
            return
        if row:
            row.pop("check_cleanup", None)
            row.pop("author_paused", None)
        job = self._inspect_pull(key, repo, number, pull, force, excluded)
        row = self.rows.get(key)
        if not job and row and row.get("pr_reaction"):
            clear_pr_reaction(self, row)
        if row and row.get("check_cleanup"):
            return
        pending = row and row.get("local", {}).get("pending")
        if row and (row.get("check") or row.get("check_updates")):
            head = pull["head"]["sha"]
            check = row.get("check")
            # A fresh command can supersede a CI wait on the same commit.
            # Reconcile a lost review response against its original check first.
            replaced = check and not pending and check.get("command") != row.get("command")
            cancel = (bool(excluded) or not self.authorized(row) or replaced
                      or (check is not None and not self.matches_review(row, pull, check)))
            if check and job and not pending and not cancel:
                # Opt-out and a direct request can arrive in the same inspection.
                review_checks.bind_trigger(job, check, requested=_requested(pull, self.owner))
            review_checks.reconcile(self, row, head=head, cancel=cancel)
        recovery_at = pending.get("receipt_retry_at", 0) if paused and pending else 0
        # A recovered receipt may have deferred a new command or head until
        # the next inspection. Do not cache that new activity as handled.
        if not job and row and pull.get("node_id") and (not had_pending or recovery_at > self.now):
            # Never defer a retry, an expiring CI wait, or the periodic full discussion refresh.
            until = self.now + _REFRESH_SECONDS
            if recovery_at:
                until = min(until, recovery_at)
            if self.authorized(row) and not excluded:
                until = min(until, row.get("refresh_at", until), row.get("retry_at", until),
                            row.get("ci_retry_at", until), row.get("reaction", {}).get("retry_at", until))
            row["idle"] = {
                "id": pull["node_id"], "until": until, "authorized": bool(self.authorized(row)),
                "signal": [f"https://github.com/{repo}/pull/{number}", pull.get("updated_at"),
                           pull["head"]["sha"], pull["base"]["ref"], bool(pull.get("draft")),
                           _requested(pull, self.owner)],
            }
        return job

    def read_command(self, repo, row, thread):
        return latest_command(self.github, repo, self.slug, thread, row.get("command"))

    def _inspect_pull(self, key, repo, number, pull, force, excluded):
        row = self.rows.get(key)
        request_only = self.request_only(repo, pull)
        auto_review = self.is_auto_repo(repo) and not request_only
        requested = _requested(pull, self.owner)
        repo_id = pull["base"]["repo"]["id"]
        if row and (row["pull_id"] != pull["id"] or row["repo_id"] != repo_id):
            self.remove(key)
            row = None
        if row and row.get("ignored"):
            return
        if excluded == "author":
            # Keep existing stop decisions, receipts and handled rounds across filter changes.
            if row:
                row.update(status="watching", author_paused=True)
            return
        pending = row and row.get("local", {}).get("pending")
        thread = None
        command = None
        if self.slug or (row and row.get("command")):
            thread = self.github.comments(repo, number) if self.slug else []
            command = self.read_command(repo, row or {}, thread)
        if pending:
            previous = row["local"]["review_event"]
            superseded = command != previous.get("command") or (previous.get("auto_review") and not auto_review)
            check = row.get("check")
            cancelling = check and (not self.checks_enabled(row, check) or not self.authorized(row)
                                    or not self.matches_review(row, pull, check))
            if superseded or excluded or cancelling:
                # Finish the old round before processing a replacement command
                # or cancelling its check. A read failure preserves both.
                if self._recover_before_cleanup(row, pull, command=command):
                    return
                if superseded:
                    row["local"].pop("pending")
                    pending = None
        if not row:
            if not requested and not command and not auto_review:
                self.record("not_requested", repo, number)
                return
            row = self.rows[key] = {"id": uuid4().hex, "pull_id": pull["id"], "repo_id": repo_id,
                                    "repo": repo, "number": number}
        row.update(title=pull.get("title", "")[:300], author=pull["user"]["login"], request_only=request_only)
        remember_command(self, row, command)
        if stopped(row):
            self.record("ignored", repo, number)
            return
        # A previous unsolicited review cannot authorize follow-up after the operator
        # removes this repository, even if requested reviews are still trusted.
        handled = row.get("handled")
        if (not auto_review and not requested and not command and not pending
                and (not handled or handled.get("auto_review"))):
            if request_only and handled:
                row.update(status="watching", author_paused=True)
                return
            self.record("withdrawn", repo, number)
            self.retire(key)
            return
        if not self.authorized(row):
            self.record("pending", repo, number)
            return
        row.update(status="watching", detail="")
        if excluded == "draft":
            self.record("draft", repo, number)
            row["detail"] = "Waiting for the draft to be ready"
            return
        if "retry_at" in row.get("reaction", {}):
            acknowledge(self, row, command)
        job = ReviewJob(self, row)
        if pending := job.local.get("pending"):
            # Reconcile a lost response immediately, but do not keep resending an unconfirmed POST.
            if (self.now < row.get("retry_at", 0) and pending["sha"] == pull["head"]["sha"]
                    and not self.worker._own_review(self.github.reviews(repo, number), pending)):
                row.update(status="blocked", detail=job.retry_detail())
                return
            return job
        head = pull["head"]["sha"]
        change = [pull.get("updated_at"), head, pull["base"]["ref"], requested, bool(pull.get("draft"))]
        if force or row.get("change") != change or self.now >= row.get("refresh_at", 0):
            event = {} if auto_review and not requested else _request_event(self.github, repo, number, self.owner)
            if not auto_review and not requested and not command and event.get("event") == "review_request_removed":
                self.record("withdrawn", repo, number)
                self.retire(key)
                return
            row["discussion"] = _discussion(
                self.owner, row["author"], thread if thread is not None else self.github.comments(repo, number),
                self.github.review_comments(repo, number), self.github.reviews(repo, number), self.slug,
            )
            # A request can reappear before GitHub exposes the corresponding timeline event.
            if requested and (not row.get("requested") or row.get("event_id") != event.get("id")):
                row["request"] = row.get("request", 0) + 1
            row["requested"] = requested
            row["event_id"] = event.get("id")
            row["change"] = change
            row["refresh_at"] = self.now + _REFRESH_SECONDS

        snapshot = {"head": head, "ref": pull["base"]["ref"],
                    "request": row.get("request", 0), "discussion": row["discussion"]}
        if pull.get("draft"):
            snapshot["draft"] = True
        if self.own_pr(pull):
            snapshot["own_pr"] = True
        if command:
            snapshot["command"] = command
        elif auto_review and not requested:
            snapshot["auto_review"] = True
        return self._schedule(job, snapshot)

    def _pending_notice_body(self, row, head, previous_head, scheduled_at):
        lines = [
            _PENDING_MARKER,
            "",
            f"⏳ Re-review scheduled for {_utc_stamp(scheduled_at)}.",
            f"Superseded by push `{head}` at {_utc_stamp(row['changed_at'])} "
            f"(previous review: `{previous_head}`). The previous review remains in the history.",
            "",
            "To run the re-review now, react 🚀 or 👀 to this comment",
        ]
        if self.slug:
            lines.append(f"or post `@{self.slug} rereview` as the whole comment.")
        lines.append("Only a human owner, member or collaborator with write access can accelerate it.")
        body = "\n".join(lines)
        if help := pending_help(self.slug):
            body += f"\n\n{help}"
        return body

    def _pending_notice_accelerated(self, row, comment_id, *, report=True):
        # Reactions only count after the notice's last edit, so a reaction left
        # on an earlier head cannot bypass the delay of a later push.
        floor = row.get("pending_notice", {}).get("updated_at") or 0
        cache_key = (comment_id, floor)
        if cache_key in self._reaction_cache:
            return self._reaction_cache[cache_key]
        result = self._pending_notice_reactions(row, comment_id, floor, report=report)
        self._reaction_cache[cache_key] = result
        return result

    def _pending_notice_reactions(self, row, comment_id, floor, *, report):
        if not hasattr(self.github, "comment_reactions"):
            return False
        try:
            reactions = self.github.comment_reactions(row["repo"], comment_id)
        except (GitHubError, OSError, ValueError):
            if report:
                self.worker.emit("review_pending_notice_reaction_failed", repo=row["repo"], number=row["number"])
            return False
        for item in reactions:
            if not isinstance(item, dict) or item.get("content") not in _PENDING_REACTION_CONTENTS:
                continue
            if floor and ((created := _epoch(item.get("created_at"))) is None or created <= floor):
                continue
            user = item.get("user")
            if not isinstance(user, dict):
                continue
            login = user.get("login") or ""
            if (not login or user.get("type") not in {None, "User"}
                    or login.lower().endswith("[bot]")
                    or login.casefold() == self.worker.actor.casefold()):
                continue
            if item.get("author_association") not in _PENDING_ASSOCIATIONS:
                continue
            # Fail closed: without a write-access check, no reaction accelerates.
            if not callable(getattr(self.github, "can_command_review", None)):
                continue
            try:
                if not self.github.can_command_review(row["repo"], user):
                    continue
            except (GitHubError, OSError, ValueError):
                continue
            return True
        return False

    def _pending_notice(self, job, snapshot, previous_head):
        """Post or refresh the pending re-review notice; True if a reaction accelerates the review."""
        if not self.policy.get("pending_notice", True):
            return False
        if not hasattr(self.github, "comment") or not hasattr(self.github, "update_issue_comment"):
            return False
        row = job.row
        head, scheduled_at = snapshot["head"], self._review_after(row)
        body = self._pending_notice_body(row, head, previous_head, scheduled_at)
        existing = row.get("pending_notice")
        if isinstance(existing, dict) and type(existing.get("comment_id")) is int:
            if existing.get("head") != head or existing.get("scheduled_at") != scheduled_at:
                try:
                    self.github.update_issue_comment(row["repo"], existing["comment_id"], body)
                except (GitHubError, OSError, ValueError):
                    self.worker.emit("review_pending_notice_failed", repo=row["repo"], number=row["number"])
                    return False
                existing.update(head=head, scheduled_at=scheduled_at)
                existing["updated_at"] = self.now
                self.save()
                return False
            return self._pending_notice_accelerated(row, existing["comment_id"])
        if self._adopt_pending_notice(row, head, scheduled_at, body):
            return False
        try:
            created = self.github.comment(row["repo"], row["number"], body)
        except (GitHubError, OSError, ValueError):
            self.worker.emit("review_pending_notice_failed", repo=row["repo"], number=row["number"])
            return False
        comment_id = created.get("id") if isinstance(created, dict) else None
        if type(comment_id) is not int or comment_id <= 0:
            self.worker.emit("review_pending_notice_failed", repo=row["repo"], number=row["number"])
            return False
        row["pending_notice"] = {"comment_id": comment_id, "head": head,
                                 "scheduled_at": scheduled_at, "updated_at": self.now,
                                 "actor": self.worker.actor}
        self.save()
        return False

    def _adopt_pending_notice(self, row, head, scheduled_at, body):
        """Adopt a notice posted by a previous run whose response was lost.

        Without this, every delayed poll after a crash between POST and save()
        would post another notice. A fetch failure skips posting for this poll.
        """
        if not callable(getattr(self.github, "comments", None)):
            return False
        try:
            thread = self.github.comments(row["repo"], row["number"])
        except (GitHubError, OSError, ValueError):
            return False
        for item in thread:
            if (isinstance(item, dict) and type(item.get("id")) is int and item["id"] > 0
                    and _PENDING_MARKER in (item.get("body") or "")
                    and (item.get("user") or {}).get("login", "").casefold() == self.worker.actor.casefold()):
                row["pending_notice"] = {"comment_id": item["id"], "head": head,
                                         "scheduled_at": scheduled_at, "updated_at": self.now,
                                         "actor": self.worker.actor}
                try:
                    self.github.update_issue_comment(row["repo"], item["id"], body)
                except (GitHubError, OSError, ValueError):
                    self.worker.emit("review_pending_notice_failed", repo=row["repo"], number=row["number"])
                self.save()
                return True
        return False

    def _close_pending_notice(self, row, review_url):
        existing = row.get("pending_notice")
        if not isinstance(existing, dict) or type(existing.get("comment_id")) is not int:
            row.pop("pending_notice", None)
            return
        if not hasattr(self.github, "update_issue_comment"):
            row.pop("pending_notice", None)
            return
        try:
            self.github.update_issue_comment(
                row["repo"], existing["comment_id"],
                f"✅ Re-review posted for `{existing.get('head', '')}`: {review_url}\n\n"
                "This pending notice is closed.",
            )
        except (GitHubError, OSError, ValueError):
            self.worker.emit("review_pending_notice_failed", repo=row["repo"], number=row["number"])
            return
        row.pop("pending_notice", None)
        self.save()

    def _schedule(self, job, snapshot):
        """New messages and requests take priority over push delays and retries of the last attempt."""
        row = job.row
        previous = job.local.get("review_event")
        if snapshot.get("command") and (not previous or previous.get("command") != snapshot["command"]):
            reason = "GitHub App command: " + snapshot["command"]["action"]
        elif not previous and snapshot.get("auto_review"):
            reason = "Repository auto-review"
        elif not previous or (row["requested"] and previous["request"] != snapshot["request"]):
            reason = "Direct GitHub review request"
        elif bool(previous.get("own_pr")) != bool(snapshot.get("own_pr")):
            reason = "Reviewing account changed relative to the PR author"
        elif bool(previous.get("draft")) != bool(snapshot.get("draft")):
            reason = "Converted to draft" if snapshot.get("draft") else "Marked ready for review"
        elif new := [key for key, value in snapshot["discussion"].items()
                     if previous["discussion"].get(key) != value]:
            reason = "Address new or edited messages in the review body: " + ", ".join(new[-20:])
        elif snapshot["head"] != previous["head"] or snapshot["ref"] != previous["ref"]:
            diff = [snapshot["head"], snapshot["ref"]]
            if row.get("changed_diff") != diff:
                row.update(changed_diff=diff, changed_at=self.now)
            if self.now < self._review_after(row):
                if not self._pending_notice(job, snapshot, previous["head"]):
                    self.record("delayed", row["repo"], row["number"])
                    row["status"] = "delayed"
                    return
                reason = "Re-review accelerated by a reaction on the pending notice"
            else:
                reason = "Inspect the latest push and verify previous findings"
        elif previous != row.get("handled"):
            reason = job.local["review_trigger"]
        else:
            row.pop("changed_diff", None)
            return
        if snapshot == previous:
            if row.get("retry_at", 0) > self.now:
                row.update(status="blocked", detail=job.retry_detail())
                return
            if row.get("ci_retry_at", 0) > self.now:
                row["detail"] = "Waiting for required checks"
                return
        else:
            row.pop("retry_at", None)
            row.pop("ci_delay", None)
            row.pop("ci_retry_at", None)
            job.local.pop("ci_waiting", None)
        job.local.update(review_event=snapshot, review_trigger=reason, review_policy=digest(self.policy))
        return job


def _messages(root, name):
    folder = root / "inbox" / name
    _check_not_symlink(folder)
    return sorted((p for p in folder.glob("*.json") if re.fullmatch(r"[a-f0-9]{32}", p.stem)),
                  key=lambda p: p.lstat().st_mtime_ns)


def poll_reviews(config, worker, process, *, now=None, wake_only=False, force_scan=False, run_id=None):
    """A webhook only requests a live refresh. It cannot grant consent or supply review data."""
    with worker.github_task("pr_review"):
        return _poll_reviews(config, worker, process, now, wake_only, force_scan, run_id)


def _poll_reviews(config, worker, process, now, wake_only, force_scan, run_id):
    root = Path(config["data_dir"])
    try:
        policy = effective_reviews(config, worker.github)
    except Exception:
        _atomic_write_json(root / "public-state", "reviews.json", {
            "enabled": False, "requests": [], "trusted_repos": [], "configured_repos": [],
            "error": "Automatic reviews paused. Check the shared configuration and worker logs.",
        })
        raise
    watch = ReviewWatch(config, worker, policy, now)
    if not policy["enabled"]:
        watch.save()
        watch.publish()
        return True
    watch.begin_scan("inbox" if wake_only else "cache", run_id)
    try:
        _scan_reviews(watch, process, wake_only, force_scan)
    except Exception:
        watch.scan["errors"] += 1
        raise
    finally:
        watch.scan["finished_at"] = watch.clock()
        # Successful idle scans discard their traces. Only link retained failures.
        if watch.scan["errors"]:
            watch.scan["run_id"] = run_id
        watch.save()
        watch.publish()
    return not watch.scan["errors"]


def _scan_reviews(watch, process, wake_only, force_scan):
    worker = watch.worker
    try:
        worker._login()
        if worker.github_app:
            watch.slug = worker.actor.removesuffix("[bot]").lower()
    except Exception:
        watch.scan["source"] = "login_failed"
        raise
    watch.decisions()
    candidates = {} if wake_only else {key: (row["repo"], row["number"]) for key, row in watch.rows.items()}
    hints = {}
    for path in _messages(watch.root, "review-events"):
        hint = _read_json(path, max_bytes=1024)
        if isinstance(hint, dict) and watch.allowed(hint.get("repo")):
            repo, number = hint["repo"].lower(), hint.get("number")
            if type(number) is int and number > 0:
                key = f"{repo}#{number}"
                candidates[key] = (repo, number)
                hints[key] = path
                continue
        path.unlink(missing_ok=True)
    if not wake_only:
        try:
            candidates.update(watch.discover(force=force_scan))
        except Exception:
            watch.scan["source"] = "search_failed"
            raise
    # Frequent deliveries for one PR must not displace quiet PRs from the regular rotation.
    cursor_key = "wake_cursor" if wake_only else "cursor"
    cursor = watch.state.get(cursor_key, "")
    keys = sorted(candidates, key=lambda key: (key <= cursor, key))[:watch.config["scan_limit"]]
    watch.scan.update(total=len(candidates), selected=len(keys))
    unchanged = set() if force_scan else watch.unchanged(keys, hints)
    for key in keys:
        watch.now = watch.clock()
        watch.state[cursor_key] = key
        # An earlier review in this batch may have taken us past a deadline.
        if key in unchanged and watch.idle(key):
            continue
        # Consume before fetching. A newer delivery during the fetch must wake us again.
        if key in hints:
            hints[key].unlink(missing_ok=True)
        try:
            job = watch.inspect(*candidates[key], force=force_scan or key in hints)
        except GitHubError as exc:
            watch.scan["errors"] += 1
            watch.record("read_failed", *candidates[key])
            worker.emit("review_scan_failed", pull=key, reason=str(exc))
            continue
        # A transient read failure must leave this candidate available even
        # after discovery moves to a later page. Handled 404/410 reads finish here too.
        watch.state.get("auto_scan", {}).get("backlog", {}).pop(key, None)
        if job:
            job.run(process)
            if key != keys[-1]:
                # Clear the in-flight status before the next network lookup.
                watch.publish()
