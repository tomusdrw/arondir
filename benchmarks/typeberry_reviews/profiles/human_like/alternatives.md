---
id: alternatives
title: Alternative approaches
enabled: true
severity: advisory
scope: diff
pass: craftsmanship
paths:
  - "**"
exclude: []
requires_issues: false
---
Look for simpler, faster, or cleaner approaches to the changed logic.

Actively inspect callers and sibling files in the checkout before suggesting.
Check for:
- Convoluted nested loops that can be inverted via a lookup `Map` or `Set`.
- Slow fallback paths that are unnecessary when data can be precomputed.
- Linear scans where an existing structure (`SortedArray` + binary search) fits.
- CLI flags or debug options exposed on the main node instead of test tooling.

Anchor line-specific suggestions in `findings` and broader ones in `pr_findings`.
Present concise trade-offs only when the alternative is clearly better.
