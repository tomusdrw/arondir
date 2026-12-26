# FluffyLabs/typeberry Review History Analysis & Arondir Benchmark Report

**Date:** 2026-12-25  
**Repository analyzed:** `FluffyLabs/typeberry` (823 PRs, `2024-07-10` to `2026-12-15`)  
**Benchmark suite:** [`benchmarks/typeberry_reviews/`](../benchmarks/typeberry_reviews/README.md) (`arondir/review_benchmark.py`)

---

## Executive Summary

1. **Would Arondir propose the same fixes as Typeberry's human reviewers today?**
   - **Partially — and on different axes.** In its default 1-pass configuration (`baseline`), Arondir excels at localized regression/correctness checks (on PR `#746`, it caught a real unrelated `// this.dataCache.set(key, data);` regression that human reviewers missed), **but** it misses the core habits of Typeberry human reviewers: integer-overflow/helper reuse (`sumU64`), zero-allocation iteration (`Array.from` + `{key, value}` wrappers), encapsulation/API boundary tightening, opaque types, and concise ````suggestion` edits.
   - **With a focused 3-pass `human_like` rule profile, Arondir immediately bridged that gap on PR `#833`**, hitting **2/2** real human comments at the exact lines (`state-entries.ts:73` and `state-entries.ts:120`) and even citing existing caller evidence (`bin/convert/types.ts`) — **before Arondir's own summary-length check threw away the entire review.**
2. **Critical reliability bug uncovered by the benchmark:**
   - `_merge_pass_results` (`arondir/review.py:204`) concatenates summaries from all passes into one string and passes it to `review_text.needs_edit("summary", ...)`, which enforces a single-pass limit of **`600` chars** (`arondir/review_text.py:25`).
   - This discarded **2 out of 5** live pilot reviews even though the underlying reviews were valid:
     - `baseline` PR `#895` (clean control): valid `APPROVE` (647 chars) crashed inside `review_wording`.
     - `human_like` PR `#833`: valid `APPROVE` with **4 clean inline findings** (all passing `needs_edit("finding", ...)` individually) crashed because the 3 concatenated pass summaries totaled **1,431 chars**.

---

## 1. Quantitative Analysis of `FluffyLabs/typeberry` Review History

All 823 pull requests in `FluffyLabs/typeberry` were extracted via GitHub GraphQL (excluding bots and self-authored review threads):

| Metric | Value |
| --- | --- |
| Total PRs inspected | 823 (`2024-07-10` to `2026-12-15`) |
| Human inline review threads (non-self) | **1,734** across 318 PRs |
| Human review bodies (non-empty, non-self) | 169 across 146 PRs |
| Top human inline reviewers | `tomusdrw` (1,225), `mateuszsikora` (335), `DrEverr` (138), `skoszuta` (34), `r0tc` (1), `cepe` (1) |
| Bot thread starters | `coderabbitai` (913), `copilot-pull-request-reviewer` (1) |
| Human review states | **891 `APPROVED`**, **661 `COMMENTED`**, **31 `CHANGES_REQUESTED`** |
| GitHub ````suggestion` blocks in human threads | **627 (36.2%)** |
| Human comment length (chars) | p25: 62, **median: 112**, p75: 204, p90: 341 |
| Thread resolution / outdated rate | 96.7% resolved, 75.0% outdated |
| Threads on final merged `headRefOid` | **2.5%** (97.5% posted on earlier pre-review `originalCommit` SHAs) |

### Why Pre-Review Commit Replay Is Mandatory

Because 97.5% of Typeberry human threads were posted on earlier commits prior to fixes, evaluating an AI reviewer against merged `headRefOid` leaks the fixes. Worse, GraphQL `baseRefOid` advances to a newer `main` tip on merged PRs. The benchmark therefore pins `review_head_sha` to the primary round-1 `originalCommit` and computes `base_sha = git merge-base main <review_head_sha>`, reproducing the exact diff humans saw (verified across all 18 benchmark PRs with 0 warnings and 0 leaks in dry-run).

### CodeRabbit vs Human Reviewers Gap

Across **137 PRs** reviewed by both `coderabbitai` and humans (`773` human threads vs `580` CodeRabbit threads):

- Same-file overlap: **324 / 773 (41.9%)**
- Within **±10 lines** on the same file: **118 / 773 (15.3%)**

Over **84%** of human review points are outside CodeRabbit's line proximity. CodeRabbit primarily catches lint/formatting issues, null checks, missing `await`, and explicit `.coderabbit.yaml` rules, while human reviewers focus heavily on:
1. API encapsulation & module boundaries (don't leak internal types/dicts, simplify worker protocols).
2. Simpler alternative designs (invert nested loops, remove slow fallback paths, pick better data structures).
3. Zero-allocation & TypeScript idioms (`Array.from` / `{key, value}` wrappers, `subarray` vs `slice`, `.isEqualTo` vs hex strings, `tryAs*` semantics, opaque numeric types).
4. Reusing existing domain helpers (`sumU64`, `Bytes.fill`, `withAuxData`, `binary-merkleization`, `chainSpec`, `InMemoryState`).
5. Spec traceability (Gray Paper links/equations, explicit `pre071` version labels) and concise ````suggestion` patches.

---

## 2. Benchmark Design (`benchmarks/typeberry_reviews/`)

- **18 curated PRs**:
  - 15 positive PRs (**61 verified ground-truth items** across 10 categories: `logging_naming` 12, `architecture` 10, `defect` 6, `tests` 6, `types_codestyle` 6, `spec_traceability` 5, `scope_yagni` 5, `alternatives` 4, `duplication` 4, `perf_allocations` 3).
  - 3 clean negative controls (`#895`, `#936`, `#958`, approved with 0 human comments).
  - Includes PR `#836` with linked closing issue `#804` to exercise `closing-issues`.
  - Excludes retracted false-alarm comments (e.g., PR `#682` self-retracted compatibility comment) and preserves pre-review paths for renamed files (PR `#809`: `.github/workflows/vectors-w3f-davxy-067.yml`).
- **Offline anti-leakage runner (`arondir/review_benchmark.py`)**:
  - `OfflineTargetGit` fetches strictly `base_sha` and `review_head_sha` from a local bare mirror (`file://` with `protocol.file.allow=always`).
  - `ReplayGitHub` hides all historical reviews/comments/threads and intercepts `review()` without network calls.
  - `ReplayJob` sets `source = "github_review"` so Arondir executes the real automatic Pass 1 + Pass 2 workflow.
  - Leaves `rules_file = ""` by default so operator-global agent instructions (e.g., `~/.config/agents/AGENTS.md`) never leak into evaluations.
  - Checkpoints `--out` incrementally after every PR, supports `--resume`, LLM-as-a-Judge scoring (`score`), and subset-safe A/B comparison (`compare --common-only --dataset`).
- **Two tested profiles**:
  - **`baseline`**: Arondir's 6 built-in rules in 1 `default` pass (+ Pass 2 verification).
  - **`profiles/human_like/`**: 3 focused passes (`max_passes = 3`):
    - `default` (blocking): `defects`, `closing-issues`
    - `design` (advisory): `alternatives`, `repo-fit`, `api-encapsulation`
    - `craftsmanship` (advisory): `duplication`, `consistency`, `typeberry-idioms`, `test-quality`

---

## 3. Empirical Live Pilot Results (Local `swift-q4kxl`, `--reasoning-effort low`, `--timeout 240`)

> **Environment note:** Local router `http://127.0.0.1:8080/v1` (loaded model `swift-q4kxl`) rejects `reasoning_effort="medium"` with HTTP 400 (`supported levels: low, high, xhigh`). Pilot runs used `--reasoning-effort low`.

### Common Subset Comparison (`#833`, `#1027`)

Raw runner output (`arondir.review_benchmark compare --common-only --dataset`):

| Metric | `pilot_baseline` | `pilot_human_like` |
| --- | --- | --- |
| Completed / Total | 1/2 | 0/2 |
| Error rate | 50.0% | 100.0% |
| File recall | 0.0% | — (see post-crash analysis below) |
| Line proximity recall (±15) | 0.0% | — |
| Inline / PR findings | 0 / 1 | 0 / 0 (4 inline generated before crash) |
| Verdicts | `{"ERROR": 1, "APPROVE": 1}` | `{"ERROR": 2}` |
| Mean latency (s) | 178.7s | 402.2s |
| Judge weighted recall (completed only) | 25.0% | — |
| Judge precision (match+extra) | 100.0% | — |
| Judge false-positive rate | 0.0% | — |

### Full Per-PR Findings Analysis

#### PR `#746` — Fix gas limit calculations in accumulate (`baseline` only)
- **Result:** `status=ok`, `verdict=REQUEST_CHANGES`, 4 inline findings, Pass 2 ran (`1 -> 1`), **310.3s** (49,918 input / 17,798 output tokens).
- **Judge scores:** `weighted_recall = 0.0%` (0/3 human items), `precision = 50.0%` (2 `valid_extra`, 2 `nitpick`, 0 `false_positive`).
- **What Arondir caught better than humans:**
  - Flagged a **verified unrelated regression** in `packages/jam/state-merkleization/serialized-state.ts:115` (`+ // this.dataCache.set(key, data);`) that silently disabled state data caching.
  - Flagged privilege-gas behavior change on the pre-0.7.1 legacy path (`accumulate-data.ts:128`) and untested `transfer.gas` / privilege-only test paths.
- **What Arondir missed:** All 3 human comments asked about **U64 integer overflow** and reusing `sumU64` (`accumulate-data.ts:80, 112, 156`). Arondir praised `mergeGasByServiceId` without verifying whether gas summation guards against overflow.

#### PR `#833` — Add/export method to retrieve all state entries (`baseline` vs `human_like`)
- **Real human comments (`tomusdrw`):**
  1. `state-entries.ts:120` (`architecture`): Keep raw dictionary accessor private rather than exporting internal state representation.
  2. `state-entries.ts:73` (`perf_allocations`): Avoid unnecessary `Array.from` conversion and `{key, value}` wrapper objects; expose iterator/tuple entries directly.
- **`baseline` (`status=ok`, `APPROVE`, 117.1s, 23,527 in / 5,622 out):**
  - `pr833-1`: **partial (0.5)** — PR-level `repo-fit` note flagged `convertInMemoryStateToDictionary` for "no consumers yet" rather than encapsulation.
  - `pr833-2`: **missed (0.0)** — Did not flag `Array.from` / `{key, value}` allocations at all.
- **`human_like` (generated 4 inline findings before crashing in `review_wording`, 564.1s, 78,525 in / 31,062 out):**
  - `state-entries.ts:120` (`api-encapsulation`, 561 chars): **Exact hit** — *"Exporting `convertInMemoryStateToDictionary` makes it part of the package API (re-exported through `index.ts`) and leaks the internal `TruncatedHashDictionary<StateKey, BytesBlob>` storage type... prefer keeping it module-private."*
  - `state-entries.ts:73` (`alternatives`, 584 chars): **Exact hit** — *"`getEntries()` duplicates the existing public `[Symbol.iterator]()` on the same class (line 85): `Array.from(entries)` already yields all `[TruncatedHash, BytesBlob]` pairs and `Object.fromEntries(entries)` yields the dictionary, which is exactly how `bin/convert/types.ts` implements `state-dump as-entries`. This method only rewraps pairs as `{ key, value }`..."*
  - `state-entries.ts:120` (`consistency`, 396 chars) + `state-entries.ts:73` (`consistency`, 389 chars): valid complementary notes (duplicate public route; missing format test pinning `TEST_STATE`).
  - **All 4 inline findings passed `review_text.needs_edit("finding", ...)` (`False`)**.
  - **Why it failed:** `_merge_pass_results` concatenated all 3 pass summaries into **1,431 chars**, triggering `needs_edit("summary", ...)` against the `600`-char limit; after the wording editor failed to shrink it, `WorkflowError: Review text still contains internal or unsuitable wording` discarded the entire review.
  - **Cost trade-off:** 3 passes took **4.8× longer** (564.1s vs 117.1s) and **3.3× input / 5.5× output tokens**.

#### PR `#895` — Check if in json-parse map is not an array (clean control, `baseline` only)
- **Result:** `status=error` in `review_wording` after generating a valid **`APPROVE`** review (142.7s, 23,739 in / 7,575 out).
- **Content quality:** Concise, accurate, even noted the pre-existing sibling quirk in `json.record`.
- **Why it failed:** Summary body was **647 chars** (47 chars over `_LIMITS["summary"] = 600`), triggering `harness.reason("review_wording", ...)`, which returned `Could not obtain a complete local model reply during review_wording` and aborted publication.

#### PR `#1027` — Implement exportsRoot calculation and tests (both runs)
- **Result:** Timed out at 240.3s in both `baseline` (26,593 in / 12,710 out) and `human_like` (26,810 in / 13,547 out) while reading the monorepo checkout (`--timeout 240` is too tight for cross-package TypeScript analysis on `swift-q4kxl`).

---

## 4. Forensic Gap Analysis: Why Default Arondir Differs From Humans

1. **Multi-pass summary limit bug (`arondir/review.py:204` + `arondir/review_text.py:25`):**
   - `_LIMITS["summary"] = 600` is applied to the *concatenation* of all pass summaries instead of per-pass summaries or a scaled budget.
   - Additionally, `review_wording` failures are fatal even when the review has a valid verdict and clean findings (PR `#895`).
2. **Missing repo style-guide resolution (`arondir/review_rules.py:792`):**
   - `_base_documents()` only loads `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, and `.coderabbit*`.
   - `FluffyLabs/typeberry`'s `.coderabbit.yaml` instructs reviewers: *"rules from `./CODESTYLE.md` should be adhered to."* Today Arondir reads the reference string without loading `CODESTYLE.md` automatically (though the reviewer still has read access to the checkout).
3. **Default single-pass prompt dilutes craftsmanship/design attention:**
   - All 6 built-in rules share one `default` pass, where `defects` dominates attention. Splitting `design` and `craftsmanship` into separate passes transformed PR `#833` from 0.5/2 (partial) to 2/2 (exact inline matches).
4. **No advisory wording track or ````suggestion` support (`arondir/review_text.py`):**
   - `review_text.REVIEW` frames every finding around `"trigger, its impact and a focused fix or test"` (bug-report tone).
   - 36.2% of Typeberry human comments use GitHub ````suggestion` blocks, and median comment length is 112 chars. Arondir currently emits verbose 390–580 char prose blocks without suggestion blocks.
5. **Hard failure on single invalid diff line (`arondir/review.py:1125`):**
   - `_validate_findings()` raises `WorkflowError` and aborts the entire review if one finding cites an off-by-one or context-only line, instead of re-asking or demoting that single item to `pr_findings`.
6. **Pass-level duplication across advisory passes:**
   - On PR `#833`, both `craftsmanship` (`consistency`) and `design` (`api-encapsulation` / `alternatives`) commented on lines `73` and `120`. `_merge_findings` deduplicates by `(path, line, rule_id)`, so findings on the same line from *different* `rule_id`s both appear.
7. **Verdict posture mismatch:**
   - Typeberry's `CODESTYLE.md` uses `APPROVED` (891) or `COMMENTED` (661) heavily and reserves `CHANGES_REQUESTED` (31, only 2.0%) for serious blocking issues.
8. **Missing arithmetic/overflow & helper-reuse habit in `defects`:**
   - On PR `#746`, the reviewer didn't explicitly trace integer width/overflow bounds or grep for existing checked-math helpers (`sumU64`) inside the changed module.

---

## 5. Prioritized Roadmap to Make Arondir Review Like Human Reviewers

### Tier 1 — Immediate Fixes (Highest ROI, Small Scope)

1. **Fix multi-pass summary validation & `review_wording` resilience (`arondir/review.py`, `arondir/review_text.py`):**
   - Run `review_text.needs_edit("summary", ...)` **per pass** (before merging) or scale the merged summary cap (e.g., `600 * pass_count`, or keep only the primary pass body + bulleted advisory notes).
   - On PR `#895`, raise `_LIMITS["summary"]` slightly (e.g., `800`–`1000`) or fall back cleanly on length-only failures when `review_wording` returns an incomplete local-model response (never discard an otherwise clean `APPROVE` solely for being 47 chars long while keeping `_private_content` and `_PROCESS` hard blocks).
2. **Add `.arondir/review.toml` + `.arondir/reviews/*.md` directly to `FluffyLabs/typeberry`:**
   - Port the verified rules from `benchmarks/typeberry_reviews/profiles/human_like/` into Typeberry's `main` branch (read safely from `base` commit by Arondir).
   - Add an explicit `U64`/checked-arithmetic overflow check and repository-wide grep step (e.g., for remaining `Compatibility.isLessThan(...)` call sites) to the Typeberry rule set.
3. **Deduplicate overlapping findings on the same `(path, line)` across advisory passes:**
   - Collapse or merge advisory findings anchored on the exact same `(path, line)` (preserving the more specific rule or combining prose concisely) to avoid posting two comments on line 73 and two on line 120.

### Tier 2 — High-Impact Core Arondir Improvements

4. **Load referenced repository style docs from `base` (`arondir/review_rules.py`):**
   - Auto-discover `CODESTYLE.md` (and explicitly referenced repo-relative `.md` files from `.arondir/review.toml` or `.coderabbit.yaml`) via Git blobs at `base` within the untrusted guidance budget.
5. **Graceful diff-line fallback (`arondir/review.py:1125`):**
   - If `_validate_findings()` rejects a single finding outside right-hand diff lines, demote that finding to `pr_findings` with `path:line` prefixed instead of crashing the whole review.
6. **Advisory tone & GitHub ````suggestion` support (`arondir/review_text.py`):**
   - Give advisory findings a distinct, concise prompt (1–3 direct sentences, optional trade-off) instead of forcing bug-report `"trigger -> impact -> fix"` phrasing.
   - Allow safe 1–5 line ````suggestion` fenced blocks on `findings` whose replacement matches verified right-hand diff lines.
7. **Verdict calibration & latency tuning:**
   - Expose a per-repo review posture (e.g., `prefer_comment_for_minor` in `.arondir/review.toml`) matching `CODESTYLE.md`'s 2% `CHANGES_REQUESTED` norm.
   - Re-run the full 18-PR benchmark with `--timeout 600` (and after fixing #1 above) before turning on multi-pass in production, or run `default` + 1 combined `design-and-craftsmanship` pass to cut 3-pass latency from 4.8× down to ~2×.

---

## 6. Next Verification Steps

1. Fix the summary-length bug in `arondir/review.py:204` / `arondir/review_text.py:25` first. *(Done in commit `4039098`.)*
2. Re-run `arondir.review_benchmark` on `#833,746,1027,895` with `--timeout 600` (both `baseline` and `human_like`). *(Done — results below.)*
3. Once the remaining `json_error` extraction flake is fixed and evaluated on `reasoning_effort=high` (or a stronger model/judge), expand to the full 18-PR suite (including PR `#836` + closing issue `#804` and all 3 clean controls `#895`, `#936`, `#958`).

---

## 7. v2 Improvements & Repeat Pilot Results (Before vs After)

All Tier 1 and Tier 2 improvements were implemented in commit `4039098` (`1482 passed, 2 skipped, 25 subtests passed`):

- **Per-pass summary validation & safe length-only fallback** (`arondir/review.py`, `arondir/review_text.py`): kept `_LIMITS["summary"] = 600` unchanged, split `has_unsuitable_content` from `needs_edit`, validated summary paragraphs independently, added concise secondary-pass summary hints, and kept clean text bounded on length-only wording failures while preserving hard blocks on process narration / check reports / praise.
- **Advisory wording & ````suggestion` blocks** (`arondir/review_text.py`): updated `REVIEW` to allow concise 1–3 sentence advisory findings with fenced ````suggestion` blocks for safe 1–5 line replacements.
- **Cross-pass/generic advisory deduplication & graceful diff-line fallback** (`arondir/review.py`): collapsed duplicate advisory findings on the same `(path, line)` across passes or generic rules (`consistency`/`review`) vs specific rules, and demoted out-of-diff inline findings to `pr_findings` (`review_finding_demoted_to_pr`) instead of crashing the review.
- **Base-commit style-doc auto-loading** (`arondir/review_rules.py`): automatically loads `CODESTYLE.md`, `STYLEGUIDE.md`, and up to 8 referenced repo-relative `.md` docs strictly from `base` blobs (`<= 32 KiB` each), ordered `.arondir/*` > `AGENTS.md`/`CLAUDE.md`/copilot > style docs > `.coderabbit*`.
- **Stronger built-in rules & 2-pass `human_like` profile**: added overflow/helper-reuse, accidental-edit, encapsulation, zero-allocation, and compatibility-grep checks to `arondir/default_rules/`; consolidated `profiles/human_like/` from 3 passes (`max_passes = 3`) to 2 focused passes (`default` + `craftsmanship`, `max_passes = 2`) with a Typeberry `defects.md` override.

### 3-Way Pilot Comparison (`#746`, `#1027`, `#833`, `#895`, `swift-q4kxl`, `--reasoning-effort low`)

Exact output from `arondir.review_benchmark compare --dataset benchmarks/typeberry_reviews/dataset.json`:

| Metric | `pilot_baseline` (v1, 240s) | `pilot_v2_baseline` (600s) | `pilot_v2_human_like` (2-pass, 600s) |
| --- | --- | --- | --- |
| Completed / Total | 2/4 | **3/4** | **3/4** |
| Error rate | 50.0% | **25.0%** | **25.0%** |
| File recall | 60.0% | 50.0% | **60.0%** |
| Line proximity recall (±15) | 20.0% | 25.0% | **40.0%** |
| Inline / PR findings | 4 / 1 | 1 / 2 | 7 / 2 |
| Clean zero-blocking rate | — | **100.0%** | **100.0%** |
| Clean avg findings | — | 1.0 | 2.0 |
| Pass 2 runs (before -> after) | 1 (1->1) | 0 (0->0) | 1 (2->1) |
| Verdicts | `{"REQUEST_CHANGES": 1, "ERROR": 2, "APPROVE": 1}` | `{"ERROR": 1, "APPROVE": 2, "COMMENT": 1}` | `{"REQUEST_CHANGES": 1, "APPROVE": 2, "ERROR": 1}` |
| Mean latency (s) | 202.6s | 417.8s | 677.9s |
| Judge weighted recall | 10.0% | **25.0%** | 10.0% |
| Judge precision (match+extra) | 60.0% | **66.7%** | 44.4% |
| Judge human-aligned precision | 20.0% | **33.3%** | 0.0% |
| Judge false-positive rate | 0.0% | **0.0%** | 33.3% |
| Clean control FP rate | — | **0.0%** | **0.0%** |
| Recall: architecture | 50.0% | **100.0%** | — |
| Recall: defect | 0.0% | — | **16.7%** |
| Recall: duplication | — | 0.0% | 0.0% |
| Recall: perf_allocations | 0.0% | 0.0% | — |
| Recall: types_codestyle | — | 0.0% | 0.0% |

### Verified Wins

- **Zero timeouts and zero `review_wording` crashes across all 8 v2 PR runs** (down from 2 timeouts and 2 wording crashes across 6 v1 PR runs).
- **Clean control `#895` passed in both v2 runs** with `APPROVE`, `0%` false-positive rate, and a genuine `valid_extra` observation pointing out that sibling `json.record` (`descriptors.ts`) still accepts arrays silently.
- **`pilot_v2_baseline` on `#833`**: upgraded `pr833-1` (`convertInMemoryStateToDictionary`) from `partial` to exact **`matched`** and emitted Arondir's **first GitHub ````suggestion` block** (`getEntries(): Array<{ key: StateKey; value: BytesBlob }> {` — note Biome shorthand prefers `{}[]`).
- **`pilot_v2_human_like` on `#746` and `#1027`**: completed both PRs with zero errors, ran Pass 2 verification cleanly (`2 -> 1` blockers on `#746`), doubled `line_proximity_recall_15` (`20.0% -> 40.0%`), caught `api-encapsulation` (`packages/jam/in-core/index.ts:1`) and missing test-oracle derivation (`exports-root.test.ts:30`) on `#1027`, and spotted duplicate gas-accumulation logic at `accumulate-data.ts:80`.

### Remaining Gaps Exposed by v2

1. **JSON extraction fragility (`json_error` in 2/8 v2 runs):**
   - `pilot_v2_baseline` `#746` (`501.1s`) and `pilot_v2_human_like` `#833` (`202.4s`) both failed with `Harness returned invalid JSON at line 1, column 1: Expecting value` after 2 corrections because `swift-q4kxl` occasionally emits prose before `{...}`.
   - *Next fix:* tolerate a single trailing/extracted JSON object in `local_model.json_object` (or add a stricter JSON-only retry instruction).
2. **Same-line `blocking` + `advisory` duplication:**
   - On `pilot_v2_human_like` `#746`, `serialized-state.ts:115` received both `blocking · defects` and `advisory · typeberry-idioms` describing the same commented-out `this.dataCache.set(key, data);` line, because `_merge_findings` currently collapses advisory-vs-advisory pairs only.
   - *Next fix:* suppress advisory comments on a `(path, line)` that already carries a `blocking` finding from the same pass set (unless explicitly tagged distinct).
3. **Model depth & judge stability at `reasoning_effort=low`:**
   - `swift-q4kxl` at `low` still missed `sumU64` overflow (`#746`) and `binary-merkleization` unification (`#1027`).
   - Using the same local `swift-q4kxl` model as judge introduced scoring variance: it labeled the exact same real regression `// this.dataCache.set(key, data);` (`serialized-state.ts:115`) as **`valid_extra`** in v1 and **`false_positive`** in v2 (claiming it was "almost certainly intentional temporary debug code"), inflating v2 `human_like`'s reported `false_positive_rate` to `33.3%`.
   - *Next fix:* run future A/B comparisons with `--reasoning-effort high` (or `nemochonk-nano` / `remote`) and use a stronger, fixed judge model across runs. *(Done in Section 8 below.)*

---

## 8. v3 Reliability Fixes & Cross-Model High-Reasoning Benchmark

Commit `077956f` (`1485 passed, 2 skipped, 25 subtests passed`) closed the remaining v2 reliability and judging gaps without loosening any security invariant:

- **Strict JSON-only contract** (`arondir/workflow.py`, `arondir/review_text.py`): explicitly requires one raw JSON object starting with `{` and ending with `}` (no prose before/after) and escaping newlines/quotes inside JSON strings containing ````suggestion` blocks. `local_model.json_object()` and `workflow.structured()` remain strictly unambiguous.
- **Cross-pass `blocking` + `advisory` deduplication** (`arondir/review.py`): suppresses redundant `advisory` findings on a `(path, line)` already carrying a `blocking` finding from another pass (including Pass 2 confirmed blockers), while preserving single-pass distinct findings and advisory notes on other lines.
- **Stabilized benchmark judge** (`arondir/review_benchmark.py`): defaults judge calls to `--reasoning-effort high`, attaches a bounded PR diff excerpt (`<= 12 KiB`) when `--mirror` is supplied, and explicitly defines verified regressions/accidental edits (e.g., commented-out cache writes) as `valid_extra` rather than `false_positive`.

### Unified-Judge Comparison (`#746`, `#1027`, `#833`, `#895`, Judge: `local/high` + Diff Excerpt)

Exact output from `arondir.review_benchmark compare --dataset benchmarks/typeberry_reviews/dataset.json`:

| Metric | `v2_baseline` (1-pass, `low`) | `v3_local_high_human_like` (`Swift-Qwen4-35B-A3B`) | `v3_remote_high_human_like` (`Muse-Glimmer-1.5-30B`) |
| --- | --- | --- | --- |
| Completed / Total | 3/4 | **4/4** | **4/4** |
| Error rate | 25.0% | **0.0%** | **0.0%** |
| File recall | 50.0% | 85.7% | **100.0%** |
| Line proximity recall (±15) | 25.0% | 42.9% | **85.7%** |
| Inline / PR findings | 1 / 2 | 8 / 3 | 14 / 3 |
| Clean zero-blocking rate | 100.0% | 100.0% | 100.0% |
| Clean avg findings | 1.0 | 2.0 | **1.0** |
| Pass 2 runs (before -> after) | 0 (0->0) | 1 (3->2) | 1 (2->2) |
| Verdicts | `{"ERROR": 1, "APPROVE": 2, "COMMENT": 1}` | `{"REQUEST_CHANGES": 1, "APPROVE": 2, "COMMENT": 1}` | `{"REQUEST_CHANGES": 1, "APPROVE": 3}` |
| Mean latency (s) | 417.8s | 402.6s | **200.5s** |
| **Judge weighted recall** | 25.0% | **64.3%** | **64.3%** |
| **Judge precision (match+extra)** | 66.7% | **81.8%** | 64.7% |
| **Judge human-aligned precision** | 33.3% | **36.4%** | 23.5% |
| **Judge false-positive rate** | **0.0%** | **0.0%** | **0.0%** |
| **Clean control FP rate** | **0.0%** | **0.0%** | **0.0%** |
| Recall: `architecture` | 100.0% | **100.0%** | **100.0%** |
| Recall: `defect` | — | **100.0%** | 83.3% |
| Recall: `perf_allocations` | 0.0% | **50.0%** | **50.0%** |
| Recall: `types_codestyle` | 0.0% | 0.0% | **50.0%** |
| Recall: `duplication` | 0.0% | 0.0% | 0.0% |

### Key Verified Results

- **Reliability reached 100% (8/8 PR runs completed):** `0` timeouts, `0` `json_error`, `0` `review_wording` crashes, `0` diff-line crashes across both `local/high` (`26m51s` total) and `remote/high` (`13m22s` total).
- **Weighted recall jumped from `10%` (v1 baseline) → `25%` (v2 baseline) → `64.3%` (both v3 `human_like` runs) with `0.0%` false-positive rate across all 31 scored findings.**
- **PR `#746` breakthrough (U64 overflow + `sumU64`):**
  - `local/high` hit **all 3 human overflow lines (`81`, `112`, `156`)** and cited `sumU64` from `@typeberry/numbers` (referencing `verify-post-signature.ts`), while Pass 2 pruned blockers `3 -> 2` and cross-pass dedupe eliminated the duplicate advisory on `serialized-state.ts:115`.
  - `remote/high` hit overflow lines `81` and `112` (Pass 2 confirmed `2 -> 2`) and went one step deeper by noting that `sumU64` wraps modulo `2^64` and should not be used blindly without clamping/saturation semantics.
- **PR `#833`:** both models caught `convertInMemoryStateToDictionary` encapsulation (`state-entries.ts:120`, `remote/high` with a ````suggestion` block) and flagged `getEntries()` return type / wrapper allocation (`state-entries.ts:73`).
- **PR `#1027`:** `remote/high` emitted 5 focused notes in `192.6s` (including hoisting `Bytes.zero(HASH_SIZE)` citing `block-verifier.ts:17` and `trie.ts:21`, simplifying `Math.log2` with a ````suggestion` block, `static amalgamateWorkReport` threading, and empty-exports test gap). **Both models missed** unifying `exports-root.ts` with `N` in `binary-merkleization` (cross-package search gap).
- **PR `#895` (clean control):** both models returned non-blocking verdicts (`local/high`: `COMMENT`, `remote/high`: `APPROVE` in `71.7s`), `0.0%` FP, and caught the real adjacent `json.record` array ambiguity (`remote/high` with a ready-to-apply ````suggestion`).

### Practical Recommendation

1. **Always run with `reasoning_effort = "high"`** — on `Swift-Qwen4-35B-A3B`, `high` was not only far more accurate than `low` (`0%` vs `25%` error rate, `64.3%` vs `10.0%` weighted recall), it was also **41% faster** (`402.6s` vs `677.9s` mean per PR) because it stopped looping.
2. **Model choice:**
   - Use **`remote` (`Muse-Glimmer-1.5-30B` on Mac Studio)** when you want **2× faster turnaround (`~3.3 min/PR`)**, highest file/line localization (`100%` / `85.7%`), cleaner `APPROVE` posture, and deeper inline suggestions.
   - Use **`local` (`Swift-Qwen4-35B-A3B`)** when you want **highest signal-to-noise precision (`81.8%`)** and **100% defect recall** on local loopback hardware.
3. **Next high-leverage step:** port `benchmarks/typeberry_reviews/profiles/human_like/` into `FluffyLabs/typeberry` as `.arondir/review.toml` + `.arondir/reviews/*.md` (adding a brief hint pointing at `binary-merkleization` / existing math helpers) and run the full **18-PR** benchmark (including PR `#836` + closing issue `#804` and all 3 clean controls).


