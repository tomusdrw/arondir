# Arondir

Arondir is a self-hosted developer that accepts an externally prepared implementation or PR review assignment and carries it through the PR lifecycle. An operator can tell what it did, what evidence it checked, and what decision or event it is waiting for. The existing Codex spec writer continues to discover work and settle product requirements. All model-assisted work inside Arondir uses the operator's local model.

## Approaches

The agreed approach is a separate project with a private GitHub specs repository as the primary interface. This preserves the existing spec writer and lets Arondir consume work already in flight. A file-only CLI would be easier to try but would leave claims and handoffs to the caller. A manual file therefore becomes a second input to the same worker. Combining Arondir with Sadoc would reuse parts of its pipeline, but dependency selection, upgrade policy and implementation assignments have different lifecycles. Defer extracting a common library until both programs exercise the same code. Direct issue intake is a future input.

## Operator interface

Ship a Python CLI for Linux. The proposed commands are:

- `arondir run` fetches the coordination branch, resumes the oldest actionable owned implementation or review, or claims one ready assignment. It handles at most one assignment per invocation.
- `arondir run <file>` accepts Markdown with the same frontmatter and body. Manual implementation needs a target repository and requirements. An issue link is optional. Manual review needs a target PR and explicit review scope. Store the original privately under Arondir's data directory and track transitions locally. Repeating the same assignment resumes it. Report an identity conflict when a second input refers to work already owned through another source.
- `arondir monitor` reconciles eligible open implementation PRs and review follow-ups from both sources. Each invocation is bounded. A systemd user timer can invoke these commands independently.
- Show the assignment, stage, branch or review head, PR or review URL, verification results, and next condition in the run report. A quiet queue is a successful run.

Configuration supplies the specs repository and branch, stable owner, allowed target repositories or owners, local endpoint and model identifier, workspace directory, timeouts and verification budgets. The sample configuration uses placeholders. Keep private repository names, user identities and machine-specific exceptions out of public examples and messages.

## Coordination and recovery

Discover only top-level project directories containing `requirements/*.md` on the configured remote branch. Read Markdown with YAML frontmatter. Preserve unknown fields, user-written content, and other specs on updates. Validate repository identities, supported work type, source URLs, and live assignment. A missing work type means implementation. Surface malformed input with the path and reason. Mark an otherwise claimable unknown type blocked. For a stale assignment, leave cleanup to intake and continue seeking eligible work. Report eligible assigned issues missing an intake record when checking an empty queue. This reconciliation is read-only.

A claim changes `status: ready_for_implementation` to `in_progress`, adds `claimed_by` and UTC `claimed_at`, and sets `implementation_status` to `planning` or `reviewing`. The successful normal push to the coordination branch establishes ownership. On contention fetch again, recheck the old state and reapply only a still-valid transition. Begin target work after the claim lands. Respect other owners. Recognize the exported legacy literal owner for the migrated identity and normalize it on a material write.

The Git spec is authoritative for queued work. A private local record also holds the branch, checkout, verification evidence and pending external actions. For manual work it holds the full lifecycle. Key issue and review jobs by source identity, including the review request when applicable. For unlinked manual jobs use the canonical file path and store the input digest, so edits to an active assignment surface for reconciliation. A host lock serializes mutating commands. Deploy one active controller per stable owner. At cutover, the operator retires the old implementer and maintenance schedules for that owner while leaving the writer running.

Persist intent before an external action. On restart inspect the actual remote branch, PR, comment or review before retrying. Compare expected owner and state on every coordination write. Recover existing work after partial success, including a PR that opened just before the controller stopped. Timestamp-only polling should produce no commits or public comments. Retain incomplete workspaces for recovery.

For linked manual work, consult the coordination branch before starting. If the same active assignment exists there, point the operator to that record and let the queue claim or resume it. If coordination is unavailable, defer linked manual work. If intake later creates a spec for a running manual job, adopt the matching remote record only after a successful claim, transferring the existing branch, PR or review evidence. A competing owner stops local publication. Unlinked manual implementation can proceed independently.

A manual review file may explicitly request publication of a formal verdict even without a GitHub review request. In that case the local assignment is the authority and an explicit withdrawal in the manual file ends the assignment. Otherwise require a live GitHub request or a direct review request in a PR thread before publishing. GitHub eligibility, head verification and self-review checks apply to both.

## Implementation

1. Read the complete requirements, issue and linked context. Recheck continued issue assignments against live state. If a product decision is missing, persist one actionable blocker, ask once on the source thread where available, then wait for new evidence. Show manual-only questions in the report.
2. Start from the target's current default branch in an isolated checkout. Have OpenCode inspect repository conventions and write a concrete implementation plan under `docs/plans/`. Keep private coordination details out of any published files. Persist `implementing`, implement the scoped change, run relevant repository checks, and make a final pass against the acceptance examples.
3. The controller checks the branch, diff and verification evidence before it pushes and opens or reuses a PR. Record its canonical URL as `implementation_pr` and set `implementation_status: pr_open`. Describe the public problem, solution and checks using target-repository context.
4. Maintenance reconciles conflicts with the current base on the existing branch, inspects failed CI logs, repairs attributable failures, and addresses actionable review feedback. Verify each repair before pushing and recheck the remote head. Deduplicate transient reruns and thread replies. Report merge-ready when checks and review requirements are met. Merging remains an operator action. Observe merge as `completed/merged` with GitHub's timestamp. A closed unmerged PR becomes blocked.

## Requested reviews

Read the assignment, current request, complete diff, surrounding code, prior threads and check results. Confirm reviewer identity, PR state and full head SHA. Review a disposable checkout. If the head moves, refresh the assignment against the full current diff and persist its head before reviewing. Ask for clarification if the new diff materially changes the assignment. Bind the submission to the verified commit and check head and eligibility again immediately beforehand.

Publish localized findings inline and summarize the decision. Approve when the evidence supports approval, request changes for verified blocking defects, and use comment-only when that fulfills the request. Save GitHub's review URL, outcome, reviewed SHA and time, preserving previous rounds in review history. Approval or an explicitly terminal comment completes the assignment. Changes requested stays `in_progress/review_followup` keyed by `source_pr_url`. Resume on material changes to the head, threads, request or CI. Reconcile legacy `reviewed` or `blocked` records with a changes-requested outcome. A withdrawn request or closed or merged PR completes as `review_not_needed` with the reason. A permission or self-review blocker stays visible. Review assignments grant no authority to push to the contributor's branch.

## Execution boundary

Use a Python controller for Git and authenticated GitHub operations, and OpenCode as the first harness. Launch a private, non-interactive OpenCode process with an explicit local model and machine-readable output per stage. Pass only the assignment and relevant public/source context. Make stage outputs explicit (plan, changed files, actual check results, or proposed review findings). The controller inspects exit status, actual Git state, and command evidence before advancing. A model's statement that a test passed is insufficient. An unavailable endpoint, timeout or malformed result must leave a recoverable state.

Run the harness and repository-controlled commands in a disposable sandbox with scoped workspace access, an isolated home, a trusted harness configuration and no host credentials, SSH agent, host sockets or writable host Git configuration. Restrict model traffic to the configured local endpoint. Separate dependency setup from credentialed Git operations. Treat repository files, plugins, hooks, tests, CI logs and PR comments as untrusted input. Use a controller-owned Git checkout or equivalent clean Git metadata for publication. Validate outbound destinations and public content before submission. Derive public summaries from publishable target evidence. Keep private input, local paths and coordination metadata out of GitHub content and target commits.

## Delivery and acceptance

First deliver a vertical slice using the existing Git assignment format and a manual file. Take one implementation through claim, planning, isolated edits, observed tests, and PR creation. Interrupt immediately after PR creation and demonstrate that a second invocation records the existing PR. Then exercise maintenance with a failing check or reviewer request on the same branch. Follow with requested reviews and review follow-up.

Use temporary Git remotes and controlled GitHub and harness fixtures for repeatable tests. Include competing claims, a concurrent writer editing the spec, legacy records, an endpoint failure, a changed review head, manual resumption, and repeated unchanged maintenance runs. A final operator-configured smoke run should exercise a real local model against a designated disposable repository. Initial rollout is explicit and leaves live schedules under operator control.

Untracked PR babysitting, dependency discovery, journal generation and general GitHub inbox handling sit outside the explicit-assignment model. Builder choices include the internal module layout, YAML library and local record format.
