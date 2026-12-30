"""GitHub API helpers used by the pending re-review notice."""
import pytest

from arondir.github import GitHub


def test_update_issue_comment_patches_body(monkeypatch):
    client = GitHub()
    calls = []

    def api(path, payload, **kwargs):
        calls.append((path, payload, kwargs))
        return {"id": 42, "body": payload["body"]}

    monkeypatch.setattr(client, "api", api)
    assert client.update_issue_comment("acme/lib", 42, "updated")["body"] == "updated"
    assert calls == [("repos/acme/lib/issues/comments/42", {"body": "updated"},
                      {"method": "PATCH", "endpoint": "issue_comment_update"})]


@pytest.mark.parametrize("comment_id", [0, -1, "42", 1.5, None, True])
def test_update_issue_comment_rejects_invalid_ids(comment_id):
    with pytest.raises(ValueError, match="Invalid GitHub comment ID"):
        GitHub().update_issue_comment("acme/lib", comment_id, "updated")


def test_comment_reactions_lists_reactions_for_comment(monkeypatch):
    client = GitHub()
    calls = []

    def items(path, **kwargs):
        calls.append((path, kwargs))
        return [{"content": "rocket", "user": {"login": "maintainer"}}]

    monkeypatch.setattr(client, "_items", items)
    assert client.comment_reactions("acme/lib", 42)[0]["content"] == "rocket"
    assert calls == [("repos/acme/lib/issues/comments/42/reactions",
                      {"endpoint": "comment_reactions"})]
