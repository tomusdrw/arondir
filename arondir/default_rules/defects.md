---
id: defects
title: Correctness and security defects
enabled: true
severity: blocking
scope: diff
pass: default
paths:
  - "**"
exclude: []
requires_issues: false
---
Trace each changed behavior through callers, dependencies, and tests in the checkout. Check failure paths, resource cleanup on partial-initialization or error paths (closing already-acquired files, DB handles, sockets, ports, or child processes if a later step fails), regressions, access control, data integrity, concurrency, compatibility, lower/upper bounds and negative-index or malformed-input guards, integer width and overflow/underflow (checking for existing checked-arithmetic helpers), unsafe error serialization inside `catch` blocks (losing error details or throwing on circular objects), and accidental edits such as commented-out code or leftover debug logs.

When removing or changing shared behavior or compatibility versions, search the checkout for remaining call sites or branches that should also be updated. Skip mechanical errors caught by compilers, typecheckers, bundlers, linters, formatters, circular-dependency checks, or test runs (such as syntax, import, or type errors and spelling typos) unless they cause a silent runtime bug. Verify prior findings against the current code, acknowledge fixes, and avoid duplicating existing threads. Prioritize concrete defects introduced by this PR. Explain the triggering scenario, impact, and a focused fix or regression test.
