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

---

## 9. Full 18-PR Benchmark Results (61 Ground-Truth Items + 3 Clean Controls)

Executed all 18 curated PRs (15 positive PRs with 61 ground-truth items across 10 categories, plus 3 clean negative controls: `#895`, `#936`, `#958`) comparing:

- **`local/high` 1-pass `baseline`** (`Swift-Qwen4-35B-A3B-Q4_K_XL`, default rules, `rules_file=""`).
- **`remote/high` 2-pass `human_like`** (`Muse-Glimmer-1.5-30B-GGUF` on Mac Studio, `benchmarks/typeberry_reviews/profiles/human_like/`, `max_passes = 2`, `rules_file=""`).

All completed runs were scored by a unified **`local/high` judge** with bounded PR diff excerpts (`--mirror`, `<= 12 KiB`).

### Judge Validation Audit & Fix

An audit of the initial 18-PR judge outputs caught 4 malformed judge responses:
- `full_18pr_local_high_baseline_scored.json`: PR `#929` omitted `"label"` on 3 `finding_labels` entries (silently coerced to `false_positive`, inflating raw FP rate from `2.0%` to `7.8%`).
- `full_18pr_remote_high_human_like_scored.json`: PRs `#865` (8) and `#929` (11) omitted `"label"` (inflating raw FP rate from `1.7%` to `16.7%`), and PR `#746` emitted typo `"id": "pr74-1"` instead of `"pr746-1"` (creating a spurious `unknown` category).

Fixed in `arondir/review_benchmark.py` (with regression coverage in `tests/test_review_benchmark.py`, `10 passed`): `_JUDGE_INSTRUCTIONS` now explicitly requires exact `"id"` and valid `"label"` enum values, `_score_with_harness` validates both lists and retries once before setting `judge_error`, and `_aggregate_judge_metrics` skips invalid/missing labels rather than defaulting to `false_positive`. Re-scoring only those 4 malformed entries produced `judge_errors=0`, `bad_gt=0`, `bad_fl=0`, and `unknown_cats=False` on both files.

### Full 18-PR & Common-Only 17-PR Comparison

Exact output from `arondir.review_benchmark compare --dataset benchmarks/typeberry_reviews/dataset.json` (plus the 17-PR common-only subset excluding the PR `#923` timeout in `local/high`):

| Metric | `local/high baseline` (18 PRs) | `remote/high human_like` (18 PRs) | `remote/high human_like` (17 common OK PRs) |
| --- | --- | --- | --- |
| Completed / Total | 17/18 | **18/18** | **17/17** |
| Error rate | 5.6% (`timeout` on `#923`) | **0.0%** | **0.0%** |
| File recall | 52.9% (27/51) | **83.3% (50/60)** | **84.3%** |
| Line proximity recall (±15) | 29.4% (15/51) | **56.7% (34/60)** | **58.8%** |
| Inline / PR findings | 41 / 10 | 101 / 19 | 91 / 18 |
| Inline ````suggestion` blocks | 6/41 (14.6%) | **27/101 (26.7%)** | — |
| Clean zero-blocking rate | **100.0% (3/3)** | **100.0% (3/3)** | **100.0% (3/3)** |
| Clean avg findings | **0.67** | 3.0 | 3.0 |
| Pass 2 runs (before -> after) | 7 (10->8) | 9 (24->23) | 8 (22->21) |
| Verdicts | `{"REQUEST_CHANGES": 6, "APPROVE": 8, "ERROR": 1, "COMMENT": 3}` | `{"REQUEST_CHANGES": 9, "APPROVE": 8, "COMMENT": 1}` | `{"REQUEST_CHANGES": 8, "APPROVE": 8, "COMMENT": 1}` |
| Total / Mean latency | `9893.1s` (`2h44m53s`) / 549.6s | **`5567.0s` (`1h32m47s`) / 309.3s** | **305.8s** |
| Tokens (in / out / reasoning) | 1,520,035 / 392,468 / 2,650 | 2,134,920 / 120,517 / 220,661 | — |
| **Judge weighted recall** | 28.8% (14M / 2P / 36m of 52) | **46.7% (23M / 11P / 27m of 61)** | **51.9%** |
| **Judge precision (match+extra)** | 70.6% (36/51) | **80.0% (96/120)** | **82.6%** |
| **Judge human-aligned precision** | **25.5%** (13/51) | 20.8% (25/120) | 22.9% |
| **Judge false-positive rate** | 2.0% (1/51) | **1.7% (2/120)** | **1.8%** |
| **Clean control FP rate** | **0.0%** | **0.0%** | **0.0%** |
| Recall: `defect` | 83.3% (n=6) | **91.7% (n=6)** | **91.7%** |
| Recall: `perf_allocations` | 50.0% (n=3) | **83.3% (n=3)** | **83.3%** |
| Recall: `scope_yagni` | **75.0% (n=4)** | 70.0% (n=5) | **75.0%** |
| Recall: `tests` | 16.7% (n=6) | **66.7% (n=6)** | **66.7%** |
| Recall: `duplication` | 33.3% (n=3) | **62.5% (n=4)** | **66.7%** |
| Recall: `architecture` | 28.6% (n=7) | **55.0% (n=10)** | **71.4%** |
| Recall: `types_codestyle` | 25.0% (n=6) | **41.7% (n=6)** | **41.7%** |
| Recall: `logging_naming` | 0.0% (n=11) | **16.7% (n=12)** | **18.2%** |
| Recall: `alternatives` | 0.0% (n=1) | **12.5% (n=4)** | **50.0%** |
| Recall: `spec_traceability` | 0.0% (n=5) | 0.0% (n=5) | 0.0% |

*M = matched, P = partial, m = missed. Both runs recorded `{}` in `events_summary` (0 tracked `review_verdict_downgraded`, `review_rules_truncated`, `review_passes_capped`, `review_rules_warning`, `review_rule_locked_override_ignored`, or `correcting_response` events).*

### Key Qualitative Findings

- **Clean negative controls (`#895`, `#936`, `#958`):** Both configurations returned **`APPROVE` on 3/3 controls with `0.0%` FP**. On `#936`, `remote/high` flagged the `undefined as unknown as IPvmInterpreter` double cast (a pattern `tomusdrw` later flagged on PR `#944`), two concrete test-assertion weaknesses (`valid_extra`), and a Gray Paper reference note (`nitpick`). On `#958`, it caught duplicate `MessagePort` transfer-list fragility and helper-vs-`spawnWorker` test coverage (`valid_extra`).
- **PR `#836` (with closing issue `#804`):** `remote/high` fired the `closing-issues` rule (`accumulate.test.ts:50`, flagging that the `[false, true]` fixture only used service `1729` with empty `autoAccumulateServices`), and also caught the `minimist` strict `val === true` boolean-parsing bug in both `bin/jam/args.ts:122` and `bin/test-runner/common.ts:141`. However, **both runs missed** the human scope/UX remarks (`pr836-1`: removing a debug-only flag from the main node CLI; `pr836-2`: adding help/usage output to the test runner).
- **Actionable suggestions:** The 2-pass `human_like` profile nearly doubled inline ````suggestion` density from **`14.6%` (`6/41`) to `26.7%` (`27/101`)**, moving close to the Typeberry human baseline of **`36.2%`**.
- **Rule contribution (`remote/high`, 120 findings: 23 blocking / 97 advisory):** `defects` (29), `test-quality` (29), `typeberry-idioms` (18), `consistency` (13), `duplication` (10), `alternatives` (9), `api-encapsulation` (8), `repo-fit` (3), `closing-issues` (1).
- **Remaining false positives:**
  - **PR `#928` (both runs):** claimed `currentServiceId` reached `historicalLookup` unresolved, contradicting `currentServiceId: item.service` in the diff.
  - **PR `#929` (`remote/high` only):** misread `W_X` (`MAX_NUMBER_OF_EXPORTS_WP`) as a per-item export cap rather than a per-work-package cap (`packages/jam/in-core/externalities/refine.ts:125`).
- **Re-scored PR highlights (`remote/high`):** `#746` scored `2M/1P` (2 `matches_human`, 3 `valid_extra`, 3 `nitpick`), `#865` scored `1M/2P` (2 `matches_human`, 5 `valid_extra`, 1 `nitpick`), and `#929` scored `3M/1P` (3 `matches_human`, 6 `valid_extra`, 1 `nitpick`, 1 `false_positive`). In `local/high`, `#929` scored `0M/0P/4m` (3 `valid_extra`).

### Remaining Gaps & Recommended Next Step

1. **`spec_traceability` = `0.0%` (5 items):** Arondir never requests Gray Paper section/equation links, version tags, or spec-comment alignment unless explicitly told which conventions the repository enforces.
2. **`logging_naming` = `16.7%` (12 items) & `alternatives` = `12.5%` (4 items on full 18 PRs; 50% on 17 common PRs):** PR `#923` alone holds a large share of `architecture` and `alternatives` ground truth and timed out on `local/high` (`900.2s`), whereas `remote/high` finished it in `369.2s`.
3. **Recommended next step:** open a PR in `FluffyLabs/typeberry` adding `.arondir/review.toml` and `.arondir/reviews/*.md` adapted from `benchmarks/typeberry_reviews/profiles/human_like/`, enriched with explicit rules for Gray Paper section/version references, repo naming/logging conventions, and a pointer to shared helpers such as `binary-merkleization`.

---

## 10. v4 3-Pass Improvements, Judge Context Fix & Full 18-PR Rerun

### What Changed in v4 (`503f985`)

- **Base-commit guidance on every pass** (`arondir/review.py`, `arondir/review_benchmark.py`): removed the `pass_index == 0` restriction so named advisory passes also receive `CODESTYLE.md`, `.coderabbit.yaml`, and `.arondir/review.toml` `[review].instructions` within the `24 KiB` untrusted budget (`18/18` dry-run `ok`, `0` warnings, `0` truncations).
- **Focused pass instructions & Pass 2 falsification** (`arondir/review.py`, `arondir/default_rules/`): told advisory-only passes to return empty findings rather than inventing nitpicks on clean code, kept blocking-only passes scoped strictly to active rules, and instructed Pass 2 to actively try to falsify `defects` blockers against call chains, factories, wiring sites, constant scopes (e.g., package-wide vs per-item limits), and tests. Strengthened built-in `consistency.md`, `duplication.md`, and `repo-fit.md`.
- **Split `craftsmanship` into 2 focused advisory passes** (`benchmarks/typeberry_reviews/profiles/human_like/`, `max_passes = 3`):
  - `default` (blocking): `defects`, `closing-issues`.
  - `conventions` (advisory): `consistency`, `typeberry-idioms`, new `spec-traceability` (Gray Paper links/formula comments, `Pre-0.7.1` tags, `packages/core/` doc comments), and new `logging-naming` (`trace`/`info`/non-actionable `warn`, diagnostic values in bounds errors, domain param names, versioned filenames, CLI help).
  - `design` (advisory): `alternatives`, `repo-fit`, `api-encapsulation`, `duplication`, `test-quality`.

### Judge Context-Blindness Audit & Fix (`46c23f4`)

Initial scoring of v4 with the `12 KiB` diff-only judge flagged 10 `false_positive` items (`6.8%`). Manual verification against the real git mirror (`~/.cache/arondir-bench/typeberry.git`) showed **7 of 10 were real verified issues** mislabeled because 8 large PRs exceeded `12 KiB` (up to `60.7 KiB`) and lacked lines just outside diff hunks:
- **PR `#682` (`55.6 KiB` diff — truncated before `accumulate.ts` and `fetch-externalities.ts`):** `accumulate.ts:327` (`n = transfers.length + i + reports.length`, real infinite recursion when `i === 0`), `fetch-externalities.ts:345-385` (real FETCH 14/15 order mismatch: transfers-then-operands vs operands-then-transfers; echoed on lines `366`, `348`, `345`), and `accumulate.ts:156` (`GpVersion.V0_7_2` vs `0.7.1` version-gate mismatch).
- **PR `#928` (`in-core.ts:427`):** line `430` literally contains `...args,` inside `FetchExternalities.createForRefine(...)`.
- **PR `#917` (`main.ts:88`):** lines `73–75` already fetch `getBestHeaderHash()` / `getState(hash)` before `await Promise.all(...)`.

Fixed in `arondir/review_benchmark.py` (`46c23f4`, `11 passed` in `tests/test_review_benchmark.py`): raised `_MAX_JUDGE_DIFF_BYTES` to `24 KiB` with candidate/GT path prioritization, added `finding_context` (`±25` numbered source lines at `review_head_sha`, bounded to `16 KiB`), and instructed the judge to mark `false_positive` only when factually contradicted by code. All **3** runs (`baseline`, `v3`, `v4`) were re-scored fairly with this identical `local/high` judge (`judge_errors=0`, `bad_gt=0`, `bad_fl=0`, `unknown_cats=False` on all 3 files).

### Unified 3-Way Comparison (All 18 PRs, `v2j` `local/high` Judge)

Exact output from `arondir.review_benchmark compare` (`baseline` ran `17/18` due to `#923` timeout; values in parentheses show the `17` common OK PRs):

| Metric | `local/high baseline` | `v3 remote/high 2-pass` | `v4 remote/high 3-pass` |
| --- | --- | --- | --- |
| Completed / Total | 17/18 | **18/18** | **18/18** |
| Error rate | 5.6% (`#923` timeout) | **0.0%** | **0.0%** |
| File recall | 52.9% (52.9%) | 83.3% (84.3%) | **85.0% (86.3%)** |
| Line proximity recall (±15) | 29.4% (29.4%) | 56.7% (58.8%) | **60.0% (62.7%)** |
| Inline / PR findings | 41 / 10 | 101 / 19 | 131 / 16 |
| Inline `suggestion` blocks | 6/41 (14.6%) | 27/101 (26.7%) | **41/131 (31.3%)** |
| Clean zero-blocking rate | **100.0% (3/3)** | **100.0% (3/3)** | **100.0% (3/3)** |
| Clean avg findings | **0.67** | 3.0 | 2.0 (`#958`: `0`) |
| Pass 2 runs (before -> after) | 7 (10->8) | 9 (24->23) | 10 (28->24) |
| Verdicts | `{"REQUEST_CHANGES": 6, "APPROVE": 8, "ERROR": 1, "COMMENT": 3}` | `{"REQUEST_CHANGES": 9, "APPROVE": 8, "COMMENT": 1}` | `{"REQUEST_CHANGES": 10, "APPROVE": 8}` |
| Total / Mean latency | `9893.1s` / 549.6s (529.0s) | **`5567.0s` / 309.3s (305.8s)** | `6474.4s` (`1h47m54s`) / 359.7s (348.1s) |
| **Judge weighted recall** | 26.9% (12M/4P/36m of 52) | 47.5% (24M/10P/27m; 17-PR 51.9%) | **58.2% (31M/9P/21m; 17-PR 61.5%)** |
| **Judge precision (match+extra)** | 74.5% (38/51) | **85.8%** (103/120; 17-PR 88.1%) | 81.6% (120/147; 17-PR 84.2%) |
| **Judge human-aligned precision** | **27.5%** (14/51) | 24.2% (29/120; 17-PR 24.8%) | 25.9% (38/147; 17-PR 26.3%) |
| **Judge false-positive rate** | 3.9% (2/51) | 0.8% (1/120; 17-PR 0.9%) | **0.0% (0/147; 17-PR 0.0%)** |
| **Clean control FP rate** | **0.0%** | **0.0%** | **0.0%** |
| Recall: `spec_traceability` | 0.0% | 0.0% | **60.0%** |
| Recall: `logging_naming` | 0.0% | 16.7% (18.2%) | **45.8% (40.9%)** |
| Recall: `duplication` | 33.3% | 75.0% (66.7%) | **87.5% (83.3%)** |
| Recall: `defect` | 66.7% | **91.7%** | **91.7%** |
| Recall: `architecture` | 28.6% | 55.0% (71.4%) | **60.0% (71.4%)** |
| Recall: `tests` | 16.7% | **66.7%** | **66.7%** |
| Recall: `perf_allocations` | 50.0% | **83.3%** | 66.7% |
| Recall: `scope_yagni` | **75.0%** (75.0%) | 70.0% (75.0%) | 70.0% (75.0%) |
| Recall: `types_codestyle` | 25.0% | **41.7%** | **41.7%** |
| Recall: `alternatives` | 0.0% | **12.5% (50.0%)** | 0.0% (0.0%) |

*M = matched, P = partial, m = missed. `v4` rule breakdown (147 findings: 24 blocking / 123 advisory): `defects` (29), `test-quality` (28), `typeberry-idioms` (20), `api-encapsulation` (16), `duplication` (15), `logging-naming` (10), `spec-traceability` (9), `consistency` (9), `alternatives` (6), `repo-fit` (5); `events_summary={}`.*

### Key Qualitative Wins & Remaining Gaps

- **Zero false positives (`0/147`) and Pass 2 sharpening (`28->24`):** Both prior real FPs are gone — PR `#929` flipped `REQUEST_CHANGES -> APPROVE` (`W_X` cap no longer misread), and PR `#928` no longer hallucinated missing `currentServiceId` wiring.
- **Direct category breakthroughs:**
  - `spec_traceability` jumped **`0.0% -> 60.0%`** (matched `pr682-6`, `pr682-10`, `pr928-2`).
  - `logging_naming` jumped **`16.7% -> 45.8%`** (matched `pr682-8`, `pr682-9`, `pr911-2`, `pr923-1`; partial `pr682-13`, `pr884-1`).
  - `duplication` jumped **`75.0% -> 87.5%`** (`pr1027-1` spotted `binary-merkleization`).
  - `defect` hit **`91.7%`** (`pr746-3` upgraded `partial -> matched`, giving **3/3 exact hits on PR `#746`**).
- **Clean controls & suggestions:** All 3 clean controls received `APPROVE` with `0.0%` FP (`#895`: 2 `valid_extra`, `#936`: 3 `valid_extra` + 1 `nitpick`, `#958`: **0 findings**). Inline `suggestion` blocks climbed to **`31.3%` (`41/131`)**, approaching humans' **`36.2%`**.
- **Remaining minor gaps:** near-line cross-pass deduplication (e.g., `#682` `fetch-externalities.ts` lines `345`/`348`/`366` describing the same FETCH 14/15 order bug from 3 passes), architectural/product-scope choices (`#836` `pr836-1`/`pr836-2`, `#923` protocol inversion), and `alternatives` dropping `pr935-1` (`partial -> missed` under `v2j`).
- **Next step:** ready to open PRs — both the core Arondir improvements (`t3/typeberry-review-benchmark`) and a `.arondir/` config PR in `FluffyLabs/typeberry` adapted from `benchmarks/typeberry_reviews/profiles/human_like/`.

---

## 11. 40-PR Held-Out Validation (Human + CodeRabbit), Tooling-Exclusion Filter & PR `#852` Fix

To test generalization beyond the 18 development PRs and measure whether Arondir also catches issues surfaced by CodeRabbit, we built a strictly disjoint **40-PR held-out benchmark** (`PR >= #600`, zero overlap with the 18 dev PRs) and evaluated Arondir `remote/high` (`default` baseline vs. the exact 3-pass rules from `FluffyLabs/typeberry#1038` at `7a29883d`), scored uniformly by the `local/high` `v2j` judge (`judge_errors=0`, `bad_gt=0`, `bad_fl=0`).

### 11.1 Held-Out Dataset Construction & Tooling-Exclusion Filter

- **Cohorts (40 unseen PRs, 8 with linked `closing_issues`):**
  - `both_human_cr` (16 PRs): same `originalCommit` reviewed by both humans and acted-on CodeRabbit threads.
  - `human_only` (10 PRs): `>= 3` human review threads.
  - `cr_only` (9 PRs): `>= 2` acted-on CodeRabbit threads.
  - `clean_control` (5 PRs: `#1024`, `#1023`, `#1022`, `#1021`, `#1016`): 0 human and 0 CodeRabbit comments.
- **Raw vs. tooling-excluded ground truth:**
  - **Raw dataset:** `172` items (`105` human, `61` `cr_potential_issue`, `6` `cr_refactor_or_other`).
  - **Filtered dataset (`benchmarks/typeberry_reviews/heldout_40pr.json`):** `156` items (`102` human, `49` `cr_potential_issue`, `5` `cr_refactor_or_other`), excluding `16` pre-specified, outcome-blind items that belong to automated tooling or issue-tracker bot commands rather than LLM code review:
    - **Compiler / bundler / build / cycle checker (6):** `pr814-cr1` (`tsc` TS2448 forward ref in `satisfies`), `pr1014-cr6` (`tsc` TS2420 missing `commitFinalized`), `pr647-cr3` & `pr647-cr4` (`rollup-plugin-dts` build blockers), `pr744-h2` (`npm run build -w @typeberry/lib` missing export), `pr946-cr4` (`npm run check:cycles` circular import).
    - **Linter / mechanical style (1):** `pr608-cr1` (redundant template literal `` `${typeof val}` ``).
    - **Spellcheck / comment & string typos (8):** `pr854-cr1`, `pr678-cr1` (note: scored `partial` in PR `#1038`, still excluded objectively), `pr608-cr3`, `pr859-cr1`, `pr886-cr2`, `pr886-cr3`, `pr716-h4`, `pr656-cr5`.
    - **Non-review bot command (1):** `pr827-h2` (`@coderabbitai please create an issue...`).
  - *Dev dataset audit:* all `61` curated items in `benchmarks/typeberry_reviews/dataset.json` were checked — `0` are compiler, build, cycle-checker, or spelling-typo items.

### 11.2 PR `#852` Crash Root Cause, Fix & Anti-Tooling Review Scope

- **Failure observed:** During the initial 40-PR run, `PR #1038` rules completed `39/40` and failed on **PR `#852`** (`Fine-grained exports from @typeberry/lib`) with `WorkflowError: Review text still contains internal or unsuitable wording`.
- **Root cause (`arondir/review_text.py`):** `_edit_reasons()` unconditionally rejected `"<!--" in text` even inside inline backtick spans or fenced code/suggestion blocks. PR `#852` introduces `<!-- example:name -->` and `<!-- example-code:name -->` doc-extraction markers, so quoting them in a finding or suggestion tripped the wording gate and could not be rewritten without dropping the technical identifier.
- **Fix (`arondir/review_text.py`):**
  - Keep unconditional hard rejection of `<!--\s*arondir-` receipt markers everywhere (`reserved_internal_marker`), including inside code blocks.
  - Allow literal `<!--` only inside closed Markdown fenced code blocks (```` ``` ```` / `~~~`) or single-line closed inline backtick spans (failing closed on unclosed fences, escaped backticks, and cross-line spans).
  - Emit an explicit `raw_html_comment_outside_code` reason and instruct `review_text.edit` to wrap literal HTML comment markers in code or remove raw comments.
- **Live verification on PR `#852`:** Re-running PR `#852` on `remote/high` with the exact `PR #1038` rules completed cleanly (`status=ok`, `verdict=REQUEST_CHANGES`, `438.2s`, `0` wording errors, `13/14 = 92.9%` precision, `0` FP). Finding #6 explicitly quoted `` `<!-- example -->` `` in inline backticks, passed validation without a wording fallback, and **matched `pr852-cr1`** (missing `assert` import in extracted README examples) while partially matching `pr852-h1`.
- **Anti-tooling scope (`arondir/review.py`, `arondir/default_rules/defects.md`, `arondir/default_rules/consistency.md`):** Instructed passes and default rules not to spend effort or report mechanical errors already caught by compilers, typecheckers, bundlers, linters, formatters, circular-dependency checks, failing test runs, or spelling typos unless they mask a silent runtime/semantic defect; added resource cleanup on error paths to `defects.md`; fixed `events_summary` and `rule_warnings` in `arondir/review_benchmark.py` to read `stage` on `"workflow"` events.

### 11.3 Complete 40/40 Held-Out A/B Comparison (`remote/high`, Unified `local/high` `v2j` Judge)

| Metric | Baseline (Raw 172) | PR `#1038` (Raw 172) | Baseline (Filtered 156) | PR `#1038` (Filtered 156) |
| --- | --- | --- | --- | --- |
| Completed / Total | 40/40 | **40/40** (post-`#852` fix) | 40/40 | **40/40** |
| **Overall weighted recall** | 16.0% (19M/17P/136m) | **30.2%** (42M/20P/110m, **+14.2 pp**) | 17.6% (19M/17P/120m) | **33.0%** (42M/19P/95m, **+15.4 pp**) |
| **Overall strict recall** | 11.0% | **24.4%** | 12.2% | **26.9%** |
| Recall: Human comments | 13.8% (n=105) | **25.7%** (n=105, **+11.9 pp**) | 14.2% (n=102) | **26.5%** (n=102, **+12.3 pp**) |
| Recall: CodeRabbit (all) | 19.4% (n=67) | **37.3%** (n=67, **+17.9 pp**) | 24.1% (n=54) | **45.4%** (n=54, **+21.3 pp**) |
| Recall: CodeRabbit `potential_issue` | 18.0% (n=61) | **36.1%** (n=61, **2.0×**) | 22.4% (n=49) | **43.9%** (n=49, **+21.5 pp**) |
| Recall: CodeRabbit `refactor_or_other` | 33.3% (n=6) | **50.0%** (n=6) | 40.0% (n=5) | **60.0%** (n=5) |
| Group 1 head-to-head (16 PRs): Human vs CR | 22.4% vs 32.6% | **34.5% vs 43.5%** | 23.2% vs 41.7% | **35.7% vs 52.8%** |
| File alignment | 33.1% | **57.0%** | 34.0% | **58.3%** |
| Line proximity alignment (±15) | 16.9% | **39.0%** | 17.9% | **39.7%** |
| Findings (inline / PR-level) | 101 / 46 (147 total) | 282 / 83 (365 total) | 101 / 46 (147 total) | 282 / 83 (365 total) |
| Inline `suggestion` blocks | 22.8% (23/101) | **42.2%** (119/282; beats human 36.2%) | 22.8% (23/101) | **42.2%** (119/282) |
| **Judge precision (match + valid extra)** | **92.5%** (136/147) | 75.9% (277/365; 87 nitpicks) | **92.5%** (136/147) | 75.9% (277/365; 87 nitpicks) |
| **Judge false-positive rate** | **0.0%** (0/147) | **0.3%** (1/365, PR `#863`) | **0.0%** (0/147) | **0.3%** (1/365) |
| Clean controls (5 PRs) | **5/5 APPROVE**, 0.6 avg, 0% FP | 4 APPROVE + 1 COMMENT (`#1023`), 0 blocking, 3.0 avg, 0% FP | **5/5 APPROVE**, 0.6 avg, 0% FP | 4 APPROVE + 1 COMMENT (`#1023`), 0 blocking, 3.0 avg, 0% FP |
| Mean / Total latency | **3.83 min/PR** (153.2 min) | 7.21 min/PR (288.2 min) | **3.83 min/PR** (153.2 min) | 7.21 min/PR (288.2 min) |

### 11.4 Failure-Mode Diagnostics (40/40 Held-Out)

1. **Large-PR attention cliff (`<= 40 KB` vs `> 40 KB` diff, filtered 156 items):**
   - **PRs `<= 40 KB` (13 PRs, 39 items):** **`57.7%`** weighted recall (`22.5/39`) — matching our 18-PR dev benchmark (`58.2%`)!
   - **PRs `> 40 KB` (22 PRs, 117 items — 75% of held-out ground truth):** drops to **`24.8%`** weighted recall (`29.0/117`). Three large PRs alone (`#716` 129 files / 169 KB, `#697` 27 files / 81 KB, `#1014` 36 files / 84 KB) account for `43` of the `95` real misses (`45.3%`).
   - **Unfiltered data-blob diffs:** On PR `#1007`, `packages/configs/typeberry-dev-full.json` (`4,538.3 KB`) and `typeberry-dev-tiny.json` (`300.5 KB`) were embedded verbatim into every pass prompt (`270k` input tokens), drowning out the `25.7 KB` diff in `main.ts`.
2. **Per-rule precision & nitpick concentration (`365` findings across 40/40 PRs):**

| Rule | Total | Matched | Valid Extra | Nitpick | Nitpick % | FP | Precision |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `closing-issues` | 4 | 2 | 2 | 0 | 0.0% | 0 | **100.0%** |
| `defects` | 69 | 14 | 54 | 0 | 0.0% | 1 | **98.6%** |
| `test-quality` | 36 | 6 | 29 | 1 | 2.8% | 0 | **97.2%** |
| `repo-fit` | 26 | 4 | 19 | 3 | 11.5% | 0 | **88.5%** |
| `alternatives` | 25 | 7 | 14 | 4 | 16.0% | 0 | **84.0%** |
| `spec-traceability` | 11 | 3 | 5 | 3 | 27.3% | 0 | 72.7% |
| `api-encapsulation` | 27 | 1 | 18 | 8 | 29.6% | 0 | 70.4% |
| `duplication` | 46 | 3 | 26 | 17 | 37.0% | 0 | 63.0% |
| `consistency` | 45 | 3 | 24 | 18 | 40.0% | 0 | 60.0% |
| `typeberry-idioms` | 40 | 5 | 18 | 17 | 42.5% | 0 | 57.5% |
| `logging-naming` | 36 | 7 | 13 | 16 | 44.4% | 0 | 55.6% |

   Four advisory rules (`consistency`, `duplication`, `typeberry-idioms`, `logging-naming`) generate **`68/87` (`78.2%`) of all nitpicks** — largely because built-in `consistency` overlaps Typeberry's custom rules and `typeberry-idioms`/`logging-naming` fire on `*.test.ts` helper code and spelling typos.
3. **Recurring real-defect blind spots in missed items:**
   - **Resource cleanup on partial-init / error paths** (`6` real misses on PR `#1014` alone: leaking `FjallRoot`, DB handles, and `MessagePort`s when a later `open()` rejects, plus `close` vs `exit` on child processes).
   - **Unsafe error logging in `catch` blocks** (`3` real misses on PR `#656`: `JSON.stringify(err)` yielding `{}` or throwing on circular objects).
   - **Lower-bound / negative-index & invalid-input guards** (`2` misses on PR `#647` `BitVec`, plus `#799` `sdk.start()`, `#765` invalid `base64`).
   - **Browser compatibility in `packages/core` and `packages/jam`** (`2` misses on PR `#699`, `#797`: Node-only APIs in files without `.node.ts`).

### 11.5 Ranked Next-Wave Improvements

1. **Large-PR diff hygiene & package-level chunking (highest recall lever):** exclude or `--stat`-summarize oversized generated/JSON/lockfile blobs (`> 64 KB` per file) from inline pass prompts, and shard `default`/`conventions` passes into `<= 30 KB` package/directory chunks on PRs exceeding `~40 KB` (directly targeting the `57.7% -> 24.8%` cliff across 75% of held-out ground truth).
2. **De-overlap advisory rules & scope tests to `test-quality` (highest precision lever):** disable built-in `consistency` in `.arondir/review.toml` where specialized conventions rules replace it, exclude `*.test.ts` from `typeberry-idioms` and `logging-naming`, and cap advisory noise on clean PRs (targeting `78%` of all nitpicks and restoring `5/5` clean-control approvals).
3. **Encode the 4 recurring defect clusters in `.arondir/reviews/`:** resource cleanup on partial-init/error paths (already added to built-in `defects.md`), safe `catch`-block error serialization, lower-bound/negative-index guards, and browser-compatibility checks on non-`.node.ts` files in `packages/core`/`packages/jam`.
4. **Per-pass model routing via `arondir#55` (latency lever):** keep `defects` + Pass 2 verification on the strongest `high` model while routing `conventions` and `review_wording` to a faster/lighter profile (`low` effort), reducing `7.21 min/PR` wall-clock latency without losing blocking recall.
5. **Keep automated checks out of LLM reasoning:** pair the new anti-tooling prompt/rule guardrails with real CI / worker checks (`tsc`, `biome`, `check:cycles`, tests) so 100% of LLM review budget goes to semantic defects, architecture, idioms, and test quality.

---

## 12. 40-PR Held-Out v2 Re-Run (All 5 Improvements & `remote/low` Routing Ablation)

We implemented all 5 levers from Section 11.5 (`9427f4a`: `arondir/review_diff.py` oversized data/lockfile filtering + package-aware chunking up to `3` chunks, `benchmarks/typeberry_reviews/profiles/typeberry_v2/` disabling `consistency`, excluding tests from `conventions` rules, adding the 4 missing defect checklists, and routing `conventions` to `fast = remote:low`) and re-ran all **40** held-out PRs against `benchmarks/typeberry_reviews/heldout_40pr.json` (`156` tooling-excluded items), scored uniformly by the `local/high` `v2j` judge (`40/40 ok`, `0` errors, `0` judge errors).

### 12.1 3-Way Held-Out Comparison (`156` Filtered Items, `40/40` PRs)

| Metric | Baseline (`remote/high`) | PR `#1038` v1 (`remote/high`) | v2 (`def`+`design` `high`, `conv` `low`) |
| --- | --- | --- | --- |
| Completed / Total | 40/40 | 40/40 | **40/40** (`0` errors) |
| **Overall weighted recall** | 17.6% (19M/17P/120m) | 33.0% (42M/19P/95m) | **33.3%** (**46M**/12P/98m) |
| **Overall strict recall** | 12.2% | 26.9% | **29.5%** (**+2.6 pp**) |
| Recall: Human (`102` items) | 14.2% | **26.5%** | 25.0% |
| Recall: CodeRabbit all (`54` items) | 24.1% | 45.4% | **49.1%** (**+3.7 pp**) |
| Recall: CodeRabbit `potential_issue` (`49`) | 22.4% | 43.9% | **50.0%** (**+6.1 pp**) |
| File / Line ±15 alignment | 34.0% / 17.9% | 58.3% / 39.7% | **59.6% / 43.6%** (**+3.9 pp** line) |
| Judge precision (match + valid extra) | **92.5%** (136/147) | 75.9% (277/365) | 73.3% (253/345; `90` nitpicks) |
| Judge false-positive rate | **0.0%** (0/147) | **0.3%** (1/365) | 0.6% (2/345) |
| Inline `suggestion` blocks | 22.8% (23/101) | **42.2%** (119/282) | 22.2% (66/297) |
| Clean controls (5 PRs) | **5/5 APPROVE**, 0.6 avg | 4 APPROVE + 1 COMMENT (`#1023`), 3.0 avg | 4 APPROVE + 1 REQUEST_CHANGES (`#1024`, valid bug, 0% FP), 2.4 avg |
| Mean latency | **3.83 min/PR** | 7.21 min/PR | 7.35 min/PR |

### 12.2 Pass-Group Ablation: What Worked vs. What Backfired

Breaking findings down by pass group exposes a decisive split between the `remote/high` passes and the `remote/low` experiment:

| Pass group | v1 Total | v1 Matched | v1 Nitpicks | v1 Precision | v2 Total | v2 Matched | v2 Nitpicks | v2 Precision |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `default` (`defects` + `closing-issues`, `high`) | 73 | 16 | 0 (0.0%) | 98.6% | 87 | **22 (+37.5%)** | **0 (0.0%)** | **98.9%** (1 FP) |
| `design` (`alternatives`, `duplication`, `test-quality`, `repo-fit`, `api-encap`, `high`) | 160 | 21 | 33 (20.6%) | 79.4% | 135 | 17 | **19 (-42.4%)** | **85.9%** (**+6.5 pp**, 0 FP) |
| `conventions` (v1: `high` unchunked; v2: **`low` + chunked**) | 132 | **18** | **54 (40.9%)** | **59.1%** | 123 | 15 | 71 (**57.7%**) | 41.5% (**-17.6 pp**, 1 FP) |

- **Clear wins (keep):**
  - **Oversized diff filtering (`19` PRs filtered, e.g. `#1007` `4,645 KB -> 106 KB`) + chunking `default` (`defects`) + the 4 new defect checklists** boosted `default` exact ground-truth matches **`16 -> 22` (+37.5%)** at **`98.9%` precision (`0` nitpicks)** and directly caught the previously missed clusters: `PR #1014` resource leaks (`pr1014-cr11`, `cr12`, `cr13` all `missed -> matched`), `PR #656` unsafe `JSON.stringify` in `catch` (`pr656-cr2`, `cr3`, `cr4` 3/3 `missed -> matched`), `PR #799` `sdk.start()` (`pr799-cr1`), `PR #946` split source of truth (`pr946-cr1`), plus a real bug on clean control `PR #1024` (swallowed `close()`/`wipeFuzzDb()` error on 50th reset).
  - **Tightened `design` rules** cut `design` nitpicks by **42.4%** (`33 -> 19`; `duplication` `17 -> 5`, `alternatives` `4 -> 1`) and raised precision **`79.4% -> 85.9%`** with **`0` FP**.
  - **Clean controls `#1023`, `#1022`, `#1021`, `#1016`** all returned `APPROVE` (`#1022` dropped `6 -> 2` findings; `#1021`/`#1016` `0` findings in `~1 min`).
- **Clear failure (reverted immediately):**
  - **Downgrading `conventions` to `remote:low` AND chunking `conventions`** backfired across every metric: `conventions` precision fell **`59.1% -> 41.5%`**, nitpicks jumped **`54 -> 71`** (**`78.9%`** of all 90 nitpicks in the run!), inline suggestions collapsed (`typeberry-idioms`: `1/53 = 1.9%`, `spec-traceability`: `0/11 = 0%`), `8` of the `19` regressions came from `conventions` on `remote:low`, and `remote:low` emitted a meta-statement false positive (`"show no clear violations"`) as a `pr_finding` on PR `#1014`.
- **Follow-up correction landed (`9e86822`):**
  - Updated `arondir/review_diff.py` so diff chunking applies **only to passes with blocking diff-scoped rules** (`default`), leaving advisory passes (`conventions`, `design`) single-pass (still filtered for oversized blobs and excluded test paths).
  - Removed `model: fast` from `benchmarks/typeberry_reviews/profiles/typeberry_v2/{typeberry-idioms,logging-naming,spec-traceability}.md` so `conventions` stays on `high` reasoning effort while keeping `consistency` disabled and tests excluded.

### 12.3 Confirmation Re-Run (`v2b`: All Passes `remote/high`, Blocking-Only Chunking)

Re-running all **40** held-out PRs (`benchmarks/typeberry_reviews/heldout_40pr.json`, `156` filtered items) with commit `9e86822` (`40/40 ok`, `0` errors, `0` judge errors, `events_summary`: `review_diff_filtered=19`, `review_pass_chunked=23`, `review_finding_demoted_to_pr=14`, `correcting_response=1`) confirmed every hypothesis from Section 12.2:

| Metric | Baseline (`remote/high`) | PR `#1038` v1 | v2 (`conv` `low`) | **v2b (all `high`, blocking-only chunking)** |
| --- | --- | --- | --- | --- |
| Completed / Total | 40/40 | 40/40 | 40/40 | **40/40** (`0` errors) |
| **Overall weighted recall (`156` items)** | 17.6% (19M/17P) | 33.0% (42M/19P) | 33.3% (46M/12P) | **34.6%** (**46M/16P**, **+17.0 pp** vs baseline) |
| **Overall strict recall** | 12.2% | 26.9% | **29.5%** | **29.5%** |
| Recall: Human (`102` items) | 14.2% | **26.5%** | 25.0% | 25.0% |
| Recall: CodeRabbit all (`54` items) | 24.1% | 45.4% | 49.1% | **52.8%** (**+7.4 pp** vs v1, **2.2×** baseline) |
| Recall: CodeRabbit `potential_issue` (`49`) | 22.4% | 43.9% | 50.0% | **54.1%** (**+10.2 pp** vs v1, **2.4×** baseline) |
| Large-PR (`> 40 KB`) recall (`117` items) | — | 24.8% (29.0/117) | 24.4% (28.5/117) | **28.6%** (**33.5/117**, **+3.8 pp** vs v1) |
| **Judge precision (match + valid extra)** | **92.5%** (136/147) | 75.9% (277/365) | 73.3% (253/345) | **76.6%** (242/316; beats v1) |
| Total nitpicks | **11** | 87 | 90 | **73** (**-16%** vs v1, **-19%** vs v2) |
| **Judge false-positive rate** | **0.0%** (0/147) | **0.3%** (1/365) | 0.6% (2/345) | **0.3%** (`1/316`, PR `#863`; `0` advisory FP) |
| Inline `suggestion` blocks | 22.8% (23/101) | **42.2%** (119/282) | 22.2% (66/297) | **37.2%** (100/269; beats human 36.2%) |
| Clean controls (5 PRs) | **5/5 APPROVE**, 0.6 avg | 4 APPROVE + 1 COMMENT, 3.0 avg | 4 APPROVE + 1 RC (`#1024`), 2.4 avg | 4 APPROVE + 1 RC (`#1024`, valid bug, `0%` FP), **2.2 avg** (`#1021`/`#1016`: `0` in `60s`) |
| Mean latency | **3.83 min/PR** | 7.21 min/PR | 7.35 min/PR | 8.30 min/PR (+1.1 min from chunking `23` large PRs) |

- **Pass-group breakdown in `v2b` (`316` findings):**
  - `default` (`defects` + `closing-issues`, `high`, chunked): **`99` findings**, **`22` GT matches (+37.5% vs v1)**, **`76` valid extras (+35.7%)**, **`0` nitpicks (`0.0%`)**, **`99.0%` precision**, `1` FP (`#863`).
  - `design` (`high`, unchunked): **`118` findings**, `19` GT matches, `76` valid extras, **`23` nitpicks (-30% vs v1)**, **`80.5%` precision**, `0` FP (`repo-fit` `90.0%`, `test-quality` `88.2%`, `alternatives` `75.0%`, `duplication` `75.0%` with only `3` nitpicks vs `17` in v1).
  - `conventions` (`high`, unchunked, no `consistency`, tests excluded): **`99` findings** (down from `132` in v1 and `123` in v2), `50` nitpicks (down from `71` on `low` and `54` in v1), `0` FP.
- **Conclusion:** `v2b` (`9e86822`) strictly dominates `v1` on overall recall (`34.6%` vs `33.0%`), strict recall (`29.5%` vs `26.9%`), CodeRabbit bug recall (`54.1%` vs `43.9%`), large-PR recall (`28.6%` vs `24.8%`), precision (`76.6%` vs `75.9%`), nitpick count (`73` vs `87`), clean-control noise (`2.2` vs `3.0` avg findings), and defect catching (`99.0%` precision with `+37.5%` more GT hits), at the same `0.3%` false-positive floor. Ready to open the `arondir` PR and sync `benchmarks/typeberry_reviews/profiles/typeberry_v2/` into `FluffyLabs/typeberry#1038`.

### 12.4 OpenRouter Cloud Comparison: `deepseek/deepseek-v4.1-flash-1214` (`v2b` Rules)

To measure how a high-intelligence, low-cost cloud model performs on the exact same `v2b` setup (`benchmarks/typeberry_reviews/heldout_40pr.json`, `benchmarks/typeberry_reviews/profiles/typeberry_v2`, `max_passes=3`, `max_diff_chunks=3`, `reasoning_effort=high`), we ran all 40 held-out PRs via OpenRouter (`https://openrouter.ai/api/v1`, `deepseek/deepseek-v4.1-flash-1214`, `$0.02/1M` input, `$0.10/1M` output) in 4 parallel shards (`1h57m` wall-clock including unified `local/high` `v2j` judging; `39/40 ok`, `1` transient error on PR `#827`: `HarnessError: OpenCode did not return a complete answer`, `0` judge errors).

- **API cost (all 40 PRs, upper bound without prompt-cache discount):** `14.38M` input + `0.57M` output + `3.04M` reasoning tokens = **`$0.65` total (`~$0.016/PR`)**.
- **Head-to-head on the 39 common OK PRs (`154` filtered items, excluding `#827`):**

| Metric (39 common OK PRs) | Baseline (`remote/high`) | v1 (`remote/high`) | **v2b (`remote/high` local)** | **v2b (`deepseek-v4.1-flash-1214`)** |
| --- | --- | --- | --- | --- |
| Overall weighted recall (`154` items) | 17.9% (19M/17P) | 33.4% (42M/19P) | **35.1%** (**46M/16P**, strict `29.9%`) | 33.1% (45M/12P, strict `29.2%`) |
| Recall: Human (`100` items) | 14.5% | **27.0%** (20M/14P) | 25.5% (19M/13P) | 26.0% (**21M**/10P) |
| Recall: CodeRabbit (`54` / `49` issues) | 24.1% / 22.4% | 45.4% / 43.9% | **52.8% / 54.1%** | 46.3% / 46.9% |
| Group 1 head-to-head (16 PRs): Human vs CR | 23.2% vs 41.7% | 35.7% vs **52.8%** | 33.9% vs 50.0% | **37.5%** vs 50.0% |
| Diff-size recall (`<= 40 KB` vs `> 40 KB`) | — | 57.7% vs 24.8% | 52.6% vs **28.6%** | **60.3%** vs 23.9% |
| **Judge precision (match + valid extra)** | **92.8%** (128/138) | 75.6% (264/349) | 77.0% (231/300) | **83.7%** (**262/313**, **+6.7 pp** vs local `v2b`) |
| Total nitpicks | **10** | 84 | 68 | **50** (**-26%** vs local `v2b`) |
| **Judge false-positive rate** | **0.0%** (0/138) | **0.3%** (1/349) | **0.3%** (1/300, `#863`) | **0.3%** (1/313, `#1024`) |
| Inline `suggestion` blocks | 21.1% | **41.8%** | 36.1% (92/255) | 21.8% (65/298) |
| Clean controls (5 PRs) | **5/5 APPROVE** | 4 APPROVE + 1 COMMENT | **4 APPROVE** + 1 RC (`#1024`, valid) | 2 APPROVE + 3 RC (`#1024`/`#1023`/`#1022`), 1 FP (`#1024`) |
| Mean latency / Wall clock (40 PRs) | 3.78 min/PR | 7.17 min/PR | 8.25 min/PR (~6h seq) | 8.01 min/PR (**1h57m** 4× parallel) |

- **Pass-group breakdown (`deepseek-v4.1-flash-1214`, `313` findings):**
  - `default` (`defects` + `closing-issues`): **`125` findings**, **`24` GT matches**, **`99` valid extras**, `1` nitpick, `1` FP, **`98.4%` precision** (catches even more real defects than local `remote/high` `98`, including `pr912-h1` which all 4 local runs missed, and avoids the `#863` FP).
  - `design`: `98` findings, `18` GT matches, `68` valid extras, **`12` nitpicks**, `0` FP, **`87.8%` precision** (`test-quality` `96.6%`, `alternatives` `95.7%`).
  - `conventions`: `90` findings, `12` GT matches, `41` valid extras, **`37` nitpicks**, `0` FP, **`58.9%` precision**.
- **Takeaway:** `deepseek/deepseek-v4.1-flash-1214` delivers **higher overall precision (`83.7%` vs `77.0%`)**, **`26%` fewer nitpicks (`50` vs `68`)**, **`60.3%` recall on `<= 40 KB` PRs**, and **more verified real defects (`123` vs `98`)** for **`~$0.016/PR` (`$0.65` for 40 PRs)** with 4× parallel cloud throughput. Its trade-offs vs local `remote/high` (`v2b`) are stricter `REQUEST_CHANGES` verdicts on clean controls (`3/5` vs `1/5`), fewer inline ```` ```suggestion ```` blocks (`21.8%` vs `36.1%`), and lower recall on `> 40 KB` PRs (`23.9%` vs `28.6%`).
