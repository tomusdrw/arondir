"""Load operator settings without expanding arbitrary environment variables."""

import errno
import os
import re
import stat
import sys
import tempfile
import tomllib
from email import policy
from email.errors import HeaderParseError
from pathlib import Path
from urllib.parse import urlsplit

REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*/(?:[A-Za-z0-9_.-]+|\*)\Z")
GROUP_PREFIX = "group:"
_GROUP_NAME = re.compile(r"[a-z][a-z0-9_-]*\Z")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\Z")
BOT_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\[bot\]\Z")
MCP_SCOPES: tuple[str, ...] = ("jobs:read", "jobs:submit", "jobs:steer", "jobs:merge")
MERGE_METHODS: tuple[str, ...] = ("squash", "merge", "rebase")
DEFAULT_RULES_FILE = "~/.config/agents/AGENTS.md"
DEFAULT_REASONING_EFFORT = "high"
REASONING_EFFORTS = ("default", "low", "medium", "high")
MAX_WORKERS = 64
DEFAULT_REPAIR_ROUNDS = 4


def _mailbox(value):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        return False
    try:
        header = policy.default.header_factory("To", value)
        return (not header.defects and len(header.addresses) == 1
                and header.groups[0].display_name is None
                and bool(header.addresses[0].username and header.addresses[0].domain))
    except (HeaderParseError, ValueError, IndexError):
        return False


def _choice_list(value: object, allowed: tuple[str, ...], field: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(
        isinstance(item, str) and item in allowed for item in value
    ):
        raise ValueError(f"{field} must be a non-empty subset of {', '.join(allowed)}")
    return list(dict.fromkeys(value))


def _repo_pattern(value, field):
    if not isinstance(value, str) or not REPO_NAME.fullmatch(value) or value.split("/")[1] in {".", ".."}:
        raise ValueError(f"{field} must list owner/repository or owner/* entries")
    return value.lower()


def _bot_login_list(value: object, field: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and BOT_LOGIN.fullmatch(item) for item in value
    ):
        raise ValueError(f"{field} must list GitHub App bot logins ending in [bot]")
    return list(dict.fromkeys(item.lower() for item in value))


def parse_repo_groups(raw):
    """Validate a raw [repo_groups] table into normalized name -> patterns."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("repo_groups must be a table mapping names to repository lists")
    groups = {}
    for name, entries in raw.items():
        key = name.lower() if isinstance(name, str) else ""
        if key in groups:
            raise ValueError(f"repo_groups.{name} duplicates an earlier group name")
        if not _GROUP_NAME.fullmatch(key) or not isinstance(entries, list) or not entries:
            raise ValueError(f"repo_groups.{name} must be a non-empty list under a name like 'core'")
        seen = []
        for entry in entries:
            if isinstance(entry, str) and entry.startswith(GROUP_PREFIX):
                raise ValueError(f"repo_groups.{name} must not nest group references")
            pattern = _repo_pattern(entry, f"repo_groups.{name}")
            if pattern not in seen:
                seen.append(pattern)
        groups[key] = seen
    return groups


def expand_groups(value, groups, field, *, ceiling=None):
    """Expand group: references into a deduplicated, lowercased pattern list."""
    from .inbox import _repo_allowed

    if not isinstance(value, list):
        raise ValueError(f"{field} must list owner/repository, owner/* or group: references")
    expanded = []
    for entry in value:
        if isinstance(entry, str) and entry.startswith(GROUP_PREFIX):
            name = entry[len(GROUP_PREFIX):].lower()
            if name not in groups:
                raise ValueError(f"{field} references unknown {entry}")
            candidates = groups[name]
        else:
            candidates = [_repo_pattern(entry, field)]
        for pattern in candidates:
            if ceiling is not None:
                if pattern.endswith("/*"):
                    if pattern not in {c.lower() for c in ceiling}:
                        raise ValueError(f"{field} entry {pattern} is outside allowed_repos")
                elif not _repo_allowed(pattern, ceiling):
                    raise ValueError(f"{field} entry {pattern} is outside allowed_repos")
            if pattern not in expanded:
                expanded.append(pattern)
    return expanded


def _validate_github(settings, directory):
    from .coordination import WORK_TYPES

    modes = WORK_TYPES | {"default", "specs", "propose_config"}
    if not isinstance(settings, dict) or settings.keys() - modes - {"app"}:
        raise ValueError("github must be a table of recognized settings")
    settings.setdefault("default", "user")
    for task in modes & settings.keys():
        if settings[task] not in ("user", "app"):
            raise ValueError(f"github.{task} must be user or app")
    if "app" not in settings and "app" not in settings.values():
        return
    app = settings.get("app")
    if not isinstance(app, dict) or app.keys() - {"id", "installation_id", "installations", "private_key_file"}:
        raise ValueError(
            "configure [github.app] with id, installation_id and/or [github.app.installations], "
            "and optional private_key_file"
        )
    if type(app.get("id")) is not int or app["id"] <= 0:
        raise ValueError("github.app.id must be a positive integer")
    if "installation_id" in app:
        if type(app["installation_id"]) is not int or app["installation_id"] <= 0:
            raise ValueError("github.app.installation_id must be a positive integer")
    if "installations" in app:
        raw_installations = app["installations"]
        if not isinstance(raw_installations, dict):
            raise ValueError("github.app.installations must be a table mapping GitHub owners to installation IDs")
        normalized = {}
        for owner, inst_id in raw_installations.items():
            if not isinstance(owner, str) or not LOGIN.fullmatch(owner):
                raise ValueError(f"github.app.installations key {owner!r} must be a GitHub login")
            lower = owner.lower()
            if lower in normalized:
                raise ValueError(f"github.app.installations duplicates owner {owner}")
            if type(inst_id) is not int or inst_id <= 0:
                raise ValueError(f"github.app.installations.{owner} must be a positive integer")
            normalized[lower] = inst_id
        app["installations"] = normalized
    if "installation_id" not in app and not app.get("installations"):
        raise ValueError("configure github.app.installation_id or a non-empty github.app.installations table")
    if "private_key_file" in app:
        path = app["private_key_file"]
        if not isinstance(path, str) or not path.strip() or "\0" in path:
            raise ValueError("github.app.private_key_file must be a nonempty path")
        app["private_key_file"] = str(directory / Path(path).expanduser())


def _validate_mcp(mcp: object) -> dict:
    if not isinstance(mcp, dict):
        raise ValueError("mcp must be a configuration table")
    for key, default in (
        ("enabled", False),
        ("allow_auto_merge", False),
        ("auto_merge_require_checks", True),
        ("allow_pr_maintenance", True),
    ):
        if type(mcp.setdefault(key, default)) is not bool:
            raise ValueError(f"mcp.{key} must be a boolean")
    for key, minimum in (("merge_check_settle_seconds", 0), ("monitor_interval_seconds", 1)):
        if type(mcp.setdefault(key, 60)) is not int or mcp[key] < minimum:
            raise ValueError(f"mcp.{key} must be an integer >= {minimum}")
    mcp["allowed_merge_methods"] = _choice_list(
        mcp.setdefault("allowed_merge_methods", list(MERGE_METHODS)),
        MERGE_METHODS,
        "mcp.allowed_merge_methods",
    )
    default_method = mcp.setdefault("default_merge_method", "squash")
    if not isinstance(default_method, str) or default_method not in mcp["allowed_merge_methods"]:
        raise ValueError("mcp.default_merge_method must be in mcp.allowed_merge_methods")
    mcp["max_scopes"] = _choice_list(
        mcp.setdefault("max_scopes", list(MCP_SCOPES)),
        MCP_SCOPES,
        "mcp.max_scopes",
    )
    return mcp


def _write_migrated_config(path: Path, text: str) -> None:
    target = path.resolve() if path.is_symlink() else path
    mode = stat.S_IMODE(target.stat().st_mode)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".arondir-migrate-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(text.encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def load(path: Path) -> dict:
    from .config_migrate import migrate_config_text

    path = path.expanduser().absolute()
    raw_text = path.read_bytes().decode("utf-8")
    text, changed = migrate_config_text(raw_text)
    parsed = parse(text, path)
    if changed:
        try:
            _write_migrated_config(path, text)
        except OSError as exc:
            if exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM, errno.EBUSY):
                print(
                    f"Arondir: migrated configuration in memory ({path} is read-only; "
                    "update the host file to persist the migrated configuration).",
                    file=sys.stderr,
                )
            else:
                raise
    return parsed


def _validate_pr_maintenance(settings, repo_groups, allowed):
    defaults = {"auto_merge_assigned_prs": [], "trusted_review_bots": []}
    if not isinstance(settings, dict) or settings.keys() - defaults.keys():
        raise ValueError("pr_maintenance must be a table of recognized settings")
    settings = defaults | settings
    settings["auto_merge_assigned_prs"] = expand_groups(
        settings["auto_merge_assigned_prs"], repo_groups, "pr_maintenance.auto_merge_assigned_prs",
        ceiling=allowed,
    )
    settings["trusted_review_bots"] = _bot_login_list(
        settings["trusted_review_bots"], "pr_maintenance.trusted_review_bots",
    )
    return settings


def _validate_issues(settings, repo_groups, allowed, *, specs_url):
    defaults = {
        "auto_intake_repos": [],
        "staged_repos": [],
        "auto_merge_repos": [],
        "auto_merge_require_checks": True,
        "merge_check_settle_seconds": 60,
        "default_merge_method": "squash",
        "beta_label": "in-beta",
    }
    if not isinstance(settings, dict) or settings.keys() - defaults.keys():
        raise ValueError("issues must be a table of recognized settings")
    settings = defaults | settings
    for key in ("auto_intake_repos", "staged_repos", "auto_merge_repos"):
        settings[key] = expand_groups(
            settings[key], repo_groups, f"issues.{key}", ceiling=allowed,
        )
    if settings["auto_intake_repos"] and not specs_url:
        raise ValueError("issues.auto_intake_repos requires specs_url")
    if type(settings["auto_merge_require_checks"]) is not bool:
        raise ValueError("issues.auto_merge_require_checks must be a boolean")
    if type(settings["merge_check_settle_seconds"]) is not int or settings["merge_check_settle_seconds"] < 0:
        raise ValueError("issues.merge_check_settle_seconds must be an integer >= 0")
    if not isinstance(settings["default_merge_method"], str) or settings["default_merge_method"] not in MERGE_METHODS:
        raise ValueError(f"issues.default_merge_method must be one of {', '.join(MERGE_METHODS)}")
    beta_label = settings["beta_label"]
    if not isinstance(beta_label, str) or len(beta_label) > 50 or any(ord(c) < 32 for c in beta_label):
        raise ValueError("issues.beta_label must be a string up to 50 characters without control characters")
    return settings


def parse(text: str, path: Path, *, strict: bool = False) -> dict:
    """Validate a draft exactly where it will be used, including relative rules_file."""
    from .models import validate_models
    from .review_config import validate_reviews

    path = path.expanduser().absolute()
    config = tomllib.loads(text)
    # Retired keys are defined once, in the migration that replaces them.
    from .config_migrate import _OLD_MODEL_KEYS, _PR_MAINTENANCE_KEYS, _REVIEW_RENAMES, _TOP_RENAMES

    retired = sorted(
        (_OLD_MODEL_KEYS | set(_PR_MAINTENANCE_KEYS) | {"legacy_owner"}
         | {old for old, _ in _TOP_RENAMES}) & config.keys()
    )
    if retired:
        raise ValueError(f"retired top-level setting(s): {', '.join(retired)}; run the configuration migration")
    if isinstance(config.get("reviews"), dict):
        retired_reviews = sorted({old for old, _ in _REVIEW_RENAMES} & config["reviews"].keys())
        if retired_reviews:
            raise ValueError(
                f"retired reviews setting(s): {', '.join(retired_reviews)}; run the configuration migration"
            )
    if strict:
        from .config_schema import validate_fields

        validate_fields(config)
    if not isinstance(config.get("owner"), str) or not config["owner"].strip():
        raise ValueError("set owner in the configuration file")
    validate_models(config)
    if not LOGIN.fullmatch(config["owner"]):
        raise ValueError("owner must be a GitHub login")
    _validate_github(config.setdefault("github", {}), path.parent)
    config["repo_groups"] = parse_repo_groups(config.get("repo_groups"))
    allowed = expand_groups(config.get("allowed_repos"), config["repo_groups"], "allowed_repos")
    if not allowed:
        raise ValueError("allowed_repos must list owner/repository or owner/* entries")
    config["allowed_repos"] = allowed
    config["pr_maintenance"] = _validate_pr_maintenance(
        config.get("pr_maintenance", {}), config["repo_groups"], allowed,
    )
    data = config.get("data_dir", "~/.local/state/arondir")
    config["data_dir"] = str(Path(data).expanduser().resolve())
    rules_explicit = "rules_file" in config
    rules_file = config.get("rules_file", DEFAULT_RULES_FILE)
    if not isinstance(rules_file, str):
        raise ValueError("rules_file must be a string")
    config["rules_file"] = str(path.parent / os.path.expanduser(rules_file)) if rules_file.strip() else ""
    config["_rules_file_explicit"] = rules_explicit and bool(config["rules_file"])
    config.setdefault("specs_url", "")
    config.setdefault("specs_branch", "main")
    if config["specs_url"] and "://" in config["specs_url"]:
        u = urlsplit(config["specs_url"])
        if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("specs_url must be a credential-free HTTPS URL or a local path")
        github = config["github"]
        if github.get("specs", github["default"]) == "app" and u.netloc.lower() != "github.com":
            raise ValueError("github.specs in app mode requires a github.com remote or a local path")
    elif config["specs_url"]:
        config["specs_url"] = str(Path(config["specs_url"]).expanduser().resolve())
    config["issues"] = _validate_issues(
        config.get("issues", {}), config["repo_groups"], allowed, specs_url=config["specs_url"],
    )
    for key, default in (("task_timeout", 900), ("github_timeout", 90), ("retention_days", 30), ("scan_limit", 20),
                         ("workers", 1), ("project_cache_limit_mib", 10240)):
        if type(config.setdefault(key, default)) is not int or config[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    if config["workers"] > MAX_WORKERS:
        raise ValueError(f"workers must be at most {MAX_WORKERS}")
    rounds = config.setdefault("max_repair_rounds", DEFAULT_REPAIR_ROUNDS)
    if type(rounds) is not int or rounds < 0:
        raise ValueError("max_repair_rounds must be a non-negative integer")
    if type(config.setdefault("auto_prepare", True)) is not bool:
        raise ValueError("auto_prepare must be a boolean")
    checks = config.setdefault("checks", {})
    if not isinstance(checks, dict) or not all(
        isinstance(cmds, list) and cmds and all(isinstance(c, str) and c.strip() for c in cmds)
        for cmds in checks.values()
    ):
        raise ValueError("checks must map repositories (or *) to nonempty lists of shell commands")
    email = config.setdefault("email", {})
    if not isinstance(email, dict):
        raise ValueError("email must be a configuration table")
    if type(email.get("enabled", False)) is not bool:
        raise ValueError("email.enabled must be a boolean")
    if email.get("enabled"):
        backend = email.get("backend", "smtp")
        if backend not in ("smtp", "resend"):
            raise ValueError("email.backend must be smtp or resend")
        if not _mailbox(email.get("from")):
            raise ValueError("email.from must be a sender address")
        if not isinstance(email.get("to"), list) or not email["to"] or not all(
            _mailbox(v) for v in email["to"]
        ):
            raise ValueError("email.to must be a list of recipient addresses")
        if backend == "resend":
            key_env = email.setdefault("resend_api_key_env", "RESEND_API_KEY")
            if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
                raise ValueError("email.resend_api_key_env must name an environment variable")
        else:
            if not isinstance(email.get("host"), str) or not email["host"].strip():
                raise ValueError("email.host is required for SMTP")
            if email.get("security", "starttls") not in {"tls", "starttls"}:
                raise ValueError("email.security must be tls or starttls")
            if email.get("username") and not email.get("password_env"):
                raise ValueError("set email.password_env to the name of the SMTP password variable")
    autoresearch = config.setdefault("autoresearch", {})
    if not isinstance(autoresearch, dict):
        raise ValueError("autoresearch must be a configuration table")
    for key, default in (
        ("enabled", True),
        ("default_open_pr", True),
        ("notify_on_complete", True),
        ("resume_on_restart", True),
    ):
        if type(autoresearch.setdefault(key, default)) is not bool:
            raise ValueError(f"autoresearch.{key} must be a boolean")
    for key in ("pi_bin", "extension_path"):
        value = autoresearch.setdefault(key, None)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"autoresearch.{key} must be a nonempty string")
    for key, default in (
        ("default_max_iterations", 25),
        ("max_iterations_limit", 100),
        ("default_max_minutes", 60),
        ("max_minutes_limit", 480),
    ):
        if type(autoresearch.setdefault(key, default)) is not int or autoresearch[key] < 1:
            raise ValueError(f"autoresearch.{key} must be a positive integer")
    if autoresearch["default_max_iterations"] > autoresearch["max_iterations_limit"]:
        raise ValueError("autoresearch.default_max_iterations must not exceed autoresearch.max_iterations_limit")
    if autoresearch["default_max_minutes"] > autoresearch["max_minutes_limit"]:
        raise ValueError("autoresearch.default_max_minutes must not exceed autoresearch.max_minutes_limit")
    config["mcp"] = _validate_mcp(config.setdefault("mcp", {}))
    config["reviews"] = validate_reviews(config, config_dir=path.parent)
    return config
