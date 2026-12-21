# GitHub App review commands

- Extend automatic reviews with standalone pull request conversation comments addressed to the configured app slug. Keep direct requests to the configured owner working.
- Treat search results and signed webhook events as PR identifiers only. Read live comments, verify the human author's write permission and preserve the operator's per-PR approval or repository trust requirement.
- Track the latest command by comment ID across restarts. A new review or rereview starts a fresh round even on the same head. Security focus comes from a fixed instruction. Stop suspends follow-up until a new explicit request. Dashboard Ignore remains final until closure.
- Recheck command state before publication, including retrying a saved intent. Exercise revoked permissions, changing comments, stale hints, lost responses, duplicate delivery, CI waits and direct review regressions using fixtures.
