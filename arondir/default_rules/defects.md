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
Trace each changed behavior through callers, dependencies, and tests in the checkout. Check failure paths, regressions, access control, data integrity, concurrency, compatibility, integer width and overflow/underflow (checking for existing checked-arithmetic helpers), and accidental edits such as commented-out code or debug logs.

When removing or changing shared behavior or compatibility versions, search the checkout for remaining call sites or branches that should also be updated. Verify prior findings against the current code, acknowledge fixes, and avoid duplicating existing threads. Prioritize concrete defects introduced by this PR. Explain the triggering scenario, impact, and a focused fix or regression test for each finding. Mention coverage gaps and uncertainty, and never claim unperformed checks.
