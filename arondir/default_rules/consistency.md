---
id: consistency
title: Codebase consistency
enabled: true
severity: advisory
scope: diff
pass: default
paths:
  - "**"
exclude: []
requires_issues: false
---
Check whether the changes align with existing repository conventions, architecture, error-handling patterns, abstractions, naming, and neighboring module structure.

Flag deviations that add cognitive load or diverge from established codebase patterns without clear justification, and cite the existing pattern to follow.
