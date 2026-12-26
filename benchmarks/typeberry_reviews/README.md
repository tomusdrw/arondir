# Typeberry PR Review Benchmark

Reproducible, leak-free offline benchmark built from real human pull request reviews in `FluffyLabs/typeberry`.

## Why Pre-Review Commits

In the `FluffyLabs/typeberry` review corpus (823 PRs, 2024-07-10 to 2026-12-15), 97.5% of human inline review comments were posted on earlier `originalCommit` revisions before fixes were pushed. Evaluating against the merged `headRefOid` leaks the fixes, and using GraphQL `baseRefOid` mixes in unrelated commits from newer `main`.

Every positive case in `dataset.json` therefore pins:
- `review_head_sha`: the primary most-reviewed `originalCommit` SHA that humans reviewed (matching the curated ground-truth thread indices).
- `base_sha`: `git merge-base main <review_head_sha>` computed from repository history.

During replay, `OfflineTargetGit` fetches only those two commits from a local bare mirror (`protocol.file.allow=always`), and `ReplayGitHub` returns empty `reviews`, `comments`, `review_comments`, and `review_threads` lists.

## Dataset (`dataset.json`)

- **18 PRs total**: 15 positive PRs (61 curated ground-truth items across 10 categories) + 3 clean negative controls (`#895`, `#936`, `#958`, approved with zero human comments).
- PR `#836` includes linked closing issue `#804` to exercise `closing-issues`.
- Retracted false-alarm comments (e.g., PR `#682` self-retracted compatibility comment) are excluded.
- Pre-review renamed paths are preserved accurately (e.g., PR `#809` uses `.github/workflows/vectors-w3f-davxy-067.yml`).

## Profiles

- **Baseline** (no `--rules-dir`): Arondir's 6 built-in rules in a single default pass (+ Pass 2 verification).
- **`profiles/human_like/`**: 3 focused passes (`max_passes = 3`):
  - `default` (blocking): `defects` (Typeberry override), `closing-issues`
  - `conventions` (advisory): `consistency`, `spec-traceability`, `logging-naming`, `typeberry-idioms`
  - `design` (advisory): `alternatives`, `repo-fit`, `api-encapsulation`, `duplication`, `test-quality`

## Commands

```bash
# 1. Populate local bare mirror (seeded from local clone when available)
uv run python -m arondir.review_benchmark prepare \
  --dataset benchmarks/typeberry_reviews/dataset.json \
  --seed-repo /home/tomusdrw/Work/typeberry \
  --mirror ~/.cache/arondir-bench/typeberry.git

# 2. Dry-run rule resolution, pass planning, and zero-leakage checks
uv run python -m arondir.review_benchmark run \
  --dataset benchmarks/typeberry_reviews/dataset.json \
  --mirror ~/.cache/arondir-bench/typeberry.git \
  --rules-dir benchmarks/typeberry_reviews/profiles/human_like \
  --max-passes 3 \
  --dry-run \
  --out /tmp/dry-run.json

# 3. Live run (baseline)
uv run python -m arondir.review_benchmark run \
  --dataset benchmarks/typeberry_reviews/dataset.json \
  --mirror ~/.cache/arondir-bench/typeberry.git \
  --cases 833,746,1027,895 \
  --reasoning-effort low \
  --timeout 600 \
  --judge \
  --out /tmp/pilot-baseline.json

# 4. Live run (human_like)
uv run python -m arondir.review_benchmark run \
  --dataset benchmarks/typeberry_reviews/dataset.json \
  --mirror ~/.cache/arondir-bench/typeberry.git \
  --cases 833,746,1027,895 \
  --rules-dir benchmarks/typeberry_reviews/profiles/human_like \
  --max-passes 3 \
  --reasoning-effort high \
  --timeout 600 \
  --judge \
  --out /tmp/pilot-human-like.json

# 5. Compare two runs (use --common-only --dataset when comparing subsets)
uv run python -m arondir.review_benchmark compare /tmp/pilot-baseline.json /tmp/pilot-human-like.json
uv run python -m arondir.review_benchmark compare --common-only --dataset benchmarks/typeberry_reviews/dataset.json /tmp/pilot-baseline.json /tmp/pilot-human-like.json
```

Long runs checkpoint `--out` incrementally after every completed PR; pass `--resume` to `run` to skip PRs that already succeeded in `--out`.

Note: `--rules-file` defaults to `""` so operator-global agent instructions (e.g. `~/.config/agents/AGENTS.md`) are never injected into benchmark runs unless explicitly requested.
