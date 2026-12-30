---
id: logging-naming
title: Logging levels, error diagnostics, and domain naming
enabled: true
severity: advisory
scope: diff
pass: conventions
paths:
  - "**"
exclude:
  - "**/*.test.*"
  - "**/*.spec.*"
  - "**/test/**"
  - "**/tests/**"
  - "**/__tests__/**"
  - "**/*_test.*"
  - "**/test_*.*"
  - "**/benchmarks/**"
requires_issues: false
---
Check operational logging, diagnostic error messages, and semantic naming on production code (skip test files and benchmarks).

Look for:
- Log levels and noise: use debug/trace levels for per-packet, per-item, or high-frequency loops and info for meaningful state transitions; flag non-actionable warning logs triggered by normal async ordering or valid user-selected modes.
- Safe error logging: flag error serialization that drops message/stack details (such as `JSON.stringify(err)`) or throws on circular/non-serializable objects inside `catch`/error paths, and raw object stringification yielding unhelpful `[object Object]` output.
- Diagnostic error messages: bounds, index, range, decode, and validation errors should include the offending runtime values (such as index, length, bounds, or invalid input kind).
- Semantic naming and versioned files: flag ambiguous generic names (like bare `id` or vague `legacy`) where a concrete domain or versioned name prevents confusion, misleading function prefixes that hide parsing/validation or side effects, and versioned workflow/config filenames left out of sync with an updated version.
- CLI usability: flag CLIs growing multiple options without help/usage output or documented defaults.

Do NOT report spelling typos in comments, identifiers, or strings, and skip clean files without meaningful logging or naming issues. Keep comments to 1-2 direct sentences with a short ```suggestion block when safe.
