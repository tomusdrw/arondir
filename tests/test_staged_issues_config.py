from pathlib import Path
import pytest

from arondir import config
from arondir.config_editor import ConfigEditor


BASE = """
owner = "mikemagix"
allowed_repos = ["org/app", "org/legacy"]
specs_url = "https://github.com/org/specs.git"

[endpoints.local]
url = "http://127.0.0.1:8080/v1"

[models.default]
endpoint = "local"
model = "test-model"

[routing]
default = "default"
"""


def test_issues_defaults_when_omitted(tmp_path: Path):
    parsed = config.parse(BASE, tmp_path / "arondir.toml", strict=True)
    assert parsed["issues"] == {
        "auto_intake_repos": [],
        "staged_repos": [],
        "auto_merge_repos": [],
        "auto_merge_require_checks": True,
        "merge_check_settle_seconds": 60,
        "default_merge_method": "squash",
        "beta_label": "in-beta",
    }


def test_issues_expands_groups_and_validates_ceiling(tmp_path: Path):
    text = BASE + """
[repo_groups]
ai = ["org/app"]

[issues]
auto_intake_repos = ["group:ai"]
staged_repos = ["org/app"]
auto_merge_repos = ["group:ai"]
default_merge_method = "rebase"
merge_check_settle_seconds = 15
auto_merge_require_checks = false
beta_label = ""
"""
    parsed = config.parse(text, tmp_path / "arondir.toml", strict=True)
    assert parsed["issues"]["auto_intake_repos"] == ["org/app"]
    assert parsed["issues"]["staged_repos"] == ["org/app"]
    assert parsed["issues"]["auto_merge_repos"] == ["org/app"]
    assert parsed["issues"]["default_merge_method"] == "rebase"
    assert parsed["issues"]["merge_check_settle_seconds"] == 15
    assert parsed["issues"]["auto_merge_require_checks"] is False
    assert parsed["issues"]["beta_label"] == ""


def test_issues_auto_intake_requires_specs_url(tmp_path: Path):
    text = BASE.replace('specs_url = "https://github.com/org/specs.git"', "") + """
[issues]
auto_intake_repos = ["org/app"]
"""
    with pytest.raises(ValueError, match="issues.auto_intake_repos requires specs_url"):
        config.parse(text, tmp_path / "arondir.toml", strict=True)


def test_issues_rejects_outside_allowed_repos_and_bad_label(tmp_path: Path):
    outside = BASE + '\n[issues]\nstaged_repos = ["other/repo"]\n'
    with pytest.raises(ValueError, match="outside allowed_repos"):
        config.parse(outside, tmp_path / "arondir.toml", strict=True)

    bad_label = BASE + '\n[issues]\nbeta_label = "bad\\nlabel"\n'
    with pytest.raises(ValueError, match="issues.beta_label"):
        config.parse(bad_label, tmp_path / "arondir.toml", strict=True)


@pytest.mark.parametrize(
    ("snippet", "pattern"),
    [
        ('unknown_key = true', 'issues'),
        ('auto_merge_require_checks = "yes"', 'issues.auto_merge_require_checks'),
        ('merge_check_settle_seconds = -1', 'issues.merge_check_settle_seconds'),
        ('merge_check_settle_seconds = true', 'issues.merge_check_settle_seconds'),
        ('default_merge_method = "fast-forward"', 'issues.default_merge_method'),
        ('beta_label = "' + ("x" * 51) + '"', 'issues.beta_label'),
    ],
)
@pytest.mark.parametrize("strict", [False, True])
def test_issues_rejects_invalid_values(tmp_path: Path, snippet: str, pattern: str, strict: bool):
    text = BASE + f"\n[issues]\n{snippet}\n"
    with pytest.raises(ValueError, match=pattern):
        config.parse(text, tmp_path / "arondir.toml", strict=strict)


def test_config_editor_strict_validation_accepts_issues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)
    bootstrap_path = tmp_path / "host.toml"
    bootstrap_text = (
        f'owner = "mikemagix"\n'
        f'allowed_repos = ["org/app", "org/legacy"]\n'
        f'data_dir = "{tmp_path / "state"}"\n'
        f'specs_url = "{tmp_path / "specs.git"}"\n'
        '[endpoints.local]\nurl = "http://127.0.0.1:8080/v1"\n'
        '[models.default]\nendpoint = "local"\nmodel = "test-model"\n'
        '[routing]\ndefault = "default"\n'
    )
    bootstrap_path.write_text(bootstrap_text)
    editor = ConfigEditor(bootstrap_path, config.parse(bootstrap_text, bootstrap_path, strict=True))
    draft = bootstrap_text + (
        '\n[repo_groups]\nai = ["org/app"]\n'
        '\n[issues]\n'
        'auto_intake_repos = ["group:ai"]\n'
        'staged_repos = ["org/app"]\n'
        'auto_merge_repos = ["group:ai"]\n'
        'auto_merge_require_checks = true\n'
        'merge_check_settle_seconds = 0\n'
        'default_merge_method = "merge"\n'
        'beta_label = "beta-ready"\n'
    )
    validated = editor.validate(draft)
    assert validated["issues"] == {
        "auto_intake_repos": ["org/app"],
        "staged_repos": ["org/app"],
        "auto_merge_repos": ["org/app"],
        "auto_merge_require_checks": True,
        "merge_check_settle_seconds": 0,
        "default_merge_method": "merge",
        "beta_label": "beta-ready",
    }
