---
id: test-quality
title: Test quality and assertions
enabled: true
severity: advisory
scope: diff
pass: design
paths:
  - "**/*.test.*"
  - "**/*.spec.*"
  - "**/test/**"
  - "**/tests/**"
  - "**/__tests__/**"
  - "**/*_test.*"
  - "**/test_*.*"
  - "**/benchmarks/**"
exclude: []
requires_issues: false
---
Evaluate test reliability, realism, and maintainability.

Look for:
- Fragile mocks or unsafe type-erasing fixture casts (such as `as any` / `as never` or hand-stubbed internals) when real typed helpers or in-memory test doubles already exist in the repository.
- Deleted tests, removed test files, or weakened assertions that silently drop coverage or turn tests vacuous (or assertions that enshrine broken placeholder values as expected behavior).
- Hardcoded constants that should come from shared config or spec definitions, and flaky fixed sleeps/timeouts instead of deterministic synchronization or framework timeouts.
- Leaked temporary directories, open file/DB handles, background processes, or bound ports instead of proper cleanup fixtures or `try/finally`.
- Missing error-path, invalid-input, or boundary assertions on newly added logic.

Cite existing test helpers verified in the checkout. Keep suggestions brief and concrete; do not nitpick test names, spelling, or extra permutations when a focused regression test already pins the behavior.
