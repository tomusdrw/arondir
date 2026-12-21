"""Automatic local verification and bounded repairs before implementation."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arondir.discovery import PreparationBlocked, ProjectMetadataError
from arondir.harness import HarnessError
from arondir.workflow import Workflow

REPO = "example/project"


def fixture(tmp_path, **options):
    job = SimpleNamespace(key="job", local={}, meta={}, save_local=Mock(), body="Improve the widget")
    config = {"data_dir": str(tmp_path / "data"), "owner": "worker", **options}
    harness = Mock(session=None)
    worker = Workflow(config, harness, Mock())
    target = SimpleNamespace(control=tmp_path / "base", work=tmp_path / "work")
    target.control.mkdir()
    target.work.mkdir()
    return worker, job, target


def write_package(root, scripts):
    manifest = {"packageManager": "pnpm@10.9.0", "scripts": scripts}
    (root / "package.json").write_text(json.dumps(manifest))
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (root / ".node-version").write_text("24")


def test_selects_custom_scripts_on_clean_base_once_and_keeps_mandatory_checks(tmp_path, monkeypatch):
    worker, job, target = fixture(tmp_path)
    runtime = tmp_path / "runtime"
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: runtime)
    write_package(target.control, {
        "lint": "eslint", "unit:ci": "vitest run", "promote": "npm publish",
        "qa": "prisma migrate deploy", "deploy": "do-it", "local": "run-tests --token private",
    })
    write_package(target.work, {"check": "tsc"})
    commands = [
        "pnpm run unit:ci", "pnpm run lint", "pnpm run promote", "pnpm run qa", "pnpm deploy",
        "pnpm run local", "pnpm run nonexistent", "pnpm test && deploy", "pnpm run unit:ci",
    ]

    def ask(stage, checkout, prompt):
        assert stage == "discovering_checks" and checkout == target.control
        assert "offline" in prompt and "CI" in prompt
        return json.dumps({"checks": commands})

    worker.harness.ask.side_effect = ask
    assert worker._prepare_base(job, REPO, target, "abc") == runtime
    assert worker._prepare_base(job, REPO, target, "abc") == runtime
    worker._check(job, REPO, target.work)
    assert worker.harness.ask.call_count == 1
    assert worker.harness.project_checks.call_args.args[2] == ["pnpm lint", "pnpm run unit:ci", "pnpm check"]
    assert "private" not in str(worker.emit.call_args_list)


def test_selects_other_languages_and_isolates_generated_files(tmp_path):
    worker, job, target = fixture(tmp_path)
    (target.control / "test_app.py").touch()
    (target.work / "test_app.py").touch()
    expected = ["python3 -m unittest discover", "pytest -q", "cargo test --offline", "go test ./...", "make check"]
    worker.harness.ask.return_value = json.dumps({"checks": [
        *expected, "make deploy", "pytest --token hidden", "pytest -q || true", "python3 -c print(1)",
        "curl example.org", "echo ok", "pytest /home/user", "pytest\nexit", "make migrate", "pytest --help",
    ]})
    executed = []

    def run(checkout, command):
        assert checkout != target.work and (checkout / "test_app.py").is_file()
        (checkout / "generated").touch()
        executed.append(command)
        return ""

    worker.harness.check.side_effect = run
    worker._prepare_base(job, REPO, target, "abc")
    assert job.local["baseline_checks"] == expected
    worker._check(job, REPO, target.work)
    assert executed == expected
    assert not (target.work / "generated").exists()


@pytest.mark.parametrize("configured", [{REPO: ["custom-tool"]}, {"*": ["custom-tool"]}])
def test_configured_checks_are_authoritative(tmp_path, configured):
    worker, job, target = fixture(tmp_path, checks=configured)
    worker._prepare_base(job, REPO, target, "abc")
    worker._check(job, REPO, target.work)
    worker.harness.ask.assert_not_called()
    worker.harness.check.assert_called_once_with(target.work, "custom-tool")
    assert job.local["baseline_checks"] == []


@pytest.mark.parametrize("error", ["garbage", '{"checks":"bad"}', HarnessError("model unavailable")])
def test_discovery_failure_keeps_deterministic_scripts(tmp_path, monkeypatch, error):
    worker, job, target = fixture(tmp_path)
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: tmp_path / "runtime")
    write_package(target.control, {"lint": "eslint"})
    worker.harness.ask.side_effect = [error] * 3
    worker._prepare_base(job, REPO, target, "abc")
    assert job.local["baseline_checks"] == ["pnpm lint"]
    assert worker.harness.ask.call_count == (1 if isinstance(error, HarnessError) else 3)


def test_discovery_can_correct_an_explanation_without_reading_the_repository_twice(tmp_path):
    worker, job, target = fixture(tmp_path)
    (target.control / "Makefile").write_text("preflight:\n\tpytest\n")
    worker.harness.ask.side_effect = [
        'The offline Make target runs tests.\n{"checks":["make preflight"]}',
        '{"checks":["make preflight", "make deploy"]}',
    ]
    worker._prepare_base(job, REPO, target, "abc")
    assert job.local["baseline_checks"] == ["make preflight"]
    assert [call.args[0] for call in worker.harness.ask.call_args_list] == ["discovering_checks", "correcting_response"]


def test_discovery_never_invents_a_passing_check_when_none_are_available(tmp_path):
    worker, job, target = fixture(tmp_path)
    worker.harness.ask.return_value = '{"checks":["true","echo ok","gh workflow run deploy"]}'
    worker._prepare_base(job, REPO, target, "abc")
    with pytest.raises(PreparationBlocked, match="Configure checks"):
        worker._check(job, REPO, target.work)
    worker.harness.check.assert_not_called()


def test_temporary_discovery_failure_does_not_cache_an_empty_result_forever(tmp_path):
    worker, job, target = fixture(tmp_path)
    worker.harness.ask.side_effect = [HarnessError("unavailable"), '{"checks":["pytest -q"]}']
    worker._prepare_base(job, REPO, target, "abc")
    with pytest.raises(PreparationBlocked):
        worker._check(job, REPO, target.work)
    worker._prepare_base(job, REPO, target, "abc")
    worker._check(job, REPO, target.work)
    assert job.local["baseline_checks"] == ["pytest -q"]
    assert [call.args[1] for call in worker.harness.ask.call_args_list] == [target.control, target.control]


def test_disabling_discovery_never_runs_cached_auto_commands(tmp_path):
    worker, job, target = fixture(tmp_path, auto_prepare=False)
    job.local["baseline_checks"] = ["pytest -q"]
    with pytest.raises(PreparationBlocked):
        worker._check(job, REPO, target.work)
    worker.harness.ask.assert_not_called()
    worker.harness.check.assert_not_called()


def test_broken_base_is_repaired_before_planning_and_rechecked_offline(tmp_path, monkeypatch):
    worker, job, target = fixture(tmp_path)
    for tree in (target.control, target.work):
        write_package(tree, {"lint": "eslint"})
    runtime = tmp_path / "runtime"
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: runtime)
    target.stage = lambda: (target.work / "package.json").read_bytes()
    target.reset = Mock()
    attempts = []

    def install(checkout, selected, commands, on_check):
        assert selected == runtime
        attempts.append((checkout, list(commands)))
        if not (checkout / "package.json").read_text().endswith("\n"):
            raise ProjectMetadataError("Install failed", evidence="Postinstall failed in setup.js\nTOKEN=hidden-secret")

    def ask(stage, checkout, prompt, **kwargs):
        if stage == "discovering_checks":
            return '{"checks":[]}'
        assert stage == "repairing" and checkout == target.work
        assert kwargs["runtime"] == runtime
        assert "Postinstall failed in setup.js" in prompt and "hidden-secret" not in prompt
        (checkout / "package.json").write_text('{"packageManager":"pnpm@10.9.0","scripts":{"check":"tsc"}}\n')
        return "Corrected the project settings."

    worker.harness.project_checks.side_effect = install
    worker.harness.ask.side_effect = ask
    assert worker._prepare_base(job, REPO, target, "abc") == runtime
    assert "lint" in (target.control / "package.json").read_text()
    assert job.local["baseline_checks"] == ["pnpm lint", "pnpm check"]
    assert attempts == [(target.control, []), (target.work, [])]
    # A worker restart after the setup repair must reuse its work, without running a new repair.
    assert worker._prepare_base(job, REPO, target, "abc") == runtime
    worker._check(job, REPO, target.work)
    assert attempts[-1] == (target.work, ["pnpm lint", "pnpm check"])
    assert worker.harness.ask.call_count == 2
    assert "hidden-secret" not in str(worker.emit.call_args_list)


def test_invalid_base_manifest_can_be_corrected_without_dropping_existing_checks(tmp_path, monkeypatch):
    worker, job, target = fixture(tmp_path)
    for tree in (target.control, target.work):
        write_package(tree, {"lint": "eslint"})
        (tree / ".node-version").unlink()
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: tmp_path / "runtime")
    target.stage = lambda: (target.work / "package.json").read_bytes()
    target.reset = Mock()

    def ask(stage, checkout, prompt, **kwargs):
        if stage == "discovering_checks":
            return '{"checks":[]}'
        assert stage == "repairing" and ".node-version" in prompt
        write_package(checkout, {"test": "test-runner"})
        return "Restored the Node version."

    worker.harness.ask.side_effect = ask
    worker._prepare_base(job, REPO, target, "abc")
    assert job.local["baseline_checks"] == ["pnpm lint", "pnpm test"]
    worker.harness.project_checks.assert_called_once_with(target.work, tmp_path / "runtime", (), None)


def test_runtime_blockers_never_turn_into_project_repairs(tmp_path, monkeypatch):
    worker, job, target = fixture(tmp_path, checks={"*": ["pnpm lint"]})
    write_package(target.control, {"lint": "eslint"})
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: tmp_path / "runtime")
    worker.harness.project_checks.side_effect = PreparationBlocked("Missing package in offline store")
    with pytest.raises(PreparationBlocked, match="Missing package in offline store"):
        worker._prepare_base(job, REPO, target, "abc")
    worker.harness.ask.assert_not_called()
    assert "preparation_base" not in job.local


def test_missing_lockfile_cannot_be_fixed_by_dropping_the_package_manager(tmp_path, monkeypatch):
    worker, job, target = fixture(tmp_path, checks={"*": ["make check"]})
    for tree in (target.control, target.work):
        write_package(tree, {})
        (tree / "pnpm-lock.yaml").unlink()
    runtime = tmp_path / "runtime"
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: runtime)
    target.stage = lambda: b"".join(path.read_bytes() for path in sorted(target.work.iterdir()))
    target.reset = Mock()

    def repair(stage, checkout, prompt, **kwargs):
        assert stage == "repairing"
        if worker.harness.ask.call_count == 1:
            (checkout / "package.json").write_text("{}")
            return "Removed the declaration."
        assert "frozen offline install" in prompt
        write_package(checkout, {})
        return "Restored the project lockfile."

    worker.harness.ask.side_effect = repair
    assert worker._prepare_base(job, REPO, target, "abc") == runtime
    assert worker.harness.ask.call_count == 2
    worker.harness.project_checks.assert_called_once_with(target.work, runtime, (), None)


def test_candidate_setup_repair_retains_new_checks_and_private_evidence(tmp_path, monkeypatch):
    worker, job, target = fixture(tmp_path)
    write_package(target.work, {"lint": "eslint"})
    target.stage = lambda: (target.work / "package.json").read_bytes()
    target.changed_files = lambda: ["package.json"]
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: tmp_path / "runtime")
    attempts = []

    def install(checkout, selected, commands, on_check):
        attempts.append(list(commands))
        if len(attempts) == 1:
            raise ProjectMetadataError("Offline install failed", evidence="Failed in scripts/index.js\nTOKEN=secret-value")

    def repair(stage, checkout, prompt, *, runtime=None):
        assert stage == "repairing" and runtime == tmp_path / "runtime"
        assert "scripts/index.js" in prompt and "secret-value" not in prompt
        write_package(checkout, {"test": "runner"})
        return "Fixed script."

    worker.harness.project_checks.side_effect = install
    worker.harness.ask.side_effect = repair
    assert worker._verify_changes(job, target, REPO, context=job.body) == ["package.json"]
    assert attempts == [["pnpm lint"], ["pnpm lint", "pnpm test"]]
