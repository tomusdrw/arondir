import tempfile
import unittest
from pathlib import Path

from arondir.workflow import Workflow


class Job:
    key = "a" * 64
    body = "Add a greeting."
    meta = {"target_repo": "example/project", "status": "in_progress"}
    local = {}

    def save_local(self):
        pass

    def update(self, **fields):
        self.meta.update(fields)


class GitHub:
    def __init__(self):
        self.response = None

    def login(self):
        return "worker"

    def open_pull(self, repo, branch, base):
        return self.response

    def create_pull(self, repo, payload):
        self.response = {"html_url": "https://github.com/example/project/pull/1", "user": {"login": "worker"}}
        raise ConnectionError("response lost")


class WorkflowTests(unittest.TestCase):
    def test_pull_creation_recovers_from_lost_response(self):
        with tempfile.TemporaryDirectory() as root:
            github = GitHub()
            workflow = Workflow(
                {"data_dir": root, "owner": "worker", "allowed_repos": ["example/project"], "reviews": {"max_passes": 1}},
                None, lambda *args, **kwargs: None, github=github,
            )
            job = Job()
            job.local = {}
            job.meta = dict(Job.meta)
            with self.assertRaises(ConnectionError):
                workflow._open_pull(job, "example/project", "work", "main", "Greeting")
            self.assertEqual(job.local["pending"]["kind"], "pull")
            workflow._open_pull(job, "example/project", "work", "main", "Greeting")
            self.assertEqual(job.meta["implementation_pr"], github.response["html_url"])
            self.assertEqual(job.meta["implementation_status"], "pr_open")
            self.assertNotIn("pending", job.local)

    def test_validation_rejects_private_public_text(self):
        with tempfile.TemporaryDirectory() as root:
            workflow = Workflow(
                {"data_dir": root, "owner": "worker", "allowed_repos": ["example/project"], "reviews": {"max_passes": 1}},
                None, lambda *args, **kwargs: None, github=GitHub(),
            )
            job = Job()
            with self.assertRaisesRegex(ValueError, "private"):
                workflow._public(job, str(Path(root) / "private-plan.md"))

    def test_dispatch_activates_task_model_context_per_work_type(self):
        from arondir.harness import Harness

        with tempfile.TemporaryDirectory() as root:
            cfg = {
                "data_dir": root,
                "owner": "worker",
                "allowed_repos": ["example/project"],
                "task_timeout": 900,
                "endpoints": {
                    "local": {"url": "http://127.0.0.1:8080/v1"},
                    "openrouter": {"url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY"},
                },
                "models": {
                    "local-coder": {"endpoint": "local", "model": "qwen3-coder", "reasoning_effort": "high"},
                    "or-fast": {"endpoint": "openrouter", "model": "anthropic/claude-haiku-4.5", "reasoning_effort": "low"},
                    "local-ar": {"endpoint": "local", "model": "qwen3-research", "reasoning_effort": "medium"},
                },
                "routing": {
                    "default": "local-coder",
                    "pr_review": "or-fast",
                    "autoresearch": "local-ar",
                },
            }
            harness = Harness(cfg, lambda *args, **kwargs: None)
            workflow = Workflow(cfg, harness, lambda *args, **kwargs: None, github=GitHub())
            observed = {}
            for work_type in ("implementation", "pr_review", "pr_maintenance", "autoresearch"):
                workflow.register_handler(
                    work_type,
                    run_fn=lambda j, wt=work_type: observed.__setitem__(wt, (harness.model_label, harness.model)),
                )
                job = Job()
                job.local = {}
                job.meta = {"work_type": work_type, "target_repo": "example/project", "status": "in_progress"}
                workflow.run(job)

            self.assertEqual(observed["implementation"], ("local-coder", "qwen3-coder"))
            self.assertEqual(observed["pr_review"], ("or-fast", "anthropic/claude-haiku-4.5"))
            self.assertEqual(observed["pr_maintenance"], ("local-coder", "qwen3-coder"))
            self.assertEqual(observed["autoresearch"], ("local-ar", "qwen3-research"))
            # Context is restored to default outside dispatch.
            self.assertEqual(harness.model_label, "local-coder")


class IntegrationGitHub(GitHub):
    def __init__(self, remote):
        super().__init__()
        self.remote = remote
        self.creations = 0

    def repository(self, repo):
        return {"default_branch": "main", "private": False}

    def create_pull(self, repo, payload):
        self.creations += 1
        branch, base = payload["head"], payload["base"]
        self.response = {
            "html_url": f"https://github.com/{repo}/pull/1",
            "state": "open", "user": {"login": "worker"}, "mergeable": True,
            "head": {"ref": branch, "sha": _git(self.remote, "rev-parse", f"refs/heads/{branch}"),
                     "repo": {"full_name": repo}},
            "base": {"ref": base, "sha": _git(self.remote, "rev-parse", f"refs/heads/{base}")},
        }
        self.check_payload = payload
        raise ConnectionError("response lost")

    def pull(self, repo, number):
        return self.response

    def comments(self, repo, number):
        return []

    def review_comments(self, repo, number):
        return []

    def reviews(self, repo, number):
        return []

    def checks(self, repo, head):
        return [{"name": "test", "status": "completed", "conclusion": "success"}]

    def review_threads(self, repo, number):
        return []

    def required_checks(self, repo, number):
        return ["test"]

    def decision(self, repo, number):
        return {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}


class IntegrationHarness:
    def __init__(self):
        self.observed = []

    def ask(self, stage, checkout, prompt):
        assert not (checkout / ".git").exists()
        if stage == "planning":
            path = checkout / "docs" / "plans" / "greeting.md"
            path.parent.mkdir(parents=True)
            path.write_text("Add a greeting.")
            return '{"plan_path":"docs/plans/greeting.md","public_title":"Add greeting"}'
        if stage == "implementing":
            (checkout / "greeting.txt").write_text("Hello!\n")
            return '{"public_summary":"Add a greeting file."}'
        raise AssertionError(stage)

    def check(self, checkout, command):
        self.observed.append(command)
        return _shell(checkout, command)


def _git(directory, *args):
    import subprocess
    return subprocess.run(["git", *args], cwd=directory, capture_output=True,
                          check=True, text=True).stdout.strip()


def _shell(directory, command):
    import subprocess
    return subprocess.run(["bash", "-c", command], cwd=directory, capture_output=True,
                          check=True, text=True).stdout


class RealGitWorkflowTests(unittest.TestCase):
    def test_implement_lost_response_resume_and_monitor(self):
        import os
        import shutil
        from unittest.mock import patch

        from arondir.targetgit import TargetGit

        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            remote = workspace / "remote.git"
            _git(workspace, "init", "--bare", "--initial-branch=main", str(remote))
            seed = workspace / "seed"
            _git(workspace, "init", "--initial-branch=main", str(seed))
            (seed / "README.md").write_text("Project fixture.\n")
            _git(seed, "add", "--all")
            _git(seed, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Initial")
            _git(seed, "push", str(remote), "main")
            wrapper = workspace / "git"
            real = shutil.which("git")
            wrapper.write_text(f'#!/bin/sh\nexec "{real}" -c protocol.file.allow=always "$@"\n')
            wrapper.chmod(0o755)

            def target(path, repo, owner, timeout):
                instance = TargetGit(path, repo, owner, timeout)
                instance.remote = str(remote)
                return instance

            github = IntegrationGitHub(remote)
            harness = IntegrationHarness()
            config = {
                "data_dir": str(workspace / "private"), "owner": "worker",
                "allowed_repos": ["example/project"],
                "checks": {"*": ["test \"$(cat greeting.txt)\" = 'Hello!'"]},
            }
            events = []
            def event(name, **fields):
                events.append((name, fields))
            workflow = Workflow(config, harness, event, github=github, git_factory=target)
            job = Job()
            job.meta = dict(Job.meta)
            job.local = {}
            with patch.dict(os.environ, {"PATH": f"{workspace}:{os.environ['PATH']}"}):
                with self.assertRaises(ConnectionError):
                    workflow.run(job)
                self.assertEqual(job.local["pending"]["kind"], "pull")
                workflow = Workflow(config, harness, event, github=github, git_factory=target)
                workflow.run(job)
                self.assertEqual(github.creations, 1)
                workflow.monitor(job)
                workflow.monitor(job)
            self.assertEqual(len(harness.observed), 1)
            self.assertEqual(_git(remote, "show", f"{job.local['head']}:greeting.txt"), "Hello!")
            self.assertTrue(any(value.get("stage") == "merge_ready" for _, value in events))


class ReviewRecoveryTests(unittest.TestCase):
    def test_pending_review_is_discarded_when_head_changes(self):
        class HeadChanged(GitHub):
            def pull(self, repo, number):
                return {"head": {"sha": "2" * 40}, "state": "open"}

            def review(self, *args):
                raise AssertionError("The old head must never be submitted")

        with tempfile.TemporaryDirectory() as root:
            workflow = Workflow(
                {"data_dir": root, "owner": "worker", "allowed_repos": ["example/project"], "reviews": {"max_passes": 1}},
                None, lambda *args, **kwargs: None, github=HeadChanged(),
            )
            job = Job()
            job.local = {"pending": {"kind": "review", "sha": "1" * 40, "marker": "review-marker"}}
            workflow._submit_review(job, "example/project", 1, [])
            self.assertNotIn("pending", job.local)


class ReviewLifecycleTests(unittest.TestCase):
    def test_changes_requested_resumes_on_new_head_and_recovers_approval(self):
        class ReviewGitHub(IntegrationGitHub):
            def __init__(self):
                super().__init__(None)
                self.sha = "1" * 40
                self.submissions = []
                self.response = None

            def pull(self, repo, number):
                return {"head": {"sha": self.sha}, "base": {"sha": "3" * 40, "ref": "main"},
                        "state": "open", "user": {"login": "contributor"},
                        "requested_reviewers": [{"login": "worker"}]}

            def reviews(self, repo, number):
                return self.submissions

            def review_comments(self, repo, number):
                return [{"id": 11, "user": {"login": "worker"}, "body": "Add a salutation.",
                         "pull_request_review_id": 1}] if self.submissions else []

            def review_threads(self, repo, number):
                return [{"id": "thread-1", "isResolved": False,
                         "comments": {"nodes": [{"databaseId": 11}]}}] if self.submissions else []

            def review(self, repo, number, payload):
                index = len(self.submissions) + 1
                self.submissions.append({
                    "id": index, "user": {"login": "worker"}, "body": payload["body"],
                    "commit_id": payload["commit_id"],
                    "html_url": f"https://github.com/{repo}/pull/{number}#pullrequestreview-{index}",
                    "submitted_at": "2026-11-26T10:00:00Z",
                    "state": {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED"}[payload["event"]],
                })
                if index == 2:
                    raise ConnectionError("approval response lost")
                return self.submissions[-1]

        class ReviewGit:
            def fetch_pull(self, number, sha):
                pass

            def fetch_branch(self, branch):
                return "3" * 40

            def prepare(self, sha, *, fresh):
                return Path("review-fixture")

            def text(self, *args):
                if "--name-only" in args:
                    return "hello.txt"
                return "diff --git a/hello.txt b/hello.txt\n@@ -1 +1 @@\n-bye\n+hello"

        class ReviewHarness:
            def __init__(self):
                self.calls = 0
                self.corrections = 0

            def ask(self, stage, checkout, prompt):
                if stage == "discovering_checks":
                    return '{"checks":[]}'
                draft = (
                    '{"verdict":"REQUEST_CHANGES","body":"The greeting is incomplete.",'
                    '"findings":[{"path":"hello.txt","line":1,"body":"Add a salutation."}]}'
                )
                if stage == "correcting_response":
                    self.corrections += 1
                    assert "positive integer line" in prompt and "Complete pull request diff" not in prompt
                    return draft
                assert stage == "reviewing"
                self.calls += 1
                if self.calls == 1:
                    return draft.replace('"line":1', '"line":"1"')
                return '{"verdict":"APPROVE","body":"The greeting is complete."}'

        with tempfile.TemporaryDirectory() as root:
            github = ReviewGitHub()
            harness = ReviewHarness()
            workflow = Workflow(
                {"data_dir": root, "owner": "worker", "allowed_repos": ["example/project"], "reviews": {"max_passes": 1}},
                harness, lambda *args, **kwargs: None, github=github, git_factory=lambda *args: ReviewGit(),
            )
            job = Job()
            job.local = {}
            job.meta = {**Job.meta, "work_type": "pr_review",
                        "source_pr_url": "https://github.com/example/project/pull/7"}
            workflow.run(job)
            self.assertEqual(job.meta["implementation_status"], "review_followup")
            workflow.monitor(job)
            self.assertEqual(harness.calls, 1)
            github.sha = "2" * 40
            with self.assertRaises(ConnectionError):
                workflow.monitor(job)
            workflow.monitor(job)
            self.assertEqual(harness.calls, 2)
            self.assertEqual(harness.corrections, 1)
            self.assertEqual([item["commit_id"] for item in github.submissions], ["1" * 40, "2" * 40])
            self.assertEqual(job.meta["status"], "completed")
            self.assertEqual(len(job.meta["review_history"]), 2)


class MigrationTests(unittest.TestCase):
    def test_recovers_owned_issue_pr_before_calling_harness_or_retrying_pending_push(self):
        class LegacyForge(GitHub):
            def repository(self, repo):
                return {"default_branch": "main", "private": False}

            def issue(self, repo, number):
                return {"state": "open", "assignees": [{"login": "worker"}]}

            def comments(self, repo, number):
                return []

            def closing_pulls(self, repo, number):
                return [
                    {"url": "https://github.com/example/project/pull/1", "author": {"login": "person"},
                     "baseRefName": "main", "state": "OPEN"},
                    {"url": "https://github.com/example/project/pull/7", "author": {"login": "worker"},
                     "baseRefName": "main", "state": "OPEN"},
                ]

            def pull(self, repo, number):
                assert number == 7
                return {
                    "html_url": "https://github.com/example/project/pull/7", "state": "open",
                    "user": {"login": "worker"},
                    "head": {"ref": "legacy-greeting", "sha": "7" * 40, "repo": {"full_name": repo}},
                    "base": {"ref": "main", "repo": {"full_name": repo}},
                }

        class LegacyGit:
            def init(self):
                pass

            def remote_head(self, branch):
                assert branch == "legacy-greeting"
                return "7" * 40

        with tempfile.TemporaryDirectory() as root:
            workflow = Workflow(
                {"data_dir": root, "owner": "worker", "allowed_repos": ["example/project"], "reviews": {"max_passes": 1}},
                None, lambda *args, **kwargs: None, github=LegacyForge(), git_factory=lambda *args: LegacyGit(),
            )
            job = Job()
            job.meta = {**Job.meta, "source_issue_url": "https://github.com/example/project/issues/16"}
            job.local = {"pending": {"kind": "push", "branch": "arondir/obsolete",
                                     "head": "1" * 40, "previous": None}}
            workflow.run(job)
            self.assertEqual(job.meta["implementation_pr"], "https://github.com/example/project/pull/7")
            self.assertEqual(job.local["branch"], "legacy-greeting")
            self.assertNotIn("pending", job.local)


class PublicationPrivacyTests(unittest.TestCase):
    def test_pull_summary_omits_private_cross_repo_reference_and_check_command(self):
        class Forge(GitHub):
            def repository(self, repo):
                return {"visibility": "private"}

            def issue(self, repo, number):
                return {"state": "open", "assignees": [{"login": "worker"}]}

            def closing_pulls(self, repo, number):
                return []

            def create_pull(self, repo, payload):
                self.payload = payload
                return {"html_url": "https://github.com/example/project/pull/1", "user": {"login": "worker"}}

        with tempfile.TemporaryDirectory() as root:
            github = Forge()
            workflow = Workflow(
                {"data_dir": root, "owner": "worker", "allowed_repos": ["example/project"], "reviews": {"max_passes": 1}},
                None, lambda *args, **kwargs: None, github=github,
            )
            job = Job()
            job.meta = {**Job.meta, "source_issue_url": "https://github.com/example/private-source/issues/9"}
            job.local = {"verification": [{"command": "run --config ~/.private-check-fixture"}]}
            workflow._open_pull(job, "example/project", "work", "main", "Greeting")
            self.assertIn("1 local check passed.", github.payload["body"])
            self.assertNotIn("private-source", github.payload["body"])
            self.assertNotIn("private-check-fixture", github.payload["body"])


class ClarificationRecoveryTests(unittest.TestCase):
    def test_recovers_existing_question_after_lost_response(self):
        class Forge(GitHub):
            def __init__(self):
                super().__init__()
                self.thread = []

            def issue(self, repo, number):
                return {"state": "open", "assignees": [{"login": "worker"}]}

            def comments(self, repo, number):
                return self.thread

            def comment(self, repo, number, body):
                self.thread.append({"id": 1, "user": {"login": "worker"}, "body": body})
                raise ConnectionError("response lost")

        with tempfile.TemporaryDirectory() as root:
            github = Forge()
            workflow = Workflow(
                {"data_dir": root, "owner": "worker", "allowed_repos": ["example/project"], "reviews": {"max_passes": 1}},
                None, lambda *args, **kwargs: None, github=github,
            )
            url = "https://github.com/example/project/issues/42"
            job = Job()
            job.meta = {**Job.meta, "source_issue_url": url}
            job.local = {}
            question = "Which greeting should appear?"
            with self.assertRaises(ConnectionError):
                workflow._question(job, question, "evidence", url)
            self.assertEqual(job.local["pending"]["question"], question)
            self.assertEqual(job.local["pending"]["evidence"], "evidence")
            workflow._resume_question(job)
            self.assertEqual(len(github.thread), 1)
            self.assertEqual(job.local["waiting"], "evidence")
            self.assertEqual(job.meta["status"], "needs_clarification")
            self.assertNotIn("pending", job.local)


if __name__ == "__main__":
    unittest.main()


def test_saved_question_is_cleaned_and_consent_rechecked_before_posting(tmp_path):
    from unittest.mock import Mock

    url = "https://github.com/example/project/pull/2"
    question = "Which greeting should appear?"
    original = "One public question is needed. " + question
    job = Job()
    job.meta = {"source_pr_url": url, "work_type": "pr_review"}
    job.local = {"pending": {"kind": "question", "url": url, "marker": "m", "question": original,
                             "body": original + "\n\nm", "evidence": "original context"}}
    github, harness = Mock(), Mock()
    github.comments.return_value = []
    current = {"state": "open", "user": {"login": "dev"}, "requested_reviewers": [{"login": "worker"}]}
    github.pull.side_effect = [current, {**current, "requested_reviewers": []}]
    harness.reason.return_value = {"texts": [question]}
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": ["example/*"]},
                      harness, lambda *a, **k: None, github=github)
    worker._resume_question(job)
    harness.reason.assert_called_once()
    github.comment.assert_not_called()
    assert "pending" not in job.local


def test_retargeted_pr_invalidates_saved_verdict(tmp_path):
    from unittest.mock import Mock

    github = Mock()
    job = Job()
    job.meta = {"source_pr_url": "https://github.com/example/project/pull/2", "work_type": "pr_review"}
    head = "f" * 40
    base = {"ref": "main", "sha": "a" * 40}
    current = {"head": {"sha": head}, "base": base, "state": "open",
               "requested_reviewers": [{"login": "worker"}]}
    github.pull.side_effect = [current, {**current, "base": {**base, "ref": "release"}}]
    github.login.return_value = "worker"
    job.local = {"pending": {"kind": "review", "marker": "m", "sha": head, "base": base,
                             "outcome": "changes_requested",
                             "payload": {"body": "The greeting is empty. No public question is needed.\n\nm"}}}
    harness = Mock()
    harness.reason.return_value = {"texts": ["The greeting is empty."]}
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": ["example/*"]},
                      harness, lambda *a, **k: None, github=github)
    worker._submit_review(job, "example/project", 2, [])
    harness.reason.assert_called_once()
    github.review.assert_not_called()
    assert "pending" not in job.local


def test_changed_base_commit_reopens_review_evidence(tmp_path):
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": ["example/*"]},
                      None, lambda *a, **k: None)
    evidence = dict.fromkeys(("prior_reviews", "inline", "thread_state", "checks", "required_checks", "thread"), [])
    def digest(base):
        return worker._review_fingerprint(Job(), "f" * 40, {"base": {"ref": "main", "sha": base}}, evidence)
    assert digest("a" * 40) != digest("b" * 40)


def test_check_evidence_is_available_to_repair_but_omitted_from_trace(tmp_path):
    from unittest.mock import Mock

    import pytest

    from arondir.harness import HarnessError
    from arondir.workflow import VerificationFailure

    harness, emit = Mock(), Mock()
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker",
                       "checks": {"*": ["private-command"]}}, harness, emit)
    job = Job()
    job.local = {}
    evidence = "internal-only evidence from a check"
    harness.check.return_value = evidence
    worker._check(job, "example/project", tmp_path)
    harness.check.side_effect = HarnessError(f"Sandbox verification exited with status 7\n{evidence}")
    with pytest.raises(VerificationFailure) as failed:
        worker._check(job, "example/project", tmp_path)
    assert evidence in failed.value.evidence and evidence not in str(failed.value)
    assert emit.call_args.kwargs["exit_status"] == 7
    assert all(value not in str(emit.call_args_list) for value in (evidence, "private-command"))


def test_identity_cache_is_per_scan_instance_and_never_authorizes_publication(tmp_path):
    from unittest.mock import Mock

    import pytest

    from arondir.workflow import WorkflowError

    github = Mock()
    github.login.return_value = "worker"
    github.open_pull.return_value = None
    config = {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": ["example/project"]}
    worker = Workflow(config, None, Mock(), github=github)
    job = Job()
    job.local = {}
    assert worker.eligible(job)
    assert worker.eligible(job)
    github.login.assert_called_once()

    github.login.return_value = "different-account"
    with pytest.raises(WorkflowError, match="does not match"):
        worker._open_pull(job, "example/project", "work", "main", "Add greeting")
    github.create_pull.assert_not_called()
    next_run = Workflow(config, None, Mock(), github=github)
    with pytest.raises(WorkflowError, match="does not match"):
        next_run.eligible(job)
    github.login.return_value = "worker"
    assert next_run.eligible(job)
    assert github.login.call_count == 4


def test_environment_request_resumes_with_operator_supplied_offline_tools(tmp_path, monkeypatch):
    from unittest.mock import Mock
    import pytest
    from arondir.discovery import PreparationBlocked

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "package.json").write_text('{"packageManager":"pnpm@10.9.0","scripts":{"lint":"checker"}}')
    (checkout / ".node-version").write_text("24")
    (checkout / "pnpm-lock.yaml").write_text('lockfileVersion: "9.0"\n')
    root = tmp_path / "state"
    provisioner = Mock(side_effect=PreparationBlocked("Registry unavailable"))
    monkeypatch.setattr("arondir.workflow.prepare_runtime", provisioner)
    worker = Workflow({"data_dir": str(root), "owner": "worker"}, Mock(), Mock())
    job = Job()
    job.local = {}
    with pytest.raises(PreparationBlocked) as exc:
        worker._check(job, "example/project", checkout)
    relative = str(exc.value).split("under data_dir/")[1].split(". Arondir")[0]
    runtime = root / relative
    runtime.mkdir(parents=True)
    worker._check(job, "example/project", checkout)
    checked_tree, found, commands, _ = worker.harness.project_checks.call_args.args
    assert (checked_tree, found, commands) == (checkout, runtime, ["pnpm lint"])
    provisioner.assert_called_once()
    (checkout / ".node-version").write_text("22")
    with pytest.raises(PreparationBlocked):
        worker._check(job, "example/project", checkout)


def test_repair_keeps_required_commands_and_protects_the_verified_files(tmp_path):
    from contextlib import nullcontext
    from unittest.mock import Mock

    import pytest
    from arondir.harness import HarnessError
    from arondir.workflow import WorkflowError

    harness = Mock()
    worker = Workflow({"data_dir": str(tmp_path), "owner": "worker"}, harness, Mock())
    job = Job()
    job.local = {}
    source = tmp_path / "source.py"
    source.write_text("before")
    target = Mock(work=tmp_path)
    target.stage.side_effect = source.read_bytes
    target.changed_files.return_value = ["source.py"]
    worker._environment = Mock(side_effect=[
        nullcontext((None, ["required-check"])), nullcontext((None, ["added-check"])),
    ])
    executed = []

    def check(checkout, command):
        executed.append(command)
        if source.read_text() == "before":
            raise HarnessError("Sandbox verification exited with status 1\nprivate diagnostic")
        if command == "added-check":
            source.write_text("written by verification")
        return "ok"

    def ask(stage, checkout, prompt):
        assert stage == "repairing" and "private diagnostic" in prompt
        source.write_text("repaired")
        return "Changed a file."

    harness.ask.side_effect = ask
    harness.check.side_effect = check
    with pytest.raises(WorkflowError, match="Verification modified"):
        worker._verify_changes(job, target, "example/project", context="Fix it")
    assert executed == ["required-check", "required-check", "added-check"]
    assert "private diagnostic" not in str(worker.emit.call_args_list)


def test_one_evidence_based_recheck_without_edits_and_no_credential_disclosure(tmp_path):
    from unittest.mock import Mock

    import pytest
    from arondir.harness import HarnessError
    from arondir.workflow import VerificationFailure

    job = Job()
    job.local = {}
    target = Mock(work=tmp_path)
    target.stage.return_value = b"candidate"
    for rounds, calls in ((4, 2), (0, 0)):
        harness = Mock()
        harness.check.side_effect = HarnessError("Sandbox verification exited with status 1\nprivate output")
        harness.ask.return_value = "RETRY"
        worker = Workflow({"data_dir": str(tmp_path), "owner": "worker", "max_repair_rounds": rounds,
                           "checks": {"*": ["check --token dangerous-value"]}}, harness, Mock())
        with pytest.raises(VerificationFailure):
            worker._verify_changes(job, target, "example/project", context="Keep checks enabled")
        assert harness.ask.call_count == calls and harness.check.call_count == (2 if rounds else 1)
        assert "dangerous-value" not in str(harness.ask.call_args_list)
        assert "private output" not in str(harness.ask.call_args_list)
