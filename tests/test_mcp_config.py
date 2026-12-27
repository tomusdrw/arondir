import pytest
from arondir.config import MCP_SCOPES, load


def _base_config(tmp_path, extra=""):
    path = tmp_path / "config.toml"
    path.write_text(
        f'data_dir = "{tmp_path / "state"}"\n'
        'owner = "example-bot"\n'
        'allowed_repos = ["example/*"]\n'
        'endpoints = { default = { url = "http://localhost:8000/v1" } }\n'
        'models = { default = { endpoint = "default", model = "test" } }\n'
        'routing = { default = "default" }\n'
        + extra,
        encoding="utf-8",
    )
    return path


def test_mcp_defaults(tmp_path):
    cfg = load(_base_config(tmp_path))
    assert cfg["mcp"] == {
        "enabled": False,
        "allow_auto_merge": False,
        "auto_merge_require_checks": True,
        "merge_check_settle_seconds": 60,
        "allow_pr_maintenance": True,
        "default_merge_method": "squash",
        "allowed_merge_methods": ["squash", "merge", "rebase"],
        "max_scopes": list(MCP_SCOPES),
        "monitor_interval_seconds": 60,
    }


@pytest.mark.parametrize("snippet", [
    '[mcp]\nenabled = "yes"\n',
    '[mcp]\nallow_auto_merge = 1\n',
    '[mcp]\nmerge_check_settle_seconds = -1\n',
    '[mcp]\nmerge_check_settle_seconds = true\n',
    '[mcp]\nmonitor_interval_seconds = 0\n',
    '[mcp]\ndefault_merge_method = "fast-forward"\n',
    '[mcp]\nallowed_merge_methods = ["merge"]\ndefault_merge_method = "squash"\n',
    '[mcp]\nallowed_merge_methods = []\n',
    '[mcp]\nmax_scopes = ["jobs:admin"]\n',
    '[mcp]\nmax_scopes = []\n',
])
def test_mcp_invalid_values_raise(tmp_path, snippet):
    with pytest.raises(ValueError):
        load(_base_config(tmp_path, snippet))


def test_mcp_deduplicates_lists_preserving_order(tmp_path):
    cfg = load(_base_config(
        tmp_path,
        '[mcp]\n'
        'allowed_merge_methods = ["rebase", "squash", "rebase"]\n'
        'default_merge_method = "rebase"\n'
        'max_scopes = ["jobs:steer", "jobs:read", "jobs:steer"]\n',
    ))
    assert cfg["mcp"]["allowed_merge_methods"] == ["rebase", "squash"]
    assert cfg["mcp"]["max_scopes"] == ["jobs:steer", "jobs:read"]
