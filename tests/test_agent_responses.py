"""Model formatting must never rerun the assignment or bypass publication checks."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arondir.harness import Harness, HarnessError
from arondir.workflow import Workflow, WorkflowError, structured


@pytest.mark.parametrize("wrapper", [
    "  {} \n", "\ufeff{}\n", "```\n{}\n```", "  ```JSON \r\n{}\r\n``` \n", "~~~json\n{}\n~~~",
])
def test_one_complete_object_with_optional_fence(wrapper):
    message = {"body": "Braces { } and ``` inside a string are data.", "details": [{"value": True}]}
    assert structured(wrapper.format(json.dumps(message))) == message


@pytest.mark.parametrize("answer", [
    "[]", "false", None, '{"x":1} {"x":2}', 'Example: {"verdict":"APPROVE"}',
    '```json\n{}\n```\n```json\n{}\n```', '```python\n{}\n```', '```json\n{}',
    '{"verdict":"COMMENT","verdict":"APPROVE"}', '{"a":[{"id":1,"id":2}]}', '{"x":NaN}',
    "[" * 1500 + "]" * 1500,
])
def test_never_extract_a_decision_from_ambiguous_or_malformed_output(answer):
    with pytest.raises(WorkflowError):
        structured(answer)


def test_correction_sandbox_is_read_only_without_tools(tmp_path, monkeypatch):
    cfg = {
        "endpoints": {"default": {"url": "http://127.0.0.1/v1"}},
        "models": {"default": {"endpoint": "default", "model": "fixture"}},
        "routing": {"default": "default"},
        "task_timeout": 5,
        "data_dir": str(tmp_path),
        "rules_file": "",
    }
    harness = Harness(cfg, Mock())
    monkeypatch.setattr("arondir.harness.shutil.which", lambda name: f"/usr/bin/{name}")

    def capture(stage, checkout, mounts, command, *, limit, readonly, on_line, **kwargs):
        assert readonly
        config = json.loads(Path(mounts[mounts.index("/model/config.json") - 1]).read_text())
        assert config["permission"] == {"*": "deny"}
        on_line('{"type":"text","part":{"text":"{}"}}')
        on_line('{"type":"step_finish","part":{"reason":"stop"}}')

    monkeypatch.setattr(harness, "_run", capture)
    assert harness.ask("correcting_response", tmp_path, "Repair JSON") == "{}"


@pytest.fixture
def model_job(tmp_path):
    job = SimpleNamespace(key="key", meta={}, local={}, body="Private request", is_mcp=False)
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, Mock(), Mock())
    return worker, job


@pytest.mark.parametrize("stage,wrong,field,fixed", [
    ("planning", {"public_title": []}, "public_title", {"public_title": "Fix greeting"}),
    ("implementing", {"summary": "Fixed greeting"}, "public_summary", {"public_summary": "Fixed greeting"}),
    ("maintaining", {"changed": "true"}, "changed", {"changed": True}),
    ("maintaining", {"changed": False}, "reason", {"changed": False, "reason": "Not reproducible"}),
    ("maintaining", {"changed": True, "addressed": [False]}, "addressed", {"changed": True, "addressed": []}),
    ("maintaining", {"changed": True, "replies": [{}]}, "id", {"changed": True, "replies": []}),
    ("reviewing", {"verdict": "COMMENT", "body": "OK", "terminal": 1}, "terminal",
     {"verdict": "COMMENT", "body": "OK", "terminal": True}),
    ("reviewing", {"verdict": "COMMENT", "body": "OK", "findings": [{"line": True}]}, "line",
     {"verdict": "COMMENT", "body": "OK", "findings": []}),
])
def test_correct_only_the_response_in_an_empty_workspace(model_job, tmp_path, stage, wrong, field, fixed):
    worker, job = model_job
    calls = []

    def ask(action, workspace, prompt, **kwargs):
        calls.append(action)
        if action == stage:
            assert kwargs == {"runtime": "runtime", "attachments": "attachments"}
            (workspace / "candidate").write_text("one edit")
            return json.dumps(wrong)
        assert action == "correcting_response"
        assert workspace != tmp_path and not any(workspace.iterdir())
        assert not kwargs and job.body not in prompt
        assert field in prompt and "expected shape" in prompt
        return json.dumps(fixed)

    worker._attachments_dir = Mock(return_value="attachments")
    worker.harness.ask.side_effect = ask
    assert worker._ask_structured(job, stage, tmp_path, job.body, schema="expected shape", runtime="runtime") == fixed
    assert calls == [stage, "correcting_response"]
    assert (tmp_path / "candidate").read_text() == "one edit"


def test_invalid_answers_have_a_fixed_budget_and_safe_diagnostics(model_job, tmp_path):
    worker, job = model_job
    secret = "ghp_0123456789abcdef"
    worker.harness.ask.side_effect = [
        f'{{"public_summary":"{secret}",}}', '{"public_summary":3}', '{"unknown":"private evidence"}',
    ]
    with pytest.raises(WorkflowError, match="public_summary") as error:
        worker._ask_structured(job, "implementing", tmp_path, job.body, schema="public_summary")
    calls = worker.harness.ask.call_args_list
    assert [call.args[0] for call in calls] == ["implementing", "correcting_response", "correcting_response"]
    assert "line 1" in calls[1].args[2] and "public_summary" in calls[2].args[2]
    for private in (secret, "private evidence", job.body):
        assert private not in str(worker.emit.call_args_list) + str(error.value) + str(calls[1:])


@pytest.mark.parametrize("stage", ["planning", "implementing", "maintaining", "reviewing"])
def test_a_question_stops_the_stage_even_with_a_proposed_decision(model_job, tmp_path, stage):
    worker, job = model_job
    worker.harness.ask.return_value = '```json\n{"question":"Which option?", "verdict":"APPROVE"}\n```'
    assert worker._ask_structured(job, stage, tmp_path, job.body, schema="shape") == {"question": "Which option?"}
    worker.harness.ask.assert_called_once()


def test_never_retry_transport_errors_or_a_revoked_request(model_job, tmp_path):
    worker, job = model_job
    worker.harness.ask.side_effect = HarnessError("Disconnected")
    with pytest.raises(HarnessError, match="Disconnected"):
        worker._ask_structured(job, "implementing", tmp_path, job.body, schema="shape")
    worker.harness.ask.assert_called_once()

    job.is_mcp = True
    worker.harness.ask.side_effect = ["{}"]
    with pytest.raises(WorkflowError, match="authorization"):
        worker._ask_structured(job, "implementing", tmp_path, job.body, schema="shape")
    assert worker.harness.ask.call_count == 2


def test_a_reformat_cannot_reverse_a_recognized_review_verdict(model_job, tmp_path):
    worker, job = model_job
    worker.harness.ask.side_effect = [
        '{"verdict":"REQUEST_CHANGES","body":false}', '{"verdict":"APPROVE","body":"Good"}',
    ]
    with pytest.raises(WorkflowError, match="verdict"):
        worker._ask_structured(job, "reviewing", tmp_path, job.body, schema="shape")


def test_a_reformat_cannot_authorize_actions_on_review_threads(model_job, tmp_path):
    worker, job = model_job
    worker.harness.ask.side_effect = [
        "Fixed a missing docstring.",
        '{"changed":true,"addressed":[10],"replies":[{"id":10,"body":"Resolved."}]}',
    ]
    result = worker._ask_structured(job, "maintaining", tmp_path, job.body, schema="shape")
    assert result["changed"] is True and not result.get("addressed") and not result.get("replies")


@pytest.mark.parametrize("ambiguous", [
    '{"verdict": [], "body": "OK"}',
    '{"verdict":"REQUEST_CHANGES","verdict":"APPROVE"}',
    'I am unsure. {"verdict":"APPROVE","body":"Looks good."}',
])
def test_ambiguous_verdict_goes_back_to_the_read_only_reviewer(model_job, tmp_path, ambiguous):
    worker, job = model_job
    worker.harness.ask.side_effect = [ambiguous, '{"verdict":"COMMENT","body":"More evidence is needed."}']
    result = worker._ask_structured(job, "reviewing", tmp_path, job.body, schema="shape")
    assert result["verdict"] == "COMMENT"
    first, second = worker.harness.ask.call_args_list
    assert first.args[:2] == second.args[:2] == ("reviewing", tmp_path)
    assert job.body in second.args[2] and ambiguous not in second.args[2]


def test_overlong_ambiguous_response_cannot_be_repaired_from_a_fragment(model_job, tmp_path):
    worker, job = model_job
    worker.harness.ask.return_value = "x" * 17000 + '{"question":"Which option?"}'
    with pytest.raises(WorkflowError, match="too long"):
        worker._ask_structured(job, "implementing", tmp_path, job.body, schema="shape")
    worker.harness.ask.assert_called_once()


@pytest.fixture
def implementation(tmp_path):
    from arondir.targetgit import TargetGit

    repo = "org/repo"
    target = TargetGit(tmp_path / "target", repo, "worker")
    target.init()
    target.git("commit", "--allow-empty", "-m", "Seed")
    target.fetch_branch = Mock(return_value=target.text("rev-parse", "HEAD"))
    target.remote_head = Mock(return_value=None)
    job = SimpleNamespace(key="key", meta={"target_repo": repo, "base_branch": "main"}, local={},
                          body="Add the greeting", is_mcp=False, save_local=Mock(), update=Mock())
    config = {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": [repo], "checks": {"*": ["verify"]}}
    worker = Workflow(config, Mock(), Mock(), github=Mock(), git_factory=lambda *args: target)
    worker._push = Mock()
    worker._open_pull = Mock()
    return worker, job, target


@pytest.mark.parametrize("plan_path", ["docs/plans/legacy.md", "notes/plan.rst"])
def test_resume_with_an_optional_repository_plan(implementation, plan_path):
    worker, job, target = implementation
    legacy = plan_path.startswith("docs/")
    if legacy:
        job.local.update(plan_input=worker._issue_fingerprint(job, {}), plan_path=plan_path,
                         public_title="Add greeting")

    def ask(stage, checkout, prompt):
        if stage == "planning":
            assert not legacy
            path = checkout / plan_path
            path.parent.mkdir(parents=True)
            path.write_text("Add greeting.txt")
            return json.dumps({"plan_path": plan_path, "public_title": "Add greeting"})
        if stage == "implementing":
            assert plan_path in prompt
            (checkout / plan_path).unlink(missing_ok=True)
            (checkout / "greeting.txt").write_text("Hello")
            return '{"public_summary": "Adds a greeting",}'
        assert stage == "correcting_response"
        return '{"public_summary":"Adds a greeting"}'

    worker.harness.ask.side_effect = ask
    worker.run(job)
    assert job.local["public_summary"] == "Adds a greeting"
    assert target.text("show", "HEAD:greeting.txt") == "Hello"
    assert target.text("diff", "--name-only", "HEAD^", "HEAD") == "greeting.txt"
    worker._push.assert_called_once()
    worker.harness.check.assert_called_once()


@pytest.mark.parametrize("declared", [False, True])
def test_planning_artifact_alone_cannot_be_published(implementation, declared):
    worker, job, target = implementation

    def ask(stage, checkout, prompt):
        path = checkout / "design.txt"
        if stage == "planning":
            path.write_text("Add greeting.txt")
            return json.dumps({"public_title": "Add greeting", **({"plan_path": path.name} if declared else {})})
        assert stage == "implementing"
        if declared:
            path.write_text("Edit the plan, without a greeting")
        return '{"public_summary":"Done"}'

    worker.harness.ask.side_effect = ask
    with pytest.raises(WorkflowError, match="without the scoped implementation"):
        worker.run(job)
    worker.harness.check.assert_not_called()
    worker._push.assert_not_called()
    assert target.text("rev-parse", "HEAD") == target.fetch_branch.return_value


@pytest.mark.parametrize("plan_path", ["../private", "/etc/passwd", ".git/config", "symlink", "empty", "missing"])
def test_bad_plan_reference_fails_before_implementation(implementation, plan_path):
    worker, job, _ = implementation

    def ask(stage, checkout, prompt):
        assert stage == "planning"
        (checkout / "empty").write_text("   ")
        (checkout / "symlink").symlink_to("empty")
        return json.dumps({"public_title": "Add greeting", "plan_path": plan_path})

    worker.harness.ask.side_effect = ask
    with pytest.raises(WorkflowError, match="plan_path"):
        worker.run(job)
    worker.harness.ask.assert_called_once()
    worker._push.assert_not_called()


def test_a_corrected_question_stays_pending_without_new_evidence(implementation):
    worker, job, _ = implementation
    worker.harness.ask.side_effect = ['{"public_title":"Add greeting"}', 'Which format?', '{"question":"Which format?"}']
    worker.run(job)
    worker.run(job)
    job.update.assert_called_with(status="needs_clarification", implementation_status="blocked", blocker="Which format?")
    assert [call.args[0] for call in worker.harness.ask.call_args_list] == ["planning", "implementing", "correcting_response"]
    worker._push.assert_not_called()


def test_reformatted_summary_still_obeys_privacy_rules(implementation):
    worker, job, _ = implementation
    worker.harness.ask.side_effect = [
        '{"public_title":"Add greeting"}', 'Greeting', '{"public_summary":"See /home/user/private"}',
    ]
    with pytest.raises(WorkflowError, match="private or local"):
        worker.run(job)
    worker._push.assert_not_called()
    assert worker.harness.ask.call_count == 3


@pytest.mark.parametrize("payload,expected_valid", [
    ({"changed": False, "reason": "Already satisfied"}, True),
    ({"changed": False, "blocked": False, "reason": "Already satisfied"}, True),
    ({"changed": False, "blocked": True, "reason": "Cannot apply"}, True),
    ({"changed": False, "blocked": "false", "reason": "Already satisfied"}, False),
])
def test_maintaining_response_validates_optional_blocked_flag(payload, expected_valid):
    from arondir.workflow import ResponseError, _validate_response

    if expected_valid:
        assert _validate_response("maintaining", payload) == payload
    else:
        with pytest.raises(ResponseError, match="blocked must be a JSON boolean"):
            _validate_response("maintaining", payload)
