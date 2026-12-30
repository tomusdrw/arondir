"""Folded, contextual help for Arondir's GitHub comments.

Help is only published in GitHub App mode, where the ``@<slug>`` commands
exist, and only in the form relevant to the comment: pending notices,
reviews and questions on pull requests. Other comments (inline replies,
maintenance feedback) get no help.
"""


def slug_for(actor, has_app):
    """App slug for command mentions, or None when there is no GitHub App."""
    return actor.removesuffix("[bot]").lower() if has_app and actor else None


def _commands(slug):
    return "\n".join([
        f"- `@{slug} review` — request a review.",
        f"- `@{slug} review security` — review, prioritizing security.",
        f"- `@{slug} rereview` — fresh review now, even on the same commit.",
        f"- `@{slug} stop` — stop automatic reviews on this PR.",
    ])


def review_help(slug):
    if not slug:
        return ""
    return (
        "<details>\n<summary>How to control this review</summary>\n\n"
        "Post a command as the whole comment:\n\n"
        f"{_commands(slug)}\n\n"
        "A new push, a new or edited human message, or a re-request also starts a follow-up review.\n"
        "</details>"
    )


def pending_help(slug):
    if not slug:
        return ""
    return (
        "<details>\n<summary>Run the re-review now</summary>\n\n"
        "React 🚀 or 👀 to the pending notice, or post a command as the whole comment:\n\n"
        f"- `@{slug} rereview` — run the re-review now.\n"
        f"- `@{slug} review security` — run now, prioritizing security.\n"
        f"- `@{slug} review` — request a general review.\n"
        f"- `@{slug} stop` — stop automatic reviews on this PR.\n"
        "</details>"
    )


def question_help(slug):
    if not slug:
        return ""
    return (
        "<details>\n<summary>How to answer</summary>\n\n"
        "Reply to this comment with the missing information. Arondir re-checks the PR "
        "after your reply and continues the review.\n"
        "</details>"
    )
