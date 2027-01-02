import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from arondir.github import GitHubError
from arondir.targetgit import TargetGit
from arondir.workflow import Workflow


def _git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=directory,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


def _shell(directory: Path, command: str) -> str:
    return subprocess.run(
        ["bash", "-c", command],
        cwd=directory,
        capture_output=True,
        check=True,
        text=True,
    ).stdout


class _FakeJob:
    def __init__(self, key: str | None = None, body: str = "Implement feature X.", meta: dict | None = None, local: dict | None = None):
        self.key = key or ("b" * 64)
        self.body = body
        self.meta = dict(meta or {})
        self.local = dict(local or {})

    def save_local(self):
        pass

    def update(self, **fields):
        for key, value in fields.items():
            if value is None:
                self.meta.pop(key, None)
            else:
                self.meta[key] = value


class _RecordingGitHub:
    def __init__(self, repo: str = "org/app", remote: Path | None = None, *, pull_files_map: dict | None = None):
        self.repo = repo
        self.remote = remote
        self.pull_files_map = pull_files_map or {}
        self.created_payloads: list[dict] = []
        self.pulls_by_branch: dict[str, dict] = {}
        self.pulls_by_number: dict[int, dict] = {}
        self.open_pull_calls: list[tuple[str, str, str]] = []
        self.pull_files_calls: list[tuple[str, int]] = []
        self._next_number = 10

    def login(self):
        return "worker"

    def repository(self, repo):
        return {"default_branch": "main", "private": False, "visibility": "public"}

    def issue(self, repo, number):
        return {
            "number": number,
            "state": "open",
            "title": f"Issue {number}",
            "body": "Add feature X.",
            "assignees": [{"login": "worker"}],
        }

    def comments(self, repo, number):
        return []

    def closing_pulls(self, repo, number):
        return []

    def open_pull(self, repo, branch, base):
        self.open_pull_calls.append((repo, branch, base))
        return self.pulls_by_branch.get(branch)

    def pull(self, repo, number):
        return self.pulls_by_number[number]

    def pull_files(self, repo, number):
        self.pull_files_calls.append((repo, number))
        value = self.pull_files_map[number]
        if isinstance(value, Exception):
            raise value
        return value

    def create_pull(self, repo, payload):
        self.created_payloads.append(dict(payload))
        number = self._next_number
        self._next_number += 1
        branch = payload["head"]
        base = payload["base"]
        head_sha = _git(self.remote, "rev-parse", f"refs/heads/{branch}") if self.remote else ("1" * 40)
        base_sha = _git(self.remote, "rev-parse", f"refs/heads/{base}") if self.remote else ("2" * 40)
        pull = {
            "number": number,
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "state": "open",
            "user": {"login": "worker"},
            "mergeable": True,
            "head": {"ref": branch, "sha": head_sha, "repo": {"full_name": repo}},
            "base": {"ref": base, "sha": base_sha, "repo": {"full_name": repo}},
        }
        self.pulls_by_branch[branch] = pull
        self.pulls_by_number[number] = pull
        return pull


def _init_repo_fixture(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "--initial-branch=main", str(seed))
    (seed / "README.md").write_text("Fixture repo.\n", encoding="utf-8")
    _git(seed, "add", "--all")
    _git(
        seed,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Initial",
    )
    _git(seed, "push", str(remote), "main")
    wrapper = tmp_path / "git"
    real_git = shutil.which("git")
    wrapper.write_text(f'#!/bin/sh\nexec "{real_git}" -c protocol.file.allow=always "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return remote, seed


def _make_target_factory(remote: Path):
    def factory(path, repo, owner, timeout):
        instance = TargetGit(path, repo, owner, timeout)
        instance.remote = str(remote)
        return instance

    return factory


def test_targetgit_commit_summary_extracts_stat_and_bounded_diff(tmp_path: Path):
    target = TargetGit(tmp_path / "target", "org/app", "worker")
    target.init()
    large_payload = "".join(f"line_{i:04d} = 'zażółć gęślą jaźń'\n" for i in range(200))
    (target.control / "a.py").write_text(large_payload, encoding="utf-8")
    (target.control / "second_module_name.py").write_text("VALUE = 1\n", encoding="utf-8")
    target.git("add", "--all", local_only=True)
    sha = target.commit("Add feature files")

    summary = target.commit_summary(sha, max_bytes=512)
    assert summary is not None
    assert sha in summary
    assert "a.py" in summary
    assert "second_module_name.py" in summary
    assert "...[truncated]" in summary
    stat_part, patch_rest = summary.split("\n\ndiff --git ", 1)
    patch_part = "diff --git " + patch_rest
    assert "a.py" in stat_part
    assert "second_module_name.py" in stat_part
    assert len(patch_part.encode("utf-8")) <= 512
    assert target.commit_summary("0" * 40) is None
    assert target.commit_summary("not-a-valid-sha") is None


def test_open_pull_uses_ref_for_staged_beta_and_closes_for_release(tmp_path: Path):
    config = {
        "data_dir": str(tmp_path / "data"),
        "owner": "worker",
        "allowed_repos": ["org/app"],
        "reviews": {"max_passes": 1},
    }
    cases = [
        ("staged", "beta"),
        ("staged", "release"),
        ("standard", None),
    ]
    bodies = {}
    for mode, stage in cases:
        github = _RecordingGitHub(repo="org/app")
        workflow = Workflow(config, None, lambda *a, **k: None, github=github)
        meta = {
            "target_repo": "org/app",
            "source_issue_url": "https://github.com/org/app/issues/42",
            "status": "in_progress",
            "delivery_mode": mode,
        }
        if stage is not None:
            meta["delivery_stage"] = stage
        job = _FakeJob(meta=meta, local={"branch": f"arondir/{mode}-{stage or 'std'}", "public_summary": "Add X."})
        workflow._open_pull(job, "org/app", job.local["branch"], "main", "Add X")
        bodies[(mode, stage)] = github.created_payloads[-1]["body"]

    beta_body = bodies[("staged", "beta")]
    release_body = bodies[("staged", "release")]
    standard_body = bodies[("standard", None)]
    assert "\n\nRef https://github.com/org/app/issues/42" in beta_body
    assert "Closes" not in beta_body
    assert "\n\nCloses https://github.com/org/app/issues/42" in release_body
    assert "\n\nCloses https://github.com/org/app/issues/42" in standard_body


def test_staged_round_two_uses_round_branch_and_injects_prior_pr_diff_without_git_in_sandbox(tmp_path: Path):
    remote, seed = _init_repo_fixture(tmp_path)
    prompts: dict[str, list[str]] = {}

    class _StageHarness:
        def __init__(self, label: str, filename: str):
            self.label = label
            self.filename = filename

        def ask(self, stage, checkout, prompt):
            assert not (checkout / ".git").exists()
            prompts.setdefault(self.label, []).append(prompt)
            if stage == "planning":
                return json.dumps({"public_title": f"Update {self.label}"})
            if stage == "implementing":
                (checkout / self.filename).write_text(f"state = '{self.label}'\n", encoding="utf-8")
                return json.dumps({"public_summary": f"Apply {self.label} change."})
            raise AssertionError(stage)

        def check(self, checkout, command):
            return _shell(checkout, command)

    config = {
        "data_dir": str(tmp_path / "private"),
        "owner": "worker",
        "allowed_repos": ["org/app"],
        "checks": {"*": ["true"]},
    }
    github = _RecordingGitHub(repo="org/app", remote=remote)
    factory = _make_target_factory(remote)

    with patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}"}):
        # Round 1: beta
        job = _FakeJob(
            key="c" * 64,
            body="Implement feature X.",
            meta={
                "target_repo": "org/app",
                "source_issue_url": "https://github.com/org/app/issues/42",
                "status": "in_progress",
                "delivery_mode": "staged",
                "delivery_stage": "beta",
                "stage_round": 1,
            },
        )
        wf1 = Workflow(config, _StageHarness("round1", "a.py"), lambda *a, **k: None, github=github, git_factory=factory)
        wf1.run(job)
        round1_branch = job.local["branch"]
        round1_head = job.local["head"]
        round1_pr_url = job.meta["implementation_pr"]
        round1_pr_num = int(round1_pr_url.rsplit("/", 1)[-1])
        assert "\n\nRef https://github.com/org/app/issues/42" in github.created_payloads[-1]["body"]
        assert "beta" in prompts["round1"][1].lower()

        # Verify crash recovery adopts open beta PR via branch fallback when closing_pulls is empty
        adopted_job = _FakeJob(
            key=job.key,
            body=job.body,
            meta={**job.meta, "implementation_pr": None, "implementation_status": "planning"},
            local={"branch": round1_branch, "base": "main"},
        )
        adopted_via_branch_recovery = wf1._adopt_issue_pull(
            adopted_job, wf1._target(adopted_job, "org/app"), "org/app", "main"
        )
        assert adopted_via_branch_recovery is True
        assert adopted_job.meta["implementation_pr"] == round1_pr_url

        # Simulate squash merge of round 1 PR onto main
        (seed / "a.py").write_text("state = 'round1'\n", encoding="utf-8")
        _git(seed, "add", "--all")
        _git(
            seed,
            "-c",
            "user.name=Maintainer",
            "-c",
            "user.email=maintainer@example.invalid",
            "commit",
            "-m",
            "feat: beta round 1",
        )
        merge_sha = _git(seed, "rev-parse", "HEAD")
        _git(seed, "push", str(remote), "main")

        merged_entry = {
            "round": 1,
            "url": round1_pr_url,
            "number": round1_pr_num,
            "head_sha": round1_head,
            "merge_commit_sha": merge_sha,
            "merged_at": "2027-01-02T09:00:00Z",
            "title": "Update round1",
        }

        # Round 2: beta iterate
        job2 = _FakeJob(
            key=job.key,
            body=job.body,
            meta={
                "target_repo": "org/app",
                "source_issue_url": "https://github.com/org/app/issues/42",
                "status": "in_progress",
                "delivery_mode": "staged",
                "delivery_stage": "beta",
                "stage_round": 2,
                "merged_prs": [merged_entry],
            },
            local={"stage_feedback": "Tighten edge-case validation while staying in beta."},
        )
        wf2 = Workflow(config, _StageHarness("round2", "a.py"), lambda *a, **k: None, github=github, git_factory=factory)
        wf2.run(job2)
        round2_branch = job2.local["branch"]
        round2_prompt = prompts["round2"][1]
        assert "a.py" in round2_prompt
        assert "Tighten edge-case validation while staying in beta." in round2_prompt
        assert "git show" not in round2_prompt.lower()
        assert "git log" not in round2_prompt.lower()
        assert "\n\nRef https://github.com/org/app/issues/42" in github.created_payloads[-1]["body"]

        # Round 3: release
        job3 = _FakeJob(
            key=job.key,
            body=job.body,
            meta={
                "target_repo": "org/app",
                "source_issue_url": "https://github.com/org/app/issues/42",
                "status": "in_progress",
                "delivery_mode": "staged",
                "delivery_stage": "release",
                "stage_round": 3,
                "merged_prs": [merged_entry],
            },
            local={"stage_feedback": "Ship it to everyone."},
        )
        wf3 = Workflow(config, _StageHarness("release", "a.py"), lambda *a, **k: None, github=github, git_factory=factory)
        wf3.run(job3)
        release_branch = job3.local["branch"]
        release_prompt = prompts["release"][1]

    assert round1_branch == f"arondir/{job.key[:20]}"
    assert round2_branch == f"arondir/{job.key[:16]}-r2"
    assert release_branch == f"arondir/{job.key[:16]}-r3"
    assert "a.py" in release_prompt
    assert "git show" not in release_prompt.lower()
    assert "git log" not in release_prompt.lower()
    assert "only for this issue" in release_prompt.lower()
    assert "\n\nCloses https://github.com/org/app/issues/42" in github.created_payloads[-1]["body"]


def test_prior_prs_context_falls_back_to_pull_files_and_caps_total_bytes(tmp_path: Path):
    config = {
        "data_dir": str(tmp_path / "data"),
        "owner": "worker",
        "allowed_repos": ["org/app"],
    }
    big_patch = "+line\n" * 10_000
    github = _RecordingGitHub(
        repo="org/app",
        pull_files_map={
            1: [{"filename": "one.py", "status": "modified", "additions": 100, "deletions": 2, "patch": big_patch}],
            2: [{"filename": "two.py", "status": "added", "additions": 200, "deletions": 0, "patch": big_patch}],
            3: [{"filename": "three.py", "status": "modified", "additions": 50, "deletions": 1, "patch": big_patch}],
            4: GitHubError("GitHub GET failed (HTTP 404)"),
        },
    )
    workflow = Workflow(config, None, lambda *a, **k: None, github=github)

    class _NullTarget:
        def commit_summary(self, sha, *, max_bytes=32768):
            return None

    job = _FakeJob(
        meta={
            "target_repo": "org/app",
            "delivery_mode": "staged",
            "delivery_stage": "release",
            "stage_round": 5,
            "merged_prs": [
                {"round": 1, "number": 1, "url": "https://github.com/org/app/pull/1", "head_sha": "1" * 40, "title": "One"},
                {"round": 2, "number": 2, "url": "https://github.com/org/app/pull/2", "head_sha": "2" * 40, "title": "Two"},
                {"round": 3, "number": 3, "url": "https://github.com/org/app/pull/3", "head_sha": "3" * 40, "title": "Three"},
                {"round": 4, "number": 4, "url": "https://github.com/org/app/pull/4", "head_sha": "4" * 40, "title": "Missing"},
            ],
        }
    )

    context = workflow._prior_prs_context(job, _NullTarget(), "org/app")
    assert len(context.encode("utf-8")) <= 64 * 1024
    assert "one.py" in context
    assert "two.py" in context
    assert "three.py" in context
    assert "unavailable" in context.lower()
    assert "...[truncated]" in context
    assert github.pull_files_calls == [("org/app", 1), ("org/app", 2), ("org/app", 3), ("org/app", 4)]

    standard_job = _FakeJob(meta={"target_repo": "org/app", "delivery_mode": "standard"})
    assert workflow._stage_guidance(standard_job, _NullTarget(), "org/app") == ""


def test_prior_prs_context_preserves_full_stat_from_commit_summary_under_total_cap(tmp_path: Path):
    config = {
        "data_dir": str(tmp_path / "data"),
        "owner": "worker",
        "allowed_repos": ["org/app"],
    }
    big_diff = "diff --git a/x.py b/x.py\n" + ("+payload_line\n" * 3000)

    class _StatTarget:
        def commit_summary(self, sha, *, max_bytes=32768):
            idx = sha[0]
            return (
                f"{sha} Prior round {idx}\n\n"
                f" stat_file_{idx}.py | 100 ++++\n"
                f" 1 file changed, 100 insertions(+)\n\n"
                f"{big_diff}"
            )

    workflow = Workflow(config, None, lambda *a, **k: None, github=_RecordingGitHub(repo="org/app"))
    job = _FakeJob(
        meta={
            "target_repo": "org/app",
            "delivery_mode": "staged",
            "delivery_stage": "release",
            "stage_round": 4,
            "merged_prs": [
                {"round": 1, "number": 1, "url": "https://github.com/org/app/pull/1", "head_sha": "1" * 40, "title": "R1"},
                {"round": 2, "number": 2, "url": "https://github.com/org/app/pull/2", "head_sha": "2" * 40, "title": "R2"},
                {"round": 3, "number": 3, "url": "https://github.com/org/app/pull/3", "head_sha": "3" * 40, "title": "R3"},
            ],
        }
    )
    context = workflow._prior_prs_context(job, _StatTarget(), "org/app")
    assert len(context.encode("utf-8")) <= 64 * 1024
    assert "stat_file_1.py | 100 ++++" in context
    assert "stat_file_2.py | 100 ++++" in context
    assert "stat_file_3.py | 100 ++++" in context
    assert "...[truncated]" in context


def test_adopt_issue_pull_only_falls_back_to_branch_recovery_for_staged_beta(tmp_path: Path):
    config = {
        "data_dir": str(tmp_path / "data"),
        "owner": "worker",
        "allowed_repos": ["org/app"],
    }
    github = _RecordingGitHub(repo="org/app")
    workflow = Workflow(config, None, lambda *a, **k: None, github=github)

    for meta in (
        {"target_repo": "org/app", "source_issue_url": "https://github.com/org/app/issues/42", "delivery_mode": "standard"},
        {"target_repo": "org/app", "source_issue_url": "https://github.com/org/app/issues/42", "delivery_mode": "staged", "delivery_stage": "release"},
    ):
        job = _FakeJob(meta=meta, local={"branch": "arondir/test"})
        assert workflow._adopt_issue_pull(job, None, "org/app", "main") is False
    assert github.open_pull_calls == []

    beta_no_branch = _FakeJob(
        meta={"target_repo": "org/app", "source_issue_url": "https://github.com/org/app/issues/42", "delivery_mode": "staged", "delivery_stage": "beta"},
        local={},
    )
    assert workflow._adopt_issue_pull(beta_no_branch, None, "org/app", "main") is False
    assert github.open_pull_calls == []

    beta_with_branch = _FakeJob(
        meta={"target_repo": "org/app", "source_issue_url": "https://github.com/org/app/issues/42", "delivery_mode": "staged", "delivery_stage": "beta"},
        local={"branch": "arondir/beta"},
    )
    assert workflow._adopt_issue_pull(beta_with_branch, None, "org/app", "main") is False
    assert github.open_pull_calls == [("org/app", "arondir/beta", "main")]


def test_targetgit_commit_summary_handles_no_ff_merge_commit(tmp_path: Path):
    target = TargetGit(tmp_path / "target", "org/app", "worker")
    target.init()
    (target.control / "base.txt").write_text("base\n", encoding="utf-8")
    target.git("add", "--all", local_only=True)
    target.commit("Initial commit")
    target.git("checkout", "-b", "feature", local_only=True)
    (target.control / "merged_feature.py").write_text("FLAG = True\n", encoding="utf-8")
    target.git("add", "--all", local_only=True)
    target.commit("Add merged feature")
    target.git("checkout", "-", local_only=True)
    target.git("merge", "--no-ff", "-m", "Merge pull request #7", "feature", local_only=True)
    merge_sha = target.text("rev-parse", "HEAD", local_only=True)

    summary = target.commit_summary(merge_sha, max_bytes=4096)
    assert summary is not None
    assert merge_sha in summary
    assert "merged_feature.py" in summary
    stat_part, patch_rest = summary.split("\n\ndiff --git ", 1)
    assert "merged_feature.py" in stat_part
    assert "+FLAG = True" in patch_rest


def test_prior_prs_context_keeps_patchless_stat_table_out_of_patch_budget(tmp_path: Path):
    config = {
        "data_dir": str(tmp_path / "data"),
        "owner": "worker",
        "allowed_repos": ["org/app"],
    }
    stat_rows = "\n".join(f" preserved_stat_{i:03d}.py | 42 ++++++" for i in range(400))
    big_stat_rows = "\n".join(f" big_stat_file_{i:03d}.py | 10 +" for i in range(700))
    big_diff = "diff --git a/big.py b/big.py\n" + ("+line\n" * 10_000)

    class _MixedTarget:
        def commit_summary(self, sha, *, max_bytes=32768):
            if sha.startswith("1"):
                return (
                    f"{sha} Patchless summary\n\n"
                    f"{stat_rows}\n"
                    " 400 files changed, 16800 insertions(+)"
                )
            return (
                f"{sha} Large PR\n\n"
                f"{big_stat_rows}\n"
                " 700 files changed, 7000 insertions(+)\n\n"
                f"{big_diff}"
            )

    workflow = Workflow(config, None, lambda *a, **k: None, github=_RecordingGitHub(repo="org/app"))
    job = _FakeJob(
        meta={
            "target_repo": "org/app",
            "delivery_mode": "staged",
            "delivery_stage": "release",
            "stage_round": 4,
            "merged_prs": [
                {"round": 1, "number": 1, "url": "https://github.com/org/app/pull/1", "head_sha": "1" * 40, "title": "Stat only"},
                {"round": 2, "number": 2, "url": "https://github.com/org/app/pull/2", "head_sha": "2" * 40, "title": "Big 2"},
                {"round": 3, "number": 3, "url": "https://github.com/org/app/pull/3", "head_sha": "3" * 40, "title": "Big 3"},
            ],
        }
    )
    context = workflow._prior_prs_context(job, _MixedTarget(), "org/app")
    assert len(context.encode("utf-8")) <= 64 * 1024
    pr1_section = context.split("### Prior PR #2", 1)[0]
    assert "preserved_stat_000.py | 42 ++++++" in pr1_section
    assert "preserved_stat_399.py | 42 ++++++" in pr1_section
    assert "400 files changed, 16800 insertions(+)" in pr1_section
    assert "...[truncated]" not in pr1_section


def test_targetgit_commit_summary_preserves_deeply_nested_path_in_stat(tmp_path: Path):
    target = TargetGit(tmp_path / "target", "org/app", "worker")
    target.init()
    rel_path = (
        "packages/platform/services/notifications/internal/delivery/adapters/"
        "providers/webhooks/deeply_nested_feature_module.py"
    )
    assert len(rel_path) > 100
    file_path = target.control / rel_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text("ENABLED = True\n", encoding="utf-8")
    target.git("add", "--all", local_only=True)
    sha = target.commit("Add deeply nested module")

    summary = target.commit_summary(sha, max_bytes=4096)
    assert summary is not None
    stat_part = summary.split("\n\ndiff --git ", 1)[0]
    assert rel_path in stat_part
    assert "..." not in stat_part


def test_prior_prs_context_prefers_pull_files_for_rebase_merges_with_commit_fallback(tmp_path: Path):
    tip_sha = "1" * 40
    fallback_sha = "2" * 40
    gh = _RecordingGitHub(
        pull_files_map={
            10: [
                {"filename": "first_commit_file.py", "status": "added", "additions": 3, "deletions": 0, "patch": "@@ -0,0 +1,3 @@\n+A = 1\n"},
                {"filename": "tip_commit_file.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1 +1,2 @@\n+B = 2\n"},
            ],
            11: GitHubError("HTTP 404"),
        }
    )

    class _TipOnlyTarget:
        def __init__(self):
            self.calls: list[str] = []

        def commit_summary(self, sha, *, max_bytes=32768):
            self.calls.append(sha)
            return f"{sha} Tip only\n\n tip_commit_file.py | 1 +\n\ndiff --git a/tip_commit_file.py b/tip_commit_file.py\n+B = 2"

    cfg = {
        "owner": "worker",
        "allowed_repos": ["org/app"],
        "data_dir": str(tmp_path / "state"),
        "issues": {"default_merge_method": "rebase"},
    }
    workflow = Workflow(cfg, object(), lambda *a, **kw: None, github=gh)
    target = _TipOnlyTarget()
    job = _FakeJob(
        meta={
            "target_repo": "org/app",
            "delivery_mode": "staged",
            "delivery_stage": "release",
            "stage_round": 3,
            "merged_prs": [
                {"round": 1, "number": 10, "url": "https://github.com/org/app/pull/10", "head_sha": tip_sha, "merge_commit_sha": tip_sha, "merge_method": "rebase", "merged_at": "2027-01-01T00:00:00Z", "title": "Multi-commit rebase PR"},
                {"round": 2, "number": 11, "url": "https://github.com/org/app/pull/11", "head_sha": fallback_sha, "merge_commit_sha": fallback_sha, "merged_at": "2027-01-01T01:00:00Z", "title": "Fallback when pull_files 404s"},
            ],
        }
    )

    context = workflow._prior_prs_context(job, target, "org/app")
    assert gh.pull_files_calls == [("org/app", 10), ("org/app", 11)]
    # PR #10 came from pull_files (captures first_commit_file.py without touching commit_summary);
    # PR #11 fell back to commit_summary when pull_files returned 404.
    assert target.calls == [fallback_sha]
    assert "first_commit_file.py" in context
    assert "tip_commit_file.py" in context
