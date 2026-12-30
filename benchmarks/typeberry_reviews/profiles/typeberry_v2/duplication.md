---
id: duplication
title: Avoid duplicated logic
enabled: true
severity: advisory
scope: diff
pass: design
paths:
  - "**"
exclude: []
requires_issues: false
---
Actively search across the checkout—including sibling packages and directories—for existing implementations of the same algorithm or helper, domain methods (such as `Bytes.fill`, `.isEqualTo`, `sumU64`, `binary-merkleization`), `chainSpec` constants, and real in-memory test doubles (`InMemoryState`) before accepting a new implementation or fragile mock.

Flag only verified reuse of an existing repository helper/constant/algorithm (citing the exact symbol name and file path checked in the checkout) or substantial duplicated production logic (10+ lines). Do NOT suggest extracting small 2-5 line local boilerplate or minor test-builder helpers.
