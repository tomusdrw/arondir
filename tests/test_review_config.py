"""Review policy must stay inside the operator's bootstrap configuration."""
from base64 import b64decode

import pytest

from arondir import review_config
from arondir.config import load
from arondir.github import GitHubError


def config_for(tmp_path, settings=""):
    path = tmp_path / "worker.toml"
    path.write_text(
        f'data_dir = "{tmp_path / "state"}"\n'
        'owner = "worker"\n'
        'allowed_repos = ["Org/*", "team/app"]\n'
        'endpoints = { default = { url = "http://localhost:9000/v1" } }\n'
        'models = { default = { endpoint = "default", model = "local" } }\n'
        'routing = { default = "default" }\n'
        + settings,
        encoding="utf-8",
    )
    return load(path)


def test_reviews_disabled_without_configuration(tmp_path):
    cfg = config_for(tmp_path)
    assert cfg["reviews"]["enabled"] is False
    assert cfg["reviews"]["trusted_repos"] == []
    assert cfg["reviews"]["auto_review_repos"] == []
    assert cfg["reviews"]["auto_review_owner"] is True
    assert cfg["reviews"]["auto_review_self"] is True
    assert cfg["reviews"]["auto_review_bots"] is False
    assert cfg["reviews"]["auto_review_drafts"] is False
    assert cfg["reviews"]["publish_checks"] is False
    assert cfg["reviews"]["config_repo"] == ""


def test_specific_trust_within_an_allowed_organization(tmp_path):
    cfg = config_for(tmp_path, '[reviews]\nenabled = true\ntrusted_repos = ["Org/App", "org/app", "TEAM/App"]')
    assert cfg["reviews"]["trusted_repos"] == ["org/app", "team/app"]
    assert cfg["reviews"]["poll_seconds"] == 30
    assert cfg["reviews"]["delay_seconds"] == 30 * 60


APP = '[github]\npr_review = "app"\n[github.app]\nid = 42\ninstallation_id = 88\n'


def test_auto_review_is_an_explicit_app_only_repository_grant(tmp_path):
    settings = '[reviews]\nenabled = true\nauto_review_repos = ["Org/App", "org/app", "TEAM/App"]'
    with pytest.raises(ValueError, match="github.pr_review"):
        config_for(tmp_path, settings)
    cfg = config_for(tmp_path, APP + settings + "\npublish_checks = true")
    assert cfg["reviews"]["publish_checks"] is True
    assert cfg["reviews"]["auto_review_repos"] == ["org/app", "team/app"]
    assert cfg["reviews"]["trusted_repos"] == []


@pytest.mark.parametrize("key", ["auto_review_owner", "auto_review_self", "auto_review_bots", "auto_review_drafts"])
def test_auto_review_filters_are_local_booleans(tmp_path, key):
    settings = APP + '[reviews]\nauto_review_repos = ["Org/App"]\n'
    config = config_for(tmp_path, settings + f"{key} = true")
    assert config["reviews"][key] is True
    with pytest.raises(ValueError, match=key):
        config_for(tmp_path, settings + f"{key} = 1")
    with pytest.raises(ValueError, match="Shared policy"):
        review_config._apply_shared(config, config["reviews"], f"[reviews]\n{key} = false")


def test_shared_policy_trusted_repos_resolves_local_groups(tmp_path):
    config = config_for(tmp_path, '[repo_groups]\ncore = ["org/app", "team/app"]\n[reviews]\nenabled = true\n')
    assert review_config._apply_shared(
        config, config["reviews"], '[reviews]\ntrusted_repos = ["group:core"]')["trusted_repos"] == ["org/app", "team/app"]


def test_shared_policy_cannot_set_auto_review_repos(tmp_path):
    config = config_for(tmp_path, '[repo_groups]\ncore = ["org/app"]\n[reviews]\nenabled = true\n')
    with pytest.raises(ValueError, match="Shared policy"):
        review_config._apply_shared(config, config["reviews"], '[reviews]\nauto_review_repos = ["group:core"]')


def test_shared_policy_unknown_group_is_rejected(tmp_path):
    config = config_for(tmp_path, '[reviews]\nenabled = true\n')
    with pytest.raises(ValueError, match="unknown group:missing"):
        review_config._apply_shared(config, config["reviews"], '[reviews]\ntrusted_repos = ["group:missing"]')


def test_auto_review_accepts_owner_wildcard_within_ceiling(tmp_path):
    cfg = config_for(tmp_path, APP + '[reviews]\nauto_review_repos = ["Org/*"]')
    assert cfg["reviews"]["auto_review_repos"] == ["org/*"]
    cfg = config_for(tmp_path, '[reviews]\ntrusted_repos = ["Org/*"]')
    assert cfg["reviews"]["trusted_repos"] == ["org/*"]


@pytest.mark.parametrize("target", ["team/other", "org/.."])
def test_auto_review_requires_allowed_targets(tmp_path, target):
    with pytest.raises(ValueError, match="reviews.auto_review_repos"):
        config_for(tmp_path, APP + f'[reviews]\nauto_review_repos = ["{target}"]')


@pytest.mark.parametrize("snippet", [
    "[reviews]\npublish_checks = 1",
    "reviews = false", "[reviews]\nenabled = 1", "[reviews]\nunknown = 3",
    "[reviews]\npoll_seconds = false", "[reviews]\npoll_seconds = 0",
    "[reviews]\ndelay_seconds = -1", "[reviews]\ninstructions = []",
    '[reviews]\ntrusted_repos = ["team/other"]',
    '[reviews]\ntrusted_repos = ["org/.."]', '[reviews]\nconfig_repo = "org/*"',
    '[reviews]\nconfig_repo = "org/.."', '[reviews]\nconfig_repo = "x@y.test/r"',
    '[reviews]\nconfig_branch = "../other"', '[reviews]\nconfig_path = "/config.toml"',
    '[reviews]\nconfig_path = "config/../worker.toml"', '[reviews]\nconfig_path = "README.md"',
])
def test_local_policy_rejects_unsafe_targets_and_mistakes(tmp_path, snippet):
    with pytest.raises(ValueError, match="reviews"):
        config_for(tmp_path, snippet)


def shared_config(tmp_path):
    return config_for(
        tmp_path, '[reviews]\nenabled = true\nconfig_repo = "admin/policies"\n'
        'config_branch = "production/eu"\nconfig_path = "worker/policy.toml"\n'
        'trusted_repos = ["Org/current"]\ninstructions = "test boundaries"\n',
    )


def file_entry(text):
    return {"mode": 0o100644, "object": {"text": text, "isTruncated": False, "byteSize": len(text.encode())}}


class PolicySource:
    def __init__(self, text):
        self.target = {"oid": "a" * 40, "file": file_entry(text)}
        self.name = "Admin/Policies"

    def api(self, path, payload):
        assert path == "graphql"
        assert payload["variables"] == {
            "owner": "admin", "name": "policies", "ref": "refs/heads/production/eu", "path": "worker/policy.toml",
            "proposal": False,
        }
        return {"data": {"repository": {"nameWithOwner": self.name, "ref": {"target": self.target}}}}


def test_load_live_policy_each_poll_without_mutating_local_policy(tmp_path):
    config = shared_config(tmp_path)
    source = PolicySource('[reviews]\ntrusted_repos = ["org/new"]\ndelay_seconds = 22\n')
    current = review_config.effective_reviews(config, source)
    assert current["delay_seconds"] == 22
    assert current["trusted_repos"] == ["org/new"]
    assert current["instructions"] == "test boundaries"
    source.target["file"] = file_entry('[reviews]\nenabled = false\n')
    assert review_config.effective_reviews(config, source)["enabled"] is False
    assert config["reviews"]["enabled"] is True
    assert config["reviews"]["trusted_repos"] == ["org/current"]
    config["reviews"]["enabled"] = False
    assert review_config.effective_reviews(config, None)["enabled"] is False


@pytest.mark.parametrize("text", [
    '[reviews]\npublish_checks = true',
    '[reviews]\nauto_review_repos = ["org/new"]',
    "allowed_repos = ['extra/*']\n[reviews]", "[other]", "",
    '[reviews]\nconfig_repo = "other/elevated"', "[reviews]\nconfig_path = 'new.toml'",
    '[reviews]\ntrusted_repos = ["another/project"]', "[reviews]\npoll_seconds = 1",
    '[reviews]\nchecks = ["make check"]', '[reviews]\ndelay_seconds = -10',
    "[reviews]\ninstructions = 'private", pytest.param("[reviews]\n#" + ("x" * 65536), id="oversize"),
])
def test_untrusted_or_invalid_remote_settings_never_fall_back_to_local_trust(tmp_path, text):
    with pytest.raises(ValueError) as error:
        review_config.effective_reviews(shared_config(tmp_path), PolicySource(text))
    assert "private" not in str(error.value)


@pytest.mark.parametrize("fault", ["truncated", "missing", "symlink", "renamed", "unavailable"])
def test_shared_policy_fails_closed_when_branch_or_file_cannot_be_verified(tmp_path, fault):
    source = PolicySource("[reviews]")
    if fault == "truncated":
        source.target["file"]["object"]["isTruncated"] = True
    if fault == "missing":
        source.target["file"] = None
    if fault == "symlink":
        source.target["file"]["mode"] = 0o120000
    if fault == "renamed":
        source.name = "outside/policies"
    if fault == "unavailable":
        source.target = None
    with pytest.raises(GitHubError):
        review_config.effective_reviews(shared_config(tmp_path), source)


class ProposalRemote:
    """A two-branch repository that can lose one write response after accepting it."""

    def __init__(self, fail_after, login="worker"):
        self.actor = login
        self.base = "production/eu"
        self.repo = "admin/policies"
        self.branches = {self.base: {"oid": "a" * 40, "file": None}}
        self.pr = None
        self.writes = []
        self.fail_after = fail_after

    def _accept(self, operation):
        self.writes.append(operation)
        if self.fail_after == operation:
            raise TimeoutError("lost response")

    def login(self):
        return self.actor

    def api(self, path, payload=None):
        if path == f"repos/{self.repo}/commits/" + "b" * 40:
            return {"author": {"login": self.actor}}
        if path == f"repos/{self.repo}/git/refs":
            assert payload["ref"].startswith("refs/heads/")
            name = payload["ref"].removeprefix("refs/heads/")
            assert name not in self.branches
            assert payload["sha"] == self.branches[self.base]["oid"]
            self.branches[name] = self.branches[self.base].copy()
            self._accept("branch")
            return {"ref": payload["ref"], "object": {"sha": payload["sha"]}}
        assert path == "graphql"
        variables = payload["variables"]
        if "createCommitOnBranch" in payload["query"]:
            value = variables["input"]
            assert value["branch"]["repositoryNameWithOwner"] == self.repo
            name = value["branch"]["branchName"]
            assert name != self.base
            assert value["expectedHeadOid"] == self.branches[name]["oid"]
            [item] = value["fileChanges"]["additions"]
            assert item["path"] == "worker/policy.toml"
            text = b64decode(item["contents"]).decode()
            self.branches[name] = {
                "file": file_entry(text), "oid": "b" * 40, "changedFilesIfAvailable": 1,
                "parents": {"nodes": [{"oid": value["expectedHeadOid"]}]},
                "author": {"user": None if self.actor.endswith("[bot]") else {"login": self.actor}},
            }
            self._accept("commit")
            return {"data": {"createCommitOnBranch": {"commit": {"oid": "b" * 40}}}}
        target = self.branches.get(variables["ref"].removeprefix("refs/heads/"))
        ref = {"target": target} if target else None
        return {"data": {"repository": {"nameWithOwner": self.repo, "ref": ref}}}

    def open_pull(self, repo, branch, base):
        assert repo == self.repo
        assert base == self.base
        if self.pr and self.pr["head"]["ref"] == branch:
            return self.pr

    def create_pull(self, repo, payload):
        assert repo == self.repo
        assert payload["base"] == self.base
        head = payload["head"]
        assert head != self.base
        self.pr = {
            "html_url": f"https://github.com/{repo}/pull/{3 + self.writes.count('pull')}", "state": "open",
            "user": {"login": self.actor}, "base": {"ref": self.base},
            "head": {"ref": head, "repo": {"full_name": repo}, "sha": self.branches[head]["oid"]},
        }
        self._accept("pull")
        return self.pr


@pytest.mark.parametrize("stage", ["branch", "commit", "pull"])
def test_resuming_config_proposal_after_each_github_write_is_idempotent(tmp_path, stage):
    config = shared_config(tmp_path)
    source = ProposalRemote(stage)
    file = tmp_path / "proposed.toml"
    content = '[reviews]\ntrusted_repos = ["Org/widget"]\ninstructions = "żółć"\n'
    file.write_text(content)
    with pytest.raises(TimeoutError, match="lost response"):
        review_config.propose_reviews(config, source, file)
    # The configured branch may have advanced while the worker was offline.
    source.branches[source.base]["oid"] = "c" * 40
    url = review_config.propose_reviews(shared_config(tmp_path), source, file)
    assert url == "https://github.com/admin/policies/pull/3"
    assert review_config.propose_reviews(config, source, file) == url
    assert source.writes == ["branch", "commit", "pull"]
    assert source.branches[source.base]["file"] is None
    assert source.branches[source.pr["head"]["ref"]]["file"] == file_entry(content)


def test_config_proposal_recovers_bot_commit_without_graphql_user(tmp_path, monkeypatch):
    source = ProposalRemote("commit", login="green-elf[bot]")
    monkeypatch.setattr(review_config, "app_for", lambda config, task: source if task == "propose_config" else None)
    config = shared_config(tmp_path)
    file = tmp_path / "proposed.toml"
    file.write_text("[reviews]\nenabled = false\n")
    with pytest.raises(TimeoutError):
        review_config.propose_reviews(config, source, file)
    assert review_config.propose_reviews(config, source, file) == "https://github.com/admin/policies/pull/3"
    assert source.writes == ["branch", "commit", "pull"]


@pytest.mark.parametrize("stage", ["branch", "commit", "pull"])
@pytest.mark.parametrize("original, replacement", [("worker", "elf[bot]"), ("elf[bot]", "worker")])
def test_switching_accounts_does_not_duplicate_a_policy_proposal(tmp_path, monkeypatch, stage, original, replacement):
    source = ProposalRemote(stage, login=original)
    monkeypatch.setattr(review_config, "app_for", lambda *_: source if source.actor.endswith("[bot]") else None)
    config = shared_config(tmp_path)
    file = tmp_path / "proposed.toml"
    file.write_text("[reviews]\nenabled = false\n")
    with pytest.raises(TimeoutError):
        review_config.propose_reviews(config, source, file)
    writes = source.writes.copy()
    source.fail_after = None
    source.actor = replacement
    with pytest.raises(GitHubError, match="previous GitHub identity"):
        review_config.propose_reviews(config, source, file)
    assert source.writes == writes

    source.actor = original
    assert review_config.propose_reviews(config, source, file).endswith("/pull/3")
    assert source.writes == ["branch", "commit", "pull"]
    source.pr["state"] = "closed"
    source.actor = replacement
    assert review_config.propose_reviews(config, source, file).endswith("/pull/4")


def test_config_proposal_refuses_unrelated_commit_on_resume(tmp_path):
    source = ProposalRemote("commit")
    file = tmp_path / "proposed.toml"
    file.write_text("[reviews]\nenabled = false\n")
    with pytest.raises(TimeoutError):
        review_config.propose_reviews(shared_config(tmp_path), source, file)
    for branch in source.branches.keys() - {source.base}:
        source.branches[branch]["changedFilesIfAvailable"] = 2
    with pytest.raises(GitHubError):
        review_config.propose_reviews(shared_config(tmp_path), source, file)
    assert source.writes == ["branch", "commit"]


def test_closed_proposal_can_be_proposed_again_from_current_base(tmp_path):
    config = shared_config(tmp_path)
    source = ProposalRemote(None)
    file = tmp_path / "proposed.toml"
    file.write_text("[reviews]\nenabled = false\n")
    review_config.propose_reviews(config, source, file)
    old_branch = source.pr["head"]["ref"]
    source.pr["state"] = "closed"
    source.branches[source.base]["oid"] = "c" * 40
    source.fail_after = "pull"
    with pytest.raises(TimeoutError):
        review_config.propose_reviews(config, source, file)
    assert review_config.propose_reviews(config, source, file) == "https://github.com/admin/policies/pull/4"
    assert source.pr["head"]["ref"] != old_branch
    assert source.writes == ["branch", "commit", "pull"] * 2


def test_merged_policy_already_in_effect_does_not_return_an_archived_pr(tmp_path):
    config = shared_config(tmp_path)
    source = ProposalRemote(None)
    file = tmp_path / "proposed.toml"
    file.write_text("[reviews]\nenabled = false\n")
    review_config.propose_reviews(config, source, file)
    source.pr["state"] = "closed"
    source.branches[source.base] = source.branches.pop(source.pr["head"]["ref"])
    with pytest.raises(ValueError, match="already in effect"):
        review_config.propose_reviews(config, source, file)
    assert source.writes == ["branch", "commit", "pull"]


def test_resuming_after_pr_creation_checks_that_the_proposal_still_matches(tmp_path):
    config = shared_config(tmp_path)
    source = ProposalRemote("pull")
    file = tmp_path / "proposed.toml"
    file.write_text("[reviews]\nenabled = false\n")
    with pytest.raises(TimeoutError):
        review_config.propose_reviews(config, source, file)
    source.branches[source.pr["head"]["ref"]].update(oid="f" * 40, file=file_entry("[reviews]\nenabled = true\n"))
    source.pr["head"]["sha"] = "f" * 40
    with pytest.raises(GitHubError):
        review_config.propose_reviews(config, source, file)
    assert source.writes == ["branch", "commit", "pull"]


def test_generated_branch_must_never_target_the_policy_base(tmp_path, monkeypatch):
    config = shared_config(tmp_path)
    source = ProposalRemote(None)
    fixed = review_config.uuid.uuid4()
    monkeypatch.setattr(review_config.uuid, "uuid4", lambda: fixed)
    branch = f"arondir/config-{fixed.hex}"
    source.branches[branch] = source.branches.pop(source.base)
    source.base = config["reviews"]["config_branch"] = branch
    file = tmp_path / "proposed.toml"
    file.write_text("[reviews]\nenabled = false\n")
    with pytest.raises(ValueError, match="branch"):
        review_config.propose_reviews(config, source, file)
    assert source.writes == []


def test_proposal_generation_refuses_a_mismatched_sha_in_the_github_response(tmp_path):
    source = ProposalRemote(None)
    create = source.create_pull

    def create_after_external_change(repo, payload):
        response = create(repo, payload)
        response["head"]["sha"] = "c" * 40
        return response

    source.create_pull = create_after_external_change
    file = tmp_path / "proposed.toml"
    file.write_text("[reviews]\nenabled = false\n")
    with pytest.raises(GitHubError):
        review_config.propose_reviews(shared_config(tmp_path), source, file)


def test_never_upload_local_secrets_or_invalid_remote_policy(tmp_path):
    config = shared_config(tmp_path)
    source = ProposalRemote(None)
    with pytest.raises(ValueError):
        review_config.propose_reviews(config, source, tmp_path / "worker.toml")
    file = tmp_path / "proposed.toml"
    file.write_text('[reviews]\ntrusted_repos = ["bad/app"]\n')
    with pytest.raises(ValueError):
        review_config.propose_reviews(config, source, file)
    assert source.writes == []


def test_review_rules_dir_and_max_passes_defaults_and_resolution(tmp_path):
    cfg = config_for(tmp_path)
    assert cfg["reviews"]["rules_dir"] == str(tmp_path / "reviews")
    assert cfg["reviews"]["max_passes"] == 4
    assert cfg["reviews"]["max_diff_chunks"] == 3
    assert cfg["reviews"]["min_confidence"] == "low"
    assert cfg["_review_rules_dir_explicit"] is False

    custom = config_for(
        tmp_path,
        '[reviews]\nrules_dir = "custom-rules"\nmax_passes = 6\nmax_diff_chunks = 5\nmin_confidence = "medium"\n',
    )
    assert custom["reviews"]["rules_dir"] == str(tmp_path / "custom-rules")
    assert custom["reviews"]["max_passes"] == 6
    assert custom["reviews"]["max_diff_chunks"] == 5
    assert custom["reviews"]["min_confidence"] == "medium"
    assert custom["_review_rules_dir_explicit"] is True

    high = config_for(tmp_path, '[reviews]\nmin_confidence = "high"\n')
    assert high["reviews"]["min_confidence"] == "high"

    disabled = config_for(tmp_path, '[reviews]\nrules_dir = "  "\n')
    assert disabled["reviews"]["rules_dir"] == ""
    assert disabled["_review_rules_dir_explicit"] is False


@pytest.mark.parametrize("snippet", [
    '[reviews]\nrules_dir = 123\n',
    '[reviews]\nrules_dir = "bad\\u0000path"\n',
    '[reviews]\nmax_passes = 0\n',
    '[reviews]\nmax_passes = 7\n',
    '[reviews]\nmax_passes = true\n',
    '[reviews]\nmax_diff_chunks = 0\n',
    '[reviews]\nmax_diff_chunks = 7\n',
    '[reviews]\nmax_diff_chunks = true\n',
    '[reviews]\nmin_confidence = "strict"\n',
    '[reviews]\nmin_confidence = ""\n',
    '[reviews]\nmin_confidence = 1\n',
    '[reviews]\nmin_confidence = true\n',
])
def test_review_rules_dir_and_max_passes_validation(tmp_path, snippet):
    with pytest.raises(ValueError, match="reviews"):
        config_for(tmp_path, snippet)


def test_shared_review_policy_cannot_set_rules_dir_or_max_passes(tmp_path):
    cfg = config_for(tmp_path)
    for snippet in (
        '[reviews]\nrules_dir = "/etc"\n',
        '[reviews]\nmax_passes = 6\n',
        '[reviews]\nmin_confidence = "medium"\n',
    ):
        with pytest.raises(ValueError, match="Shared policy"):
            review_config._apply_shared(cfg, cfg["reviews"], snippet)


def test_config_schema_accepts_min_confidence_and_max_diff_chunks():
    from arondir.config_schema import validate_fields

    validate_fields({
        "owner": "worker",
        "allowed_repos": ["org/app"],
        "endpoints": {"default": {"url": "http://localhost:9000/v1"}},
        "models": {"default": {"endpoint": "default", "model": "local"}},
        "routing": {"default": "default"},
        "reviews": {"max_diff_chunks": 4, "min_confidence": "medium"},
    })
    with pytest.raises(ValueError, match="min_confidence"):
        validate_fields({
            "owner": "worker",
            "allowed_repos": ["org/app"],
            "endpoints": {"default": {"url": "http://localhost:9000/v1"}},
            "models": {"default": {"endpoint": "default", "model": "local"}},
            "routing": {"default": "default"},
            "reviews": {"min_confidence": "strict"},
        })
