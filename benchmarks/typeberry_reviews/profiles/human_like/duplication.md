---
id: duplication
title: Avoid duplicated logic
enabled: true
severity: advisory
scope: diff
pass: craftsmanship
paths:
  - "**"
exclude: []
requires_issues: false
---
Search the checkout before flagging duplication or reimplementation.

Check for existing utilities and helpers such as:
- `Bytes.fill`, `sumU64`, `withAuxData`, `SortedArray`, `binary-merkleization`
- `chainSpec` constants and `@typeberry/utils` (`name`, `version`)
- Repeated payload/buffer builders across modified files

Only cite symbols and file paths you verified exist in the checkout.
Suggest reuse or extraction in 1-3 direct sentences.
