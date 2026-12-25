---
id: typeberry-idioms
title: Typeberry idioms and allocations
enabled: true
severity: advisory
scope: diff
pass: craftsmanship
paths:
  - "**/*.ts"
exclude: []
requires_issues: false
---
Check conformance with Typeberry CODESTYLE conventions and engineering idioms.

Look for:
- Unnecessary allocations and copies: `Array.from`, `{key, value}` wrappers,
  `slice` instead of `subarray`, hex string equality instead of `.isEqualTo`.
- Raw `number`/`string` where opaque domain types (`U8`/`U16`/`U32`/`U64`,
  `Epoch`, `ServiceId`) belong.
- Forbidden `as` casts, or `tryAs*` functions doing parsing/validation instead
  of a lightweight cast.
- Missing `readonly` on immutable fields, or exceptions used where `Result` fits.
- Private constructors with `static` builders; plain data separate from functions.
- Log levels: `trace` for per-peer/per-packet chatter, `info` for state changes.
- Missing Gray Paper links or version tags (`pre071`) on protocol logic.
- Vague error messages missing the offending values.
- Leftover `console.log` debug lines.
- Remaining repo call sites missed when removing a GP compatibility version.

Keep comments to 1-3 direct sentences.
Include a short GitHub suggestion block when a 1-5 line replacement is safe.
