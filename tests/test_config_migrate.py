"""Configuration text migration to the canonical layout."""

import tomllib
from pathlib import Path

import pytest

from arondir import config
from arondir.config_migrate import migrate_config_text


BASE = """\
owner = "bot"
allowed_repos = ["org/*"]
endpoint = "http://127.0.0.1:8080/v1"
model = "local-coder"
reasoning_effort = "medium"
timeout = 600
git_timeout = 45
monitor_limit = 7
legacy_owner = "old-bot"
auto_merge_assigned_prs = [
    "org/repo",
    "org/other",
]
trusted_review_bots = ["wp-kodus[bot]"]

[reviews]
enabled = true
auto_review_owner = false
auto_review_self = true
auto_review_bots = true
auto_review_drafts = false
config_repo = "org/policy"
config_branch = "main"
config_path = "arondir.toml"
"""


def test_migrate_all_old_shapes_preserves_comments_and_roundtrips():
    migrated, changed = migrate_config_text("# Operator comment\n" + BASE)
    assert changed is True
    assert "# Operator comment" in migrated
    parsed = tomllib.loads(migrated)
    for key in ("endpoint", "model", "reasoning_effort", "timeout", "git_timeout", "monitor_limit",
                "legacy_owner", "auto_merge_assigned_prs", "trusted_review_bots"):
        assert key not in parsed, key
    assert parsed["task_timeout"] == 600
    assert parsed["github_timeout"] == 45
    assert parsed["scan_limit"] == 7
    assert parsed["pr_maintenance"] == {
        "auto_merge_assigned_prs": ["org/repo", "org/other"],
        "trusted_review_bots": ["wp-kodus[bot]"],
    }
    assert parsed["reviews"] == {
        "enabled": True, "owner": False, "self": True, "bots": True, "drafts": False,
        "policy_repo": "org/policy", "policy_branch": "main", "policy_path": "arondir.toml",
    }
    assert parsed["endpoints"] == {"default": {"url": "http://127.0.0.1:8080/v1"}}
    assert parsed["models"] == {"default": {
        "endpoint": "default", "model": "local-coder", "reasoning_effort": "medium"}}
    assert parsed["routing"] == {"default": "default"}
    assert config.parse(migrated, Path("config.toml"), strict=True)["pr_maintenance"][
        "trusted_review_bots"] == ["wp-kodus[bot]"]


def test_migrate_ignores_renames_and_headers_inside_multiline_strings():
    text = (
        'timeout = 10\n'
        '[reviews]\n'
        'enabled = true\n'
        'instructions = """First line\n'
        'config_repo = "org/policy"\n'
        '[reviews]\n'
        'auto_review_owner = false\n'
        'Last line"""\n'
    )
    migrated, changed = migrate_config_text(text)
    assert changed is True
    parsed = tomllib.loads(migrated)
    assert parsed["task_timeout"] == 10
    assert parsed["reviews"]["instructions"] == (
        'First line\nconfig_repo = "org/policy"\n[reviews]\nauto_review_owner = false\nLast line')
    assert "config_repo" not in parsed["reviews"]


def test_migrate_is_idempotent_and_noop_on_canonical():
    migrated, _ = migrate_config_text(BASE)
    again, changed = migrate_config_text(migrated)
    assert changed is False
    assert again == migrated


def test_migrate_rejects_mixed_shapes():
    with pytest.raises(ValueError, match="mix"):
        migrate_config_text(BASE + '\n[endpoints.default]\nurl = "http://127.0.0.1:8080/v1"\n')
    with pytest.raises(ValueError, match="mix"):
        migrate_config_text("task_timeout = 900\n" + BASE)
    with pytest.raises(ValueError, match="mix"):
        migrate_config_text(BASE + '\n[pr_maintenance]\ntrusted_review_bots = []\n')


def test_parse_rejects_retired_keys(tmp_path):
    for old in ('timeout = 900\n', 'git_timeout = 90\n', 'monitor_limit = 20\n',
                'legacy_owner = "old"\n', 'auto_merge_assigned_prs = []\n',
                'trusted_review_bots = []\n', 'endpoint = "http://127.0.0.1:8080/v1"\n'):
        with pytest.raises(ValueError, match="retired"):
            config.parse('owner = "bot"\nallowed_repos = ["org/repo"]\n' + old,
                         tmp_path / "config.toml")
    with pytest.raises(ValueError, match="retired"):
        config.parse(
            'owner = "bot"\nallowed_repos = ["org/repo"]\n[reviews]\nauto_review_owner = true\n',
            tmp_path / "config.toml")


def test_config_load_migrates_pr_maintenance(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        'owner = "bot"\nallowed_repos = ["org/repo"]\n'
        'endpoints = { default = { url = "http://127.0.0.1:8080/v1" } }\n'
        'models = { default = { endpoint = "default", model = "test" } }\n'
        'routing = { default = "default" }\n'
        'trusted_review_bots = ["wp-kodus[bot]"]\n',
        encoding="utf-8",
    )
    cfg = config.load(path)
    assert cfg["pr_maintenance"]["trusted_review_bots"] == ["wp-kodus[bot]"]
    assert tomllib.loads(path.read_text())["pr_maintenance"]["trusted_review_bots"] == ["wp-kodus[bot]"]


def test_migrate_inline_and_dotted_reviews():
    migrated, changed = migrate_config_text(
        'owner = "bot"\nallowed_repos = ["org/*"]\n'
        'reviews = { enabled = true, auto_review_owner = false, config_repo = "org/policy" }\n'
    )
    assert changed is True
    assert tomllib.loads(migrated)["reviews"] == {
        "enabled": True, "owner": False, "policy_repo": "org/policy",
    }
    # A renamed key in first position must migrate too.
    migrated, changed = migrate_config_text(
        'owner = "bot"\nallowed_repos = ["org/*"]\n'
        'reviews = { auto_review_owner = false, enabled = true }\n'
    )
    assert changed is True
    assert tomllib.loads(migrated)["reviews"] == {"owner": False, "enabled": True}
    migrated, changed = migrate_config_text(
        'owner = "bot"\nallowed_repos = ["org/*"]\n'
        'reviews.auto_review_bots = true\nreviews.config_branch = "main"\n'
    )
    assert changed is True
    assert tomllib.loads(migrated)["reviews"] == {"bots": True, "policy_branch": "main"}


def test_migrate_ignores_brackets_in_trailing_comment_and_preserves_crlf():
    migrated, changed = migrate_config_text(
        'owner = "bot"\nallowed_repos = ["org/*"]\n'
        'trusted_review_bots = ["a[bot]"] # keep ] here\n'
    )
    assert changed is True
    assert tomllib.loads(migrated)["pr_maintenance"]["trusted_review_bots"] == ["a[bot]"]
    migrated, changed = migrate_config_text(
        'owner = "bot"\r\nallowed_repos = ["org/*"]\r\ntimeout = 5\r\n')
    assert changed is True
    assert "\r\n" in migrated
    assert tomllib.loads(migrated)["task_timeout"] == 5


def test_strict_parse_rejects_unknown_pr_maintenance_key(tmp_path):
    with pytest.raises(ValueError, match="not a recognized setting"):
        config.parse(
            'owner = "bot"\nallowed_repos = ["org/*"]\n'
            'endpoints = { default = { url = "http://127.0.0.1:8080/v1" } }\n'
            'models = { default = { endpoint = "default", model = "test" } }\n'
            'routing = { default = "default" }\n[pr_maintenance]\nunknown = 1\n',
            tmp_path / "config.toml", strict=True,
        )
