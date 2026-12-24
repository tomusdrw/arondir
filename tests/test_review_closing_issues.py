"""Tests for same-repository closing issue discovery and bounding."""
import json
import re
import time

import pytest

from arondir.github import GitHub, GitHubError, parse_closing_issue_numbers


def _issue_node(repo: str, number: int, *, body: str = "", labels=(), comments=(), state: str = "OPEN", url: str | None = None):
    return {
        "number": number,
        "url": url or f"https://github.com/{repo}/issues/{number}",
        "title": f"Issue {number}",
        "body": body or f"Body {number}",
        "state": state,
        "updatedAt": "2026-12-21T08:00:00Z",
        "repository": {"nameWithOwner": repo},
        "labels": {"nodes": [{"name": name} for name in labels]},
        "comments": {"nodes": list(comments)},
    }


def _extract_batch_aliases(query: str) -> dict[str, int]:
    return {
        alias: int(num)
        for alias, num in re.findall(r"\b(i\d+)\s*:\s*issue\(number:\s*(\d+)\)", query)
    }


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


def test_parse_closing_issue_numbers_handles_adversarial_long_backtick_and_fence_runs_linearly():
    adversarial_inline_backticks = "Note: " + ("`" * 50_000) + " Fixes #123"
    adversarial_unclosed_fence = ("`" * 50_000) + "\nFixes #999\n"
    adversarial_fences = ("```x " * 10_000) + "\nFixes #456\n"
    adversarial_tildes = ("~~~x " * 10_000) + "\nCloses #789\n"

    start = time.monotonic()
    assert parse_closing_issue_numbers("org/repo", adversarial_inline_backticks) == [123]
    assert parse_closing_issue_numbers("org/repo", adversarial_unclosed_fence) == []
    assert parse_closing_issue_numbers("org/repo", adversarial_fences) == [456]
    assert parse_closing_issue_numbers("org/repo", adversarial_tildes) == [789]
    elapsed = time.monotonic() - start
    assert elapsed < 0.5


def test_closing_issues_merges_graphql_and_batched_keywords_same_repo_only(monkeypatch):
    gh = GitHub()
    graphql_calls = []

    def fail_rest(*args, **kwargs):
        raise AssertionError("Supplemental closing-issue lookups must use batched GraphQL, not REST N+1")

    def fake_api(path, payload=None, **kwargs):
        assert path == "graphql"
        graphql_calls.append(payload)
        query = payload["query"]
        if "closingIssuesReferences" in query:
            assert payload["variables"] == {"owner": "org", "name": "repo", "number": 77}
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "closingIssuesReferences": {
                                "nodes": [
                                    _issue_node(
                                        "ORG/Repo",
                                        10,
                                        labels=["bug"],
                                        comments=[{
                                            "id": "c1",
                                            "author": {"login": "alice"},
                                            "body": "First note",
                                            "createdAt": "2026-12-20T10:05:00Z",
                                        }],
                                    ),
                                    _issue_node("other/repo", 20, body="Cross-repo secret"),
                                ]
                            }
                        }
                    }
                }
            }
        aliases = _extract_batch_aliases(query)
        assert list(aliases.values()) == [11, 12, 55, 999, 998]
        assert "comments(first: 20)" in query
        repo_data = {}
        errors = []
        for alias, num in aliases.items():
            if num in (55, 999, 998):
                repo_data[alias] = None
                errors.append({"type": "NOT_FOUND", "path": ["repository", alias], "message": f"Missing {num}"})
            else:
                repo_data[alias] = _issue_node(
                    "org/repo",
                    num,
                    labels=["enhancement"],
                    comments=[{
                        "id": f"c{num}",
                        "author": {"login": "bob"},
                        "body": f"Comment on {num}",
                        "createdAt": "2026-12-21T09:00:00Z",
                    }],
                )
        return {"data": {"repository": repo_data}, "errors": errors}

    monkeypatch.setattr(gh, "api", fake_api)
    monkeypatch.setattr(gh, "issue", fail_rest)
    monkeypatch.setattr(gh, "comments", fail_rest)

    pull = {
        "title": "Fix #10",
        "body": "Fixes #10\nCloses #11\nResolves #12\nFixes #55\nCloses #999\nResolves #998",
    }
    issues = gh.closing_issues("org/repo", 77, pull)

    assert len(graphql_calls) == 2
    assert [item["number"] for item in issues] == [10, 11, 12]

    expected_keys = {"number", "url", "title", "state", "updated_at", "labels", "body", "comments"}
    for item in issues:
        assert set(item.keys()) == expected_keys
    assert issues[0]["labels"] == ["bug"]
    assert issues[0]["comments"][0]["author"] == "alice"
    assert issues[1]["labels"] == ["enhancement"]
    assert issues[1]["comments"][0]["author"] == "bob"


def test_closing_issues_caps_at_5_issues_and_24kib_preserving_newest_comments(monkeypatch):
    gh = GitHub()

    def fake_api(path, payload=None, **kwargs):
        query = payload["query"]
        if "closingIssuesReferences" in query:
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "closingIssuesReferences": {
                                "nodes": [
                                    _issue_node(
                                        "org/repo",
                                        1,
                                        body="x" * (30 * 1024),
                                        comments=[
                                            {
                                                "id": f"c{idx}",
                                                "author": {"login": "dev"},
                                                "body": f"old-{idx}-" + ("c" * 1000),
                                                "createdAt": f"2026-12-20T10:0{idx}:00Z",
                                            }
                                            for idx in range(4)
                                        ],
                                    )
                                ]
                            }
                        }
                    }
                }
            }
        aliases = _extract_batch_aliases(query)
        return {
            "data": {
                "repository": {
                    alias: _issue_node(
                        "org/repo",
                        num,
                        body=f"Short body {num}",
                        comments=[
                            {
                                "id": f"{num}-{idx}",
                                "author": {"login": "dev"},
                                "body": f"issue-{num}-comment-{idx}-" + ("y" * 2000),
                                "createdAt": f"2026-12-21T09:0{idx}:00Z",
                            }
                            for idx in range(3)
                        ],
                    )
                    for alias, num in aliases.items()
                }
            }
        }

    monkeypatch.setattr(gh, "api", fake_api)

    pull = {
        "title": "Fixes #1",
        "body": "Fixes #2, Fixes #3, Fixes #4, Fixes #5, Fixes #6, Fixes #7",
    }
    issues = gh.closing_issues("org/repo", 88, pull)

    assert len(issues) == 5
    assert [item["number"] for item in issues] == [1, 2, 3, 4, 5]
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
                            "nodes": [_issue_node("org/repo", 10, body="Keep full body", comments=comments)]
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


def test_closing_issues_skips_transferred_issues_and_propagates_non_not_found_errors(monkeypatch):
    gh = GitHub()

    def fake_api(path, payload=None, **kwargs):
        query = payload["query"]
        if "closingIssuesReferences" in query:
            return {"data": {"repository": {"pullRequest": None}}}
        aliases = _extract_batch_aliases(query)
        if 15 in aliases.values():
            return {
                "data": {
                    "repository": {
                        "i0": _issue_node(
                            "other/repo",
                            15,
                            url="https://github.com/other/repo/issues/15",
                        )
                    }
                }
            }
        return {
            "data": {"repository": {"i0": None}},
            "errors": [{"type": "INTERNAL", "path": ["repository", "i0"], "message": "HTTP 500"}],
        }

    monkeypatch.setattr(gh, "api", fake_api)

    assert gh.closing_issues("org/repo", 1, {"body": "Fixes #15"}) == []

    with pytest.raises(GitHubError, match="HTTP 500"):
        gh.closing_issues("org/repo", 1, {"body": "Fixes #16"})


def test_closing_issues_batches_at_most_20_candidates_and_bounds_comments_to_20(monkeypatch):
    gh = GitHub()
    batch_queries = []

    def fake_api(path, payload=None, **kwargs):
        query = payload["query"]
        if "closingIssuesReferences" in query:
            return {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}}
        batch_queries.append(query)
        aliases = _extract_batch_aliases(query)
        return {
            "data": {"repository": {alias: None for alias in aliases}},
            "errors": [
                {"type": "NOT_FOUND", "path": ["repository", alias], "message": "not found"}
                for alias in aliases
            ],
        }

    monkeypatch.setattr(gh, "api", fake_api)
    monkeypatch.setattr(
        gh,
        "comments",
        lambda *a, **k: (_ for _ in ()).throw(GitHubError("Issue has over 2000 comments")),
    )

    body = "\n".join(f"Fixes #{idx}" for idx in range(1, 31))
    assert gh.closing_issues("org/repo", 1, {"title": "Many fixes", "body": body}) == []
    assert len(batch_queries) == 1
    aliases = _extract_batch_aliases(batch_queries[0])
    assert list(aliases.values()) == list(range(1, 21))
    assert "comments(first: 20)" in batch_queries[0]
