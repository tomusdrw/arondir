import json
import subprocess
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from arondir.github import GitHub, GitHubError


def _page(data, next_query=None, *, eol="\n"):
    headers = ["HTTP/2.0 200 OK", "Content-Type: application/json"]
    if next_query:
        headers.append(f'Link: <https://api.github.com/repositories/123/issues/42/comments?{next_query}>; rel="next", '
                       '<https://api.github.com/repositories/123/issues/42/comments?page=5>; rel="last"')
    return eol.join(headers) + eol * 2 + json.dumps(data)


@pytest.mark.parametrize("count", [0, 100, 101])
def test_issue_comments_read_all_pages_in_order(monkeypatch, count):
    comments = [{"id": n, "body": f"Comment {n}\nwith ]["} for n in range(1, count + 1)]
    paths = []

    def gh(argv, **kwargs):
        assert argv[:4] == ["gh", "api", "--hostname", "github.com"]
        assert "--include" in argv and "--paginate" not in argv and "--slurp" not in argv
        assert not kwargs["input"]
        paths.append(argv[4])
        if len(paths) == 1:
            output = _page(comments[:100], "per_page=100&page=2" if count > 100 else None)
        else:
            output = _page(comments[100:], eol="\r\n")
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(subprocess, "run", gh)
    assert GitHub().comments("example/repo", 42) == comments
    path = "repos/example/repo/issues/42/comments?per_page=100"
    assert paths == ([path, path + "&page=2"] if count > 100 else [path])


@pytest.mark.parametrize("body", ["", "null", '{"message":"private detail"}', '[{"id":1}]\n['])
def test_invalid_or_partial_page_is_not_an_empty_thread(monkeypatch, body):
    output = "HTTP/2.0 200 OK\n\n" + body
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, output, "")))
    with pytest.raises(GitHubError) as error:
        GitHub().comments("example/repo", 42)
    assert "private detail" not in str(error.value)


def test_check_runs_and_statuses_follow_independent_next_links(monkeypatch):
    responses = [
        _page({"check_runs": [{"id": 1}]}, "filter=latest&per_page=100&page=2"),
        _page({"check_runs": [{"id": 2}]}),
        _page({"statuses": [{"id": 3}]}, "per_page=100&page=2"),
        _page({"statuses": []}),
    ]
    run = Mock(side_effect=[subprocess.CompletedProcess([], 0, output, "") for output in responses])
    monkeypatch.setattr(subprocess, "run", run)
    assert GitHub().checks("example/repo", "a" * 40) == [{"id": 1}, {"id": 2}, {"id": 3}]
    assert [call.args[0][4].rsplit("/", 1)[1] for call in run.call_args_list] == [
        "check-runs?filter=latest&per_page=100", "check-runs?filter=latest&per_page=100&page=2",
        "status?per_page=100", "status?per_page=100&page=2",
    ]


def test_assignment_cursor_preserves_filter_and_order(monkeypatch):
    run = Mock(side_effect=[
        subprocess.CompletedProcess([], 0, _page([{"number": 1}], "page=2&after=abc%2B%3D&per_page=1"), ""),
        subprocess.CompletedProcess([], 0, _page([{"number": 2, "pull_request": {}}]), ""),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    assert GitHub().assigned_pull_numbers("example/repo", "Worker") == [2]
    path = urlsplit(run.call_args.args[0][4])
    assert path.path == "repos/example/repo/issues"
    assert parse_qs(path.query) == {"page": ["2"], "after": ["abc+="], "state": ["open"],
                                    "assignee": ["Worker"], "per_page": ["100"],
                                    "sort": ["created"], "direction": ["asc"]}


@pytest.mark.parametrize("read", ["comments", "checks"])
def test_page_budget_stops_before_another_request_and_never_returns_partial_data(monkeypatch, read):
    monkeypatch.setattr("arondir.github.MAX_REST_PAGES", 2)
    responses = []
    for n in (1, 2):
        data = [{"id": n}]
        if read == "checks":
            data = {"check_runs": data}
        responses.append(subprocess.CompletedProcess([], 0, _page(data, f"page={n + 1}"), ""))
    run = Mock(side_effect=responses)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="page limit"):
        getattr(GitHub(), read)("example/repo", 42 if read == "comments" else "a" * 40)
    assert run.call_count == 2


@pytest.mark.parametrize("last_id", [20, 19])
def test_moving_comment_boundary_fails_closed(monkeypatch, last_id):
    run = Mock(side_effect=[
        subprocess.CompletedProcess([], 0, _page([{"id": 20}], "page=2"), ""),
        subprocess.CompletedProcess([], 0, _page([{"id": last_id}]), ""),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="order|duplicate"):
        GitHub().comments("example/repo", 42)


def test_second_page_denied_discards_earlier_results(monkeypatch):
    run = Mock(side_effect=[
        subprocess.CompletedProcess([], 0, _page([{"id": 1}], "page=2"), ""),
        subprocess.CompletedProcess([], 1, "", "gh: private detail (HTTP 403)"),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="HTTP 403") as error:
        GitHub().comments("example/repo", 42)
    assert "private detail" not in str(error.value)


@pytest.mark.parametrize("query", ["page=0", "page=2&page=3", "page=bad", "filter=private-detail"])
def test_invalid_continuation_does_not_expose_link_or_return_a_partial_list(monkeypatch, query):
    output = _page([{"id": 1}], query)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, output, ""))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="pagination") as error:
        GitHub().comments("example/repo", 42)
    assert "private-detail" not in str(error.value)
    run.assert_called_once()


def test_pages_share_one_timeout(monkeypatch):
    now = 100.0
    monkeypatch.setattr("arondir.github.time.monotonic", lambda: now)
    timeouts = []

    def gh(argv, **kwargs):
        nonlocal now
        timeouts.append(kwargs["timeout"])
        now += 3
        n = len(timeouts)
        return subprocess.CompletedProcess(argv, 0, _page([{"id": n}], f"page={n + 1}"), "")

    monkeypatch.setattr(subprocess, "run", gh)
    with pytest.raises(GitHubError, match="timed out"):
        GitHub(timeout=5).comments("example/repo", 42)
    assert timeouts == [5, 2]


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
