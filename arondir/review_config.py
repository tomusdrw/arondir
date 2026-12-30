"""Automatic review policy, with an optional operator-controlled GitHub source."""
import base64
import hashlib
import os
import re
import tomllib
import uuid
from pathlib import Path

from .autoresearch_store import _atomic_write_json, _read_json_file, _valid_branch
from .config import expand_groups
from .github import GitHubError, REPO, SHA
from .github_auth import app_for
from .review_diff import DEFAULT_MAX_DIFF_CHUNKS, MAX_DIFF_CHUNKS

_MAX_CONFIG_BYTES = 64 * 1024
_SHARED_KEYS = {"enabled", "delay_seconds", "trusted_repos", "instructions"}
DEFAULT_REVIEW_RULES_DIR = "reviews"
DEFAULT_MAX_PASSES = 4
MAX_REVIEW_PASSES = 6
CONFIDENCE_LEVELS = ("low", "medium", "high")
DEFAULT_MIN_CONFIDENCE = "low"


def _exact_repo(value):
    return isinstance(value, str) and REPO.fullmatch(value) and value.split("/")[1] not in {".", ".."}


def validate_reviews(config: dict, *, config_dir: Path | None = None) -> dict:
    settings = config.get("reviews", {})
    defaults = {
        "enabled": False, "poll_seconds": 30, "delay_seconds": 1800, "instructions": "",
        "rules_dir": DEFAULT_REVIEW_RULES_DIR, "max_passes": DEFAULT_MAX_PASSES,
        "max_diff_chunks": DEFAULT_MAX_DIFF_CHUNKS, "min_confidence": DEFAULT_MIN_CONFIDENCE,
        "trusted_repos": [], "auto_review_repos": [], "publish_checks": False,
        "auto_review_owner": True, "auto_review_self": True, "auto_review_bots": False, "auto_review_drafts": False,
        "config_repo": "", "config_branch": "main", "config_path": "arondir.toml",
    }
    if not isinstance(settings, dict) or settings.keys() - defaults.keys():
        raise ValueError("reviews must be a table of recognized settings")
    settings = defaults | settings
    for key, default in defaults.items():
        if type(default) is bool and type(settings[key]) is not bool:
            raise ValueError(f"reviews.{key} must be a boolean")
    for key, minimum in (("poll_seconds", 1), ("delay_seconds", 0)):
        if type(settings[key]) is not int or not minimum <= settings[key] <= 86400:
            raise ValueError(f"reviews.{key} must be an integer between {minimum} and 86400")
    if type(settings["max_passes"]) is not int or not 1 <= settings["max_passes"] <= MAX_REVIEW_PASSES:
        raise ValueError(f"reviews.max_passes must be an integer between 1 and {MAX_REVIEW_PASSES}")
    if type(settings["max_diff_chunks"]) is not int or not 1 <= settings["max_diff_chunks"] <= MAX_DIFF_CHUNKS:
        raise ValueError(f"reviews.max_diff_chunks must be an integer between 1 and {MAX_DIFF_CHUNKS}")
    if not isinstance(settings["min_confidence"], str) or settings["min_confidence"] not in CONFIDENCE_LEVELS:
        raise ValueError(f"reviews.min_confidence must be one of {', '.join(CONFIDENCE_LEVELS)}")
    instructions = settings["instructions"]
    if not isinstance(instructions, str) or len(instructions.encode()) > 16384 or "\0" in instructions:
        raise ValueError("reviews.instructions must be text of at most 16 KiB")
    raw_rules_dir = settings["rules_dir"]
    if not isinstance(raw_rules_dir, str) or "\0" in raw_rules_dir:
        raise ValueError("reviews.rules_dir must be a path string")
    if config_dir is not None:
        config["_review_rules_dir_explicit"] = bool(raw_rules_dir.strip()) and raw_rules_dir != DEFAULT_REVIEW_RULES_DIR
        settings["rules_dir"] = str(config_dir / os.path.expanduser(raw_rules_dir)) if raw_rules_dir.strip() else ""
    elif not raw_rules_dir.strip():
        settings["rules_dir"] = ""
    for key in ("trusted_repos", "auto_review_repos"):
        settings[key] = expand_groups(
            settings[key], config.get("repo_groups", {}), f"reviews.{key}",
            ceiling=config["allowed_repos"],
        )
    github = config.get("github", {})
    if settings["auto_review_repos"] and github.get("pr_review", github.get("default")) != "app":
        raise ValueError('reviews.auto_review_repos requires github.pr_review = "app"')

    if settings["config_repo"] != "" and not _exact_repo(settings["config_repo"]):
        raise ValueError("reviews.config_repo must be an exact owner/repository")
    if not _valid_branch(settings["config_branch"]):
        raise ValueError("invalid reviews.config_branch")
    path = settings["config_path"]
    if (not isinstance(path, str) or not re.fullmatch(r"[a-zA-Z0-9_./-]+\.toml", path)
            or any(part.lower() in {"", ".", "..", ".git"} for part in path.split("/"))):
        raise ValueError("reviews.config_path must be a relative TOML file path")
    return settings


def _apply_shared(config, settings, text):
    if len(text.encode()) > _MAX_CONFIG_BYTES:
        raise ValueError("Shared review policy exceeds 64 KiB")
    try:
        document = tomllib.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("Invalid shared review TOML") from None
    override = document.get("reviews")
    if document.keys() != {"reviews"} or not isinstance(override, dict) or override.keys() - _SHARED_KEYS:
        raise ValueError("Shared policy may contain only [reviews] with " + ", ".join(sorted(_SHARED_KEYS)))
    return validate_reviews(config | {"reviews": settings | override})


def _read_branch(github, settings, branch):
    """Resolve the branch and its file together. A tag with the same name is not authoritative."""
    repo = settings["config_repo"]
    owner, name = repo.split("/")
    query = """query($owner:String!, $name:String!, $ref:String!, $path:String!, $proposal:Boolean!) {
      repository(owner:$owner, name:$name) {
        nameWithOwner
        ref(qualifiedName:$ref) { target { ... on Commit {
          oid
          changedFilesIfAvailable @include(if:$proposal)
          parents(first:2) @include(if:$proposal) { nodes { oid } }
          author @include(if:$proposal) { user { login } }
          file(path:$path) { mode object { ... on Blob { byteSize isTruncated text } } }
        } } }
      }
    }"""
    response = github.api("graphql", {"query": query, "variables": {
        "owner": owner, "name": name, "ref": f"refs/heads/{branch}", "path": settings["config_path"],
        "proposal": branch != settings["config_branch"],
    }})
    repository = (response.get("data") or {}).get("repository")
    if response.get("errors") or not repository or repository.get("nameWithOwner", "").lower() != repo.lower():
        raise GitHubError("Cannot verify configured review policy repository")
    if repository["ref"] is None:
        return None, None
    target = repository["ref"]["target"]
    if not target or not SHA.fullmatch(target.get("oid", "")):
        raise GitHubError("Cannot verify review policy branch")
    entry = target["file"]
    if entry is None:
        return target, None
    blob = entry.get("object") or {}
    text = blob.get("text")
    if (entry.get("mode") not in {0o100644, 0o100755} or blob.get("isTruncated") is not False
            or not isinstance(text, str) or len(text.encode()) != blob.get("byteSize")):
        raise GitHubError("Shared review policy must be a complete regular text file")
    return target, text


def effective_reviews(config: dict, github) -> dict:
    """Read fresh policy on each poll. Never retain old permissions after a read failure."""
    settings = validate_reviews(config)
    if not settings["enabled"] or not settings["config_repo"]:
        return settings
    _, text = _read_branch(github, settings, settings["config_branch"])
    if text is None:
        raise GitHubError("Configured review policy branch or file is missing")
    return _apply_shared(config, settings, text)


def _commit_policy(github, settings, branch, expected, raw):
    query = """mutation($input:CreateCommitOnBranchInput!) {
      createCommitOnBranch(input:$input) { commit { oid } }
    }"""
    response = github.api("graphql", {"query": query, "variables": {"input": {
        "branch": {"repositoryNameWithOwner": settings["config_repo"], "branchName": branch},
        "message": {"headline": "Update Arondir review policy"},
        "expectedHeadOid": expected,
        "fileChanges": {"additions": [{
            "path": settings["config_path"], "contents": base64.b64encode(raw).decode("ascii"),
        }]},
    }}})
    change = (response.get("data") or {}).get("createCommitOnBranch") or {}
    oid = (change.get("commit") or {}).get("oid", "")
    if response.get("errors") or not SHA.fullmatch(oid):
        raise GitHubError("Could not verify the proposed configuration commit")
    return oid


def _proposal_url(pull, repo, actor, base, branch):
    url = pull.get("html_url", "")
    if (not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/pull/[1-9][0-9]*", url, re.IGNORECASE)
            or pull["user"]["login"].lower() != actor or pull["base"]["ref"] != base
            or pull["head"]["ref"] != branch or pull["head"]["repo"]["full_name"].lower() != repo.lower()
            or pull.get("state") not in {"open", "closed"}):
        raise GitHubError("GitHub returned an unexpected configuration pull request")
    return url


def propose_reviews(config: dict, github, path: Path) -> str:
    """Resume pending writes or an open proposal. A closed PR ends that proposal's lifetime."""
    settings = validate_reviews(config)
    repo, base = settings["config_repo"], settings["config_branch"]
    if not repo:
        raise ValueError("Set reviews.config_repo to propose a policy")
    with path.open("rb") as stream:
        raw = stream.read(_MAX_CONFIG_BYTES + 1)
    text = raw.decode("utf-8")
    _apply_shared(config, settings, text)
    app = app_for(config, "propose_config")
    owner = config["owner"].lower()
    actor = app.login().lower() if app else owner
    if github.login().lower() != actor:
        raise GitHubError("GitHub login differs from the configured proposal identity")
    current, previous = _read_branch(github, settings, base)
    if not current:
        raise GitHubError("Configured review policy branch is missing")
    if previous == text:
        raise ValueError("Proposed configuration is already in effect")

    # Keep the lookup stable across account switches. The saved actor owns this
    # operation until the PR closes. Records predating app support belong to owner.
    scope = "\0".join([owner, repo.lower(), base, settings["config_path"], ""])
    key = hashlib.sha256(scope.encode() + raw).hexdigest()
    ledger = Path(config["data_dir"]) / "config-proposals" / f"{key}.json"
    intent = _read_json_file(ledger, missing_ok=True)
    pull = None
    if intent is not None:
        branch, expected = intent.get("branch"), intent.get("base")
        previous_actor = intent.get("actor", owner)
        if (not isinstance(previous_actor, str) or not isinstance(branch, str)
                or not re.fullmatch(r"arondir/config-[a-f0-9]{32}", branch)
                or branch == base or not isinstance(expected, str) or not SHA.fullmatch(expected)):
            raise ValueError("Invalid configuration proposal record")
        # open_pull searches all states so a lost response can be reconciled after closure.
        pull = github.open_pull(repo, branch, base)
        if pull and pull.get("state") == "closed":
            _proposal_url(pull, repo, previous_actor, base, branch)
        elif previous_actor != actor:
            raise GitHubError("Restore the previous GitHub identity to reconcile the policy proposal")
    if intent is None or (pull and pull.get("state") == "closed"):
        branch, expected = f"arondir/config-{uuid.uuid4().hex}", current["oid"]
        if branch == base:
            raise ValueError("Proposal branch matches the configured policy branch")
        _atomic_write_json(ledger.parent, ledger.name, {"base": expected, "branch": branch, "actor": actor},
                           exclusive=intent is None)
        pull = None

    head, previous = _read_branch(github, settings, branch)
    if not pull and (head is None or head["oid"] == expected):
        if head is None:
            github.api(f"repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": expected})
        proposed_sha = _commit_policy(github, settings, branch, expected, raw)
    else:
        if (not head or previous != text or head["parents"]["nodes"] != [{"oid": expected}]
                or head["changedFilesIfAvailable"] != 1):
            raise GitHubError("Proposal branch was changed outside Arondir")
        # GitActor.user is a User, so look up the bot author on the exact commit via REST.
        if app:
            author = github.api(f'repos/{repo}/commits/{head["oid"]}').get("author")
        else:
            author = (head.get("author") or {}).get("user")
        if (author or {}).get("login", "").lower() != actor:
            raise GitHubError("Proposal branch was changed outside Arondir")
        proposed_sha = head["oid"]
    if not pull:
        pull = github.create_pull(repo, {
            "title": "Update Arondir review policy", "head": branch, "base": base,
            "body": "Review the policy change before merging. Arondir reads the configured branch on each poll.",
        })
    url = _proposal_url(pull, repo, actor, base, branch)
    if pull["state"] != "open" or pull["head"]["sha"] != proposed_sha:
        raise GitHubError("Configuration pull request no longer matches the proposal")
    return url
