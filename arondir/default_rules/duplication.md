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
Actively search across the checkout—including sibling packages and directories—for existing implementations of the same algorithm, helper, domain method, shared constant, or in-memory test double before accepting a new implementation.

Flag only verified reuse of an existing repository helper, constant, or algorithm (citing the exact symbol name and file path checked in the checkout) or substantial duplicated production logic (10+ lines). Do NOT suggest extracting small 2-5 line local boilerplate or minor test-builder helpers.
