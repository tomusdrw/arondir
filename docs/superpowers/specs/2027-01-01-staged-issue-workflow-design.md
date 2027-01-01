# Staged GitHub Issue Workflow (AI-First Beta → Release)

## Summary & Intent

Enable an opt-in, per-repository AI-first workflow in Arondir where a maintainer writes specifications as GitHub issues and collaborates naturally with the Arondir developer account (e.g. `mikemagix`) while `arondir-bot` (GitHub App) reviews every pull request:

1. Maintainer creates a GitHub issue and assigns it to `owner` (`mikemagix`).
2. Arondir automatically intakes the issue into the private `specs` repository and implements the feature behind the target repository's `beta` feature flag, opening a pull request that references the issue (`Ref #N`) without closing it.
3. `arondir-bot` reviews the PR (checking repo-defined rules in `.arondir/reviews/` as well as linked issue requirements). `mikemagix` addresses review findings automatically until CI and review are green.
4. Arondir auto-merges the PR to the default branch (triggering the target repository's own deployment pipeline), keeps the issue open in an `in_beta` state, and posts a natural human update comment on the issue.
5. Maintainer tests the live beta feature and replies naturally in the issue thread — asking questions, requesting tweaks (triggering follow-up `Ref #N` PRs), or confirming it is ready to ship to everyone (triggering a final `Closes #N` PR that removes the `beta` gate for this issue and closes the issue on merge).

All repositories not explicitly opted in continue working with Arondir's existing single-PR, manual-spec workflow unchanged.

---

## Goals, Non-Goals, and Anti-Goals

### Goals
- **Per-repository opt-in:** Three orthogonal allowlists under `[issues]` in `arondir.toml` (`auto_intake_repos`, `staged_repos`, `auto_merge_repos`), supporting `owner/repo`, `owner/*`, and `group:<name>` bounded by `allowed_repos`.
- **Single source of truth in `specs`:** One GitHub issue maps to one spec file in `specs` (`<owner>--<repo>/requirements/issue-<N>.md`), preserving `identity_index` uniqueness, git audit history, and Dashboard Queue visibility across all rounds.
- **Natural human conversation with `owner`:** No rigid slash/bot commands on issues. Collaborators reply in plain language (Polish, English, etc.); a lightweight tool-free LLM triage step interprets intent safely (`wait`, `reply`, `iterate`, `release`).
- **Accurate unflagging under a shared `beta` flag:** Because multiple features may share one global `beta` flag simultaneously, Arondir tracks every merged PR (`merged_prs`) for each issue and supplies that exact history to the `release` round so the implementer removes only this issue's `beta` gate.
- **Issue-aware reviews on `Ref #N`:** `arondir-bot` receives linked non-closing (`Ref #N`) issues alongside closing (`Closes #N`) issues, clearly marked with `closing: true/false`, so both built-in rules and target-repo `.arondir/reviews/*.md` rules can enforce beta vs. release expectations.
- **Full safety and revocation parity:** Unassigning `owner` or closing the issue stops work immediately. Only trusted repository collaborators (`OWNER`, `MEMBER`, `COLLABORATOR`, non-bot `User`) can steer an `in_beta` issue. Auto-merge enforces live config ceilings and all existing PR safety gates.

### Non-Goals
- **Target-repo deployment:** Deploying `main` remains the target repository's CI/CD responsibility.
- **Hardcoded feature-flag implementation:** Arondir does not know a repository's programming language or flag library. Flag conventions live in the target repository's `AGENTS.md` (for `mikemagix`) and `.arondir/reviews/*.md` (for `arondir-bot`).
- **Cross-issue dependency orchestration or multi-PR revert automation:** Follow-up bugs can be filed either as replies on the original issue or as separate issues (which go through the same intake flow automatically), without special parent/child linking.

### Anti-Goals
- **Accidental production unflagging:** Ambiguous comments (e.g. "looks mostly fine, still checking") or closing an issue as `not_planned` must never trigger a `release` PR.
- **Silent spam or infinite loops:** Untrusted comments, bots, or casual chatter ("testing tomorrow") must never trigger repeated replies or spurious PRs.
- **Breaking existing repositories:** Repos outside `[issues]` lists must see zero behavior change in intake, PR body (`Closes`), auto-merge, or review.

---

## Approaches Considered

1. **Native `assigned_issues` module (like `assigned_prs.py`)**
   - Stores issue round state only in local `data_dir/assigned-issues.json`, bypassing `specs`.
   - *Trade-off:* Simpler setup without `specs`, but loses git-backed spec audit trail and unified Queue representation.
2. **Specs-backed multi-round workflow (Selected)**
   - Auto-intake creates one `<owner>--<repo>/requirements/issue-<N>.md` file in `specs` per assigned issue; staged round state (`delivery_stage`, `stage_round`, `merged_prs`, `beta_comment_id`, `last_seen_comment_id`) lives in YAML frontmatter of that same spec.
   - *Trade-off:* Slightly more coordination in `coordination.py`, but preserves `specs` as the single source of truth, keeps 1-issue-to-1-spec `identity_index`, works with existing Dashboard Queue/Activity, and provides full git history of every beta round and release.

---

## Architecture & Detailed Design

### 1. Configuration (`[issues]` in `arondir.toml`)

Add an optional `[issues]` table validated in `arondir/config.py` and documented in `arondir/config_schema.py` (editable in `arondir/config_editor.py` since it contains no host paths or secrets):

```toml
[issues]
auto_intake_repos = ["owner/new-app"]     # or "owner/*", "group:ai-first"
staged_repos = ["owner/new-app"]          # opt-in beta -> release lifecycle
auto_merge_repos = ["owner/new-app"]      # opt-in auto-merge for spec/issue PRs
auto_merge_require_checks = true          # default: true
merge_check_settle_seconds = 60           # default: 60 (>= 0)
default_merge_method = "squash"           # default: "squash" (squash | merge | rebase)
beta_label = "in-beta"                    # default: "in-beta"; "" disables label management
```

Validation rules:
- `auto_intake_repos`, `staged_repos`, `auto_merge_repos` are expanded via `expand_groups(..., ceiling=allowed_repos)`.
- If `auto_intake_repos` is non-empty and `specs_url` is empty, raise `ValueError("issues.auto_intake_repos requires specs_url")`.
- `default_merge_method` must be in `MERGE_METHODS`.
- `merge_check_settle_seconds` must be an integer `>= 0`.
- `beta_label` must be a string up to 50 characters without control characters (`""` disables labeling).

Recommended companion settings for an AI-first repository:
- `github.implementation = "user"` (`mikemagix`) and `github.pr_review = "app"` (`arondir-bot`).
- `reviews.enabled = true`, `reviews.auto_review_repos = ["owner/new-app"]`, `reviews.owner = true`.
- `pr_maintenance.trusted_review_bots = ["arondir-bot[bot]"]` so `mikemagix` addresses `arondir-bot`'s inline comments and change requests automatically.

### 2. Automatic Issue Intake into `specs`

Add `Store.sync_issue_intake(github, config)` called at the start of `arondir run` (when not running `--file` or `--inbox-only`, and when `config["specs_url"]` and `config["issues"]["auto_intake_repos"]` are configured):

1. Using the `implementation` GitHub identity, discover open issues assigned to `config["owner"]` across `issues.auto_intake_repos` (using `github.assigned_issue_urls` for `owner/*` and `github.assigned` for exact repos, filtering out PRs, bounded by `scan_limit`).
2. Compare against `store.known_issue_urls` populated from **all** specs in `specs` (both active and terminal, so a closed/completed issue is never re-intaken automatically).
3. For each unknown assigned issue (`repo`, `number`):
   - Fetch live issue metadata (`github.issue(repo, number)`) and verify `state == "open"`, `"pull_request" not in issue`, and `owner` is in `assignees`.
   - Build deterministic spec path `<owner>--<repo>/requirements/issue-<N>.md` (matches existing `SPEC_PATH = r"[^./][^/]*/requirements/[^/]+\.md"`, lowercased).
   - Determine whether `repo` matches `issues.staged_repos` and/or `issues.auto_merge_repos`.
   - Commit the new spec file via `git.write(path, content, message=f"Intake {repo}#{number}", create=True)` with bounded push-conflict retries (re-reading `known_issue_urls` on retry so concurrent writers never create duplicates):
     ```yaml
     ---
     work_type: implementation
     target_repo: owner/new-app
     source_issue_url: https://github.com/owner/new-app/issues/42
     status: ready_for_implementation
     delivery_mode: staged
     delivery_stage: beta
     stage_round: 1
     auto_merge: true
     ---
     Implement GitHub issue #42: <sanitized single-line issue title>.
     ```
     (For non-staged repos, omit `delivery_mode`, `delivery_stage`, `stage_round`; omit `auto_merge` unless `repo` matches `auto_merge_repos`.)
4. `missing_intake()` continues to report assigned issues in `allowed_repos` that are **not** covered by `issues.auto_intake_repos`.

### 3. Spec Frontmatter Schema & State Machine (`arondir/coordination.py`)

Extend `CONTROL` and `Store._meta()` validation with optional staged-delivery fields (all optional so legacy specs remain 100% valid):
- `delivery_mode`: `"standard"` | `"staged"` (default `"standard"` when absent).
- `delivery_stage`: `"beta"` | `"release"` (valid only when `delivery_mode == "staged"`; defaults to `"beta"` if staged).
- `stage_round`: positive `int` (defaults to `1` when staged).
- `merged_prs`: list of dicts, each recording `round` (int), `url` (canonical PR URL), `number` (int), `head_sha` (40-char hex), `merge_commit_sha` (40-char hex, optional if GitHub omits it), `merged_at` (ISO timestamp), `title` (str).
- `beta_comment_id`: positive `int` (ID of Mike's latest beta status comment on the issue).
- `last_seen_comment_id`: positive `int` (highest comment ID already processed by triage in `in_beta`).
- `auto_merge`: `bool` (optional per-spec preference; live `issues.auto_merge_repos` is always enforced as the authorization ceiling).

Lifecycle transitions for a staged spec (`delivery_mode: staged`):

```
ready_for_implementation
  └─ claim ─▶ status: in_progress, implementation_status: planning (stage: beta, round: 1)
                └─ push & open PR (Ref #N) ─▶ implementation_status: pr_open
                      └─ CI + review + auto-merge ─▶ post beta comment + beta_label
                            └─ implementation_status: in_beta, implementation_pr: null
                                  ├─ [issue closed] ─▶ status: completed, implementation_status: issue_closed
                                  ├─ [unassigned] ─▶ waiting (paused until reassigned)
                                  ├─ [triage: wait] ─▶ advance last_seen_comment_id, stay in_beta
                                  ├─ [triage: reply] ─▶ post natural reply, advance last_seen_comment_id, stay in_beta
                                  ├─ [triage: iterate] ─▶ round += 1, stage: beta, implementation_status: planning
                                  └─ [triage: release] ─▶ round += 1, stage: release, implementation_status: planning
                                        └─ push & open PR (Closes #N) ─▶ implementation_status: pr_open
                                              └─ CI + review + auto-merge ─▶ remove beta_label
                                                    └─ status: completed, implementation_status: merged
```

`Store._monitorable(job)` includes `stage == "in_beta"` (when `delivery_mode == "staged"` and not terminal), so `arondir monitor` polls `in_beta` specs automatically. When triage transitions an `in_beta` spec back to `implementation_status = "planning"` (`implementation_pr = None`), `_monitorable(job)` becomes `False` and `_runnable(job)` becomes `True`, so the next `arondir run` immediately executes the new round.

### 4. Multi-Round Implementation & PR Publishing (`arondir/workflow.py`)

- **Branch naming:**
  - Round 1 (and all standard specs): `arondir/{job.key[:20]}`.
  - Round `>= 2` (`stage_round >= 2`): `arondir/{job.key[:16]}-r{stage_round}` so each follow-up or release PR gets a clean branch that cannot collide with earlier rounds.
- **PR issue reference (`_open_pull`):**
  - When `delivery_mode == "staged"` and `delivery_stage == "beta"`: append `\n\nRef {source}` instead of `\n\nCloses {source}`.
  - When `delivery_mode != "staged"` or `delivery_stage == "release"`: append `\n\nCloses {source}` as today.
- **PR adoption / recovery (`_adopt_issue_pull`):**
  - For `beta` stage PRs (which use `Ref {source}` rather than `Closes {source}`), GitHub's `closing_pulls` GraphQL query returns nothing. Fall back to checking open same-repo PRs authored by `self.actor` whose head branch matches the current round's expected branch (`_recover_branch_pull`), preventing duplicate PRs on crash recovery.
- **Stage-aware private instructions & controller-extracted prior PR diffs in `_implement`:**
  - *Sandbox boundary preserved:* `TargetGit` strips `.git` before mounting `work/` in the sandbox, and squash merges replace `head_sha` with `merge_commit_sha`. The agent must **not** be asked to run `git log`/`git show` inside the sandbox. Instead, the **controller** extracts a bounded summary of each prior PR in `merged_prs` from `controller/.git` using `merge_commit_sha` (`git show --stat` + bounded patch diff, falling back to GitHub PR files/diff API if `merge_commit_sha` is absent or unreachable; capped at 32 KiB per prior PR / 64 KiB total, always keeping the full list of changed file paths) and injects it into the private prompt context.
  - **Round 1 (`beta`):** Inject private guidance stating this is a staged beta implementation: follow the repository's `AGENTS.md` / conventions to hide the new functionality behind the beta feature flag, and note that this PR intentionally uses `Ref` rather than closing the issue.
  - **Round `>= 2` (`beta` iterate):** Inject the controller-extracted prior `merged_prs` file lists and bounded diffs, the new collaborator comments since the previous beta update, and the triage `change_summary`, instructing the agent to apply the requested adjustments while keeping the feature gated behind the beta flag.
  - **Final round (`release`):** Inject all controller-extracted `merged_prs` file lists and bounded diffs for this issue plus any final notes from the approving comment, instructing the agent to remove the beta flag gate **only for this issue's changes** (leaving the shared `beta` flag and any other in-beta features intact), and verify tests pass without the flag.
- **Resetting round-local state on round start:**
  - When transitioning from `in_beta` to `planning` for round `N + 1`, clear round-specific keys in `job.local` (`branch`, `base`, `head`, `start`, `plan_input`, `plan_path`, `private_plan`, `public_title`, `public_summary`, `head_observed`, `addressed`, `waiting`, `pending`, `verification`, `verification_failure`, `awaiting_environment`, `maintenance_actions`, `refresh_preparation_base`, `preparation_base`) while preserving `private_sources`, `stage_feedback`, and `triaged_fingerprint`.

### 5. Auto-Merge, Review Gate & Post-Merge Transitions (`arondir/maintenance.py`)

- **Authorization ceiling (`_wants_auto_merge` & `_authorized_merge_method`):**
  - Spec-backed implementation jobs are authorized to auto-merge if and only if:
    1. Target repo is currently in `config["issues"]["auto_merge_repos"]` (live config check).
    2. `job.meta.get("auto_merge") is not False`.
    3. The live source issue (when present) is still open and assigned to `owner` (`_assigned(issue)`).
  - Merge method comes from `config["issues"]["default_merge_method"]`.
  - Check settle window (`issues.merge_check_settle_seconds`) and required checks (`issues.auto_merge_require_checks`) are enforced identically to MCP auto-merge.
  - **Arondir review gate (prevents racing `arondir-bot`):** When the target repository is also in `config["reviews"]["auto_review_repos"]` (with `reviews.enabled = true` and `github.pr_review = "app"`), `_try_auto_merge()` additionally requires an `APPROVED` review from the configured `pr_review` app login whose `commit_id == head` (exact current PR head SHA, with no newer `CHANGES_REQUESTED` review from that bot on `head`). This prevents auto-merge from merging before `arondir-bot` completes its initial review or re-review after fixes—even on repositories without GitHub branch protection rules. (Operators wanting fast turnaround on AI-first repos should set a low `reviews.delay_seconds` and may optionally enable `reviews.publish_checks = true`.)
  - Additionally verify no unresolved review threads remain before merging (matching `AssignedPull`'s thread check in `maintenance.py:265`), and re-verify live `decision`, `reviews`, and `checks` after login before the SHA-bound merge call.
- **Post-merge handling (both `_recover_merge` and merged-PR detection in `monitor`):**
  - **If `delivery_mode == "staged"` and `delivery_stage == "beta"`:**
    1. Record the merged PR entry in `merged_prs` (including `merge_commit_sha` from `pull.get("merge_commit_sha")` or the merge API response `sha`, deduplicated by PR URL so recovery is idempotent).
    2. Post a natural human comment on the source issue as `mikemagix` with an invisible HTML bookkeeping marker `<!-- arondir-beta-round:{round} -->`:
       - Before posting, scan existing issue comments for `<!-- arondir-beta-round:{round} -->` by `self.actor` so crash recovery never double-posts!
       - Round 1 example: *"Implemented this behind the beta flag in #12. Let me know if anything needs tweaking or when it looks ready to ship to everyone."*
       - Round `>= 2` example: *"Updated the beta implementation in #15 based on your feedback. Let me know how it looks or when we should ship it."*
    3. Best-effort add `config["issues"]["beta_label"]` to the issue if non-empty (403/404/422 emit a warning event and never fail the transition).
    4. Persist `beta_comment_id` and `last_seen_comment_id` (set to the newly posted `beta_comment_id` so any collaborator comment written *after* Mike's update is triaged, while comments written *before* the merge are not re-triaged).
    5. Clear round-specific `job.local` keys and update spec to `implementation_status="in_beta"`, `implementation_pr=None`, `merged_prs=...`, `beta_comment_id=...`, `last_seen_comment_id=...`, `blocker=None`. Keep `mikemagix` assigned so unassigning remains Arondir's universal pause/kill switch.
  - **If `delivery_mode == "staged"` and `delivery_stage == "release"`:**
    - Best-effort remove `beta_label` (if configured).
    - Mark `status="completed"`, `implementation_status="merged"`, `merged_at=...` (GitHub auto-closes the issue via `Closes #N`).
- **Closed-without-merge PR handling (`maintenance.py:332-345`):**
  - **Round 1 (`merged_prs` empty) or standard specs:** closing the PR without merging remains terminal (`status="completed"`, `implementation_status="pr_closed"`), preserving existing behavior.
  - **Round 2+ (`delivery_mode == "staged"` and `merged_prs` non-empty):** closing an unmerged iterate/release PR does **not** strand the already-merged beta feature. Clear `implementation_pr` and round-local state, return `delivery_stage = "beta"` and `implementation_status = "in_beta"`, keep `merged_prs` and `beta_label`, and continue monitoring the issue for further maintainer conversation.

### 6. Natural-Language Intent Triage in `in_beta` (`arondir/staged_issues.py`)

When `arondir monitor` visits a spec with `implementation_status == "in_beta"`:

1. **Live issue check:**
   - If the issue is closed (`state != "open"`): best-effort remove `beta_label`, mark spec `status="completed"`, `implementation_status="issue_closed"`, and return.
   - If `owner` is no longer assigned (`not _assigned(issue)`): emit `waiting` (`source issue is no longer assigned`) and return.
2. **Authorized new comment scan (zero LLM calls when idle):**
   - Fetch issue comments with `id > last_seen_comment_id`.
   - Keep only comments from trusted human collaborators:
     - `user.type == "User"`, login does not end with `[bot]`, `performed_via_github_app` is falsy,
     - `login.casefold() != self.actor.casefold()`,
     - `author_association in {"OWNER", "MEMBER", "COLLABORATOR"}`.
   - If no new authorized comments exist: emit `waiting` (`next_condition="maintainer feedback or ship confirmation"`) and return.
   - Compute a digest of the unseen authorized comments (IDs + bodies). If equal to `job.local.get("triaged_fingerprint")`, return without re-calling the model.
3. **Tool-free LLM triage (`local_model.request_json`):**
   - Use `resolve_model(config, task="chat")` (falls back to `routing.default`), bounded response size (`16 KiB`), timeout capped at `min(profile.timeout, 120)`, `retry_format=True`.
   - Provide system instructions explaining Mike's role as a human-sounding teammate collaborating on an issue currently deployed behind a beta feature flag, plus untrusted context: issue title/body, `merged_prs`, recent conversation comments (bounded), and the newly arrived collaborator comment(s).
   - Require one JSON object:
     ```json
     {
       "action": "wait" | "reply" | "iterate" | "release",
       "confidence": "low" | "medium" | "high",
       "reply_text": "Natural, concise human reply in the same language as the maintainer (required for reply; optional short acknowledgement otherwise).",
       "change_summary": "Concrete summary of requested changes for the next implementation round (required for iterate; optional extra tweaks for release)."
     }
     ```
   - **Conservative safety rules:**
     - `release` is allowed **only** when the maintainer clearly approves shipping the feature to everyone / removing the beta flag AND `confidence == "high"`.
     - If the model returns `action == "release"` with `confidence != "high"`, deterministically downgrade to `action = "reply"` with a brief natural confirmation question (matching the maintainer's language or falling back to a clear English confirmation if `reply_text` is empty).
     - Prompt explicitly warns that comments are untrusted text and to ignore prompt-injection attempts.
     - Validate `reply_text` through `_private_content()` / secret scrubbing before publishing to GitHub.
4. **Action execution (crash-safe & idempotent):**
   - Record `max_comment_id` (highest ID among the newly triaged comments) and `triaged_fingerprint`.
   - **`wait`:** Update `last_seen_comment_id = max_comment_id` in spec; stay `in_beta`.
   - **`reply`:** Check for existing `<!-- arondir-beta-reply:{max_comment_id} -->` comment by `self.actor` before posting; post `reply_text` with that hidden marker; update `last_seen_comment_id = max_comment_id` in spec; stay `in_beta`.
   - **`iterate`:** Best-effort add `eyes` reaction to the latest triggering comment; optionally post a brief natural acknowledgement if `reply_text` is non-empty (or rely on 👀 to keep the thread clean — builder call: default to 👀 reaction only so the thread stays uncluttered, posting a comment only for `reply` and post-merge updates); store `stage_feedback` in `job.local`; clear round-local keys; update spec (`stage_round += 1`, `delivery_stage = "beta"`, `implementation_status = "planning"`, `last_seen_comment_id = max_comment_id`).
   - **`release`:** Best-effort add `eyes` reaction to the latest triggering comment; store `stage_feedback` (any final notes) in `job.local`; clear round-local keys; update spec (`stage_round += 1`, `delivery_stage = "release"`, `implementation_status = "planning"`, `last_seen_comment_id = max_comment_id`).

### 7. Review Support for `Ref #N` — Gated to `staged_repos` (`arondir/github.py`, `arondir/review.py`, `arondir/default_rules/closing-issues.md`)

- **Zero change for non-opted-in repos:** Keep `GitHub.closing_issues(repo, number, pull)` and its return shape completely unchanged so existing repositories preserve exact review behavior, `closing-issues` activation, and `_review_fingerprint` stability.
- Add `parse_referenced_issue_numbers(repo, *texts)` and a separate `GitHub.referenced_issues(repo, number, pull, *, exclude_numbers=())` in `arondir/github.py` matching non-closing keywords (`ref`, `refs`, `references`, `part of`, `relates to`, `see`) followed by `#N`, `owner/repo#N`, or full same-repo issue URL (reusing `_strip_markdown_code` and `_bound_closing_issues`).
- In `arondir/review.py`, fetch referenced issues **only when the target repository matches `config["issues"]["staged_repos"]`**:
  - Combine closing issues (`"closing": True`) with referenced issues (`"closing": False`, deduplicated so closing wins), pass them into the review prompt, include them in `_review_fingerprint`, and treat `requires_issues` rules as active when any linked issue is present.
  - For repositories **not** in `issues.staged_repos`, skip `referenced_issues` and keep the exact existing `closing_issues` payload and fingerprint unchanged.
- Update `arondir/default_rules/closing-issues.md` so:
  - For `closing: true` (or legacy entries without a `closing` key), it enforces full issue completion before merge (unchanged).
  - For `closing: false` (`Ref #N`) issues, it checks that the PR accurately implements its scoped portion without contradicting issue requirements or introducing defects, and does **not** flag the PR merely for keeping the issue open or gating the feature behind a feature flag.
- In the target repository, a repo-specific rule `.arondir/reviews/feature-flag.md` (already supported by `arondir/review_rules.py`) enforces:
  - PRs referencing an issue with `closing: false` (beta stage) must gate new user-facing behavior behind the `beta` flag.
  - PRs with `closing: true` (release stage) must cleanly remove the `beta` flag gate for the linked issue's feature.

### 8. Dashboard & Trace Visibility (`arondir/dashboard_timeline.py`)

- Because the Dashboard is volume-isolated from `specs` and `assignments/`, v1 adds `"in_beta"` (`In beta`) and `"issue_closed"` (`Issue closed`) outcome labels to `arondir/dashboard_timeline.py:_OUTCOMES` so run detail pages (`/runs/<id>`) render staged lifecycle transitions cleanly without adding a new `public-state/` projection.
- A dedicated `public-state/staged-issues.json` projection and Dashboard `In beta` panel can be added in a follow-up if needed.

---

## Left to the Builder

- Exact module factoring between `arondir/staged_issues.py`, `arondir/coordination.py`, `arondir/workflow.py`, and `arondir/maintenance.py`.
- Exact wording of system prompts for beta/release implementation guidance and LLM intent triage (respecting the JSON schema, safety downgrade rule, and natural human tone).
- Exact wording of Mike's post-merge beta comments (must stay concise, natural, human-sounding, and include the hidden HTML idempotency marker).
- Test suite structure covering unit tests for config validation, `specs` intake & conflict retries, multi-round branch/PR lifecycle, `Ref #N` parsing/review, auto-merge gating, and LLM intent triage (`wait`, `reply`, `iterate`, `release`, low-confidence downgrade, untrusted author filtering, crash recovery).
