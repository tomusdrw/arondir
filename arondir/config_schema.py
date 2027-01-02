"""One settings reference for the editor, validation, and the configuration assistant."""

import re

from .autoresearch_store import _valid_branch
from .config import (
    DEFAULT_REASONING_EFFORT, DEFAULT_REPAIR_ROUNDS, DEFAULT_RULES_FILE,
    MAX_WORKERS, MCP_SCOPES, MERGE_METHODS, REASONING_EFFORTS,
)
from .models import validate_models
from .review_config import (
    CONFIDENCE_LEVELS, DEFAULT_MAX_PASSES, DEFAULT_MIN_CONFIDENCE,
    DEFAULT_REVIEW_RULES_DIR, MAX_REVIEW_PASSES,
)
from .review_diff import DEFAULT_MAX_DIFF_CHUNKS, MAX_DIFF_CHUNKS


def _field(kind, description, default=None, **options):
    if default is not None:
        options["default"] = default
    if kind == "array":
        options["items"] = {"type": "string"}
    if kind == "integer":
        options.setdefault("minimum", 1)
    return {"type": kind, "description": description, **options}


def _table(**fields):
    return {"type": "object", "properties": fields, "additionalProperties": False}


def _identity(description, default=None):
    return _field("string", description, default, enum=["user", "app"])


SCHEMA = _table(
    owner=_field("string", "GitHub login that claims work. Must match the deployed identity."),
    repo_groups={
        "type": "object",
        "description": "Named sets of exact repositories or owner/* patterns, referenced as group:<name> from "
                       "allowed_repos, pr_maintenance.auto_merge_assigned_prs, issues.auto_intake_repos, "
                       "issues.staged_repos, issues.auto_merge_repos, reviews.trusted_repos "
                       "and reviews.auto_review_repos.",
        "additionalProperties": _field("array", 'Exact repositories or owner/* patterns, e.g. ["org/app", "team/*"].', minItems=1),
    },
    allowed_repos=_field("array", 'Allowed targets, e.g. ["org/app", "team/*", "group:core"].', minItems=1),
    pr_maintenance=_table(
        auto_merge_assigned_prs=_field(
            "array", "Allowed repositories (or group: references) where assigning a PR to owner authorizes fixes "
                     "and automatic merge. owner/* entries discover assigned PRs across the owner.", [],
        ),
        trusted_review_bots=_field(
            "array",
            'GitHub App bot logins (e.g. ["wp-kodus[bot]"]) whose inline PR review comments and '
            "change requests are trusted during PR maintenance despite author_association NONE.",
            [],
        ),
    ),
    issues=_table(
        auto_intake_repos=_field(
            "array",
            "Allowed repositories (or group: references) whose newly opened GitHub issues are automatically "
            "converted into staged specs in the specifications repository.",
            [],
        ),
        staged_repos=_field(
            "array",
            "Allowed repositories (or group: references) using the staged GitHub issue workflow.",
            [],
        ),
        auto_merge_repos=_field(
            "array",
            "Allowed repositories (or group: references) where staged PRs can be merged automatically.",
            [],
        ),
        auto_merge_require_checks=_field(
            "boolean", "Require successful checks before automatically merging staged issue PRs.", True,
        ),
        merge_check_settle_seconds=_field(
            "integer", "Seconds to wait for checks to appear before evaluating automatic merge.", 60, minimum=0,
        ),
        default_merge_method=_field(
            "string", "Default merge method for staged issue PRs.", "squash", enum=list(MERGE_METHODS),
        ),
        beta_label=_field(
            "string",
            "GitHub label applied to issues while a staged fix is in beta (up to 50 characters). Empty disables labeling.",
            "in-beta",
        ),
    ),
    specs_url=_field("string", "Private specifications repository for assignments and this file. Set in the deployment.", ""),
    specs_branch=_field("string", "Shared branch for assignments and this file. Set in the deployment.", "main"),
    data_dir=_field("string", "Private worker state. Must match the deployment.", "~/.local/state/arondir"),
    endpoints={
        "type": "object",
        "description": "Named OpenAI-compatible model endpoints (set on the host).",
        "additionalProperties": {
            **_table(
                url=_field("string", "Loopback HTTP(S) or remote HTTPS OpenAI-compatible base URL, e.g. https://openrouter.ai/api/v1."),
                api_key_env=_field("string", "Optional environment variable name holding the Bearer API key."),
            ),
            "required": ["url"],
        },
    },
    models={
        "type": "object",
        "description": "Named model profiles binding an endpoint, model ID, reasoning effort and optional timeout.",
        "additionalProperties": {
            **_table(
                endpoint=_field("string", "Name of an endpoint configured under [endpoints.<name>]."),
                model=_field("string", "Provider model ID, e.g. qwen3-coder or anthropic/claude-sonnet-4.6."),
                reasoning_effort=_field(
                    "string", "Reasoning effort for calls using this model. Use default to omit the parameter.",
                    DEFAULT_REASONING_EFFORT, enum=list(REASONING_EFFORTS),
                ),
                timeout=_field("integer", "Optional time limit in seconds for model calls using this profile."),
            ),
            "required": ["endpoint", "model"],
        },
    },
    routing={
        **_table(
            default=_field("string", "Default model label for tasks without an explicit override."),
            implementation=_field("string", "Model label for implementation jobs."),
            pr_review=_field("string", "Default model label for pull request review passes and wording."),
            pr_review_verify=_field(
                "string",
                "Model label for Pass 2 blocker verification and confidence filtering (falls back to pr_review).",
            ),
            pr_maintenance=_field("string", "Model label for standalone pull request maintenance jobs."),
            autoresearch=_field("string", "Model label for autoresearch experiments and validation."),
            chat=_field("string", "Model label for task drafting and conversation planning."),
            config_editor=_field("string", "Model label for the configuration assistant and merge helper."),
            diagnostics=_field("string", "Model label for failed-run diagnosis."),
        ),
        "required": ["default"],
    },
    rules_file=_field("string", "Host path for OpenCode instructions. Empty disables them. Limit 16 KiB.", DEFAULT_RULES_FILE),
    task_timeout=_field("integer", "Time limit for a model task or sandbox stage, in seconds.", 900),
    github_timeout=_field("integer", "Timeout for Git and GitHub operations, in seconds.", 90),
    workers=_field("integer", "Maximum independent jobs that arondir serve can run at once.", 1, maximum=MAX_WORKERS),
    scan_limit=_field("integer", "Maximum assignments and PRs checked per monitoring or review scan.", 20),
    max_repair_rounds=_field("integer", "Agent repair rounds after failed verification. Zero disables repairs.",
                             DEFAULT_REPAIR_ROUNDS, minimum=0),
    retention_days=_field("integer", "How long to keep logs and completed experiments, in days.", 30),
    auto_prepare=_field("boolean", "Discover offline checks and prepare pnpm environments.", True),
    project_cache_limit_mib=_field("integer", "Cache budget for completed projects, in MiB.", 10240),
    toolchains=_field("array", "Directory names under data_dir/toolchains, in PATH order.", [], uniqueItems=True),
    checks={"type": "object", "additionalProperties": _field(
        "array", 'Verification commands in the sandbox. Use "owner/repo" or "*" as the key.', minItems=1,
    )},
    github=_table(
        default=_identity("Account used for tasks without an override.", "user"),
        implementation=_identity("Implement changes and maintain the resulting PRs."),
        pr_review=_identity("Review PRs and follow up on published reviews."),
        pr_maintenance=_identity("Maintain existing PRs in standalone assignments."),
        autoresearch=_identity("Publish experiments and maintain the resulting PRs."),
        specs=_identity("Read and update the private assignment queue."),
        propose_config=_identity("Propose shared review policy changes."),
        app={
            **_table(
                id=_field("integer", "Numeric GitHub App ID. Set on the host."),
                installation_id=_field(
                    "integer",
                    "Default numeric GitHub App installation ID (optional when installations is set). Set on the host.",
                ),
                installations={
                    "type": "object",
                    "description": (
                        "Optional per-owner GitHub App installation IDs (case-insensitive GitHub user "
                        "or organization login to numeric installation ID). Set on the host."
                    ),
                    "additionalProperties": _field(
                        "integer", "Numeric GitHub App installation ID for this owner. Set on the host.",
                    ),
                },
                private_key_file=_field("string", "Worker-only PEM path relative to the host configuration. Set on the host."),
            ),
            "required": ["id"],
            "description": (
                "Host-only deployment setting (must match the host config.toml). "
                "Use [github.app] with id, installation_id and/or [github.app.installations], "
                "and optional private_key_file."
            ),
        },
    ),
    reviews=_table(
        enabled=_field("boolean", "Watch GitHub review requests, commands and opted-in repositories.", False),
        poll_seconds=_field("integer", "Seconds between review scans.", 30, maximum=86400),
        delay_seconds=_field("integer", "Wait after the latest push, in seconds.", 1800, minimum=0, maximum=86400),
        trusted_repos=_field("array", "Approve requested reviews in these allowed repositories, or group: references. "
                                     "owner/* entries approve requested reviews for the whole owner.", []),
        auto_review_repos=_field(
            "array", "Publish reviews of open PRs without a request in these allowed repositories, or group: references. "
                     "owner/* entries publish unsolicited reviews across the owner. "
                     "Requires github.pr_review set to app.", [],
        ),
        owner=_field("boolean", "Include PRs by the configured owner in auto_review_repos.", True),
        self=_field(
            "boolean", "Give comment-only feedback on the reviewing app's own PRs in auto_review_repos.", True,
        ),
        bots=_field("boolean", "Include PRs by other bots in auto_review_repos.", False),
        drafts=_field(
            "boolean", "Comment on drafts in auto_review_repos and review again when ready.", False,
        ),
        publish_checks=_field(
            "boolean", "Show Arondir Review progress for approved GitHub requests, commands and auto-reviews. "
            "Requires a GitHub App with Checks write access.", False,
        ),
        pending_notice=_field(
            "boolean", "Post a pending re-review notice during the push delay, with reaction acceleration. "
            "Requires Issues write access.", True,
        ),
        instructions=_field("string", "Additional review instructions, up to 16 KiB.", ""),
        rules_dir=_field("string", "Host directory for modular review rules. Empty disables it.", DEFAULT_REVIEW_RULES_DIR),
        max_passes=_field(
            "integer", "Maximum review passes before overflow passes merge into default.", DEFAULT_MAX_PASSES,
            maximum=MAX_REVIEW_PASSES,
        ),
        max_diff_chunks=_field(
            "integer", "Maximum package/directory diff chunks for large PR blocking passes.", DEFAULT_MAX_DIFF_CHUNKS,
            maximum=MAX_DIFF_CHUNKS,
        ),
        min_confidence=_field(
            "string",
            "Minimum finding confidence before publication; medium or high runs a single-shot self-calibration filter.",
            DEFAULT_MIN_CONFIDENCE,
            enum=list(CONFIDENCE_LEVELS),
        ),
        policy_repo=_field("string", "Optional repository for the separate, limited review policy.", ""),
        policy_branch=_field("string", "Trusted branch for the review policy.", "main"),
        policy_path=_field("string", "Relative TOML path for the review policy.", "arondir.toml"),
    ),
    email=_table(
        enabled=_field("boolean", "Send worker notifications.", False),
        backend=_field("string", "Delivery service.", "smtp", enum=["smtp", "resend"]),
        **{"from": _field("string", "Sender email address.")},
        to=_field("array", "Recipient email addresses."),
        resend_api_key_env=_field("string", "Environment variable holding the Resend key.", "RESEND_API_KEY"),
        host=_field("string", "SMTP relay hostname."),
        port=_field("integer", "SMTP port. Defaults to 465 with TLS, otherwise 587.", maximum=65535),
        security=_field("string", "SMTP transport security.", "starttls", enum=["tls", "starttls"]),
        username=_field("string", "SMTP login, if required."),
        password_env=_field("string", "Name of the SMTP password variable, never its value."),
    ),
    autoresearch=_table(
        enabled=_field("boolean", "Accept optimization experiments.", True),
        pi_bin=_field("string", "Path to the Pi executable. Set in the deployment."),
        extension_path=_field("string", "Directory of the pi-autoresearch extension. Set in the deployment."),
        default_max_iterations=_field("integer", "Iteration budget for new experiments.", 25),
        max_iterations_limit=_field("integer", "Maximum allowed iteration budget.", 100),
        default_max_minutes=_field("integer", "Time budget for new experiments, in minutes.", 60),
        max_minutes_limit=_field("integer", "Maximum time budget, in minutes.", 480),
        default_open_pr=_field("boolean", "Open a pull request for accepted improvements.", True),
        notify_on_complete=_field("boolean", "Send an email when an experiment finishes.", True),
        resume_on_restart=_field("boolean", "Resume interrupted experiments within the remaining budgets.", True),
    ),
    mcp=_table(
        enabled=_field("boolean", "Enable the worker's MCP job policy.", False),
        allow_auto_merge=_field("boolean", "Permit delegated automatic merges.", False),
        auto_merge_require_checks=_field("boolean", "Require successful checks before merging.", True),
        merge_check_settle_seconds=_field("integer", "Seconds to wait for checks to appear.", 60, minimum=0),
        allow_pr_maintenance=_field("boolean", "Allow MCP clients to request PR maintenance.", True),
        default_merge_method=_field("string", "Must be one of the allowed methods.", "squash", enum=list(MERGE_METHODS)),
        allowed_merge_methods=_field("array", "Supported merge methods.", list(MERGE_METHODS), minItems=1),
        max_scopes=_field("array", "Upper bound on permissions granted to MCP clients.", list(MCP_SCOPES), minItems=1),
        monitor_interval_seconds=_field("integer", "Seconds between checks for active MCP jobs.", 60),
    ),
)
SCHEMA.update(title="Arondir", required=["owner", "allowed_repos", "endpoints", "models", "routing"])


def _check_table(values, table, prefix=""):
    for key, value in values.items():
        field = prefix + key
        prop = table.get("properties", {}).get(key, table["additionalProperties"])
        if not prop:
            raise ValueError(f"{field} is not a recognized setting")
        kind = prop["type"]
        expected = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int}[kind]
        if type(value) is not expected:
            raise ValueError(f"{field} must have type {kind}")
        if kind == "object":
            _check_table(value, prop, field + ".")
        if kind == "array" and not all(isinstance(item, str) for item in value):
            raise ValueError(f"{field} must be a list of strings")
        if "minimum" in prop and value < prop["minimum"]:
            raise ValueError(f"{field} must be at least {prop['minimum']}")
        if "maximum" in prop and value > prop["maximum"]:
            raise ValueError(f"{field} must be at most {prop['maximum']}")
        if "enum" in prop and value not in prop["enum"]:
            raise ValueError(f"{field} must be one of {', '.join(prop['enum'])}")


def validate_fields(config):
    _check_table(config, SCHEMA)
    if not _valid_branch(config.get("specs_branch", "main")):
        raise ValueError("specs_branch must be a valid Git branch")
    validate_models(config)
    names = config.get("toolchains", [])
    if len(set(names)) != len(names) or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", n) for n in names):
        raise ValueError("toolchains must contain distinct directory names")
    email = config.get("email", {})
    for key in ("password_env", "resend_api_key_env"):
        if key in email and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", email[key]):
            raise ValueError(f"email.{key} must name an environment variable")
