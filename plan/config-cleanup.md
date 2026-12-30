# Config cleanup: canonical layout, text migration, no legacy

Canonical layout (no aliases, no runtime legacy support):

- `[pr_maintenance]`: `auto_merge_assigned_prs`, `trusted_review_bots` (was top-level).
- `task_timeout` (was `timeout`), `github_timeout` (was `git_timeout`, one default 90),
  `scan_limit` (was `monitor_limit`).
- `reviews.owner` / `reviews.self` / `reviews.bots` / `reviews.drafts`
  (was `reviews.auto_review_*`).
- `reviews.policy_repo` / `reviews.policy_branch` / `reviews.policy_path`
  (was `reviews.config_*`).
- Removed: `legacy_owner` (schema, coordination, example, tests).
- Kept, clarified only: `rules_file`, `auto_prepare`, `project_cache_limit_mib`.

Migration: `arondir/config_migrate.py::migrate_config_text(text) -> (text, changed)`,
used by `config.load` (atomic host rewrite, read-only fallback) and
`ConfigEditor.start/_snapshot` (Git commit on persist). Rejects mixed
old+new shapes; idempotent; verifies round-trip against parsed dict.
`parse()` rejects every pre-migration key. Legacy model-key migration
(`endpoint`/`model`/`reasoning_effort`) folds into the same function.

State-file legacy (`legacy_guidance`, `_classify_legacy_snapshot`) is out of
scope: it is runtime/state handling, not configuration.

Steps:
- [x] config_migrate.py + tests/test_config_migrate.py
- [x] config.py / config_schema.py / review_config.py
- [x] consumers: maintenance, assigned_prs, cli, workflow, coordination, github_auth,
      harness, models, draft_agent, review_watch, review_benchmark, config_editor
- [x] config.example.toml (English only, github_timeout documented), README
- [x] tests fixtures; full `uv run pytest -q`
