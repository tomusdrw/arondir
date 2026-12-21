import json
import subprocess
from unittest.mock import Mock

import pytest

from arondir.github import GitHub, GitHubError


@pytest.mark.parametrize("count, separate_pages", [(0, False), (101, False), (101, True)])
def test_issue_comments_read_all_pages_in_order(monkeypatch, count, separate_pages):
    comments = [{"id": n, "body": f"Comment {n}\nwith ]["} for n in range(count)]
    # Older gh joins arrays. Newer versions can emit adjacent JSON pages.
    output = (json.dumps(comments[:100]) + json.dumps(comments[100:])
              if separate_pages else json.dumps(comments))

    def gh(argv, **kwargs):
        assert argv[:5] == ["gh", "api", "--hostname", "github.com",
                            "repos/example/repo/issues/42/comments?per_page=100"]
        assert "--paginate" in argv and not kwargs["input"]
        if "--slurp" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "unknown flag: --slurp")
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(subprocess, "run", gh)
    assert GitHub().comments("example/repo", 42) == comments


@pytest.mark.parametrize("output", ["", "null", '{"message":"private detail"}', '[{"id":1}]\n['])
def test_invalid_or_partial_page_is_not_an_empty_thread(monkeypatch, output):
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, output, "")))
    with pytest.raises(GitHubError) as error:
        GitHub().comments("example/repo", 42)
    assert "private detail" not in str(error.value)


def test_check_runs_and_statuses_read_object_pages_without_slurp(monkeypatch):
    def gh(argv, **kwargs):
        assert "--paginate" in argv
        if "--slurp" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "unknown flag: --slurp")
        if "/check-runs?" in argv[4]:
            output = '{"check_runs":[{"id":1}]}{"check_runs":[{"id":2}]}'
        else:
            assert "/status?" in argv[4]
            output = '{"statuses":[{"id":3}]}\n{"statuses":[]}'
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(subprocess, "run", gh)
    assert GitHub().checks("example/repo", "a" * 40) == [{"id": 1}, {"id": 2}, {"id": 3}]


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
