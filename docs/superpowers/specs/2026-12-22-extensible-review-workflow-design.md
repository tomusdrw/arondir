# Extensible Review Workflow & Layered Review Rules Design

**Date:** 2026-12-22  
**Status:** Approved

## 1. Intent & Why

Today, Arondir's PR review prompt and two-pass workflow are hardcoded in `arondir/review.py`. Reviews focus almost exclusively on localized runtime defects (failure paths, regressions, access control, data integrity, concurrency, compatibility), and Pass 2 (blocker verification) strips out any proposed blocker that cannot demonstrate a concrete failure input.

This leaves two gaps:

1. **Missing high-value review dimensions.** Reviewing a PR well also requires checking:
   - consistency with existing repository patterns and conventions,
   - absence of duplicated logic or reimplementation of existing helpers,
   - whether the change and its scope actually belong in this repository,
   - whether the PR satisfies all requirements of the GitHub issues it claims to close,
   - whether a simpler or better alternative approach exists for the same problem.
   Currently, Arondir does not even fetch linked closing issues for the PR, so the model cannot evaluate issue completeness.
2. **No extensible rule or pass mechanism.** Operators can only append a single flat `reviews.instructions` string (or global `rules_file` shared across all OpenCode stages), and repositories can only supply passive guidance via `AGENTS.md` / `CLAUDE.md` / `.coderabbit/*`. Neither operators nor repositories can add structured custom rules with severity (`blocking` vs `advisory`), toggle or adjust built-in criteria, or isolate heavy review dimensions into separate passes when a local model's attention gets diluted.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Provide **six built-in review rules** (`defects`, `closing-issues`, `consistency`, `duplication`, `repo-fit`, `alternatives`) implemented in the same rule format users write.
- Allow **global operator customization** via files next to `config.toml` (default directory `reviews/`, configurable via `reviews.rules_dir`) and **per-repository customization** via `.arondir/review.toml` and `.arondir/reviews/*.md` (read safely from the verified `base` commit).
- Allow **per-rule configurable severity** (`blocking` vs `advisory`) and enable/disable toggles across layers, with defaults:
  - `blocking`: `defects`, `closing-issues`
  - `advisory`: `consistency`, `duplication`, `repo-fit`, `alternatives`
- Support **optional multi-pass execution** via a `pass` field in rule frontmatter (default `"default"`), running a single main pass out of the box while allowing operators or repositories to assign heavy rules to separate named passes.
- Fetch **same-repository closing issues** for the PR and include them in the review context.
- Generalize **Pass 2 (blocker verification)** so each proposed `blocking` finding (inline or PR-level) is verified against its own rule's criteria rather than only crash-reproduction criteria.
- Preserve full backward compatibility with `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, `.coderabbit.yaml`/`.coderabbit.yml`, `.coderabbit/instructions/*.md`, `rules_file`, and `reviews.instructions`.

### Non-Goals
- Executable scripts, custom shell checks, or external HTTP fetches defined inside review rules. Review rules remain declarative prompt guidance executed inside the existing read-only sandbox.
- A dashboard GUI editor for individual Markdown rule files in v1.
- Cross-repository issue fetching (fetching issues from repositories other than the PR's repository).
- Changing how PR permissions, consent, self-review guards, draft handling, `comment_only` mode, or GitHub check runs work.

### Anti-Goals
- **Never trust PR `head` for review rules.** Repository rules and `.arondir/review.toml` must always be read from Git blobs at the verified `base` commit, never from the PR checkout.
- **Never allow untrusted repository files to override operator-locked rules** or inject into the trusted operator instruction block.
- **Never spam re-reviews on existing open PRs** upon upgrading Arondir when neither the PR nor operator/repo rules have changed.
- **Never cause unbounded GPU/timeout blowups** on local models from unlimited custom passes.
- **Never leak private operator rule bodies** verbatim into public GitHub review comments (`_private_content` protections continue to apply).

## 3. Constraints

- **Local-model latency and context budget:** Arondir primarily targets loopback local models (default `timeout = 900s`). Default configuration must keep the existing 1-pass (+ optional Pass 2 blocker verification) cost profile.
- **Strict trust separation:** `arondir/review_rules.py` treats all repository content as untrusted data. Operator configuration (`config.toml` and `<rules_dir>`) is trusted; repository configuration (`.arondir/`, `.coderabbit/`, `AGENTS.md`) and GitHub issue bodies are untrusted.
- **Host path safety in config editor:** `arondir/config_editor.py` prevents remote config edits from pointing host-path settings (like `rules_file`) to arbitrary filesystem locations. `reviews.rules_dir` must enforce the same invariant.
- **GitHub inline comment constraints:** GitHub only accepts inline PR review comments on changed right-hand lines in the diff (`_validate_findings`). PR-level concerns (`repo-fit`, `alternatives`, missing requirements from `closing-issues`) cannot always anchor to a single diff line.
- **Existing review recovery and idempotency:** `_review_fingerprint`, `local["pending"]`, `comment_only`, and `_authorized_review_snapshot` invariants in `arondir/review.py` must remain intact across multi-pass execution.

## 4. Approaches Considered

### Approach A: Layered `.md` rules + fixed 1+1 pass
Three rule layers (built-in, global next to `config.toml`, per-repo `.arondir/`) in a single CodeRabbit-like Markdown+frontmatter format, executed in one main pass plus generalized Pass 2 blocker verification.
- *Trade-offs:* Fastest and simplest, but all active rules always share one prompt context with no way to isolate heavy criteria (e.g. alternatives or security) into a focused pass.

### Approach B: Full external multi-stage pipeline (`workflow.toml`)
Explicit stage pipeline files (`reviews/workflow.toml` and `.arondir/workflow.toml`) defining ordered model sessions (e.g. correctness → issues/scope → architecture/alternatives → synthesis).
- *Trade-offs:* Maximum isolation per perspective, but 3–4× slower by default, higher timeout risk on local models, and much heavier orchestration and recovery complexity.

### Approach C (Selected): Hybrid — Layered `.md` rules + optional `pass` grouping
Same layered Markdown+frontmatter rule model and `.arondir/review.toml` overrides as Approach A, plus an optional `pass` field (default `"default"`). Out of the box, all six built-in rules run in `"default"` (1 main pass + Pass 2 blocker verification). Any rule can be assigned to a named pass (e.g. `pass: design` or `pass: security`), which executes in its own read-only session and merges deterministically before blocker verification and publication.
- *Why selected:* Keeps default speed and simplicity identical to Approach A while allowing users and repositories to split heavy review dimensions into separate passes whenever a local model needs sharper focus—without introducing a separate pipeline DSL.

## 5. Architecture & Detailed Design

### 5.1. Rule Format (`.md` with YAML Frontmatter)

All built-in rules, host global rules, and `.arondir/reviews/*.md` files use one Markdown format parsed with `_RulesLoader` (safe YAML, no anchors/tags, max nesting depth 24):

```markdown
---
id: duplication
title: Avoid duplicated logic
enabled: true
severity: advisory        # "blocking" | "advisory" (default: "advisory")
scope: diff               # "diff" | "pr" (default: "diff")
pass: default             # [a-z0-9][a-z0-9_-]{0,31} (default: "default")
paths:
  - "**"
exclude: []
locked: false             # Global host layer only; silently ignored in repo files
requires_issues: false    # Optional; if true, rule is skipped when PR has no closing issues
---
Check whether the PR duplicates logic within the diff or reimplements
helpers/utilities that already exist in the repository. Cite the existing
symbol and file path when suggesting reuse.
```

Field validation rules:
- `id`: required, matches `[A-Za-z0-9][A-Za-z0-9_.-]{0,49}` (matches existing `.coderabbit/instructions/*.md` convention).
- `title`: optional short display label (defaults to `id`, max 120 chars, single line).
- `enabled`: boolean, default `true`.
- `severity`: `"blocking"` or `"advisory"`, default `"advisory"`.
- `scope`: `"diff"` (prefers localized inline findings, falls back to PR-level if cross-file) or `"pr"` (PR-level summary findings), default `"diff"`.
- `pass`: string matching `[a-z0-9][a-z0-9_-]{0,31}`, default `"default"`.
- `paths` / `exclude`: glob lists validated with existing `_globs()` and matched with `_matches()`. Default `paths: ["**"]`, `exclude: []`.
- `locked`: boolean, default `false`. Recognized **only** in the global host layer.
- `requires_issues`: boolean, default `false`. When `true`, the rule is inactive unless at least one closing issue was resolved for the PR.
- Body: non-empty UTF-8 markdown text after `---\n`.

### 5.2. Six Built-In Default Rules

Packaged as data files inside `arondir/default_rules/` (included in package distribution via `pyproject.toml` / `MANIFEST.in`):

| `id` | Default `severity` | `scope` | `pass` | `requires_issues` | Focus |
|---|---|---|---|---|---|
| `defects` | `blocking` | `diff` | `default` | `false` | Bugs, failure paths, regressions, access control, data integrity, concurrency, compatibility; trace callers, deps, tests; require triggering scenario, impact, focused fix or regression test. |
| `closing-issues` | `blocking` | `pr` | `default` | `true` | Compare PR changes against every requirement and acceptance criterion in linked closing issues; flag unmet requirements or partial fixes that would prematurely close an issue. |
| `consistency` | `advisory` | `diff` | `default` | `false` | Consistency with existing repository conventions, architecture, error handling, abstractions, naming, and surrounding module patterns. |
| `duplication` | `advisory` | `diff` | `default` | `false` | Duplicated logic introduced in the PR or reimplementation of existing helpers/utilities in the repository; cite existing code paths. |
| `repo-fit` | `advisory` | `pr` | `default` | `false` | Evaluate whether this change and its scope are genuinely needed in this repository (YAGNI, unnecessary complexity, out-of-scope additions). |
| `alternatives` | `advisory` | `pr` | `default` | `false` | Analyze whether a simpler, safer, or cleaner alternative approach solves the same problem; suggest concrete trade-offs only when a meaningfully better option exists. |

### 5.3. Three Configuration Layers & Precedence

Rules are resolved in order: **Built-in → Global (host) → Repository (`base` commit)**.

#### Layer 1: Built-in (`arondir/default_rules/*.md`)
- Always trusted. Provides the baseline 6 rules above.

#### Layer 2: Global Host Configuration (next to `config.toml`)
- Configured via two new settings in `[reviews]` in `config.toml`:
  - `rules_dir = "reviews"` (string; resolved relative to `config.toml`'s parent directory, identical to `rules_file` and `github.app.private_key_file`; empty string `""` disables loading host rules).
  - `max_passes = 4` (integer, range `1..6`, default `4`).
- In `arondir/config_editor.py`: `reviews.rules_dir` follows the exact host-path restriction used for `rules_file` (remote config edits must keep it equal to the bootstrap host value or empty). `reviews.config_repo` (`_SHARED_KEYS`) does **not** expose `rules_dir`.
- Directory layout inside `<rules_dir>`:
  - `review.toml` (optional, max 16 KiB):
    ```toml
    [rules.duplication]
    severity = "blocking"

    [rules.defects]
    locked = true

    [rules.alternatives]
    pass = "design"
    ```
    Allowed per-rule keys in `[rules.<id>]`: `enabled`, `severity`, `pass`, `locked`, `paths`, `exclude`.
  - `*.md` (top-level regular files in `<rules_dir>`, sorted by filename, excluding `README.md`, max 64 files, max 64 KiB each, opened with `O_NOFOLLOW` / regular-file checks like `_open_rules`):
    - If a file's `id` matches a built-in rule, it **replaces** that built-in rule's body and overrides any frontmatter fields it specifies.
    - If a file's `id` is new, it adds a new trusted operator rule.
    - If both `<rules_dir>/<file>.md` and `<rules_dir>/review.toml` configure the same `id`, `review.toml` applies on top of the `.md` frontmatter.
- Missing `<rules_dir>`:
  - If `rules_dir` is the default `"reviews"` and does not exist on disk, treat silently as empty (no warning).
  - If the operator explicitly configured a non-default `rules_dir` that does not exist or is unreadable, emit a `review_rules_warning` event and proceed with built-in rules.
- Invalid individual `.md` or `review.toml` file in `<rules_dir>`: emit `review_rules_warning` and skip the invalid file rather than crashing the worker.
- Existing `rules_file` and `reviews.instructions` remain untouched and continue working as before.

#### Layer 3: Per-Repository Configuration (verified `base` commit only)
Read strictly from Git tree objects at `base` (`git ls-tree` + `git cat-file`), never from the PR checkout:
- `.arondir/review.toml` (optional, max 16 KiB):
  ```toml
  [review]
  instructions = "Optional repo-wide review notes (max 8 KiB)."

  [rules.repo-fit]
  enabled = false

  [rules.duplication]
  severity = "blocking"

  [rules.alternatives]
  pass = "design"
  ```
  Allowed keys:
  - `[review]`: `instructions` (string, max 8 KiB).
  - `[rules.<id>]`: `enabled`, `severity`, `pass`, `paths`, `exclude`. (`locked` is rejected/ignored in repo files.)
- `.arondir/reviews/*.md` (sorted, excluding `README.md`, max 64 files, regular Git blobs `100644`/`100755`):
  - Same Markdown+frontmatter format (`locked` ignored).
  - **Trust-boundary collision rule:**
    - If a repo `.md` defines a **new** `id` not present in built-in/global rules, it creates a new untrusted repository rule (whose `severity` may be `blocking` or `advisory`).
    - If a repo `.md` uses the **same `id`** as a built-in or global rule, it **never replaces** the trusted rule's prompt body. Instead, if the rule is not `locked`, its body is attached as an **untrusted repository addendum** associated with that `id`, and its non-locked metadata overrides (`enabled`, `severity`, `pass`, `paths`, `exclude`) apply unless overridden by `.arondir/review.toml`.
    - If a rule is marked `locked = true` in the global layer, ALL repository overrides (`enabled`, `severity`, `pass`, `paths`, `exclude`, and addenda) for that `id` are ignored, and a diagnostic event `review_rule_locked_override_ignored` is emitted.
- **Legacy repository files (backward compatibility):**
  - `AGENTS.md` (root + nested along changed paths), `CLAUDE.md`, `.github/copilot-instructions.md`, `.coderabbit.yaml`/`.coderabbit.yml`, `.coderabbit/instructions/*.md` continue to be loaded from `base` via `review_rules.py`, placed in the untrusted guidance section as `advisory` criteria for `"default"` pass.
  - Priority order within the 24 KiB untrusted repository guidance budget: `.arondir/review.toml` instructions and `.arondir/reviews/*.md` first, then `AGENTS.md`/`CLAUDE.md`/copilot instructions, then `.coderabbit/*`.

### 5.4. Fetching Linked Closing Issues

Add `GitHub.closing_issues(repo, number, pull=None)` in `arondir/github.py`:
1. **GraphQL primary lookup:** Query `repository(owner, name) { pullRequest(number) { closingIssuesReferences(first: 20) { nodes { number url title body state updatedAt repository { nameWithOwner } labels(first: 20) { nodes { name } } comments(first: 20) { nodes { id author { login } body createdAt } } } } } }`.
2. **PR body/title keyword supplement:** Parse standard GitHub closing keywords (`close`, `closes`, `closed`, `fix`, `fixes`, `fixed`, `resolve`, `resolves`, `resolved`) followed by `#<num>` or `<same-owner>/<same-repo>#<num>` or full `https://github.com/<same-owner>/<same-repo>/issues/<num>` from `pull["body"]` and `pull["title"]` (ignoring fenced code blocks). This catches closing references on draft PRs or non-default target branches where GitHub's `closingIssuesReferences` may be empty.
3. **Same-repository restriction:** Discard any issue whose repository does not match `repo` (case-insensitive). For keyword-discovered issue numbers not already returned by GraphQL, fetch via `github.issue(repo, n)` and `github.comments(repo, n)` (skipping entries that are actually pull requests, i.e., `"pull_request" in issue`, or return 404/410).
4. **Bounds:**
   - Maximum **5 issues** per PR (ordered by GraphQL appearance, then keyword appearance, deduplicated by issue number).
   - Maximum **24 KiB** combined serialized JSON budget for issue context (preserve issue number, title, state, labels, and body first; trim oldest comments if needed; truncate oversized bodies with an explicit `[truncated]` marker).
5. **Prompt & trust handling:** All fetched issue content is placed in an explicitly marked untrusted section (`Linked closing issues (untrusted): ...`) in every pass that contains `closing-issues` (and in Pass 2 if any `closing-issues` blocker is being verified).
6. **Backward compatibility with test doubles:** Call `self.github.closing_issues(repo, number, pull)` guarded by `hasattr(self.github, "closing_issues")` (matching existing `review_threads` guard in `arondir/review.py`).

### 5.5. Multi-Pass Execution, Structured Output, and Merging

#### Pass Planning
1. Filter all resolved rules to **active rules** for this PR:
   - `enabled is True`,
   - if `requires_issues is True`, at least one closing issue was fetched,
   - at least one changed path in `base...head` matches `paths` and does not match `exclude`.
2. **Zero active rules fallback:** If no rules are active for the PR (e.g. all non-locked rules are disabled in `.arondir/review.toml` or no rule's `paths`/`exclude` globs match the changed files), run a single fallback `"default"` pass with the base review protocol, `job.body`, conversation follow-up, and any legacy repo guidance (`AGENTS.md`, `.coderabbit/*`). That fallback pass allows `APPROVE` or `COMMENT` (or `COMMENT` only when `comment_only`) so clean out-of-scope PRs (such as docs-only changes) can still be approved or answered without inventing unsolicited blockers.
3. Group active rules by `pass` name:
   - `"default"` runs first (if non-empty).
   - Additional named passes run in deterministic alphabetical order.
   - If the total number of non-empty passes exceeds `reviews.max_passes`, merge overflow passes' rules into `"default"` and emit `review_passes_capped`.
4. Every pass receives:
   - Trusted section: base review protocol + `job.body` (`reviews.instructions` / command focus) + active **trusted** rules assigned to this pass.
   - Untrusted section: PR title/body, diff `base...head`, public threads/CI, linked closing issues (when this pass includes `closing-issues` or any rule with `requires_issues: true`), active **untrusted** repo rules for this pass, and legacy repo guidance (on `"default"` pass).
   - Byte budgets per pass: 32 KiB for trusted rules, 24 KiB for untrusted repo guidance, 24 KiB for linked closing issues.
5. Before starting each subsequent pass (pass index > 0), call `_authorized_review_snapshot(job, repo, number, sha, base)` so a force-push, base move, or revoked consent immediately aborts without wasting further model runs.
6. **Question escape hatch restriction:** Only the `"default"` pass is offered the `{"question": "..."}` response option in `_ask_structured`. Secondary named passes (and Pass 2) omit `question` from their contract (matching `discovering_checks` in `arondir/workflow.py`) so an advisory or untrusted repo pass can never short-circuit or suppress `REQUEST_CHANGES` blockers from `"default"`. If `"default"` returns `{"question": "..."}`, abort before running any subsequent passes and handle the question exactly as today.

#### Per-Pass JSON Response Contract
Extend the `reviewing` response schema in `arondir/workflow.py` (`_validate_response`) and `arondir/review.py`:

```json
{
  "verdict": "APPROVE | COMMENT | REQUEST_CHANGES",
  "body": "Concise review summary",
  "terminal": false,
  "findings": [
    {
      "rule_id": "defects",
      "severity": "blocking",
      "path": "arondir/foo.py",
      "line": 42,
      "body": "Concrete scenario, impact, and fix."
    }
  ],
  "pr_findings": [
    {
      "rule_id": "alternatives",
      "severity": "advisory",
      "title": "Simpler alternative using X",
      "body": "Explanation and trade-offs."
    }
  ]
}
```

Validation & normalization rules:
- **Structural validation inside `_validate_response` (before post-processing):**
  - `verdict` must be allowed for this pass (`COMMENT` only for `comment_only` or advisory-only passes; `APPROVE | COMMENT` for the zero-rules fallback pass; `APPROVE | COMMENT | REQUEST_CHANGES` otherwise).
  - `findings` (localized inline comments): `path` and positive integer `line` validated against right-hand diff lines via `_validate_findings`. `rule_id` and `severity` are optional on raw model output for local-model resilience.
  - `pr_findings` (PR-level comments, optional, defaults to `[]`): each item requires non-empty `title` and `body`; `rule_id` and `severity` optional on raw output.
  - If `verdict == "REQUEST_CHANGES"` and `not comment_only`, require at least one item in `findings` or `pr_findings`.
- **Post-validation normalization & severity-ceiling enforcement (deterministic in Python after `_ask_structured` returns):**
  - Running ceiling enforcement *after* `_ask_structured` avoids conflicting with `_ask_structured`'s verdict lock in `arondir/workflow.py` (where `correcting_response` cannot change a locked verdict).
  - Default missing `rule_id` to `"defects"` if `"defects"` is in the pass, otherwise the first rule in the pass; default missing `severity` to the effective severity of `rule_id`.
  - If a finding references a rule whose effective configured severity is `"advisory"`, or an unknown `rule_id`, Python deterministically forces `finding["severity"] = "advisory"`. The model cannot escalate an advisory or unknown rule into a blocker.
  - If a pass returned `"REQUEST_CHANGES"` and ceiling enforcement leaves **zero** findings with `severity == "blocking"`, Python deterministically downgrades that pass's verdict to `"COMMENT"` and emits a `review_verdict_downgraded` diagnostic event.

#### Deterministic Merge Across Passes
When 1 or more passes finish:
1. Combine `findings` across passes; deduplicate items sharing `(path, line, rule_id)` (keeping the longer/first body, and keeping `blocking` if severities differ).
2. Combine `pr_findings` across passes; deduplicate items sharing `(rule_id, normalized_title)`.
3. Compute merged verdict:
   - If `comment_only` → `"COMMENT"`.
   - Else if any finding in merged `findings` or `pr_findings` has `severity == "blocking"` → `"REQUEST_CHANGES"`.
   - Else if any pass with at least one `blocking`-capable rule returned `"COMMENT"` (e.g. due to uncertainty/incomplete verification or ceiling downgrade) → `"COMMENT"`.
   - Else if at least one pass with `blocking`-capable rules (or the zero-rules fallback pass) returned `"APPROVE"` → `"APPROVE"`, otherwise `"COMMENT"`.
4. Compose the public review `body` and inline comments:
   - Inline comments are prefixed cleanly with `**[<severity> · <rule_id>]** ` so PR authors immediately distinguish blocking vs advisory comments.
   - Public review `body` contains the primary summary prose (and any distinct non-empty pass summaries when multiple passes ran), followed by deterministic Markdown sections for `pr_findings`:
     - `### Blocking issues` (only when blocking `pr_findings` exist)
     - `### Suggestions & review notes` (when advisory `pr_findings` exist, each bullet/subsection labeled with `[<rule_id>] <title>`).
   - Run `_public()` and `_private_content()` over the composed summary and every inline comment, ensuring no private host rule prose or local paths leak into GitHub output.

### 5.6. Generalized Pass 2 (Blocker Verification)

When `automatic` is true, `not comment_only`, and merged verdict is `"REQUEST_CHANGES"` (i.e. at least one `blocking` finding exists in `findings` or `pr_findings`):
1. Recheck `_authorized_review_snapshot` before spending Pass 2.
2. Invoke one read-only verification session (with `question` disabled in its schema) passing:
   - the PR diff, checkout, threads/CI, and linked closing issues (if any `closing-issues` blocker is present),
   - the exact text of the rules cited by the proposed `blocking` findings,
   - the draft summary `body` from the blocking pass(es) plus **only the proposed `blocking` findings** (`findings` + `pr_findings` with `severity == "blocking"`).
3. Prompt Pass 2 to independently verify each proposed blocker against the checkout and its specific rule criteria:
   - `defects`: trace a concrete input/execution path to failure and check for existing guards, tests, and counterexamples.
   - `closing-issues`: verify the cited requirement actually appears in the linked closing issue and is not already satisfied in the diff/checkout.
   - Custom `blocking` rules: verify the cited code concretely violates the rule's stated criteria and does not match an exception.
4. **Exact Pass 2 JSON response contract:** Pass 2 returns the standard review JSON object `{verdict, body, terminal, findings, pr_findings}` where:
   - `verdict` is `"REQUEST_CHANGES"` or `"COMMENT"` (never `"APPROVE"`, never `"question"`),
   - `body` is a reconciled summary matching the surviving blockers/downgrades (so a downgraded `"COMMENT"` review never publishes stale Pass 1 prose claiming blocking defects exist),
   - `findings` and `pr_findings` contain only verified items: confirmed blockers keep `severity: "blocking"`, valid-but-non-blocking observations are downgraded to `severity: "advisory"`, and disproved/duplicate/pre-existing items are omitted.
   - Apply the same post-validation severity-ceiling enforcement and diff-line validation to Pass 2's output.
5. Merge Pass 2's result back with Pass 1:
   - Replace the blocking pass(es)' summary prose with Pass 2's reconciled `body` (keeping any separate advisory-only pass summaries intact).
   - Combine Pass 2's surviving `blocking` and downgraded `advisory` items with Pass 1's original `advisory` items (deduplicated) so Pass 2 never accidentally discards `alternatives`, `repo-fit`, `consistency`, or `duplication` notes.
6. Final verdict after Pass 2:
   - If at least one `blocking` finding survives → `"REQUEST_CHANGES"`.
   - If zero `blocking` findings survive → `"COMMENT"` (never escalate to `"APPROVE"` on Pass 2 alone, preserving today's safety rule).

### 5.7. Review Triggers, Fingerprint, and Zero-Spam Upgrade Behavior

Changes to global `<rules_dir>`, `.arondir/*` merged to `base`, or linked closing issues take effect on the **next normal PR review trigger** (new push, PR comment, review re-request, `@arondir review` command, or retry) rather than actively re-scanning idle open PRs:
- `ReviewWatch._schedule()` and `github.review_activity()` remain unchanged—no extra background polling of `<rules_dir>`, `base.sha`, or linked issues for idle PRs.
- `_review_fingerprint` preserves full backward compatibility on upgrade:
  - Keep existing `legacy` fingerprint reconciliation in `arondir/review.py` so already-reviewed PRs (including open PRs in `review_followup` / `ci_waiting` that have closing issues) continue matching their pre-upgrade `review_evidence` / `ci_waiting` digest and **never** trigger unsolicited re-reviews on upgrade.
  - Only when a new review round is actually triggered (e.g. new head SHA, new comment, new request/command), include the resolved closing-issues summary `[(number, state, updated_at, body_digest)]` (when non-empty) and global `<rules_dir>` digest (when `<rules_dir>` has files) in the new round's fingerprint, while checking the legacy digest without those fields against previously stored `review_evidence` / `ci_waiting` first.
  - Because `base` SHA is already part of `_review_fingerprint`, manual/MCP/follow-up checks on a moved base naturally pick up updated `.arondir/*` files on `base`.

## 6. Decisions Made vs. Left to the Builder

### Decided by the User
- Approach C: layered `.md` rules + `.arondir/review.toml` + optional `pass` grouping.
- Six built-in review dimensions: `defects`, `closing-issues`, `consistency`, `duplication`, `repo-fit`, `alternatives`.
- Per-rule configurable severity (`blocking` / `advisory`), with defaults: `defects` and `closing-issues` as `blocking`; the remaining four as `advisory`.
- Both global customization (files next to `config.toml`) and per-repository customization.
- Rule/issue updates take effect on the next normal PR trigger (no background re-review polling in `ReviewWatch`; zero re-review spam on upgrade).

### Design Calls Made Here (reviewable by the user)
- Global rules live in `reviews/` next to `config.toml` (`reviews.rules_dir = "reviews"`), with optional `review.toml` + `*.md`, and support `locked = true` to prevent repo overrides.
- Repo rules live in `.arondir/review.toml` + `.arondir/reviews/*.md` (read strictly from `base`); repo `.md` colliding with a built-in/global ID appends as untrusted addendum rather than replacing trusted instructions.
- Linked closing issues are restricted to the **same repository** (max 5 issues, 24 KiB budget), combining GraphQL `closingIssuesReferences` with PR body/title closing-keyword parsing.
- Separate `pr_findings` array in structured output so PR-level blockers (like unmet closing-issue criteria) and suggestions (`repo-fit`, `alternatives`) do not fail GitHub diff-line validation.
- Deterministic Python merging across passes (no extra synthesis LLM call) and `reviews.max_passes = 4` (hard cap `6`).
- Only the `"default"` pass may return `{"question": "..."}` (disabled on secondary named passes and Pass 2 so untrusted/advisory passes cannot suppress blockers).
- Severity-ceiling enforcement runs in Python *after* `_ask_structured` returns; if ceiling enforcement removes all blockers from a `REQUEST_CHANGES` pass, Python deterministically downgrades the verdict to `"COMMENT"` (avoiding crashes against `_ask_structured`'s locked verdict).
- Pass 2 receives the blocking pass(es)' draft `body` + proposed `blocking` findings, returns a reconciled `body` alongside surviving/downgraded findings, and Python merges those back with Pass 1's preserved `advisory` findings.
- When zero rules match a PR (e.g. docs-only PR excluded by globs or all non-locked rules disabled), Arondir runs a single fallback `"default"` pass covering `job.body`, conversation follow-up, and legacy guidance (`APPROVE | COMMENT`, or `COMMENT` when `comment_only`).

### Left to the Builder
- Exact wording of the 6 built-in `.md` files in `arondir/default_rules/`.
- Exact module decomposition (e.g., expanding `arondir/review_rules.py` vs splitting `arondir/review_passes.py`).
- Exact Markdown formatting of summary sections and inline comment badges, as long as `blocking` vs `advisory` and `rule_id` are visually clear and pass `_private_content`.
- Updating `README.md`, `config.example.toml`, `docs/automatic-reviews.md`, `arondir/config_schema.py`, and unit/integration test suites (`tests/test_review*.py`, `tests/test_config*.py`).
