"""End-to-end lifecycle test for the staged GitHub issue workflow (intake -> beta -> iterate -> release)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

from arondir import config as arondir_config
from arondir.coordination import Store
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


def _init_bare_repo(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    remote = tmp_path / f"{name}.git"
    seed = tmp_path / f"{name}-seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(seed)], check=True, capture_output=True)
    for rel, content in files.items():
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "-c", "user.name=tester", "-c", "user.email=tester@example.invalid", "commit", "-m", "initial")
    _git(seed, "push", "origin", "HEAD:refs/heads/main")
    return remote


class _FakeHarness:
    def __init__(self, edits_by_round: dict[int, tuple[str, str, str]]):
        self.edits_by_round = edits_by_round
        self.implement_prompts: list[str] = []
        self._round = 0

    def ask(self, stage, checkout, prompt, **kwargs):
        if stage == "planning":
            self._round += 1
            title = self.edits_by_round[self._round][0]
            return json.dumps({"public_title": title})
        if stage == "implementing":
            self.implement_prompts.append(prompt)
            title, rel_path, content = self.edits_by_round[self._round]
            target_file = Path(checkout) / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(content, encoding="utf-8")
            return json.dumps({"public_summary": title})
        raise AssertionError(f"unexpected stage: {stage}")

    def check(self, checkout, command, **kwargs):
        return 0, "ok\n"


class _EndToEndGitHub:
    def __init__(self, repo: str, target_remote: Path, work_scratch: Path):
        self.repo = repo
        self.target_remote = target_remote
        self.work_scratch = work_scratch
        self.issue_data = {
            "number": 42,
            "state": "open",
            "title": "Add beta search",
            "body": "Implement search behind the beta flag.",
            "html_url": f"https://github.com/{repo}/issues/42",
            "assignees": [{"login": "mikemagix"}],
            "labels": [],
        }
        self.issue_comments: list[dict] = []
        self.reactions: list[tuple[int, str]] = []
        self.labels: set[str] = set()
        self.pulls: dict[int, dict] = {}
        self.pulls_by_branch: dict[str, dict] = {}
        self.pr_reviews: dict[int, list[dict]] = {}
        self._next_comment_id = 100
        self._next_pr = 10

    def login(self):
        return "mikemagix"

    def repository(self, repo):
        return {"default_branch": "main", "private": False, "visibility": "public"}

    def assigned(self, repo, login):
        if repo.casefold() == self.repo.casefold() and self.issue_data["state"] == "open":
            return [dict(self.issue_data)]
        return []

    def issue(self, repo, number):
        assert number == 42
        return dict(self.issue_data)

    def comments(self, repo, number):
        if number == 42:
            return list(self.issue_comments)
        return []

    def comment(self, repo, number, body):
        self._next_comment_id += 1
        entry = {
            "id": self._next_comment_id,
            "body": body,
            "author_association": "OWNER",
            "user": {"login": "mikemagix", "type": "User"},
        }
        if number == 42:
            self.issue_comments.append(entry)
        return entry

    def add_maintainer_comment(self, body: str) -> dict:
        self._next_comment_id += 1
        entry = {
            "id": self._next_comment_id,
            "body": body,
            "author_association": "OWNER",
            "user": {"login": "tomusdrw", "type": "User"},
        }
        self.issue_comments.append(entry)
        return entry

    def react_to_comment(self, repo, comment_id, content):
        self.reactions.append((comment_id, content))

    def add_label(self, repo, number, label):
        self.labels.add(label)

    def remove_label(self, repo, number, label):
        self.labels.discard(label)

    def closing_pulls(self, repo, number):
        return []

    def open_pull(self, repo, branch, base):
        return self.pulls_by_branch.get(branch)

    def create_pull(self, repo, payload):
        number = self._next_pr
        self._next_pr += 1
        branch = payload["head"]
        base = payload["base"]
        head_sha = _git(self.target_remote, "rev-parse", f"refs/heads/{branch}")
        base_sha = _git(self.target_remote, "rev-parse", f"refs/heads/{base}")
        pull = {
            "number": number,
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "state": "open",
            "draft": False,
            "merged": False,
            "merged_at": None,
            "merge_commit_sha": None,
            "title": payload["title"],
            "body": payload["body"],
            "user": {"login": "mikemagix"},
            "mergeable": True,
            "labels": [],
            "head": {"ref": branch, "sha": head_sha, "repo": {"full_name": repo}},
            "base": {"ref": base, "sha": base_sha, "repo": {"full_name": repo}},
        }
        self.pulls[number] = pull
        self.pulls_by_branch[branch] = pull
        self.pr_reviews[number] = []
        return pull

    def pull(self, repo, number):
        return dict(self.pulls[number])

    def approve_with_app(self, number: int):
        head_sha = self.pulls[number]["head"]["sha"]
        self.pr_reviews[number].append({
            "id": 900 + number,
            "state": "APPROVED",
            "commit_id": head_sha,
            "user": {"login": "arondir-bot[bot]", "type": "Bot"},
        })

    def checks(self, repo, sha):
        return [{"name": "pytest", "status": "completed", "conclusion": "success"}]

    def decision(self, repo, number):
        return {"mergeStateStatus": "CLEAN", "reviewDecision": None}

    def reviews(self, repo, number):
        return list(self.pr_reviews.get(number, []))

    def review_comments(self, repo, number):
        return []

    def review_threads(self, repo, number):
        return []

    def required_checks(self, repo, number):
        return []

    def merge_pull(self, repo, number, *, sha, method="squash"):
        pull = self.pulls[number]
        assert pull["head"]["sha"] == sha
        # Perform a real squash commit onto target_remote's main branch so TargetGit.commit_summary finds merge_commit_sha.
        clone = self.work_scratch / f"merge-{number}"
        subprocess.run(["git", "clone", str(self.target_remote), str(clone)], check=True, capture_output=True)
        _git(clone, "checkout", "main")
        _git(clone, "fetch", "origin", pull["head"]["ref"])
        _git(clone, "merge", "--squash", "FETCH_HEAD")
        _git(
            clone,
            "-c", "user.name=mikemagix",
            "-c", "user.email=mikemagix@example.invalid",
            "commit", "-m", f"{pull['title']} (#{number})",
        )
        merge_sha = _git(clone, "rev-parse", "HEAD")
        _git(clone, "push", "origin", "HEAD:refs/heads/main")
        pull["state"] = "closed"
        pull["merged"] = True
        pull["merged_at"] = "2027-01-02T10:00:00Z"
        pull["merge_commit_sha"] = merge_sha
        if "Closes " in pull["body"]:
            self.issue_data["state"] = "closed"
        return {"merged": True, "sha": merge_sha}


def test_config_example_toml_parses_strictly():
    example = Path(__file__).resolve().parent.parent / "config.example.toml"
    parsed = arondir_config.parse(example.read_text(encoding="utf-8"), example, strict=True)
    assert parsed["issues"] == {
        "auto_intake_repos": [],
        "staged_repos": [],
        "auto_merge_repos": [],
        "auto_merge_require_checks": True,
        "merge_check_settle_seconds": 60,
        "default_merge_method": "squash",
        "beta_label": "in-beta",
    }


def test_staged_issue_full_lifecycle_e2e(tmp_path: Path, monkeypatch):
    repo = "org/app"
    specs_remote = _init_bare_repo(tmp_path, "specs", {"README.md": "specs\n"})
    target_remote = _init_bare_repo(tmp_path, "target", {"app.py": "BETA = False\n"})
    git_bin_dir = tmp_path / "bin"
    git_bin_dir.mkdir()
    real_git = shutil.which("git")
    wrapper = git_bin_dir / "git"
    wrapper.write_text(f'#!/bin/sh\nexec "{real_git}" -c protocol.file.allow=always "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{git_bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)

    cfg = {
        "owner": "mikemagix",
        "allowed_repos": [repo],
        "specs_url": str(specs_remote),
        "specs_branch": "main",
        "data_dir": str(state_dir),
        "scan_limit": 20,
        "checks": {repo: ["true"]},
        "github": {"default": "user", "implementation": "user", "pr_review": "app"},
        "reviews": {"enabled": True, "auto_review_repos": [repo]},
        "issues": {
            "auto_intake_repos": [repo],
            "staged_repos": [repo],
            "auto_merge_repos": [repo],
            "auto_merge_require_checks": True,
            "merge_check_settle_seconds": 0,
            "default_merge_method": "squash",
            "beta_label": "in-beta",
        },
        "endpoints": {"local": {"url": "http://127.0.0.1:8080/v1"}},
        "models": {"default": {"endpoint": "local", "model": "test-model"}},
        "routing": {"default": "default"},
    }

    gh = _EndToEndGitHub(repo, target_remote, tmp_path / "merges")
    harness = _FakeHarness({
        1: ("Add search behind beta flag", "search.py", "def search(beta):\n    return ['v1'] if beta else []\n"),
        2: ("Refine beta search empty state", "search.py", "def search(beta):\n    return ['v2'] if beta else []\n"),
        3: ("Remove beta gate from search", "search.py", "def search():\n    return ['v2']\n"),
    })

    def make_target(root, target_repo, owner, timeout):
        tg = TargetGit(root, target_repo, owner, timeout)
        tg.remote = str(target_remote)
        return tg

    worker = Workflow(cfg, harness, lambda *a, **kw: None, github=gh, git_factory=make_target)
    store = Store(cfg, lambda *a, **kw: None)

    fake_app = MagicMock()
    fake_app.login.return_value = "arondir-bot[bot]"

    triage_responses = iter([
        {
            "action": "iterate",
            "confidence": "high",
            "reply_text": "",
            "change_summary": "Update search output to v2 behind beta flag.",
        },
        {
            "action": "release",
            "confidence": "high",
            "reply_text": "",
            "change_summary": "",
        },
    ])

    with patch("arondir.maintenance.app_for", return_value=fake_app), patch(
        "arondir.staged_issues.request_json", side_effect=lambda *a, **kw: next(triage_responses),
    ):
        # 1. Auto-intake creates spec in bare specs repo.
        assert store.sync_issue_intake(gh) == ["org--app/requirements/issue-42.md"]
        job = store.next_job(eligible=worker.eligible)
        assert job is not None
        assert job.meta["delivery_mode"] == "staged"
        assert job.meta["delivery_stage"] == "beta"
        assert job.meta["stage_round"] == 1

        # 2. Round 1 implementation opens Ref #42 PR (does NOT close issue).
        worker.run(job)
        pr1 = gh.pulls[10]
        assert f"\n\nRef https://github.com/{repo}/issues/42" in pr1["body"]
        assert "Closes" not in pr1["body"]

        # 3. Auto-merge blocks until arondir-bot approves exact head SHA, then merges into in_beta.
        mon = list(store.monitor_jobs())
        assert len(mon) == 1
        worker.monitor(mon[0])
        assert gh.pulls[10]["merged"] is False

        gh.approve_with_app(10)
        worker.monitor(list(store.monitor_jobs())[0])
        assert gh.pulls[10]["merged"] is True
        assert "in-beta" in gh.labels
        assert gh.issue_data["state"] == "open"
        assert any("<!-- arondir-beta-round:1 -->" in c["body"] for c in gh.issue_comments)

        # 4. Maintainer posts natural tweak feedback -> monitor_beta transitions to round 2 planning.
        c_iter = gh.add_maintainer_comment("Fajnie działa, ale zmień wynik z v1 na v2 jeszcze za flagą.")
        worker.monitor(list(store.monitor_jobs())[0])
        assert (c_iter["id"], "eyes") in gh.reactions

        # 5. Round 2 runs on -r2 branch with controller-extracted PR #10 diff and opens Ref #42 PR #11.
        job2 = store.next_job(eligible=worker.eligible)
        assert job2 is not None
        assert job2.meta["stage_round"] == 2
        assert job2.meta["delivery_stage"] == "beta"
        worker.run(job2)
        pr2 = gh.pulls[11]
        assert pr2["head"]["ref"].endswith("-r2")
        assert f"\n\nRef https://github.com/{repo}/issues/42" in pr2["body"]
        assert "search.py" in harness.implement_prompts[-1]

        gh.approve_with_app(11)
        worker.monitor(list(store.monitor_jobs())[0])
        assert gh.pulls[11]["merged"] is True
        assert any("<!-- arondir-beta-round:2 -->" in c["body"] for c in gh.issue_comments)

        # 6. Maintainer confirms ship -> monitor_beta transitions to round 3 release.
        c_rel = gh.add_maintainer_comment("Super, teraz jest idealnie — możemy zdjąć flagę i puścić dla wszystkich!")
        worker.monitor(list(store.monitor_jobs())[0])
        assert (c_rel["id"], "eyes") in gh.reactions

        # 7. Round 3 runs on -r3 branch with prior diffs and opens Closes #42 PR #12.
        job3 = store.next_job(eligible=worker.eligible)
        assert job3 is not None
        assert job3.meta["stage_round"] == 3
        assert job3.meta["delivery_stage"] == "release"
        worker.run(job3)
        pr3 = gh.pulls[12]
        assert pr3["head"]["ref"].endswith("-r3")
        assert f"\n\nCloses https://github.com/{repo}/issues/42" in pr3["body"]
        assert "PR #10" in harness.implement_prompts[-1]
        assert "PR #11" in harness.implement_prompts[-1]

        gh.approve_with_app(12)
        worker.monitor(list(store.monitor_jobs())[0])
        assert gh.pulls[12]["merged"] is True
        assert "in-beta" not in gh.labels
        assert gh.issue_data["state"] == "closed"
        assert list(store.monitor_jobs()) == []
        assert store.next_job(eligible=worker.eligible) is None
