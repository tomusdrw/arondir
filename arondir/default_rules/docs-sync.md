---
id: docs-sync
title: Documentation, examples, and completeness across the repository
enabled: true
severity: advisory
scope: pr
pass: completeness
paths:
  - "**"
exclude: []
requires_issues: false
---
Check whether this pull request changes a user-facing or operator-facing surface while leaving repository documentation, example configs, or sibling references missing or out of date outside the diff.

Follow the Boy Scout rule when inspecting documentation or example configs related to the changed area: if you notice pre-existing stale or contradictory statements in those live docs alongside the PR's changes, report them too so they can be cleaned up or tracked.

Trigger when the diff introduces, renames, removes, or changes the behavior or default of a concrete external surface, or touches a documented feature area:
- Configuration keys, schema fields, environment variables, or example config files (such as `config.example.toml`, `examples/**`, or `.env.example`)
- CLI flags, subcommands, exit behavior, or operator/PR commands
- Public package exports, package indexes, or supported backends/features (especially removals or flipped defaults)
- Live user/operator documentation in `README.md`, package `**/README.md` files, or live `docs/*.md` guides

Before reporting any finding:
1. Search the checkout with `grep` or `glob` for the changed feature, key, flag, environment variable, or removed term across `README.md`, `**/README.md`, live `docs/**`, and example config files.
2. Confirm whether the file is already updated in the diff or genuinely contradicts or omits the current behavior.
3. Cite the exact repository file path and line number (for example `bin/jam/README.md:177` or `config.example.toml:135`) and quote what is stale or missing. Place findings in `pr_findings` (or `findings` if anchored on a changed diff line).

Do NOT report findings for:
- Historical point-in-time design specs, plans, ADRs, RFCs, or changelogs (`docs/superpowers/**`, `plan/**`, `plans/**`, `docs/adr/**`, `rfcs/**`, `CHANGELOG*`)
- Internal refactors, bug fixes, performance optimizations, or test-only changes that do not affect documented user/operator behavior (unless live docs for the touched area visibly contradict current behavior)
- Missing JSDoc, docstrings, or comments on internal functions or types
- Speculative documentation requests when no existing doc or config example covers that surface
- Changes already accurately reflected in the diff

If no live documentation, example config, or repository reference is stale or missing, return empty `findings` and `pr_findings`.
