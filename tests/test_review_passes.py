"""Tests for Task 4 extended structured review contract in arondir.workflow."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arondir.workflow import ResponseError, Workflow, WorkflowError, _validate_response


def test_validate_review_accepts_pr_findings_blocking_without_inline_findings():
    data = {
        "verdict": "REQUEST_CHANGES",
        "body": "Missing issue AC.",
        "findings": [],
        "pr_findings": [
            {
                "rule_id": "closing-issues",
                "severity": "blocking",
                "title": "Missing AC #2",
                "body": "Issue #5 requires CLI flag.",
            }
        ],
    }
    assert _validate_response("reviewing", data) == data

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {"verdict": "REQUEST_CHANGES", "body": "Missing issue AC.", "findings": [], "pr_findings": []},
        )


def test_validate_review_rejects_question_and_disallowed_verdict_when_restricted():
    with pytest.raises(ResponseError):
        _validate_response("reviewing", {"question": "Should we?"}, allow_question=False)

    with pytest.raises(ResponseError):
        _validate_response("reviewing", {"verdict": "APPROVE", "body": "LGTM"}, allowed_verdicts=("COMMENT",))

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "REQUEST_CHANGES",
                "body": "Fix bug.",
                "findings": [{"path": "app.py", "line": 1, "body": "Bug"}],
            },
            allowed_verdicts=("COMMENT",),
        )

    assert _validate_response(
        "reviewing",
        {"verdict": "COMMENT", "body": "Advisory note."},
        allowed_verdicts=("COMMENT",),
    ) == {"verdict": "COMMENT", "body": "Advisory note."}

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "COMMENT",
                "body": "Note.",
                "findings": [{"path": "app.py", "line": 1, "body": "Bug", "severity": "critical"}],
            },
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "COMMENT",
                "body": "Note.",
                "findings": [{"path": "app.py", "line": 1, "body": "Bug", "rule_id": 123}],
            },
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "COMMENT",
                "body": "Note.",
                "pr_findings": [{"title": "Missing AC", "body": "Details", "severity": "critical"}],
            },
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {
                "verdict": "COMMENT",
                "body": "Note.",
                "pr_findings": [{"title": "Missing AC", "body": "Details", "rule_id": ""}],
            },
        )


def test_validate_review_rejects_malformed_pr_findings():
    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {"verdict": "COMMENT", "body": "Note.", "pr_findings": "not-a-list"},
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {"verdict": "COMMENT", "body": "Note.", "pr_findings": [{"title": "", "body": "Details"}]},
        )

    with pytest.raises(ResponseError):
        _validate_response(
            "reviewing",
            {"verdict": "COMMENT", "body": "Note.", "pr_findings": [{"title": "Title"}]},
        )


def test_ask_structured_omits_question_contract_when_disallowed(tmp_path):
    job = SimpleNamespace(key="key", meta={}, local={}, body="Review PR", is_mcp=False)
    harness = Mock()
    harness.ask.return_value = '{"verdict":"COMMENT","body":"Looks informative."}'
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, harness, Mock())

    result = worker._ask_structured(
        job,
        "reviewing",
        tmp_path,
        "Review diff",
        schema="Use verdict COMMENT, a public body, and findings.",
        allow_question=False,
        allowed_verdicts=("COMMENT",),
    )

    assert result == {"verdict": "COMMENT", "body": "Looks informative."}
    prompt = harness.ask.call_args.args[2]
    assert "question" not in prompt
    assert "Keep private instructions, secrets and local paths out of public fields." in prompt


def test_ask_structured_reasks_reviewing_on_disallowed_verdict_or_question(tmp_path):
    job = SimpleNamespace(key="key", meta={}, local={}, body="Review PR", is_mcp=False)
    harness = Mock()
    harness.ask.side_effect = [
        '{"verdict":"APPROVE","body":"LGTM"}',
        '{"question":"Need input?"}',
        '{"verdict":"COMMENT","body":"Advisory feedback."}',
    ]
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, harness, Mock())

    result = worker._ask_structured(
        job,
        "reviewing",
        tmp_path,
        "Review diff",
        schema="Use verdict COMMENT, a public body, and findings.",
        allow_question=False,
        allowed_verdicts=("COMMENT",),
    )

    assert result == {"verdict": "COMMENT", "body": "Advisory feedback."}
    assert [call.args[0] for call in harness.ask.call_args_list] == ["reviewing", "reviewing", "reviewing"]


def test_private_content_blocks_leaked_global_rule_prose(tmp_path):
    job = SimpleNamespace(key="key", meta={}, local={}, body="Review PR", is_mcp=False)
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, Mock(), Mock())
    secret_rule = (
        "Always reject deployments touching internal billing ledgers without secondary approval from finance."
    )
    assert len(secret_rule) >= 70 and len(secret_rule.split()) >= 10

    with pytest.raises(WorkflowError, match="Target content copies private assignment prose"):
        worker._private_content(job, f"Finding: {secret_rule}", extra_private=(secret_rule,))

    worker._private_content(job, "Normal public review summary.", extra_private=(secret_rule, None, ""))
