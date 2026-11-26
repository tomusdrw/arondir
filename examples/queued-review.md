---
status: ready_for_implementation
work_type: pr_review
source_repo: example-org/widget
source_pr: 42
source_pr_url: https://github.com/example-org/widget/pull/42
target_repo: example-org/widget
review_request_kind: github_review_request
review_head_sha: "0123456789abcdef0123456789abcdef01234567"
---
# Review the manifest migration

Verify that older manifests still load and that a save and reload preserves
the user's file order. Inspect the migration and its round-trip tests.
