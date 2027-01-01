"""Exercise the installed CLI's run/restart handoff with real Git repositories."""

import json
import subprocess

import pytest

from arondir import cli
from arondir.discovery import PreparationBlocked
from arondir.coordination import Store
from arondir.harness import HarnessError
from arondir.targetgit import TargetGit
from arondir.workflow import Workflow


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


@pytest.mark.parametrize("prepared,repair", [(False, False), (True, False), (False, True), (True, True)])
def test_manual_implementation_recovers_after_pr_creation(tmp_path, monkeypatch, prepared, repair):
    source = tmp_path / "project"
    source.mkdir()
    git(source, "init", "-b", "main")
    if prepared:
        (source / "package.json").write_text('{"packageManager":"pnpm@10.9.0","scripts":{"lint":"checker"}}')
        (source / ".node-version").write_text("24")
        (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
        git(source, "add", ".")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "Initial commit")
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(source), str(remote))
    target_repo = "example/project"
    data = tmp_path / "state"
    config = tmp_path / "worker.toml"
    config.write_text(f'''owner = "example-bot"
allowed_repos = ["{target_repo}"]
data_dir = "{data}"
endpoints = {{ default = {{ url = "http://127.0.0.1:8000/v1" }} }}
models = {{ default = {{ endpoint = "default", model = "fixture" }} }}
routing = {{ default = "default" }}
[checks]
"*" = ["test -f greeting.txt"]
''')
    spec = tmp_path / "assignment.md"
    spec.write_text("---\ntarget_repo: example/project\n---\nAdd a greeting file.\n")
    class LocalTarget(TargetGit):
        def git(self, *args, **kwargs):
            args = [str(remote) if arg == self.remote else arg for arg in args]
            return super().git("-c", "protocol.file.allow=always", *args, **kwargs)

    stages = []
    runtime = tmp_path / "prepared-runtime"
    setup_attempts = []
    private_plan = "Check greeting.txt for a newline after the greeting."
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: runtime)
    class Model:
        def reason(self, stage, prompt, data):
            assert stage == "review_wording" and data["drafts"][0]["kind"] == "description"
            assert private_plan not in json.dumps(data)
            return {"texts": ["The greeting file now contains a single line of plain text."]}

        def project_checks(self, checkout, selected, commands, on_check):
            assert prepared and selected == runtime
            if commands:
                setup_attempts.append(checkout)
                if len(setup_attempts) == 1:
                    raise PreparationBlocked("Add the missing package to the offline store.")
                for number, command in enumerate(commands, 1):
                    on_check(number, command, lambda: self.check(checkout, command))

        def ask(self, stage, checkout, prompt, *, runtime=None):
            assert (runtime is not None) == prepared
            stages.append(stage)
            if stage == "planning":
                assert "docs/plans" not in prompt
                plan = {"public_title": "Add greeting"}
                if prepared:
                    plan["plan"] = private_plan
                return f"```json\n{json.dumps(plan)}\n```"
            if stage == "repairing" and repair:
                greeting = checkout / "greeting.txt"
                expected = "Good morning" if "maintaining" in stages else "Hello"
                assert "test -f greeting.txt" in prompt
                if greeting.read_text() == "Hi":
                    assert "Wrong greeting" in prompt
                    greeting.write_text(expected)
                    return "Updated the text."
                assert "Updated the text." in prompt and "Missing punctuation" in prompt
                assert greeting.read_text() == expected
                greeting.write_text(expected + "!\n")
                return "Added punctuation."
            if stage in ("implementing", "repairing"):
                if stage == "implementing":
                    assert (private_plan in prompt) == prepared
                if repair:
                    (checkout / "greeting.txt").write_text("Hi")
                    return json.dumps({"public_summary": "Includes a plain text greeting. Tests were not run."})
                if prepared:
                    lock = checkout / "pnpm-lock.yaml"
                    if stage == "implementing":
                        lock.unlink()
                    else:
                        assert "pnpm-lock.yaml" in prompt
                        lock.write_text("lockfileVersion: '9.0'\n")
                (checkout / "greeting.txt").write_text("Hello!\n")
                return json.dumps({"public_summary": "Includes a plain text greeting."})
            if stage == "maintaining":
                assert "expected a friendly greeting" in prompt
                (checkout / "greeting.txt").write_text("Hi" if repair else "Good morning!\n")
                return json.dumps({"changed": True, "addressed": []})
            raise AssertionError(stage)

        def check(self, checkout, command):
            assert command == "test -f greeting.txt"
            if repair:
                greeting = (checkout / "greeting.txt").read_text()
                if greeting == "Hi":
                    raise HarnessError("Sandbox verification exited with status 1\nWrong greeting")
                if not greeting.endswith("!\n"):
                    raise HarnessError("Sandbox verification exited with status 1\nMissing punctuation")
            subprocess.run(["test", "-f", "greeting.txt"], cwd=checkout, check=True)
            return ""

    class Forge:
        published = []
        failing_head = None
        merged = False
        def pull(self, repo, number):
            pull = self.published[0]
            pull["user"] = {"login": "example-bot"}
            pull["head"]["sha"] = git(remote, "rev-parse", pull["head"]["ref"])
            pull["base"]["sha"] = git(remote, "rev-parse", "main")
            if self.merged:
                pull["merged_at"] = "2026-01-01T00:00:00Z"
            return pull
        def checks(self, repo, sha):
            return [{"name": "ci", "conclusion": "failure" if sha == self.failing_head else "success"}]
        def failed_logs(self, repo, failed):
            return "expected a friendly greeting"
        def decision(self, repo, number):
            return {"mergeStateStatus": "CLEAN"}
        def required_checks(self, repo, number):
            return ["ci"]
        def reviews(self, repo, number):
            return []
        def comments(self, repo, number):
            return []
        def review_threads(self, repo, number):
            return []
        def review_comments(self, repo, number):
            return []
        def retry_failed(self, repo, failed):
            return []
        def login(self):
            return "example-bot"
        def repository(self, repo):
            return {"default_branch": "main"}
        def open_pull(self, repo, branch, base):
            return self.published[0] if self.published else None
        def create_pull(self, repo, payload):
            assert private_plan not in json.dumps(payload)
            if repair:
                assert payload["body"].startswith("The greeting file now contains a single line of plain text.")
                assert "Tests were not run" not in payload["body"]
            self.published.append({"html_url": "https://github.com/example/project/pull/3",
                                   "user": {"login": "example-bot"},
                                   "number": 3, "head": {"ref": payload["head"], "repo": {"full_name": repo},
                                                         "sha": git(remote, "rev-parse", payload["head"])},
                                   "base": {"ref": payload["base"]}, "state": "open"})
            raise ConnectionError("connection lost after request reached GitHub")

    forge = Forge()
    def components(c, emit):
        return Store(c, emit), Workflow(c, Model(), emit, github=forge, git_factory=LocalTarget)
    monkeypatch.setattr(cli, "components", components)

    args = ["--config", str(config), "run", str(spec)]
    if prepared:
        assert cli.main(args) == 1
        assert not forge.published
        record, = (data / "assignments").glob("*.json")
        blocker = json.loads(record.read_text())["manual"]["meta"]["blocker"]
        assert "missing package" in blocker
        assert "data_dir/provided-runtimes/example/project/" in blocker
    assert cli.main(args) == 1
    assert len(forge.published) == 1
    branch = forge.published[0]["head"]["ref"]
    assert git(remote, "show", branch + ":greeting.txt") == "Hello!"
    assert git(remote, "diff", "--name-only", "main", branch) == "greeting.txt"
    assert cli.main(args) == 0
    assert len(forge.published) == 1
    assert stages.count("planning") == 1
    assert stages.count("implementing") == 1
    assert stages.count("repairing") == (2 if repair else int(prepared))
    (record,) = (data / "assignments").glob("*.json")
    assert json.loads(record.read_text())["manual"]["meta"]["implementation_pr"] == forge.published[0]["html_url"]
    # Repair one observed failing check on the original branch, then inspect it twice.
    forge.failing_head = git(remote, "rev-parse", branch)
    monitor = ["--config", str(config), "monitor"]
    assert cli.main(monitor) == 0
    assert git(remote, "show", branch + ":greeting.txt") == "Good morning!"
    assert cli.main(monitor) == 0
    assert stages.count("maintaining") == 1
    assert stages.count("repairing") == (4 if repair else int(prepared))
    forge.merged = True
    assert cli.main(monitor) == 0
    assert json.loads(record.read_text())["manual"]["meta"]["implementation_status"] == "merged"


def test_thread_reply_recovery_resolves_only_after_published_fix(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock

    head = "f" * 40
    final = "Empty names now fall back to the repository name."
    class Forge:
        posted = False
        resolved = False
        replies = 0
        def login(self):
            return "worker"
        def pull(self, repo, number):
            return {"head": {"sha": head}}
        def review_comments(self, repo, number):
            return [{"user": {"login": "worker"}, "body": "<!-- fix -->"}] if self.posted else []
        def reply(self, *args):
            assert args[-1] == final + "\n\n<!-- fix -->"
            self.replies += 1
            self.posted = True
            raise ConnectionError("response lost")
        def review_threads(self, repo, number):
            return [{"id": "T", "isResolved": self.resolved}]
        def resolve_thread(self, thread_id, *, repo=None):
            assert thread_id == "T" and repo == "example/project" and self.posted
            self.resolved = True
    forge = Forge()
    harness = Mock()
    harness.reason.return_value = {"texts": [final]}
    worker = Workflow({"owner": "worker", "data_dir": str(tmp_path), "allowed_repos": ["example/*"]},
                      harness, lambda *a, **kw: None, github=forge)
    actions = {"head": head, "addressed": [17], "replies": [
        {"id": 17, "thread_id": "T", "body": final + " Tests were not run locally.", "marker": "<!-- fix -->"},
    ]}
    job = SimpleNamespace(key="job", body="", meta={}, local={"maintenance_actions": actions}, save_local=lambda: None)
    worker._resume_maintenance_actions(job, "example/project", 1, "e" * 40)
    assert not forge.posted
    import pytest
    with pytest.raises(ConnectionError):
        worker._resume_maintenance_actions(job, "example/project", 1, head)
    worker._resume_maintenance_actions(job, "example/project", 1, head)
    harness.reason.assert_called_once()
    assert forge.replies == 1 and forge.resolved
    assert job.local["addressed"] == [17]


def test_nori_deploy_and_entrypoint_wire_web_mcp_and_serve():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    deploy = (root / "deploy/nori-deploy.sh").read_text(encoding="utf-8")
    entrypoint = (root / "deploy/container-entrypoint").read_text(encoding="utf-8")

    # Entrypoint delegates serve to `arondir` after preflight instead of a fixed sleep loop.
    assert "exec arondir" in entrypoint
    assert "arondir run ||" not in entrypoint

    # Dashboard section of nori-deploy.sh starts after `dashboard_name=` and before worker swap.
    dash_section = deploy.split('if [[ -n "${NORI_PUBLISH_NETWORK:-}" ]]; then', 1)[1].split(
        'if [[ -n "$previous" ]]; then', 1
    )[0]

    # Pre-create the 4 volume subdirectories with mode 0700.
    for subdir in ("logs", "inbox", "public-state", "mcp-auth"):
        assert subdir in dash_section

    # Mount only the 4 volume subpaths with exact ro/rw permissions.
    assert "target=/var/lib/arondir-web/logs,volume-subpath=logs,readonly" in dash_section
    assert "target=/var/lib/arondir-web/public-state,volume-subpath=public-state,readonly" in dash_section
    assert "target=/var/lib/arondir-web/inbox,volume-subpath=inbox\"" in dash_section
    assert "target=/var/lib/arondir-web/mcp-auth,volume-subpath=mcp-auth\"" in dash_section

    # Never pass worker --env-file to the credential-free dashboard container.
    assert "--env-file" not in dash_section
    assert "ARONDIR_MCP_ENABLED" in dash_section
    assert "ARONDIR_MCP_PUBLIC_URL" in dash_section
    assert "ARONDIR_ADMIN_PASSWORD" in dash_section

    # Launch unified arondir.web server and probe /healthz.
    assert "-m arondir.web" in dash_section
    assert "--logs /var/lib/arondir-web/logs" in dash_section
    assert "--public-state /var/lib/arondir-web/public-state" in dash_section
    assert "--inbox /var/lib/arondir-web/inbox" in dash_section
    assert "--mcp-auth /var/lib/arondir-web/mcp-auth" in dash_section
    assert "/healthz" in dash_section
    assert "arondir.dashboard" not in dash_section


def test_ci_workflow_exercises_credential_free_web_and_mcp_container():
    from pathlib import Path
    import yaml

    root = Path(__file__).resolve().parent.parent
    workflow = yaml.safe_load((root / ".github/workflows/test.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["image"]["steps"]
    step = next(
        s for s in steps
        if isinstance(s, dict) and s.get("name") == "Exercise the credential-free web + MCP server inside the container"
    )
    script = step["run"]

    assert "--read-only" in script
    assert "--cap-drop ALL" in script
    assert "--security-opt no-new-privileges" in script
    assert "-m arondir.web" in script
    assert "/healthz" in script
    assert "/.well-known/oauth-authorization-server" in script
    assert "/.well-known/oauth-protected-resource" in script
    assert "/mcp" in script
    assert "401" in script
    assert "/login" in script


def test_review_text_edit_includes_rejection_reasons():
    from unittest.mock import Mock

    from arondir import review_text

    harness = Mock()
    harness.reason.return_value = {"texts": ["Clean concise summary."]}
    overlong = "All tests passed. " + ("x" * 620)
    assert review_text.edit(harness, [("summary", overlong)]) == ["Clean concise summary."]
    draft = harness.reason.call_args.args[2]["drafts"][0]
    assert "exceeds_max_chars" in draft["reasons"]
    assert "process_or_environment_narration" in draft["reasons"]
    assert draft["max_chars"] == 600


def test_review_text_bounds_scan_length_and_marks_oversized_unsuitable():
    from arondir import review_text

    oversized = "a" * (review_text._MAX_SCAN_CHARS + 1)
    assert review_text._edit_reasons("summary", oversized) == ["exceeds_max_chars", "exceeds_scan_limit"]
    assert review_text._edit_reasons("summary", oversized, include_length=False) == ["exceeds_scan_limit"]
    assert review_text.needs_edit("summary", oversized) is True
    assert review_text.has_unsuitable_content("summary", oversized) is True
    assert review_text._edit_reasons("summary", None) == ["empty_or_invalid_chars"]


