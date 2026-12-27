# Review summary header (CodeRabbit-style triage)

## Intent

The GitHub review body currently opens with model-written prose and only
later lists `### Blocking issues` / `### Suggestions & review notes`. A PR
author must read the prose to learn whether anything needs action. Add a
deterministic header above the prose so the verdict, risk, finding counts
and next step are visible at first glance.

## Goals

- Header generated from the verdict and the verified findings (inline +
  PR-wide), never from free text, so counts cannot contradict the body.
- Risk is a simple, explainable derivation: any blocking finding = High,
  advisory only = Medium, no findings = Low.
- One emoji per verdict/risk/section, no emoji spam in bullets or prose.
- Existing prose, section bullets and inline comments are unchanged.

## Non-goals

- No new model field (e.g. model-authored risk/TL;DR), no effort estimate,
  no dashboard or e-mail change. The web UI is untouched.
- No change to verdict, severity, or finding-selection logic.

## Approaches considered

1. Ask the model to emit a risk/TL;DR field — rejected: extra schema and
   wording-cleanup surface, and the header could contradict the findings.
2. Restyle prose only — rejected: prose is model text, so triage quality
   would still be luck.
3. **Chosen:** deterministic header in `_format_review_output`, computed
   from the verdict and verified findings, plus counts on section headings.

## Design

```
## 🔴 Changes requested

**Risk:** 🔴 High · **Blocking:** 2 · **Advisory:** 3 · **Inline comments:** 1
**Next step:** Fix the blocking issues below before merging. Advisory notes are optional.

<existing prose>

### 🔴 Blocking issues (2)
...
### 💡 Suggestions & review notes (3)
...
```

Verdicts: `REQUEST_CHANGES` → `## 🔴 Changes requested`; `APPROVE` →
`## ✅ Approved`; `COMMENT` → `## 💬 Comment`. Next-step wording follows
blocking/advisory counts and the verdict (e.g. approved with advisory
notes says they are optional; no findings says no issues were found).

The header is a self-contained first block, split off by
`_split_review_header` before prose validation, so `_review_copy` on a
stored payload preserves it verbatim and `_summary_needs_edit` never
sends it to the wording editor. Section headings keep their names with an
emoji and count suffix; `_split_review_body_sections` and the benchmark
parser are updated to recognise the suffix.

## Left to the builder

Exact emoji set and wording, as above; tests covering all three verdicts,
header preservation through `_review_copy`, and the updated section
parsing.
