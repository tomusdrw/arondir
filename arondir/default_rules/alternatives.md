---
id: alternatives
title: Alternative approaches
enabled: true
severity: advisory
scope: pr
pass: default
paths:
  - "**"
exclude: []
requires_issues: false
---
Analyze whether a simpler, safer, or cleaner alternative approach solves the same problem with less complexity or lower maintenance risk. Watch for unnecessary allocations or copies (prefer lazy iterators or views over eager array/wrapper conversions), repeated work inside loops that can be hoisted or inverted, and two-way protocols where simpler one-way data flow suffices.

Speak up only when a meaningfully better option exists, and present concrete trade-offs against the current implementation.
