# Repo Groups Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Named repo groups (`[repo_groups]`, referenced as `group:<name>`) that expand to patterns in `allowed_repos`, `reviews.trusted_repos`, `reviews.auto_review_repos`, and `auto_merge_assigned_prs`, with wildcard expansion for auto-review discovery and an installation-coverage warning.

**Architecture:** Groups are parsed once in `config.parse` and retained normalized in `config["repo_groups"]`; every list is expanded at validation time by one helper, `expand_groups`, into pattern lists. Downstream code keeps working on patterns: membership switches from `in` to `_repo_allowed` where needed, and `ReviewWatch` expands `owner/*` auto-review patterns to exact repos via `GitHub.owner_repos` once per discovery window.

**Tech Stack:** Python 3, TOML config, `gh` CLI via `GitHub._items`, pytest, server-rendered dashboard (no new dependencies).

**Spec:** `docs/superpowers/specs/2026-12-27-repo-groups-design.md`

## Global Constraints

- No new dependencies. Artifacts (commits, code, comments, docs) in English; conversation with the user in Polish.
- One commit per task. TDD: write the failing test first, watch it fail, then minimal code.
- `uv run pytest -q` must pass at the end; UI changes get a desktop + mobile screenshot check (Chromium headless, as in the previous task).
- Strict CSP and the single-UI-system rules in `AGENTS.md` / `docs/ui-guidelines.md` apply to the Reviews banner/rows.
- Opt-in lists never exceed `allowed_repos`; wildcard opt-ins require the same `owner/*` in the ceiling.

## Review Focus

- Wildcard trusted/auto entry without the same `owner/*` in `allowed_repos` must be rejected at parse, not silently accepted (Task 1).
- Shared review policy using `group:` for `auto_review_repos` must be rejected (`_SHARED_KEYS` unchanged) (Task 2).
- `owner_repos` expansion failure during a scan must not crash or block exact-repo discovery; one scan error is counted (Task 3).
- A repo added to an org after the expansion cache fills must not be unsolicited-discovered until the 120 s window expires, while pattern membership (consent) works immediately (Task 3).
- `pr_review = "user"` with `[github.app]` configured must produce an empty `installation_missing` and build no App client (Task 5).
- `assigned_jobs` wildcard listing failure must still discover exact entries (Task 4).

---

### Task 1: Group definitions and expansion in `config.parse`

**Files:**
- Modify: `arondir/config.py` (new `parse_repo_groups`, `expand_groups`, `GROUP_PREFIX`, `_GROUP_NAME`; `parse()` expansion order)
- Modify: `arondir/config_schema.py` (`repo_groups` entry; descriptions of the four lists)
- Create: `tests/test_repo_groups.py` (config-level group tests)
- Modify: `tests/test_assigned_prs.py::test_opt_in_is_exact_and_scoped` (wildcard `auto_merge_assigned_prs` is now valid within the ceiling)

**Interfaces:**
- Produces: `parse_repo_groups(raw) -> dict[str, list[str]]` — validates a raw `[repo_groups]` table, returns names lowercased mapped to deduplicated lowercased entries (exact repos or `owner/*`); raises `ValueError` naming the group.
- Produces: `expand_groups(value, groups, field, *, ceiling=None) -> list[str]` — expands `group:<name>` references, returns deduplicated order-preserving lowercased patterns; with `ceiling`, exact entries must satisfy `_repo_allowed(entry, ceiling)` and `owner/*` entries must appear verbatim in `ceiling`.
- Produces: `config["repo_groups"]` retained (normalized) after `parse`.

- [ ] **Step 1: Write failing tests** in `tests/test_repo_groups.py` covering: group expansion in `allowed_repos` and `auto_merge_assigned_prs`; mixed direct + group entries; case-insensitive group names; unknown group; empty group; nested `group:` inside a group; bad group name (`1core`, `Core!`); wildcard opt-in without ceiling wildcard rejected; exact opt-in outside ceiling rejected; `config["repo_groups"]` retained after `parse`. Use a `BASE` TOML like `tests/test_assigned_prs.py:19-24` plus `[repo_groups]`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_repo_groups.py`
Expected: FAIL (no `repo_groups` support).

- [ ] **Step 3: Implement `parse_repo_groups` / `expand_groups` in `arondir/config.py`**

Insert group parsing before the `allowed_repos` validation in `parse()` (line ~168); replace the direct `allowed_repos` shape check with expansion of the raw list (still requiring a non-empty result), and replace `exact_repos` for `auto_merge_assigned_prs` with `expand_groups(..., ceiling=allowed)`. Keep `exact_repos` for other callers (check with grep; delete only if unused). Entries are validated with `REPO_NAME` (`owner/repo` or `owner/*`); the `.`/`..` guard from the existing check stays.

- [ ] **Step 4: Add `repo_groups` to `arondir/config_schema.py`** (object, `additionalProperties`: array of strings) and update the descriptions of `allowed_repos`, `auto_merge_assigned_prs`, `reviews.trusted_repos`, `reviews.auto_review_repos` to mention `group:` references. This keeps `parse(..., strict=True)` working with `[repo_groups]`.

- [ ] **Step 5: Update `test_opt_in_is_exact_and_scoped`** so `["example/*"]` is accepted (ceiling is `["example/*"]`) and `["other/*"]` is rejected; keep the other rejection cases.

- [ ] **Step 6: Run tests**

Run: `uv run pytest -q tests/test_repo_groups.py tests/test_assigned_prs.py tests/test_models.py`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add arondir/config.py arondir/config_schema.py tests/test_repo_groups.py tests/test_assigned_prs.py
git commit -m "Add repo groups with group: references"
```

### Task 2: Review lists expand groups; patterns; shared policy stays trusted-only

**Files:**
- Modify: `arondir/review_config.py` (`validate_reviews` uses `expand_groups` for `trusted_repos` and `auto_review_repos` with the expanded ceiling; idempotent on already-expanded patterns)
- Modify: `tests/test_repo_groups.py` (review-list expansion tests)
- Modify: `tests/test_review_config.py` (shared-policy test: `group:` in `trusted_repos` resolves against local groups; `auto_review_repos` in shared policy still rejected — follow the existing `_apply_shared` test pattern)

**Interfaces:**
- Consumes: `expand_groups` from Task 1; `validate_reviews(config, *, config_dir=None)` reads `config.get("repo_groups", {})`.
- Produces: `settings["trusted_repos"]` / `settings["auto_review_repos"]` as pattern lists (exact or `owner/*`), lowercased.

- [ ] **Step 1: Write failing tests**: `parse()` with `[repo_groups]` + `reviews.trusted_repos = ["group:all_acme"]` yields `["acme/*"]`; `auto_review_repos` via a group containing exact + wildcard yields both patterns; re-running `validate_reviews` on an already-expanded config returns the same lists (idempotency); shared-policy `trusted_repos = ["group:core"]` expands from local groups; shared-policy `auto_review_repos` still raises.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_repo_groups.py tests/test_review_config.py`
Expected: FAIL on group expansion cases.

- [ ] **Step 3: Implement** in `validate_reviews`: replace the `exact_repos` loop (lines 57-58) with `expand_groups(settings[key], config.get("repo_groups", {}), f"reviews.{key}", ceiling=config["allowed_repos"])`. Do not touch `_SHARED_KEYS`.

- [ ] **Step 4: Run tests**

Run: `uv run pytest -q tests/test_repo_groups.py tests/test_review_config.py tests/test_models.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/review_config.py tests/test_repo_groups.py tests/test_review_config.py
git commit -m "Expand repo groups in review opt-in lists"
```

### Task 3: `GitHub.owner_repos` and wildcard auto-review expansion

**Files:**
- Modify: `arondir/github.py` (new `GitHub.owner_repos`)
- Modify: `arondir/review_watch.py` (`auto_patterns`, `is_auto_repo`, `_expand_auto`, pattern membership in `authorized()`, `discover()` hook, `publish()` configured split)
- Modify: `tests/test_repo_groups.py` (`owner_repos` pagination + org→user fallback, subprocess-mocked like `tests/test_assigned_prs.py::test_discovery_checks_runtime_scope_before_reading_assignments` patterns)
- Modify: `tests/test_review_watch.py` (fake `GitHub` class gains `owner_repos`; tests: pattern consent immediately, expansion on `discover()`, cache reuse within 120 s, listing failure falls back to exact entries with one scan error)

**Interfaces:**
- Produces: `GitHub.owner_repos(self, owner) -> list[str]` — `_items("orgs/{owner}/repos", endpoint="owner_repos")`, falling back to `users/{owner}/repos` on `GitHubError`; returns deduplicated lowercased `full_name` values passing `REPO` and the `.`/`..` guard.
- Produces: `ReviewWatch.auto_patterns: list[str]`, `ReviewWatch.is_auto_repo(self, repo) -> bool`, `ReviewWatch._expand_auto(self) -> None`.

- [ ] **Step 1: Write failing tests** for `owner_repos` (org listing, fallback, filtering) and for `ReviewWatch` expansion using the `Scenario`/`auto_case` fixtures: `auto_review_repos = ["acme/*"]` with fake `owner_repos` returning `["acme/lib", "acme/api"]` → `auto_repos` contains both after a scan; a second scan within 120 s does not call `owner_repos` again; fake raising `GitHubError` → exact entries only and `scan["errors"]` increments once; `is_auto_repo("acme/new")` is true immediately from patterns.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_repo_groups.py tests/test_review_watch.py -k "owner_repos or auto or pattern or expand"`
Expected: FAIL.

- [ ] **Step 3: Implement `owner_repos`** in `arondir/github.py` next to `repository()`.

- [ ] **Step 4: Implement ReviewWatch changes**

  - `__init__`: build `self.auto_patterns` from local `auto_review_repos` keeping only entries within the ceiling (exact via `self.allowed`-equivalent pattern check; `owner/*` only when the same pattern is in `config["allowed_repos"]`), and initialize `self.auto_repos` from its exact entries only. Keep the existing state-invalidation comparison against the exact-only initial list; do not write the expanded list into `state["auto_review_repos"]`.
  - Replace every `repo in self.auto_repos` / `row["repo"] in self.auto_repos` membership check (grep to find them all) with `self.is_auto_repo(...)`. The `if self.slug and self.auto_repos:` guard in `discover()` becomes `self.auto_patterns`.
  - `authorized()`: `repo in self.policy["trusted_repos"]` → `_repo_allowed(repo, self.policy["trusted_repos"])`.
  - `_expand_auto()`: cache in `state["auto_expansion"] = {"patterns": [...], "at": now, "repos": [...]}` valid for `_DISCOVERY_SECONDS`; on refresh, union exact entries with `owner_repos(owner)` results matching the wildcard patterns (via `_repo_allowed`); on `GitHubError`, keep exact entries and, if a wildcard pattern was hidden, increment `scan["errors"]` and emit `review_discovery_failed`. Call it in `discover()` inside the cache-refresh branch, before `_discover_auto`.
  - `publish()`: publish `configured_repos` = exact entries from `policy["trusted_repos"]` + exact entries from `auto_patterns`, and `configured_patterns` = wildcard entries from both (deduped, order-preserving). Do not use the live `auto_repos` for these fields.

- [ ] **Step 5: Run tests**

Run: `uv run pytest -q tests/test_repo_groups.py tests/test_review_watch.py tests/test_review_polling.py tests/test_review_config.py`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add arondir/github.py arondir/review_watch.py tests/test_repo_groups.py tests/test_review_watch.py
git commit -m "Expand wildcard auto-review groups from owner repo listing"
```

### Task 4: Wildcard discovery for `auto_merge_assigned_prs`

**Files:**
- Modify: `arondir/assigned_prs.py` (`AssignedPull.enabled()` pattern membership; `assigned_jobs` expands `owner/*` via `worker.github.owner_repos`)
- Modify: `tests/test_assigned_prs.py` (wildcard discovery with a `Mock(spec=GitHub)`; listing failure still discovers exact entries)

- [ ] **Step 1: Write failing tests**: with `auto_merge_assigned_prs = ["example/*"]`, `assigned_jobs` calls `owner_repos("Worker")` then `assigned_pull_numbers` per returned repo; with `owner_repos` raising `GitHubError`, exact entries are still discovered and no exception propagates.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_assigned_prs.py`
Expected: FAIL on wildcard cases.

- [ ] **Step 3: Implement**: `enabled()` uses `_repo_allowed(self.repo, config.get("auto_merge_assigned_prs", []))`. In `assigned_jobs`, build the effective repo list: exact entries as-is; for each `owner/*` entry, try `worker.github.owner_repos(owner)` and use the returned repos (fail-soft: skip the wildcard on `GitHubError`), then run the existing per-repo loop over the effective list.

- [ ] **Step 4: Run tests**

Run: `uv run pytest -q tests/test_assigned_prs.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/assigned_prs.py tests/test_assigned_prs.py
git commit -m "Expand wildcard assigned-PR scopes in discovery"
```

### Task 5: Dashboard `configured_patterns` and installation warning (Phase 2)

**Files:**
- Modify: `arondir/review_watch.py` (`publish()` computes `installation_missing`; cached check via `state["installation_check"]`)
- Modify: `arondir/dashboard_reviews.py` (`snapshot()` validates `configured_patterns` and `installation_missing`; `_trusted_pattern` rows; banner in `render_view`)
- Modify: `tests/test_review_watch.py` (fake `GitHub.owner_repos` returns a subset → `installation_missing` lists the missing exact repo; `worker.github_app` absent → empty)
- Modify: `tests/test_dashboard_reviews.py` (bad pattern rejected; pattern row rendered without link; banner rendered from `installation_missing`)

- [ ] **Step 1: Write failing tests** as described above, following the existing `test_dashboard_reviews.py` state-file fixtures.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_review_watch.py tests/test_dashboard_reviews.py -k "installation or pattern"`
Expected: FAIL.

- [ ] **Step 3: Implement the warning**

  - In `publish()`, when `worker.github_app` is set, compute `installation_missing` once per `_DISCOVERY_SECONDS` (cache `state["installation_check"] = {"at": now, "missing": [...]}`): exact entries from effective trusted patterns + exact entries from `auto_patterns`, minus `set(self.github.owner_repos(self.owner))`; on `GitHubError` keep the previous cached value or `[]`. When no App is configured for the ambient client, publish `[]` and do no listing. Include `"installation_missing": [...]` in `reviews.json`.
  - `dashboard_reviews.snapshot`: validate `configured_patterns` (list of `owner/*` only) and `installation_missing` (list of exact repos) when present; treat absence as `[]` for older states.
  - `render_view`: append pattern rows via `_trusted_pattern(repo)` (plain text, no GitHub link, "From configuration" control) after exact configured rows; when `installation_missing` is non-empty, render a `<div class="banner error" role="alert">` naming the repos: "GitHub App is not installed on {repos} — install it on GitHub or remove it from the configuration."

- [ ] **Step 4: Run tests**

Run: `uv run pytest -q tests/test_review_watch.py tests/test_dashboard_reviews.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/review_watch.py arondir/dashboard_reviews.py tests/test_review_watch.py tests/test_dashboard_reviews.py
git commit -m "Warn when GitHub App is not installed on configured repos"
```

### Task 6: Docs, example config, full verification

**Files:**
- Modify: `config.example.toml`, `README.md`, `docs/automatic-reviews.md`

- [ ] **Step 1: Update docs** with the three layers (ceiling → opt-in → reach), `[repo_groups]` syntax with the `group:` prefix, wildcard semantics per list (including the `auto_merge` discovery expansion and the Phase 2 warning), and the shared-policy rule (groups only for `trusted_repos`). Add a `[repo_groups]` example to `config.example.toml`.

- [ ] **Step 2: Full suite**

Run: `uv run pytest -q`
Expected: all pass.

- [ ] **Step 3: Visual check** — render **Reviews** with a pattern-configured state (reuse the dump-and-screenshot approach from the previous task: seed `reviews.json` with `configured_patterns` + `installation_missing` via the dashboard fixtures, serve the HTML file with Chromium headless at 1280×900 and 390×844) and inspect both screenshots for banner/rows alignment.

- [ ] **Step 4: Commit**

```bash
git add config.example.toml README.md docs/automatic-reviews.md
git commit -m "Document repo groups and installation coverage"
```

## Self-Review Notes

- Spec coverage: §4.1–4.3 → Task 1; §4.4 → Task 4; §4.5 → Tasks 2, 3 (publish), 5 (dashboard); §4.6 → Task 3; §4.7 → Tasks 1, 6; §4.8 → Task 5; §5 tests → Tasks 1–5.
- `exact_repos` deletion is conditional (Task 1, Step 3); `owner_repos` is shared by Tasks 3, 4, 5 with the exact signature above.
