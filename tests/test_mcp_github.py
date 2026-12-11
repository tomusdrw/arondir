import pytest
from unittest.mock import Mock
from arondir.github import GitHub


def test_merge_pull_sends_put_with_sha_and_method():
    gh = GitHub()
    gh.api = Mock(return_value={"merged": True, "sha": "a" * 40})
    result = gh.merge_pull("example/repo", 42, sha="b" * 40, method="squash")
    assert result["merged"] is True
    gh.api.assert_called_once_with(
        "repos/example/repo/pulls/42/merge",
        {"sha": "b" * 40, "merge_method": "squash"},
        method="PUT",
    )


def test_merge_pull_rejects_invalid_method():
    gh = GitHub()
    with pytest.raises(ValueError):
        gh.merge_pull("example/repo", 42, sha="b" * 40, method="rebase-magic")


def test_merge_pull_rejects_invalid_sha():
    gh = GitHub()
    with pytest.raises(ValueError):
        gh.merge_pull("example/repo", 42, sha="not-a-sha", method="squash")
