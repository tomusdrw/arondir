"""Standalone commands in a pull request's top-level conversation."""
import re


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


def remember_command(row, command):
    if command and command != row.get("command"):
        row["command"] = command
        row.pop("change", None)
        # A missing or revoked comment pauses follow-up. Only an explicit
        # stop from an authorized author also withdraws the single-PR grant.
        if stopped(row) and "author" in command:
            row.pop("approved", None)
