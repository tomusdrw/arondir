---
id: closing-issues
title: Closing issue completeness
enabled: true
severity: blocking
scope: pr
pass: default
paths:
  - "**"
exclude: []
requires_issues: true
---
Compare the pull request against every requirement, edge case, and acceptance criterion stated in the linked closing issues and their discussion comments.

Flag any unmet requirement, missing test or behavior, or partial fix that would prematurely close an issue when merged. Cite the issue number and specific requirement alongside what is missing in the current changes.
