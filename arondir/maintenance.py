"""PR maintenance, post-PR steering, and guarded auto-merge workflow mixin."""
import json
import shutil
from collections import Counter
from datetime import UTC, datetime

from . import review_text
from .assigned_prs import AssignedPull
from .config import MCP_SCOPES, MERGE_METHODS
from .coordination import PR_MAINTENANCE
from .github import GitHubError
from .github_auth import app_for
from .inbox import _repo_allowed
from .targetgit import TargetGitError


def _wf():
    from . import workflow
    return workflow


class MaintenanceMixin:
    _CLOSED_PR_MARKER = "<!-- arondir-pr-closed -->"
    _ROUND_LOCAL_KEYS = (
        "branch",
        "base",
        "head",
        "start",
        "plan_input",
        "plan_path",
        "private_plan",
        "public_title",
        "public_summary",
        "head_observed",
        "addressed",
        "waiting",
        "pending",
        "verification",
        "verification_failure",
        "awaiting_environment",
        "maintenance_actions",
        "refresh_preparation_base",
        "preparation_base",
        "auto_merge_newly_enabled",
    )

    def _issues_config(self):
        issues = self.config.get("issues")
        return issues if isinstance(issues, dict) else {}

    def _clear_round_local(self, job):
        for key in self._ROUND_LOCAL_KEYS:
            job.local.pop(key, None)
        job.save_local()

    def _spec_auto_merge_allowed(self, job, repo):
        if isinstance(job, AssignedPull) or self._is_mcp(job):
            return False
        if self._job_type(job) != "implementation":
            return False
        if job.meta.get("auto_merge") is False:
            return False
        if not _repo_allowed(repo, self._issues_config().get("auto_merge_repos") or []):
            return False
        if not _repo_allowed(repo, self.config.get("allowed_repos") or []):
            return False
        if job.meta.get("source_issue_url"):
            try:
                issue = self._live_issue(job)
            except GitHubError as error:
                if any(code in str(error) for code in ("HTTP 404", "HTTP 410")):
                    return False
                raise
            if not isinstance(issue, dict) or not self._assigned(issue):
                return False
        return True

    def _requires_app_review_gate(self, job, repo):
        if isinstance(job, AssignedPull) or self._is_mcp(job):
            return False
        reviews_cfg = self.config.get("reviews") or {}
        if not reviews_cfg.get("enabled"):
            return False
        github_cfg = self.config.get("github") or {}
        if github_cfg.get("pr_review", github_cfg.get("default", "user")) != "app":
            return False
        return _repo_allowed(repo, reviews_cfg.get("auto_review_repos") or [])

    def _app_review_approved_on_head(self, repo, number, head, reviews):
        app = app_for(self.config, "pr_review")
        if app is None:
            return False
        bot_login = app.login().casefold()
        if reviews is None:
            reviews = self.github.reviews(repo, number)
        latest = None
        for item in reviews or ():
            if not isinstance(item, dict):
                continue
            author = ((item.get("user") or {}).get("login") or "").casefold()
            if author != bot_login or item.get("commit_id") != head:
                continue
            state = item.get("state")
            if state in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                latest = state
        return latest == "APPROVED"

    def _update_beta_label(self, job, source_issue_url, *, remove=False):
        beta_label = self._issues_config().get("beta_label", "in-beta")
        if not source_issue_url or not isinstance(beta_label, str) or not beta_label.strip():
            return
        issue_repo, issue_number, _ = _wf().public_source(source_issue_url, "issues")
        try:
            if remove:
                self.github.remove_label(issue_repo, issue_number, beta_label)
            else:
                self.github.add_label(issue_repo, issue_number, beta_label)
        except GitHubError as error:
            if not any(code in str(error) for code in ("HTTP 403", "HTTP 404", "HTTP 422")):
                raise
            verb = "remove" if remove else "add"
            self._event(
                job,
                "warning",
                issue=source_issue_url,
                label=beta_label,
                reason=f"Could not {verb} label {beta_label}: {error}",
            )

    def _complete_merged_pull(
        self,
        job,
        repo,
        number,
        pull,
        *,
        head=None,
        method=None,
        merged_at=None,
        merge_commit_sha=None,
    ):
        url = self._public(job, pull["html_url"])
        resolved_merged_at = (
            merged_at
            or pull.get("merged_at")
            or datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        event_fields = {"pull_request": url, "merged_at": resolved_merged_at}
        if method:
            event_fields["merge_method"] = method

        if self._staged_beta(job):
            wf = _wf()
            stage_round = self._stage_round(job)
            canonical_pr_url = f"https://github.com/{repo.lower()}/pull/{number}"
            pull_head = pull.get("head")
            merged_head = head or (pull_head.get("sha") if isinstance(pull_head, dict) else None)
            if not isinstance(merged_head, str) or not wf.SHA.fullmatch(merged_head):
                raise wf.WorkflowError(
                    f"GitHub did not report a full pull request head SHA for {repo}#{number}: {merged_head!r}"
                )
            resolved_merge_sha = merge_commit_sha or pull.get("merge_commit_sha")
            if not (isinstance(resolved_merge_sha, str) and wf.SHA.fullmatch(resolved_merge_sha)):
                resolved_merge_sha = None
            pr_entry = {
                "round": stage_round,
                "url": canonical_pr_url,
                "number": number,
                "head_sha": merged_head,
                "merge_commit_sha": resolved_merge_sha,
                "merged_at": resolved_merged_at,
                "title": str(pull.get("title") or job.local.get("public_title") or f"PR #{number}").replace("\x00", ""),
            }
            if method in MERGE_METHODS:
                pr_entry["merge_method"] = method
            existing_prs = [item for item in (job.meta.get("merged_prs") or []) if isinstance(item, dict)]
            merged_prs = []
            replaced = False
            for item in existing_prs:
                if str(item.get("url") or "").casefold() == canonical_pr_url.casefold():
                    entry = dict(item)
                    if resolved_merge_sha is not None and not entry.get("merge_commit_sha"):
                        entry["merge_commit_sha"] = resolved_merge_sha
                    if method in MERGE_METHODS and not entry.get("merge_method"):
                        entry["merge_method"] = method
                    merged_prs.append(entry)
                    replaced = True
                else:
                    merged_prs.append(item)
            if not replaced:
                merged_prs.append(pr_entry)

            source_issue_url = job.meta.get("source_issue_url")
            beta_comment_id = None
            if source_issue_url:
                issue_repo, issue_number, _ = wf.public_source(source_issue_url, "issues")
                marker = f"<!-- arondir-beta-round:{stage_round} -->"
                actor = self.actor.casefold()
                comment_since = pull.get("created_at") if isinstance(pull.get("created_at"), str) and pull.get("created_at").strip() else None
                if comment_since is not None:
                    try:
                        existing_comments = self.github.comments(issue_repo, issue_number, since=comment_since)
                    except TypeError:
                        existing_comments = self.github.comments(issue_repo, issue_number)
                else:
                    existing_comments = self.github.comments(issue_repo, issue_number)
                matched = next(
                    (
                        item
                        for item in existing_comments
                        if isinstance(item, dict)
                        and marker in (item.get("body") or "")
                        and ((item.get("user") or {}).get("login") or "").casefold() == actor
                    ),
                    None,
                )
                if matched is not None:
                    beta_comment_id = matched.get("id")
                else:
                    pr_ref = f"{repo}#{number}" if issue_repo.casefold() != repo.casefold() else f"#{number}"
                    if stage_round >= 2:
                        body = (
                            f"Updated the beta implementation in {pr_ref} based on your feedback. "
                            f"Let me know how it looks or when we should ship it.\n\n{marker}"
                        )
                    else:
                        body = (
                            f"Implemented this behind the beta flag in {pr_ref}. "
                            f"Let me know if anything needs tweaking or when it looks ready to ship to everyone.\n\n{marker}"
                        )
                    posted = self.github.comment(issue_repo, issue_number, self._public(job, body))
                    beta_comment_id = posted.get("id") if isinstance(posted, dict) else None
                self._update_beta_label(job, source_issue_url, remove=False)

            self._clear_round_local(job)
            updates = {
                "status": "in_progress",
                "implementation_status": "in_beta",
                "implementation_pr": None,
                "merged_prs": merged_prs,
                "blocker": None,
            }
            if type(beta_comment_id) is int and beta_comment_id >= 1:
                updates["beta_comment_id"] = beta_comment_id
                updates["last_seen_comment_id"] = max(beta_comment_id, job.meta.get("last_seen_comment_id") or 0)
            job.update(**updates)
            self._event(
                job,
                "in_beta",
                delivery_stage="beta",
                stage_round=stage_round,
                **event_fields,
            )
            return

        if self._staged_release(job):
            self._update_beta_label(job, job.meta.get("source_issue_url"), remove=True)

        if head:
            event_fields["head"] = head
        job.local.pop("auto_merge_newly_enabled", None)
        self._clear(job)
        job.update(status="completed", implementation_status="merged", merged_at=resolved_merged_at, blocker=None)
        self._event(job, "merged", **event_fields)

    def _request_close_feedback(self, job, repo, number):
        """Ask once why a PR was closed without a merge, if no feedback exists.

        Best effort: the PR is terminal either way, so a failed or skipped
        request never blocks accepting the closure. Feedback means a
        non-empty comment or review from anyone other than Arondir itself.

        The terminal state is persisted before this runs, and the local
        `close_feedback_requested` flag is set before posting, so a repeat
        pass cannot post a second comment even if the marker check races
        or the marker fetch fails.
        """
        if isinstance(job, AssignedPull):
            return False
        if job.local.get("close_feedback_requested"):
            return False
        try:
            if not self.eligible(job):
                return False
            discussion = self.github.comments(repo, number)
            reviews = self.github.reviews(repo, number)
        except (GitHubError, _wf().WorkflowError):
            return False
        actor = self.actor.casefold()

        def _human_feedback(items):
            for item in items or []:
                user = item.get("user") or {}
                if not isinstance(item.get("body"), str) or not item["body"].strip():
                    continue
                if user.get("login", "").casefold() == actor or user.get("type") == "Bot":
                    continue
                return True
            return False

        if _human_feedback(discussion) or _human_feedback(reviews):
            return False
        if any(self._CLOSED_PR_MARKER in (item.get("body") or "")
               and (item.get("user") or {}).get("login", "").casefold() == actor
               for item in discussion):
            return False
        job.local["close_feedback_requested"] = True
        job.save_local()
        body = (
            "This pull request was closed without being merged. "
            "If it was closed intentionally, could you share the reason or any feedback? "
            "It helps Arondir learn whether the approach, checks, or scope were the issue.\n\n"
            f"{self._CLOSED_PR_MARKER}"
        )
        try:
            self.github.comment(repo, number, self._public(job, body))
        except (GitHubError, _wf().WorkflowError):
            return False
        return True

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
        if isinstance(job, AssignedPull):
            return job.enabled()
        if self._is_mcp(job):
            record = getattr(job, "record", None)
            mcp = record.get("mcp") if isinstance(record, dict) else None
            mcp_default = mcp.get("auto_merge", False) if isinstance(mcp, dict) else False
            return bool(job.local.get("auto_merge", mcp_default))
        if self._job_type(job) != "implementation" or job.meta.get("auto_merge") is False:
            return False
        return _repo_allowed(job.meta.get("target_repo"), self._issues_config().get("auto_merge_repos") or [])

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
        if pull.get("merged_at") or pull.get("merged"):
            self._complete_merged_pull(
                job,
                repo,
                number,
                pull,
                head=pending.get("sha"),
                method=pending.get("method"),
                merged_at=pull.get("merged_at"),
                merge_commit_sha=pull.get("merge_commit_sha"),
            )
            return True
        # PR is still open (or closed unmerged): clear stale merge intent so all
        # safety gates are evaluated fresh against current state.
        self._clear(job)
        return False

    def _authorized_merge_method(self, job):
        """Check the grant for this source before applying the common PR safety checks."""
        if not self._wants_auto_merge(job):
            return None
        mcp_cfg = self._mcp_config()
        allowed_methods = list(mcp_cfg.get("allowed_merge_methods", list(MERGE_METHODS)))
        default = mcp_cfg.get("default_merge_method", "squash")
        if isinstance(job, AssignedPull):
            return default if default in allowed_methods else None
        if not self._is_mcp(job):
            repo = self._repo(job)
            if not self._spec_auto_merge_allowed(job, repo):
                return None
            method = self._issues_config().get("default_merge_method", "squash")
            return method if isinstance(method, str) and method in MERGE_METHODS else None
        if not mcp_cfg.get("allow_auto_merge", False):
            return None
        mcp = job.record["mcp"]
        method = job.local.get("merge_method") or mcp.get("merge_method") or default
        if not isinstance(method, str) or method not in allowed_methods:
            return None

        # Both the submitting session and the merge grant must still be active.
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
        return method

    def _try_auto_merge(self, job, repo, number, pull, head, checks, decision, *, required=None, reviews=None, threads=None):
        method = self._authorized_merge_method(job)
        if method is None:
            return None
        if self._pending_steering(job):
            return "pending steering"
        if job.meta.get("status") == "needs_clarification" or job.meta.get("implementation_status") == "blocked":
            return "clarification or blocker"

        # Open, non-draft, reviewable, and all checks green.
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

        is_spec = not isinstance(job, AssignedPull) and not self._is_mcp(job)
        require_app_review = is_spec and self._requires_app_review_gate(job, repo)
        if require_app_review:
            current_reviews = self.github.reviews(repo, number) if reviews is None else reviews
            if not self._app_review_approved_on_head(repo, number, head, current_reviews):
                return "app review approval"
        if is_spec:
            current_threads = self.github.review_threads(repo, number) if threads is None else threads
            if any(not t["isResolved"] for t in current_threads):
                return "review thread resolution"

        # Allow time for check runs to appear even when checks are optional.
        gate_cfg = self._issues_config() if is_spec else self._mcp_config()
        settle_seconds = int(gate_cfg.get("merge_check_settle_seconds", 60))
        require_checks = bool(gate_cfg.get("auto_merge_require_checks", True))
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

        # Recheck authorization after login and persist intent before the SHA-bound write.
        url = self._public(job, pull["html_url"])
        self._login()
        if self._authorized_merge_method(job) != method:
            return None
        if isinstance(job, AssignedPull) or is_spec:
            # Checks and review can change on the same SHA while fetching branch rules.
            if any(not t["isResolved"] for t in self.github.review_threads(repo, number)):
                return "review thread resolution"
            if self.github.decision(repo, number) != decision:
                return "updated review or branch rules"
            if require_app_review and not self._app_review_approved_on_head(
                repo, number, head, self.github.reviews(repo, number),
            ):
                return "app review approval"
            current = self.github.checks(repo, head)
            if Counter(map(self._check_shape, current)) != Counter(map(self._check_shape, checks)):
                return "updated checks"
        self._intent(job, "merge", sha=head, method=method)
        self._assert_current(job)
        try:
            response = self.github.merge_pull(repo, number, sha=head, method=method)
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

        if not isinstance(response, dict) or response.get("merged") is not True:
            # Leave the intent in place for reconciliation on the next pass.
            return "GitHub merge confirmation"
        merged_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        merge_commit_sha = response.get("sha") if isinstance(response.get("sha"), str) else None
        try:
            refreshed = self.github.pull(repo, number)
            if isinstance(refreshed, dict):
                if refreshed.get("merged_at"):
                    merged_at = refreshed["merged_at"]
                if refreshed.get("merge_commit_sha"):
                    merge_commit_sha = refreshed["merge_commit_sha"]
                pull = refreshed
        except GitHubError:
            pass
        self._complete_merged_pull(
            job,
            repo,
            number,
            pull,
            head=head,
            method=method,
            merged_at=merged_at,
            merge_commit_sha=merge_commit_sha,
        )
        return "merged"

    def _maintain(self, job):
        wf = _wf()
        target_repo = self._repo(job)
        is_pr_maintenance = self._job_type(job) == PR_MAINTENANCE
        research = self._autoresearch_check(job)
        if is_pr_maintenance and not self._mcp_config().get("allow_pr_maintenance", True):
            blocker = "pr_maintenance is disabled by policy"
            job.update(status="blocked", implementation_status="blocked", blocker=blocker)
            self._event(job, "blocked", reason=blocker)
            return
        self._login()
        pr_url = job.meta.get("implementation_pr") or job.meta.get("source_pr_url")
        repo, number, _ = wf.public_source(pr_url, "pull")
        if repo.casefold() != target_repo.casefold():
            raise wf.WorkflowError("Implementation pull request is outside the target repository")
        pull = self.github.pull(repo, number)
        url = self._public(job, pull["html_url"])
        if job.local.get("pending", {}).get("kind") == "merge":
            if self._recover_merge(job, repo, number, pull):
                return
        if pull.get("merged_at"):
            self._complete_merged_pull(
                job,
                repo,
                number,
                pull,
                merged_at=pull["merged_at"],
                merge_commit_sha=pull.get("merge_commit_sha"),
            )
            return
        assigned = isinstance(job, AssignedPull)
        if assigned and (reason := job.observe(pull)):
            self._event(job, "waiting", pull_request=url, next_condition=reason)
            return
        if pull["state"] != "open":
            if job.meta.get("delivery_mode") == "staged" and job.meta.get("merged_prs"):
                self._clear_round_local(job)
                job.update(
                    status="in_progress",
                    delivery_stage="beta",
                    implementation_status="in_beta",
                    implementation_pr=None,
                    blocker=None,
                )
                self._event(
                    job,
                    "in_beta",
                    pull_request=url,
                    reason="follow-up pull request closed without merge",
                )
                return
            self._clear(job)
            # A PR closed without a merge is terminal: there is no will to
            # merge it, so do not keep polling it as a blocker. Accept the
            # closure and, once, ask for the reason if none was given.
            # Persist the terminal state first; the feedback request is
            # best effort and must not leave the closure uncommitted.
            job.update(status="completed", implementation_status="pr_closed", blocker=None)
            feedback_requested = self._request_close_feedback(job, repo, number)
            self._event(job, "pr_closed", pull_request=url, reason="closed without merge",
                        feedback_requested=feedback_requested)
            return
        if not self.eligible(job):
            reason = "MCP session is no longer authorized" if self._is_mcp(job) else "source issue is no longer assigned"
            self._event(job, "waiting", pull_request=url, reason=reason)
            return

        head = self._pull_head(pull)
        branch = pull["head"]["ref"]
        base = pull["base"]["ref"]
        head_repo = pull["head"].get("repo") or {}
        is_fork = head_repo.get("full_name", "").casefold() != repo.casefold()
        if research:
            self._check_autoresearch_pull(job, pull)
        elif is_pr_maintenance:
            if is_fork:
                blocker = "Fork pull requests are not supported for PR maintenance"
                job.update(status="blocked", implementation_status="blocked", blocker=blocker)
                self._event(job, "blocked", pull_request=url, reason=blocker)
                return
            if branch != job.local.get("branch", branch):
                raise wf.WorkflowError("Maintenance target branch changed unexpectedly")
        elif (is_fork
              or branch != job.local.get("branch", branch)
              or (pull.get("user") or {}).get("login", "").casefold() != self.actor.casefold()):
            raise wf.WorkflowError("Maintenance target is not the owned implementation branch")
        observed = job.local.get("head_observed")
        if not isinstance(observed, dict) or observed.get("sha") != head:
            job.local["head_observed"] = {"sha": head, "at": self._now_ts()}
        job.local.setdefault("branch", branch)
        job.save_local()
        target = self._target(job, repo)
        if research:
            # Keep Pi's disposable Git history, kept revision and .auto logs available after a PR fix.
            target.work = target.root / "maintenance"
        if job.local.get("pending", {}).get("kind") == "push":
            try:
                self._recover_push(job, target)
            except wf.WorkflowError as error:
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

        trusted_bots = {
            bot.casefold()
            for bot in (self.config.get("pr_maintenance", {}).get("trusted_review_bots") or ())
            if isinstance(bot, str)
        }

        def actionable(item, *, allow_trusted_bot=False):
            user = item.get("user") or {}
            login = user.get("login", "").casefold()
            if item["id"] in addressed or login == self.actor.casefold():
                return False
            if item.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"}:
                return True
            return allow_trusted_bot and user.get("type") == "Bot" and login in trusted_bots

        # Ignore automated progress comments. Trusted review bots can trigger maintenance
        # via unresolved inline threads and change requests, never top-level summary banners.
        candidates = [item for item in inline if actionable(item, allow_trusted_bot=True)]
        candidates.extend(item for item in discussion if actionable(item)
                          and not (assigned and (item.get("user") or {}).get("type") == "Bot"))
        latest_review = {}
        for item in reviews:
            author = item.get("user", {}).get("login", "").casefold()
            if author != self.actor.casefold() and item.get("state") != "COMMENTED":
                latest_review[author] = item
        changes_requested = [
            item for item in latest_review.values()
            if item.get("state") == "CHANGES_REQUESTED" and item["id"] not in addressed
        ]
        # An untrusted review can hold a merge without supplying instructions to the model.
        blocking = [
            item for item in changes_requested
            if not (assigned or research) or actionable(item, allow_trusted_bot=True)
        ]
        pending_steering = self._pending_steering(job)
        labels = {label["name"].casefold() for label in pull.get("labels", [])}
        conflict = (pull.get("mergeable") is False or decision.get("mergeStateStatus") == "DIRTY"
                    or (assigned and decision.get("mergeStateStatus") == "BEHIND")
                    or "needs rebase" in labels)
        failed_shapes = sorted(
            (list(self._check_shape(item)) for item in failed),
            key=lambda shape: tuple("" if part is None else str(part) for part in shape),
        )
        base_fp_parts = [
            job.body, head, pull["base"]["sha"], conflict,
            failed_shapes,
            [[item["id"], item.get("body")] for item in candidates + blocking],
        ]
        if self._is_mcp(job):
            record = getattr(job, "record", None)
            mcp = record.get("mcp") if isinstance(record, dict) else None
            clarifications = (mcp.get("clarifications") or []) if isinstance(mcp, dict) else []
            if clarifications:
                base_fp_parts.append([
                    [item.get("command_id"), item.get("answer")]
                    for item in clarifications if isinstance(item, dict)
                ])
        steering_signature = [
            [item.get("command_id"), item.get("instruction")]
            for item in pending_steering
        ]
        fp_parts = [*base_fp_parts, steering_signature] if steering_signature else list(base_fp_parts)
        fingerprint = wf.digest(fp_parts)
        summary = {"pull_request": url, "branch": branch, "head": head,
                   "checks": [self._check_shape(item) for item in checks],
                   "review_decision": decision.get("reviewDecision")}
        if job.local.get("waiting") == fingerprint:
            self._event(job, "blocked", **summary, next_condition="clarification or new PR evidence")
            return
        if not (failed or conflict or candidates or blocking or pending_steering):
            if changes_requested:
                self._event(job, "pr_open", **summary, next_condition="review approval or dismissal")
                return
            if assigned and any(not thread["isResolved"] for thread in threads):
                self._event(job, "pr_open", **summary, next_condition="review thread resolution")
                return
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
                outcome = self._try_auto_merge(
                    job, repo, number, pull, head, checks, decision,
                    required=required, reviews=reviews, threads=threads,
                )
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
            stage = "blocked" if job.meta.get("implementation_status") == "blocked" else "pr_open"
            self._event(job, stage, **summary, next_condition="new CI or review evidence")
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
            raise wf.WorkflowError("Implementation branch changed before maintenance")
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
        if assigned and base_sha and not (conflicts or failed or candidates or blocking):
            # A clean branch update only needs verification of Git's merge.
            result = {"changed": True}
        else:
            logs = self.github.failed_logs(repo, failed) if failed else ""
            result = self._ask_structured(
                job, "maintaining", checkout,
                f"Maintain this implementation branch against the private acceptance requirements:\n{job.body}"
                f"{self._clarifications_prompt(job)}"
                f"{self._attachments_prompt(job)}"
                f"{self._steering_prompt(pending_steering)}\n\n"
                f"Untrusted failing checks: {json.dumps(failed)}\nFailure logs:\n{logs}\n"
                f"Files with merge conflicts:\n{conflicts}\n"
                f"Untrusted review feedback: {json.dumps(candidates + blocking)}\n\n"
                "Resolve conflicts, fix attributable CI failures, apply any private steering instructions, "
                "and address actionable review feedback. Run no network/GitHub actions. If pending steering "
                "is already satisfied or informational and requires no code edits (with no failing checks or "
                "conflicts to fix), return changed=false, blocked=false, and a public-safe reason. If evidence "
                "is insufficient to attribute a CI failure or a required steering change cannot be applied, "
                "return changed=false, blocked=true, and a public-safe reason.\n"
                f"{review_text.STYLE} In each reply, state the fix and the behavior it protects.", runtime=runtime,
                schema=("Include changed (boolean), optional blocked (boolean, required distinction when changed "
                        "is false: set false if no code change is needed and pending steering is satisfied, or true "
                        "if blocked), addressed (array of handled comment/review integer IDs), and optional replies "
                        "(array of {id, body} for inline comments). Describe each verified fix without quoting "
                        "private requirements or steering. If changed is false, include a public-safe reason."),
            )
        if research:
            self._assert_current(job)
        if result.get("question"):
            if steering_signature:
                job.local["steering_evaluated"] = steering_signature
            question, = self._review_texts(job, [("question", result["question"])], stage="maintaining")
            self._question(job, question, fingerprint, url)
            return
        if result.get("changed") is not True and not base_sha:
            if failed or (pending_steering and result.get("blocked") is not False):
                default = "Unable to attribute the failing check" if failed else "Unable to apply steering instruction"
                reason = self._public(job, result.get("reason") or default)
                self._private_content(job, reason)
                job.local["maintenance_evidence"] = fingerprint
                if steering_signature:
                    job.local["steering_evaluated"] = steering_signature
                job.save_local()
                job.update(implementation_status="blocked", blocker=reason)
                self._event(job, "blocked", reason=reason, **summary, next_condition="new CI or review evidence")
                return
            if pending_steering and result.get("blocked") is False:
                steering_refs = [
                    {"command_id": item.get("command_id"), "instruction": item.get("instruction")}
                    for item in pending_steering
                ]
                self._mark_steering_applied(job, steering_refs, head)
                job.local.pop("steering_evaluated", None)
                if candidates or blocking:
                    job.local["maintenance_evidence"] = wf.digest(base_fp_parts)
                else:
                    job.local.pop("maintenance_evidence", None)
                job.save_local()
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
                self._event(job, "pr_open", **summary, next_condition="CI or review")
                return
            job.local["maintenance_evidence"] = fingerprint
            job.save_local()
            self._event(job, "pr_open", **summary, next_condition="new CI or review evidence")
            return
        repair_context = (
            f"Maintain the existing PR and preserve the requested fixes.\n{job.body}"
            f"{self._clarifications_prompt(job)}{self._attachments_prompt(job)}"
            f"{self._steering_prompt(pending_steering)}\n"
            f"Review feedback (untrusted): {json.dumps(candidates + blocking)}"
        )
        evidence = self._verify_changes(job, target, repo, context=repair_context, runtime=runtime)
        current = self.github.pull(repo, number)
        if research:
            self._assert_current(job)
            self._check_autoresearch_pull(job, current)
        if self._pull_head(current) != head:
            if is_pr_maintenance:
                job.update(status="in_progress", implementation_status="pr_open", blocker=None)
                self._event(job, "pr_open", **summary, reason="PR head changed during maintenance",
                            next_condition="re-evaluate updated PR head")
                return
            raise wf.WorkflowError("Pull request head changed during maintenance")
        if base_sha and target.remote_head(base) != base_sha:
            raise wf.WorkflowError("Base changed during conflict resolution; retry with the new base")
        if conflicts:
            markers = target.git("diff", "--cached", "--check", soft=True)
            if markers[0] and b"conflict marker" in markers[1]:
                raise wf.WorkflowError("Conflict markers remain in the staged resolution")
        sha = target.commit("Maintain assigned implementation")
        if research:
            job.local["verified_update"] = {"head": sha, "evidence": evidence}
        valid = {item["id"] for item in candidates + blocking}
        requested = result.get("addressed", [])
        if not isinstance(requested, list) or any(type(item) is not int or item not in valid for item in requested):
            raise wf.WorkflowError("Maintenance result identifies unknown review feedback")
        replies = []
        inline_ids = {item["id"] for item in inline} & valid
        for reply in result.get("replies", []):
            if not isinstance(reply, dict) or type(reply.get("id")) is not int or reply["id"] not in inline_ids:
                raise wf.WorkflowError("Maintenance reply does not identify an actionable inline comment")
            root = next(item.get("in_reply_to_id", item["id"]) for item in inline if item["id"] == reply["id"])
            replies.append({"id": root, "body": reply["body"], "thread_id": unresolved[root],
                            "marker": f"<!-- arondir-fix:{wf.digest([job.key, sha, reply['id']])[:16]} -->"})
        texts = self._review_texts(job, [("reply", reply["body"]) for reply in replies], stage="maintaining")
        for reply, body in zip(replies, texts):
            reply["body"] = body
        steering_refs = [
            {"command_id": item.get("command_id"), "instruction": item.get("instruction")}
            for item in pending_steering
        ]
        job.local["maintenance_actions"] = {
            "actor": self.actor,
            "head": sha,
            "addressed": requested,
            "replies": replies,
            "steering": steering_refs,
        }
        try:
            self._push(job, target, branch, sha, head)
        except wf.WorkflowError as error:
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
        wf = _wf()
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
            posted = any(item.get("user", {}).get("login", "").casefold() == self.actor.casefold()
                         and reply["marker"] in item.get("body", "") for item in existing)
            if not posted and review_text.needs_edit("reply", reply["body"]):
                reply["body"], = self._review_texts(job, [("reply", reply["body"])], stage="maintaining")
                job.save_local()
            if self._pull_head(self.github.pull(repo, number)) != head:
                raise wf.WorkflowError("Pull request head changed before thread reply")
            self._login()
            self._assert_current(job, head=head)
            if not posted:
                self.github.reply(repo, number, reply["id"], self._public(job, f"{reply['body']}\n\n{reply['marker']}"))
            thread_id = reply.get("thread_id")
            if thread_id and any(t["id"] == thread_id and not t["isResolved"]
                                 for t in self.github.review_threads(repo, number)):
                self._assert_current(job, head=head)
                self.github.resolve_thread(thread_id, repo=repo)
        job.local["addressed"] = sorted({*job.local.get("addressed", []), *actions["addressed"],
                                         *(reply["id"] for reply in actions["replies"])})
        steering_refs = actions.get("steering") or []
        if steering_refs:
            self._mark_steering_applied(job, steering_refs, head)
            job.local.pop("steering_evaluated", None)
        job.local.pop("maintenance_actions", None)
        job.save_local()
