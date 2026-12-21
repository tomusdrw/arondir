"""Verify that projects can supply local checks without adding a runner to Arondir."""

from arondir.discovery import manifest_checks, proposed_checks


def test_base_checks_survive_invalid_runtime_metadata(tmp_path):
    package = tmp_path / "package.json"
    package.write_text('{"scripts":{"lint":"eslint", "test":"vitest"}}')
    assert manifest_checks(tmp_path) is None
    (tmp_path / "pnpm-lock.yaml").touch()
    assert manifest_checks(tmp_path) == ("pnpm lint", "pnpm test")
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text("jobs: {ci: {steps: [{run: 'pnpm run test'}]}}")
    assert manifest_checks(tmp_path) == ("pnpm test",)
    package.write_text("invalid json")
    assert manifest_checks(tmp_path) == ()


def test_agent_can_select_project_specific_checks_from_the_clean_tree(tmp_path):
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text("""
jobs:
  validation:
    steps:
      - run: mix quality --strict
      - run: very-custom-runner --profile=ci
      - run: other-tool run
        working-directory: subdir
      - run: another-tool run && publish
      - run: mix release
      - run: make upload
      - run: echo ok
""")
    (tmp_path / "README.md").write_text("Run `dune runtest` before submitting.\n")
    (tmp_path / "Makefile").write_text("preflight: all\n\t@./tools/quality-gate\n")
    (tmp_path / "tools").mkdir()
    gate = tmp_path / "tools/quality-gate"
    gate.write_text("#!/bin/sh\nexec mix quality\n")
    gate.chmod(0o755)
    accepted = ["mix quality --strict", "very-custom-runner --profile=ci", "dune runtest",
                "make preflight", "./tools/quality-gate"]
    rejected = ["mix quality", "other-tool run", "another-tool run", "mix release", "make upload",
                "echo ok", "mix quality --strict && true", "made-up-runner", "make fabricated"]
    assert proposed_checks(tmp_path, [*accepted, *rejected]) == accepted


def test_project_scripts_cannot_refer_outside_the_checkout(tmp_path):
    checkout = tmp_path / "repo"
    checkout.mkdir()
    other = tmp_path / "outside"
    other.write_text("#!/bin/sh\nexit 0\n")
    other.chmod(0o755)
    (checkout / "link").symlink_to(tmp_path)
    (checkout / "README.md").symlink_to(other)
    rejected = ["./link/outside", "./../outside", "./missing", str(other), "random-runner",
                "pytest ../outside", "go test ./../outside", "pytest --rootdir=/tmp"]
    assert proposed_checks(checkout, rejected) == []
