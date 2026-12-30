"""Folded, contextual help appended to Arondir's GitHub comments."""
from arondir.review_help import pending_help, question_help, review_help, slug_for


def test_slug_only_for_app_identity():
    assert slug_for("Arondir-Bot[bot]", True) == "arondir-bot"
    assert slug_for("worker", False) is None
    assert slug_for("worker", True) == "worker"


def test_no_help_without_app_slug():
    assert review_help(None) == ""
    assert pending_help(None) == ""
    assert question_help(None) == ""


def test_review_help_is_folded_and_lists_only_review_commands():
    help = review_help("arondir-bot")
    assert help.startswith("<details>") and "<details open" not in help
    assert "<summary>" in help
    for command in ("@arondir-bot review", "@arondir-bot review security",
                    "@arondir-bot rereview", "@arondir-bot stop"):
        assert command in help
    # Contextual only: no configuration or unrelated workflow settings.
    assert "publish_checks" not in help and "auto_review_repos" not in help
    assert "delay_seconds" not in help


def test_pending_help_mentions_reaction_acceleration():
    help = pending_help("arondir-bot")
    assert help.startswith("<details>")
    assert "🚀" in help and "👀" in help and "@arondir-bot rereview" in help


def test_question_help_is_folded_and_minimal():
    help = question_help("arondir-bot")
    assert help.startswith("<details>")
    assert "Reply" in help and "@arondir-bot rereview" not in help
