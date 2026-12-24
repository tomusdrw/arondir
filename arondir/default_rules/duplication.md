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
Check whether the pull request introduces duplicated logic across changed files or reimplements helpers, constants, or utilities that already exist in the repository.

When suggesting reuse or extraction, cite the existing symbol name and file path in the checkout.
