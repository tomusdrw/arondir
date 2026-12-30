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

Actively inspect callers and sibling files in the checkout before suggesting. Watch for unnecessary allocations or copies (prefer lazy iterators or views over eager array/wrapper conversions), repeated work inside loops that can be hoisted or inverted via a lookup map/set, split sources of truth (passing two overlapping representations that can silently diverge), and two-way protocols where simpler one-way data flow suffices.

Speak up only when a meaningfully better option exists, and present concrete trade-offs against the current implementation; never propose stylistic rewrites on clean code.
