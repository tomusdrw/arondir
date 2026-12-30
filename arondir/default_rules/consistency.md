---
id: consistency
title: Codebase consistency
enabled: true
severity: advisory
scope: diff
pass: conventions
paths:
  - "**"
exclude: []
requires_issues: false
---
Check whether the changes align with existing repository conventions, architecture, error-handling patterns, abstractions, opaque domain types, immutability conventions (`readonly` / frozen data structures where neighboring code enforces them), keeping inline specification comments consistent with changed behavior, and neighboring module structure.

Flag deviations that add cognitive load or diverge from established codebase patterns without clear justification, and cite the existing pattern to follow. Skip formatting, linting, or spelling-typo nits that automated tooling handles; focus on semantic conventions and types.
