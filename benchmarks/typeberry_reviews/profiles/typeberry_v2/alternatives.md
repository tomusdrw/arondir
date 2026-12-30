---
id: alternatives
title: Alternative approaches
enabled: true
severity: advisory
scope: pr
pass: design
paths:
  - "**"
exclude: []
requires_issues: false
---
Analyze whether a simpler, safer, or cleaner alternative approach solves the same problem with meaningfully less complexity or lower maintenance risk.

Actively inspect callers and sibling files in the checkout before suggesting. Check for:
- Unnecessary allocations/copies (prefer lazy iterators or views over eager array/wrapper conversions) and convoluted nested loops invertible via a lookup `Map`/`Set` or precomputed startup state.
- Linear scans where an existing structure (`SortedArray` + binary search) fits.
- Two-way request/response worker protocols replaceable by simpler one-way state-ownership announcements.
- Debug- or test-only CLI flags exposed on production node entrypoints (`bin/jam/`) instead of test tooling (`bin/test-runner/`).
- Split sources of truth (passing two overlapping representations of the same payload that can silently diverge).

Speak up only when a meaningfully better option exists with concrete trade-offs; never propose stylistic rewrites on clean code.
