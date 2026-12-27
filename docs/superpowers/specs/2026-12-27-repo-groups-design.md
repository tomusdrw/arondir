# Repo Groups: One Definition, Every Repo List

**Date:** 2026-12-27
**Status:** Approved (prefix `group:`, wildcard expansion A1, builder-check decisions resolved 2026-12-27)

## 1. Intent & Why

Repository access is expressed in several places that repeat the same repo names:

- `allowed_repos` (top-level ceiling, patterns including `owner/*`)
- `reviews.trusted_repos` and `reviews.auto_review_repos` (exact repos, validated
  against `allowed_repos` by `exact_repos`)
- `auto_merge_assigned_prs` (exact repos, validated the same way)

Adding a repo means editing up to four lists and remembering that the review
lists must be exact subsets of the ceiling. There is also a missing layer:
nothing checks whether the GitHub App installation actually covers a repo, so
a review can run and then fail generically instead of being recognizably
unreachable.

This design introduces **named repo groups** defined once under
`[repo_groups]` and referenced with a `group:` prefix from every list above.
Groups may contain exact repos and `owner/*` patterns. Wildcards keep their
meaning per list (see §4). A second phase adds an installation-coverage
warning, computed on the expanded lists.

## 2. Goals, Non-Goals, Anti-Goals

### Goals

- One definition site for a set of repos; adding a repo to a group updates
  every list that references the group.
- `group:` prefix in `allowed_repos`, `reviews.trusted_repos`,
  `reviews.auto_review_repos`, and `auto_merge_assigned_prs`, mixed freely
  with direct entries.
- Wildcards inside groups behave per list, fully (A1): `auto_review_repos`
  wildcards are expanded to exact repos by listing the owner's repos once
  per discovery window.
- No forced migration: existing configs with direct entries keep working
  unchanged.
- Installation-coverage warning (Phase 2): repos opted in by configuration
  but not covered by the configured GitHub App installation are surfaced in
  **Reviews**, without blocking anything.

### Non-Goals

- Group bundles with flags (`trusted = true` inside a group): granularity is
  lost, and the shared review policy cannot express it.
- Nested groups, globbing beyond `owner/*`, or repo lists in session/MCP
  scope (clients pass their own patterns; groups are worker configuration).
- Removing `allowed_repos` or any opt-in list. Dropping the ceiling when an
  App is used was considered and rejected: user-identity tasks do not use
  the installation, and an installation may cover a whole org while the
  operator wants a subset.
- Unifying runtime trust (`review-watch.json`, dashboard "Trust repo") with
  configured `trusted_repos`: the UI already distinguishes them
  ("From configuration" vs. "Revoke trust").

### Anti-Goals

- Never let an opt-in list exceed `allowed_repos`. A wildcard opt-in is only
  accepted when the ceiling contains the same `owner/*` pattern.
- Never let an `auto_review_repos` wildcard silently degrade to
  exact-only without a visible signal when the expansion listing fails.
- Never block a review because an installation listing failed transiently.
  Phase 2 is warning-only.
- Never publish wildcard patterns to the dashboard in a field validated as
  exact repos.

## 3. Approaches Considered

- **A (chosen):** `[repo_groups]` maps a name to a list of exact repos or
  `owner/*` patterns; `group:<name>` references expand at validation time
  into pattern lists. `allowed_repos` becomes pattern-valued throughout;
  opt-in lists become pattern-valued too, with membership switched from
  `in` to `_repo_allowed`.
- **B:** Groups as policy bundles with per-group flags. Rejected: loses
  granularity (trusted without auto_review, auto_merge without trusted) and
  breaks shared-policy override.
- **C:** Groups only in review lists. Rejected: adding a repo still needs
  a second edit in `allowed_repos`.
- **A2 (wildcard variant):** Wildcards grant consent/filtering only;
  `auto_review_repos` discovery stays exact-only. Rejected in favour of
  **A1**: new repos in a wildcard group get unsolicited reviews too, via a
  cached owner-repo listing.

## 4. Design

### 4.1 Syntax and validation

```toml
[repo_groups]
core = ["acme/app", "acme/api"]
all_acme = ["acme/*"]

allowed_repos = ["group:core", "acme/*"]
auto_merge_assigned_prs = ["group:core"]

[reviews]
trusted_repos = ["group:all_acme"]
auto_review_repos = ["group:core", "group:all_acme"]
```

- Group names match `[a-z][a-z0-9_-]*` after lowercasing; definitions and
  references are matched case-insensitively.
- A group value is a non-empty list of entries, each an exact repo
  (`REPO`) or `owner/*`. No `group:` references inside groups (flat only).
- References use the `group:` prefix; a bare name is never a group. Direct
  entries remain valid in all four lists.
- Unknown group, empty group, bad name, or non-string entry is a config
  error naming the field and the reference.
- Opt-in entries (exact or `owner/*`) must be within the expanded
  `allowed_repos`: an exact repo must match a ceiling pattern; an
  `owner/*` entry requires the same `owner/*` in the ceiling.
- Validation order in `config.parse`: parse `[repo_groups]` first, expand
  `allowed_repos`, then `auto_merge_assigned_prs`, then `validate_reviews`
  expands `trusted_repos` / `auto_review_repos` against the expanded
  ceiling. `validate_reviews` receives the parsed config (including
  `repo_groups`) so shared-policy overrides can reference groups too; an
  unknown group in shared policy is a validation error and pauses the
  policy, as with any other invalid shared policy. `repo_groups` is
  retained, normalized (names lowercased), in the parsed config.
  `validate_reviews` is idempotent on already-expanded lists: direct
  pattern entries pass through unchanged; only `group:` references are
  expanded. Shared policy may use `group:` references only for
  `trusted_repos` (`_SHARED_KEYS` is unchanged); `auto_review_repos`
  stays local-only.

### 4.2 Expansion helper

One helper in `arondir/config.py`:

```python
def expand_groups(value, groups, field, *, ceiling=None) -> list[str]
```

- `value` is a raw list of direct entries and `group:<name>` references.
- Returns a deduplicated, lowercased, order-preserving list of patterns.
- When `ceiling` is given, every resulting entry is checked against it
  (exact via `_repo_allowed`; `owner/*` via same-pattern presence).
- `allowed_repos` is expanded with no ceiling; opt-ins with the expanded
  ceiling. `exact_repos` is superseded for these four lists but kept for
  other callers if any remain (builder: check callers before deleting).

### 4.3 `allowed_repos`

Expanded once in `parse`; `config["allowed_repos"]` is then a plain pattern
list everywhere (capabilities, `Store`, `Workflow._repo`,
`ReviewWatch.allowed`, `assigned_prs`, dashboard). No runtime change.

### 4.4 `auto_merge_assigned_prs`

- Now a pattern list. `AssignedPull.enabled()` switches membership from
  `self.repo in config[...]` to `_repo_allowed(self.repo, ...)`.
- Discovery (`assigned_jobs`, running under `github_task(PR_MAINTENANCE)`)
  resolves `owner/*` entries with the `assigned_issue_urls` search
  (which handles `--owner`) and filters hits to pull URLs, while exact
  entries keep the per-repo `assigned_pull_numbers` REST call. Both feed
  one per-repo discovery path, deduped by PR URL. A failed search skips
  the wildcard entries for that pass and keeps exact entries (fail-soft).
  `assigned_jobs` keeps its ceiling filter; a wildcard entry passes it
  when the ceiling contains the same pattern.

### 4.5 `reviews.trusted_repos`

- Now a pattern list. `ReviewWatch.authorized()` switches from
  `repo in self.policy["trusted_repos"]` to `_repo_allowed`.
- Publishing is config-derived (never the live discovery expansion, so
  the section does not flap with the expansion cache): `publish()` emits
  exact entries of effective trusted patterns plus `auto_patterns` in
  `configured_repos` and wildcard patterns in a new `configured_patterns`
  field. `dashboard_reviews.snapshot` validates `configured_patterns` as
  `owner/*` only; the trusted-repos section renders pattern rows without
  a GitHub link, still marked "From configuration".

### 4.6 `reviews.auto_review_repos` and discovery expansion (A1)

- `ReviewWatch` keeps two views: `auto_patterns` (expanded config patterns,
  ceiling-filtered) for membership, and `auto_repos` (exact repos) for
  discovery. All `repo in self.auto_repos` checks become a single
  `is_auto_repo(repo)` helper using `_repo_allowed(repo, self.auto_patterns)`.
- Exact entries flow into `auto_repos` directly. Wildcard patterns are
  expanded by `GitHub.owner_repos(owner)`:
  `self._items("orgs/{owner}/repos", ...)` with fallback to
  `self._items("users/{owner}/repos", ...)` when the org endpoint fails;
  results are filtered to `full_name` values passing `REPO` and the
  `.`/`..` guard, lowercased. Only repos visible to the calling identity
  are returned, which is the desired visibility bound.
- Expansion runs in `discover()` before `_discover_auto`, cached in
  `state["auto_expansion"] = {"patterns": [...], "at": now, "repos": [...]}`
  for `_DISCOVERY_SECONDS`. The existing `auto_review_repos` state
  invalidation compares against the expanded exact list as today.
- Wake-only scans do not expand (no unsolicited discovery happens there);
  membership checks use patterns, so consent still works.
- If expansion listing fails: fall back to exact entries only, emit
  `review_discovery_failed`, and count the scan error only when a wildcard
  pattern was hidden by the failure. The scan continues.

### 4.7 Editor schema and docs

- `config_schema.SCHEMA`: add `repo_groups` (object, additionalProperties:
  array of strings); update the descriptions of the four lists to mention
  `group:` references and wildcard semantics.
- `config.example.toml`, `README.md` (automatic reviews, identities),
  `docs/automatic-reviews.md`: document the three layers (ceiling → opt-in
  → reach), group syntax, and the wildcard rules per list.

### 4.8 Phase 2 — installation-coverage warning (C)

Sequenced after groups; reuses `GitHub.owner_repos` with the App identity.

- `ReviewWatch` computes, on the discovery window, the set of exact repos
  opted in by `trusted_repos`/`auto_review_repos` (exact entries only;
  wildcard entries are not enumerated) that are not visible to the App
  installation, and publishes them as `installation_missing` in
  `reviews.json`. Visibility is checked with `GitHub.owner_repos` on the
  ambient `pr_review` client; when `pr_review = "user"` (or the listing
  fails) the field is empty — no separate App client is built, fail-soft,
  warning only.
- **Reviews** shows a banner naming the repos: "GitHub App is not installed
  on … — install it on GitHub or remove it from the configuration."
  Nothing is blocked; reviews still attempt as before.

## 5. Testing

TDD, one failing test per behaviour, in the existing suites:

- `tests/test_models.py` / `tests/test_config.py`: group expansion for all
  four lists, unknown group, empty group, bad name, nesting rejected,
  opt-in exceeding ceiling, wildcard opt-in without ceiling wildcard,
  case-insensitive names, direct entries mixed with groups.
- `tests/test_review_config.py`: trusted/auto patterns via groups,
  shared-policy group reference, unknown group in shared policy.
- `tests/test_review_watch.py` / `tests/test_review_polling.py`:
  `is_auto_repo` by pattern, `owner_repos` expansion and cache, fallback
  on listing failure, discovery uses expanded exact list, wake-only scan
  does not expand.
- `tests/test_assigned_prs.py`: `enabled()` via `owner/*`.
- `tests/test_dashboard_reviews.py`: `configured_patterns` validation and
  rendering without a link; Phase 2 banner from `installation_missing`.
- Full `uv run pytest -q`; visual check of **Reviews** desktop/mobile
  after the UI change.

## 6. Left to the builder

- Whether `exact_repos` still has callers after this change; delete it
  only if unused.
- Exact placement of `GitHub.owner_repos` and whether `_items` needs a
  dedicated `endpoint` label for the new call.
- Whether `auto_expansion` invalidation also needs the pattern list in
  the existing `scope` digest (it is already covered by the
  `auto_review_repos` state comparison; verify with a test that adding a
  repo to an org invalidates only on the next discovery window).
