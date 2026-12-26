"""Standalone commands in a pull request's top-level conversation."""
import re

from .github import GitHubError
from .review_config import effective_reviews

_REACTION_RETRY_DELAYS = (60, 120)
_MAX_PR_REACTION_CLEANUP_ATTEMPTS = 3


def command_text(slug, item):
    if not slug:
        return None
    # Match the entire comment. Four leading spaces would be a Markdown code block.
    match = re.fullmatch(
        rf" {{0,3}}@{re.escape(slug)}(?:\[bot\])?[ \t]+(review(?:[ \t]+security)?|rereview|stop)[ \t]*(?:\r?\n)?",
        item.get("body") or "", re.IGNORECASE | re.ASCII,
    )
    return " ".join(match[1].lower().split()) if match else None


def latest_command(github, repo, slug, thread, previous):
    """Use GitHub's ascending comment IDs. Never replay an older command after a deletion."""
    floor = previous["id"] if previous else 0
    # Once stopped, only a new comment can resume the watch.
    minimum = floor + 1 if previous and previous["action"] == "stop" else floor
    denied = set()
    for item in reversed(thread):
        if item["id"] < minimum:
            break
        action = command_text(slug, item)
        user = item.get("user") or {}
        if (not action or user.get("type") != "User" or (user.get("login") or "").lower().endswith("[bot]")
                or item.get("performed_via_github_app")
                or item.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}
                or user.get("id") in denied):
            continue
        if github.can_command_review(repo, user):
            return {"id": item["id"], "action": action, "author": user["id"]}
        denied.add(user.get("id"))
    if previous:
        # Revocation, removal or editing a command away suspends its follow-up.
        return previous if previous["action"] == "stop" else {"id": floor, "action": "stop"}
    return None


def stopped(row):
    return row.get("command", {}).get("action") == "stop"


def acknowledge(watch, row, command):
    """Only acknowledge a command selected from the live PR conversation."""
    if not watch.slug or not command or "author" not in command:
        return
    content = "+1" if command["action"] == "stop" else "eyes"
    reaction = {"id": command["id"], "content": content, "actor": watch.worker.actor}
    previous = row.get("reaction", {})
    attempt = 0
    if all(previous.get(k) == v for k, v in reaction.items()):
        if "retry_at" not in previous or watch.now < previous["retry_at"]:
            return
        attempt = previous["attempt"]
    if not watch.authorized(row):
        return
    try:
        # A check creation or receipt lookup can outlast the original command.
        thread = watch.github.comments(row["repo"], row["number"])
        if watch.read_command(row["repo"], row, thread) != command:
            return
        if effective_reviews(watch.config, watch.github) != watch.policy:
            return
        # An operator may have stopped this PR during the network reads.
        watch.decisions()
        if not watch.authorized(row):
            return
        watch.github.react_to_comment(row["repo"], command["id"], content)
    except (GitHubError, OSError, ValueError) as exc:
        # A stop withdraws consent. Never replay it from saved state.
        rejected = any(code in str(exc) for code in ("HTTP 403", "HTTP 404", "HTTP 422"))
        if content == "eyes" and not rejected and attempt < len(_REACTION_RETRY_DELAYS):
            reaction.update(attempt=attempt + 1, retry_at=watch.clock() + _REACTION_RETRY_DELAYS[attempt])
        watch.worker.emit("review_reaction_failed", repo=row["repo"], number=row["number"])
    row["reaction"] = reaction


def remember_command(watch, row, command):
    if command and command != row.get("command"):
        if command["action"] == "stop":
            # Use the existing grant before this command withdraws it.
            acknowledge(watch, row, command)
        if row.get("reaction", {}).get("id") != command["id"] or "author" not in command:
            row.pop("reaction", None)
        row["command"] = command
        row.pop("change", None)
        # A missing or revoked comment pauses follow-up. Only an explicit
        # stop from an authorized author also withdraws the single-PR grant.
        if stopped(row) and "author" in command:
            row.pop("approved", None)


def start_pr_reaction(watch, row):
    """Best-effort temporary 👀 reaction on the PR while a review is actively running."""
    if not hasattr(watch, "github") or not hasattr(watch.github, "react_to_issue"):
        return
    watch.decisions()
    if not watch.authorized(row):
        return
    actor = watch.worker.actor
    existing = row.get("pr_reaction")
    if (isinstance(existing, dict)
            and (existing.get("actor") or "").casefold() == actor.casefold()
            and type(existing.get("id")) is int):
        return
    is_app = bool(watch.worker.github_app)
    try:
        result = watch.github.react_to_issue(row["repo"], row["number"], "eyes")
    except (GitHubError, OSError, ValueError) as exc:
        watch.worker.emit("review_pr_reaction_failed", repo=row["repo"], number=row["number"])
        rejected = any(code in str(exc) for code in ("HTTP 403", "HTTP 404", "HTTP 410", "HTTP 422"))
        if is_app and not rejected:
            row["pr_reaction"] = {"id": None, "actor": actor, "lookup": True}
            watch.save()
        return
    if isinstance(result, dict) and type(result.get("id")) is int and result["id"] > 0:
        if result.get("created") is True or is_app:
            row["pr_reaction"] = {"id": result["id"], "actor": actor}
            watch.save()


def clear_pr_reaction(watch, row):
    """Best-effort removal of the temporary 👀 reaction once a review settles or stops."""
    record = row.get("pr_reaction")
    if not isinstance(record, dict):
        return
    if not hasattr(watch, "github") or not hasattr(watch.github, "delete_issue_reaction"):
        row.pop("pr_reaction", None)
        watch.save()
        return
    actor = watch.worker.actor
    if (record.get("actor") or "").casefold() != actor.casefold():
        return
    try:
        if record.get("id") is None and record.get("lookup"):
            if not hasattr(watch.github, "issue_reactions"):
                row.pop("pr_reaction", None)
                watch.save()
                return
            items = watch.github.issue_reactions(row["repo"], row["number"], content="eyes")
            match = next(
                (
                    item for item in items
                    if isinstance(item, dict)
                    and type(item.get("id")) is int and item["id"] > 0
                    and ((item.get("user") or {}).get("login") or "").casefold() == actor.casefold()
                ),
                None,
            )
            if not match:
                row.pop("pr_reaction", None)
                watch.save()
                return
            record["id"] = match["id"]
            record.pop("lookup", None)
            watch.save()
        if type(record.get("id")) is int and record["id"] > 0:
            watch.github.delete_issue_reaction(row["repo"], row["number"], record["id"])
        row.pop("pr_reaction", None)
        watch.save()
    except (GitHubError, OSError, ValueError) as exc:
        watch.worker.emit("review_pr_reaction_failed", repo=row["repo"], number=row["number"])
        attempts = int(record.get("attempts") or 0) + 1
        gone = any(code in str(exc) for code in ("HTTP 403", "HTTP 404", "HTTP 410"))
        if gone or attempts >= _MAX_PR_REACTION_CLEANUP_ATTEMPTS:
            row.pop("pr_reaction", None)
        else:
            record["attempts"] = attempts
        watch.save()


def start_manual_pr_reaction(github, repo, number, *, is_app, emit):
    """Best-effort temporary 👀 reaction for non-automatic public reviews."""
    if not hasattr(github, "react_to_issue"):
        return None
    try:
        result = github.react_to_issue(repo, number, "eyes")
    except (GitHubError, OSError, ValueError):
        emit("review_pr_reaction_failed", repo=repo, number=number)
        return None
    if isinstance(result, dict) and type(result.get("id")) is int and result["id"] > 0:
        if result.get("created") is True or is_app:
            return result["id"]
    return None


def clear_manual_pr_reaction(github, repo, number, reaction_id, *, emit):
    """Remove a manual public review's temporary 👀 reaction without failing the review."""
    if reaction_id is None or not hasattr(github, "delete_issue_reaction"):
        return
    try:
        github.delete_issue_reaction(repo, number, reaction_id)
    except (GitHubError, OSError, ValueError):
        emit("review_pr_reaction_failed", repo=repo, number=number)
