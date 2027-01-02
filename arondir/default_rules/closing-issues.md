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
Compare the pull request against the requirements, edge cases, and acceptance criteria stated in the linked issues and their discussion comments.

- For entries with `closing: true` (or entries without a `closing` field): check full completion before the issue closes on merge. Flag any unmet requirement, missing test or behavior, or partial fix that would prematurely close the issue. Cite the issue number and specific requirement alongside what is missing in the current changes.
- For entries with `closing: false` (`Ref #N`): the pull request is not closing the issue on merge (for example, a staged or partial delivery behind a feature flag). Check that the implemented slice accurately matches the referenced issue scope and requirements it claims to address. Do not flag the lack of a closing keyword, unmet requirements deferred outside this slice, or beta feature-flag gating.
