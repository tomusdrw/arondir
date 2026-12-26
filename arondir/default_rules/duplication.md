---
id: duplication
title: Avoid duplicated logic
enabled: true
severity: advisory
scope: diff
pass: default
paths:
  - "**"
exclude: []
requires_issues: false
---
Actively search across the checkout—including sibling packages and directories—for existing implementations of the same algorithm or helper, domain methods (such as equality, fill, or checked-arithmetic utilities), config or spec constants, and real in-memory test doubles before accepting a new implementation or fragile mock.

When suggesting reuse or extraction, cite the existing symbol name and file path verified in the checkout.
