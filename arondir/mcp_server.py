"""Core FastMCP tool server and local stdio transport for Arondir."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl

from arondir.autoresearch_store import validate_submission as validate_autoresearch_submission
from arondir.config import MCP_SCOPES, MERGE_METHODS
from arondir.conversations import Conversations, conversation_limits
from arondir.coordination import SOURCE, WORK_TYPES, _source
from arondir.inbox import InboxClient, InboxError, InboxWorker, _is_valid_id, _repo_allowed
from arondir.mcp_auth import ArondirOAuthProvider
from arondir.task_specs import _intersect_repo_patterns, checked_job_type, checked_repo

_TERMINAL_STATUSES = {"completed", "failed", "merged", "reviewed", "cancelled", "canceled", "withdrawn", "rejected"}


def _canonical_github_url(value: object, expected_kind: str) -> tuple[str, str]:
    try:
        url = _source(value, expected_kind)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    return url, SOURCE.fullmatch(url)[1]


def _intersect_scopes(
    session_scopes: list[str],
    *,
    max_scopes: list[str],
    allow_auto_merge: bool,
) -> list[str]:
    allowed = {s for s in max_scopes if isinstance(s, str) and s in MCP_SCOPES}
    if not allow_auto_merge:
        allowed.discard("jobs:merge")
    effective: list[str] = []
    for scope in session_scopes:
        if isinstance(scope, str) and scope in allowed and scope not in effective:
            effective.append(scope)
    return effective


def _validate_fixed_session(fixed_session: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(fixed_session, dict):
        raise ValueError("fixed_session must be a dictionary")
    session_id = fixed_session.get("session_id") or "stdio-local"
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("fixed_session.session_id must be a non-empty string")
    scopes = fixed_session.get("scopes")
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        raise ValueError("fixed_session.scopes must be a list of strings")
    repos = fixed_session.get("repos")
    if repos is not None and (not isinstance(repos, list) or not all(isinstance(r, str) for r in repos)):
        raise ValueError("fixed_session.repos must be a list of strings or None")
    return {
        "session_id": session_id.strip(),
        "scopes": list(scopes),
        "repos": list(repos) if repos is not None else None,
    }


def _build_auth_settings(public_url: str) -> AuthSettings:
    base_url = public_url.rstrip("/")
    return AuthSettings(
        issuer_url=AnyHttpUrl(base_url),
        resource_server_url=AnyHttpUrl(f"{base_url}/mcp"),
        required_scopes=["jobs:read"],
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=list(MCP_SCOPES),
            default_scopes=list(MCP_SCOPES),
        ),
        revocation_options=RevocationOptions(enabled=True),
    )


def create_mcp_server(
    *,
    inbox: InboxClient,
    auth_provider: ArondirOAuthProvider | None = None,
    public_url: str | None = None,
    fixed_session: dict[str, Any] | None = None,
) -> MCPServer:
    """Create and configure the Arondir MCP server with Arondir's job and conversation tools."""
    validated_fixed = _validate_fixed_session(fixed_session) if fixed_session is not None else None

    if auth_provider is not None and not public_url:
        raise ValueError("public_url is required when auth_provider is provided")
    if public_url and auth_provider is None and validated_fixed is None:
        raise ValueError("auth_provider is required when public_url is provided")

    server_kwargs: dict[str, Any] = {"name": "Arondir"}
    if auth_provider is not None and public_url is not None:
        server_kwargs["auth_server_provider"] = auth_provider
        server_kwargs["auth"] = _build_auth_settings(public_url)

    mcp = MCPServer(**server_kwargs)

    def _resolve_session() -> dict[str, Any]:
        if validated_fixed is not None:
            return validated_fixed
        access_token = get_access_token()
        if access_token is None:
            raise ToolError("authentication required")
        if auth_provider is None:
            raise ToolError("authentication provider is not configured")
        try:
            ctx = auth_provider.get_session_context(access_token.token)
        except OSError as exc:
            raise RuntimeError("authentication store unavailable") from exc
        if ctx is None:
            raise ToolError("invalid or revoked session")
        return ctx

    def _load_context(
        required_scope: str,
        *,
        mutating: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        session = _resolve_session()
        try:
            caps = inbox.capabilities()
        except OSError as exc:
            raise RuntimeError("capabilities unavailable") from exc
        if mutating and caps.get("enabled") is False:
            raise ToolError("MCP is disabled by configuration")
        effective_scopes = _intersect_scopes(
            session["scopes"],
            max_scopes=list(caps.get("max_scopes", MCP_SCOPES)),
            allow_auto_merge=bool(caps.get("allow_auto_merge", False)),
        )
        _require_scope(required_scope, effective_scopes, session["scopes"], caps)
        return session, caps, effective_scopes

    def _require_scope(
        scope: str,
        effective_scopes: list[str],
        session_scopes: list[str],
        caps: dict[str, Any],
    ) -> None:
        if scope in effective_scopes:
            return
        if scope == "jobs:merge" and "jobs:merge" in session_scopes and not caps.get("allow_auto_merge", False):
            raise ToolError("auto_merge is disabled by server policy")
        raise ToolError(f"missing required scope: {scope}")

    def _check_repo(repo: object, session: dict[str, Any], caps: dict[str, Any], role: str = "target") -> str:
        try:
            return checked_repo(repo, session.get("repos"), caps, role)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    def _validate_merge_options(
        auto_merge: object,
        merge_method: object,
        *,
        effective_scopes: list[str],
        session: dict[str, Any],
        caps: dict[str, Any],
    ) -> tuple[bool, str]:
        if type(auto_merge) is not bool:
            raise ToolError("auto_merge must be a boolean")
        if auto_merge:
            _require_scope("jobs:merge", effective_scopes, session["scopes"], caps)
        allowed_methods = list(caps.get("allowed_merge_methods", list(MERGE_METHODS)))
        default_method = str(caps.get("default_merge_method", "squash"))
        if merge_method is None:
            return auto_merge, default_method
        if not isinstance(merge_method, str) or merge_method not in allowed_methods:
            raise ToolError(f"merge_method must be one of: {', '.join(allowed_methods)}")
        return auto_merge, merge_method

    def _check_job_type_supported(job_type: str, caps: dict[str, Any]) -> str:
        try:
            return checked_job_type(job_type, caps)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    def _validate_autoresearch_payload(
        raw_payload: dict[str, Any],
        *,
        session: dict[str, Any],
        caps: dict[str, Any],
        effective_scopes: list[str],
    ) -> dict[str, Any]:
        raw_repo = raw_payload.get("target_repo") if raw_payload.get("target_repo") is not None else raw_payload.get("repo")
        norm_repo = _check_repo(raw_repo, session, caps, role="target")
        clean_auto_merge, clean_merge_method = _validate_merge_options(
            raw_payload.get("auto_merge", False),
            raw_payload.get("merge_method"),
            effective_scopes=effective_scopes,
            session=session,
            caps=caps,
        )
        ar_caps = caps.get("autoresearch") if isinstance(caps.get("autoresearch"), dict) else {}
        ar_meta = {
            "allowed_repos": list(caps.get("allowed_repos", [])),
            "enabled": ar_caps.get("enabled", True) is not False,
            "default_max_iterations": ar_caps.get("default_max_iterations", 25),
            "max_iterations_limit": ar_caps.get("max_iterations_limit", 100),
            "default_max_minutes": ar_caps.get("default_max_minutes", 60),
            "max_minutes_limit": ar_caps.get("max_minutes_limit", 480),
            "default_open_pr": ar_caps.get("default_open_pr", True),
        }
        submission_input = dict(raw_payload)
        submission_input["repo"] = norm_repo
        if submission_input.get("goal") is None and submission_input.get("spec") is not None:
            submission_input["goal"] = submission_input["spec"]
        if submission_input.get("public_title") is None and submission_input.get("title") is not None:
            submission_input["public_title"] = submission_input["title"]
        try:
            validated = validate_autoresearch_submission(submission_input, ar_meta)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        if clean_auto_merge and not validated["open_pr"]:
            raise ToolError("auto_merge requires open_pr=true")
        normalized: dict[str, Any] = {
            "job_type": "autoresearch",
            "target_repo": norm_repo,
            "goal": validated["goal"],
            "max_iterations": validated["max_iterations"],
            "max_minutes": validated["max_minutes"],
            "open_pr": validated["open_pr"],
            "auto_merge": clean_auto_merge,
            "merge_method": clean_merge_method,
        }
        for key in (
            "base_branch",
            "public_title",
            "measure_cmd",
            "checks_cmd",
            "metric_name",
            "metric_unit",
            "metric_direction",
        ):
            if validated.get(key) is not None:
                normalized[key] = validated[key]
        if validated.get("public_title"):
            normalized["title"] = validated["public_title"]
        return normalized

    def _require_visible_job(
        job_id: str,
        session: dict[str, Any],
        *,
        include_events: bool = False,
        include_artifacts: bool = False,
    ) -> dict[str, Any]:
        if not _is_valid_id(job_id):
            raise ToolError("invalid job_id")
        try:
            entry = inbox.get_job(
                job_id,
                include_events=include_events,
                include_artifacts=include_artifacts,
            )
        except OSError as exc:
            raise RuntimeError("job state unavailable") from exc
        if entry is None:
            raise ToolError(f"unknown job_id: {job_id}")
        session_repos = session.get("repos")
        if session_repos is not None and not _repo_allowed(entry.get("target_repo"), session_repos):
            raise ToolError(f"job {job_id} is outside session repository scope")
        return entry

    def _enqueue(
        command_type: str,
        *,
        job_id: str,
        session: dict[str, Any],
        effective_scopes: list[str],
        payload: dict[str, Any],
        idempotency_key: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        try:
            return inbox.enqueue_command(
                command_type,
                job_id=job_id,
                session_id=session["session_id"],
                granted_scopes=effective_scopes,
                session_repos=session.get("repos"),
                payload=payload,
                idempotency_key=idempotency_key,
                attachments=attachments,
            )
        except InboxError as exc:
            raise ToolError(str(exc)) from exc
        except OSError as exc:
            raise RuntimeError("inbox storage unavailable") from exc

    @mcp.tool()
    def arondir_capabilities() -> dict[str, Any]:
        """Return effective session scopes, allowed repos, supported job types, and worker status."""
        session, caps, effective_scopes = _load_context("jobs:read")
        server_repos = list(caps.get("allowed_repos", []))
        effective_repos = _intersect_repo_patterns(server_repos, session.get("repos"))
        allow_auto_merge = bool(caps.get("allow_auto_merge", False))
        return {
            "session_id": session["session_id"],
            "enabled": bool(caps.get("enabled", True)),
            "scopes": effective_scopes,
            "allowed_repos": effective_repos,
            "supported_job_types": list(caps.get("supported_job_types", [])),
            "auto_merge_available": allow_auto_merge and ("jobs:merge" in effective_scopes),
            "allow_auto_merge": allow_auto_merge,
            "auto_merge_require_checks": bool(caps.get("auto_merge_require_checks", True)),
            "allow_pr_maintenance": bool(caps.get("allow_pr_maintenance", True)),
            "allowed_merge_methods": list(caps.get("allowed_merge_methods", list(MERGE_METHODS))),
            "default_merge_method": str(caps.get("default_merge_method", "squash")),
            "merge_check_settle_seconds": int(caps.get("merge_check_settle_seconds", 60)),
            "autoresearch": dict(caps.get("autoresearch") or {}),
            "conversation_limits": conversation_limits(),
            "worker_busy": bool(caps.get("worker_busy", False)),
            "workers": caps.get("workers", 1),
            "active_workers": caps.get("active_workers", 0),
            "worker_ready": bool(caps.get("worker_ready", False)),
        }

    @contextmanager
    def _chats(*, write: bool = False):
        session, caps, scopes = _load_context("jobs:read", mutating=write)
        if write:
            _require_scope("jobs:submit", scopes, session["scopes"], caps)
        try:
            yield Conversations(inbox, session["session_id"], session.get("repos"))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        except OSError as exc:
            raise RuntimeError("conversation storage unavailable") from exc

    @mcp.tool()
    def start_conversation(
        message: str = "",
        spec: str = "",
        target: str = "",
        job_type: str | None = None,
    ) -> dict[str, Any]:
        """Start with a goal (message), file contents (spec, up to 32 KiB), or both.
        Leave job_type and target unset for the agent to ask questions and propose any
        mix of tasks. An optional target provides repository or PR context.
        Only set job_type for a fixed single-task draft. Requires jobs:read and jobs:submit.
        Poll get_conversation while waiting. No work starts until submit_conversation.
        """
        with _chats(write=True) as chats:
            return chats.start(job_type, target, spec=spec, message=message)

    @mcp.tool()
    def list_conversations() -> dict[str, Any]:
        """List up to 30 recent conversations owned by this session."""
        with _chats() as chats:
            return {"conversations": chats.recent()}

    @mcp.tool()
    def get_conversation(conversation_id: str) -> dict[str, Any]:
        """Read the transcript, revision, proposed tasks and submitted batches with job stages.
        An empty tasks list can mean the agent needs more information. Read its reply.
        For a failed turn, read the assistant's explanation and any model_http_status.
        Send corrections in this conversation. Only a draft proposal can be approved.
        """
        with _chats() as chats:
            return chats.get(conversation_id)

    @mcp.tool()
    def reply_to_conversation(
        conversation_id: str,
        revision: int,
        message: str = "",
        draft: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Answer a question, revise proposed tasks or request follow-up work after submission.
        Send a message with the latest revision. Only fixed single-task drafts accept manual
        draft and options edits.
        """
        with _chats(write=True) as chats:
            return chats.reply(conversation_id, revision, message, draft=draft, options=options)

    @mcp.tool()
    def stop_conversation_turn(conversation_id: str, revision: int) -> dict[str, Any]:
        """Stop waiting for a draft reply and keep the current draft. Does not cancel a job."""
        with _chats(write=True) as chats:
            return chats.stop(conversation_id, revision)

    @mcp.tool()
    def submit_conversation(
        conversation_id: str,
        revision: int,
        draft: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """After user confirmation queue the entire current proposal once.
        Pass conversation_id and revision. Submitted batches contain the job IDs and
        dependencies. Use get_job with each job_id. Auto-merge is off. Retry a timeout
        with the same revision. Only fixed single-task drafts accept draft and options.
        """
        with _chats(write=True) as chats:
            return chats.submit(conversation_id, revision, draft=draft, options=options)

    @mcp.tool()
    def submit_implementation(
        target_repo: str,
        spec: str,
        title: str | None = None,
        base_branch: str | None = None,
        source_issue_url: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        auto_merge: bool = False,
        merge_method: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a Markdown spec implementation job to Arondir."""
        session, caps, effective_scopes = _load_context("jobs:submit", mutating=True)
        _check_job_type_supported("implementation", caps)
        clean_auto_merge, clean_merge_method = _validate_merge_options(
            auto_merge,
            merge_method,
            effective_scopes=effective_scopes,
            session=session,
            caps=caps,
        )
        if not isinstance(spec, str) or not spec.strip():
            raise ToolError("spec must be a non-empty string")
        norm_repo = _check_repo(target_repo, session, caps, role="target")

        payload: dict[str, Any] = {
            "job_type": "implementation",
            "target_repo": norm_repo,
            "spec": spec,
            "auto_merge": clean_auto_merge,
            "merge_method": clean_merge_method,
        }
        if title is not None:
            if not isinstance(title, str) or not title.strip():
                raise ToolError("title must be a non-empty string")
            payload["title"] = title.strip()
        if base_branch is not None:
            if not isinstance(base_branch, str) or not base_branch.strip():
                raise ToolError("base_branch must be a non-empty string")
            payload["base_branch"] = base_branch.strip()
        if source_issue_url is not None:
            canonical_issue, issue_repo = _canonical_github_url(source_issue_url, "issues")
            _check_repo(issue_repo, session, caps, role="source")
            payload["source_issue_url"] = canonical_issue

        return _enqueue(
            "submit",
            job_id=f"mcp-{uuid.uuid4().hex[:24]}",
            session=session,
            effective_scopes=effective_scopes,
            payload=payload,
            idempotency_key=idempotency_key,
            attachments=attachments,
        )

    @mcp.tool()
    def handoff_pr(
        pr_url: str,
        context: str | None = None,
        initial_instruction: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        auto_merge: bool = False,
        merge_method: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Hand off an existing open GitHub pull request for Arondir maintenance.

        Use `context` for passive background, invariants, waivers (e.g. skipping demo
        videos), and monitoring guidance; it does not force an immediate edit or sandbox
        run on a clean PR. Use `initial_instruction` only for an imperative code-change
        task to execute immediately on the branch; omit it for routine CI and review
        monitoring.
        """
        session, caps, effective_scopes = _load_context("jobs:submit", mutating=True)
        _check_job_type_supported("pr_maintenance", caps)
        clean_auto_merge, clean_merge_method = _validate_merge_options(
            auto_merge,
            merge_method,
            effective_scopes=effective_scopes,
            session=session,
            caps=caps,
        )
        canonical_pr, pr_repo = _canonical_github_url(pr_url, "pull")
        _check_repo(pr_repo, session, caps, role="target")

        payload: dict[str, Any] = {
            "job_type": "pr_maintenance",
            "pr_url": canonical_pr,
            "auto_merge": clean_auto_merge,
            "merge_method": clean_merge_method,
        }
        if context is not None:
            if not isinstance(context, str) or not context.strip():
                raise ToolError("context must be a non-empty string")
            payload["context"] = context
        if initial_instruction is not None:
            if not isinstance(initial_instruction, str) or not initial_instruction.strip():
                raise ToolError("initial_instruction must be a non-empty string")
            payload["initial_instruction"] = initial_instruction.strip()

        return _enqueue(
            "submit",
            job_id=f"mcp-{uuid.uuid4().hex[:24]}",
            session=session,
            effective_scopes=effective_scopes,
            payload=payload,
            idempotency_key=idempotency_key,
            attachments=attachments,
        )

    @mcp.tool()
    def submit_review(
        pr_url: str,
        scope: str,
        publish_review: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Review a PR privately by default. Set publish_review=true to authorize a GitHub verdict,
        including approval. Only a separate GitHub App can publish on a PR opened by the worker's owner.
        """
        session, caps, effective_scopes = _load_context("jobs:submit", mutating=True)
        _check_job_type_supported("pr_review", caps)
        if type(publish_review) is not bool:
            raise ToolError("publish_review must be a boolean")
        if not isinstance(scope, str) or not scope.strip():
            raise ToolError("scope must be a non-empty string")
        canonical_pr, pr_repo = _canonical_github_url(pr_url, "pull")
        _check_repo(pr_repo, session, caps, role="target")

        payload = {
            "job_type": "pr_review",
            "pr_url": canonical_pr,
            "scope": scope,
            "publish_review": publish_review,
        }
        return _enqueue(
            "submit",
            job_id=f"mcp-{uuid.uuid4().hex[:24]}",
            session=session,
            effective_scopes=effective_scopes,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    @mcp.tool()
    def submit_autoresearch(
        target_repo: str,
        goal: str,
        public_title: str | None = None,
        base_branch: str | None = None,
        max_iterations: int | None = None,
        max_minutes: int | None = None,
        open_pr: bool | None = None,
        measure_cmd: str | None = None,
        checks_cmd: str | None = None,
        metric_name: str | None = None,
        metric_unit: str | None = None,
        metric_direction: str | None = None,
        auto_merge: bool = False,
        merge_method: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a pi-autoresearch optimization job to Arondir."""
        session, caps, effective_scopes = _load_context("jobs:submit", mutating=True)
        _check_job_type_supported("autoresearch", caps)
        payload = _validate_autoresearch_payload(
            {
                "target_repo": target_repo,
                "goal": goal,
                "public_title": public_title,
                "base_branch": base_branch,
                "max_iterations": max_iterations,
                "max_minutes": max_minutes,
                "open_pr": open_pr,
                "measure_cmd": measure_cmd,
                "checks_cmd": checks_cmd,
                "metric_name": metric_name,
                "metric_unit": metric_unit,
                "metric_direction": metric_direction,
                "auto_merge": auto_merge,
                "merge_method": merge_method,
            },
            session=session,
            caps=caps,
            effective_scopes=effective_scopes,
        )
        return _enqueue(
            "submit",
            job_id=f"mcp-{uuid.uuid4().hex[:24]}",
            session=session,
            effective_scopes=effective_scopes,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    @mcp.tool()
    def submit_job(
        job_type: str,
        target_repo: str | None = None,
        payload: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit a generic extensible job envelope (for example autoresearch) to Arondir."""
        session, caps, effective_scopes = _load_context("jobs:submit", mutating=True)
        normalized_type = _check_job_type_supported(job_type, caps)
        if payload is None:
            clean_payload: dict[str, Any] = {}
        elif isinstance(payload, dict):
            clean_payload = dict(payload)
        else:
            raise ToolError("payload must be an object")

        if normalized_type == "autoresearch":
            if target_repo is not None:
                clean_payload["target_repo"] = target_repo
            validated_ar = _validate_autoresearch_payload(
                clean_payload,
                session=session,
                caps=caps,
                effective_scopes=effective_scopes,
            )
            return _enqueue(
                "submit",
                job_id=f"mcp-{uuid.uuid4().hex[:24]}",
                session=session,
                effective_scopes=effective_scopes,
                payload=validated_ar,
                idempotency_key=idempotency_key,
                attachments=attachments,
            )

        if "auto_merge" in clean_payload or "merge_method" in clean_payload:
            _validate_merge_options(
                clean_payload.get("auto_merge", False),
                clean_payload.get("merge_method"),
                effective_scopes=effective_scopes,
                session=session,
                caps=caps,
            )

        raw_repo = target_repo if target_repo is not None else clean_payload.get("target_repo")
        if raw_repo is not None:
            clean_payload["target_repo"] = _check_repo(raw_repo, session, caps, role="target")

        pr_repo_seen: str | None = None
        canonical_pr_seen: str | None = None
        for pr_key in ("pr_url", "source_pr_url"):
            if clean_payload.get(pr_key) is not None:
                canonical_pr, pr_repo = _canonical_github_url(clean_payload[pr_key], "pull")
                _check_repo(pr_repo, session, caps, role="target")
                clean_payload[pr_key] = canonical_pr
                pr_repo_seen = pr_repo
                canonical_pr_seen = canonical_pr
        if pr_repo_seen is not None and clean_payload.get("target_repo") is None:
            clean_payload["target_repo"] = pr_repo_seen
        if canonical_pr_seen is not None and clean_payload.get("pr_url") is None:
            clean_payload["pr_url"] = canonical_pr_seen

        if clean_payload.get("source_issue_url") is not None:
            canonical_issue, issue_repo = _canonical_github_url(clean_payload["source_issue_url"], "issues")
            _check_repo(issue_repo, session, caps, role="source")
            clean_payload["source_issue_url"] = canonical_issue

        if (
            session.get("repos") is not None
            and clean_payload.get("target_repo") is None
            and pr_repo_seen is None
        ):
            raise ToolError("target_repo is required for repository-restricted sessions")

        clean_payload["job_type"] = normalized_type
        return _enqueue(
            "submit",
            job_id=f"mcp-{uuid.uuid4().hex[:24]}",
            session=session,
            effective_scopes=effective_scopes,
            payload=clean_payload,
            idempotency_key=idempotency_key,
            attachments=attachments,
        )

    @mcp.tool()
    def list_jobs(
        status: str | None = None,
        job_type: str | None = None,
        target_repo: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """List MCP-submitted jobs filtered by status, job_type, target_repo, and session repo scope."""
        session, _, _ = _load_context("jobs:read")
        if type(limit) is not int or limit < 1:
            raise ToolError("limit must be a positive integer")
        try:
            jobs = inbox.list_jobs(
                status=status,
                job_type=job_type,
                target_repo=target_repo,
                allowed_repos=session.get("repos"),
                limit=limit,
            )
        except OSError as exc:
            raise RuntimeError("job state unavailable") from exc
        return {"jobs": jobs, "count": len(jobs)}

    @mcp.tool()
    def get_job(
        job_id: str,
        include_events: bool = True,
        include_artifacts: bool = True,
    ) -> dict[str, Any]:
        """Return full sanitized projection for an MCP job."""
        session, _, _ = _load_context("jobs:read")
        return _require_visible_job(
            job_id,
            session,
            include_events=include_events,
            include_artifacts=include_artifacts,
        )

    @mcp.tool()
    def get_job_logs(
        job_id: str,
        run_id: str | None = None,
        tail: int = 100,
    ) -> dict[str, Any]:
        """Return sanitized JSONL trace entries strictly filtered to an MCP job."""
        session, _, _ = _load_context("jobs:read")
        if type(tail) is not int or tail < 1:
            raise ToolError("tail must be a positive integer")
        _require_visible_job(job_id, session)
        try:
            entries = inbox.get_job_logs(job_id, run_id=run_id, tail=tail)
        except OSError as exc:
            raise RuntimeError("job logs unavailable") from exc
        return {"job_id": job_id, "entries": entries, "count": len(entries)}

    @mcp.tool()
    def answer_clarification(
        job_id: str,
        answer: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Supply a Markdown clarification answer for a blocked MCP job."""
        session, _, effective_scopes = _load_context("jobs:steer", mutating=True)
        if not isinstance(answer, str) or not answer.strip():
            raise ToolError("answer must be a non-empty string")
        entry = _require_visible_job(job_id, session)
        if entry.get("status") in _TERMINAL_STATUSES:
            raise ToolError("cannot answer clarification for a terminal job")
        return _enqueue(
            "clarify",
            job_id=job_id,
            session=session,
            effective_scopes=effective_scopes,
            payload={"answer": answer.strip()},
            idempotency_key=idempotency_key,
        )

    @mcp.tool()
    def steer_job(
        job_id: str,
        instruction: str | None = None,
        context: str | None = None,
        auto_merge: bool | None = None,
        merge_method: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Steer an active MCP job or update auto_merge settings.

        Use `instruction` for an imperative follow-up code change or action that triggers
        an immediate maintenance run (and blocks auto-merge until handled). Use `context`
        for passive background notes, invariants, or waivers appended to private context
        without forcing a sandbox run or blocking auto-merge.
        """
        session, caps, effective_scopes = _load_context("jobs:steer", mutating=True)
        if instruction is None and context is None and auto_merge is None and merge_method is None:
            raise ToolError("steer_job requires instruction, context, auto_merge, or merge_method")

        payload: dict[str, Any] = {}
        if instruction is not None:
            if not isinstance(instruction, str) or not instruction.strip():
                raise ToolError("instruction must be a non-empty string")
            payload["instruction"] = instruction.strip()
        if context is not None:
            if not isinstance(context, str) or not context.strip():
                raise ToolError("context must be a non-empty string")
            payload["context"] = context.strip()
        if auto_merge is not None:
            if type(auto_merge) is not bool:
                raise ToolError("auto_merge must be a boolean")
            if auto_merge:
                _require_scope("jobs:merge", effective_scopes, session["scopes"], caps)
            payload["auto_merge"] = auto_merge
        if merge_method is not None:
            allowed_methods = list(caps.get("allowed_merge_methods", list(MERGE_METHODS)))
            if not isinstance(merge_method, str) or merge_method not in allowed_methods:
                raise ToolError(f"merge_method must be one of: {', '.join(allowed_methods)}")
            payload["merge_method"] = merge_method

        entry = _require_visible_job(job_id, session)
        if entry.get("status") in _TERMINAL_STATUSES:
            raise ToolError("cannot steer a terminal job")

        return _enqueue(
            "steer",
            job_id=job_id,
            session=session,
            effective_scopes=effective_scopes,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    @mcp.tool()
    def cancel_job(
        job_id: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a queued or active MCP job (non-destructive on GitHub)."""
        session, _, effective_scopes = _load_context("jobs:steer", mutating=True)
        if reason is not None and not isinstance(reason, str):
            raise ToolError("reason must be a string")
        _require_visible_job(job_id, session)
        payload: dict[str, Any] = {}
        if isinstance(reason, str) and reason.strip():
            payload["reason"] = reason.strip()
        return _enqueue(
            "cancel",
            job_id=job_id,
            session=session,
            effective_scopes=effective_scopes,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    return mcp


def run_stdio(
    config: dict[str, Any],
    *,
    scopes: list[str],
    repos: list[str] | None = None,
) -> None:
    """Run the Arondir MCP server over local stdio transport with a fixed scoped session."""
    data_dir = Path(config["data_dir"])
    mcp_cfg = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
    effective_scopes = _intersect_scopes(
        list(scopes),
        max_scopes=list(mcp_cfg.get("max_scopes", MCP_SCOPES)),
        allow_auto_merge=bool(mcp_cfg.get("allow_auto_merge", False)),
    )
    if not effective_scopes:
        raise ValueError("no permitted scopes remain after applying server policy")
    clean_repos: list[str] | None = None
    if repos is not None:
        if not isinstance(repos, list) or not all(isinstance(r, str) and r.strip() for r in repos):
            raise ValueError("repos must be a list of non-empty repository patterns or None")
        clean_repos = list(dict.fromkeys(r.strip() for r in repos))

    caps_path = data_dir / "public-state" / "capabilities.json"
    if not caps_path.exists() and not caps_path.is_symlink():
        worker = InboxWorker(data_dir)
        worker.ensure_dirs()
        supported = set(WORK_TYPES)
        if config.get("autoresearch", {}).get("enabled") is False:
            supported.discard("autoresearch")
        worker.write_capabilities(config, sorted(supported), worker_busy=False)

    inbox = InboxClient(
        data_dir / "inbox",
        data_dir / "public-state",
        data_dir / "logs",
    )
    fixed_session = {
        "session_id": f"stdio-{uuid.uuid4().hex[:16]}",
        "scopes": effective_scopes,
        "repos": clean_repos,
    }
    server = create_mcp_server(inbox=inbox, fixed_session=fixed_session)
    server.run(transport="stdio")
