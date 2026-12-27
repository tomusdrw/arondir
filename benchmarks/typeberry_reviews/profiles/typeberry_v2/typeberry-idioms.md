---
id: typeberry-idioms
title: Typeberry idioms, allocations, and browser compatibility
enabled: true
severity: advisory
scope: diff
pass: conventions
model: fast
paths:
  - "**/*.ts"
exclude:
  - "**/*.test.ts"
  - "**/test/**/*.ts"
  - "benchmarks/**/*.ts"
requires_issues: false
---
Check conformance with Typeberry engineering idioms on production code (skip test files and benchmarks).

Look for:
- Browser/web compatibility in `packages/core/**/*.ts` and `packages/jam/**/*.ts`: files without a `.node.ts` suffix must remain browser-compatible — flag Node.js-only APIs (`node:fs`, `node:path`, `node:worker_threads`, `Buffer`, `process.*`) added to non-`.node.ts` core or jam modules.
- Unnecessary hot-path allocations and copies: eager `Array.from`, `{key, value}` wrapper objects instead of direct iterators/tuples, `slice` instead of `subarray`, or hex-string equality instead of `.isEqualTo`.
- Raw `number`/`string` in public or domain signatures where opaque types (`U8`/`U16`/`U32`/`U64`, `Epoch`, `ServiceId`, `ValidatorIndex`, `TimeSlot`) belong.
- Unsafe `as` casts erasing types (`as never`, `as any`, `as unknown as ...`), missing `readonly` on public data-model or collection fields (`readonly T[]`), or exceptions used for expected control flow where `Result` fits.
- Leftover `console.log` debug statements and missed GP compatibility version call sites.

Skip minor private-field `readonly` nits, linter/formatter rules, spelling typos, and clean files without clear idiom violations. Keep comments to 1-2 direct sentences and include a fenced ```suggestion block when a safe 1-5 line replacement applies.
