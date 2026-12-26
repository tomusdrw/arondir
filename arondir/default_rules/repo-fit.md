---
id: repo-fit
title: Repository fit and necessity
enabled: true
severity: advisory
scope: pr
pass: default
paths:
  - "**"
exclude: []
requires_issues: false
---
Evaluate whether this change and its scope are genuinely needed in this repository. Watch for speculative abstractions, dead code, unnecessary configuration surface, debug/test-only CLI flags exposed on production entrypoints, or out-of-scope additions that do not serve the pull request's goal.

Speak up when parts of the change appear unnecessary or poorly matched to the repository's design.
