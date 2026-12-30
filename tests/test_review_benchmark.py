"""Tests for the offline Typeberry PR review benchmark runner and dataset."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from arondir.review_benchmark import (
    OfflineTargetGit,
    ReplayGitHub,
    _build_bench_config,
    _classify_error,
    compare_runs,
    compute_deterministic_metrics,
    run_case,
    score_run_with_judge,
)
from arondir.review_rules import plan_review_passes, resolve_review_rules

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DATASET_PATH = _REPO_ROOT / "benchmarks" / "typeberry_reviews" / "dataset.json"
_HUMAN_LIKE_DIR = _REPO_ROOT / "benchmarks" / "typeberry_reviews" / "profiles" / "human_like"
_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_temp_mirror(tmp_path: Path) -> tuple[Path, dict]:
    """Create a tiny bare mirror with base -> review_head -> post_review_future commits."""
    work = tmp_path / "seed"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.invalid")

    (work / "src").mkdir()
    (work / "src" / "calc.ts").write_text("export function add(a: number, b: number) {\n  return a + b;\n}\n")
    (work / "src" / "calc.test.ts").write_text("export const ok = true;\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "base")
    base_sha = _git(work, "rev-parse", "HEAD")

    (work / "src" / "calc.ts").write_text(
        "export function add(a: number, b: number) {\n"
        "  const total = a + b;\n"
        "  console.log(total);\n"
        "  return total;\n"
        "}\n"
    )
    (work / "src" / "calc.test.ts").write_text("export const ok = true;\nexport const tested = 1;\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "pr head")
    head_sha = _git(work, "rev-parse", "HEAD")

    # Future post-review commit that MUST NOT leak into the benchmark checkout.
    (work / "LEAK_POST_REVIEW.txt").write_text("human review fix already applied\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "post-review fix")

    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "--bare", str(work), str(mirror)], check=True, capture_output=True)

    case = {
        "pr_number": 999,
        "repo": "FluffyLabs/typeberry",
        "title": "Add logging to add()",
        "body": "Adds total calculation.",
        "author": "alice",
        "base_ref": "main",
        "base_sha": base_sha,
        "review_head_sha": head_sha,
        "is_clean_control": False,
        "closing_issues": [],
        "ground_truth": [
            {
                "id": "pr999-1",
                "reviewer": "tomusdrw",
                "path": "src/calc.ts",
                "line": 3,
                "category": "scope_yagni",
                "severity_hint": "advisory",
                "actionable": True,
                "had_suggestion_block": True,
                "summary": "Remove leftover console.log debug statement from add().",
                "original_body": "Please remove this leftover console.log statement before merging.",
            }
        ],
    }
    return mirror, case


def test_dataset_schema_and_invariants():
    dataset = json.loads(_DATASET_PATH.read_text(encoding="utf-8"))
    assert dataset["schema_version"] == 1
    assert dataset["repo"] == "FluffyLabs/typeberry"
    assert len(dataset["cases"]) == 18

    positives = [c for c in dataset["cases"] if not c["is_clean_control"]]
    cleans = [c for c in dataset["cases"] if c["is_clean_control"]]
    assert len(positives) == 15
    assert len(cleans) == 3
    assert {c["pr_number"] for c in cleans} == {895, 936, 958}

    for case in dataset["cases"]:
        assert _SHA_RE.fullmatch(case["base_sha"])
        assert _SHA_RE.fullmatch(case["review_head_sha"])
        assert case["base_sha"] != case["review_head_sha"]
        if case["is_clean_control"]:
            assert case["ground_truth"] == []
        else:
            assert len(case["ground_truth"]) >= 1
            for gt in case["ground_truth"]:
                assert gt["category"]
                assert gt["severity_hint"] in {"blocking", "advisory"}
                assert gt["summary"]
                assert gt["original_body"]

    pr836 = next(c for c in dataset["cases"] if c["pr_number"] == 836)
    assert any(issue["number"] == 804 for issue in pr836["closing_issues"])

    stats = dataset["corpus_stats"]
    assert stats["total_prs"] == 823
    assert stats["human_inline_threads"] == 1734
    assert stats["coderabbit_overlap"]["shared_prs"] == 137


def test_offline_target_git_and_replay_github_prevent_leakage(tmp_path):
    mirror, case = _make_temp_mirror(tmp_path)
    target = OfflineTargetGit(
        tmp_path / "target",
        case["repo"],
        "arondir-bench",
        mirror=mirror,
        base_sha=case["base_sha"],
        head_sha=case["review_head_sha"],
    )
    target.fetch_pull(case["pr_number"], case["review_head_sha"])
    target.fetch_branch("main")
    checkout = target.prepare(case["review_head_sha"], fresh=True)
    assert not (checkout / "LEAK_POST_REVIEW.txt").exists()
    assert "console.log(total)" in (checkout / "src" / "calc.ts").read_text()

    gh = ReplayGitHub(case)
    assert gh.reviews(case["repo"], case["pr_number"]) == []
    assert gh.comments(case["repo"], case["pr_number"]) == []
    assert gh.review_comments(case["repo"], case["pr_number"]) == []
    assert gh.review_threads(case["repo"], case["pr_number"]) == []
    payload = {
        "event": "COMMENT",
        "commit_id": case["review_head_sha"],
        "body": "Looks fine.",
        "comments": [],
    }
    resp = gh.review(case["repo"], case["pr_number"], payload)
    assert resp["state"] == "COMMENTED"
    assert gh.submitted_payload == payload


def test_human_like_profile_loads_cleanly_and_plans_three_passes(tmp_path):
    mirror, case = _make_temp_mirror(tmp_path)
    target = OfflineTargetGit(
        tmp_path / "target",
        case["repo"],
        "arondir-bench",
        mirror=mirror,
        base_sha=case["base_sha"],
        head_sha=case["review_head_sha"],
    )
    target.fetch_pull(case["pr_number"], case["review_head_sha"])
    target.fetch_branch("main")

    resolved = resolve_review_rules(
        target,
        case["base_sha"],
        case["review_head_sha"],
        rules_dir=str(_HUMAN_LIKE_DIR),
        rules_dir_explicit=True,
        has_closing_issues=False,
    )
    assert resolved.warnings == []
    passes, capped = plan_review_passes(resolved.rules, max_passes=3)
    assert capped is False
    assert [name for name, _ in passes] == ["default", "conventions", "design"]
    by_pass = {name: [r.id for r in rules] for name, rules in passes}
    assert by_pass["default"] == ["defects"]
    assert {"consistency", "logging-naming", "typeberry-idioms"}.issubset(by_pass["conventions"])
    assert "spec-traceability" not in by_pass["conventions"]
    assert {"api-encapsulation", "test-quality", "alternatives", "duplication"}.issubset(by_pass["design"])

    # Verify spec-traceability activates for packages/jam/**/*.ts changes.
    jam_work = tmp_path / "jam_seed"
    jam_work.mkdir()
    _git(jam_work, "init", "-b", "main")
    _git(jam_work, "config", "user.name", "Test")
    _git(jam_work, "config", "user.email", "test@example.invalid")
    (jam_work / "packages" / "jam" / "host").mkdir(parents=True)
    (jam_work / "packages" / "jam" / "host" / "fetch.ts").write_text("export const v = 1;\n")
    _git(jam_work, "add", ".")
    _git(jam_work, "commit", "-m", "base")
    jam_base = _git(jam_work, "rev-parse", "HEAD")
    (jam_work / "packages" / "jam" / "host" / "fetch.ts").write_text("export const v = 2;\n")
    _git(jam_work, "add", ".")
    _git(jam_work, "commit", "-m", "head")
    jam_head = _git(jam_work, "rev-parse", "HEAD")
    jam_mirror = tmp_path / "jam_mirror.git"
    subprocess.run(["git", "clone", "--bare", str(jam_work), str(jam_mirror)], check=True, capture_output=True)
    jam_target = OfflineTargetGit(
        tmp_path / "jam_target",
        case["repo"],
        "arondir-bench",
        mirror=jam_mirror,
        base_sha=jam_base,
        head_sha=jam_head,
    )
    jam_target.fetch_pull(1, jam_head)
    jam_target.fetch_branch("main")
    jam_resolved = resolve_review_rules(
        jam_target,
        jam_base,
        jam_head,
        rules_dir=str(_HUMAN_LIKE_DIR),
        rules_dir_explicit=True,
        has_closing_issues=False,
    )
    jam_passes, jam_capped = plan_review_passes(jam_resolved.rules, max_passes=3)
    assert jam_capped is False
    jam_by_pass = {name: [r.id for r in rules] for name, rules in jam_passes}
    assert {"spec-traceability", "logging-naming", "typeberry-idioms"}.issubset(jam_by_pass["conventions"])


def test_default_bench_config_leaves_rules_file_empty(tmp_path):
    cfg = _build_bench_config(
        tmp_path,
        repo="FluffyLabs/typeberry",
        owner="arondir-bench",
        endpoint="http://127.0.0.1:8080/v1",
        model="local",
        reasoning_effort="medium",
        timeout=60,
        rules_dir="",
        max_passes=4,
        instructions="",
        rules_file="",
        api_key_env="BENCH_OR_KEY",
    )
    assert cfg["rules_file"] == ""
    assert cfg["endpoints"]["default"]["api_key_env"] == "BENCH_OR_KEY"


def test_run_case_and_score_forward_api_key_env(tmp_path, monkeypatch):
    from arondir import review_benchmark

    mirror, case = _make_temp_mirror(tmp_path)
    seen_configs = []

    class CapturingHarness:
        def __init__(self, cfg, emit):
            seen_configs.append(cfg)
            self.emit = emit

        def ask(self, stage, checkout, prompt, **kwargs):
            return json.dumps({
                "verdict": "COMMENT",
                "body": "Minor cleanup suggested for calculation path.",
                "terminal": True,
                "findings": [],
                "pr_findings": [],
            })

        def reason(self, stage, instructions, data):
            return {"ground_truth_matches": [], "finding_labels": []}

    res = run_case(
        case,
        mirror=mirror,
        endpoint="https://openrouter.ai/api/v1",
        model="anthropic/claude-haiku-4.5",
        api_key_env="BENCH_OR_KEY",
        harness_factory=CapturingHarness,
    )
    assert res["status"] == "ok"
    assert seen_configs[-1]["endpoints"]["default"]["api_key_env"] == "BENCH_OR_KEY"

    monkeypatch.setattr(review_benchmark, "Harness", CapturingHarness)
    score_run_with_judge(
        {"cases": [case]},
        {"results": [res], "metrics": {}},
        endpoint="https://openrouter.ai/api/v1",
        model="anthropic/claude-sonnet-4.6",
        api_key_env="JUDGE_OR_KEY",
        mirror=mirror,
    )
    assert seen_configs[-1]["endpoints"]["default"]["api_key_env"] == "JUDGE_OR_KEY"

    # Dry run mirrors _review_pull: unknown rule model labels warn and fall back to default pass.
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "review.toml").write_text('[rules.defects]\nmodel = "or-smart"\n', encoding="utf-8")
    dry = run_case(case, mirror=mirror, rules_dir=str(rules_dir), dry_run=True)
    assert dry["status"] == "dry_run_ok"
    assert [p["pass_name"] for p in dry["passes"]] == ["default", "completeness", "conventions", "design"]
    assert any("or-smart" in w.get("reason", "") for w in dry["rule_warnings"])


def test_run_case_dry_run_and_multi_pass_and_pass2_downgrade(tmp_path):
    mirror, case = _make_temp_mirror(tmp_path)

    # Dry run checks rule plans and absence of historical comment leakage.
    dry = run_case(
        case,
        mirror=mirror,
        rules_dir=str(_HUMAN_LIKE_DIR),
        max_passes=3,
        dry_run=True,
    )
    assert dry["status"] == "dry_run_ok"
    assert dry["rule_warnings"] == []
    assert [p["pass_name"] for p in dry["passes"]] == ["default", "conventions", "design"]

    # Fake harness triggering Pass 1 blocker -> Pass 2 downgrade to COMMENT while preserving advisory.
    calls = []

    class FakeHarness:
        def __init__(self, cfg, emit):
            assert cfg["rules_file"] == ""
            self.emit = emit

        def ask(self, stage, checkout, prompt, **kwargs):
            calls.append(prompt)
            self.emit("harness_event", kind="step_finish", usage={"input": 100, "output": 40, "reasoning": 20})
            if "Review pass: default" in prompt:
                return json.dumps({
                    "verdict": "REQUEST_CHANGES",
                    "body": "Debug log may leak values.",
                    "terminal": False,
                    "findings": [{
                        "rule_id": "defects",
                        "severity": "blocking",
                        "path": "src/calc.ts",
                        "line": 2,
                        "body": "Leftover variable computation may overflow.",
                    }],
                    "pr_findings": [],
                })
            if "Review pass: conventions" in prompt:
                return json.dumps({
                    "verdict": "COMMENT",
                    "body": "Minor cleanup suggested.",
                    "terminal": False,
                    "findings": [
                        {
                            "rule_id": "consistency",
                            "severity": "advisory",
                            "path": "src/calc.ts",
                            "line": 3,
                            "body": "Generic console.log style note.",
                        },
                        {
                            "rule_id": "typeberry-idioms",
                            "severity": "advisory",
                            "path": "src/calc.ts",
                            "line": 3,
                            "body": "Remove leftover console.log debug statement.",
                        },
                    ],
                    "pr_findings": [],
                })
            if "Review pass: design" in prompt:
                return json.dumps({
                    "verdict": "COMMENT",
                    "body": "Design looks clean.",
                    "terminal": False,
                    "findings": [],
                    "pr_findings": [],
                })
            # Pass 2 verification downgrades blocker to advisory COMMENT
            assert "verification pass" in prompt.lower()
            return json.dumps({
                "verdict": "COMMENT",
                "body": "No blocking defects remain; remove the debug log.",
                "terminal": False,
                "findings": [{
                    "rule_id": "defects",
                    "severity": "advisory",
                    "path": "src/calc.ts",
                    "line": 2,
                    "body": "Computation is safe for normal integers.",
                }],
                "pr_findings": [],
            })

    res = run_case(
        case,
        mirror=mirror,
        rules_dir=str(_HUMAN_LIKE_DIR),
        max_passes=3,
        harness_factory=FakeHarness,
    )
    assert res["status"] == "ok"
    assert res["pass2_ran"] is True
    assert res["pass2_blockers_before"] == 1
    assert res["pass2_blockers_after"] == 0
    assert res["verdict"] == "COMMENT"
    assert len(calls) == 4
    assert res["usage"] == {"input": 400, "output": 160, "reasoning": 80}
    assert {f["rule_id"] for f in res["findings"]} == {"defects", "typeberry-idioms"}


def test_run_case_demotes_out_of_diff_finding_to_pr_findings(tmp_path):
    mirror, case = _make_temp_mirror(tmp_path)

    class BadLineHarness:
        def __init__(self, cfg, emit):
            pass

        def ask(self, stage, checkout, prompt, **kwargs):
            return json.dumps({
                "verdict": "COMMENT",
                "body": "Check line 999.",
                "terminal": False,
                "findings": [{
                    "rule_id": "defects",
                    "severity": "advisory",
                    "path": "src/calc.ts",
                    "line": 999,
                    "body": "Out of diff line.",
                }],
                "pr_findings": [],
            })

    res = run_case(case, mirror=mirror, harness_factory=BadLineHarness)
    assert res["status"] == "ok"
    assert res["verdict"] == "COMMENT"
    assert res["findings"] == []
    assert any("src/calc.ts:999" in pf["title"] for pf in res["pr_findings"])
    assert res["published_payload"]["comments"] == []
    assert "src/calc.ts:999" in res["published_payload"]["body"]
    assert _classify_error("WorkflowError: Review finding is outside the verified diff") == "diff_line_error"


def test_metrics_judge_and_compare(tmp_path):
    _, case = _make_temp_mirror(tmp_path)
    clean_case = {
        "pr_number": 1000,
        "repo": "FluffyLabs/typeberry",
        "title": "Clean PR",
        "is_clean_control": True,
        "ground_truth": [],
    }
    dataset = {"cases": [case, clean_case]}
    results = [
        {
            "pr_number": 999,
            "is_clean_control": False,
            "status": "ok",
            "error_kind": None,
            "error": None,
            "duration_seconds": 12.0,
            "verdict": "COMMENT",
            "body": "Remove console.log.",
            "findings": [
                {"path": "src/calc.ts", "line": 3, "rule_id": "typeberry-idioms", "severity": "advisory", "body": "Remove console.log."},
                {"path": "src/calc.ts", "line": 2, "rule_id": "defects", "severity": "advisory", "body": "Check overflow."},
            ],
            "pr_findings": [],
            "pass2_ran": False,
            "pass2_blockers_before": 0,
            "pass2_blockers_after": 0,
            "usage": {"input": 100, "output": 50, "reasoning": 10},
        },
        {
            "pr_number": 1000,
            "is_clean_control": True,
            "status": "ok",
            "error_kind": None,
            "error": None,
            "duration_seconds": 8.0,
            "verdict": "APPROVE",
            "body": "Clean.",
            "findings": [],
            "pr_findings": [],
            "pass2_ran": False,
            "pass2_blockers_before": 0,
            "pass2_blockers_after": 0,
            "usage": {"input": 50, "output": 20, "reasoning": 5},
        },
    ]
    metrics = compute_deterministic_metrics(dataset, results)
    assert metrics["completed"] == 2
    assert metrics["file_recall"] == 1.0
    assert metrics["line_proximity_recall_15"] == 1.0
    assert metrics["clean_zero_blocking_rate"] == 1.0
    assert metrics["clean_avg_findings"] == 0.0

    class FakeJudgeHarness:
        def reason(self, stage, instructions, data):
            assert stage == "benchmark_judge"
            return {
                "ground_truth_matches": [
                    {"id": "pr999-1", "status": "matched", "matched_indices": [0], "reason": "Exact match."}
                ],
                "finding_labels": [
                    {"index": 0, "label": "matches_human", "reason": "Matches console.log remark."},
                    {"index": 1, "label": "valid_extra", "reason": "Reasonable overflow note."},
                ],
            }

    run_doc = {"results": results, "metrics": metrics, "judge_metrics": None}
    scored = score_run_with_judge(dataset, run_doc, harness=FakeJudgeHarness())
    jm = scored["judge_metrics"]
    assert jm["weighted_recall"] == 1.0
    assert jm["precision"] == 1.0
    assert jm["human_alignment_precision"] == 0.5
    assert jm["recall_by_category"]["scope_yagni"]["weighted_recall"] == 1.0

    table = compare_runs([("baseline", scored), ("human_like", scored)])
    assert "| Metric | baseline | human_like |" in table
    assert "Recall: scope_yagni" in table


def test_cli_incremental_save_resume_and_compare_common_only(tmp_path, monkeypatch):
    from arondir import review_benchmark

    mirror, case1 = _make_temp_mirror(tmp_path)
    case2 = {**case1, "pr_number": 1000, "is_clean_control": True, "ground_truth": []}
    dataset_path = tmp_path / "dataset.json"
    dataset_path.write_text(json.dumps({"schema_version": 1, "repo": "FluffyLabs/typeberry", "cases": [case1, case2]}))
    out_path = tmp_path / "out.json"
    calls = []

    def fake_run_case(case, **kwargs):
        calls.append(case["pr_number"])
        # Verify incremental checkpoint for prior case already exists on disk before case 2 finishes.
        if len(calls) == 2:
            saved = json.loads(out_path.read_text(encoding="utf-8"))
            assert [r["pr_number"] for r in saved["results"]] == [case1["pr_number"]]
        return {
            "pr_number": case["pr_number"],
            "is_clean_control": case["is_clean_control"],
            "status": "ok",
            "error_kind": None,
            "error": None,
            "duration_seconds": 1.0,
            "verdict": "COMMENT",
            "body": "ok",
            "findings": [],
            "pr_findings": [],
            "pass2_ran": False,
            "pass2_blockers_before": 0,
            "pass2_blockers_after": 0,
            "usage": {"input": 10, "output": 5, "reasoning": 0},
        }

    monkeypatch.setattr(review_benchmark, "run_case", fake_run_case)
    assert review_benchmark.main([
        "run", "--dataset", str(dataset_path), "--mirror", str(mirror), "--out", str(out_path),
    ]) == 0
    assert calls == [999, 1000]

    calls.clear()
    assert review_benchmark.main([
        "run", "--dataset", str(dataset_path), "--mirror", str(mirror), "--out", str(out_path), "--resume",
    ]) == 0
    assert calls == []

    # Compare mismatched subsets using --common-only with --dataset.
    subset_doc = {
        **json.loads(out_path.read_text(encoding="utf-8")),
        "results": [r for r in json.loads(out_path.read_text(encoding="utf-8"))["results"] if r["pr_number"] == 999],
    }
    subset_table = compare_runs(
        [("full", json.loads(out_path.read_text(encoding="utf-8"))), ("sub", subset_doc)],
        common_only=True,
        dataset=json.loads(dataset_path.read_text(encoding="utf-8")),
    )
    assert "| Completed / Total | 1/1 | 1/1 |" in subset_table


def test_score_run_with_judge_attaches_diff_excerpt_and_reasoning_effort(tmp_path, monkeypatch):
    from arondir import review_benchmark

    mirror, case = _make_temp_mirror(tmp_path)
    dataset = {"cases": [case]}
    run_doc = {
        "results": [{
            "pr_number": case["pr_number"],
            "is_clean_control": False,
            "status": "ok",
            "verdict": "COMMENT",
            "body": "Remove debug log.",
            "findings": [{
                "path": "src/calc.ts",
                "line": 3,
                "rule_id": "defects",
                "severity": "advisory",
                "body": "Remove console.log.",
            }],
            "pr_findings": [],
        }],
        "metrics": {},
        "judge_metrics": None,
    }
    captured = {}

    class CapturingHarness:
        def __init__(self, cfg, emit):
            captured["reasoning_effort"] = cfg["models"]["default"]["reasoning_effort"]

        def reason(self, stage, instructions, data):
            captured["stage"] = stage
            captured["instructions"] = instructions
            captured["data"] = data
            return {
                "ground_truth_matches": [
                    {"id": "pr999-1", "status": "matched", "matched_indices": [0], "reason": "Direct match."}
                ],
                "finding_labels": [
                    {"index": 0, "label": "matches_human", "reason": "Matches."}
                ],
            }

    monkeypatch.setattr(review_benchmark, "Harness", CapturingHarness)
    scored = score_run_with_judge(dataset, run_doc, reasoning_effort="high", mirror=mirror)
    assert captured["reasoning_effort"] == "high"
    assert captured["stage"] == "benchmark_judge"
    assert "commented-out cache writes" in captured["instructions"]
    assert "console.log(total)" in captured["data"]["diff_excerpt"]
    assert scored["judge_metrics"]["weighted_recall"] == 1.0


def test_judge_retries_on_invalid_label_or_id_and_skips_none_label(tmp_path):
    from arondir.review_benchmark import _aggregate_judge_metrics

    _, case = _make_temp_mirror(tmp_path)
    dataset = {"cases": [case]}
    run_doc = {
        "results": [{
            "pr_number": case["pr_number"],
            "is_clean_control": False,
            "status": "ok",
            "verdict": "COMMENT",
            "body": "Remove debug log.",
            "findings": [{
                "path": "src/calc.ts",
                "line": 3,
                "rule_id": "defects",
                "severity": "advisory",
                "body": "Remove console.log.",
            }],
            "pr_findings": [],
        }],
        "metrics": {},
        "judge_metrics": None,
    }

    # Missing label triggers retry and succeeds on attempt 2.
    calls = []

    class RetryMissingLabelHarness:
        def reason(self, stage, instructions, data):
            calls.append(stage)
            assert 'Every finding_labels entry MUST include "label"' in instructions
            assert 'exact "id"' in instructions
            if len(calls) == 1:
                return {
                    "ground_truth_matches": [
                        {"id": "pr999-1", "status": "matched", "matched_indices": [0], "reason": "Match."}
                    ],
                    "finding_labels": [
                        {"index": 0, "reason": "Forgot label field."},
                    ],
                }
            return {
                "ground_truth_matches": [
                    {"id": "pr999-1", "status": "matched", "matched_indices": [0], "reason": "Match."}
                ],
                "finding_labels": [
                    {"index": 0, "label": "matches_human", "reason": "Matches."},
                ],
            }

    scored = score_run_with_judge(dataset, run_doc, harness=RetryMissingLabelHarness())
    assert len(calls) == 2
    assert "judge_error" not in scored["results"][0]
    assert scored["judge_metrics"]["weighted_recall"] == 1.0
    assert scored["judge_metrics"]["false_positive_rate"] == 0.0

    # Unknown ground_truth id on both attempts records judge_error and leaves judge unset.
    bad_id_calls = []

    class BadIdHarness:
        def reason(self, stage, instructions, data):
            bad_id_calls.append(stage)
            return {
                "ground_truth_matches": [
                    {"id": "pr99-1", "status": "matched", "matched_indices": [0], "reason": "Typo id."}
                ],
                "finding_labels": [
                    {"index": 0, "label": "matches_human", "reason": "Matches."},
                ],
            }

    failed = score_run_with_judge(dataset, run_doc, harness=BadIdHarness())
    assert len(bad_id_calls) == 2
    assert "invalid ground_truth_matches id or status" in failed["results"][0]["judge_error"]
    assert failed["results"][0].get("judge") is None

    # Direct aggregation must skip None/invalid labels rather than coercing to false_positive.
    agg = _aggregate_judge_metrics(dataset, [{
        **run_doc["results"][0],
        "judge": {
            "ground_truth_matches": [],
            "finding_labels": [
                {"index": 0, "label": None},
                {"index": 1, "label": "bogus"},
                {"index": 2, "label": "valid_extra"},
            ],
        },
    }])
    assert agg["total_arondir_findings_scored"] == 1
    assert agg["finding_labels"] == {"valid_extra": 1}
    assert agg["false_positive_rate"] == 0.0


def test_score_run_with_judge_attaches_finding_context_and_prioritizes_diff(tmp_path, monkeypatch):
    from arondir import review_benchmark

    work = tmp_path / "seed_big"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.invalid")
    (work / "a_noise.ts").write_text("export const init = 0;\n")
    (work / "z_target.ts").write_text(
        "\n".join([
            "export function header() { return '...args_visible_in_context'; }",
            *[f"export const pad{i} = {i};" for i in range(1, 20)],
            "export function target(x: number) { return x; }",
        ]) + "\n"
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "base")
    base_sha = _git(work, "rev-parse", "HEAD")

    # Make a_noise.ts huge (>24 KiB) so naive alphabetical diff truncation would drop z_target.ts.
    (work / "a_noise.ts").write_text("".join(f"export const noise{i} = '{'x' * 80}';\n" for i in range(400)))
    (work / "z_target.ts").write_text(
        "\n".join([
            "export function header() { return '...args_visible_in_context'; }",
            *[f"export const pad{i} = {i};" for i in range(1, 20)],
            "export function target(x: number) { return x + 1; }",
        ]) + "\n"
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "head")
    head_sha = _git(work, "rev-parse", "HEAD")

    mirror = tmp_path / "big_mirror.git"
    subprocess.run(["git", "clone", "--bare", str(work), str(mirror)], check=True, capture_output=True)

    case = {
        "pr_number": 777,
        "repo": "FluffyLabs/typeberry",
        "title": "Big PR",
        "is_clean_control": False,
        "base_sha": base_sha,
        "review_head_sha": head_sha,
        "ground_truth": [],
    }
    dataset = {"cases": [case]}
    run_doc = {
        "results": [{
            "pr_number": 777,
            "is_clean_control": False,
            "status": "ok",
            "verdict": "COMMENT",
            "body": "Check target.",
            "findings": [{
                "path": "z_target.ts",
                "line": 21,
                "rule_id": "defects",
                "severity": "advisory",
                "body": "Check header context.",
            }],
            "pr_findings": [],
        }],
        "metrics": {},
        "judge_metrics": None,
    }
    captured = {}

    class CapturingHarness:
        def __init__(self, cfg, emit):
            pass

        def reason(self, stage, instructions, data):
            captured["instructions"] = instructions
            captured["data"] = data
            return {
                "ground_truth_matches": [],
                "finding_labels": [{"index": 0, "label": "valid_extra", "reason": "Verified."}],
            }

    monkeypatch.setattr(review_benchmark, "Harness", CapturingHarness)
    score_run_with_judge(dataset, run_doc, reasoning_effort="high", mirror=mirror)
    assert "finding_context" in captured["instructions"]
    assert "diff --git a/z_target.ts b/z_target.ts" in captured["data"]["diff_excerpt"]
    assert "return x + 1;" in captured["data"]["diff_excerpt"]
    ctx = captured["data"]["finding_context"]
    assert len(ctx) == 1
    assert ctx[0]["path"] == "z_target.ts"
    assert ctx[0]["line"] == 21
    assert "   1: export function header() { return '...args_visible_in_context'; }" in ctx[0]["snippet"]
    assert "  21: export function target(x: number) { return x + 1; }" in ctx[0]["snippet"]


def test_dry_run_includes_advisory_only_hint(tmp_path):
    from arondir import review_benchmark

    mirror, case = _make_temp_mirror(tmp_path)
    captured = []
    orig = review_benchmark.BenchmarkWorkflow._build_pass_prompt

    def spy_prompt(self, *args, **kwargs):
        captured.append((args[8], kwargs.get("advisory_only")))
        return orig(self, *args, **kwargs)

    import unittest.mock
    with unittest.mock.patch.object(review_benchmark.BenchmarkWorkflow, "_build_pass_prompt", spy_prompt):
        res = run_case(case, mirror=mirror, rules_dir=str(_HUMAN_LIKE_DIR), max_passes=3, dry_run=True)
    assert res["status"] == "dry_run_ok"
    assert ("default", False) in captured
    assert ("conventions", True) in captured
    assert ("design", True) in captured


def test_judge_rejects_duplicate_or_missing_ids_indices_and_bad_matched_indices(tmp_path):
    _, case = _make_temp_mirror(tmp_path)
    dataset = {"cases": [case]}
    base_run = {
        "results": [{
            "pr_number": case["pr_number"],
            "is_clean_control": False,
            "status": "ok",
            "verdict": "COMMENT",
            "body": "Remove debug log.",
            "findings": [{"path": "src/calc.ts", "line": 3, "rule_id": "defects", "severity": "advisory", "body": "Log."}],
            "pr_findings": [],
        }],
        "metrics": {},
        "judge_metrics": None,
    }

    bad_payloads = [
        {"ground_truth_matches": [], "finding_labels": [{"index": 0, "label": "matches_human"}]},
        {
            "ground_truth_matches": [
                {"id": "pr999-1", "status": "matched", "matched_indices": [0]},
                {"id": "pr999-1", "status": "missed", "matched_indices": []},
            ],
            "finding_labels": [{"index": 0, "label": "matches_human"}],
        },
        {
            "ground_truth_matches": [{"id": "pr999-1", "status": "matched", "matched_indices": [0]}],
            "finding_labels": [],
        },
        {
            "ground_truth_matches": [{"id": "pr999-1", "status": "matched", "matched_indices": [0, 0]}],
            "finding_labels": [{"index": 0, "label": "matches_human"}],
        },
        {
            "ground_truth_matches": [{"id": "pr999-1", "status": "matched", "matched_indices": [5]}],
            "finding_labels": [{"index": 0, "label": "matches_human"}],
        },
    ]
    for payload in bad_payloads:
        class BadJudge:
            def reason(self, stage, instructions, data):
                return payload

        scored = score_run_with_judge(dataset, base_run, harness=BadJudge())
        assert "judge_error" in scored["results"][0]
        assert scored["results"][0].get("judge") is None


def test_compare_runs_rejects_dry_run_and_disjoint_common_only_and_resume_rejects_mismatch(tmp_path):
    import pytest
    from arondir import review_benchmark

    dry_doc = {"config": {"dry_run": True}, "results": [], "metrics": None}
    with pytest.raises(ValueError, match="dry-run or metrics-free"):
        compare_runs([("dry", dry_doc), ("other", dry_doc)])

    doc_a = {"config": {"dry_run": False}, "results": [{"pr_number": 1, "status": "ok"}], "metrics": {}}
    doc_b = {"config": {"dry_run": False}, "results": [{"pr_number": 2, "status": "ok"}], "metrics": {}}
    with pytest.raises(ValueError, match="No common PRs"):
        compare_runs([("a", doc_a), ("b", doc_b)], common_only=True)

    mirror, case1 = _make_temp_mirror(tmp_path)
    dataset_path = tmp_path / "dataset.json"
    dataset_path.write_text(json.dumps({"schema_version": 1, "repo": "FluffyLabs/typeberry", "cases": [case1]}))
    out_path = tmp_path / "resume.json"
    out_path.write_text(json.dumps({
        "config": {
            "model": "local",
            "endpoint": "http://127.0.0.1:8080/v1",
            "reasoning_effort": "high",
            "timeout": 600,
            "rules_dir": "",
            "max_passes": 4,
            "instructions": "",
            "rules_file": "",
            "skip_checks": True,
            "no_pass2": False,
            "dry_run": False,
        },
        "results": [],
    }))
    rc = review_benchmark.main([
        "run", "--dataset", str(dataset_path), "--mirror", str(mirror),
        "--out", str(out_path), "--model", "remote", "--reasoning-effort", "high", "--resume",
    ])
    assert rc == 2


def test_run_case_records_workflow_stage_events_in_events_summary(tmp_path):
    mirror, case = _make_temp_mirror(tmp_path)

    class DemoteHarness:
        def __init__(self, cfg, emit):
            self.emit = emit

        def ask(self, stage, checkout, prompt, **kwargs):
            return json.dumps({
                "verdict": "COMMENT",
                "body": "Observation recorded.",
                "terminal": False,
                "findings": [{
                    "rule_id": "defects",
                    "severity": "advisory",
                    "path": "src/unrelated.ts",
                    "line": 1,
                    "body": "Out-of-diff finding triggers demotion event.",
                }],
                "pr_findings": [],
            })

    res = run_case(
        case,
        mirror=mirror,
        max_passes=1,
        harness_factory=DemoteHarness,
    )
    assert res["status"] == "ok"
    assert res["events_summary"].get("review_finding_demoted_to_pr") == 1


def test_run_case_supports_named_model_profiles_and_typeberry_v2_dry_run(tmp_path):
    from arondir.review_benchmark import _parse_model_profiles, _parse_routes

    mirror, case = _make_temp_mirror(tmp_path)
    profiles = _parse_model_profiles(["fast=remote:low"])
    routes = _parse_routes(["pr_review_verify=default"])
    v2_dir = Path(__file__).resolve().parent.parent / "benchmarks" / "typeberry_reviews" / "profiles" / "typeberry_v2"
    dry = run_case(
        case,
        mirror=mirror,
        model="remote",
        reasoning_effort="high",
        rules_dir=str(v2_dir),
        max_passes=3,
        model_profiles=profiles,
        routes=routes,
        dry_run=True,
    )
    assert dry["status"] == "dry_run_ok"
    assert dry["rule_warnings"] == []
    by_pass = {p["pass_name"]: p for p in dry["passes"]}
    assert set(by_pass) == {"default", "conventions", "design"}
    assert by_pass["conventions"]["model_label"] == "default"
    assert by_pass["default"]["model_label"] == "default"
    assert by_pass["design"]["model_label"] == "default"
    assert "consistency" not in by_pass["conventions"]["rule_ids"]

    # Custom rule explicitly pinned to a named model profile routes to that profile.
    custom_dir = tmp_path / "routed_rules"
    custom_dir.mkdir()
    (custom_dir / "review.toml").write_text('[rules.duplication]\npass = "fast_check"\nmodel = "fast"\n')
    routed_dry = run_case(
        case,
        mirror=mirror,
        model="remote",
        reasoning_effort="high",
        rules_dir=str(custom_dir),
        max_passes=5,
        model_profiles=profiles,
        routes=routes,
        dry_run=True,
    )
    assert routed_dry["status"] == "dry_run_ok"
    assert routed_dry["rule_warnings"] == []
    routed_by_pass = {p["pass_name"]: p for p in routed_dry["passes"]}
    assert routed_by_pass["fast_check"]["model_label"] == "fast"


def test_run_case_min_confidence_wires_config_and_records_event(tmp_path):
    from arondir import review_benchmark

    mirror, case = _make_temp_mirror(tmp_path)
    seen_cfg = {}

    class ConfidenceHarness:
        def __init__(self, cfg, emit):
            seen_cfg["min_confidence"] = cfg["reviews"]["min_confidence"]
            self.emit = emit

        def model_context(self, profile):
            from contextlib import nullcontext
            return nullcontext()

        def ask(self, stage, checkout, prompt, **kwargs):
            return json.dumps({
                "verdict": "COMMENT",
                "body": "Two observations.",
                "terminal": False,
                "findings": [
                    {
                        "rule_id": "defects",
                        "severity": "advisory",
                        "path": "src/calc.ts",
                        "line": 2,
                        "body": "Keep real advisory.",
                    },
                    {
                        "rule_id": "consistency",
                        "severity": "advisory",
                        "path": "src/calc.ts",
                        "line": 3,
                        "body": "Drop noisy nitpick.",
                    },
                ],
                "pr_findings": [],
            })

        def reason(self, stage, instructions, data):
            assert stage == "review_confidence"
            return {
                "ratings": [
                    {"index": 0, "confidence": "high", "reason": "Verified."},
                    {"index": 1, "confidence": "low", "reason": "Nitpick."},
                ]
            }

    res = run_case(
        case,
        mirror=mirror,
        max_passes=1,
        min_confidence="medium",
        harness_factory=ConfidenceHarness,
    )
    assert seen_cfg["min_confidence"] == "medium"
    assert res["status"] == "ok"
    assert res["events_summary"].get("review_confidence_filtered") == 1
    assert res["confidence_filter"] == {
        "min_confidence": "medium",
        "kept": 1,
        "dropped": 1,
        "dropped_blocking": 0,
        "dropped_advisory": 1,
        "fallback": False,
    }
    assert len(res["findings"]) == 1
    assert res["findings"][0]["line"] == 2
    assert res["findings"][0]["confidence"] == "high"

    # CLI --min-confidence mismatch on --resume exits with code 2.
    dataset_path = tmp_path / "ds_conf.json"
    dataset_path.write_text(json.dumps({"schema_version": 1, "repo": "FluffyLabs/typeberry", "cases": [case]}))
    out_path = tmp_path / "res_conf.json"
    out_path.write_text(json.dumps({
        "config": {
            "model": "remote",
            "endpoint": "http://127.0.0.1:8080/v1",
            "reasoning_effort": "high",
            "timeout": 600,
            "rules_dir": "",
            "max_passes": 4,
            "max_diff_chunks": 3,
            "min_confidence": "low",
            "model_profiles": {},
            "routes": {},
            "instructions": "",
            "rules_file": "",
            "skip_checks": True,
            "no_pass2": False,
            "dry_run": False,
        },
        "results": [],
    }))
    rc = review_benchmark.main([
        "run", "--dataset", str(dataset_path), "--mirror", str(mirror),
        "--out", str(out_path), "--min-confidence", "medium", "--resume",
    ])
    assert rc == 2
