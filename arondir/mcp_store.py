"""MCP inbox ingestion, job projection, and MCP job store mixin."""

from __future__ import annotations

import os
import re
import shutil
import stat
from typing import TYPE_CHECKING

from arondir.autoresearch_store import (
    _atomic_write_json,
    _read_json_file,
    request_cancel as request_autoresearch_cancel,
)
from arondir.config import MCP_SCOPES, MERGE_METHODS
from arondir.inbox import SCHEMA_VERSION, InboxError, _is_valid_id, _read_json, _repo_allowed, is_session_revoked

_RECORD_FILE_RE = re.compile(r"^([0-9a-f]{64})\.json\Z")
_MCP_INDEX_FILENAME = "mcp-keys.json"

if TYPE_CHECKING:
    from arondir.coordination import Job


def _coord():
    from . import coordination
    return coordination


class McpStoreMixin:
    def _mcp_config(self) -> dict:
        mcp = self.config.get("mcp")
        return mcp if isinstance(mcp, dict) else {}

    def _check_mcp_repo(self, repo: str, session_repos: list[str] | None, role: str = "target") -> None:
        self._check_allowed(repo, role)
        if session_repos is not None:
            allowed_session = {p.lower() for p in session_repos if isinstance(p, str)}
            if repo not in allowed_session and f"{repo.split('/')[0]}/*" not in allowed_session:
                raise ValueError(f"{role} repository {repo} is outside session_repos")

    def _classify_record_for_index(self, key: str, record: dict) -> str:
        c = _coord()
        if record.get("source") == "mcp" and isinstance(record.get("meta"), dict):
            job = c.Job(self, key, record["meta"], record.get("body", ""), record=record)
            return "terminal_mcp" if self._is_terminal(job) else "active_mcp"
        return "non_mcp"

    def _load_mcp_index(self) -> dict[str, list]:
        cached = getattr(self, "_mcp_index_mem", None)
        if isinstance(cached, dict):
            return cached
        index: dict[str, list] = {}
        index_path = self.records.parent / _MCP_INDEX_FILENAME
        try:
            raw = _read_json_file(index_path, missing_ok=True)
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
            for key, val in raw["entries"].items():
                if (
                    isinstance(key, str)
                    and len(key) == 64
                    and isinstance(val, list)
                    and len(val) == 3
                    and val[0] in {"active_mcp", "terminal_mcp", "non_mcp"}
                    and type(val[1]) is int
                    and type(val[2]) is int
                ):
                    index[key] = val
        self._mcp_index_mem = index
        return index

    def _persist_mcp_index(self, index: dict[str, list]) -> None:
        self._mcp_index_mem = index
        try:
            _atomic_write_json(self.records.parent, _MCP_INDEX_FILENAME, {"schema_version": SCHEMA_VERSION, "entries": index})
        except OSError:
            pass

    def _note_record_saved(self, key: str, record: dict) -> None:
        if not isinstance(key, str) or len(key) != 64:
            return
        index = self._load_mcp_index()
        path = self.records / f"{key}.json"
        try:
            st = path.stat(follow_symlinks=False)
        except OSError:
            return
        kind = self._classify_record_for_index(key, record)
        entry = [kind, st.st_mtime_ns, st.st_size]
        if index.get(key) != entry:
            index[key] = entry
            self._persist_mcp_index(index)

    def _mcp_jobs(self, *, active_only: bool = False):
        # Record timestamps and their classifications must be from the same save.
        with self._index_lock:
            yield from self._indexed_jobs(active_only=active_only)

    def _indexed_jobs(self, *, active_only: bool):
        c = _coord()
        if not self.records.is_dir():
            return
        index = self._load_mcp_index()
        disk_stats: dict[str, tuple[int, int]] = {}
        with os.scandir(self.records) as it:
            for entry in it:
                match = _RECORD_FILE_RE.fullmatch(entry.name)
                if not match:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                disk_stats[match[1]] = (st.st_mtime_ns, st.st_size)

        dirty = False
        stale_keys = [key for key in index if key not in disk_stats]
        for key in stale_keys:
            del index[key]
            dirty = True

        loaded_records: dict[str, dict] = {}
        try:
            for key in sorted(disk_stats):
                mtime_ns, size = disk_stats[key]
                cached_entry = index.get(key)
                if cached_entry is not None and cached_entry[1] == mtime_ns and cached_entry[2] == size:
                    kind = cached_entry[0]
                else:
                    record = self._record(key)
                    loaded_records[key] = record
                    kind = self._classify_record_for_index(key, record)
                    index[key] = [kind, mtime_ns, size]
                    dirty = True
                if kind == "non_mcp":
                    continue
                if active_only and kind != "active_mcp":
                    continue
                record = loaded_records.get(key)
                if record is None:
                    record = self._record(key)
                if record.get("source") == "mcp" and isinstance(record.get("meta"), dict):
                    yield c.Job(self, key, record["meta"], record.get("body", ""), record=record)
        finally:
            if dirty:
                self._persist_mcp_index(index)

    def _find_mcp_job(self, job_id: str) -> Job | None:
        for job in self._mcp_jobs():
            if job.mcp_id == job_id or job.key == job_id:
                return job
        return None

    def _mcp_actionable(self, job: Job) -> bool:
        c = _coord()
        if not job.is_mcp or not self._owned(job) or self._is_terminal(job):
            return False
        if job.meta["work_type"] not in self.registered_work_types:
            return False
        if job.meta["work_type"] == c.PR_MAINTENANCE:
            return (
                job.meta.get("status") == c.ACTIVE
                and job.meta.get("implementation_status") in {"queued", "planning"}
            )
        return self._runnable(job)

    @staticmethod
    def _mcp_has_urgent_update(job: Job) -> bool:
        if not job.is_mcp:
            return False
        mcp = job.record.get("mcp") if isinstance(job.record.get("mcp"), dict) else {}
        pending_steering = [
            [item.get("command_id"), item.get("instruction")]
            for item in (mcp.get("steering") or [])
            if isinstance(item, dict)
            and item.get("applied") is not True
            and (item.get("status") is None or item.get("status") == "pending")
        ]
        if pending_steering and job.local.get("steering_evaluated") != pending_steering:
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
        now = _coord()._now()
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
            "run_ids": [rid for rid in (mcp.get("run_ids") or []) if isinstance(rid, str)][-50:],
            "created_at": mcp.get("created_at") or job.meta.get("created_at"),
            "updated_at": now,
        }
        self.inbox.write_job_projection(projection)

    def ingest_inbox(self) -> int:
        """Drain due inbox/pending/ commands, validate them, update MCP jobs, and write projections."""
        if not self.inbox.due_pending_files():
            return 0
        return self.inbox.drain_pending(self._handle_inbox_command, busy_ids=self.in_flight)

    def _handle_inbox_command(self, cmd: dict) -> tuple[bool | None, str | None]:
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
            if accepted is False:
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

    def _resolve_plan(self, cmd: dict, payload: dict) -> dict | None:
        """Return None while any predecessor is still running. No model-supplied job IDs."""
        c = _coord()
        plan = cmd["plan"]
        if not isinstance(plan, dict) or not _is_valid_id(plan.get("id")):
            raise ValueError("Invalid task group")
        deps, source = plan.get("depends_on"), plan.get("pr_from")
        if (not isinstance(deps, list) or not all(_is_valid_id(dep) for dep in deps)
                or cmd["job_id"] in deps or (source is not None and source not in deps)):
            raise ValueError("Invalid task dependency")
        waiting = False
        for dep in deps:
            parent = self._find_mcp_job(dep)
            if parent is None:
                projection = _read_json(self.inbox.jobs_dir / f"{dep}.json") or {}
                if projection.get("status") == "cancelled":
                    raise ValueError("An earlier task was cancelled")
                if (self.inbox.submissions_dir / f"{dep}.json").is_file():
                    raise ValueError("An earlier task was rejected")
                waiting = True
                continue
            origin = parent.record["mcp"]
            if origin["session_id"] != cmd["session_id"] or origin.get("plan", {}).get("id") != plan["id"]:
                raise ValueError("Dependency belongs to a different task group")
            self._check_mcp_repo(parent.meta["target_repo"], cmd.get("session_repos"), "dependency")
            states = {parent.meta.get("status"), parent.meta.get("implementation_status")}
            # pr_closed is terminal but the parent was never merged, so its
            # dependents must not be released as if it had succeeded.
            if states & {"cancelled", "canceled", "withdrawn", "failed", "rejected", "pr_closed"}:
                raise ValueError("An earlier task did not succeed")
            if dep == source:
                if (payload.get("job_type") != c.REVIEW or parent.meta["work_type"] not in ("implementation", c.AUTORESEARCH)
                        or parent.meta["target_repo"] != payload.get("target_repo")):
                    raise ValueError("Invalid source for pull request review")
                if url := parent.meta.get("implementation_pr"):
                    payload = dict(payload, pr_url=c._source(url, "pull"))
                elif self._is_terminal(parent):
                    raise ValueError("An earlier task finished without opening a pull request")
                else:
                    waiting = True
            elif not states & {"pr_open", "completed", "reviewed", "merged", "review_not_needed"}:
                waiting = True
        return None if waiting else payload

    def _apply_inbox_submit(
        self,
        cmd: dict,
        effective_scopes: set[str],
    ) -> tuple[bool | None, str | None]:
        c = _coord()
        if "jobs:submit" not in effective_scopes:
            return False, "missing required scope: jobs:submit"

        payload = cmd["payload"]
        job_id = cmd["job_id"]
        session_repos = cmd.get("session_repos")
        mcp_cfg = self._mcp_config()

        job_type = payload.get("job_type", "implementation")
        if job_type == "review":
            job_type = c.REVIEW
        elif job_type == "handoff_pr":
            job_type = c.PR_MAINTENANCE
        if not isinstance(job_type, str) or job_type not in self.registered_work_types:
            return False, f"unsupported job_type: {job_type}"
        if job_type == c.PR_MAINTENANCE and not mcp_cfg.get("allow_pr_maintenance", True):
            return False, "pr_maintenance is disabled by policy"
        if job_type == c.AUTORESEARCH and self.config.get("autoresearch", {}).get("enabled") is False:
            return False, "autoresearch is disabled by policy"

        idempotency_key = cmd.get("idempotency_key")
        for existing in self._mcp_jobs():
            if existing.mcp_id == job_id:
                if idempotency_key and existing.record.get("mcp", {}).get("idempotency_key") == idempotency_key:
                    return True, None
                return False, f"duplicate job_id: {job_id}"
            if idempotency_key and existing.record.get("mcp", {}).get("idempotency_key") == idempotency_key:
                if session_repos is None or _repo_allowed(existing.meta.get("target_repo"), session_repos):
                    return True, None

        # A crash can leave a deferred submit in pending/ after the worker
        # published its cancellation but before it moved the command.
        projection = _read_json(self.inbox.jobs_dir / f"{job_id}.json") or {}
        if projection.get("status") == "cancelled":
            return True, None
        if "plan" in cmd:
            payload = self._resolve_plan(cmd, payload)
            if payload is None:
                return None, "Waiting for earlier tasks"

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
        if job_type == c.REVIEW:
            raw_meta["publish_review"] = publish_review
            if payload.get("review_request_url") is not None:
                raw_meta["review_request_url"] = payload["review_request_url"]
            if payload.get("review_request_id") is not None:
                raw_meta["review_request_id"] = payload["review_request_id"]
        if job_type == c.AUTORESEARCH:
            raw_meta["job_id"] = c._sha(f"mcp:{job_id}")[:32]
            for field in (
                "public_title",
                "measure_cmd",
                "checks_cmd",
                "metric_name",
                "metric_unit",
                "metric_direction",
            ):
                if payload.get(field) is not None:
                    if not isinstance(payload[field], str):
                        return False, f"{field} must be a string"
                    raw_meta[field] = payload[field]
            for field in ("max_iterations", "max_minutes"):
                value = payload.get(field)
                if value is not None:
                    if type(value) is not int or value < 1:
                        return False, f"{field} must be a positive integer"
                    raw_meta[field] = value
            if payload.get("open_pr") is not None:
                if type(payload["open_pr"]) is not bool:
                    return False, "open_pr must be a boolean"
                raw_meta["open_pr"] = payload["open_pr"]
            if "title" not in raw_meta and isinstance(raw_meta.get("public_title"), str) and raw_meta["public_title"].strip():
                raw_meta["title"] = raw_meta["public_title"].strip()

        meta = self._meta(raw_meta)
        if job_type == c.AUTORESEARCH and auto_merge and meta.get("open_pr") is False:
            return False, "auto_merge requires open_pr=true"
        self._check_mcp_repo(meta["target_repo"], session_repos, "target")
        if meta.get("source_issue_url"):
            source_repo = c.SOURCE.fullmatch(meta["source_issue_url"])[1].lower()
            self._check_mcp_repo(source_repo, session_repos, "source")

        now = c._now()
        steering: list[dict] = []
        if job_type == "implementation":
            body = payload.get("spec") if payload.get("spec") is not None else payload.get("body", "")
            if not isinstance(body, str) or not body.strip():
                return False, "implementation spec must be a non-empty string"
        elif job_type == c.AUTORESEARCH:
            goal = payload.get("goal") if payload.get("goal") is not None else payload.get("spec")
            if not isinstance(goal, str) or not goal.strip():
                return False, "autoresearch goal must be a non-empty string"
            if "\x00" in goal:
                return False, "goal must not contain NUL bytes"
            if len(goal.encode("utf-8")) > 32 * 1024:
                return False, "goal exceeds 32 KiB limit"
            body = goal.strip()
        elif job_type == c.REVIEW:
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
        key = c._sha(identity or f"mcp:{job_id}")
        if key in self.in_flight:
            return None, "Waiting for an active assignment with this identity"

        # Identity conflict checks against existing local MCP and manual jobs
        existing_record = self._record(key)
        if existing_record.get("source") == "mcp" and isinstance(existing_record.get("meta"), dict):
            existing_job = c.Job(self, key, existing_record["meta"], existing_record.get("body", ""), record=existing_record)
            if not self._is_terminal(existing_job):
                return False, f"identity conflict with active MCP job {existing_job.mcp_id or key}"
        if existing_record.get("manual"):
            manual = existing_record["manual"]
            manual_job = c.Job(self, key, manual["meta"], manual["body"], record=existing_record)
            if not self._is_terminal(manual_job):
                return False, f"identity conflict with active manual assignment {key}"

        if job_type == c.PR_MAINTENANCE:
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
                    if job_type == c.PR_MAINTENANCE:
                        target_pr = meta["source_pr_url"]
                        for other in self._queued(git):
                            if not self._is_terminal(other) and other.meta.get("implementation_pr") == target_pr:
                                return False, f"identity conflict with active queue record {other.path}"
            except RuntimeError as error:
                self.emit("coordination_unavailable", reason=str(error))
                # Signal retry-later so drain_pending leaves the command in pending/.
                return None, f"coordination store unavailable: {error}"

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

        stage = (
            "reviewing"
            if job_type == c.REVIEW
            else (
                "researching"
                if job_type == c.AUTORESEARCH
                else ("queued" if job_type == c.PR_MAINTENANCE else "planning")
            )
        )
        meta.update(
            status=c.ACTIVE,
            claimed_by=self.owner,
            claimed_at=now,
            implementation_status=stage,
            last_checked_at=now,
        )
        meta.setdefault("created_at", cmd.get("created_at") or now)
        if job_type == c.PR_MAINTENANCE:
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
                **({"plan": cmd["plan"]} if "plan" in cmd else {}),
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
                "publish_review": publish_review if job_type == c.REVIEW else False,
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
                "progress": (
                    {"autoresearch_job_id": meta["job_id"], "status": "queued"}
                    if job_type == c.AUTORESEARCH
                    else {}
                ),
                "progress_summary": f"Accepted ({stage})",
            },
        }
        job = c.Job(self, key, meta, body, record=record)
        job.save_local()
        self.emit("mcp_job_submitted", assignment=key, job_id=job_id, work_type=job_type)
        return True, None

    def _apply_inbox_clarify(self, cmd: dict, effective_scopes: set[str]) -> tuple[bool, str | None]:
        c = _coord()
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

        now = c._now()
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
        job.local.pop("steering_evaluated", None)
        job.local.pop("technical_failure", None)

        updates: dict = {}
        if job.meta.get("blocker") is not None:
            updates["blocker"] = None
        if job.meta.get("status") == "needs_clarification" or job.meta.get("implementation_status") == "blocked":
            updates["status"] = c.ACTIVE
            if job.meta.get("implementation_status") == "blocked":
                if job.meta["work_type"] == c.REVIEW:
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
        context = payload.get("context")
        has_auto_merge = "auto_merge" in payload and payload["auto_merge"] is not None
        auto_merge = payload.get("auto_merge") if has_auto_merge else None
        has_merge_method = "merge_method" in payload and payload["merge_method"] is not None
        merge_method = payload.get("merge_method") if has_merge_method else None

        if instruction is None and context is None and not has_auto_merge and not has_merge_method:
            return False, "steer requires instruction, context, auto_merge, or merge_method"
        if instruction is not None and (not isinstance(instruction, str) or not instruction.strip()):
            return False, "instruction must be a non-empty string"
        if context is not None and (not isinstance(context, str) or not context.strip()):
            return False, "context must be a non-empty string"
        if instruction is not None and job.meta.get("work_type") == _coord().AUTORESEARCH:
            return False, "steer_job instruction is not supported for autoresearch jobs"
        if context is not None and job.meta.get("work_type") == _coord().AUTORESEARCH:
            return False, "steer_job context is not supported for autoresearch jobs"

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

        now = _coord()._now()
        mcp = job.record["mcp"]
        if context is not None:
            clean_context = context.strip()
            updated_body = f"{job.body}\n\n{clean_context}" if job.body else clean_context
            job.body = updated_body
            job.record["body"] = updated_body
        if instruction is not None:
            job.local.pop("steering_evaluated", None)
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
            if self.inbox.cancel_waiting_task(
                cmd["job_id"], lambda repo: self._check_mcp_repo(repo, cmd.get("session_repos")),
            ):
                return True, None
            return False, f"unknown job_id: {cmd['job_id']}"
        self._check_mcp_repo(job.meta["target_repo"], cmd.get("session_repos"), "target")
        if self._is_terminal(job):
            if job.meta.get("status") in {"cancelled", "canceled"}:
                return True, None
            return False, f"job is already terminal ({job.meta.get('status')})"

        now = _coord()._now()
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
        if job.meta.get("work_type") == _coord().AUTORESEARCH and isinstance(job.meta.get("job_id"), str):
            try:
                request_autoresearch_cancel(self.inbox.inbox_dir, job.meta["job_id"])
            except (OSError, ValueError):
                pass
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
