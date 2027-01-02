"""Tests for staged GitHub issue workflow helpers in arondir.github."""
import json
import subprocess

import pytest

from arondir.github import GitHub, GitHubError, parse_referenced_issue_numbers


def test_parse_referenced_issue_numbers_handles_keywords_urls_and_ignores_code():
    body = (
        "Ref #12\n"
        "Refs org/app#34\n"
        "Part of https://github.com/org/app/issues/56\n"
        "Relates to other/repo#99\n"
        "`Ref #77`\n"
        "```\nSee #88\n```\n"
        "See #12\n"
    )
    assert parse_referenced_issue_numbers("org/app", body) == [12, 34, 56]


def test_parse_referenced_issue_numbers_handles_references_case_and_pull_urls():
    title = "REFERENCES: ORG/APP#15"
    body = (
        "part of https://github.com/org/app/pull/20\n"
        "relates to https://github.com/other/app/issues/21\n"
        "see #15\n"
        "coffee #22\n"
        "References: #23\n"
    )
    assert parse_referenced_issue_numbers("org/app", title, body, None) == [15, 23]


def test_referenced_issues_excludes_closing_and_preserves_closing_issues_contract(monkeypatch):
    gh = GitHub()
    calls = []

    def fake_api(path, payload=None, **kwargs):
        calls.append((path, payload))
        return {
            "data": {
                "repository": {
                    "i0": {
                        "number": 42,
                        "url": "https://github.com/org/app/issues/42",
                        "title": "Beta feature",
                        "body": "Spec text",
                        "state": "OPEN",
                        "updatedAt": "2027-01-01T00:00:00Z",
                        "repository": {"nameWithOwner": "org/app"},
                        "labels": {"nodes": [{"name": "in-beta"}]},
                        "comments": {"nodes": []},
                    }
                }
            }
        }

    monkeypatch.setattr(gh, "api", fake_api)
    issues = gh.referenced_issues(
        "org/app", 7, {"title": "Add beta", "body": "Ref #10\nRef #42"}, exclude_numbers={10},
    )
    assert len(calls) == 1
    assert [i["number"] for i in issues] == [42]
    assert issues[0]["labels"] == ["in-beta"]
    assert "closing" not in issues[0]


def test_referenced_issues_fetches_pull_when_none_and_skips_api_when_empty(monkeypatch):
    gh = GitHub()
    api_calls = []

    def fake_api(path, payload=None, **kwargs):
        api_calls.append((path, payload))
        if path == "repos/org/app/pulls/7":
            return {"title": "Ref #10", "body": "See #11"}
        return {
            "data": {
                "repository": {
                    "i0": {
                        "number": 11,
                        "url": "https://github.com/org/app/issues/11",
                        "title": "Issue 11",
                        "body": "Body 11",
                        "state": "OPEN",
                        "updatedAt": "2027-01-01T00:00:00Z",
                        "repository": {"nameWithOwner": "org/app"},
                        "labels": {"nodes": []},
                        "comments": {"nodes": []},
                    }
                }
            }
        }

    monkeypatch.setattr(gh, "api", fake_api)
    issues = gh.referenced_issues("org/app", 7, exclude_numbers={10})
    assert [i["number"] for i in issues] == [11]
    assert [call[0] for call in api_calls] == ["repos/org/app/pulls/7", "graphql"]

    api_calls.clear()
    assert gh.referenced_issues("org/app", 7, {"title": "Ref #10", "body": ""}, exclude_numbers={10}) == []
    assert api_calls == []


def test_add_remove_label_and_pull_files_endpoints(monkeypatch):
    gh = GitHub()
    seen = []

    def fake_api(path, payload=None, *, method=None, **kwargs):
        seen.append((method, path, payload))
        return {}

    monkeypatch.setattr(gh, "api", fake_api)
    monkeypatch.setattr(gh, "_items", lambda path, **kw: [{"filename": "a.py", "patch": "@@ -1 +1 @@"}])
    gh.add_label("org/app", 42, "in-beta")
    gh.remove_label("org/app", 42, "in-beta")
    files = gh.pull_files("org/app", 7)
    assert seen == [
        (None, "repos/org/app/issues/42/labels", {"labels": ["in-beta"]}),
        ("DELETE", "repos/org/app/issues/42/labels/in-beta", None),
    ]
    assert files == [{"filename": "a.py", "patch": "@@ -1 +1 @@"}]


def test_remove_label_quotes_label_and_pull_files_passes_endpoint(monkeypatch):
    gh = GitHub()
    api_calls = []
    items_calls = []

    def fake_api(path, payload=None, *, method=None, **kwargs):
        api_calls.append((method, path, payload))
        return {}

    def fake_items(path, **kwargs):
        items_calls.append((path, kwargs))
        return []

    monkeypatch.setattr(gh, "api", fake_api)
    monkeypatch.setattr(gh, "_items", fake_items)

    gh.remove_label("org/app", 42, "stage: beta/1")
    gh.pull_files("org/app", 7)

    assert api_calls == [
        ("DELETE", "repos/org/app/issues/42/labels/stage%3A%20beta%2F1", None),
    ]
    assert items_calls == [
        ("repos/org/app/pulls/7/files", {"endpoint": "pulls.files"}),
    ]


def test_fetch_issues_by_number_propagates_non_not_found_errors(monkeypatch):
    gh = GitHub()

    def fake_api(path, payload=None, **kwargs):
        return {
            "data": {"repository": {"i0": None}},
            "errors": [{"type": "INTERNAL", "path": ["repository", "i0"], "message": "HTTP 500"}],
        }

    monkeypatch.setattr(gh, "api", fake_api)
    with pytest.raises(GitHubError, match="HTTP 500"):
        gh.referenced_issues("org/app", 7, {"body": "Ref #42"})


def test_fetch_issues_by_number_handles_partial_graphql_nonzero_exit(monkeypatch):
    gh = GitHub()
    partial_payload = {
        "data": {
            "repository": {
                "i0": None,
                "i1": {
                    "number": 42,
                    "url": "https://github.com/org/app/issues/42",
                    "title": "Valid issue",
                    "body": "Body text",
                    "state": "OPEN",
                    "updatedAt": "2027-01-01T00:00:00Z",
                    "repository": {"nameWithOwner": "org/app"},
                    "labels": {"nodes": [{"name": "in-beta"}]},
                    "comments": {"nodes": []},
                },
            }
        },
        "errors": [
            {
                "type": "NOT_FOUND",
                "path": ["repository", "i0"],
                "message": "Could not resolve to an Issue with the number of 12.",
            }
        ],
    }

    def fake_run(argv, operation, *, endpoint=None, timeout=None, input="", **kwargs):
        assert argv[:5] == ["gh", "api", "--hostname", "github.com", "graphql"]
        return subprocess.CompletedProcess(
            args=argv,
            returncode=1,
            stdout=json.dumps(partial_payload),
            stderr="gh: Could not resolve to an Issue with the number of 12. (GraphQL)",
        )

    monkeypatch.setattr(gh, "_run", fake_run)
    issues = gh.referenced_issues("org/app", 7, {"body": "Ref #12\nRef #42"})
    assert [item["number"] for item in issues] == [42]
    assert issues[0]["title"] == "Valid issue"


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"data": {}},
        {"data": {"repository": None}},
        {"data": {"repository": {}}, "errors": "invalid"},
        {"data": {"repository": {}}, "errors": {}},
        {"data": {"repository": {}}, "errors": ""},
    ],
)
def test_fetch_issues_by_number_rejects_malformed_graphql_response(monkeypatch, response):
    gh = GitHub()
    monkeypatch.setattr(gh, "api", lambda path, payload=None, **kwargs: response)
    with pytest.raises(GitHubError):
        gh.referenced_issues("org/app", 7, {"body": "Ref #42"})


def test_comments_passes_optional_since_filter(monkeypatch):
    gh = GitHub()
    seen = []

    def fake_items(path, *, endpoint, **filters):
        seen.append((path, endpoint, filters))
        return []

    monkeypatch.setattr(gh, "_items", fake_items)
    gh.comments("org/app", 42)
    gh.comments("org/app", 42, since="2027-01-01T10:00:00Z")
    assert seen == [
        ("repos/org/app/issues/42/comments", "issue_comments", {}),
        ("repos/org/app/issues/42/comments", "issue_comments", {"since": "2027-01-01T10:00:00Z"}),
    ]
