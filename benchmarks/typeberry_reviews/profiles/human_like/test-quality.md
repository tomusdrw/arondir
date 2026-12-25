---
id: test-quality
title: Test quality and assertions
enabled: true
severity: advisory
scope: diff
pass: craftsmanship
paths:
  - "**/*.test.ts"
  - "**/test/**/*.ts"
  - "benchmarks/**/*.ts"
exclude: []
requires_issues: false
---
Evaluate test reliability, realism, and maintainability.

Look for:
- Fragile mocks when real in-memory doubles (e.g. `InMemoryState`) exist.
- Deleted assertions that leave tests vacuous without replacement or skip note.
- Hardcoded protocol constants that should come from `chainSpec`.
- Hardcoded sleeps or timeouts instead of relying on test timeouts or signals.
- Multiple separate temp DB directories instead of one shared parent temp dir.
- Missing threaded or e2e coverage for cross-worker configuration wiring.
- Missing edge-case or benchmark variants (e.g. prefix collisions vs uniform keys).

Cite existing test helpers found in the checkout.
Keep suggestions brief and concrete.
