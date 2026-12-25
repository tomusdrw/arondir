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
Actively search the checkout for existing helpers, domain methods (such as equality, fill, or checked-arithmetic utilities), config or spec constants, and real in-memory test doubles that could replace duplicated logic, manual boilerplate, or fragile mocks.

When suggesting reuse or extraction, cite the existing symbol name and file path verified in the checkout.
