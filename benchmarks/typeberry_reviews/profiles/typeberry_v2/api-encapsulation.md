---
id: api-encapsulation
title: API encapsulation and boundaries
enabled: true
severity: advisory
scope: diff
pass: design
paths:
  - "**/*.ts"
exclude:
  - "**/*.test.ts"
  - "**/test/**/*.ts"
requires_issues: false
---
Review exported public surface and cross-package module boundaries.

Check for:
- Internal classes, mutable state dicts, or implementation details exported across packages instead of exposing a clean interface method.
- Inverted package dependency direction (e.g. a low-level interpreter or core utility package depending on higher-level host-calls or logger packages).
- Low-level transport details (peer IDs, raw QUIC stream IDs) leaking above their layer instead of using a unique domain identifier.
- Redundant re-exports or messages added to the wrong worker protocol.
- Over-fragmented stateful maps and functions in one entrypoint that belong in a dedicated cohesive class/module with unit tests.

Skip minor package-private helper signatures or internal parameter preferences that do not leak across module boundaries. Anchor each finding to the diff line and cite the cleaner boundary briefly.
