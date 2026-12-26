"""Tests for multi-model endpoints, named profiles, routing, and automatic legacy migration."""

from __future__ import annotations

import errno
import os
import stat
import tomllib
from pathlib import Path

import pytest

from arondir import config
from arondir.models import (
    ResolvedModel,
    endpoint_secret_envs,
    migrate_legacy_config_text,
    resolve_api_key,
    resolve_model,
    sandbox_model_id,
)
from arondir.sandbox import HarnessError, _endpoint


def _base_multi_toml() -> str:
    return """\
owner = "bot"
allowed_repos = ["org/repo"]

[endpoints.local]
url = "http://127.0.0.1:8080/v1"

[endpoints.openrouter]
url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"

[models.local-coder]
endpoint = "local"
model = "qwen3-coder"
reasoning_effort = "high"

[models.or-fast]
endpoint = "openrouter"
model = "anthropic/claude-haiku-4.5"
reasoning_effort = "low"
timeout = 180

[models.or-smart]
endpoint = "openrouter"
model = "anthropic/claude-sonnet-4.6"
reasoning_effort = "high"
timeout = 300

[routing]
default = "local-coder"
implementation = "local-coder"
pr_review = "or-fast"
pr_review_verify = "or-smart"
"""


def test_parse_valid_multi_model_config_strict_and_non_strict(tmp_path):
    for strict in (False, True):
        cfg = config.parse(_base_multi_toml(), tmp_path / "config.toml", strict=strict)
        assert cfg["endpoints"]["openrouter"]["api_key_env"] == "OPENROUTER_API_KEY"
        assert cfg["models"]["or-fast"]["timeout"] == 180
        assert cfg["models"]["local-coder"]["reasoning_effort"] == "high"
        assert cfg["routing"]["pr_review"] == "or-fast"
        assert endpoint_secret_envs(cfg) == ["OPENROUTER_API_KEY"]


def test_parse_rejects_legacy_top_level_keys(tmp_path):
    legacy = 'owner = "bot"\nallowed_repos = ["org/repo"]\nendpoint = "http://127.0.0.1:8080/v1"\nmodel = "local"\n'
    for strict in (False, True):
        with pytest.raises(ValueError, match="endpoints|models|routing|not a recognized"):
            config.parse(legacy, tmp_path / "config.toml", strict=strict)


def test_endpoint_url_validation_accepts_loopback_and_remote_https():
    assert _endpoint("http://127.0.0.1:8080/v1") == ("http", "127.0.0.1", 8080, "/v1/chat/completions")
    assert _endpoint("http://localhost:8080/v1") == ("http", "127.0.0.1", 8080, "/v1/chat/completions")
    assert _endpoint("https://[::1]:8443/v1") == ("https", "::1", 8443, "/v1/chat/completions")
    assert _endpoint("https://openrouter.ai/api/v1") == ("https", "openrouter.ai", None, "/api/v1/chat/completions")
    # Self-hosted LAN and Tailscale HTTPS IP literals are allowed for host-configured endpoints.
    assert _endpoint("https://192.168.1.50:8443/v1") == ("https", "192.168.1.50", 8443, "/v1/chat/completions")
    assert _endpoint("https://100.64.10.2/v1") == ("https", "100.64.10.2", None, "/v1/chat/completions")


@pytest.mark.parametrize("bad_url", [
    "http://openrouter.ai/api/v1",
    "http://127.0.0.1.evil.test/v1",
    "http://192.168.1.50:8080/v1",
    "https://169.254.169.254/latest",
    "https://2852039166/v1",
    "https://0251.0376.0251.0376/v1",
    "https://0xa9fea9fe/v1",
    "https://[fe80::1]/v1",
    "https://0.0.0.0/v1",
    "https://[::]/v1",
    "https://224.0.0.1/v1",
    "http://secret@localhost/v1",
    "https://user:pass@openrouter.ai/api/v1",
    "http://localhost/v1?token=secret",
    "https://openrouter.ai/api/v1#frag",
    "https://openrouter.ai/api/../v1",
    "ftp://openrouter.ai/v1",
])
def test_endpoint_url_validation_rejects_unsafe_urls(bad_url):
    with pytest.raises(HarnessError):
        _endpoint(bad_url)


def test_loopback_http_allows_api_key_env(tmp_path):
    text = """\
owner = "bot"
allowed_repos = ["org/repo"]

[endpoints.local]
url = "http://127.0.0.1:8080/v1"
api_key_env = "LOCAL_LLAMA_KEY"

[models.default]
endpoint = "local"
model = "qwen3-coder"

[routing]
default = "default"
"""
    cfg = config.parse(text, tmp_path / "config.toml", strict=True)
    assert cfg["endpoints"]["local"]["api_key_env"] == "LOCAL_LLAMA_KEY"
    assert endpoint_secret_envs(cfg) == ["LOCAL_LLAMA_KEY"]


@pytest.mark.parametrize("snippet", [
    # Unknown endpoint reference
    '[endpoints.a]\nurl = "http://127.0.0.1:8080/v1"\n[models.m]\nendpoint = "missing"\nmodel = "x"\n[routing]\ndefault = "m"\n',
    # Unknown routing model label
    '[endpoints.a]\nurl = "http://127.0.0.1:8080/v1"\n[models.m]\nendpoint = "a"\nmodel = "x"\n[routing]\ndefault = "missing"\n',
    # Missing routing.default
    '[endpoints.a]\nurl = "http://127.0.0.1:8080/v1"\n[models.m]\nendpoint = "a"\nmodel = "x"\n[routing]\npr_review = "m"\n',
    # Unknown routing task key
    '[endpoints.a]\nurl = "http://127.0.0.1:8080/v1"\n[models.m]\nendpoint = "a"\nmodel = "x"\n[routing]\ndefault = "m"\nbogus_task = "m"\n',
    # Invalid model label name (uppercase)
    '[endpoints.a]\nurl = "http://127.0.0.1:8080/v1"\n[models.BadLabel]\nendpoint = "a"\nmodel = "x"\n[routing]\ndefault = "BadLabel"\n',
    # Invalid api_key_env (literal token instead of env var)
    '[endpoints.a]\nurl = "https://openrouter.ai/api/v1"\napi_key_env = "sk-or-v1-secret"\n[models.m]\nendpoint = "a"\nmodel = "x"\n[routing]\ndefault = "m"\n',
    # Invalid reasoning_effort
    '[endpoints.a]\nurl = "http://127.0.0.1:8080/v1"\n[models.m]\nendpoint = "a"\nmodel = "x"\nreasoning_effort = "turbo"\n[routing]\ndefault = "m"\n',
    # Non-positive timeout
    '[endpoints.a]\nurl = "http://127.0.0.1:8080/v1"\n[models.m]\nendpoint = "a"\nmodel = "x"\ntimeout = 0\n[routing]\ndefault = "m"\n',
])
def test_invalid_multi_model_configs_rejected(tmp_path, snippet):
    text = 'owner = "bot"\nallowed_repos = ["org/repo"]\n' + snippet
    for strict in (False, True):
        with pytest.raises(ValueError):
            config.parse(text, tmp_path / "config.toml", strict=strict)


def test_resolve_model_precedence_and_explicit_task_flag(tmp_path):
    cfg = config.parse(_base_multi_toml(), tmp_path / "config.toml")

    default_m = resolve_model(cfg)
    assert default_m.label == "local-coder"
    assert default_m.endpoint_name == "local"
    assert default_m.timeout == 900
    assert default_m.explicit_task is False

    review_m = resolve_model(cfg, "pr_review")
    assert review_m.label == "or-fast"
    assert review_m.endpoint_url == "https://openrouter.ai/api/v1"
    assert review_m.api_key_env == "OPENROUTER_API_KEY"
    assert review_m.model == "anthropic/claude-haiku-4.5"
    assert review_m.reasoning_effort == "low"
    assert review_m.timeout == 180
    assert review_m.explicit_task is True

    verify_m = resolve_model(cfg, "pr_review_verify")
    assert verify_m.label == "or-smart"
    assert verify_m.explicit_task is True

    # Fallback: pr_review_verify -> pr_review when pr_review_verify is omitted
    cfg_no_verify = {**cfg, "routing": {k: v for k, v in cfg["routing"].items() if k != "pr_review_verify"}}
    verify_fallback = resolve_model(cfg_no_verify, "pr_review_verify")
    assert verify_fallback.label == "or-fast"
    assert verify_fallback.explicit_task is False

    # Fallback: unconfigured task -> default
    diag_m = resolve_model(cfg, "diagnostics")
    assert diag_m.label == "local-coder"
    assert diag_m.explicit_task is False

    # Explicit label override
    labeled = resolve_model(cfg, "implementation", label="or-smart")
    assert labeled.label == "or-smart"
    assert labeled.explicit_task is False

    with pytest.raises(ValueError, match="unknown model label"):
        resolve_model(cfg, label="nonexistent")


def test_sandbox_model_id_aliases_slash_and_colon_models():
    plain = ResolvedModel("local-coder", "local", "http://127.0.0.1:8080/v1", None, "qwen3-coder", "high", 900)
    assert sandbox_model_id(plain) == "qwen3-coder"

    slashed = ResolvedModel("or-smart", "openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY",
                            "anthropic/claude-sonnet-4.6", "high", 300)
    assert sandbox_model_id(slashed) == "or-smart"

    colon = ResolvedModel("or-nitro", "openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY",
                          "google/gemini-2.5-flash:nitro", "low", 120)
    assert sandbox_model_id(colon) == "or-nitro"


def test_resolve_api_key_reads_env_and_never_leaks_value(monkeypatch):
    assert resolve_api_key(None) is None
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-supersecret")
    assert resolve_api_key("OPENROUTER_API_KEY") == "sk-or-v1-supersecret"

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(HarnessError, match="OPENROUTER_API_KEY"):
        resolve_api_key("OPENROUTER_API_KEY")

    for bad in ("bad\nsecret-value", " padded-secret ", "non-ascii-é-secret"):
        monkeypatch.setenv("OPENROUTER_API_KEY", bad)
        with pytest.raises(HarnessError) as exc:
            resolve_api_key("OPENROUTER_API_KEY")
        assert "OPENROUTER_API_KEY" in str(exc.value)
        assert "secret" not in str(exc.value)


def test_migrate_legacy_config_text_preserves_comments_and_roundtrips():
    legacy = """\
# Operator comment
owner = "bot"
allowed_repos = ["org/repo"]

# Model settings
endpoint = "http://127.0.0.1:8080/v1"
model = "local-coder"
reasoning_effort = "medium"
timeout = 600

[reviews]
enabled = true
"""
    migrated, changed = migrate_legacy_config_text(legacy)
    assert changed is True
    assert "# Operator comment" in migrated
    assert "# Model settings" in migrated
    parsed = tomllib.loads(migrated)
    assert "endpoint" not in parsed
    assert "model" not in parsed
    assert "reasoning_effort" not in parsed
    assert parsed["owner"] == "bot"
    assert parsed["timeout"] == 600
    assert parsed["reviews"] == {"enabled": True}
    assert parsed["endpoints"] == {"default": {"url": "http://127.0.0.1:8080/v1"}}
    assert parsed["models"] == {"default": {"endpoint": "default", "model": "local-coder", "reasoning_effort": "medium"}}
    assert parsed["routing"] == {"default": "default"}

    # Idempotent on already-migrated text
    second, changed2 = migrate_legacy_config_text(migrated)
    assert changed2 is False
    assert second == migrated


def test_migrate_legacy_config_rejects_mixed_config():
    mixed = _base_multi_toml() + '\nmodel = "old"\n'
    # Place legacy key at top level before tables
    mixed = 'endpoint = "http://127.0.0.1:8080/v1"\n' + _base_multi_toml()
    with pytest.raises(ValueError, match="mix"):
        migrate_legacy_config_text(mixed)


def test_config_load_auto_migrates_host_file_atomically(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        'owner = "bot"\nallowed_repos = ["org/repo"]\n'
        'endpoint = "http://127.0.0.1:8080/v1"\nmodel = "local-coder"\n',
        encoding="utf-8",
    )
    os.chmod(path, 0o600)

    cfg = config.load(path)
    assert cfg["routing"]["default"] == "default"
    assert cfg["models"]["default"]["model"] == "local-coder"
    assert cfg["endpoints"]["default"]["url"] == "http://127.0.0.1:8080/v1"

    on_disk = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "endpoint" not in on_disk
    assert on_disk["endpoints"]["default"]["url"] == "http://127.0.0.1:8080/v1"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("err_code", [errno.EROFS, errno.EBUSY])
def test_config_load_handles_read_only_host_file_gracefully(tmp_path, monkeypatch, capsys, err_code):
    path = tmp_path / "config.toml"
    original = (
        'owner = "bot"\nallowed_repos = ["org/repo"]\n'
        'endpoint = "http://127.0.0.1:8080/v1"\nmodel = "local-coder"\n'
    )
    path.write_text(original, encoding="utf-8")

    def fail_write(*args, **kwargs):
        raise OSError(err_code, "Read-only or busy mount")

    monkeypatch.setattr(config, "_write_migrated_config", fail_write)
    cfg = config.load(path)
    assert cfg["models"]["default"]["model"] == "local-coder"
    assert path.read_text(encoding="utf-8") == original
    assert "read-only" in capsys.readouterr().err.lower()
