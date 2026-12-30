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
Check whether the changes align with existing repository conventions, architecture, error-handling patterns, abstractions, API encapsulation (avoid exporting internals when an interface method fits), opaque domain types, `readonly` immutability, naming, log levels (avoid noisy or non-actionable warnings), diagnostic error messages (include offending values on bounds or validation failures), keeping documentation/specification comments and versioned filenames consistent with changed behavior, and neighboring module structure.

Flag deviations that add cognitive load or diverge from established codebase patterns without clear justification, and cite the existing pattern to follow. Skip formatting, linting, or spelling-typo nits that automated tooling handles; focus on semantic conventions, encapsulation, types, and diagnostics.
