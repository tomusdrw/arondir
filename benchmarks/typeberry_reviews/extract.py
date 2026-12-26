#!/usr/bin/env python3
"""Build a leak-free pre-review benchmark dataset from cached FluffyLabs/typeberry PR reviews."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

REPO = "FluffyLabs/typeberry"
DEFAULT_SEED_REPO = "/home/tomusdrw/Work/typeberry"
BOTS = {
    "coderabbitai",
    "coderabbitai[bot]",
    "fluffylabs-bot",
    "github-actions",
    "dependabot",
    "renovate",
    "codecov",
    "vercel",
    "arondir",
    "copilot-pull-request-reviewer",
    "claude",
    "gemini-code-assist",
    "fluffylabs-arondir",
    "typeberry-bot",
    "netlify",
    "mikemagix",
}

POSITIVE_PRS = [746, 682, 809, 911, 923, 865, 836, 929, 1027, 833, 935, 928, 884, 917, 916]
CLEAN_CONTROLS = [895, 936, 958]

# Curated ground-truth metadata keyed by (pr_number, 1-based index within round-1 threads)
# or (pr_number, "review:<reviewer>") for review-body-level items.
# Entries mapped to None are retracted/false-alarm comments or pure noise excluded from scoring.
CURATED_ITEMS: dict[tuple[int, int | str], dict | None] = {
    # PR #746 — Fix gas limit calculations in accumulate (overflow & helper reuse)
    (746, 1): {
        "category": "defect",
        "severity_hint": "blocking",
        "summary": "Check for U64 overflow when summing gas limits and consider reusing an existing helper such as sumU64.",
    },
    (746, 2): {
        "category": "defect",
        "severity_hint": "blocking",
        "summary": "Handle potential U64 integer overflow in the gas limit calculation here.",
    },
    (746, 3): {
        "category": "defect",
        "severity_hint": "blocking",
        "summary": "Handle potential U64 integer overflow in this gas accumulation path as well.",
    },
    # PR #682 — Update accumulation to 0.7.2 (data structure API, docs, GP specs, readonly)
    (682, 1): {
        "category": "defect",
        "severity_hint": "advisory",
        "summary": "Clarify whether ArrayView.subview permits shifting outside parent view bounds or must constrain strictly within parent bounds.",
    },
    (682, 2): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Consider whether (start, length) is clearer than (start, end) or offering a separate fromTo helper.",
    },
    (682, 3): {
        "category": "tests",
        "severity_hint": "advisory",
        "summary": "Simplify test version skipping using destructuring: const [itPre071, itPost071] = ... ? [it.skip, it] : [it, it.skip].",
    },
    (682, 4): {
        "category": "spec_traceability",
        "severity_hint": "advisory",
        "summary": "Fix the Gray Paper encoding doc comment to reference E(↕i) for the accumulate fetch case.",
    },
    (682, 5): {
        "category": "spec_traceability",
        "severity_hint": "advisory",
        "summary": "Fix the Gray Paper encoding doc comment to reference E(i[omega_11]).",
    },
    (682, 6): {
        "category": "spec_traceability",
        "severity_hint": "advisory",
        "summary": "Add documentation explaining the purpose of the ArrayView structure.",
    },
    (682, 7): {
        "category": "types_codestyle",
        "severity_hint": "advisory",
        "summary": "Mark ArrayView's source field as readonly T[] to communicate immutability.",
    },
    (682, 8): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Include the invalid start and end values in the ArrayView bounds error message.",
    },
    (682, 9): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Include the actual index and length values in the index-out-of-bounds error message.",
    },
    (682, 10): {
        "category": "spec_traceability",
        "severity_hint": "advisory",
        "summary": "Mark older fetch methods (oneOperand, allOperands, oneTransfer, etc.) with a Pre-0.7.1 comment so they can be removed later.",
    },
    (682, 11): None,  # Retracted by reviewer ("Ah, okay. I can see now that transfers is going to be empty...")
    (682, 12): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Throw a clear descriptive error including the invalid kind value when decoding TransferOrOperand fails.",
    },
    (682, 13): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Avoid ambiguous terms like 'legacy' and name version-gated paths explicitly (e.g. pre067, pre070, pre071).",
    },
    # PR #809 — Deleted 0.6.7 compatibility (completeness, test assertions, workflow naming)
    (809, "review:mateuszsikora"): {
        "category": "defect",
        "severity_hint": "blocking",
        "summary": "Search the repository for remaining Compatibility.isLessThan(GpVersion.V0_7_0) references that were missed when removing 0.6.7 compatibility.",
        "path": None,
        "line": None,
    },
    (809, 1): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Rename the workflow file from 0.6.7 to 0.7.0 to match the updated test vectors.",
        "path": ".github/workflows/vectors-w3f-davxy-067.yml",
        "line": 1,
    },
    (809, 2): {
        "category": "tests",
        "severity_hint": "advisory",
        "summary": "Provide a replacement test case instead of deleting statistics test coverage.",
    },
    (809, 3): {
        "category": "tests",
        "severity_hint": "blocking",
        "summary": "Do not remove assertions from a test without replacing or skipping it, otherwise the test becomes vacuous.",
    },
    # PR #911 — Basic tickets distribution (config bug, hex equality, log levels, scope/unused protocol)
    (911, 1): {
        "category": "perf_allocations",
        "severity_hint": "advisory",
        "summary": "Use ticket.signature.isEqualTo instead of converting signatures to hex strings for comparison.",
    },
    (911, 2): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Use trace log level instead of a higher level for per-peer outgoing ticket messages.",
    },
    (911, 3): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Use trace log level for every incoming ticket received over the network.",
    },
    (911, 4): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Log at info level when a ticket is actually added to pendingTickets rather than logging every network packet.",
    },
    (911, 5): {
        "category": "defect",
        "severity_hint": "blocking",
        "summary": "Read the networking port directly from config instead of listening on threadComms, and add a threaded e2e test.",
    },
    (911, 6): {
        "category": "scope_yagni",
        "severity_hint": "advisory",
        "summary": "Remove unnecessary re-export from block-authorship protocol.ts.",
    },
    (911, 7): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Remove ticket-distribution messages from the main-thread protocol if they are only exchanged between authorship and networking.",
    },
    (911, 8): {
        "category": "scope_yagni",
        "severity_hint": "advisory",
        "summary": "Remove unnecessary entry from jam-network protocol.ts.",
    },
    # PR #923 — Add tickets mode to block generator (architecture, loop simplification, duplication, protocol)
    (923, 1): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Remove non-actionable warning caused by normal async ordering that operators cannot fix.",
    },
    (923, 2): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Rename setOnTicketReceived to setTicketValidator (with Accept/Deny default) or split TicketQueue/TicketPool out of the networking task.",
    },
    (923, 3): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Move ticket handling responsibilities from generator.ts into a dedicated TicketQueue/TicketPool abstraction.",
    },
    (923, 4): {
        "category": "alternatives",
        "severity_hint": "advisory",
        "summary": "Invert the convoluted winning-ticket loop: precompute payloads for attempts and build a Map<ticket.id, {key, payload}> to intersect with sealingKeySeries.tickets.",
    },
    (923, 5): {
        "category": "duplication",
        "severity_hint": "advisory",
        "summary": "Aggregate duplicated ticket payload creation logic into a single shared helper.",
    },
    (923, 6): {
        "category": "scope_yagni",
        "severity_hint": "advisory",
        "summary": "Remove the slow fallback path because slots can always be precomputed at startup.",
    },
    (923, 7): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Extract the ticket pool state maps and associated functions into a dedicated file, class, and unit tests.",
    },
    (923, 8): {
        "category": "alternatives",
        "severity_hint": "advisory",
        "summary": "Simplify inter-worker protocol to one-way announcements where authorship owns the ticket pool instead of request/response.",
    },
    (923, 9): {
        "category": "alternatives",
        "severity_hint": "advisory",
        "summary": "Remove the redundant validator in jam-network if it accepts ticket pool state owned by authorship.",
    },
    # PR #865 — Add fast forward mode to block authorship (duplicate verify, abstraction leak)
    (865, 1): {
        "category": "perf_allocations",
        "severity_hint": "advisory",
        "summary": "Avoid verifying the TLS/networking certificate twice during setup.",
    },
    (865, 2): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Make StreamId itself unique across peers and keep low-level quic IDs internal instead of exposing multiple stream identifier types.",
    },
    (865, 3): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Use a unique stream identifier at the stream-manager layer rather than composing another composite key again.",
    },
    # PR #836 — Add option to run accumulation sequentially (closing issue #804, scope/CLI surface)
    (836, 1): {
        "category": "scope_yagni",
        "severity_hint": "advisory",
        "summary": "Do not expose the debugging-only sequential accumulation flag on the main node CLI; limit it to the test runner (or config in a separate task).",
    },
    (836, 2): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Add a help command/usage output for test-runner now that it has multiple CLI options.",
    },
    # PR #929 — Add exportSegment refine HC (helper reuse, readonly, error context, encapsulation)
    (929, 1): {
        "category": "duplication",
        "severity_hint": "advisory",
        "summary": "Use the existing Bytes.fill helper in refine.test.ts instead of manually constructing repeated segment bytes.",
    },
    (929, 2): {
        "category": "types_codestyle",
        "severity_hint": "advisory",
        "summary": "Mark exportedSegments field as readonly.",
    },
    (929, 3): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Include exportOffset and exportedSegments.length in the maximum exported segments error message.",
    },
    (929, 4): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Add getExportedSegments to the RefineExternalities interface instead of exporting the internal implementation class.",
    },
    # PR #1027 — Implement exportsRoot calculation and tests (duplication, GC overhead, param order)
    (1027, 1): {
        "category": "duplication",
        "severity_hint": "advisory",
        "summary": "Unify with existing N function in binary-merkleization (e.g. a shared jam/merkleization package) and avoid heavy GC allocations.",
    },
    (1027, 2): {
        "category": "types_codestyle",
        "severity_hint": "advisory",
        "summary": "Reorder the newly added parameter to be the first parameter in in-core.ts.",
    },
    # PR #833 — Add/export method to retrieve all state entries (encapsulation, zero-allocation iteration)
    (833, 1): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Keep raw dictionary accessor private rather than exporting internal state representation.",
    },
    (833, 2): {
        "category": "perf_allocations",
        "severity_hint": "advisory",
        "summary": "Avoid unnecessary Array.from conversion and {key, value} wrapper objects; expose standard iterator/tuple entries directly.",
    },
    # PR #935 — Add Machine HostCall (collection choice, factory abstraction)
    (935, 1): {
        "category": "alternatives",
        "severity_hint": "advisory",
        "summary": "Consider SortedArray<[MachineId, IPvmInterpreter]> with binary search to find the minimal free machine ID.",
    },
    (935, 2): {
        "category": "architecture",
        "severity_hint": "advisory",
        "summary": "Use the configured PVM backend factory instead of instantiating Interpreter directly.",
    },
    # PR #928 — Add historical lookup refine HC (real in-memory test double, GP links)
    (928, 1): {
        "category": "tests",
        "severity_hint": "advisory",
        "summary": "Use InMemoryState instead of mocking state in refine.test.ts.",
    },
    (928, 2): {
        "category": "spec_traceability",
        "severity_hint": "advisory",
        "summary": "Add Gray Paper reference links for the historical lookup implementation.",
    },
    # PR #884 — Network sync fixes (naming, tryAs* convention)
    (884, 1): {
        "category": "logging_naming",
        "severity_hint": "advisory",
        "summary": "Name the parameter streamId instead of ambiguous id.",
    },
    (884, 2): {
        "category": "types_codestyle",
        "severity_hint": "advisory",
        "summary": "Do not put parsing/slicing/validation logic inside a tryAs* function; rename to parseStreamId or use a lightweight asStreamId constructor.",
    },
    # PR #917 — Log when validator creates blocks (debug console.log, opaque Epoch type, loop clarity)
    (917, 1): {
        "category": "scope_yagni",
        "severity_hint": "advisory",
        "summary": "Remove leftover console.log(lastTimeSlot, timeSlot) debug statement.",
    },
    (917, 2): {
        "category": "types_codestyle",
        "severity_hint": "advisory",
        "summary": "Use the opaque Epoch type instead of raw number for the epoch parameter in logEpochBlockCreation.",
    },
    (917, 3): {
        "category": "types_codestyle",
        "severity_hint": "advisory",
        "summary": "Iterate directly from epochStart to epochEnd rather than computing slot inside the loop.",
    },
    # PR #916 — Ticket distribution - e2e test (chainSpec reuse, temp dirs, hardcoded timeout)
    (916, 1): {
        "category": "duplication",
        "severity_hint": "advisory",
        "summary": "Read the constant from chainSpec instead of hardcoding it in the e2e test.",
    },
    (916, 2): {
        "category": "tests",
        "severity_hint": "advisory",
        "summary": "Nest all node database directories under a single parent temporary folder cleaned up once at the end.",
    },
    (916, 3): {
        "category": "tests",
        "severity_hint": "advisory",
        "summary": "Avoid hardcoding the timeout duration inside the e2e test; derive it from the test timeout or omit it.",
    },
}


def _fetch_issue(repo: str, number: int) -> dict | None:
    proc = subprocess.run(
        ["gh", "issue", "view", str(number), "-R", repo, "--json", "number,url,title,body,state,updatedAt,labels,comments"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    raw = json.loads(proc.stdout)
    return {
        "number": raw["number"],
        "url": raw["url"],
        "title": raw["title"],
        "body": raw.get("body") or "",
        "state": raw.get("state") or "OPEN",
        "updated_at": raw.get("updatedAt") or "",
        "labels": [label["name"] for label in (raw.get("labels") or [])],
        "comments": [
            {
                "id": c.get("id", ""),
                "author": (c.get("author") or {}).get("login", ""),
                "body": c.get("body") or "",
                "created_at": c.get("createdAt") or "",
            }
            for c in (raw.get("comments") or [])
        ],
    }


def _compute_corpus_stats(raw: dict) -> dict:
    prs = raw["prs"]
    threads = raw["human_threads"]
    bodies = raw["human_review_bodies"]

    rev_states = Counter()
    human_pr_set = {t["pr"] for t in threads}
    cr_on_human_prs = 0
    total_human_on_cr = 0
    total_cr_on_cr = 0
    overlap_same_file = 0
    overlap_near_10 = 0
    bot_threads = Counter()

    for pr in prs:
        pa = (pr.get("author") or {}).get("login") or ""
        for r in (pr.get("reviews") or {}).get("nodes") or []:
            a = r.get("author") or {}
            login = a.get("login") or ""
            if login in BOTS or a.get("__typename") == "Bot" or login.endswith("[bot]") or login == pa:
                continue
            rev_states[r["state"]] += 1

        cr_ths = []
        for th in (pr.get("reviewThreads") or {}).get("nodes") or []:
            cs = (th.get("comments") or {}).get("nodes") or []
            if not cs:
                continue
            a = cs[0].get("author") or {}
            login = a.get("login") or ""
            if login in BOTS or a.get("__typename") == "Bot" or login.endswith("[bot]"):
                bot_threads[login] += 1
            if login == "coderabbitai":
                cr_ths.append({
                    "path": th.get("path"),
                    "line": th.get("line") or th.get("originalLine") or 0,
                })
        if pr["number"] in human_pr_set and cr_ths:
            cr_on_human_prs += 1
            h_ths = [t for t in threads if t["pr"] == pr["number"]]
            total_human_on_cr += len(h_ths)
            total_cr_on_cr += len(cr_ths)
            for ht in h_ths:
                same_f = [c for c in cr_ths if c["path"] == ht["path"]]
                if same_f:
                    overlap_same_file += 1
                    hl = ht["line"] or 0
                    if any(abs((c["line"] or 0) - hl) <= 10 for c in same_f):
                        overlap_near_10 += 1

    lengths = sorted(len(t["body"] or "") for t in threads)
    has_suggestion = sum("```suggestion" in (t["body"] or "") for t in threads)

    return {
        "repo": REPO,
        "total_prs": len(prs),
        "date_range": {
            "oldest": min(p["createdAt"][:10] for p in prs),
            "newest": max(p["createdAt"][:10] for p in prs),
        },
        "human_inline_threads": len(threads),
        "prs_with_human_inline_threads": len(human_pr_set),
        "human_review_bodies": len(bodies),
        "prs_with_human_review_bodies": len({b["pr"] for b in bodies}),
        "top_human_reviewers": dict(Counter(t["reviewer"] for t in threads).most_common()),
        "bot_thread_starters": dict(bot_threads.most_common()),
        "human_review_states": dict(rev_states),
        "suggestion_block_count": has_suggestion,
        "suggestion_block_pct": round(100 * has_suggestion / max(1, len(threads)), 1),
        "comment_length_chars": {
            "p25": lengths[len(lengths) // 4],
            "median": lengths[len(lengths) // 2],
            "p75": lengths[3 * len(lengths) // 4],
            "p90": lengths[9 * len(lengths) // 10],
        },
        "resolved_pct": round(100 * sum(bool(t["isResolved"]) for t in threads) / max(1, len(threads)), 1),
        "outdated_pct": round(100 * sum(bool(t["isOutdated"]) for t in threads) / max(1, len(threads)), 1),
        "orig_equals_head_pct": round(
            100 * sum(t["original_commit"] == t["head_sha"] for t in threads) / max(1, len(threads)), 1
        ),
        "coderabbit_overlap": {
            "shared_prs": cr_on_human_prs,
            "human_threads_on_shared_prs": total_human_on_cr,
            "coderabbit_threads_on_shared_prs": total_cr_on_cr,
            "same_file_count": overlap_same_file,
            "same_file_pct": round(100 * overlap_same_file / max(1, total_human_on_cr), 1),
            "within_10_lines_count": overlap_near_10,
            "within_10_lines_pct": round(100 * overlap_near_10 / max(1, total_human_on_cr), 1),
        },
    }


def _is_actionable(thread: dict) -> bool:
    if thread.get("isOutdated"):
        return True
    keywords = ("fix", "done", "remov", "renam", "chang", "applied", "added", "extracted", "will do")
    return any(
        any(kw in (rb or "").lower() for kw in keywords)
        for _, rb in (thread.get("reply_bodies") or [])
    )


def build_dataset(raw_path: Path, seed_repo: str, out_path: Path, *, fetch_issues: bool = True) -> dict:
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    prs = {p["number"]: p for p in raw["prs"]}
    threads = raw["human_threads"]
    bodies = raw["human_review_bodies"]

    by_pr = defaultdict(list)
    for t in threads:
        if t["pr"] in POSITIVE_PRS:
            by_pr[t["pr"]].append(t)

    issue_cache: dict[int, dict | None] = {}
    cases = []

    with tempfile.TemporaryDirectory(prefix="typeberry-extract-") as td:
        subprocess.run(["git", "clone", "--bare", "--shared", seed_repo, td], check=True, capture_output=True)

        for pr_num in POSITIVE_PRS + CLEAN_CONTROLS:
            pr = prs[pr_num]
            is_clean = pr_num in CLEAN_CONTROLS
            if is_clean:
                review_head = pr["headRefOid"]
                best_ts = []
            else:
                ts = by_pr[pr_num]
                by_commit = defaultdict(list)
                for t in ts:
                    by_commit[t["original_commit"]].append(t)
                # Select the most-reviewed pre-review originalCommit (deterministic SHA tie-break)
                # matching the curated thread indices; the raw GraphQL snapshot omits per-thread timestamps.
                review_head, best_ts = max(by_commit.items(), key=lambda kv: (len(kv[1]), kv[0]))

            subprocess.run(
                ["git", "-C", td, "fetch", "--quiet", f"https://github.com/{REPO}.git", review_head],
                check=True,
                capture_output=True,
            )
            base_sha = subprocess.run(
                ["git", "-C", td, "merge-base", "main", review_head],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            changed_files = set(
                subprocess.run(
                    ["git", "-C", td, "diff", "--name-only", f"{base_sha}...{review_head}"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.splitlines()
            )
            shortstat = subprocess.run(
                ["git", "-C", td, "diff", "--shortstat", f"{base_sha}...{review_head}"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            closing_issues = []
            if fetch_issues:
                for ref in ((pr.get("closingIssuesReferences") or {}).get("nodes") or [])[:5]:
                    inum = ref["number"]
                    if inum not in issue_cache:
                        issue_cache[inum] = _fetch_issue(REPO, inum)
                    if issue_cache[inum] is not None:
                        closing_issues.append(issue_cache[inum])

            ground_truth = []
            if not is_clean:
                # Include curated review-body ground-truth items first (e.g. PR #809 CHANGES_REQUESTED)
                for b in bodies:
                    if b["pr"] != pr_num:
                        continue
                    key = (pr_num, f"review:{b['reviewer']}")
                    spec = CURATED_ITEMS.get(key)
                    if spec:
                        ground_truth.append({
                            "id": f"pr{pr_num}-rev-{b['reviewer']}",
                            "reviewer": b["reviewer"],
                            "path": spec.get("path"),
                            "line": spec.get("line"),
                            "category": spec["category"],
                            "severity_hint": spec["severity_hint"],
                            "actionable": True,
                            "had_suggestion_block": "```suggestion" in (b["body"] or ""),
                            "summary": spec["summary"],
                            "original_body": b["body"].strip(),
                        })

                for idx, t in enumerate(best_ts, 1):
                    spec = CURATED_ITEMS.get((pr_num, idx))
                    if spec is None:
                        if (pr_num, idx) in CURATED_ITEMS:
                            continue
                        raise ValueError(f"Missing curated metadata for PR #{pr_num} thread {idx}")
                    path = spec.get("path", t["path"])
                    line = spec.get("line", t["line"])
                    if path is not None and path not in changed_files:
                        raise ValueError(
                            f"PR #{pr_num} item {idx} path {path!r} is not in diff {base_sha[:8]}...{review_head[:8]}"
                        )
                    ground_truth.append({
                        "id": f"pr{pr_num}-{idx}",
                        "reviewer": t["reviewer"],
                        "path": path,
                        "line": line,
                        "category": spec["category"],
                        "severity_hint": spec["severity_hint"],
                        "actionable": _is_actionable(t),
                        "had_suggestion_block": "```suggestion" in (t["body"] or ""),
                        "summary": spec["summary"],
                        "original_body": t["body"].strip(),
                    })

            cases.append({
                "pr_number": pr_num,
                "repo": REPO,
                "title": pr["title"],
                "body": (pr.get("body") or "").strip(),
                "author": (pr.get("author") or {}).get("login") or "unknown",
                "created_at": pr["createdAt"],
                "state": pr["state"],
                "base_ref": pr.get("baseRefName") or "main",
                "base_sha": base_sha,
                "review_head_sha": review_head,
                "is_clean_control": is_clean,
                "diff_shortstat": shortstat,
                "changed_file_count": len(changed_files),
                "closing_issues": closing_issues,
                "ground_truth": ground_truth,
            })

    dataset = {
        "schema_version": 1,
        "repo": REPO,
        "corpus_stats": _compute_corpus_stats(raw),
        "cases": cases,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(dataset, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return dataset


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, required=True, help="Path to cached typeberry_reviews.json")
    parser.add_argument("--seed-repo", default=DEFAULT_SEED_REPO, help="Local read-only typeberry checkout")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("benchmarks/typeberry_reviews/dataset.json"),
        help="Destination dataset JSON path",
    )
    parser.add_argument("--no-fetch-issues", action="store_true", help="Skip fetching closing issues via gh")
    args = parser.parse_args()

    dataset = build_dataset(args.raw, args.seed_repo, args.out, fetch_issues=not args.no_fetch_issues)
    total_items = sum(len(c["ground_truth"]) for c in dataset["cases"])
    print(f"Wrote {len(dataset['cases'])} cases ({total_items} ground-truth items) to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
