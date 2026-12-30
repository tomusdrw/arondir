---
id: api-encapsulation
title: API encapsulation and boundaries
enabled: true
severity: advisory
scope: diff
pass: design
paths:
  - "**"
exclude:
  - "**/*.test.*"
  - "**/*.spec.*"
  - "**/test/**"
  - "**/tests/**"
  - "**/__tests__/**"
  - "**/*_test.*"
  - "**/test_*.*"
  - "**/benchmarks/**"
requires_issues: false
---
Review exported public surface and cross-module or cross-package boundaries.

Check for:
- Internal classes, mutable state structures, or implementation details exported across modules or packages instead of exposing a clean, narrow interface method.
- Inverted module or package dependency direction (for example a low-level core or utility module depending on higher-level application, transport, UI, or orchestration packages).
- Low-level transport or protocol details (raw sockets, stream IDs, peer IDs, HTTP payloads) leaking above their layer instead of using a domain identifier or abstraction.
- Redundant re-exports or messages/methods added to the wrong service or worker interface.
- Over-fragmented stateful maps and free functions in a single entrypoint that belong in a cohesive class or module.

Skip minor module-private helper signatures or internal parameter preferences that do not leak across boundaries. Anchor each finding to the diff line and briefly describe the cleaner boundary.
