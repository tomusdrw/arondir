# Staged GitHub Issue Workflow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement an opt-in, per-repository staged GitHub issue workflow (`specs`-backed auto-intake, `Ref #N` beta PRs, `arondir-bot` review gate + auto-merge, natural-language `in_beta` intent triage, and `Closes #N` release PRs) without changing behavior for non-opted-in repositories.

**Architecture:** Configuration lives under `[issues]` in `arondir.toml` with three orthogonal per-repo allowlists (`auto_intake_repos`, `staged_repos`, `auto_merge_repos`). Each assigned issue maps to one spec file in `specs` (`<owner>--<repo>/requirements/issue-<N>.md`) whose YAML frontmatter tracks `delivery_mode`, `delivery_stage`, `stage_round`, `merged_prs`, `beta_comment_id`, and `last_seen_comment_id`. Natural-language collaborator replies during `in_beta` are classified by a dedicated, tool-free JSON triage module (`arondir/staged_issues.py`) using `local_model.request_json`.

**Tech Stack:** Python 3.11+, PyYAML, `tomllib`, `pytest`, GitHub REST/GraphQL via `gh` (`arondir/github.py`), OpenAI-compatible JSON completion (`arondir/local_model.py`).

**Spec:** [docs/superpowers/specs/2027-01-01-staged-issue-workflow-design.md](../specs/2027-01-01-staged-issue-workflow-design.md)

## Global Constraints

- Per-repository opt-in only: repositories outside `[issues]` allowlists must see zero behavior change in intake, PR body (`Closes`), auto-merge, `GitHub.closing_issues` shape, or review fingerprints.
- Sandbox security invariant: `TargetGit` never exposes `.git` inside `work/`; prior merged PR diffs are extracted on the controller side (bounded to 32 KiB per prior PR / 64 KiB total, always preserving changed file paths).
- Live configuration ceiling: auto-merge authorization and `Ref #N` review linking are always checked against live `config["issues"]` at execution time.
- Collaborator trust boundary: only comments from `user.type == "User"`, login not ending in `[bot]`, falsy `performed_via_github_app`, `login != actor`, and `author_association in {"OWNER", "MEMBER", "COLLABORATOR"}` may trigger `in_beta` triage.
- Conservative release safety: `release` is accepted only with `confidence == "high"`; any lower confidence deterministically downgrades to a polite confirmation `reply`.
- All new/modified UI/timeline code must pass `uv run pytest -q` including `tests/test_ui_consistency.py`.

## Review Focus

1. Ambiguous or low/medium-confidence collaborator approval in `in_beta` ("looks good so far, still testing") must deterministically downgrade `release` to a polite confirmation `reply` without opening a PR — pinned in Task 6 (`test_triage_downgrades_non_high_confidence_release_to_reply`).
2. Crash mid-transition after posting `<!-- arondir-beta-round:1 -->` or `<!-- arondir-beta-reply:N -->` before `specs` push commits must recover idempotently without double-posting or re-triaging — pinned in Task 5 (`test_beta_transition_recovers_without_double_posting_comment`) and Task 6 (`test_triage_reply_recovers_without_double_posting`).
3. Auto-merge race after `arondir-bot` requests changes and `mikemagix` pushes a fix on a repo without GitHub branch protection must block until `arondir-bot` posts `APPROVED` on the exact new `head` SHA — pinned in Task 5 (`test_spec_auto_merge_requires_app_approval_on_current_head`).
4. Untrusted external user or bot comments on a public repo's `in_beta` issue must be ignored with zero LLM calls, while casual maintainer chatter ("checking tomorrow") returns `wait`, advances `last_seen_comment_id`, and posts nothing — pinned in Task 6 (`test_monitor_beta_ignores_untrusted_and_bot_comments`, `test_monitor_beta_wait_advances_cursor_without_comment`).
5. Non-opted-in repository opening a PR with `Ref #12` or `See #34` must not fetch referenced issues, must keep `GitHub.closing_issues` keys unchanged, and must keep `_review_fingerprint` identical — pinned in Task 7 (`test_review_ignores_ref_issues_for_non_staged_repo`).

---

## File Structure

- **Modify `arondir/config.py`**, **`arondir/config_schema.py`**: `[issues]` config validation, group expansion, and schema entries (editable via `config_editor.py`).
- **Modify `arondir/github.py`**: `parse_referenced_issue_numbers`, `GitHub.referenced_issues`, `GitHub.add_label`, `GitHub.remove_label`, `GitHub.pull_files`.
- **Modify `arondir/coordination.py`**, **`arondir/cli.py`**: staged frontmatter fields in `CONTROL`/`_meta`, `in_beta` in `_monitorable`, `Store.sync_issue_intake`, and `run`/`missing_intake` wiring.
- **Modify `arondir/targetgit.py`**, **`arondir/workflow.py`**: controller-side `TargetGit.commit_summary`, multi-round branch naming, `Ref` vs `Closes` in `_open_pull`, `_adopt_issue_pull` branch fallback, stage-aware prompts, and `_monitor_implementation` dispatch to `_monitor_beta`.
- **Modify `arondir/maintenance.py`**: live-config spec auto-merge authorization, `arondir-bot` `head`-SHA approval gate, shared `_complete_merged_pull` (`in_beta` vs `release` completion), and Round 2+ closed-PR return to `in_beta`.
- **Create `arondir/staged_issues.py`**: authorized comment filtering, tool-free JSON intent triage (`local_model.request_json`), safety downgrade, and crash-safe action execution (`wait`, `reply`, `iterate`, `release`).
- **Modify `arondir/review.py`**, **`arondir/default_rules/closing-issues.md`**, **`arondir/dashboard_timeline.py`**: `staged_repos`-gated `Ref #N` linking in reviews, non-closing issue guidance in `closing-issues.md`, and `in_beta`/`issue_closed` timeline labels.

---

### Task 1: `[issues]` configuration, schema, and validation

**Files:**
- Modify: `arondir/config.py:200-353`
- Modify: `arondir/config_schema.py:45-100`
- Test: `tests/test_staged_issues_config.py`

**Interfaces:**
- Consumes: `expand_groups`, `MERGE_METHODS` in `arondir/config.py`; `_table`, `_field` in `arondir/config_schema.py`.
- Produces: normalized `config["issues"]` dict with keys `auto_intake_repos: list[str]`, `staged_repos: list[str]`, `auto_merge_repos: list[str]`, `auto_merge_require_checks: bool`, `merge_check_settle_seconds: int`, `default_merge_method: str`, `beta_label: str`.

- [ ] **Step 1: Write failing tests in `tests/test_staged_issues_config.py`**

```python
from pathlib import Path
import pytest
from arondir import config


BASE = """
owner = "mikemagix"
allowed_repos = ["org/app", "org/legacy"]
specs_url = "https://github.com/org/specs.git"

[endpoints.local]
url = "http://127.0.0.1:8080/v1"

[models.default]
endpoint = "local"
model = "test-model"

[routing]
default = "default"
"""


def test_issues_defaults_when_omitted(tmp_path: Path):
    parsed = config.parse(BASE, tmp_path / "arondir.toml", strict=True)
    assert parsed["issues"] == {
        "auto_intake_repos": [],
        "staged_repos": [],
        "auto_merge_repos": [],
        "auto_merge_require_checks": True,
        "merge_check_settle_seconds": 60,
        "default_merge_method": "squash",
        "beta_label": "in-beta",
    }


def test_issues_expands_groups_and_validates_ceiling(tmp_path: Path):
    text = BASE + """
[repo_groups]
ai = ["org/app"]

[issues]
auto_intake_repos = ["group:ai"]
staged_repos = ["org/app"]
auto_merge_repos = ["group:ai"]
default_merge_method = "rebase"
merge_check_settle_seconds = 15
auto_merge_require_checks = false
beta_label = ""
"""
    parsed = config.parse(text, tmp_path / "arondir.toml", strict=True)
    assert parsed["issues"]["auto_intake_repos"] == ["org/app"]
    assert parsed["issues"]["staged_repos"] == ["org/app"]
    assert parsed["issues"]["auto_merge_repos"] == ["org/app"]
    assert parsed["issues"]["default_merge_method"] == "rebase"
    assert parsed["issues"]["merge_check_settle_seconds"] == 15
    assert parsed["issues"]["auto_merge_require_checks"] is False
    assert parsed["issues"]["beta_label"] == ""


def test_issues_auto_intake_requires_specs_url(tmp_path: Path):
    text = BASE.replace('specs_url = "https://github.com/org/specs.git"', "") + """
[issues]
auto_intake_repos = ["org/app"]
"""
    with pytest.raises(ValueError, match="issues.auto_intake_repos requires specs_url"):
        config.parse(text, tmp_path / "arondir.toml", strict=True)


def test_issues_rejects_outside_allowed_repos_and_bad_label(tmp_path: Path):
    outside = BASE + '\n[issues]\nstaged_repos = ["other/repo"]\n'
    with pytest.raises(ValueError, match="outside allowed_repos"):
        config.parse(outside, tmp_path / "arondir.toml", strict=True)

    bad_label = BASE + '\n[issues]\nbeta_label = "bad\\nlabel"\n'
    with pytest.raises(ValueError, match="issues.beta_label"):
        config.parse(bad_label, tmp_path / "arondir.toml", strict=True)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_staged_issues_config.py -v`
Expected: FAIL (`KeyError: 'issues'` / schema rejects unknown `[issues]` table).

- [ ] **Step 3: Implement `_validate_issues(settings, repo_groups, allowed, *, specs_url)` in `arondir/config.py` and add `issues` table to `SCHEMA` in `arondir/config_schema.py`**

Validate exact recognized keys, expand `auto_intake_repos` / `staged_repos` / `auto_merge_repos` with `expand_groups(..., ceiling=allowed)`, check `auto_intake_repos` requires non-empty `specs_url`, check `auto_merge_require_checks` is `bool`, `merge_check_settle_seconds` is `int >= 0`, `default_merge_method in MERGE_METHODS`, and `beta_label` is `str` with `len <= 50` and no control chars (`ord(c) < 32`). Update `repo_groups` description in `config_schema.py` to list `[issues]` fields as well.

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_staged_issues_config.py tests/test_config_editor.py tests/test_repo_groups.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/config.py arondir/config_schema.py tests/test_staged_issues_config.py
git commit -m "feat(config): add per-repo [issues] staged workflow settings"
```

---

### Task 2: GitHub API helpers for referenced issues, labels, and PR files

**Files:**
- Modify: `arondir/github.py:25-150`, `arondir/github.py:645-750`, `arondir/github.py:905-1019`
- Test: `tests/test_staged_issues_github.py`

**Interfaces:**
- Consumes: `_strip_markdown_code`, `_normalize_closing_issue`, `_bound_closing_issues`, `GitHub.api`, `GitHub._items` in `arondir/github.py`.
- Produces:
  - `parse_referenced_issue_numbers(repo: str, *texts: str | None) -> list[int]`
  - `GitHub.referenced_issues(self, repo: str, number: int, pull: dict | None = None, *, exclude_numbers: Collection[int] = ()) -> list[dict]`
  - `GitHub.add_label(self, repo: str, number: int, label: str) -> None`
  - `GitHub.remove_label(self, repo: str, number: int, label: str) -> None`
  - `GitHub.pull_files(self, repo: str, number: int) -> list[dict]`

- [ ] **Step 1: Write failing tests in `tests/test_staged_issues_github.py`**

```python
from arondir.github import GitHub, parse_referenced_issue_numbers


def test_parse_referenced_issue_numbers_handles_keywords_urls_and_ignores_code():
    body = (
        "Ref #12\n"
        "Refs org/app#34\n"
        "Part of https://github.com/org/app/issues/56\n"
        "Relates to other/repo#99\n"
        "`Ref #77`\n"
        "```\nSee #88\n```\n"
        "See #12\n"
    )
    assert parse_referenced_issue_numbers("org/app", body) == [12, 34, 56]


def test_referenced_issues_excludes_closing_and_preserves_closing_issues_contract(monkeypatch):
    gh = GitHub()
    calls = []

    def fake_api(path, payload=None, **kwargs):
        calls.append((path, payload))
        return {
            "data": {
                "repository": {
                    "i0": {
                        "number": 42,
                        "url": "https://github.com/org/app/issues/42",
                        "title": "Beta feature",
                        "body": "Spec text",
                        "state": "OPEN",
                        "updatedAt": "2027-01-01T00:00:00Z",
                        "repository": {"nameWithOwner": "org/app"},
                        "labels": {"nodes": [{"name": "in-beta"}]},
                        "comments": {"nodes": []},
                    }
                }
            }
        }

    monkeypatch.setattr(gh, "api", fake_api)
    issues = gh.referenced_issues(
        "org/app", 7, {"title": "Add beta", "body": "Ref #10\nRef #42"}, exclude_numbers={10},
    )
    assert [i["number"] for i in issues] == [42]
    assert issues[0]["labels"] == ["in-beta"]
    assert "closing" not in issues[0]


def test_add_remove_label_and_pull_files_endpoints(monkeypatch):
    gh = GitHub()
    seen = []

    def fake_api(path, payload=None, *, method=None, **kwargs):
        seen.append((method, path, payload))
        return {}

    monkeypatch.setattr(gh, "api", fake_api)
    monkeypatch.setattr(gh, "_items", lambda path, **kw: [{"filename": "a.py", "patch": "@@ -1 +1 @@"}])
    gh.add_label("org/app", 42, "in-beta")
    gh.remove_label("org/app", 42, "in-beta")
    files = gh.pull_files("org/app", 7)
    assert seen == [
        (None, "repos/org/app/issues/42/labels", {"labels": ["in-beta"]}),
        ("DELETE", "repos/org/app/issues/42/labels/in-beta", None),
    ]
    assert files == [{"filename": "a.py", "patch": "@@ -1 +1 @@"}]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_staged_issues_github.py -v`
Expected: FAIL (`ImportError: cannot import name 'parse_referenced_issue_numbers'`).

- [ ] **Step 3: Implement helpers in `arondir/github.py`**

Add `_REFERENCED_KEYWORD_RE` matching `ref|refs|references|part\s+of|relates\s+to|see` (case-insensitive) followed by `[:\s]+` and same-repo `#N`, `owner/repo#N`, or full issue URL. Share a private `_fetch_issues_by_number(self, repo, numbers, *, limit=5)` helper between `closing_issues` and `referenced_issues` so `closing_issues` stays byte-for-byte compatible. Implement `add_label` (`POST repos/{repo}/issues/{number}/labels`), `remove_label` (`DELETE repos/{repo}/issues/{number}/labels/{quote(label, safe='')}`), and `pull_files` (`_items(f"repos/{repo}/pulls/{number}/files", endpoint="pulls.files")`).

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_staged_issues_github.py tests/test_review_closing_issues.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/github.py tests/test_staged_issues_github.py
git commit -m "feat(github): add referenced issue lookup, label helpers, and pull_files"
```

---

### Task 3: `specs` staged frontmatter, `in_beta` monitoring, and automatic issue intake

**Files:**
- Modify: `arondir/coordination.py:45-65`, `arondir/coordination.py:555-705`
- Modify: `arondir/cli.py:80-100`, `arondir/cli.py:595-615`
- Test: `tests/test_staged_issues_coordination.py`

**Interfaces:**
- Consumes: `config["issues"]` (Task 1), `GitHub.assigned_issue_urls` / `GitHub.assigned` / `GitHub.issue` in `arondir/github.py`.
- Produces:
  - `CONTROL` fields in `arondir/coordination.py`: `delivery_mode`, `delivery_stage`, `stage_round`, `merged_prs`, `beta_comment_id`, `last_seen_comment_id`, `auto_merge`.
  - `Store._monitorable(job)` returning `True` when `delivery_mode == "staged"` and `implementation_status == "in_beta"` (and not terminal).
  - `Store.sync_issue_intake(self, github) -> list[str]` returning created spec paths in `specs`.

- [ ] **Step 1: Write failing tests in `tests/test_staged_issues_coordination.py`**

```python
from pathlib import Path
import subprocess
import pytest
from arondir.coordination import Job, Store


def _init_specs_repo(tmp_path: Path) -> str:
    remote = tmp_path / "specs.git"
    work = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True)
    subprocess.run(["git", "clone", str(remote), str(work)], check=True)
    (work / "README.md").write_text("specs\n")
    subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-m", "init"],
        check=True,
    )
    subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/main"], check=True)
    return str(remote)


class FakeGitHub:
    def __init__(self, issues):
        self._issues = issues

    def assigned(self, repo, login):
        return [i for i in self._issues if i["repo"] == repo]

    def issue(self, repo, number):
        return next(i for i in self._issues if i["repo"] == repo and i["number"] == number)


def test_sync_issue_intake_creates_staged_spec_and_skips_known(tmp_path: Path):
    specs_url = _init_specs_repo(tmp_path)
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "specs_url": specs_url,
        "specs_branch": "main",
        "data_dir": str(tmp_path / "state"),
        "scan_limit": 20,
        "issues": {
            "auto_intake_repos": ["org/app"],
            "staged_repos": ["org/app"],
            "auto_merge_repos": ["org/app"],
        },
    }
    store = Store(cfg, lambda *a, **kw: None)
    gh = FakeGitHub([{
        "repo": "org/app",
        "number": 42,
        "state": "open",
        "title": "Add search\nwith newline",
        "html_url": "https://github.com/org/app/issues/42",
        "assignees": [{"login": "mikemagix"}],
    }])
    created = store.sync_issue_intake(gh)
    assert created == ["org--app/requirements/issue-42.md"]
    # Second sync is a no-op because known_issue_urls includes it.
    assert store.sync_issue_intake(gh) == []

    job = store.next_job()
    assert job is not None
    assert job.meta["delivery_mode"] == "staged"
    assert job.meta["delivery_stage"] == "beta"
    assert job.meta["stage_round"] == 1
    assert job.meta["auto_merge"] is True


def test_in_beta_spec_is_monitorable_and_not_terminal(tmp_path: Path):
    cfg = {
        "owner": "mikemagix",
        "allowed_repos": ["org/app"],
        "specs_url": "",
        "data_dir": str(tmp_path / "state"),
    }
    store = Store(cfg, lambda *a, **kw: None)
    meta = store._meta({
        "work_type": "implementation",
        "target_repo": "org/app",
        "source_issue_url": "https://github.com/org/app/issues/42",
        "status": "in_progress",
        "claimed_by": "mikemagix",
        "implementation_status": "in_beta",
        "delivery_mode": "staged",
        "delivery_stage": "beta",
        "stage_round": 1,
        "beta_comment_id": 1001,
        "last_seen_comment_id": 1001,
        "merged_prs": [{
            "round": 1,
            "url": "https://github.com/org/app/pull/12",
            "number": 12,
            "head_sha": "a" * 40,
            "merge_commit_sha": "b" * 40,
            "merged_at": "2027-01-01T00:00:00Z",
            "title": "Add search behind beta",
        }],
    })
    job = Job(store, "k" * 64, meta, "Implement #42")
    assert not Store._is_terminal(job)
    assert Store._monitorable(job)
    assert not store._runnable(job)


def test_invalid_staged_frontmatter_rejected(tmp_path: Path):
    cfg = {"owner": "mikemagix", "allowed_repos": ["org/app"], "specs_url": "", "data_dir": str(tmp_path / "state")}
    store = Store(cfg, lambda *a, **kw: None)
    with pytest.raises(ValueError, match="delivery_mode"):
        store._meta({"target_repo": "org/app", "delivery_mode": "unknown"})
    with pytest.raises(ValueError, match="stage_round"):
        store._meta({"target_repo": "org/app", "delivery_mode": "staged", "stage_round": 0})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_staged_issues_coordination.py -v`
Expected: FAIL (`AttributeError: 'Store' object has no attribute 'sync_issue_intake'`).

- [ ] **Step 3: Implement frontmatter validation, `_monitorable`, `Store.sync_issue_intake`, and `cli.py` wiring**

In `arondir/coordination.py`:
- Add `delivery_mode`, `delivery_stage`, `stage_round`, `merged_prs`, `beta_comment_id`, `last_seen_comment_id`, `auto_merge` to `CONTROL` and validate them in `_meta()`.
- In `_monitorable(cls, job)`, include `stage == "in_beta" and job.meta.get("delivery_mode") == "staged"`.
- Implement `Store.sync_issue_intake(self, github)` under `self._specs_lock`: collect assigned open non-PR issues across `config["issues"]["auto_intake_repos"]` (bounded by `scan_limit`), read existing specs to build `known_issue_urls` (both active and terminal), sanitize single-line issue title, write `<owner>--<repo>/requirements/issue-<N>.md` with up to 3 push-conflict retries (re-scanning `known_issue_urls` after each conflict).

In `arondir/cli.py`:
- Call `store.sync_issue_intake(worker.github)` inside `worker.github_task("implementation")` before `store.next_job` in `run` (only when `not args.file and not inbox_only and config["specs_url"] and config.get("issues", {}).get("auto_intake_repos")`).
- In `missing_intake()`, skip issues whose repo matches `config.get("issues", {}).get("auto_intake_repos", [])`.

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_staged_issues_coordination.py tests/test_coordination.py tests/test_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/coordination.py arondir/cli.py tests/test_staged_issues_coordination.py
git commit -m "feat(specs): support staged frontmatter, in_beta monitoring, and auto issue intake"
```

---

### Task 4: Multi-round staged implementation, controller-extracted prior PR diffs, and `Ref #N` PR publishing

**Files:**
- Modify: `arondir/targetgit.py:115-200`
- Modify: `arondir/workflow.py:775-860`, `arondir/workflow.py:1390-1560`
- Test: `tests/test_staged_issues_workflow.py`

**Interfaces:**
- Consumes: `CONTROL` staged fields (`delivery_mode`, `delivery_stage`, `stage_round`, `merged_prs`) (Task 3), `GitHub.pull_files` (Task 2).
- Produces:
  - `TargetGit.commit_summary(self, sha: str, *, max_bytes: int = 32768) -> str | None`
  - `Workflow._prior_prs_context(self, job, target, repo) -> str`
  - `Workflow._stage_guidance(self, job, target, repo) -> str`
  - Round-aware branch naming (`arondir/{key[:20]}` round 1; `arondir/{key[:16]}-r{round}` round `>= 2`), `Ref {source}` vs `Closes {source}` in `_open_pull`, and `_recover_branch_pull` fallback in `_adopt_issue_pull`.

- [ ] **Step 1: Write failing tests in `tests/test_staged_issues_workflow.py`**

```python
from pathlib import Path
from arondir.targetgit import TargetGit
from arondir.workflow import Workflow


def test_targetgit_commit_summary_extracts_stat_and_bounded_diff(tmp_path: Path):
    # Given a controller repo with one commit modifying a.py (+large payload):
    summary = target.commit_summary(sha, max_bytes=512)
    assert summary is not None and "a.py" in summary and "...[truncated]" in summary
    assert target.commit_summary("0" * 40) is None


def test_open_pull_uses_ref_for_staged_beta_and_closes_for_release(monkeypatch, tmp_path: Path):
    # Captured create_pull payload["body"] for each mode:
    assert "\n\nRef https://github.com/org/app/issues/42" in beta_body
    assert "Closes" not in beta_body
    assert "\n\nCloses https://github.com/org/app/issues/42" in release_body
    assert "\n\nCloses https://github.com/org/app/issues/42" in standard_body


def test_staged_round_two_uses_round_branch_and_injects_prior_pr_diff_without_git_in_sandbox(monkeypatch, tmp_path: Path):
    assert round1_branch == f"arondir/{job.key[:20]}"
    assert round2_branch == f"arondir/{job.key[:16]}-r2"
    assert adopted_via_branch_recovery is True
    assert "a.py" in release_prompt and "git show" not in release_prompt.lower()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_staged_issues_workflow.py -v`
Expected: FAIL (`AttributeError: 'TargetGit' object has no attribute 'commit_summary'`).

- [ ] **Step 3: Implement `TargetGit.commit_summary` and staged implementation hooks in `arondir/workflow.py`**

- In `TargetGit.commit_summary(self, sha, *, max_bytes=32768)`: validate `SHA.fullmatch(sha)`, run `git("show", "--stat", "--format=%H %s", sha, soft=True, local_only=True)` and `git("show", "--format=", "--patch", sha, soft=True, local_only=True)` in `self.control`; return `None` on non-zero exit; always keep full `--stat` output and truncate the patch cleanly to `max_bytes` UTF-8 bytes with `\n...[truncated]`.
- In `arondir/workflow.py`:
  - Add helper `_staged_beta(job)` (`delivery_mode == "staged" and delivery_stage != "release"`) and `_staged_release(job)` (`delivery_mode == "staged" and delivery_stage == "release"`).
  - Compute branch in `_implement`: `f"arondir/{job.key[:16]}-r{stage_round}"` when `delivery_mode == "staged" and stage_round >= 2`, else `f"arondir/{job.key[:20]}"`.
  - In `_open_pull`: use `Ref {source}` when `_staged_beta(job)`, else `Closes {source}`.
  - In `_adopt_issue_pull`: if `_staged_beta(job)` and `closing_pulls` returns no owned PR, call `self._recover_branch_pull(job, target, repo, job.local["branch"], base)` when `job.local.get("branch")` is set.
  - Build `_prior_prs_context(job, target, repo)` capped at 64 KiB total (32 KiB per PR) using `target.commit_summary(entry.get("merge_commit_sha") or entry.get("head_sha"))` with fallback to `self.github.pull_files(repo, entry["number"])`, and inject stage-specific private guidance in `_implement` for beta round 1, beta round 2+ (including `job.local.get("stage_feedback")`), and release (instructing removal of the beta gate only for this issue's changes).

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_staged_issues_workflow.py tests/test_workflow.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/targetgit.py arondir/workflow.py tests/test_staged_issues_workflow.py
git commit -m "feat(workflow): support staged multi-round branches, Ref PRs, and controller-extracted diffs"
```

---

### Task 5: Spec auto-merge with `arondir-bot` review gate, post-merge `in_beta` transition, and Round 2+ closed-PR recovery

**Files:**
- Modify: `arondir/maintenance.py:105-355`
- Test: `tests/test_staged_issues_maintenance.py`

**Interfaces:**
- Consumes: `config["issues"]` (Task 1), `GitHub.add_label` / `GitHub.remove_label` (Task 2), `CONTROL` staged fields (Task 3).
- Produces:
  - `MaintenanceMixin._spec_auto_merge_allowed(self, job, repo) -> bool`
  - `MaintenanceMixin._app_review_approved_on_head(self, repo, number, head, reviews) -> bool`
  - `MaintenanceMixin._complete_merged_pull(self, job, repo, number, pull, *, head=None, method=None, merged_at=None, merge_commit_sha=None) -> None`
  - `MaintenanceMixin._clear_round_local(self, job) -> None` (also reused by Task 6).
  - Hidden comment marker format: `<!-- arondir-beta-round:{round} -->`.

- [ ] **Step 1: Write failing tests in `tests/test_staged_issues_maintenance.py`**

```python
def test_spec_auto_merge_requires_live_config_and_assigned_issue():
    assert worker._authorized_merge_method(allowed_job) == "squash"
    assert worker._authorized_merge_method(unlisted_repo_job) is None
    assert worker._authorized_merge_method(opted_out_spec_job) is None
    assert worker._authorized_merge_method(unassigned_issue_job) is None


def test_spec_auto_merge_requires_app_approval_on_current_head():
    # Repo in issues.auto_merge_repos + reviews.auto_review_repos, no GitHub branch protection:
    assert result_without_review == "app review approval"
    assert result_approved_on_stale_sha == "app review approval"
    assert result_approved_on_current_head == "merged"


def test_beta_merge_transitions_to_in_beta_posts_comment_and_adds_label():
    assert job.meta["implementation_status"] == "in_beta"
    assert job.meta["status"] == "in_progress"
    assert job.meta.get("implementation_pr") is None
    assert len(job.meta["merged_prs"]) == 1
    assert job.meta["merged_prs"][0]["merge_commit_sha"] == "b" * 40
    assert "<!-- arondir-beta-round:1 -->" in posted_comments[0]["body"]
    assert added_labels == [("org/app", 42, "in-beta")]
    assert job.meta["beta_comment_id"] == job.meta["last_seen_comment_id"] == posted_comments[0]["id"]


def test_beta_transition_recovers_without_double_posting_comment():
    # Existing comment by actor already contains <!-- arondir-beta-round:1 --> (id=777):
    assert len(newly_posted_comments) == 0
    assert job.meta["beta_comment_id"] == 777
    assert job.meta["implementation_status"] == "in_beta"


def test_release_merge_removes_beta_label_and_completes_spec():
    assert removed_labels == [("org/app", 42, "in-beta")]
    assert job.meta["status"] == "completed"
    assert job.meta["implementation_status"] == "merged"


def test_closed_unmerged_pr_returns_to_in_beta_in_round_two_and_terminates_in_round_one():
    assert round1_job.meta["status"] == "completed"
    assert round1_job.meta["implementation_status"] == "pr_closed"
    assert round2_job.meta["status"] == "in_progress"
    assert round2_job.meta["implementation_status"] == "in_beta"
    assert round2_job.meta["delivery_stage"] == "beta"
    assert round2_job.meta.get("implementation_pr") is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_staged_issues_maintenance.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement auto-merge gating and staged transitions in `arondir/maintenance.py`**

- Update `_wants_auto_merge` and `_authorized_merge_method`: support spec jobs (`not AssignedPull and not _is_mcp`) when `_repo_allowed(repo, issues_cfg["auto_merge_repos"])` and `job.meta.get("auto_merge") is not False`, verifying live `_assigned(issue)` when `source_issue_url` is set, and returning `issues_cfg["default_merge_method"]`.
- In `_try_auto_merge`:
  - Read `settle_seconds` and `require_checks` from `config["issues"]` for spec jobs (and from `config["mcp"]` for MCP jobs).
  - When the job is a spec job and `reviews.enabled` + `github.pr_review == "app"` + `_repo_allowed(repo, reviews["auto_review_repos"])`, require an `APPROVED` review from the `pr_review` app login (`app_for(config, "pr_review").login()`) with `commit_id == head` (and no subsequent `CHANGES_REQUESTED` by that app on `head`); also require zero unresolved review threads and re-check live `decision`, `reviews`, and `checks` after `_login()` before calling `merge_pull`.
- Route all three merge-completion sites (`_try_auto_merge`, `_recover_merge`, and `if pull.get("merged_at"):` in `_maintain`) through `_complete_merged_pull(...)`.
- For staged `beta` merges: deduplicate `merged_prs` by URL, scan existing issue comments for `<!-- arondir-beta-round:{round} -->` authored by `self.actor` before posting a natural human update comment, call `add_label` best-effort (ignoring 403/404/422 with a warning event), clear round-local keys via `_clear_round_local(job)`, and update spec to `implementation_status="in_beta"`, `implementation_pr=None`, `merged_prs`, `beta_comment_id`, `last_seen_comment_id`.
- For staged `release` merges: call `remove_label` best-effort and mark `status="completed"`, `implementation_status="merged"`.
- In `_maintain`'s `pull["state"] != "open"` branch: if `delivery_mode == "staged"` and `job.meta.get("merged_prs")`, clear `implementation_pr` and round-local keys, update spec to `delivery_stage="beta"`, `implementation_status="in_beta"`, `blocker=None`, and emit `in_beta` event instead of marking `pr_closed`.

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_staged_issues_maintenance.py tests/test_workflow.py tests/test_assigned_prs.py tests/test_mcp_workflow.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/maintenance.py tests/test_staged_issues_maintenance.py
git commit -m "feat(maintenance): add spec auto-merge review gate and staged in_beta transitions"
```

---

### Task 6: Natural-language `in_beta` intent triage (`arondir/staged_issues.py`) and `workflow.py` wiring

**Files:**
- Create: `arondir/staged_issues.py`
- Modify: `arondir/workflow.py:1570-1580`
- Test: `tests/test_staged_issues_triage.py`

**Interfaces:**
- Consumes: `local_model.request_json`, `models.resolve_model`, `MaintenanceMixin._clear_round_local` (Task 5), `GitHub.issue` / `comments` / `comment` / `react_to_comment` / `remove_label` (Task 2).
- Produces:
  - `authorized_beta_comments(comments: list[dict], *, after_id: int, actor: str) -> list[dict]`
  - `triage_beta_comments(config: dict, issue: dict, merged_prs: list[dict], recent_comments: list[dict], new_comments: list[dict], *, request_fn=request_json) -> dict`
  - `monitor_beta_job(worker, job) -> None`
  - `Workflow._monitor_beta(self, job)` calling `monitor_beta_job(self, job)`.

- [ ] **Step 1: Write failing tests in `tests/test_staged_issues_triage.py`**

```python
from arondir.staged_issues import authorized_beta_comments, monitor_beta_job, triage_beta_comments


def test_monitor_beta_ignores_untrusted_and_bot_comments():
    comments = [
        {"id": 10, "body": "Ship it!", "author_association": "NONE", "user": {"login": "stranger", "type": "User"}},
        {"id": 11, "body": "Ship it!", "author_association": "COLLABORATOR", "user": {"login": "helper[bot]", "type": "Bot"}},
        {"id": 12, "body": "Ship it!", "author_association": "OWNER", "user": {"login": "mikemagix", "type": "User"}},
        {"id": 13, "body": "Via app", "author_association": "OWNER", "performed_via_github_app": {"id": 1}, "user": {"login": "tomusdrw", "type": "User"}},
    ]
    assert authorized_beta_comments(comments, after_id=5, actor="mikemagix") == []
    assert llm_calls == 0


def test_monitor_beta_wait_advances_cursor_without_comment():
    assert job.meta["last_seen_comment_id"] == 20
    assert job.meta["implementation_status"] == "in_beta"
    assert posted_comments == []


def test_triage_downgrades_non_high_confidence_release_to_reply():
    result = triage_beta_comments(
        cfg, issue, merged_prs, [], new_comments,
        request_fn=lambda *a, **kw: {"action": "release", "confidence": "medium", "reply_text": "", "change_summary": ""},
    )
    assert result["action"] == "reply"
    assert result["reply_text"].strip() != ""


def test_triage_reply_recovers_without_double_posting():
    # Existing actor comment already has <!-- arondir-beta-reply:25 -->:
    assert newly_posted_comments == []
    assert job.meta["last_seen_comment_id"] == 25
    assert job.meta["implementation_status"] == "in_beta"


def test_triage_iterate_and_release_advance_round_and_transition_to_planning():
    assert iterate_job.meta["stage_round"] == 2
    assert iterate_job.meta["delivery_stage"] == "beta"
    assert iterate_job.meta["implementation_status"] == "planning"
    assert ("eyes", 30) in reactions
    assert release_job.meta["stage_round"] == 3
    assert release_job.meta["delivery_stage"] == "release"
    assert release_job.meta["implementation_status"] == "planning"
    assert ("eyes", 31) in reactions


def test_monitor_beta_handles_closed_issue_and_unassigned_issue():
    assert closed_job.meta["status"] == "completed"
    assert closed_job.meta["implementation_status"] == "issue_closed"
    assert ("org/app", 42, "in-beta") in removed_labels
    assert unassigned_llm_calls == 0
    assert unassigned_job.meta["implementation_status"] == "in_beta"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_staged_issues_triage.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'arondir.staged_issues'`).

- [ ] **Step 3: Implement `arondir/staged_issues.py` and wire `_monitor_beta` in `arondir/workflow.py`**

Implement `authorized_beta_comments`, `triage_beta_comments` (using `resolve_model(config, "chat")`, `max_bytes=16384`, `timeout_limit=120`, `retry_format=True`, strict validation of `action` in `{"wait", "reply", "iterate", "release"}` and `confidence` in `{"low", "medium", "high"}`, deterministic downgrade of `release` when `confidence != "high"` to `reply` with natural confirmation wording), and `monitor_beta_job(worker, job)` (live issue open/assigned check, fingerprint skip via `job.local["triaged_fingerprint"]`, `_private_content` check on `reply_text`, idempotent `<!-- arondir-beta-reply:{max_id} -->` check, best-effort `eyes` reaction on triggering comment for `iterate`/`release`, spec update). Wire `_monitor_implementation` in `arondir/workflow.py:1572` to call `self._monitor_beta(job)` when `implementation_pr` is absent and `delivery_mode == "staged"` and `implementation_status == "in_beta"`.

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_staged_issues_triage.py tests/test_workflow.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/staged_issues.py arondir/workflow.py tests/test_staged_issues_triage.py
git commit -m "feat(staged): add natural-language in_beta intent triage"
```

---

### Task 7: Gated `Ref #N` support in `arondir-bot` review & Dashboard timeline labels

**Files:**
- Modify: `arondir/review.py:1240-1370`, `arondir/review.py:1705-1730`, `arondir/review.py:2185-2210`
- Modify: `arondir/default_rules/closing-issues.md`
- Modify: `arondir/dashboard_timeline.py:22-35`
- Test: `tests/test_staged_issues_review.py`

**Interfaces:**
- Consumes: `config["issues"]["staged_repos"]` (Task 1), `GitHub.referenced_issues` (Task 2).
- Produces:
  - Linked issues in `review.py` for repos in `issues.staged_repos` (closing issues tagged `"closing": True` + referenced issues tagged `"closing": False`, bounded to 5 issues / 24 KiB, included in `_review_fingerprint`).
  - `_OUTCOMES["in_beta"] = "In beta"` and `_OUTCOMES["issue_closed"] = "Issue closed"` in `arondir/dashboard_timeline.py`.

- [ ] **Step 1: Write failing tests in `tests/test_staged_issues_review.py`**

```python
from arondir.dashboard_timeline import _OUTCOMES


def test_review_ignores_ref_issues_for_non_staged_repo():
    assert referenced_issues_calls == 0
    assert all("closing" not in item for item in captured_closing_issues)
    assert fp_with_ref == fp_legacy


def test_review_fetches_ref_issues_with_closing_flag_for_staged_repo():
    assert referenced_issues_calls == 1
    assert captured_staged_ref_issues == [{**issue_42, "closing": False}]
    assert captured_staged_close_issues == [{**issue_42, "closing": True}]
    assert fp_ref != fp_close


def test_dashboard_timeline_outcomes_include_staged_states():
    assert _OUTCOMES["in_beta"] == "In beta"
    assert _OUTCOMES["issue_closed"] == "Issue closed"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_staged_issues_review.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement gated `Ref #N` linking in `arondir/review.py`, update `closing-issues.md`, and add timeline outcomes**

- In `arondir/review.py`: check `_repo_allowed(repo, self.config.get("issues", {}).get("staged_repos", []))`. When `False`, preserve exact current behavior (do not call `referenced_issues`, do not mutate `closing_issues` items or fingerprint). When `True`, tag closing issues with `"closing": True`, call `self.github.referenced_issues(repo, number, pull, exclude_numbers={i["number"] for i in closing_issues})` if available, tag those with `"closing": False`, combine and bound via `_bound_closing_issues`, and include `bool(issue.get("closing"))` in `_review_fingerprint` when `"closing" in issue`.
- Update `arondir/default_rules/closing-issues.md`: specify that for `closing: true` (or entries without `closing`) it checks full completion before closing, while for `closing: false` (`Ref #N`) it checks scoped accuracy without flagging non-closing status or beta feature-flag gating.
- Add `"in_beta": "In beta"` and `"issue_closed": "Issue closed"` to `arondir/dashboard_timeline.py:_OUTCOMES`.

- [ ] **Step 4: Run targeted tests and full test suite**

Run: `uv run pytest tests/test_staged_issues_review.py tests/test_review_closing_issues.py tests/test_review_passes.py tests/test_ui_consistency.py tests/test_dashboard_run.py -v && uv run pytest -q`
Expected: All tests PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/review.py arondir/default_rules/closing-issues.md arondir/dashboard_timeline.py tests/test_staged_issues_review.py
git commit -m "feat(review,ui): support staged Ref issue context and in_beta timeline outcomes"
```
