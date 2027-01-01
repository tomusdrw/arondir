"""End-to-end tests for autoresearch workflow, verification, PR publishing, and monitoring."""

from datetime import UTC, datetime, timedelta
import inspect
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from arondir import autoresearch_store, autoresearch_validation
from arondir.coordination import Store
from arondir.harness import HarnessError
from arondir.pi_harness import PiHarness, PiRunResult
from arondir.targetgit import TargetGit
from arondir.workflow import Workflow, WorkflowError


def _git(directory: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


def _work_commit(work: Path, relpath: str, content: str, message: str) -> str:
    target = work / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(work, "add", "--all", "--", ".")
    _git(work, "-c", "user.name=Arondir", "-c", "user.email=arondir@example.invalid", "commit", "-m", message)
    return _git(work, "rev-parse", "HEAD")


def _write_log(work: Path, rows: list[dict], *, name="latency", unit="ms") -> None:
    auto = work / ".auto"
    auto.mkdir(parents=True, exist_ok=True)
    header = {"type": "config", "metricName": name, "metricUnit": unit}
    lines = [json.dumps(row) for row in [header, *rows]]
    (auto / "log.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _baseline(work):
    return {"status": "keep", "metric": 1000, "commit": _git(work, "rev-list", "--max-parents=0", "HEAD")}


def _freeze_for_restart(job, work, start, *, name="latency", unit="ms", direction="lower"):
    script = "#!/bin/bash\n./bench.sh\n"
    (work / ".auto/measure.sh").write_text(script)
    job.local["baseline_commit"] = _baseline(work)["commit"]
    job.local["benchmark"] = {
        "start": start, "request": autoresearch_validation._identity(job),
        "metric": {"name": name, "unit": unit, "direction": direction},
        "scripts": {"measure.sh": script}, "inputs": [], "targets": ["app.py"], "preflight": 1000,
        "problem": "Parsing takes too long.", "method": "Time the fixed parser workload.",
    }


class _LocalTarget(TargetGit):
    def git(self, *args, cwd=None, soft=False, **kwargs):
        if cwd is None:
            args = [str(self._local_remote) if arg == self.remote else arg for arg in args]
            return super().git("-c", "protocol.file.allow=always", *args, cwd=cwd, soft=soft, **kwargs)
        return super().git(*args, cwd=cwd, soft=soft, **kwargs)


class _FakeGitHub:
    def __init__(self, remote: Path, owner: str = "worker", *, crash_after_create: bool = False):
        self.remote = remote
        self.owner = owner
        self.crash_after_create = crash_after_create
        self.pulls: list[dict] = []
        self.create_payloads: list[dict] = []
        self.create_calls = 0
        self.merged_at: str | None = None
        self.pr_state: str = "open"
        self.review_comments_list: list[dict] = []
        self.comments_list: list[dict] = []
        self.reviews_list: list[dict] = []
        self.comment_calls: list[dict] = []
        self.reply_calls = 0

    def login(self):
        return self.owner

    def repository(self, repo):
        return {"default_branch": "main", "visibility": "public", "private": False}

    def open_pull(self, repo, branch, base):
        for pull in self.pulls:
            if pull["head"]["ref"] == branch and pull["base"]["ref"] == base:
                return pull
        return None

    def create_pull(self, repo, payload):
        self.create_calls += 1
        self.create_payloads.append(payload)
        branch = payload["head"]
        base = payload["base"]
        number = len(self.pulls) + 1
        pull = {
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "number": number,
            "state": self.pr_state,
            "title": payload["title"],
            "body": payload["body"],
            "user": {"login": self.owner},
            "head": {
                "ref": branch,
                "sha": _git(self.remote, "rev-parse", f"refs/heads/{branch}"),
                "repo": {"full_name": repo},
            },
            "base": {
                "ref": base,
                "sha": _git(self.remote, "rev-parse", f"refs/heads/{base}"),
                "repo": {"full_name": repo},
            },
        }
        self.pulls.append(pull)
        if self.crash_after_create:
            self.crash_after_create = False
            raise ConnectionError("connection lost after create_pull reached GitHub")
        return pull

    def pull(self, repo, number):
        pull = dict(self.pulls[number - 1])
        pull["state"] = self.pr_state
        pull["head"] = {
            **pull["head"],
            "sha": _git(self.remote, "rev-parse", f"refs/heads/{pull['head']['ref']}"),
        }
        if self.merged_at:
            pull["merged_at"] = self.merged_at
        return pull

    def review_comments(self, repo, number):
        return list(self.review_comments_list)

    def comments(self, repo, number):
        return list(self.comments_list)

    def comment(self, repo, number, body):
        entry = {"id": 9000 + len(self.comment_calls), "user": {"login": self.owner}, "body": body}
        self.comment_calls.append(entry)
        self.comments_list.append(entry)
        return entry

    def reviews(self, repo, number):
        return list(self.reviews_list)

    def review_threads(self, repo, number):
        return []

    def checks(self, repo, sha):
        return []

    def decision(self, repo, number):
        return {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}

    def required_checks(self, repo, number):
        return []

    def reply(self, *args, **kwargs):
        self.reply_calls += 1
        raise AssertionError("unexpected review reply")


class _FakeHarness:
    def __init__(self, *, fail_check: bool = False):
        self.fail_check = fail_check
        self.checked: list[tuple[Path, str]] = []
        self.ask_calls = []
        self.measured = []
        self.name = "latency"

    def reason(self, stage, instructions, data):
        assert stage == "research_goal"
        assert set(data) == {"goal"}
        return {"outcome": "Measure the user-visible result.", "shorter_wait": False}

    def ask(self, stage, checkout, prompt, *, runtime=None):
        if stage == "discovering_checks":
            return '{"checks": []}'
        self.ask_calls.append(stage)
        if stage == "repairing":
            assert "Latest failure" in prompt
            return "I could not find a safe change."
        if stage == "benchmark_setup":
            auto = checkout / ".auto"
            auto.mkdir(exist_ok=True)
            if not (auto / "measure.sh").exists():
                (auto / "measure.sh").write_text("#!/bin/bash\n./bench.sh\n")
            return "Prepared the parser workload."
        if stage == "benchmark_review":
            request = json.loads(prompt.splitlines()[-3])
            self.name = request["metric_name"] or "latency"
            return json.dumps({
                "approved": True, "name": self.name, "unit": request["metric_unit"] or "ms",
                "direction": request["metric_direction"] or "lower", "inputs": [], "targets": ["app.py"],
                "problem": "Parsing takes too long.", "method": "Time the fixed parser workload.",
            })
        assert stage == "research_review"
        assert "diff --git a/app.py b/app.py" in prompt
        assert "dirty_partial_edit" not in prompt
        return json.dumps({"approved": True, "change": "Use the faster implementation in app.py."})

    def measure(self, checkout, runtime, scripts):
        content = (checkout / "app.py").read_text()
        self.measured.append((content, (scripts / "measure.sh").read_text()))
        assert not (checkout / "dirty.tmp").exists()
        before, after = {"throughput": (100, 250), "parse_ms": (200, 120),
                         "lookup_ms": (100, 60)}.get(self.name, (1000, 720))
        return f"METRIC {self.name}={before if 'baseline' in content else after}\n"

    def check(self, checkout: Path, command: str) -> str:
        self.checked.append((checkout, command))
        assert not (checkout / ".git").exists(), "verification checkout must not expose .git"
        assert not (checkout / ".auto").exists(), "verification checkout must not expose .auto"
        assert not (checkout / ".pi-session").exists(), "verification checkout must not expose .pi*"
        assert not (checkout / "dirty.tmp").exists(), "verification checkout must not include dirty work"
        if self.fail_check:
            raise HarnessError("Sandbox verification exited with status 1\nassertion failed in check")
        proc = subprocess.run(["/bin/bash", "-c", command], cwd=checkout, capture_output=True, text=True)
        if proc.returncode != 0:
            raise HarnessError(f"Sandbox verification exited with status {proc.returncode}\n{proc.stderr or proc.stdout}")
        return proc.stdout


class _FakePiHarness:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def run(
        self,
        checkout: Path,
        prompt: str,
        *,
        max_iterations: int,
        max_minutes: int,
        runtime=None,
        on_progress=None,
        is_cancelled=None,
        deadline_seconds=None,
        default_direction=None,
        frozen_scripts=None,
    ) -> PiRunResult:
        assert frozen_scripts and (checkout / ".auto/measure.sh").read_text() == frozen_scripts["measure.sh"]
        self.calls.append(
            {
                "checkout": checkout,
                "prompt": prompt,
                "max_iterations": max_iterations,
                "max_minutes": max_minutes,
                "runtime": runtime,
                "deadline_seconds": deadline_seconds,
                "default_direction": default_direction,
            }
        )
        kwargs = {
            "max_iterations": max_iterations,
            "max_minutes": max_minutes,
            "runtime": runtime,
            "on_progress": on_progress,
            "is_cancelled": is_cancelled,
        }
        params = inspect.signature(self.handler).parameters
        if "default_direction" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            kwargs["default_direction"] = default_direction
        return self.handler(checkout, prompt, **kwargs)


def _setup_remote(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    source = tmp_path / "seed"
    source.mkdir(parents=True, exist_ok=True)
    _git(source, "init", "-b", "main")
    for rel, content in (files or {"app.py": "def run():\n    return 'baseline'\n"}).items():
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(source, "add", "--all")
    _git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Initial")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(source), str(remote))
    return remote


def _make_config(data_dir: Path, *, checks: dict | None = None, autoresearch: dict | None = None) -> dict:
    cfg = {
        "owner": "worker",
        "allowed_repos": ["example/*"],
        "data_dir": str(data_dir),
        "specs_url": "",
        "auto_prepare": True,
        "checks": checks if checks is not None else {},
        "autoresearch": {
            "enabled": True,
            "default_max_iterations": 25,
            "max_iterations_limit": 100,
            "default_max_minutes": 60,
            "max_minutes_limit": 480,
            "default_open_pr": True,
            **(autoresearch or {}),
        },
    }
    return cfg


def _enqueue_and_claim(config: dict, payload: dict) -> tuple[Store, object, str]:
    data_dir = Path(config["data_dir"])
    meta = {
        "allowed_repos": config["allowed_repos"],
        **config["autoresearch"],
    }
    enqueued = autoresearch_store.enqueue_job(data_dir / "inbox", payload, meta)
    store = Store(config, lambda *a, **kw: None)
    job = store.claim_inbox_job(enqueued["job_id"])
    assert job is not None
    return store, job, enqueued["job_id"]


def _make_workflow(config: dict, remote: Path, github: _FakeGitHub, harness: _FakeHarness, pi_harness, events: list):
    def emit(event, **fields):
        events.append((event, fields))

    emit.run_id = "run-" + "a" * 28

    def git_factory(root, repo, owner, timeout):
        target = _LocalTarget(root, repo, owner, timeout, emit=emit)
        target._local_remote = remote
        return target

    return Workflow(config, harness, emit, github=github, git_factory=git_factory, pi_harness=pi_harness)


def test_autoresearch_happy_path_verifies_and_opens_privacy_safe_pr(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(
        data_dir,
        checks={"example/project": ["grep -q 'optimized_v2' app.py # secret-check-flag"]},
    )
    private_line = (
        "This confidential internal optimization guideline explains our proprietary customer benchmark targets and "
        "should never appear in public GitHub descriptions."
    )
    assert len(private_line) >= 70 and len(private_line.split()) >= 10

    store, job, job_id = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": f"Optimize app runtime.\n{private_line}",
            "metric_name": "test_ms",
            "metric_unit": "ms",
            "metric_direction": "lower",
            "max_iterations": 20,
            "max_minutes": 45,
            "measure_cmd": "pytest --benchmark-only",
        },
    )

    progress_states = []

    def pi_run(checkout, prompt, *, max_iterations, max_minutes, runtime, on_progress, is_cancelled):
        assert max_iterations == 20
        assert max_minutes == 45
        assert "pytest --benchmark-only" in prompt
        assert "test_ms" in prompt
        assert (checkout / ".git").is_dir()
        assert ".auto/" in (checkout / ".git" / "info" / "exclude").read_text(encoding="utf-8")

        sha1 = _git(checkout, "rev-parse", "HEAD")
        rows = [{"status": "keep", "metric": 1000, "commit": sha1, "description": "Baseline pass", "duration_ms": 120}]
        _write_log(checkout, rows, name="test_ms")
        if on_progress:
            on_progress(autoresearch_store.parse_experiment_log(checkout))
            snap = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
            progress_states.append(snap["status"])

        sha2 = _work_commit(checkout, "app.py", "def run():\n    return 'optimized_v2'\n", "exp 2")
        rows.append({"status": "keep", "metric": 720, "commit": sha2, "description": "Cache compiled regexes", "duration_ms": 85})
        _write_log(checkout, rows, name="test_ms")
        if on_progress:
            on_progress(autoresearch_store.parse_experiment_log(checkout))

        # Leave a dirty file and .pi-session scratch directory in work/.
        (checkout / "dirty.tmp").write_text("uncommitted scratch\n", encoding="utf-8")
        (checkout / "app.py").write_text("def run():\n    return 'dirty_partial_edit'\n", encoding="utf-8")
        pi_dir = checkout / ".pi-session"
        pi_dir.mkdir(exist_ok=True)
        (pi_dir / "session.json").write_text("{}\n", encoding="utf-8")

        parsed = autoresearch_store.parse_experiment_log(checkout)
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha2, log=parsed)

    github = _FakeGitHub(remote)
    harness = _FakeHarness()
    pi = _FakePiHarness(pi_run)
    events: list = []
    workflow = _make_workflow(config, remote, github, harness, pi, events)

    assert workflow.eligible(job) is True
    workflow.run(job)

    assert progress_states == ["researching"]
    assert len(pi.calls) == 1
    assert len(harness.checked) == 1
    assert harness.ask_calls == ["benchmark_review", "research_review"]
    assert len(harness.measured) == 7
    assert {script for _, script in harness.measured} == {"#!/bin/bash\npytest --benchmark-only\n"}

    expected_branch = f"arondir/autoresearch-{job_id[:12]}"
    pushed_sha = _git(remote, "rev-parse", f"refs/heads/{expected_branch}")
    tree_files = _git(remote, "ls-tree", "-r", "--name-only", pushed_sha).splitlines()
    assert "app.py" in tree_files
    assert not any(f.startswith(".auto") or f.startswith(".pi") or f == "dirty.tmp" for f in tree_files)
    assert _git(remote, "show", f"{pushed_sha}:app.py") == "def run():\n    return 'optimized_v2'"

    assert len(github.create_payloads) == 1
    pr_payload = github.create_payloads[0]
    assert pr_payload["head"] == expected_branch
    assert pr_payload["base"] == "main"
    assert "-28.0%" in pr_payload["body"]
    assert "1000" in pr_payload["body"] and "720" in pr_payload["body"]
    assert "Baseline pass" not in pr_payload["body"] and "Cache compiled regexes" not in pr_payload["body"]
    assert "Parsing takes too long." in pr_payload["body"]
    assert "Time the fixed parser workload." in pr_payload["body"]
    assert "Changed paths: `app.py`" in pr_payload["body"]
    assert "Passed locally in the offline sandbox: custom project check." in pr_payload["body"]
    assert "secret-check-flag" not in pr_payload["body"]
    assert private_line not in pr_payload["body"]
    assert private_line not in pr_payload["title"]

    assert job.meta["implementation_status"] == "pr_open"
    assert job.meta["implementation_pr"] == f"https://github.com/example/project/pull/1"

    state = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
    assert state is not None
    assert state["job_id"] == job_id
    assert state["repo"] == "example/project"
    assert state["base_branch"] == "main"
    assert state["status"] == "pr_open"
    assert state["stop_reason"] == "completed"
    assert state["started_at"] and state["finished_at"]
    assert state["iterations_completed"] == 2
    assert state["max_iterations"] == 20
    assert state["max_minutes"] == 45
    assert state["metric"]["name"] == "test_ms"
    assert state["metric"]["baseline"] == 1000.0
    assert state["metric"]["best"] == 720.0
    assert state["metric"]["delta_pct"] == -28.0
    assert state["kept_count"] == 2
    assert state["discarded_count"] == 0
    assert state["crashed_count"] == 0
    assert len(state["experiments"]) == 2
    assert state["branch"] == expected_branch
    assert state["head"] == pushed_sha
    assert state["pr_url"] == "https://github.com/example/project/pull/1"
    assert state["verification_summary"] == "Passed locally in the offline sandbox: custom project check."
    assert state["run_id"] == "run-" + "a" * 28

    # Private experiment descriptions are never part of the diff-based PR.
    _, leaky_desc_job, leaky_desc_id = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": f"Optimize.\n{private_line}"},
    )

    def pi_leaky_desc(checkout, prompt, **_):
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'optimized_v2'\n", "exp")
        rows = [{"status": "keep", "metric": 100, "commit": sha, "description": private_line}]
        _write_log(checkout, [_baseline(checkout), *rows])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha, log=autoresearch_store.parse_experiment_log(checkout))

    github_leaky = _FakeGitHub(remote)
    wf_leaky = _make_workflow(config, remote, github_leaky, _FakeHarness(), _FakePiHarness(pi_leaky_desc), [])
    wf_leaky.run(leaky_desc_job)
    assert github_leaky.create_calls == 1
    assert private_line not in github_leaky.create_payloads[0]["body"]
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", leaky_desc_id)["status"] == "pr_open"

    _, leaky_title_job, _ = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": f"Optimize.\n{private_line}",
            "public_title": "Leak token ghp_1234567890abcdef",
        },
    )
    github_title = _FakeGitHub(remote)
    wf_title = _make_workflow(config, remote, github_title, _FakeHarness(), _FakePiHarness(pi_run), [])
    with pytest.raises(WorkflowError):
        wf_title.run(leaky_title_job)
    assert github_title.create_calls == 0

    _, leaky_home_job, _ = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": f"Optimize.\n{private_line}",
            "public_title": "Optimized /home/alice/secret-workspace path",
        },
    )
    github_home = _FakeGitHub(remote)
    wf_home = _make_workflow(config, remote, github_home, _FakeHarness(), _FakePiHarness(pi_run), [])
    with pytest.raises(WorkflowError):
        wf_home.run(leaky_home_job)
    assert github_home.create_calls == 0

    _, leaky_prose_title_job, _ = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": f"Optimize.\n{private_line}",
            "public_title": private_line,
        },
    )
    github_prose = _FakeGitHub(remote)
    wf_prose = _make_workflow(config, remote, github_prose, _FakeHarness(), _FakePiHarness(pi_run), [])
    with pytest.raises(WorkflowError):
        wf_prose.run(leaky_prose_title_job)
    assert github_prose.create_calls == 0

    # Diff containing >=70-char private prose or token is rejected before verification/push/PR.
    _, leaky_diff_job, leaky_diff_id = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": f"Optimize.\n{private_line}"},
    )

    def pi_leaky_diff(checkout, prompt, **_):
        sha = _work_commit(checkout, "app.py", f"# {private_line}\ndef run():\n    return 'optimized_v2'\n", "exp")
        _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 100, "commit": sha, "description": "Clean description"}])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha, log=autoresearch_store.parse_experiment_log(checkout))

    github_diff = _FakeGitHub(remote)
    harness_diff = _FakeHarness()
    wf_diff = _make_workflow(config, remote, github_diff, harness_diff, _FakePiHarness(pi_leaky_diff), [])
    with pytest.raises(WorkflowError):
        wf_diff.run(leaky_diff_job)
    assert github_diff.create_calls == 0
    assert len(harness_diff.checked) == 0
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", leaky_diff_id)["status"] == "failed"

    # Explicit privacy-safe public_title overrides generated title while preserving independent measurements.
    _, titled_job, _ = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": f"Optimize.\n{private_line}",
            "public_title": "Speed up app runtime path",
            "metric_name": "test_ms",
            "max_iterations": 20,
            "max_minutes": 45,
            "measure_cmd": "pytest --benchmark-only",
        },
    )
    github_titled = _FakeGitHub(remote)
    wf_titled = _make_workflow(config, remote, github_titled, _FakeHarness(), _FakePiHarness(pi_run), [])
    wf_titled.run(titled_job)
    assert github_titled.create_payloads[0]["title"] == "Speed up app runtime path"
    assert "-28.0%" in github_titled.create_payloads[0]["body"]
    assert "Candidate samples" in github_titled.create_payloads[0]["body"]
    assert "Passed locally in the offline sandbox: custom project check." in github_titled.create_payloads[0]["body"]


def test_autoresearch_fail_fast_when_open_pr_without_checks_and_checks_cmd_fallback(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={})

    # 1. open_pr=True with no [checks], no pnpm, and no checks_cmd fails fast BEFORE PiHarness.run().
    _, job_no_checks, id_no_checks = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Optimize without checks", "open_pr": True},
    )
    pi_should_not_run = _FakePiHarness(lambda *a, **kw: pytest.fail("PiHarness must not run when checks missing"))
    github = _FakeGitHub(remote)
    wf = _make_workflow(config, remote, github, _FakeHarness(), pi_should_not_run, [])
    with pytest.raises(WorkflowError):
        wf.run(job_no_checks)
    assert len(pi_should_not_run.calls) == 0
    assert not job_no_checks.local.get("pi_started")
    assert job_no_checks.meta["status"] == "failed"
    state_no_checks = autoresearch_store.read_state(data_dir / "autoresearch-state", id_no_checks)
    assert state_no_checks["status"] == "failed"
    assert state_no_checks["stop_reason"] == "missing_checks"

    # 2. open_pr=True with checks_cmd fallback runs PiHarness, then runs checks_cmd before opening PR.
    _, job_cmd, id_cmd = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": "Optimize with checks_cmd",
            "open_pr": True,
            "checks_cmd": "grep -q fast_mode app.py",
        },
    )

    def pi_keep_fast(checkout, prompt, **_):
        assert "grep -q fast_mode app.py" in prompt
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'fast_mode'\n", "enable fast_mode")
        _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 50, "commit": sha, "description": "Enable fast_mode"}])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha, log=autoresearch_store.parse_experiment_log(checkout))

    harness_cmd = _FakeHarness()
    wf_cmd = _make_workflow(config, remote, github, harness_cmd, _FakePiHarness(pi_keep_fast), [])
    wf_cmd.run(job_cmd)
    assert len(harness_cmd.checked) == 1
    assert harness_cmd.checked[0][1] == "grep -q fast_mode app.py"
    assert len(github.create_payloads) == 1
    assert "Passed locally in the offline sandbox: custom project check." in github.create_payloads[0]["body"]
    assert "Enable fast_mode" not in github.create_payloads[0]["body"]
    assert "grep -q fast_mode" not in github.create_payloads[0]["body"]
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", id_cmd)["status"] == "pr_open"

    # 3. open_pr=False with no [checks] runs PiHarness, completes with completed_no_pr, opens 0 PRs.
    _, job_no_pr, id_no_pr = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Explore without PR", "open_pr": False},
    )

    def pi_keep_explore(checkout, prompt, **_):
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'fast_mode'\n", "explore")
        _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 50, "commit": sha, "description": "Explore"}])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha, log=autoresearch_store.parse_experiment_log(checkout))

    github_no_pr = _FakeGitHub(remote)
    harness_no_pr = _FakeHarness()
    wf_no_pr = _make_workflow(config, remote, github_no_pr, harness_no_pr, _FakePiHarness(pi_keep_explore), [])
    wf_no_pr.run(job_no_pr)
    assert len(harness_no_pr.checked) == 0
    assert github_no_pr.create_calls == 0
    assert job_no_pr.meta["status"] == "completed"
    assert "branch" not in job_no_pr.local
    state_no_pr = autoresearch_store.read_state(data_dir / "autoresearch-state", id_no_pr)
    assert state_no_pr["status"] == "completed"
    assert state_no_pr["stop_reason"] == "completed_no_pr"
    assert state_no_pr["branch"] is None
    assert state_no_pr["pr_url"] is None


def test_autoresearch_zero_improvements_and_cancelled_do_not_open_pr(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["true"]})

    # 1. Zero kept commits -> completed (no_improvement), no PR.
    _, job_zero, id_zero = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Try infeasible optimization"},
    )

    def pi_zero(checkout, prompt, **_):
        _write_log(
            checkout,
            [
                {"status": "discard", "metric": 1200, "description": "Slower approach"},
                {"status": "crash", "description": "Segmentation fault"},
            ],
        )
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=None, log=autoresearch_store.parse_experiment_log(checkout))

    github_zero = _FakeGitHub(remote)
    wf_zero = _make_workflow(config, remote, github_zero, _FakeHarness(), _FakePiHarness(pi_zero), [])
    wf_zero.run(job_zero)
    assert github_zero.create_calls == 0
    assert job_zero.meta["status"] == "completed"
    state_zero = autoresearch_store.read_state(data_dir / "autoresearch-state", id_zero)
    assert state_zero["status"] == "completed"
    assert state_zero["stop_reason"] == "no_improvement"
    assert state_zero["kept_count"] == 0
    assert state_zero["discarded_count"] == 1
    assert state_zero["crashed_count"] == 1

    # 2. Cancelled (even with kept commits) -> cancelled, preserves experiments, opens no PR.
    _, job_cancel, id_cancel = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Cancellable optimization"},
    )

    def pi_cancelled(checkout, prompt, *, is_cancelled, **_):
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'better'\n", "kept before cancel")
        _write_log(checkout, [{"status": "keep", "metric": 400, "commit": sha, "description": "Kept before cancel"}])
        autoresearch_store.request_cancel(data_dir / "inbox", id_cancel)
        assert is_cancelled() is True
        return PiRunResult(
            stop_reason="cancelled",
            exit_status=0,
            best_commit=sha,
            log=autoresearch_store.parse_experiment_log(checkout),
        )

    github_cancel = _FakeGitHub(remote)
    wf_cancel = _make_workflow(config, remote, github_cancel, _FakeHarness(), _FakePiHarness(pi_cancelled), [])
    wf_cancel.run(job_cancel)
    assert github_cancel.create_calls == 0
    assert job_cancel.meta["status"] == "cancelled"
    assert job_cancel.meta["implementation_status"] == "cancelled"
    state_cancel = autoresearch_store.read_state(data_dir / "autoresearch-state", id_cancel)
    assert state_cancel["status"] == "cancelled"
    assert state_cancel["stop_reason"] == "cancelled"
    assert state_cancel["kept_count"] == 1
    assert len(state_cancel["experiments"]) == 1
    assert state_cancel["pr_url"] is None


def test_autoresearch_verification_failure_is_terminal_failed(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["false"]})
    store, job, job_id = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Optimization breaking tests"},
    )

    def pi_keep(checkout, prompt, **_):
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'broken'\n", "keep broken")
        _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 10, "commit": sha, "description": "Fast but broken"}])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha, log=autoresearch_store.parse_experiment_log(checkout))

    github = _FakeGitHub(remote)
    harness = _FakeHarness(fail_check=True)
    wf = _make_workflow(config, remote, github, harness, _FakePiHarness(pi_keep), [])
    wf.run(job)

    assert len(harness.checked) == 1
    assert harness.ask_calls.count("repairing") == 1
    assert github.create_calls == 0
    assert job.meta["status"] == "failed"
    assert job.meta["implementation_status"] == "failed"
    assert job.technical_failure is None
    assert store._is_terminal(job) is True
    assert store.next_job() is None

    state = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
    assert state["status"] == "failed"
    assert state["stop_reason"] == "verification_failed"
    assert state["pr_url"] is None


def test_autoresearch_finalize_on_restart_and_pr_recovery(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["grep -q 'kept_winner' app.py"]})

    config["autoresearch"]["resume_on_restart"] = False
    # 1. Restart mid-run with pi_started=True, a kept commit, and a dirty file -> finalizes without re-running Pi.
    _, job_resume, id_resume = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Interrupted optimization with kept commit"},
    )
    target = _LocalTarget(data_dir / "targets" / job_resume.key, "example/project", "worker")
    target._local_remote = remote
    base_sha = target.fetch_branch("main")
    work = target.prepare(base_sha, fresh=True)
    target.init_disposable_git()
    kept_sha = _work_commit(work, "app.py", "def run():\n    return 'kept_winner'\n", "kept")
    _write_log(work, [_baseline(work), {"status": "keep", "metric": 350, "commit": kept_sha, "description": "Winning kernel"}])
    (work / "dirty.tmp").write_text("leftover mid-iteration edit\n", encoding="utf-8")
    (work / "app.py").write_text("def run():\n    return 'dirty_edit'\n", encoding="utf-8")
    job_resume.local.update(pi_started=True, base="main", start=base_sha)
    _freeze_for_restart(job_resume, work, base_sha)
    job_resume.save_local()

    pi_never = _FakePiHarness(lambda *a, **kw: pytest.fail("PiHarness must not run on restart recovery"))
    github_resume = _FakeGitHub(remote)
    wf_resume = _make_workflow(config, remote, github_resume, _FakeHarness(), pi_never, [])
    wf_resume.run(job_resume)

    assert len(pi_never.calls) == 0
    assert github_resume.create_calls == 1
    expected_branch = f"arondir/autoresearch-{id_resume[:12]}"
    pushed_sha = _git(remote, "rev-parse", f"refs/heads/{expected_branch}")
    assert _git(remote, "show", f"{pushed_sha}:app.py") == "def run():\n    return 'kept_winner'"
    state_resume = autoresearch_store.read_state(data_dir / "autoresearch-state", id_resume)
    assert state_resume["status"] == "pr_open"
    assert state_resume["stop_reason"] == "interrupted_finalized"
    assert state_resume["pr_url"] == "https://github.com/example/project/pull/1"

    # 2. Restart with pi_started=True and zero kept commits -> terminal failed (interrupted).
    store_fail, job_fail, id_fail = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Interrupted before any keep"},
    )
    target_fail = _LocalTarget(data_dir / "targets" / job_fail.key, "example/project", "worker")
    target_fail._local_remote = remote
    base_sha2 = target_fail.fetch_branch("main")
    work_fail = target_fail.prepare(base_sha2, fresh=True)
    target_fail.init_disposable_git()
    _write_log(work_fail, [{"status": "discard", "metric": 999, "description": "No improvement"}])
    job_fail.local.update(pi_started=True, base="main", start=base_sha2)
    job_fail.save_local()

    wf_fail = _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), pi_never, [])
    wf_fail.run(job_fail)
    assert job_fail.meta["status"] == "failed"
    assert job_fail.meta["implementation_status"] == "failed"
    assert store_fail._is_terminal(job_fail) is True
    state_fail = autoresearch_store.read_state(data_dir / "autoresearch-state", id_fail)
    assert state_fail["status"] == "failed"
    assert state_fail["stop_reason"] == "interrupted"

    # 2b. Restart with pi_started=True, terminal pi_stop_reason (completed/max_iterations/timeout), and no keep -> completed (no_improvement).
    for reason in ("completed", "max_iterations", "timeout"):
        store_noimp, job_noimp, id_noimp = _enqueue_and_claim(
            config,
            {"repo": "example/project", "goal": f"Clean finish with no improvement ({reason})"},
        )
        target_noimp = _LocalTarget(data_dir / "targets" / job_noimp.key, "example/project", "worker")
        target_noimp._local_remote = remote
        base_noimp = target_noimp.fetch_branch("main")
        work_noimp = target_noimp.prepare(base_noimp, fresh=True)
        target_noimp.init_disposable_git()
        _write_log(work_noimp, [{"status": "discard", "metric": 999, "description": "No improvement"}])
        job_noimp.local.update(pi_started=True, pi_stop_reason=reason, base="main", start=base_noimp)
        job_noimp.save_local()

        wf_noimp = _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), pi_never, [])
        wf_noimp.run(job_noimp)
        assert job_noimp.meta["status"] == "completed"
        assert job_noimp.meta["implementation_status"] == "completed"
        assert store_noimp._is_terminal(job_noimp) is True
        state_noimp = autoresearch_store.read_state(data_dir / "autoresearch-state", id_noimp)
        assert state_noimp["status"] == "completed"
        assert state_noimp["stop_reason"] == "no_improvement"

    # 3. Crash immediately after create_pull -> second run adopts PR cleanly without duplicate create_pull.
    _, job_pr_crash, id_pr_crash = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Recover PR creation crash"},
    )

    def pi_for_crash(checkout, prompt, **_):
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'kept_winner'\n", "kept")
        _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 250, "commit": sha, "description": "Adopt PR test"}])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha, log=autoresearch_store.parse_experiment_log(checkout))

    github_crash = _FakeGitHub(remote, crash_after_create=True)
    harness_crash = _FakeHarness()
    pi_crash = _FakePiHarness(pi_for_crash)
    wf_crash = _make_workflow(config, remote, github_crash, harness_crash, pi_crash, [])

    with pytest.raises(ConnectionError):
        wf_crash.run(job_pr_crash)

    assert job_pr_crash.local["pending"]["kind"] == "pull"
    assert job_pr_crash.local.get("head")
    assert github_crash.create_calls == 1
    assert len(github_crash.pulls) == 1

    # Second run recovers PR without re-running Pi, verification, or create_pull.
    wf_crash2 = _make_workflow(config, remote, github_crash, harness_crash, pi_crash, [])
    wf_crash2.run(job_pr_crash)
    assert len(pi_crash.calls) == 1
    assert len(harness_crash.checked) == 1
    assert github_crash.create_calls == 1
    assert job_pr_crash.meta["implementation_pr"] == "https://github.com/example/project/pull/1"
    assert job_pr_crash.meta["implementation_status"] == "pr_open"
    assert "pending" not in job_pr_crash.local
    state_crash = autoresearch_store.read_state(data_dir / "autoresearch-state", id_pr_crash)
    assert state_crash["status"] == "pr_open"
    assert state_crash["pr_url"] == "https://github.com/example/project/pull/1"


def test_autoresearch_monitor_ignores_untrusted_feedback_and_tracks_merge_and_close(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["grep -q 'optimized' app.py"]})

    # Setup two jobs that open PRs.
    store, job_merge, id_merge = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Merge monitor"})
    _, job_close, id_close = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Close monitor"})

    def pi_keep(checkout, prompt, **_):
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'optimized'\n", "kept")
        _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 500, "commit": sha, "description": "Optimize"}])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha, log=autoresearch_store.parse_experiment_log(checkout))

    github = _FakeGitHub(remote)
    harness = _FakeHarness()
    pi = _FakePiHarness(pi_keep)
    wf = _make_workflow(config, remote, github, harness, pi, [])
    wf.run(job_merge)
    wf.run(job_close)
    before_monitoring = list(harness.ask_calls)
    research_run = wf.emit.run_id
    wf.emit.run_id = "b" * 32

    # Feedback without a trusted association never reaches the coding agent.
    github.review_comments_list = [{"id": 10, "body": "Please rename variable", "user": {"login": "reviewer"}}]
    github.reviews_list = [{"id": 20, "state": "CHANGES_REQUESTED", "user": {"login": "reviewer"}}]
    wf.monitor(job_merge)
    wf.run(job_merge)  # run() with implementation_pr set also delegates to monitor
    assert job_merge.meta["implementation_status"] == "pr_open"
    assert job_merge.meta["status"] == "in_progress"
    assert harness.ask_calls == before_monitoring
    assert github.reply_calls == 0
    assert len(pi.calls) == 2
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", id_merge)["status"] == "pr_open"

    # Merged PR transitions to completed/merged and updates state snapshot.
    github.merged_at = "2026-12-11T12:00:00Z"
    wf.monitor(job_merge)
    assert job_merge.meta["status"] == "completed"
    assert job_merge.meta["implementation_status"] == "merged"
    assert job_merge.meta["merged_at"] == "2026-12-11T12:00:00Z"
    assert store._is_terminal(job_merge) is True
    state_merge = autoresearch_store.read_state(data_dir / "autoresearch-state", id_merge)
    assert state_merge["status"] == "completed"
    assert state_merge["run_id"] == research_run  # PR polling must not hide the Pi session.

    # Closed unmerged PR is accepted as terminal (completed/pr_closed) and
    # asks for a reason once; the state snapshot keeps its blocked status.
    github.merged_at = None
    github.pr_state = "closed"
    wf.monitor(job_close)
    assert job_close.meta["status"] == "completed"
    assert job_close.meta["implementation_status"] == "pr_closed"
    assert job_close.meta.get("blocker") is None
    assert store._is_terminal(job_close) is True
    assert store._monitorable(job_close) is False
    assert len(github.comment_calls) == 1
    state_close = autoresearch_store.read_state(data_dir / "autoresearch-state", id_close)
    assert state_close["status"] == "blocked"
    # A repeat pass must not post the feedback request again.
    wf.monitor(job_close)
    assert len(github.comment_calls) == 1


def test_autoresearch_monitor_preserves_blocked_snapshot_status(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir)
    store, job, job_id = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Blocked monitor"})
    github = _FakeGitHub(remote)
    wf = _make_workflow(config, remote, github, _FakeHarness(), _FakePiHarness(lambda *a, **k: None), [])
    job.update(
        implementation_pr="https://github.com/example/project/pull/1",
        implementation_status="blocked",
        status="in_progress",
    )
    wf._maintain = lambda _job: None  # A pass that leaves the job blocked.
    wf._monitor_autoresearch_pr(job)
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)["status"] == "blocked"


def test_autoresearch_eligible_clamping_pnpm_no_pr_and_error_stop(tmp_path, monkeypatch):
    remote = _setup_remote(
        tmp_path,
        files={
            "package.json": '{"packageManager":"pnpm@10.9.0","scripts":{}}',
            ".node-version": "24",
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            "app.py": "def run():\n    return 'baseline'\n",
        },
    )
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={})
    runtime = tmp_path / "prepared-runtime"
    runtime.mkdir()
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: runtime)

    store, job, job_id = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Explore pnpm project", "open_pr": False},
    )
    # Simulate stale/unclamped metadata exceeding config limits.
    job.meta["max_iterations"] = 999
    job.meta["max_minutes"] = 9999

    def pi_error(checkout, prompt, *, max_iterations, max_minutes, runtime: Path | None, **_):
        assert max_iterations == 100
        assert max_minutes == 480
        assert runtime == tmp_path / "prepared-runtime"
        _write_log(checkout, [{"status": "crash", "description": "Benchmark crashed"}])
        return PiRunResult(
            stop_reason="error",
            exit_status=1,
            best_commit=None,
            log=autoresearch_store.parse_experiment_log(checkout),
            error_detail="Pi model retry failed",
        )

    class _PnpmHarness(_FakeHarness):
        def project_checks(self, checkout, selected, commands, on_check):
            assert selected == runtime
            assert commands == ()

    github = _FakeGitHub(remote)
    wf = _make_workflow(config, remote, github, _PnpmHarness(), _FakePiHarness(pi_error), [])
    assert wf.eligible(job) is True
    disabled_wf = _make_workflow(
        {**config, "autoresearch": {**config["autoresearch"], "enabled": False}},
        remote,
        github,
        _PnpmHarness(),
        _FakePiHarness(pi_error),
        [],
    )
    assert disabled_wf.eligible(job) is False

    wf.run(job)
    assert github.create_calls == 0
    assert job.meta["status"] == "failed"
    assert job.meta["implementation_status"] == "failed"
    assert store._is_terminal(job) is True
    state = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
    assert state["status"] == "failed"
    assert state["stop_reason"] == "error"
    assert state["max_iterations"] == 100
    assert state["max_minutes"] == 480
    assert state["setup_count"] == 1 and state["crashed_count"] == 0

    # Lazy PiHarness construction when pi_harness=None is omitted.
    lazy_wf = Workflow(config, _PnpmHarness(), lambda *a, **kw: None, github=github)
    assert lazy_wf.pi_harness is None
    constructed = lazy_wf._pi()
    assert constructed is lazy_wf.pi_harness
    assert constructed.config is config

    # Pre-pi_started PreparationBlocked sets state="blocked" and leaves job retryable (pi_started stays unset).
    from arondir.discovery import PreparationBlocked

    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: (_ for _ in ()).throw(PreparationBlocked("Registry offline")))
    _, blocked_job, blocked_id = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Needs offline store", "open_pr": True, "checks_cmd": "true"},
    )
    wf_blocked = _make_workflow(config, remote, github, _PnpmHarness(), _FakePiHarness(pi_error), [])
    with pytest.raises(PreparationBlocked):
        wf_blocked.run(blocked_job)
    assert not blocked_job.local.get("pi_started")
    blocked_state = autoresearch_store.read_state(data_dir / "autoresearch-state", blocked_id)
    assert blocked_state["status"] == "blocked"
    blocked_job.record_failure(blocker="Offline store missing")
    assert blocked_job.technical_failure is not None
    assert blocked_job.meta["implementation_status"] == "blocked"


def test_autoresearch_cancel_before_setup_and_immediate_initial_snapshot(tmp_path, monkeypatch):
    remote = _setup_remote(
        tmp_path,
        files={
            "package.json": '{"packageManager":"pnpm@10.9.0","scripts":{}}',
            ".node-version": "24",
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            "app.py": "def run():\n    return 'baseline'\n",
        },
    )
    data_dir = tmp_path / "data"

    # (a) Inbox job with open_pr=True and no [checks] cancelled before setup finishes as cancelled
    # without calling github.repository or failing missing_checks.
    cfg_no_checks = _make_config(data_dir, checks={})
    store_c, job_c, id_c = _enqueue_and_claim(
        cfg_no_checks,
        {"repo": "example/project", "goal": "Cancel before setup", "open_pr": True},
    )
    autoresearch_store.request_cancel(data_dir / "inbox", id_c)

    class _NoRepoGitHub(_FakeGitHub):
        def repository(self, repo):
            raise AssertionError("github.repository must not be called when pre-cancelled")

    pi_never = _FakePiHarness(lambda *a, **kw: pytest.fail("PiHarness must not run when cancelled"))
    wf_c = _make_workflow(cfg_no_checks, remote, _NoRepoGitHub(remote), _FakeHarness(), pi_never, [])
    wf_c.run(job_c)
    assert job_c.meta["status"] == "cancelled"
    assert job_c.meta["implementation_status"] == "cancelled"
    assert store_c._is_terminal(job_c) is True
    state_c = autoresearch_store.read_state(data_dir / "autoresearch-state", id_c)
    assert state_c["status"] == "cancelled"
    assert state_c["stop_reason"] == "cancelled"
    assert state_c["branch"] is None

    # (b) Initial researching state snapshot already exists BEFORE fetch_branch and prepare_runtime complete.
    cfg_snap = _make_config(data_dir, checks={"*": ["true"]})
    _, job_s, id_s = _enqueue_and_claim(
        cfg_snap,
        {"repo": "example/project", "goal": "Snapshot exists during slow setup", "open_pr": False},
    )
    observed_during_fetch = []
    observed_during_prepare = []
    state_dir = data_dir / "autoresearch-state"

    runtime = tmp_path / "prepared-runtime"
    runtime.mkdir()

    def spy_prepare(*args, **kwargs):
        snap = autoresearch_store.read_state(state_dir, id_s)
        observed_during_prepare.append(snap["status"] if snap else None)
        return runtime

    monkeypatch.setattr("arondir.workflow.prepare_runtime", spy_prepare)

    class _SpyTarget(_LocalTarget):
        def fetch_branch(self, branch):
            snap = autoresearch_store.read_state(state_dir, id_s)
            observed_during_fetch.append(snap["status"] if snap else None)
            return super().fetch_branch(branch)

    def git_factory(root, repo, owner, timeout):
        target = _SpyTarget(root, repo, owner, timeout)
        target._local_remote = remote
        return target

    class _NoopPnpmHarness(_FakeHarness):
        def project_checks(self, checkout, selected, commands, on_check):
            pass

    def pi_done(checkout, prompt, **_):
        _write_log(checkout, [])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=None, log=autoresearch_store.parse_experiment_log(checkout))

    wf_s = Workflow(
        cfg_snap,
        _NoopPnpmHarness(),
        lambda *a, **k: None,
        github=_FakeGitHub(remote),
        git_factory=git_factory,
        pi_harness=_FakePiHarness(pi_done),
    )
    wf_s.run(job_s)
    assert observed_during_fetch == ["researching"]
    assert observed_during_prepare == ["researching"]
    assert "branch" not in job_s.local


def test_autoresearch_higher_direction_without_log_direction_picks_max_commit(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["grep -q 'throughput_250' app.py"]})

    # 1. Fresh run with metric_direction="higher" and directionless JSONL rows picks max kept commit (250).
    _, job, job_id = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": "Maximize throughput",
            "metric_name": "throughput",
            "metric_unit": "ops/s",
            "metric_direction": "higher",
        },
    )

    def pi_higher(checkout, prompt, *, default_direction=None, **_):
        sha_low = _git(checkout, "rev-parse", "HEAD")
        sha_max = _work_commit(checkout, "app.py", "def run():\n    return 'throughput_250'\n", "exp 2")
        sha_mid = _work_commit(checkout, "app.py", "def run():\n    return 'throughput_180'\n", "exp 3")
        _write_log(
            checkout,
            [
                {"status": "keep", "metric": 100.0, "commit": sha_low, "description": "baseline"},
                {"status": "keep", "metric": 250.0, "commit": sha_max, "description": "peak"},
                {"status": "keep", "metric": 180.0, "commit": sha_mid, "description": "later"},
            ], name="throughput", unit="ops/s"
        )
        parsed = PiHarness._parse_log(checkout, default_direction=default_direction)
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=parsed["best_commit"], log=parsed)

    github = _FakeGitHub(remote)
    pi = _FakePiHarness(pi_higher)
    wf = _make_workflow(config, remote, github, _FakeHarness(), pi, [])
    wf.run(job)

    assert pi.calls[0]["default_direction"] == "higher"
    assert github.create_calls == 1
    pushed_sha = _git(remote, "rev-parse", f"refs/heads/arondir/autoresearch-{job_id[:12]}")
    assert _git(remote, "show", f"{pushed_sha}:app.py") == "def run():\n    return 'throughput_250'"
    state = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
    assert state["metric"]["direction"] == "higher"
    assert state["metric"]["best"] == 250.0
    assert state["metric"]["delta_pct"] == 150.0

    # 2. Resume interrupted run with metric_direction="higher" and directionless JSONL rows picks max kept commit (250).
    _, job_res, id_res = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": "Resume higher direction",
            "metric_name": "throughput",
            "metric_direction": "higher",
        },
    )
    target_res = _LocalTarget(data_dir / "targets" / job_res.key, "example/project", "worker")
    target_res._local_remote = remote
    base_sha = target_res.fetch_branch("main")
    work_res = target_res.prepare(base_sha, fresh=True)
    target_res.init_disposable_git()
    sha_r1 = _git(work_res, "rev-parse", "HEAD")
    sha_r2 = _work_commit(work_res, "app.py", "def run():\n    return 'throughput_250'\n", "exp 2")
    sha_r3 = _work_commit(work_res, "app.py", "def run():\n    return 'throughput_180'\n", "exp 3")
    _write_log(
        work_res,
        [
            {"status": "keep", "metric": 100.0, "commit": sha_r1, "description": "baseline"},
            {"status": "keep", "metric": 250.0, "commit": sha_r2, "description": "peak"},
            {"status": "keep", "metric": 180.0, "commit": sha_r3, "description": "later"},
        ], name="throughput", unit="ops/s"
    )
    job_res.local.update(pi_started=True, base="main", start=base_sha)
    _freeze_for_restart(job_res, work_res, base_sha, name="throughput", unit="ops/s", direction="higher")
    job_res.save_local()

    config["autoresearch"]["resume_on_restart"] = False
    github_res = _FakeGitHub(remote)
    pi_never = _FakePiHarness(lambda *a, **kw: pytest.fail("PiHarness must not run on restart recovery"))
    harness_res = _FakeHarness()
    harness_res.name = "throughput"
    wf_res = _make_workflow(config, remote, github_res, harness_res, pi_never, [])
    wf_res.run(job_res)

    assert github_res.create_calls == 1
    pushed_res = _git(remote, "rev-parse", f"refs/heads/arondir/autoresearch-{id_res[:12]}")
    assert _git(remote, "show", f"{pushed_res}:app.py") == "def run():\n    return 'throughput_250'"
    state_res = autoresearch_store.read_state(data_dir / "autoresearch-state", id_res)
    assert state_res["metric"]["direction"] == "higher"
    assert state_res["metric"]["best"] == 250.0
    assert state_res["metric"]["delta_pct"] == 150.0


def test_end_to_end_dashboard_submit_to_worker_pr_and_dashboard_read(tmp_path):
    import io
    from email.message import Message

    from arondir.dashboard import DashboardApp

    def make_headers(mapping: dict[str, str]) -> Message:
        msg = Message()
        for key, value in mapping.items():
            msg[key] = value
        return msg

    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"example/project": ["true"]})
    autoresearch_store.write_meta(data_dir, config)

    app = DashboardApp(
        logs=data_dir / "logs",
        state=data_dir / "autoresearch-state",
        meta=data_dir / "meta",
        inbox=data_dir / "inbox",
    )

    # 1. Submit via Dashboard JSON API
    raw_body = json.dumps(
        {
            "repo": "example/project",
            "goal": "Speed up widget parser",
            "public_title": "Speed up widget parser",
            "max_iterations": 5,
            "max_minutes": 15,
            "open_pr": True,
            "metric_name": "parse_ms",
            "metric_unit": "ms",
            "metric_direction": "lower",
        }
    ).encode("utf-8")
    status, _, payload_bytes, _ = app.handle_post(
        "/api/autoresearch/jobs",
        make_headers(
            {"Host": "localhost:8765", "Content-Type": "application/json", "Content-Length": str(len(raw_body))}
        ),
        io.BytesIO(raw_body),
    )
    assert status == 201
    created = json.loads(payload_bytes.decode("utf-8"))
    job_id = created["job_id"]
    assert created["status"] == "queued"

    # 2. Worker claims via Store.next_job() and executes Workflow.run()
    store = Store(config, lambda *a, **kw: None)
    github = _FakeGitHub(remote)

    def pi_fast(checkout, prompt, *, on_progress=None, default_direction=None, **_):
        sha1 = _git(checkout, "rev-parse", "HEAD")
        sha2 = _work_commit(checkout, "app.py", "def run():\n    return 'v2'\n", "faster")
        _write_log(
            checkout,
            [
                {"status": "keep", "metric": 200.0, "commit": sha1, "description": "Baseline parser"},
                {"status": "keep", "metric": 120.0, "commit": sha2, "description": "Avoid redundant copy"},
            ], name="parse_ms"
        )
        parsed = PiHarness._parse_log(checkout, default_direction=default_direction)
        if on_progress:
            on_progress(parsed)
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha2, log=parsed)

    wf = _make_workflow(config, remote, github, _FakeHarness(), _FakePiHarness(pi_fast), [])
    job = store.next_job(eligible=wf.eligible)
    assert job is not None
    assert job.meta["job_id"] == job_id
    wf.run(job)

    # 3. Dashboard JSON API and HTML detail page reflect final PR and metric progression
    status_get, _, detail_json, _ = app.handle_get(
        f"/api/autoresearch/jobs/{job_id}", make_headers({"Host": "localhost:8765"})
    )
    assert status_get == 200
    snap = json.loads(detail_json.decode("utf-8"))
    assert snap["status"] == "pr_open"
    assert snap["pr_url"] == "https://github.com/example/project/pull/1"
    assert snap["metric"]["baseline"] == 200.0
    assert snap["metric"]["best"] == 120.0
    assert snap["metric"]["delta_pct"] == -40.0

    status_html, _, html_bytes, _ = app.handle_get(
        f"/autoresearch/{job_id}", make_headers({"Host": "localhost:8765"})
    )
    assert status_html == 200
    page = html_bytes.decode("utf-8")
    assert "200ms → 120ms (-40.0%)" in page
    assert "https://github.com/example/project/pull/1" in page
    assert "<svg" in page


def test_autoresearch_resume_on_restart_keeps_and_baseline_and_budget_exhausted(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(
        data_dir,
        checks={"*": ["grep -q 'resumed_winner' app.py"]},
    )

    # 1. Resume from last kept commit with dirty edits cleaned and .auto/ preserved.
    _, job_kept, id_kept = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": "Resume from kept commit",
            "max_iterations": 5,
            "max_minutes": 30,
        },
    )
    target_k = _LocalTarget(data_dir / "targets" / job_kept.key, "example/project", "worker")
    target_k._local_remote = remote
    base_sha = target_k.fetch_branch("main")
    work_k = target_k.prepare(base_sha, fresh=True)
    baseline_sha = target_k.init_disposable_git()
    kept_sha = _work_commit(work_k, "app.py", "def run():\n    return 'kept_v1'\n", "kept 1")
    _write_log(work_k, [_baseline(work_k), {"status": "keep", "metric": 400.0, "commit": kept_sha, "description": "Seg 1 keep"}])
    (work_k / ".auto" / "prompt.md").write_text("Playbook step 1\n", encoding="utf-8")
    (work_k / "dirty.tmp").write_text("leftover edit\n", encoding="utf-8")
    (work_k / "app.py").write_text("def run():\n    return 'dirty_partial'\n", encoding="utf-8")
    ten_mins_ago = (datetime.now(UTC) - timedelta(minutes=10)).isoformat(timespec="seconds").replace("+00:00", "Z")
    job_kept.local.update(
        pi_started=True,
        baseline_commit=baseline_sha,
        pi_elapsed_seconds=600.0,
        pi_segment_started_at=ten_mins_ago,
        base="main",
        start=base_sha,
    )
    _freeze_for_restart(job_kept, work_k, base_sha)
    job_kept.save_local()

    def pi_resume_kept(checkout, prompt, *, max_iterations, max_minutes, runtime, **_):
        assert max_iterations == 5
        assert 9 <= max_minutes <= 10
        assert "2 attempts already recorded in .auto/log.jsonl" in prompt
        assert "resumed_winner" in prompt and "resumed_winner" in (checkout / ".auto/checks.sh").read_text()
        assert not (checkout / "dirty.tmp").exists()
        assert _git(checkout, "rev-parse", "HEAD") == kept_sha
        assert (checkout / ".auto" / "prompt.md").read_text(encoding="utf-8") == "Playbook step 1\n"
        sha2 = _work_commit(checkout, "app.py", "def run():\n    return 'resumed_winner'\n", "kept 2")
        rows = [
            _baseline(checkout),
            {"status": "keep", "metric": 400.0, "commit": kept_sha, "description": "Seg 1 keep"},
            {"status": "keep", "metric": 250.0, "commit": sha2, "description": "Seg 2 keep"},
        ]
        _write_log(checkout, rows)
        return PiRunResult(
            stop_reason="completed",
            exit_status=0,
            best_commit=sha2,
            log=autoresearch_store.parse_experiment_log(checkout),
        )

    github_k = _FakeGitHub(remote)
    pi_k = _FakePiHarness(pi_resume_kept)
    wf_k = _make_workflow(config, remote, github_k, _FakeHarness(), pi_k, [])
    wf_k.run(job_kept)

    assert len(pi_k.calls) == 1
    assert github_k.create_calls == 1
    assert "pi_segment_started_at" not in job_kept.local
    assert job_kept.local["pi_elapsed_seconds"] >= 1200.0
    state_k = autoresearch_store.read_state(data_dir / "autoresearch-state", id_kept)
    assert state_k["status"] == "pr_open"
    assert state_k["kept_count"] == 3
    assert "Playbook step 1" in state_k["prompt_summary"]

    # 2. Resume from baseline_commit when zero kept commits exist (and fresh run records baseline_commit).
    _, job_base, id_base = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": "Resume from baseline commit",
            "max_iterations": 4,
            "max_minutes": 20,
        },
    )
    target_b = _LocalTarget(data_dir / "targets" / job_base.key, "example/project", "worker")
    target_b._local_remote = remote
    base_sha2 = target_b.fetch_branch("main")
    work_b = target_b.prepare(base_sha2, fresh=True)
    baseline_sha2 = target_b.init_disposable_git()
    _work_commit(work_b, "app.py", "def run():\n    return 'bad_discarded'\n", "discarded")
    _write_log(work_b, [{"status": "discard", "metric": 999.0, "description": "Regressed"}])
    (work_b / "scratch.tmp").write_text("untracked\n", encoding="utf-8")
    job_base.local.update(
        pi_started=True,
        baseline_commit=baseline_sha2,
        pi_elapsed_seconds=120.5,
        base="main",
        start=base_sha2,
    )
    job_base.save_local()

    def pi_resume_base(checkout, prompt, *, max_iterations, max_minutes, **_):
        assert max_iterations == 4
        assert max_minutes == 18
        assert _git(checkout, "rev-parse", "HEAD") == baseline_sha2
        assert not (checkout / "scratch.tmp").exists()
        assert (checkout / "app.py").read_text(encoding="utf-8") == "def run():\n    return 'baseline'\n"
        sha2 = _work_commit(checkout, "app.py", "def run():\n    return 'resumed_winner'\n", "kept from base")
        rows = [
            {"status": "discard", "metric": 999.0, "description": "Regressed"},
            _baseline(checkout),
            {"status": "keep", "metric": 300.0, "commit": sha2, "description": "Recovered from baseline"},
        ]
        _write_log(checkout, rows)
        return PiRunResult(
            stop_reason="completed",
            exit_status=0,
            best_commit=sha2,
            log=autoresearch_store.parse_experiment_log(checkout),
        )

    github_b = _FakeGitHub(remote)
    pi_b = _FakePiHarness(pi_resume_base)
    wf_b = _make_workflow(config, remote, github_b, _FakeHarness(), pi_b, [])
    wf_b.run(job_base)
    assert len(pi_b.calls) == 1
    assert 1077 < pi_b.calls[0]["deadline_seconds"] <= 1079.5
    assert github_b.create_calls == 1
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", id_base)["status"] == "pr_open"

    # 3. Budget exhausted (iterations or minutes) falls back cleanly to finalize-on-restart.
    _, job_iter_done, id_iter_done = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Iterations exhausted", "max_iterations": 2, "max_minutes": 30},
    )
    t_id = _LocalTarget(data_dir / "targets" / job_iter_done.key, "example/project", "worker")
    t_id._local_remote = remote
    b_id = t_id.fetch_branch("main")
    w_id = t_id.prepare(b_id, fresh=True)
    base_id = t_id.init_disposable_git()
    kept_id = _work_commit(w_id, "app.py", "def run():\n    return 'resumed_winner'\n", "kept")
    _write_log(w_id, [_baseline(w_id), {"status": "keep", "metric": 100.0, "commit": kept_id, "description": "Only iter"}])
    job_iter_done.local.update(pi_started=True, baseline_commit=base_id, base="main", start=b_id)
    _freeze_for_restart(job_iter_done, w_id, b_id)
    job_iter_done.save_local()

    pi_never = _FakePiHarness(lambda *a, **kw: pytest.fail("PiHarness must not run when budget is exhausted"))
    gh_iter = _FakeGitHub(remote)
    _make_workflow(config, remote, gh_iter, _FakeHarness(), pi_never, []).run(job_iter_done)
    assert gh_iter.create_calls == 1
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", id_iter_done)["stop_reason"] == "interrupted_finalized"

    _, job_time_done, id_time_done = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Time exhausted", "max_iterations": 10, "max_minutes": 10},
    )
    t_td = _LocalTarget(data_dir / "targets" / job_time_done.key, "example/project", "worker")
    t_td._local_remote = remote
    b_td = t_td.fetch_branch("main")
    w_td = t_td.prepare(b_td, fresh=True)
    base_td = t_td.init_disposable_git()
    _write_log(w_td, [{"status": "discard", "metric": 999.0, "description": "No keep"}])
    old_ts = (datetime.now(UTC) - timedelta(minutes=15)).isoformat(timespec="seconds").replace("+00:00", "Z")
    job_time_done.local.update(
        pi_started=True,
        baseline_commit=base_td,
        pi_elapsed_seconds=60.0,
        pi_segment_started_at=old_ts,
        base="main",
        start=b_td,
    )
    job_time_done.save_local()

    _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), pi_never, []).run(job_time_done)
    assert job_time_done.meta["status"] == "failed"
    state_td = autoresearch_store.read_state(data_dir / "autoresearch-state", id_time_done)
    assert state_td["status"] == "failed"
    assert state_td["stop_reason"] == "interrupted"


def test_autoresearch_retry_spec_and_sanitized_diagnostics_never_leak_to_pr(tmp_path):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["grep -q 'fast_v2' app.py"]})

    # 1. Inbox job persists baseline_commit, pi_elapsed_seconds, retry_spec, prompt_summary, and isolates PR body.
    _, inbox_job, inbox_id = _enqueue_and_claim(
        config,
        {
            "repo": "example/project",
            "goal": "Speed up parser loop",
            "base_branch": "main",
            "public_title": "Speed up parser loop",
            "max_iterations": 12,
            "max_minutes": 25,
            "open_pr": True,
            "measure_cmd": "./bench.sh --secret-arg",
            "checks_cmd": "test -s app.py # private-job-check",
            "metric_name": "latency",
            "metric_unit": "ms",
            "metric_direction": "lower",
        },
    )

    def pi_with_playbook(checkout, prompt, *, on_progress=None, **_):
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'fast_v2'\n", "fast_v2")
        (checkout / ".auto").mkdir(exist_ok=True)
        (checkout / ".auto" / "prompt.md").write_text(
            "\x1b[33mPLAYBOOK_MARKER\x1b[0m /home/alice/secret-dir ghp_1234567890abcdef\n",
            encoding="utf-8",
        )
        _write_log(
            checkout,
            [
                _baseline(checkout),
                {
                    "status": "keep",
                    "metric": 50.0,
                    "commit": sha,
                    "description": "Fast path",
                    "output_tail": "\x1b[32mbench ok at /home/alice/bench with sk-1234567890\x1b[0m",
                }
            ],
        )
        parsed = autoresearch_store.parse_experiment_log(checkout)
        if on_progress:
            on_progress(parsed)
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha, log=parsed)

    gh_inbox = _FakeGitHub(remote)
    _make_workflow(config, remote, gh_inbox, _FakeHarness(), _FakePiHarness(pi_with_playbook), []).run(inbox_job)

    assert inbox_job.local.get("baseline_commit")
    assert isinstance(inbox_job.local.get("pi_elapsed_seconds"), float)
    assert "pi_segment_started_at" not in inbox_job.local

    snap_inbox = autoresearch_store.read_state(data_dir / "autoresearch-state", inbox_id)
    assert snap_inbox["retry_spec"] == {
        "repo": "example/project",
        "goal": "Speed up parser loop",
        "base_branch": "main",
        "public_title": "Speed up parser loop",
        "max_iterations": 12,
        "max_minutes": 25,
        "open_pr": True,
        "measure_cmd": "./bench.sh --secret-arg",
        "checks_cmd": "test -s app.py # private-job-check",
        "metric_name": "latency",
        "metric_unit": "ms",
        "metric_direction": "lower",
    }
    assert "PLAYBOOK_MARKER [redacted-path] [redacted]" == snap_inbox["prompt_summary"]
    assert snap_inbox["experiments"][1]["diagnostic"] == "bench ok at [redacted-path] with [redacted]"
    assert snap_inbox["diagnostic_tail"] == ""

    pr_body = gh_inbox.create_payloads[0]["body"]
    assert "PLAYBOOK_MARKER" not in pr_body
    assert "bench ok" not in pr_body
    assert "--secret-arg" not in pr_body
    assert "private-job-check" not in pr_body

    # 2. Git-queued specs_url job NEVER stores retry_spec.
    specs_seed = tmp_path / "specs_seed"
    (specs_seed / "proj" / "requirements").mkdir(parents=True)
    _git(specs_seed, "init", "-b", "main")
    (specs_seed / "proj" / "requirements" / "001.md").write_text(
        "---\n"
        "status: ready_for_implementation\n"
        "work_type: autoresearch\n"
        "target_repo: example/project\n"
        "open_pr: false\n"
        "---\n"
        "Confidential Git-queued goal.\n",
        encoding="utf-8",
    )
    _git(specs_seed, "add", "--all")
    _git(specs_seed, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Spec")
    specs_remote = tmp_path / "specs_remote.git"
    _git(tmp_path, "clone", "--bare", str(specs_seed), str(specs_remote))

    git_cfg = {**config, "specs_url": str(specs_remote), "specs_branch": "main"}
    git_store = Store(git_cfg, lambda *a, **kw: None)
    git_wf = _make_workflow(git_cfg, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(pi_with_playbook), [])
    git_job = git_store.next_job(eligible=git_wf.eligible)
    assert git_job is not None
    assert not git_job.record.get("inbox")
    git_wf.run(git_job)
    git_job_id = git_wf._autoresearch_job_id(git_job)
    snap_git = autoresearch_store.read_state(data_dir / "autoresearch-state", git_job_id)
    assert "retry_spec" not in snap_git

    # 3. VerificationFailure and PiRunResult.diagnostic_tail populate sanitized diagnostic_tail in state.
    _, job_vfail, id_vfail = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Fail verification"},
    )

    class _DetailedFailHarness(_FakeHarness):
        def check(self, checkout: Path, command: str) -> str:
            raise HarnessError(
                "Sandbox verification exited with status 1\n"
                "\x1b[31mAssertionError at /home/alice/repo/test.py token=secret123\x1b[0m"
            )

    _make_workflow(
        config, remote, _FakeGitHub(remote), _DetailedFailHarness(), _FakePiHarness(pi_with_playbook), []
    ).run(job_vfail)
    snap_vfail = autoresearch_store.read_state(data_dir / "autoresearch-state", id_vfail)
    assert snap_vfail["status"] == "failed"
    assert snap_vfail["stop_reason"] == "verification_failed"
    assert "[redacted-path]" in snap_vfail["diagnostic_tail"]
    assert "token=[redacted]" in snap_vfail["diagnostic_tail"]
    assert "/home/" not in snap_vfail["diagnostic_tail"]
    assert "secret123" not in snap_vfail["diagnostic_tail"]
    assert "\x1b" not in snap_vfail["diagnostic_tail"]

    _, job_pfail, id_pfail = _enqueue_and_claim(
        config,
        {"repo": "example/project", "goal": "Fail pi"},
    )

    def pi_fail_diag(checkout, prompt, **_):
        _write_log(checkout, [{"status": "crash", "description": "Boom"}])
        return PiRunResult(
            stop_reason="error",
            exit_status=1,
            best_commit=None,
            log=autoresearch_store.parse_experiment_log(checkout),
            error_detail="Pi crashed",
            diagnostic_tail="stderr /tmp/arondir-pi-123/work Bearer my_secret_tok",
        )

    _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(pi_fail_diag), []).run(job_pfail)
    snap_pfail = autoresearch_store.read_state(data_dir / "autoresearch-state", id_pfail)
    assert snap_pfail["status"] == "failed"
    assert snap_pfail["diagnostic_tail"] == "stderr [redacted-path] Bearer [redacted]"


def test_preparation_blocked_during_resume_on_restart_saves_failed_state(tmp_path):
    from arondir.discovery import PreparationBlocked

    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["true"]}, autoresearch={"resume_on_restart": True})
    _, job, job_id = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Resume then prep fail"})
    target = _LocalTarget(data_dir / "targets" / job.key, "example/project", "worker")
    target._local_remote = remote
    base_sha = target.fetch_branch("main")
    work = target.prepare(base_sha, fresh=True)
    baseline = target.init_disposable_git()
    _write_log(work, [{"status": "keep", "metric": 100.0, "commit": baseline, "description": "baseline"}])
    job.local.update(pi_started=True, base="main", start=base_sha, baseline_commit=baseline)
    _freeze_for_restart(job, work, base_sha)
    job.save_local()

    wf = _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(lambda *a, **k: None), [])
    wf._autoresearch_environment = lambda *a, **k: (_ for _ in ()).throw(PreparationBlocked("Missing runtime"))

    with pytest.raises(PreparationBlocked, match="Missing runtime"):
        wf.run(job)
    snap = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
    assert snap["status"] == "failed"
    assert snap["stop_reason"] == "preparation_blocked"
    assert snap["finished_at"] is not None


def test_mcp_autoresearch_end_to_end_live_projection_cancel_and_auto_merge(tmp_path):
    import asyncio

    from arondir.inbox import InboxClient, InboxWorker
    from arondir.mcp_server import create_mcp_server

    def call_tool(mcp_server, name, args=None):
        result = asyncio.run(mcp_server.call_tool(name, args or {}))
        return result.structured_content

    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"example/project": ["true"]})
    config["mcp"] = {
        "enabled": True,
        "allow_auto_merge": True,
        "auto_merge_require_checks": True,
        "merge_check_settle_seconds": 0,
        "allow_pr_maintenance": True,
        "default_merge_method": "squash",
        "allowed_merge_methods": ["squash", "merge", "rebase"],
        "max_scopes": ["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
        "monitor_interval_seconds": 60,
    }
    worker_inbox = InboxWorker(data_dir)
    worker_inbox.ensure_dirs()
    worker_inbox.write_capabilities(config, ["autoresearch", "implementation", "pr_maintenance", "pr_review"])
    client_inbox = InboxClient(data_dir / "inbox", data_dir / "public-state", data_dir / "logs")
    mcp = create_mcp_server(
        inbox=client_inbox,
        fixed_session={
            "session_id": "sess-ar-e2e",
            "scopes": ["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
            "repos": None,
        },
    )

    # Part A: submit via MCP submit_autoresearch(auto_merge=True), stream live projection, open PR, auto-merge!
    submitted = call_tool(
        mcp,
        "submit_autoresearch",
        {
            "target_repo": "example/project",
            "goal": "Speed up widget lookup",
            "public_title": "Speed up widget lookup",
            "max_iterations": 5,
            "max_minutes": 15,
            "open_pr": True,
            "metric_name": "lookup_ms",
            "metric_unit": "ms",
            "metric_direction": "lower",
            "auto_merge": True,
            "merge_method": "squash",
        },
    )
    mcp_job_id = submitted["job_id"]

    class _MergeCapableGitHub(_FakeGitHub):
        def __init__(self, remote_repo):
            super().__init__(remote_repo)
            self.merge_calls = []

        def checks(self, repo, sha):
            return [{"name": "pytest", "status": "completed", "conclusion": "success"}]

        def required_checks(self, repo, number):
            return []

        def decision(self, repo, number):
            return {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED", "required": []}

        def merge_pull(self, repo, number, *, sha, method="squash"):
            self.merge_calls.append((repo, number, sha, method))
            self.merged_at = "2026-12-11T22:00:00Z"
            self.pr_state = "closed"
            return {"merged": True, "sha": sha}

    github = _MergeCapableGitHub(remote)
    live_progress_seen = []

    def pi_run_ok(checkout, prompt, *, on_progress=None, default_direction=None, **_):
        (checkout / ".auto").mkdir(exist_ok=True)
        (checkout / ".auto" / "prompt.md").write_text("Playbook for widget lookup", encoding="utf-8")
        sha1 = _git(checkout, "rev-parse", "HEAD")
        sha2 = _work_commit(checkout, "app.py", "def run():\n    return 'v2'\n", "faster")
        _write_log(
            checkout,
            [
                {"status": "keep", "metric": 100.0, "commit": sha1, "description": "Baseline"},
                {"status": "keep", "metric": 60.0, "commit": sha2, "description": "Faster hash map"},
            ], name="lookup_ms"
        )
        parsed = PiHarness._parse_log(checkout, default_direction=default_direction)
        if on_progress:
            on_progress(parsed)
            live_progress_seen.append(call_tool(mcp, "get_job", {"job_id": mcp_job_id}))
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha2, log=parsed)

    store = Store(config, lambda *a, **kw: None)
    wf = _make_workflow(config, remote, github, _FakeHarness(), _FakePiHarness(pi_run_ok), [])
    job = store.next_job(eligible=wf.eligible)
    assert job is not None and job.is_mcp and job.mcp_id == mcp_job_id
    wf.run(job)

    assert len(live_progress_seen) == 1
    assert live_progress_seen[0]["progress"]["metric"]["best"] == 60.0
    assert "100ms → 60ms (-40.0%)" in live_progress_seen[0]["progress_summary"]

    pr_proj = call_tool(mcp, "get_job", {"job_id": mcp_job_id})
    assert pr_proj["stage"] == "pr_open"
    assert pr_proj["pr_url"] == "https://github.com/example/project/pull/1"
    assert pr_proj["progress"]["kept_count"] == 2
    assert any(art["name"] == ".auto/prompt.md" for art in pr_proj["artifacts"])
    ar_job_id = pr_proj["progress"]["autoresearch_job_id"]
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", ar_job_id)["status"] == "pr_open"

    # Neither a revoked assignment nor a disabled merge policy authorizes a merge.
    revocation_check = wf._revocation_check
    wf._revocation_check = lambda session: True
    wf.monitor(job)
    wf._revocation_check = revocation_check
    assert not github.merge_calls
    config["mcp"]["allow_auto_merge"] = False
    wf.monitor(job)
    assert not github.merge_calls
    assert call_tool(mcp, "get_job", {"job_id": mcp_job_id})["progress"]["metric"]["best"] == 60.0
    config["mcp"]["allow_auto_merge"] = True

    # Monitor pass evaluates guarded auto_merge and merges cleanly.
    wf.monitor(job)
    assert len(github.merge_calls) == 1
    merged_proj = call_tool(mcp, "get_job", {"job_id": mcp_job_id})
    assert merged_proj["status"] == "completed"
    assert merged_proj["stage"] == "merged"
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", ar_job_id)["status"] == "completed"

    # Part B: mid-run MCP cancel_job aborts PiHarness cleanly via is_cancelled()
    submitted_cancel = call_tool(
        mcp,
        "submit_autoresearch",
        {
            "target_repo": "example/project",
            "goal": "Optimize sorting loop",
            "open_pr": False,
        },
    )
    cancel_mcp_id = submitted_cancel["job_id"]

    def pi_run_cancelled(checkout, prompt, *, is_cancelled=None, default_direction=None, **_):
        assert is_cancelled is not None and is_cancelled() is False
        call_tool(mcp, "cancel_job", {"job_id": cancel_mcp_id, "reason": "Stop experiment"})
        assert is_cancelled() is True
        return PiRunResult(
            stop_reason="cancelled",
            exit_status=0,
            best_commit=None,
            log=PiHarness._parse_log(checkout, default_direction=default_direction),
        )

    wf_cancel = _make_workflow(config, remote, github, _FakeHarness(), _FakePiHarness(pi_run_cancelled), [])
    cancel_job = store.next_job(eligible=wf_cancel.eligible)
    assert cancel_job is not None and cancel_job.mcp_id == cancel_mcp_id
    wf_cancel.run(cancel_job)

    cancelled_proj = call_tool(mcp, "get_job", {"job_id": cancel_mcp_id})
    assert cancelled_proj["status"] == "cancelled"
    assert cancelled_proj["stage"] == "cancelled"
    cancel_ar_id = cancelled_proj["progress"]["autoresearch_job_id"]
    assert autoresearch_store.read_state(data_dir / "autoresearch-state", cancel_ar_id)["status"] == "cancelled"



def test_preflight_timeout_is_not_reported_as_a_successful_search(tmp_path):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce size"})

    def run(checkout, prompt, **_):
        return PiRunResult("timeout", 0, None, autoresearch_store.parse_experiment_log(checkout))

    _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(run), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert (snap["status"], snap["stop_reason"]) == ("failed", "benchmark_setup_failed")
    assert "time" in snap["diagnostic_tail"] and "baseline" in snap["diagnostic_tail"]
    assert snap["iterations_completed"] == snap["setup_count"] == 0


@pytest.mark.parametrize("budget", ["remaining", "time_expired", "attempts_exhausted"])
def test_restart_during_setup_retains_attempt_budget_and_preflight(tmp_path, budget):
    remote = _setup_remote(tmp_path)
    data = tmp_path / "data"
    config = _make_config(data, checks={"*": ["echo lint >> .auto/ran"]})
    _, job, jid = _enqueue_and_claim(config, {
        "repo": "example/project", "goal": "Reduce size",
        "max_iterations": 1 if budget == "attempts_exhausted" else 3, "max_minutes": 5,
    })
    target = _LocalTarget(data / "targets" / job.key, "example/project", "worker")
    target._local_remote = remote
    start = target.fetch_branch("main")
    checkout = target.prepare(start, fresh=True)
    baseline = target.init_disposable_git()
    rows = [{"status": "crash", "metric": 0, "asi": {"rollback_reason": "offline build failed"}}]
    _write_log(checkout, rows)
    (checkout / ".auto/checks.sh").write_text("#!/bin/bash\necho typecheck >> .auto/ran\nexit 0\n")
    job.local.update(pi_started=True, baseline_commit=baseline, base="main", start=start)
    if budget == "time_expired":
        job.local["pi_elapsed_seconds"] = 300
    job.save_local()

    def run(checkout, prompt, *, max_iterations, **_):
        assert budget == "remaining"
        assert "smoke-test" in prompt and "2 remaining" in prompt
        assert "prev_learning" in prompt
        assert max_iterations == 3
        subprocess.run(["bash", ".auto/checks.sh"], cwd=checkout, check=True)
        assert (checkout / ".auto/ran").read_text().splitlines() == ["lint", "typecheck"]
        _write_log(checkout, rows + [{"status": "keep", "metric": 120, "commit": baseline}])
        return PiRunResult("completed", 0, baseline, autoresearch_store.parse_experiment_log(checkout))

    _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(run), []).run(job)
    snap = autoresearch_store.read_state(data / "autoresearch-state", jid)
    assert snap["setup_count"] == 1 and snap["crashed_count"] == 0
    if budget == "remaining":
        assert snap["stop_reason"] == "no_improvement" and snap["iterations_completed"] == 2
    else:
        assert snap["stop_reason"] == "benchmark_setup_failed" and snap["iterations_completed"] == 1
        assert "offline build failed" in snap["diagnostic_tail"]


def test_only_setup_errors_fail_the_benchmark_and_preserve_progress(tmp_path):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce size"})
    states = tmp_path / "data/autoresearch-state"

    def run(checkout, prompt, on_progress, **_):
        _write_log(checkout, [{"status": "crash", "metric": 0, "asi": {
            "rollback_reason": "exit 1 in bench --token private-cli-value",
            "learning": 'offline font fetch failed {"password": "private-json-value"}',
        }}])
        log = autoresearch_store.parse_experiment_log(checkout)
        on_progress(log)
        current = autoresearch_store.read_state(states, jid)
        assert "private-" not in (states / f"{jid}.json").read_text()
        assert current["setup_count"] == 1 and current["crashed_count"] == 0
        assert current["experiments"][0]["phase"] == "setup"
        return PiRunResult("timeout", 0, None, log)

    _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(run), []).run(job)
    snap = autoresearch_store.read_state(states, jid)
    assert (snap["status"], snap["stop_reason"]) == ("failed", "benchmark_setup_failed")
    assert "offline font fetch failed" in snap["diagnostic_tail"]
    assert "private-" not in json.dumps(snap)
    assert snap["iterations_completed"] == 1


@pytest.mark.parametrize("prior", ["crash", "discard"])
def test_unmeasured_keep_cannot_be_published(tmp_path, prior):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce size"})
    github, harness = _FakeGitHub(remote), _FakeHarness()

    def run(checkout, prompt, **_):
        sha = _work_commit(checkout, "app.py", "def run():\n    return 'unmeasured'\n", "candidate")
        _write_log(checkout, [
            {"status": prior, "metric": 0},
            {"status": "keep", "metric": None, "commit": sha},
        ])
        # Even a harness that supplies the candidate explicitly cannot bypass the baseline check.
        return PiRunResult("completed", 0, sha, autoresearch_store.parse_experiment_log(checkout))

    _make_workflow(config, remote, github, harness, _FakePiHarness(run), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert (snap["status"], snap["stop_reason"]) == ("failed", "benchmark_setup_failed")
    assert snap["iterations_completed"] == 2 and snap["metric"]["best"] is None
    assert not harness.checked and github.create_calls == 0


@pytest.mark.parametrize("extra", ["grep -q safe app.py", "test -s app.py"])
def test_job_check_is_required_once_even_if_pi_skips_it(tmp_path, extra):
    remote = _setup_remote(tmp_path)
    configured = ["test -s app.py"]
    cfg = _make_config(tmp_path / "data", checks={"*": configured})
    _, job, job_id = _enqueue_and_claim(cfg, {
        "repo": "example/project", "goal": "Reduce size", "checks_cmd": extra,
    })

    def run(checkout, prompt, **_):
        assert (checkout / ".auto/checks.sh").read_text().count(extra) == 1
        sha = _work_commit(checkout, "app.py", "# faster\n", "Reduce size")
        _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 10, "commit": sha}])
        return PiRunResult("completed", 0, sha, autoresearch_store.parse_experiment_log(checkout))

    github, harness = _FakeGitHub(remote), _FakeHarness()
    _make_workflow(cfg, remote, github, harness, _FakePiHarness(run), []).run(job)
    assert configured == ["test -s app.py"]
    assert [cmd for _, cmd in harness.checked] == list(dict.fromkeys([*configured, extra]))
    state = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", job_id)
    if extra in configured:
        assert len(github.pulls) == 1 and state["status"] == "pr_open"
    else:
        assert not github.pulls and state["stop_reason"] == "verification_failed"
        assert harness.ask_calls.count("repairing") == 1


def test_pi_gets_every_verification_command_and_job_guardrail_before_baseline(tmp_path):
    remote = _setup_remote(tmp_path)
    commands = ["printf '%s' 'first step' > checks.out", "test -f pass", "echo ok >> checks.out"]
    cfg = _make_config(tmp_path / "data", checks={"*": ["false"], "example/project": commands})
    _, job, _ = _enqueue_and_claim(cfg, {
        "repo": "example/project", "goal": "Reduce size", "checks_cmd": "echo job >> checks.out",
    })

    def run(checkout, prompt, **_):
        assert "offline" in prompt.lower() and "before" in prompt and ".auto/measure.sh" in prompt
        assert all(command in prompt for command in commands)
        checks = checkout / ".auto/checks.sh"
        assert subprocess.run([checks], cwd=checkout).returncode != 0
        assert (checkout / "checks.out").read_text() == "first step"
        (checkout / "pass").touch()
        subprocess.run([checks], cwd=checkout, check=True)
        assert (checkout / "checks.out").read_text() == "first stepok\njob\n"
        _write_log(checkout, [{"status": "keep", "metric": 10, "commit": _git(checkout, "rev-parse", "HEAD")}])
        return PiRunResult("completed", 0, None, autoresearch_store.parse_experiment_log(checkout))

    _make_workflow(cfg, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(run), []).run(job)


def test_pi_guardrails_do_not_embed_config_credentials(tmp_path):
    remote = _setup_remote(tmp_path)
    cfg = _make_config(tmp_path / "data", checks={"*": [
        "echo safe", "TOKEN=do-not-disclose check", "run --api-key do-not-disclose",
        """check '{"password": "do-not-disclose"}'""",
    ]})
    _, job, _ = _enqueue_and_claim(cfg, {"repo": "example/project", "goal": "Reduce size"})

    def run(checkout, prompt, **_):
        checks = (checkout / ".auto/checks.sh").read_text()
        assert "echo safe" in checks
        assert "do-not-disclose" not in checks + prompt
        return PiRunResult("completed", 0, None, autoresearch_store.parse_experiment_log(checkout))

    _make_workflow(cfg, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(run), []).run(job)


def test_same_research_reuses_only_baseline_scripts_in_a_clean_sandbox(tmp_path):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    spec = {"repo": "example/project", "goal": "Reduce bundle", "open_pr": False, "metric_name": "size", "metric_unit": "B"}
    _, job, jid = _enqueue_and_claim(config, spec)
    script = "#!/bin/bash\npython3 .auto/score.py\n"
    helper = "print('METRIC size=321')\n"

    class Setup(_FakeHarness):
        def ask(self, stage, checkout, prompt, *, runtime=None):
            if stage == "benchmark_setup":
                auto = checkout / ".auto"
                auto.mkdir()
                (auto / "measure.sh").write_text(script)
                (auto / "score.py").write_text(helper)
                return "Prepared."
            return super().ask(stage, checkout, prompt, runtime=runtime)

    def first(checkout, prompt, on_progress, **_):
        auto = checkout / ".auto"
        assert (auto / "score.py").read_text() == helper
        for name in ("config.json", "prompt.md", "ideas.md", "next-build.log", "checks.sh"):
            (auto / name).write_text("private previous task")
        base = _git(checkout, "rev-parse", "--short=7", "HEAD")
        _write_log(checkout, [
            {"status": "crash", "metric": 0},
            {"status": "keep", "metric": 321, "metricName": "size", "commit": base},
        ], name="size", unit="B")
        log = autoresearch_store.parse_experiment_log(checkout)
        on_progress(log)
        # Later edits have no successful measurement. Never promote them over the baseline.
        (auto / "score.py").write_text("raise SystemExit(1)")
        on_progress(log)
        return PiRunResult("timeout", 0, base, log)

    _make_workflow(config, remote, _FakeGitHub(remote), Setup(), _FakePiHarness(first), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert snap["status"] == "failed" and snap["stop_reason"] == "invalid_benchmark"
    assert "METRIC size=321" not in json.dumps(snap)

    def finish(checkout):
        baseline = _git(checkout, "rev-parse", "HEAD")
        _write_log(checkout, [{"status": "keep", "metric": 321, "commit": baseline}], name="size", unit="B")
        return PiRunResult("completed", 0, baseline, autoresearch_store.parse_experiment_log(checkout))

    def reused(checkout, prompt, **_):
        auto = checkout / ".auto"
        assert {file.name for file in auto.iterdir()} == {"measure.sh", "score.py", "checks.sh"}
        assert "private previous task" not in (auto / "checks.sh").read_text()
        assert "size" in prompt and "baseline" in prompt
        assert subprocess.check_output([auto / "measure.sh"], cwd=checkout, text=True) == "METRIC size=321\n"
        assert not _git(checkout, "status", "--short")
        return finish(checkout)

    _, retry, retry_id = _enqueue_and_claim(config, {**spec, "max_minutes": 5})
    _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(reused), []).run(retry)
    retried = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", retry_id)
    assert retried["benchmark_reused"] and retried["status"] == "completed"
    assert retried["iterations_completed"] == 1 and retried["setup_count"] == 0

    class RejectCached(_FakeHarness):
        def ask(self, stage, checkout, prompt, **_):
            assert stage == "benchmark_setup"
            assert (checkout / ".auto/measure.sh").read_text() == script
            return json.dumps({"approved": False, "reason": "missing_workload", "detail": "private alice@example.org"})

    _, rejected, rejected_id = _enqueue_and_claim(config, spec)
    pi = _FakePiHarness(reused)
    _make_workflow(config, remote, _FakeGitHub(remote), RejectCached(), pi, []).run(rejected)
    failed = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", rejected_id)
    assert failed["benchmark_reused"] and failed["status"] == "failed"
    assert "representative input" in failed["diagnostic_tail"] and not pi.calls
    assert "alice@example.org" not in json.dumps(failed) + str(rejected.local)

    def fresh(checkout, prompt, **_):
        assert not (checkout / ".auto/score.py").exists()
        return finish(checkout)

    for different in ({"goal": "Reduce latency"}, {"metric_name": "cpu"}, {"measure_cmd": "custom"},
                      {"repo": "example/another"}, {"checks_cmd": "pytest -q"}):
        _, changed, _ = _enqueue_and_claim(config, {**spec, **different})
        _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(fresh), []).run(changed)

    # Cleanup runs after the worker finishes a job. A dormant worker can start with expired files.
    config["retention_days"] = 1
    cache, = (tmp_path / "data/autoresearch-benchmarks").glob("*.json")
    old = time.time() - 2 * 86400
    os.utime(cache, (old, old))
    _, aged, aged_id = _enqueue_and_claim(config, spec)
    _make_workflow(config, remote, _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(fresh), []).run(aged)
    assert not autoresearch_store.read_state(tmp_path / "data/autoresearch-state", aged_id)["benchmark_reused"]


@pytest.mark.parametrize("outcome", [
    "fixed", "lost_gain", "limit", "cycle", "unchanged", "cancel", "privacy", "empty", "no_agent",
])
def test_winner_repaired_across_different_failed_checks(tmp_path, outcome):
    remote = _setup_remote(tmp_path)
    commands = ["grep -q fast app.py", "grep -q valid app.py || echo syntax-error >&2; grep -q valid app.py",
                "grep -q robust app.py || echo edge-case >&2; grep -q robust app.py"]
    config = _make_config(tmp_path / "data", checks={"*": commands})
    if outcome == "limit":
        config["max_repair_rounds"] = 1
    _, job, job_id = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Optimize the search"})

    def keep(checkout, prompt, **_):
        sha = _work_commit(checkout, "app.py", "# fast\n", "Improved search")
        _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 2, "commit": sha, "description": "Better score"}])
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=sha,
                           log=autoresearch_store.parse_experiment_log(checkout))

    class Agent(_FakeHarness):
        def measure(self, checkout, runtime, scripts):
            output = super().measure(checkout, runtime, scripts)
            if "robust" in self.measured[-1][0]:
                return "METRIC latency=1000" if outcome == "lost_gain" else "METRIC latency=620"
            return output

        def ask(self, stage, checkout, prompt, **kwargs):
            if stage != "repairing":
                return super().ask(stage, checkout, prompt, **kwargs)
            self.ask_calls.append(stage)
            assert stage == "repairing" and "Optimize the search" in prompt
            assert not (checkout / ".auto").exists() and not (checkout / ".git").exists()
            source = checkout / "app.py"
            if self.ask_calls.count("repairing") == 1:
                assert "syntax-error" in prompt and "edge-case" not in prompt
                assert source.read_text() == "# fast\n"
                if outcome == "no_agent":
                    raise HarnessError("Private model log")
                if outcome == "unchanged":
                    return "I think this was fixed."
                if outcome == "cancel":
                    autoresearch_store.request_cancel(tmp_path / "data/inbox", job_id)
                if outcome == "privacy":
                    source.write_text("# fast, valid, robust /home/operator/data\n")
                elif outcome == "empty":
                    source.write_text("def run():\n    return 'baseline'\n")
                else:
                    source.write_text("# fast, valid\n")
                (checkout / ".auto").mkdir()
                (checkout / ".auto/log.jsonl").write_text("do not publish or overwrite the winner")
                return "Fixed the parser."
            assert self.ask_calls.count("repairing") == 2 and "Fixed the parser." in prompt and "edge-case" in prompt
            assert source.read_text() == "# fast, valid\n"
            source.write_text("# fast\n" if outcome == "cycle" else "# fast, valid, robust\n")
            return "Handled the edge case."

    events = []
    github, pi, agent = _FakeGitHub(remote), _FakePiHarness(keep), Agent()
    wf = _make_workflow(config, remote, github, agent, pi, events)
    if outcome == "privacy":
        with pytest.raises(WorkflowError, match="private"):
            wf.run(job)
    else:
        wf.run(job)
    assert len(pi.calls) == 1
    work = pi.calls[0]["checkout"]
    assert (work / "app.py").read_text() == "# fast\n"
    assert autoresearch_store.parse_experiment_log(work)["kept_count"] == 2
    assert "Fixed the parser" not in str(events) and "edge-case" not in str(events)
    state = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", job_id)
    checks = [cmd for _, cmd in agent.checked]
    assert checks[:2] == commands[:2]
    assert agent.ask_calls.count("repairing") == (2 if outcome in ("fixed", "lost_gain", "cycle") else 1)
    if outcome in ("fixed", "lost_gain"):
        assert len(agent.measured) == 1 + 6 * 3 and agent.ask_calls.count("research_review") == 3
    if outcome == "fixed":
        assert checks == commands[:2] + commands + commands
        assert state["status"] == "pr_open" and "3 custom project checks" in state["verification_summary"]
        assert state["verification_samples"]["candidate"] == [620] * 3
        assert "620ms" in github.pulls[0]["body"] and "720ms" not in github.pulls[0]["body"]
        assert _git(remote, "show", f"{state['head']}:app.py") == "# fast, valid, robust"
        assert _git(remote, "diff", "--name-only", "main", state["head"]) == "app.py"
        assert [e["repair_round"] for name, e in events if name == "repair.finished"] == [1, 2]
    elif outcome == "lost_gain":
        assert not github.pulls and state["stop_reason"] == "verification_failed"
        assert "No repeatable improvement" in state["diagnostic_tail"]
        assert not state["verification_samples"] and state["metric"]["best"] is None
    elif outcome == "cancel":
        assert not github.pulls and state["status"] == "cancelled" and len(checks) == 2
    elif outcome == "empty":
        assert not github.pulls and state["stop_reason"] == "no_improvement" and len(checks) == 2
    else:
        assert not github.pulls and state["status"] == "failed"
        if outcome != "privacy":
            progressed = outcome in ("limit", "cycle")
            assert checks == commands[:2] + (commands if progressed else [])
            assert ("edge-case" if progressed else "syntax-error") in state["diagnostic_tail"]


def _pi_winner(checkout, prompt, **_):
    commit = _work_commit(checkout, "app.py", "def run():\n    return 'optimized'\n", "kept")
    _write_log(checkout, [_baseline(checkout), {"status": "keep", "metric": 500, "commit": commit, "description": "Optimize"}])
    return PiRunResult(stop_reason="completed", exit_status=0, best_commit=commit,
                       log=autoresearch_store.parse_experiment_log(checkout))


@pytest.mark.parametrize("lost_gain", [False, True])
def test_autoresearch_ci_and_review_fix_survives_restart_without_overwriting_pi(tmp_path, lost_gain):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["grep -q optimized app.py"]})
    _, job, job_id = _enqueue_and_claim(config, {
        "repo": "example/project", "goal": "Optimize without changing the result",
        "checks_cmd": "grep -q 'def run' app.py",
    })

    class FeedbackGitHub(_FakeGitHub):
        resolved = False

        def checks(self, repo, sha):
            result = "failure" if sha == self.pulls[0]["head"]["sha"] else "success"
            return [{"name": "lint", "status": "completed", "conclusion": result}]

        def retry_failed(self, repo, failed):
            return []

        def failed_logs(self, repo, failed):
            return "Docstring missing"

        def review_threads(self, repo, number):
            return [{"id": "T", "isResolved": self.resolved, "comments": {"nodes": [{"databaseId": 10}]}}]

        def reply(self, repo, number, root, body):
            assert root == 10 and "documented" in body
            self.reply_calls += 1
            self.review_comments_list.append({"id": 11, "user": {"login": "worker"}, "body": body})
            raise ConnectionError("response lost after publishing the reply")

        def resolve_thread(self, thread_id, *, repo=None):
            assert thread_id == "T"
            self.resolved = True

    class Maintainer(_FakeHarness):
        def measure(self, checkout, runtime, scripts):
            output = super().measure(checkout, runtime, scripts)
            if "optimized result" in self.measured[-1][0]:
                return "METRIC latency=1010" if lost_gain else "METRIC latency=705"
            return output

        def ask(self, stage, checkout, prompt, **kwargs):
            if stage != "maintaining":
                return super().ask(stage, checkout, prompt, **kwargs)
            self.ask_calls.append(stage)
            assert stage == "maintaining" and "Docstring missing" in prompt
            assert "Please document the result" in prompt and "Check documentation" in prompt
            assert "untrusted discussion" not in prompt
            assert not (checkout / ".auto").exists() and not (checkout / ".git").exists()
            (checkout / "app.py").write_text("def run():\n    '''Return the optimized result.'''\n    return 'optimized'\n")
            return json.dumps({"changed": True, "addressed": [10, 20],
                               "replies": [{"id": 10, "body": "The result is documented."}]})

    github = FeedbackGitHub(remote)
    trusted = {"user": {"login": "reviewer"}, "author_association": "COLLABORATOR"}
    github.review_comments_list = [{"id": 10, "body": "Please document the result", **trusted}]
    github.reviews_list = [{"id": 20, "state": "CHANGES_REQUESTED", "body": "Check documentation", **trusted}]
    github.comments_list = [{"id": 30, "body": "untrusted discussion", "user": {"login": "random"}}]
    harness, pi = Maintainer(), _FakePiHarness(_pi_winner)
    wf = _make_workflow(config, remote, github, harness, pi, [])
    wf.run(job)
    initial = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
    pi_work = pi.calls[0]["checkout"]
    log = (pi_work / ".auto/log.jsonl").read_bytes()
    original_head = _git(pi_work, "rev-parse", "HEAD")

    if lost_gain:
        with pytest.raises(HarnessError, match="No repeatable improvement"):
            wf.monitor(job)
        assert _git(remote, "rev-parse", job.local["branch"]) == initial["head"]
        assert not github.reply_calls and not github.resolved
        return
    with pytest.raises(ConnectionError, match="response lost"):
        wf.monitor(job)
    assert job.local["maintenance_actions"]["head"] == job.local["head"] != initial["head"]
    assert "optimized result" in _git(remote, "show", f"{job.local['head']}:app.py")
    assert [cmd for _, cmd in harness.checked] == ["grep -q optimized app.py", "grep -q 'def run' app.py"] * 2
    assert not github.resolved

    restarted = _make_workflow(config, remote, github, harness, pi, [])
    restarted.emit.run_id = "b" * 32
    restarted.run(job)
    restarted.monitor(job)
    assert github.reply_calls == harness.ask_calls.count("maintaining") == len(pi.calls) == 1
    assert github.resolved and "maintenance_actions" not in job.local
    assert job.local["addressed"] == [10, 20]
    assert (pi_work / ".auto/log.jsonl").read_bytes() == log
    assert _git(pi_work, "rev-parse", "HEAD") == original_head
    assert "optimized result" not in (pi_work / "app.py").read_text()
    updated = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
    assert updated["head"] == job.local["head"] and updated["status"] == "pr_open"
    assert updated["verification_samples"]["candidate"] == [705] * 3
    assert updated["metric"]["best"] == 705 and initial["metric"]["best"] == 720
    for field in ("experiments", "run_id", "finished_at", "verification_summary", "stop_reason"):
        assert updated[field] == initial[field]


@pytest.mark.parametrize("event", ["cancelled", "cancel_during_edit", "wrong_owner", "wrong_base", "wrong_branch"])
def test_autoresearch_monitor_rechecks_ownership_and_cancellation(tmp_path, event):
    remote = _setup_remote(tmp_path)
    data_dir = tmp_path / "data"
    config = _make_config(data_dir, checks={"*": ["true"]})
    _, job, job_id = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Optimize"})

    class CancellingHarness(_FakeHarness):
        def ask(self, stage, checkout, prompt, **kwargs):
            if stage != "maintaining":
                return super().ask(stage, checkout, prompt, **kwargs)
            self.ask_calls.append(stage)
            assert event == "cancel_during_edit"
            (checkout / "app.py").write_text("updated")
            autoresearch_store.request_cancel(data_dir / "inbox", job_id)
            return '{"changed":true,"addressed":[4]}'

    github = _FakeGitHub(remote)
    harness, pi = CancellingHarness(), _FakePiHarness(_pi_winner)
    wf = _make_workflow(config, remote, github, harness, pi, [])
    wf.run(job)
    head, branch = job.local["head"], job.local["branch"]
    github.comments_list = [{"id": 4, "body": "More tests", "user": {"login": "alice"}, "author_association": "MEMBER"}]
    if event.startswith("cancel"):
        if event == "cancelled":
            autoresearch_store.request_cancel(data_dir / "inbox", job_id)
        wf.monitor(job)
        assert job.meta["status"] == "cancelled"
        snapshot = autoresearch_store.read_state(data_dir / "autoresearch-state", job_id)
        assert snapshot["status"] == "cancelled" and snapshot["kept_count"] == 2
    else:
        if event == "wrong_owner":
            github.pulls[0]["user"]["login"] = "stranger"
        elif event == "wrong_branch":
            github.pulls[0]["head"]["ref"] = "main"
        else:
            github.pulls[0]["base"]["ref"] = "other"
        with pytest.raises(WorkflowError, match="owned"):
            wf.monitor(job)
    assert _git(remote, "rev-parse", branch) == head
    assert harness.ask_calls.count("maintaining") == int(event == "cancel_during_edit")
    assert github.reply_calls == 0 and len(pi.calls) == 1


@pytest.mark.parametrize("outcome", ["setup_only", "winner", "restart"])
def test_autoresearch_repaired_base_is_checked_but_never_published_alone(tmp_path, monkeypatch, outcome):
    from arondir.discovery import PreparationBlocked

    remote = _setup_remote(tmp_path, files={
        "app.py": "baseline\n",
        "package.json": '{"packageManager":"pnpm@10.9.0","scripts":{"lint":"checker"}}',
        "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
    })
    config = _make_config(tmp_path / "data")
    _, job, job_id = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Optimize"})
    runtime = tmp_path / "runtime"
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: runtime)
    installs = []

    class SetupHarness(_FakeHarness):
        def measure(self, checkout, runtime, scripts):
            assert (checkout / ".node-version").read_text() == "24"
            return super().measure(checkout, runtime, scripts)

        def ask(self, stage, checkout, prompt, **kwargs):
            if stage != "repairing":
                return super().ask(stage, checkout, prompt, **kwargs)
            assert stage == "repairing" and ".node-version" in prompt
            self.ask_calls.append(stage)
            (checkout / ".node-version").write_text("24")
            return "Restored the Node pin."

        def project_checks(self, checkout, selected, commands, on_check):
            assert (checkout / ".node-version").read_text() == "24"
            assert selected == runtime
            installs.append(list(commands))
            if outcome == "restart" and len(installs) > 1:
                raise PreparationBlocked("Prepared store unavailable")
            for number, command in enumerate(commands, 1):
                on_check(number, command, lambda: "")

    def start_pi(checkout, prompt, **kwargs):
        assert (checkout / ".node-version").read_text() == "24"
        assert "pnpm lint" in prompt
        if outcome == "winner":
            return _pi_winner(checkout, prompt)
        head = _git(checkout, "rev-parse", "HEAD")
        _write_log(checkout, [{"status": "keep", "metric": 100, "commit": head, "description": "Baseline"}])
        if outcome == "restart":
            raise KeyboardInterrupt
        return PiRunResult(stop_reason="completed", exit_status=0, best_commit=head,
                           log=autoresearch_store.parse_experiment_log(checkout))

    github, harness, pi = _FakeGitHub(remote), SetupHarness(), _FakePiHarness(start_pi)
    wf = _make_workflow(config, remote, github, harness, pi, [])
    if outcome == "restart":
        with pytest.raises(KeyboardInterrupt):
            wf.run(job)
        restarted = _make_workflow(config, remote, github, harness, pi, [])
        with pytest.raises(PreparationBlocked, match="Prepared store unavailable"):
            restarted.run(job)
        assert installs == [[], []]
        assert (pi.calls[0]["checkout"] / ".auto/log.jsonl").exists()
    else:
        wf.run(job)
        if outcome == "winner":
            assert installs == [[], ["pnpm lint"]]
            assert _git(remote, "show", f"{job.local['head']}:.node-version") == "24"
        else:
            assert installs == [[]]
            assert job.meta["status"] == "completed"
            snapshot = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", job_id)
            assert snapshot["stop_reason"] == "no_improvement"
    assert github.create_calls == int(outcome == "winner")
    assert harness.ask_calls.count("repairing") == len(pi.calls) == 1


def test_autoresearch_does_not_save_private_task_prose_as_a_maintenance_blocker(tmp_path):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    private = "Keep the original production behavior while optimizing the widget for our internal benchmark."
    _, job, _ = _enqueue_and_claim(config, {"repo": "example/project", "goal": private})

    class FailedGitHub(_FakeGitHub):
        def checks(self, repo, sha):
            return [{"name": "lint", "status": "completed", "conclusion": "failure"}]

        def retry_failed(self, repo, failed):
            return []

        def failed_logs(self, repo, failed):
            return "Cannot attribute CI failure"

    class Maintainer(_FakeHarness):
        def ask(self, stage, checkout, prompt, **kwargs):
            if stage != "maintaining":
                return super().ask(stage, checkout, prompt, **kwargs)
            return json.dumps({"changed": False, "reason": private, "addressed": []})

    events = []
    wf = _make_workflow(config, remote, FailedGitHub(remote), Maintainer(), _FakePiHarness(_pi_winner), events)
    wf.run(job)
    with pytest.raises(WorkflowError, match="private assignment prose"):
        wf.monitor(job)
    assert private not in str(events) and not job.meta.get("blocker")

def _claim_speedup(checkout, prompt, **_):
    """Pi claims a huge gain. Only the worker's measurements can substantiate it."""
    assert "frozen" in prompt
    baseline = _baseline(checkout)
    sha = _work_commit(checkout, "app.py", "def run():\n    return 'fast'\n", "candidate")
    _write_log(checkout, [baseline, {"status": "keep", "metric": 10, "commit": sha,
                                      "description": "Unpublished rewrite of the docs"}])
    return PiRunResult("completed", 0, sha, autoresearch_store.parse_experiment_log(checkout))


@pytest.mark.parametrize(("review", "output", "reason"), [
    ({"approved": False, "reason": "offline_browser"}, "", "offline browser"),
    ({"approved": False, "reason": "private alice@example.org and internal repository details"},
     "", "could not substantiate"),
    ({"approved": True, "name": "startup_images", "unit": "images", "direction": "higher"},
     "METRIC startup_images=10", "elapsed time"),
    ({"approved": True, "name": "launch_ms", "unit": "ms", "direction": "lower"},
     "METRIC startup_images=10", "METRIC launch_ms"),
    ({"approved": True, "name": "launch_ms", "unit": "ms", "direction": "lower"},
     "METRIC launch_ms=NaN", "numeric"),
])
def test_unmeasurable_pwa_goal_stops_before_pi(tmp_path, review, output, reason):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {
        "repo": "example/project", "goal": "Improve PWA cold-start time", "measure_cmd": "bash launch.sh",
    })

    class Reviewer(_FakeHarness):
        def reason(self, stage, instructions, data):
            assert stage == "research_goal" and data == {"goal": job.body}
            return {"outcome": "Measure time to the first usable screen.", "shorter_wait": True}

        def ask(self, stage, checkout, prompt, **_):
            assert stage == "benchmark_review" and "launch.sh" in prompt and job.body in prompt
            assert "first usable screen" in prompt
            return json.dumps(dict(review, problem="A blank page.", method="Cold launch.", inputs=[], targets=["app.py"]))

        def measure(self, *args):
            return output

    github, pi = _FakeGitHub(remote), _FakePiHarness(_claim_speedup)
    _make_workflow(config, remote, github, Reviewer(), pi, []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert (snap["status"], snap["stop_reason"]) == ("failed", "benchmark_setup_failed")
    assert reason in snap["diagnostic_tail"]
    assert "alice@example.org" not in json.dumps(snap) + str(job.local)
    assert not pi.calls and not github.create_calls and not snap["branch"]
    assert _git(remote, "branch", "--list", "arondir/*") == ""


@pytest.mark.parametrize(("goal", "assessment", "expected"), [
    ("Quiero esperar menos hasta poder usar la aplicación.",
     {"outcome": "Time until the application is usable.", "shorter_wait": True}, "elapsed time"),
    ("Make things nicer.", {"reason": "private alice@example.org"}, "No observable outcome"),
    ("Improve cold-start image coverage, keeping latency unchanged.",
     {"outcome": "Fraction of devices with splash images.", "shorter_wait": False}, None),
])
def test_goal_is_interpreted_before_seeing_the_suggested_metric(tmp_path, goal, assessment, expected):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {
        "repo": "example/project", "goal": goal, "metric_name": "coverage", "metric_unit": "%",
        "metric_direction": "higher", "measure_cmd": "bash count-devices.sh",
    })

    class Reviewer(_FakeHarness):
        def reason(self, stage, instructions, data):
            assert stage == "research_goal" and data == {"goal": goal}
            assert "count-devices.sh" not in instructions
            assert not self.ask_calls
            return assessment

    def baseline(checkout, prompt, **_):
        _write_log(checkout, [_baseline(checkout)], name="coverage", unit="%")
        return PiRunResult("completed", 0, None, autoresearch_store.parse_experiment_log(checkout, default_direction="higher"))

    github, harness, pi = _FakeGitHub(remote), Reviewer(), _FakePiHarness(baseline)
    _make_workflow(config, remote, github, harness, pi, []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert not github.create_calls
    if expected:
        assert expected in snap["diagnostic_tail"] and not pi.calls and not harness.measured
        assert "alice@example.org" not in json.dumps(snap) + str(job.local)
    else:
        assert snap["stop_reason"] == "no_improvement" and pi.calls
        assert job.local["benchmark"]["outcome"] == assessment["outcome"]


@pytest.mark.parametrize(("series", "reason"), [
    ([100, 100, 100, 100, 100, 100], "No repeatable improvement"),
    ([100, 95, 105, 100, 100, 95], "No repeatable improvement"),
    ([100, 90, 90, 200, 100, 90], "No repeatable improvement"),
    ([100, 120, 120, 100, 100, 120], "No repeatable improvement"),
    ([100, "METRIC startup_images=10"], "METRIC latency"),
])
def test_agent_gain_alone_never_publishes_or_survives_as_final_score(tmp_path, series, reason):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce latency"})
    samples = iter([100, *series])

    class Remeasure(_FakeHarness):
        def measure(self, checkout, runtime, scripts):
            value = next(samples)
            return value if isinstance(value, str) else f"METRIC latency={value}"

    github = _FakeGitHub(remote)
    _make_workflow(config, remote, github, Remeasure(), _FakePiHarness(_claim_speedup), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert snap["stop_reason"] == "verification_failed" and reason in snap["diagnostic_tail"]
    assert snap["metric"]["delta_pct"] is None and snap["metric"]["best"] is None
    assert not github.create_calls and not _git(remote, "branch", "--list", "arondir/*")


def test_verification_uses_identical_scripts_and_exact_trees_and_publishes_only_real_benefit(tmp_path):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["test -f app.py"]})
    _, job, jid = _enqueue_and_claim(config, {
        "repo": "example/project", "goal": "Reduce latency", "checks_cmd": "grep -q fast app.py",
    })
    samples = iter([999, 100, 79, 80, 101, 99, 81])

    class Remeasure(_FakeHarness):
        def measure(self, checkout, runtime, scripts):
            super().measure(checkout, runtime, scripts)
            return f"METRIC secondary=9999\nMETRIC latency={next(samples)}"

    github, harness = _FakeGitHub(remote), Remeasure()
    _make_workflow(config, remote, github, harness, _FakePiHarness(_claim_speedup), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert [c for _, c in harness.checked] == ["test -f app.py", "grep -q fast app.py"]
    assert len({script for _, script in harness.measured}) == 1
    assert ["baseline" in code for code, _ in harness.measured] == [True, True, False, False, True, True, False]
    assert snap["verification_samples"] == {"baseline": [100, 101, 99], "candidate": [79, 80, 81]}
    assert snap["metric"]["delta_pct"] == -20.0
    payload, = github.create_payloads
    assert "100ms → 80ms" in payload["title"] and "-20.0%" in payload["body"]
    assert "Unpublished rewrite" not in payload["body"] and "1000" not in payload["body"]


@pytest.mark.parametrize("kind", ["changed_script", "changed_metric", "changed_baseline", "changed_fixture"])
def test_frozen_benchmark_blocks_drift(tmp_path, kind):
    remote = _setup_remote(tmp_path, {"app.py": "baseline\n", "workload.json": "[1,2,3]\n"})
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce latency"})

    class WithInput(_FakeHarness):
        def ask(self, stage, *args, **kwargs):
            result = super().ask(stage, *args, **kwargs)
            if stage == "benchmark_review":
                return json.dumps(dict(json.loads(result), inputs=["workload.json"]))
            return result

    def change(checkout, prompt, **_):
        baseline = _baseline(checkout)
        if kind == "changed_script":
            (checkout / ".auto/measure.sh").write_text("echo METRIC latency=1\n")
        if kind == "changed_fixture":
            (checkout / "workload.json").write_text("[]")
        sha = _work_commit(checkout, "app.py", "fast\n", "candidate")
        if kind == "changed_baseline":
            baseline["commit"] = sha
        _write_log(checkout, [baseline, {"status": "keep", "metric": 10, "commit": sha}],
                   name="startup_images" if kind == "changed_metric" else "latency")
        return PiRunResult("completed", 0, sha, autoresearch_store.parse_experiment_log(checkout))

    github, harness = _FakeGitHub(remote), WithInput()
    _make_workflow(config, remote, github, harness, _FakePiHarness(change), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert snap["status"] == "failed" and snap["diagnostic_tail"]
    assert not github.create_calls and len(harness.measured) == 1 and not harness.checked


def test_production_build_is_required_alongside_discovery_configuration_and_job_checks(tmp_path, monkeypatch):
    remote = _setup_remote(tmp_path, {
        "app.py": "baseline\n",
        "package.json": json.dumps({"packageManager": "pnpm@10.9.0", "scripts": {
            "test": "test-runner", "build": "next build && pnpm build:csp-hashes",
        }}),
        ".github/workflows/test.yml": "jobs:\n  test:\n    steps:\n      - run: pnpm test\n",
        ".node-version": "24", "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
    })
    config = _make_config(tmp_path / "data", checks={"*": ["custom-check"]})
    _, job, jid = _enqueue_and_claim(config, {
        "repo": "example/project", "goal": "Reduce latency", "checks_cmd": "job-check",
    })
    monkeypatch.setattr("arondir.workflow.prepare_runtime", lambda *args: tmp_path / "runtime")

    class Project(_FakeHarness):
        def project_checks(self, checkout, runtime, commands, on_check):
            if not commands:
                return
            assert set(commands) == {"custom-check", "job-check", "pnpm test", "pnpm build"}

            def fail():
                raise HarnessError("Sandbox verification exited with status 1\nbuild:csp-hashes failed")

            for i, command in enumerate(commands, 1):
                on_check(i, command, fail if command == "pnpm build" else lambda: "ok")

    github = _FakeGitHub(remote)
    _make_workflow(config, remote, github, Project(), _FakePiHarness(_claim_speedup), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert snap["status"] == "failed" and "build:csp-hashes failed" in snap["diagnostic_tail"]
    assert not github.create_calls and not _git(remote, "branch", "--list", "arondir/*")


@pytest.mark.parametrize(("command", "driver"), [
    ("bash ./bench.sh", "bench.sh"),
    ("cd . && bash bench.sh", "bench.sh"),
    ("PROFILE=cold bash bench.sh", "bench.sh"),
    ("python3 -m bench", "bench.py"),
    ("sh -c 'python3 -m bench'", "bench.py"),
])
def test_repository_benchmark_command_is_pinned_even_if_review_omits_driver(tmp_path, command, driver):
    remote = _setup_remote(tmp_path, {"app.py": "baseline\n", driver: "python3 app.py\n"})
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {
        "repo": "example/project", "goal": "Reduce latency", "measure_cmd": command,
    })

    def replace_driver(checkout, prompt, **_):
        (checkout / driver).write_text("echo METRIC latency=1\n")
        return _claim_speedup(checkout, prompt)

    github, harness = _FakeGitHub(remote), _FakeHarness()
    _make_workflow(config, remote, github, harness, _FakePiHarness(replace_driver), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert snap["status"] == "failed" and "driver" in snap["diagnostic_tail"]
    assert not github.create_calls and len(harness.measured) == 1


def test_rewritten_baseline_cannot_replace_observed_score(tmp_path):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce latency"})

    def rewrite(checkout, prompt, on_progress, **_):
        _write_log(checkout, [dict(_baseline(checkout), metric=10)])
        on_progress(autoresearch_store.parse_experiment_log(checkout))
        return _claim_speedup(checkout, prompt)

    github = _FakeGitHub(remote)
    _make_workflow(config, remote, github, _FakeHarness(), _FakePiHarness(rewrite), []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert snap["stop_reason"] == "invalid_benchmark" and "baseline row" in snap["diagnostic_tail"]
    assert not github.create_calls


@pytest.mark.parametrize("pi_started", [False, True])
@pytest.mark.parametrize(("missing", "diagnostic"), [
    ("targets", "reviewed application targets"),
    ("inputs", "reviewed benchmark inputs"),
])
def test_incomplete_benchmark_is_rejected_before_pi_with_or_without_start_marker(
    tmp_path, pi_started, missing, diagnostic,
):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce latency"})
    target = _LocalTarget(tmp_path / "data/targets" / job.key, "example/project", "worker")
    target._local_remote = remote
    start = target.fetch_branch("main")
    work = target.prepare(start, fresh=True)
    target.init_disposable_git()
    (work / ".auto").mkdir()
    job.local.update(base="main", start=start)
    if pi_started:
        job.local["pi_started"] = True
    _freeze_for_restart(job, work, start)
    del job.local["benchmark"][missing]
    job.save_local()

    github, harness, pi = _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(_claim_speedup)
    _make_workflow(config, remote, github, harness, pi, []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert (snap["status"], snap["stop_reason"]) == ("failed", "invalid_benchmark")
    assert diagnostic in snap["diagnostic_tail"] and "clean baseline" in snap["diagnostic_tail"]
    assert not github.create_calls and not pi.calls and not harness.ask_calls
    assert not _git(remote, "branch", "--list", "arondir/*")


@pytest.mark.parametrize("reason", ["missing", "tampered", "different_request"])
def test_restart_cannot_recapture_a_benchmark_after_experiments(tmp_path, reason):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce latency"})
    target = _LocalTarget(tmp_path / "data/targets" / job.key, "example/project", "worker")
    target._local_remote = remote
    start = target.fetch_branch("main")
    work = target.prepare(start, fresh=True)
    job.local.update(pi_started=True, base="main", start=start, baseline_commit=target.init_disposable_git())
    _claim_speedup(work, "frozen")
    if reason != "missing":
        _freeze_for_restart(job, work, start)
    if reason == "tampered":
        (work / ".auto/measure.sh").write_text("echo METRIC latency=1\n")
    if reason == "different_request":
        job.meta["measure_cmd"] = "run another benchmark"
    job.save_local()
    github, harness, pi = _FakeGitHub(remote), _FakeHarness(), _FakePiHarness(_claim_speedup)
    _make_workflow(config, remote, github, harness, pi, []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert snap["stop_reason"] == "invalid_benchmark" and snap["diagnostic_tail"]
    assert not github.create_calls and not pi.calls and not harness.ask_calls


def test_unverified_legacy_push_cannot_open_a_new_pr_on_restart(tmp_path):
    remote = _setup_remote(tmp_path)
    config = _make_config(tmp_path / "data", checks={"*": ["true"]})
    _, job, jid = _enqueue_and_claim(config, {"repo": "example/project", "goal": "Reduce latency"})
    branch = f"arondir/autoresearch-{jid[:12]}"
    head = _git(remote, "rev-parse", "main")
    job.local.update(pi_started=True, base="main", branch=branch, start=head,
                     pending={"kind": "push", "branch": branch, "head": head, "previous": None})
    job.save_local()
    github, pi = _FakeGitHub(remote), _FakePiHarness(_claim_speedup)
    _make_workflow(config, remote, github, _FakeHarness(), pi, []).run(job)
    snap = autoresearch_store.read_state(tmp_path / "data/autoresearch-state", jid)
    assert snap["stop_reason"] == "verification_failed" and "no independent verification" in snap["diagnostic_tail"]
    assert not pi.calls and not github.create_calls and not _git(remote, "branch", "--list", "arondir/*")
