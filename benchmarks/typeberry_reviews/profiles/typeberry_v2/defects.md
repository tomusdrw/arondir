---
id: defects
title: Correctness and security defects
enabled: true
severity: blocking
scope: diff
pass: default
paths:
  - "**"
exclude: []
requires_issues: false
---
Trace each changed behavior through callers, dependencies, and tests in the checkout. Check failure paths, resource cleanup on error paths, regressions, access control, data integrity, concurrency, compatibility, integer width and overflow/underflow (checking for existing checked-arithmetic helpers), and accidental edits such as commented-out code or debug logs.

Check specifically for:
- Resource lifecycle and cleanup on partial-initialization or error paths: when opening DB roots, partitions, files, `MessagePort` pairs, or child processes sequentially, verify that already-acquired handles are closed if a later step throws/rejects; prefer `close` over `exit` when draining child process `stdout`/`stderr`.
- Lower-bound, negative-index, and malformed-input guards: verify both `< 0` and upper bounds on typed arrays/bitvecs (`BitVec`, `ArrayView`), handle startup/init exceptions cleanly (e.g. `sdk.start()` returning `null`/failing cleanly instead of returning a broken handle), and validate untrusted external inputs (e.g. invalid `base64`, unbounded codecs).
- Unsafe error serialization inside `catch` blocks: flag `JSON.stringify(err)` (yields `{}` for `Error` instances) or `JSON.stringify(obj)` in error logs (throws on circular structures, masking the original failure).
- Integer overflow/underflow on `U8`/`U16`/`U32`/`U64` or `bigint` math; search for existing checked helpers such as `sumU64` before accepting raw sums.
- Adversarial input handling, state/cache poisoning invariants, worker config/port wiring, and accidental leftover `console.log` or commented-out logic.
- Missed call sites when removing or changing GP compatibility versions: search the checkout for remaining `Compatibility.isGreaterOrEqual(...)`, `Compatibility.is(...)`, or `Compatibility.isSuite(...)` branches.

Skip mechanical errors already caught by compilers (`tsc`), bundlers (`rollup-plugin-dts`), `check:cycles`, linters/formatters (`biome`/`eslint`), failing test runs, or spelling typos unless they mask a silent runtime bug. Verify prior findings against the current code, prioritize concrete defects introduced by this PR, and explain the trigger, impact, and focused fix or regression test in 1-3 direct sentences.
