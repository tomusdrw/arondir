"""Repo groups: one definition, referenced with a group: prefix from every repo list."""
import json
import subprocess
from unittest.mock import Mock

import pytest

from arondir import review_config
from arondir.config import parse, parse_repo_groups
from arondir.github import GitHub, GitHubError

BASE = '''owner = "Worker"
allowed_repos = ["example/*"]
endpoints = { default = { url = "http://localhost:8000/v1" } }
models = { default = { endpoint = "default", model = "test" } }
routing = { default = "default" }
'''

GROUPS = '''
[repo_groups]
core = ["example/project", "example/api"]
all_example = ["example/*"]
'''


def test_group_expansion_in_allowed_and_auto_merge(tmp_path):
    config = parse(BASE.replace('allowed_repos = ["example/*"]', 'allowed_repos = ["group:core", "group:all_example"]')
                   + '[pr_maintenance]\nauto_merge_assigned_prs = ["group:core"]\n' + GROUPS, tmp_path / "cfg")
    assert config["allowed_repos"] == ["example/project", "example/api", "example/*"]
    assert config["pr_maintenance"]["auto_merge_assigned_prs"] == ["example/project", "example/api"]


def test_groups_mixed_with_direct_entries_and_case_insensitive_names(tmp_path):
    config = parse(BASE.replace('allowed_repos = ["example/*"]', 'allowed_repos = ["group:Core", "example/extra"]')
                   + GROUPS, tmp_path / "cfg")
    assert config["allowed_repos"] == ["example/project", "example/api", "example/extra"]


def test_repo_groups_retained_normalized(tmp_path):
    config = parse(BASE + GROUPS, tmp_path / "cfg")
    assert config["repo_groups"] == {
        "core": ["example/project", "example/api"], "all_example": ["example/*"],
    }


def test_parse_repo_groups_deduplicates_and_lowercases():
    assert parse_repo_groups({"Core": ["Example/Project", "example/project", "EXAMPLE/*"]}) == {
        "core": ["example/project", "example/*"],
    }


def test_parse_repo_groups_rejects_case_colliding_names():
    with pytest.raises(ValueError, match="repo_groups"):
        parse_repo_groups({"Core": ["example/app"], "core": ["example/other"]})


def test_unknown_group_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="group:missing"):
        parse(BASE.replace('allowed_repos = ["example/*"]', 'allowed_repos = ["group:missing"]') + GROUPS,
              tmp_path / "cfg")


@pytest.mark.parametrize("bad", [
    'empty = []', 'nested = ["group:core"]', '1core = ["example/app"]',
    '"bad!" = ["example/app"]', 'dot = ["example/.."]', 'plain = "example/app"',
])
def test_invalid_group_definitions_are_errors(tmp_path, bad):
    with pytest.raises(ValueError, match="repo_groups"):
        parse(BASE + f"[repo_groups]\n{bad}\n", tmp_path / "cfg")


def test_wildcard_opt_in_requires_ceiling_wildcard(tmp_path):
    text = BASE.replace('allowed_repos = ["example/*"]', 'allowed_repos = ["example/project"]') \
        + '[pr_maintenance]\nauto_merge_assigned_prs = ["group:all_example"]\n' + GROUPS
    with pytest.raises(ValueError, match="auto_merge_assigned_prs"):
        parse(text, tmp_path / "cfg")


def test_exact_opt_in_outside_ceiling_is_rejected(tmp_path):
    text = BASE.replace('allowed_repos = ["example/*"]', 'allowed_repos = ["example/project"]') \
        + '[pr_maintenance]\nauto_merge_assigned_prs = ["example/api"]\n' + GROUPS
    with pytest.raises(ValueError, match="auto_merge_assigned_prs"):
        parse(text, tmp_path / "cfg")


def test_empty_allowed_after_group_expansion_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="allowed_repos"):
        parse(BASE.replace('allowed_repos = ["example/*"]', 'allowed_repos = []') + GROUPS, tmp_path / "cfg")


def test_review_lists_expand_groups_to_patterns(tmp_path):
    config = parse(BASE + GROUPS + '''
[github]
pr_review = "app"
[github.app]
id = 42
installation_id = 88
[reviews]
enabled = true
trusted_repos = ["group:all_example"]
auto_review_repos = ["group:core", "group:all_example"]
''', tmp_path / "cfg")
    assert config["reviews"]["trusted_repos"] == ["example/*"]
    assert config["reviews"]["auto_review_repos"] == ["example/project", "example/api", "example/*"]


def test_review_list_opt_in_outside_ceiling_is_rejected(tmp_path):
    text = BASE.replace('allowed_repos = ["example/*"]', 'allowed_repos = ["example/project"]') + GROUPS \
        + '[reviews]\nenabled = true\ntrusted_repos = ["group:all_example"]\n'
    with pytest.raises(ValueError, match="reviews.trusted_repos"):
        parse(text, tmp_path / "cfg")


def test_validate_reviews_is_idempotent_on_expanded_patterns(tmp_path):
    config = parse(BASE + GROUPS + '[reviews]\nenabled = true\ntrusted_repos = ["group:core"]\n', tmp_path / "cfg")
    assert config["reviews"]["trusted_repos"] == ["example/project", "example/api"]
    assert review_config.validate_reviews(config)["trusted_repos"] == ["example/project", "example/api"]


def test_validate_reviews_without_groups_still_accepts_patterns(tmp_path):
    config = parse(BASE + '[reviews]\nenabled = true\ntrusted_repos = ["example/*"]\n', tmp_path / "cfg")
    assert config["reviews"]["trusted_repos"] == ["example/*"]


def _page(body):
    return subprocess.CompletedProcess([], 0, "HTTP/2.0 200 OK\n\n" + json.dumps(body), "")


def test_owner_repos_lists_org_repos_and_filters(monkeypatch):
    run = Mock(return_value=_page([
        {"id": 1, "full_name": "Acme/Lib"}, {"id": 2, "full_name": "acme/."}, {"id": 3},
    ]))
    monkeypatch.setattr(subprocess, "run", run)
    assert GitHub().owner_repos("Acme") == ["acme/lib"]
    assert run.call_args.args[0][4].startswith("orgs/Acme/repos?")
    assert "sort=full_name&direction=asc" in run.call_args.args[0][4]


def test_owner_repos_falls_back_to_users(monkeypatch):
    run = Mock(side_effect=[
        subprocess.CompletedProcess([], 1, "", "HTTP 404 Not Found"),
        _page([{"id": 1, "full_name": "Worker/Repo"}]),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    assert GitHub().owner_repos("Worker") == ["worker/repo"]
    assert run.call_args.args[0][4].startswith("users/Worker/repos?")


def test_owner_repos_raises_when_both_endpoints_fail(monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 1, "", "404")))
    with pytest.raises(GitHubError):
        GitHub().owner_repos("Nobody")


def test_owner_repos_does_not_fall_back_on_403(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 1, "", "HTTP 403 Forbidden"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="HTTP 403"):
        GitHub().owner_repos("Acme")
    assert run.call_count == 1
