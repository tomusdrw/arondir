"""Tests for same-repository closing issue discovery and bounding."""
import json

import pytest

from arondir.github import GitHub, GitHubError, parse_closing_issue_numbers


def test_parse_closing_issue_numbers_handles_variants_and_ignores_fences_and_other_repos():
    title = "Fix #1 and duplicate fixes #1"
    body = """
Fixes: #2
closed org/repo#3
Resolves https://github.com/ORG/REPO/issues/4
Also fix #1 again.

```
Fixes #99
```

~~~Closes #98~~~

Inline `Fixes #97` and ``Resolves #96`` should be ignored.
Closes other/repo#12
Resolves https://github.com/other/repo/issues/13
Fixes https://github.com/org/repo/pull/14
"""
    assert parse_closing_issue_numbers("org/repo", title, body, None) == [1, 2, 3, 4]


def test_closing_issues_merges_graphql_and_keywords_same_repo_only(monkeypatch):
    gh = GitHub()
    issue_calls = []
    comment_calls = []

    def fake_api(path, payload=None, **kwargs):
        assert path == "graphql"
        assert payload["variables"] == {"owner": "org", "name": "repo", "number": 77}
        return {
            "data": {
                "repository": {
                    "pullRequest": {
                        "closingIssuesReferences": {
                            "nodes": [
                                {
                                    "number": 10,
                                    "url": "https://github.com/org/repo/issues/10",
                                    "title": "Issue 10",
                                    "body": "Body 10",
                                    "state": "OPEN",
                                    "updatedAt": "2026-12-20T10:00:00Z",
                                    "repository": {"nameWithOwner": "ORG/Repo"},
                                    "labels": {"nodes": [{"name": "bug"}]},
                                    "comments": {
                                        "nodes": [
                                            {
                                                "id": "c1",
                                                "author": {"login": "alice"},
                                                "body": "First note",
                                                "createdAt": "2026-12-20T10:05:00Z",
                                            }
                                        ]
                                    },
                                },
                                {
                                    "number": 20,
                                    "url": "https://github.com/other/repo/issues/20",
                                    "title": "Other repo issue",
                                    "body": "Cross-repo secret",
                                    "state": "OPEN",
                                    "updatedAt": "2026-12-20T10:00:00Z",
                                    "repository": {"nameWithOwner": "other/repo"},
                                    "labels": {"nodes": []},
                                    "comments": {"nodes": []},
                                },
                            ]
                        }
                    }
                }
            }
        }

    def fake_issue(repo, number):
        issue_calls.append((repo, number))
        if number == 999:
            raise GitHubError("GitHub GET failed (issue, HTTP 404)")
        if number == 998:
            raise GitHubError("GitHub GET failed (issue, HTTP 410)")
        if number == 55:
            return {"number": 55, "title": "Actually a PR", "pull_request": {}}
        return {
            "number": number,
            "html_url": f"https://github.com/{repo}/issues/{number}",
            "title": f"Issue {number}",
            "state": "open",
            "updated_at": "2026-12-21T08:00:00Z",
            "labels": [{"name": "enhancement"}],
            "body": f"Body {number}",
        }

    def fake_comments(repo, number):
        comment_calls.append((repo, number))
        return [
            {
                "id": number * 100 + 1,
                "user": {"login": "bob"},
                "body": f"Comment on {number}",
                "created_at": "2026-12-21T09:00:00Z",
            }
        ]

    monkeypatch.setattr(gh, "api", fake_api)
    monkeypatch.setattr(gh, "issue", fake_issue)
    monkeypatch.setattr(gh, "comments", fake_comments)

    pull = {
        "title": "Fix #10",
        "body": "Fixes #10\nCloses #11\nResolves #12\nFixes #55\nCloses #999\nResolves #998",
    }
    issues = gh.closing_issues("org/repo", 77, pull)

    assert [item["number"] for item in issues] == [10, 11, 12]
    assert issue_calls == [
        ("org/repo", 11),
        ("org/repo", 12),
        ("org/repo", 55),
        ("org/repo", 999),
        ("org/repo", 998),
    ]
    assert comment_calls == [("org/repo", 11), ("org/repo", 12)]

    expected_keys = {"number", "url", "title", "state", "updated_at", "labels", "body", "comments"}
    for item in issues:
        assert set(item.keys()) == expected_keys
    assert issues[0]["labels"] == ["bug"]
    assert issues[0]["comments"][0]["author"] == "alice"
    assert issues[1]["labels"] == ["enhancement"]
    assert issues[1]["comments"][0]["author"] == "bob"


def test_closing_issues_caps_at_5_issues_and_24kib_preserving_newest_comments(monkeypatch):
    gh = GitHub()

    monkeypatch.setattr(
        gh,
        "api",
        lambda *a, **k: {
            "data": {
                "repository": {
                    "pullRequest": {
                        "closingIssuesReferences": {
                            "nodes": [
                                {
                                    "number": 1,
                                    "url": "https://github.com/org/repo/issues/1",
                                    "title": "Issue 1",
                                    "body": "x" * (30 * 1024),
                                    "state": "OPEN",
                                    "updatedAt": "2026-12-20T10:00:00Z",
                                    "repository": {"nameWithOwner": "org/repo"},
                                    "labels": {"nodes": []},
                                    "comments": {
                                        "nodes": [
                                            {
                                                "id": f"c{idx}",
                                                "author": {"login": "dev"},
                                                "body": f"old-{idx}-" + ("c" * 1000),
                                                "createdAt": f"2026-12-20T10:0{idx}:00Z",
                                            }
                                            for idx in range(4)
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                }
            }
        },
    )

    fetched = []

    def fake_issue(repo, number):
        fetched.append(number)
        return {
            "number": number,
            "html_url": f"https://github.com/{repo}/issues/{number}",
            "title": f"Issue {number}",
            "state": "open",
            "updated_at": "2026-12-21T08:00:00Z",
            "labels": [],
            "body": f"Short body {number}",
        }

    def fake_comments(repo, number):
        return [
            {
                "id": number * 10 + idx,
                "user": {"login": "dev"},
                "body": f"issue-{number}-comment-{idx}-" + ("y" * 2000),
                "created_at": f"2026-12-21T09:0{idx}:00Z",
            }
            for idx in range(3)
        ]

    monkeypatch.setattr(gh, "issue", fake_issue)
    monkeypatch.setattr(gh, "comments", fake_comments)

    pull = {
        "title": "Fixes #1",
        "body": "Fixes #2, Fixes #3, Fixes #4, Fixes #5, Fixes #6, Fixes #7",
    }
    issues = gh.closing_issues("org/repo", 88, pull)

    assert len(issues) == 5
    assert [item["number"] for item in issues] == [1, 2, 3, 4, 5]
    assert fetched == [2, 3, 4, 5]
    assert len(json.dumps(issues).encode("utf-8")) <= 24 * 1024
    assert issues[0]["body"].endswith("\n...[truncated]")
    assert "[truncated]" in issues[0]["body"]
    assert issues[0]["comments"] == []


def test_closing_issues_trims_oldest_comments_before_newest_within_budget(monkeypatch):
    gh = GitHub()
    comments = [
        {
            "id": f"c{idx}",
            "author": {"login": "dev"},
            "body": f"comment-{idx}-" + ("z" * 4000),
            "createdAt": f"2026-12-20T10:{idx:02d}:00Z",
        }
        for idx in range(8)
    ]

    monkeypatch.setattr(
        gh,
        "api",
        lambda *a, **k: {
            "data": {
                "repository": {
                    "pullRequest": {
                        "closingIssuesReferences": {
                            "nodes": [
                                {
                                    "number": 10,
                                    "url": "https://github.com/org/repo/issues/10",
                                    "title": "Issue 10",
                                    "body": "Keep full body",
                                    "state": "OPEN",
                                    "updatedAt": "2026-12-20T10:00:00Z",
                                    "repository": {"nameWithOwner": "org/repo"},
                                    "labels": {"nodes": []},
                                    "comments": {"nodes": comments},
                                }
                            ]
                        }
                    }
                }
            }
        },
    )

    issues = gh.closing_issues("org/repo", 99)

    assert len(issues) == 1
    assert len(json.dumps(issues).encode("utf-8")) <= 24 * 1024
    assert issues[0]["body"] == "Keep full body"
    kept_ids = [comment["id"] for comment in issues[0]["comments"]]
    assert kept_ids == ["c3", "c4", "c5", "c6", "c7"]


def test_closing_issues_skips_transferred_issues_and_propagates_non_404_errors(monkeypatch):
    gh = GitHub()
    monkeypatch.setattr(
        gh,
        "api",
        lambda *a, **k: {"data": {"repository": {"pullRequest": None}}},
    )

    def fake_issue(repo, number):
        if number == 15:
            return {
                "number": 15,
                "html_url": "https://github.com/other/repo/issues/15",
                "title": "Transferred",
                "state": "open",
            }
        raise GitHubError("GitHub GET failed (issue, HTTP 500)")

    monkeypatch.setattr(gh, "issue", fake_issue)
    monkeypatch.setattr(gh, "comments", lambda *a: [])

    assert gh.closing_issues("org/repo", 1, {"body": "Fixes #15"}) == []

    with pytest.raises(GitHubError, match="HTTP 500"):
        gh.closing_issues("org/repo", 1, {"body": "Fixes #16"})


def test_closing_issues_caps_supplemental_rest_lookups_at_20(monkeypatch):
    gh = GitHub()
    monkeypatch.setattr(
        gh,
        "api",
        lambda *a, **k: {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}},
    )
    issue_calls = []

    def fake_issue(repo, number):
        issue_calls.append(number)
        raise GitHubError("GitHub GET failed (issue, HTTP 404)")

    monkeypatch.setattr(gh, "issue", fake_issue)
    monkeypatch.setattr(gh, "comments", lambda *a: [])

    body = "\n".join(f"Fixes #{idx}" for idx in range(1, 31))
    assert gh.closing_issues("org/repo", 1, {"title": "Many fixes", "body": body}) == []
    assert len(issue_calls) == 20
    assert issue_calls == list(range(1, 21))
