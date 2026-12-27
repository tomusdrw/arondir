---
id: logging-naming
title: Logging levels, error diagnostics, and domain naming
enabled: true
severity: advisory
scope: diff
pass: conventions
model: fast
paths:
  - "**/*.ts"
  - ".github/workflows/*.yml"
exclude:
  - "**/*.test.ts"
  - "**/test/**/*.ts"
  - "benchmarks/**/*.ts"
requires_issues: false
---
Check operational logging, diagnostic error messages, and semantic naming on production code (skip test files and benchmarks).

Look for:
- Log levels and noise: use `trace`/`insane` for per-packet or high-frequency loops and `info` for meaningful state changes; flag non-actionable `warn` logs caused by normal async ordering or user-selected modes.
- Safe error logging: flag `JSON.stringify(err)` or `JSON.stringify(msg)` in `catch`/error logs (loses `Error` message/stack as `{}` or throws on circular objects) and raw object interpolation yielding `[object Object]`.
- Diagnostic error messages: bounds, index, range, and decode errors should include the offending runtime values (e.g. `start`, `end`, `index`, `length`, `kind`).
- Semantic naming & versioned files: flag ambiguous generic `id` parameters where a domain name (`streamId`, `serviceId`) prevents confusion, vague `legacy` names instead of explicit versions (`pre072`, `pre080`), parsing/validation logic hidden inside `tryAs*` (use `parse*`), and versioned workflow/config filenames out of sync with the updated spec version.
- CLI usability: flag CLIs growing multiple options without help/usage output or missing default documentation.

Do NOT report spelling typos in comments, identifiers, or strings, and skip clean files without meaningful logging or naming issues. Keep comments to 1-2 direct sentences with a short ```suggestion block when safe.
