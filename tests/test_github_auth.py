"""GitHub identity selection and controller-only installation credentials."""
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from arondir import cli
from arondir.assigned_prs import assigned_jobs
from arondir.config import load
from arondir.coordination import Store
from arondir.github import GitHub, GitHubError
from arondir.github_auth import GitHubApp, MissingInstallationError, _installation, app_for
from arondir.inbox import InboxClient
from arondir.review_watch import poll_reviews
from arondir.targetgit import TargetGitError
from arondir.workflow import Workflow, WorkflowError

APP = """
[github.app]
id = 42
installation_id = 123
"""
KEY = "ARONDIR_GITHUB_APP_PRIVATE_KEY"


def settings(root, extra=""):
    path = root / "config.toml"
    path.write_text(
        'owner = "worker"\nallowed_repos = ["acme/*"]\n'
        'endpoints = { default = { url = "http://localhost" } }\n'
        'models = { default = { endpoint = "default", model = "local" } }\n'
        'routing = { default = "default" }\n'
        f'data_dir = "{root}"\n' + extra
    )
    return load(path)


def test_user_default_and_per_task_overrides(tmp_path):
    assert app_for(settings(tmp_path), "pr_review") is None
    config = settings(tmp_path, '[github]\ndefault = "app"\nimplementation = "user"\n' + APP)
    assert app_for(config, "implementation") is None
    for task in ("pr_review", "pr_maintenance", "autoresearch", "specs", "propose_config"):
        assert isinstance(app_for(config, task), GitHubApp)


@pytest.mark.parametrize("extra", [
    'github = "app"', '[github]\npr_reveiw = "app"', '[github]\nimplementation = "bot"',
    '[github]\npr_review = "app"', '[github]\npr_review = false',
    APP.replace("42", "true"), APP.replace("123", "0"), APP + 'private_key = "never-inline"',
    APP + 'private_key_file = ""', APP + 'private_key_env = "not-valid"',
    APP + 'private_key_file = "key.pem"\nprivate_key_env = "BOTH"',
])
def test_bad_github_config_fails_at_load(tmp_path, extra):
    with pytest.raises(ValueError, match="github"):
        settings(tmp_path, extra)


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def app_config(tmp_path, monkeypatch, signing_key):
    _installation.cache_clear()
    real_run = subprocess.run

    def local_only(argv, **kwargs):
        assert argv[0] == "git" and not any("https://" in arg for arg in argv)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", local_only)
    cfg = settings(tmp_path, '[github]\npr_review = "app"\n' + APP)
    pem = signing_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ).decode()
    monkeypatch.setenv(KEY, pem.replace("\n", "\\n"))
    monkeypatch.setenv("GH_TOKEN", "personal")
    monkeypatch.setenv("GITHUB_TOKEN", "other-personal")
    calls = []

    def request(self, method, path, bearer):
        if path == "/users/green-elf%5Bbot%5D":
            assert method == "GET" and bearer.startswith("installation-")
            return {"id": 789, "type": "Bot", "login": "green-elf[bot]"}
        claims = jwt.decode(bearer, signing_key.public_key(), algorithms=["RS256"], issuer="42")
        assert 0 < claims["exp"] - claims["iat"] <= 660
        calls.append((method, path))
        if path == "/app":
            return {"id": 42, "slug": "green-elf"}
        assert (method, path) == ("POST", "/app/installations/123/access_tokens")
        return {"token": f"installation-{len(calls)}", "expires_at": datetime.fromtimestamp(
            claims["iat"] + 3660, UTC).isoformat()}

    monkeypatch.setattr(GitHubApp, "_request", request)
    yield cfg, calls
    _installation.cache_clear()


def test_installation_token_reuse_refresh_and_separate_subprocess_env(app_config, monkeypatch):
    config, calls = app_config
    app = app_for(config, "pr_review")
    gh = GitHub(app=app)
    assert gh.login() == "green-elf[bot]"
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "[]", ""))
    monkeypatch.setattr(subprocess, "run", run)
    gh.review_requests("worker")
    first = run.call_args.kwargs["env"]
    assert first["GH_TOKEN"] == "installation-2"
    assert "GITHUB_TOKEN" not in first and KEY not in first
    assert "installation" not in str(run.call_args.args)
    assert app_for(config, "pr_review").token() == "installation-2"
    assert len(calls) == 2
    app._tokens[123] = (app._tokens[123][0], 0)
    gh.api("graphql", {"query": "query { viewer { login } }"})
    assert run.call_args.kwargs["env"]["GH_TOKEN"] == "installation-4"
    assert os.environ["GH_TOKEN"] == "personal"
    GitHub().api("user")
    assert run.call_args.kwargs["env"]["GH_TOKEN"] == "personal"
    assert KEY not in run.call_args.kwargs["env"]


def test_assigned_pull_uses_maintenance_app_but_searches_for_owner(app_config, monkeypatch):
    config, _ = app_config
    config["github"].update(pr_maintenance="app", pr_review="user")
    config["pr_maintenance"] = {"auto_merge_assigned_prs": ["acme/lib"], "trusted_review_bots": []}
    run = Mock(side_effect=[
        subprocess.CompletedProcess([], 0, 'HTTP/2.0 200 OK\n\n[{"number":7,"pull_request":{}}]', ""),
        subprocess.CompletedProcess([], 0, json.dumps({
            "id": 100, "number": 7, "html_url": "https://github.com/acme/lib/pull/7",
            "state": "open", "draft": False, "assignees": [{"login": "green-elf[bot]"}],
            "head": {"repo": {"full_name": "acme/lib"}}, "base": {"repo": {"full_name": "acme/lib"}},
        }), ""),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    worker = Workflow(config, None, Mock())
    job, = assigned_jobs(worker, set())
    worker.monitor(job)
    discovery, live_pull = run.call_args_list
    assert "assignee=worker" in discovery.args[0][4]
    assert live_pull.args[0][4] == "repos/acme/lib/pulls/7"
    assert all(call.kwargs["env"]["GH_TOKEN"] == "installation-2" for call in run.call_args_list)
    assert job.meta["status"] == "withdrawn"


def test_worker_and_editor_share_one_token_refresh(app_config):
    cfg, calls = app_config
    cfg["github"]["specs"] = "app"
    start = Barrier(2, timeout=5)

    def request_token(task):
        app = app_for(cfg, task)
        start.wait()
        return app.token()

    with ThreadPoolExecutor(max_workers=2) as pool:
        tokens = list(pool.map(request_token, ["pr_review", "specs"]))
    assert tokens == ["installation-2", "installation-2"]
    assert len(calls) == 2


def test_late_401_does_not_discard_a_replacement_token(app_config, monkeypatch):
    cfg, calls = app_config
    app = app_for(cfg, "pr_review")

    def reject_old_token(argv, **kwargs):
        assert kwargs["env"]["GH_TOKEN"] == "installation-2"
        app._tokens[123] = (app._tokens[123][0], 0)
        assert app.token() == "installation-4"
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 401")

    monkeypatch.setattr(subprocess, "run", reject_old_token)
    with pytest.raises(GitHubError, match="401"):
        GitHub(app=app).pull("acme/lib", 1)
    assert app.token() == "installation-4"
    assert len(calls) == 4


def test_bot_lookup_invalidates_rejected_installation_token(monkeypatch):
    app = GitHubApp(42, 123, None, 90)
    monkeypatch.setattr(app, "_jwt", lambda: "signed")
    conn = Mock()
    monkeypatch.setattr("http.client.HTTPSConnection", conn)

    def response(status, **fields):
        result = Mock(status=status)
        result.read.return_value = json.dumps(fields).encode()
        return result

    def issuance(token):
        return [response(200, id=42, slug="elf"), response(201, token=token, expires_at="2099-01-01T00:00:00Z")]

    conn.return_value.getresponse.side_effect = [
        *issuance("expired"), response(401), *issuance("fresh"), response(200, login="elf[bot]", type="Bot", id=17),
    ]
    with pytest.raises(GitHubError, match="401"):
        _ = app.commit_email
    assert app.commit_email == "17+elf[bot]@users.noreply.github.com"
    assert conn.return_value.request.call_args.kwargs["headers"]["Authorization"] == "Bearer fresh"


def test_invalid_key_never_uses_user_credentials(tmp_path, monkeypatch):
    cfg = settings(tmp_path, '[github]\ndefault = "app"\n' + APP + 'private_key_file = "test.pem"')
    (tmp_path / "test.pem").write_text("private-key-sentinel")
    monkeypatch.setenv("GH_TOKEN", "personal")
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="private key") as caught:
        GitHub(app=app_for(cfg, "pr_review")).api("repos/acme/lib")
    assert "sentinel" not in str(caught.value)
    run.assert_not_called()


def test_mixed_worker_selects_the_actor_for_all_dispatch_paths(app_config):
    config, calls = app_config
    config["github"]["autoresearch"] = "app"
    user = Mock()
    user.login.return_value = "wrong-user"
    worker = Workflow(config, None, Mock(), github=user)
    seen = []

    def record(job):
        seen.append((worker.github.login(), worker.actor))
        return True

    for kind in ("pr_review", "implementation", "pr_maintenance", "autoresearch"):
        worker.register_handler(kind, run_fn=record, eligible_fn=record, monitor_fn=record)

    job = SimpleNamespace(meta={"target_repo": "acme/lib", "work_type": "review"}, local={})
    assert worker.eligible(job)
    job.meta["work_type"] = "implementation"
    with pytest.raises(WorkflowError, match="does not match"):
        worker.eligible(job)
    user.login.return_value = "worker"
    for work_type in ("implementation", "pr_review", "pr_maintenance", "autoresearch"):
        job.meta["work_type"] = work_type
        assert worker.eligible(job)
        worker.run(job)
        worker.monitor(job)
    bot = ("green-elf[bot]", "green-elf[bot]")
    personal = ("worker", "worker")
    assert seen == [bot] + [personal] * 3 + [bot] * 3 + [personal] * 3 + [bot] * 3
    assert len(calls) == 2


def test_review_requests_use_owner_but_recovery_checks_the_actor(app_config, monkeypatch):
    cfg, _ = app_config
    worker = Workflow(cfg, None, Mock())
    job = SimpleNamespace(meta={"target_repo": "acme/lib", "work_type": "pr_review",
                                "source_pr_url": "https://github.com/acme/lib/pull/7"},
                          local={}, save_local=Mock(), update=Mock(), key="k")
    job.update.side_effect = job.meta.update
    pull = {"state": "open", "user": {"login": "dev"}, "requested_reviewers": [{"login": "worker"}],
            "head": {"sha": "a" * 40}, "base": {"ref": "main", "sha": "b" * 40}}
    monkeypatch.setattr(GitHub, "pull", lambda *args: pull)
    reviews = []
    monkeypatch.setattr(GitHub, "reviews", lambda *args: reviews)
    submit = Mock()
    monkeypatch.setattr(GitHub, "review", submit)
    assert worker.eligible(job)
    with worker.github_task("pr_review"):
        worker._intent(job, "review", marker="unique", sha=pull["head"]["sha"], evidence="old",
                       base=pull["base"], terminal=True, outcome="commented", payload={})
    review = {"body": "unique", "commit_id": pull["head"]["sha"], "state": "COMMENTED"}
    reviews.extend([{**review, "user": {"login": author}, "html_url": job.meta["source_pr_url"]
                    + f"#pullrequestreview-{i}"} for i, author in enumerate(("worker", "green-elf[bot]"), 1)])
    Workflow(cfg, None, Mock()).monitor(job)
    assert job.update.call_args.kwargs["review_url"].endswith("review-2")
    submit.assert_not_called()


@pytest.mark.parametrize("source", ["manual", "mcp"])
def test_explicit_app_review_can_publish_on_owner_pr(app_config, tmp_path, monkeypatch, source):
    cfg, _ = app_config
    cfg["mcp"]["enabled"] = True
    cfg["allowed_repos"] = ["example-org/widget"]
    cfg["reviews"]["max_passes"] = 1
    url = "https://github.com/example-org/widget/pull/42"
    pull = {"state": "open", "user": {"login": "Worker"}, "requested_reviewers": [],
            "head": {"sha": "a" * 40}, "base": {"ref": "main", "sha": "b" * 40}}
    monkeypatch.setattr(GitHub, "pull", lambda *args: pull)
    for method in ("reviews", "checks", "required_checks", "comments", "review_comments", "review_threads", "closing_issues"):
        monkeypatch.setattr(GitHub, method, lambda *args: [])
    monkeypatch.setattr(GitHub, "react_to_issue", lambda *args: {"id": 1, "created": False})
    monkeypatch.setattr(GitHub, "delete_issue_reaction", lambda *args: None)
    posts = []

    def submit(client, repo, number, payload):
        posts.append((client.login(), repo, number, payload["event"], payload["commit_id"]))
        return {"user": {"login": client.login()}, "state": "APPROVED", "commit_id": payload["commit_id"],
                "html_url": url + "#pullrequestreview-1"}

    monkeypatch.setattr(GitHub, "review", submit)
    harness, git = Mock(), Mock()
    git.return_value.prepare.return_value = tmp_path
    cfg["auto_prepare"] = False
    harness.ask.return_value = '{"verdict":"APPROVE","body":"Legacy manifests retain their file order."}'
    git.return_value.text.return_value = "diff"
    worker = Workflow(cfg, harness, Mock(), git_factory=git)
    store = Store(cfg, Mock())
    if source == "manual":
        path = Path(__file__).resolve().parents[1] / "examples" / "manual-review.md"
        job = store.next_job(path, eligible=worker.eligible)
    else:
        client = InboxClient(tmp_path / "inbox", tmp_path / "public-state", tmp_path / "logs")
        client.enqueue_command("submit", job_id="explicit-review-111122223333", session_id="sess-1",
                               granted_scopes=["jobs:submit"], session_repos=None,
                               payload={"job_type": "pr_review", "target_repo": "example-org/widget", "pr_url": url,
                                        "publish_review": True})
        job = store.next_job(inbox_only=True, eligible=worker.eligible)
    worker.run(job)
    assert posts == [("green-elf[bot]", "example-org/widget", 42, "APPROVE", pull["head"]["sha"])]
    assert job.meta["status"] == "completed"


@pytest.mark.parametrize("mode, source, publish, author", [
    ("user", "manual", True, "worker"),
    ("app", "manual", True, "green-elf[bot]"),
    ("app", "manual", False, "worker"),
    ("app", "queue", True, "worker"),
    ("app", "github_review", True, "worker"),
])
def test_public_self_review_guard(app_config, mode, source, publish, author):
    cfg, _ = app_config
    cfg["github"]["pr_review"] = mode
    worker = Workflow(cfg, None, Mock())
    job = SimpleNamespace(source=source, meta={"work_type": "pr_review", "publish_review": publish})
    pull = {"state": "open", "user": {"login": author}, "requested_reviewers": [{"login": "worker"}]}
    with worker.github_task("pr_review"):
        assert worker._review_permission(job, "acme/lib", 7, pull) == "self-review is blocked"


@pytest.mark.parametrize("change, blocker", [
    ("revoke", "MCP session is no longer authorized"),
    ("private", "public review permission was not granted"),
])
def test_explicit_app_review_rechecks_mcp_consent_before_publication(app_config, monkeypatch, change, blocker):
    cfg, _ = app_config
    cfg["mcp"]["enabled"] = True
    revoked = Mock(return_value=False)
    worker = Workflow(cfg, None, Mock(), revocation_check=revoked)
    job = SimpleNamespace(is_mcp=True, key="k", record={"mcp": {"session_id": "id", "granted_scopes": ["jobs:submit"]}},
                          meta={"work_type": "pr_review", "publish_review": True}, local={}, save_local=Mock())
    job.update = job.meta.update
    if change == "revoke":
        job.assert_current = lambda: setattr(revoked, "return_value", True)
    else:
        job.assert_current = lambda: job.meta.update(publish_review=False)
    pull = {"state": "open", "user": {"login": "worker"}, "head": {"sha": "a" * 40},
            "base": {"ref": "main", "sha": "b" * 40}}
    monkeypatch.setattr(GitHub, "pull", lambda *args: pull)
    submit = Mock(side_effect=AssertionError("Review posted without publication consent"))
    monkeypatch.setattr(GitHub, "review", submit)
    with worker.github_task("pr_review"):
        worker._intent(job, "review", sha=pull["head"]["sha"], base=pull["base"], outcome="commented",
                       marker="<!-- id -->", payload={"body": "The check covers empty names.\n\n<!-- id -->"})
        worker._submit_review(job, "acme/lib", 7, [])
    assert job.meta["blocker"] == blocker
    assert "pending" not in job.local
    submit.assert_not_called()


def test_target_git_only_passes_selected_credentials_to_remote_operations(app_config, monkeypatch):
    cfg, _ = app_config
    cfg["github"]["implementation"] = "app"
    cfg["github"]["pr_review"] = "user"
    worker = Workflow(cfg, None, Mock())
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr(subprocess, "run", run)
    job = SimpleNamespace(key="job")
    with worker.github_task("implementation"):
        target = worker._target(job, "acme/lib")
    with worker.github_task("pr_review"):
        review = worker._target(job, "acme/lib")
    target.git("commit", "-m", "ok")
    args = run.call_args.args[0]
    assert "user.name=green-elf[bot]" in args
    assert "user.email=789+green-elf[bot]@users.noreply.github.com" in args
    assert "GH_TOKEN" not in run.call_args.kwargs["env"]
    for git, operation, token in ((target, "fetch", "installation-2"), (review, "fetch", "personal"),
                                  (target, "ls-remote", "installation-2"), (target, "push", "installation-2")):
        git.git(operation)
        call = run.call_args
        assert call.kwargs["env"]["GH_TOKEN"] == token
        assert KEY not in call.kwargs["env"]
        assert token not in str(call.args)
    target.git("status", local_only=True)
    env = run.call_args.kwargs["env"]
    assert not {KEY, "GH_TOKEN", "GITHUB_TOKEN"} & env.keys()
    run.return_value = subprocess.CompletedProcess([], 1, b"", b"denied: installation-2")
    with pytest.raises(TargetGitError, match="redacted") as error:
        target.git("push")
    assert "installation-2" not in str(error.value)
    assert "installation-2" not in str(worker.emit.call_args_list)


def test_specs_and_assignment_search_have_independent_auth(app_config, monkeypatch):
    cfg, _ = app_config
    cfg["github"]["specs"] = "app"
    cfg["specs_url"] = "https://github.com/acme/assignments.git"
    store = Store(cfg, Mock())
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr(subprocess, "run", run)
    with store._git() as git:
        git.run("commit-tree")
        assert run.call_args.kwargs["env"]["GIT_AUTHOR_NAME"] == "green-elf[bot]"
        git.run("push")
    for call in run.call_args_list:
        env = call.kwargs["env"]
        assert KEY not in env
        if "fetch" in call.args[0] or "push" in call.args[0]:
            assert env["GH_TOKEN"] == "installation-2"
            assert "credential.https://github.com.helper=!gh auth git-credential" in call.args[0]
        else:
            assert "GH_TOKEN" not in env
    run.return_value = subprocess.CompletedProcess([], 0, "[]", "")
    cli.missing_intake(cfg, store, Mock())
    assert run.call_args.kwargs["env"]["GH_TOKEN"] == "personal"
    cfg["github"]["implementation"] = "app"
    cli.missing_intake(cfg, store, Mock())
    assert run.call_args.kwargs["env"]["GH_TOKEN"] == "installation-2"
    assert "worker" in run.call_args.args[0]


def test_app_credentials_are_never_sent_to_other_specs_hosts(tmp_path):
    with pytest.raises(ValueError, match="github.specs"):
        settings(tmp_path, 'specs_url = "https://example.com/team/queue.git"\n[github]\nspecs = "app"\n' + APP)


def test_assignment_search_advances_past_the_search_limit_without_skipping_ties(app_config, monkeypatch):
    cfg, _ = app_config
    boundary = "2026-12-01T10:00:00Z"
    issues = [{"url": f"https://github.com/acme/lib/issues/{i}",
               "createdAt": boundary if i >= 999 else "2026-11-30T09:00:00Z"} for i in range(1001)]
    run = Mock(side_effect=[subprocess.CompletedProcess([], 0, json.dumps(batch), "")
                            for batch in (issues[:1000], issues[999:])])
    monkeypatch.setattr(subprocess, "run", run)
    gh = GitHub(app=app_for(cfg, "pr_review"))
    assert gh.assigned_issue_urls("acme/*", "worker") == [issue["url"] for issue in issues]
    first, second = run.call_args_list
    assert ["--sort", "created", "--order", "asc"] == first.args[0][9:13]
    assert second.args[0][-2:] == ["--created", ">=" + boundary]
    assert second.kwargs["env"]["GH_TOKEN"] == "installation-2"


def test_assignment_search_stops_when_one_timestamp_fills_the_search_limit(monkeypatch):
    result = [{"url": f"issue-{n}", "createdAt": "2026-12-01T00:00:00Z"} for n in range(1000)]
    page = subprocess.CompletedProcess([], 0, json.dumps(result), "")
    run = Mock(side_effect=[page, page])
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="search limit"):
        GitHub().assigned_issue_urls("acme/*", "worker")


def test_assignment_search_reports_status_without_echoing_credentials(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 1, "", "HTTP 403 rate limit exceeded: secret-123"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="HTTP 403.*rate limit") as exc:
        GitHub().assigned_issue_urls("acme/*", "worker")
    assert "secret-123" not in str(exc.value)


def test_specs_refresh_after_authentication_failure_without_replaying_push(app_config, monkeypatch):
    cfg, calls = app_config
    cfg["github"]["specs"] = "app"
    cfg["specs_url"] = "https://github.com/acme/assignments.git"
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr(subprocess, "run", run)
    with Store(cfg, Mock())._git() as git:
        run.reset_mock()
        run.return_value = subprocess.CompletedProcess([], 1, b"", b"Authentication failed")
        with pytest.raises(RuntimeError, match="remote authentication failed"):
            git.run("push")
        run.assert_called_once()
        run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
        git.run("fetch")
        assert len(calls) == 4 and run.call_args.kwargs["env"]["GH_TOKEN"] == "installation-4"


def test_switching_accounts_does_not_replay_pending_writes(app_config):
    cfg, _ = app_config
    worker = Workflow(cfg, None, Mock())
    job = SimpleNamespace(meta={"work_type": "pr_review"}, local={"pending": {"kind": "review"}})
    with pytest.raises(WorkflowError, match="previous GitHub identity"):
        worker.monitor(job)
    assert job.local["pending"] == {"kind": "review"}


def test_automatic_app_review_finds_user_request_and_recovers_lost_response(app_config, tmp_path, monkeypatch):
    cfg, _ = app_config
    cfg["reviews"].update(enabled=True, trusted_repos=["acme/lib"], max_passes=1)
    url = "https://github.com/acme/lib/pull/7"
    pull = {"id": 1, "number": 7, "state": "open", "user": {"login": "dev"},
            "requested_reviewers": [{"login": "worker"}], "head": {"sha": "a" * 40},
            "base": {"sha": "b" * 40, "ref": "main", "repo": {"id": 42, "full_name": "acme/lib"}}}
    reviews = []
    calls = []

    def gh(argv, **kwargs):
        assert kwargs["env"]["GH_TOKEN"].startswith("installation-")
        assert KEY not in kwargs["env"]
        calls.append(argv)
        if argv[:5] == ["gh", "search", "prs", "--match", "comments"]:
            assert '"green-elf"' in argv
            result = []
        elif argv[:3] == ["gh", "search", "prs"]:
            assert argv[3:5] == ["--review-requested", "worker"]
            result = [{"url": url}]
        elif argv[4] == "repos/acme/lib/pulls/7":
            result = pull
        elif argv[4].endswith("/reviews?per_page=100"):
            result = reviews
        elif argv[4].endswith("/reviews"):
            data = json.loads(kwargs["input"])
            reviews.append({"user": {"login": "green-elf[bot]"}, "id": 77, "commit_id": data["commit_id"],
                            "body": data["body"], "state": "APPROVED", "html_url": url + "#pullrequestreview-77"})
            raise ConnectionError("review accepted but response lost")
        elif argv[4] == "graphql":
            result = {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}}
        else:
            assert "--include" in argv
            result = []
        headers = "HTTP/2.0 200 OK\n\n" if "--include" in argv else ""
        return subprocess.CompletedProcess(argv, 0, headers + json.dumps(result), "")

    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setattr(GitHub, "required_checks", lambda *args: [])
    monkeypatch.setattr(GitHub, "review_threads", lambda *args: [])
    monkeypatch.setattr(GitHub, "checks", lambda *args: [])
    harness, git = Mock(), Mock()
    git.return_value.prepare.return_value = tmp_path
    cfg["auto_prepare"] = False
    harness.ask.return_value = '{"verdict":"APPROVE","body":"Legacy manifests retain their file order."}'
    git.return_value.text.return_value = "diff"
    for now in range(3):
        worker = Workflow(cfg, harness, Mock(), git_factory=git)

        def poll():
            return poll_reviews(cfg, worker, lambda job: worker.monitor(job) or True, now=now)

        if now == 0:
            with pytest.raises(ConnectionError):
                poll()
            _installation.cache_clear()
        else:
            assert poll()
    assert len(reviews) == 1
    assert harness.ask.call_count == 1 and git.call_args.args[2] == "green-elf[bot]"
    assert [argv[3] for argv in calls if argv[:3] == ["gh", "search", "prs"]] == [
        "--review-requested", "--match",
    ]
    state = (tmp_path / "review-watch.json").read_text()
    assert "pullrequestreview-77" in state and "installation-" not in state
    assert json.loads(state)["owner"] == "worker"


def test_graphql_closing_pull_authors_are_distinct_from_users_with_the_same_login():
    github = GitHub()
    result = {"nodes": [{"author": {"__typename": kind, "login": "green-elf"}}
                        for kind in ("User", "Bot")], "pageInfo": {"hasNextPage": False}}
    github.api = Mock(return_value={"data": {"repository": {"issue": {"closedByPullRequestsReferences": result}}}})
    pulls = github.closing_pulls("acme/lib", 1)
    assert "__typename" in github.api.call_args.args[1]["query"]
    assert [pr["author"]["login"] for pr in pulls] == ["green-elf", "green-elf[bot]"]


def test_app_implementation_push_recovery_and_monitor_use_one_identity(app_config, tmp_path, monkeypatch):
    cfg, _ = app_config
    cfg["github"].update(default="app", pr_maintenance="user")
    cfg["checks"] = {"*": ["verify"]}
    monkeypatch.delenv("GH_TOKEN")
    monkeypatch.delenv("GITHUB_TOKEN")
    repo = tmp_path / "remote"
    repo.mkdir()
    run_git = subprocess.run

    def git(*args):
        return run_git(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-b", "main")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "Seed")
    spec = tmp_path / "implement.md"
    spec.write_text("---\ntarget_repo: acme/lib\n---\nAdd a greeting.")
    pulls = []
    pushes = []

    def controller(argv, **kwargs):
        env = kwargs["env"]
        assert KEY not in env
        if argv[0] == "git":
            remote = "https://github.com/acme/lib.git"
            if remote in argv:
                assert env["GH_TOKEN"].startswith("installation-")
                if "push" in argv:
                    pushes.append(argv)
                argv = ["git", "-c", "protocol.file.allow=always",
                        *(str(repo) if arg == remote else arg for arg in argv[1:])]
            return run_git(argv, **kwargs)
        assert argv[0] == "gh" and env["GH_TOKEN"].startswith("installation-")
        path = argv[4]
        if path == "repos/acme/lib":
            result = {"default_branch": "main"}
        elif path.startswith("repos/acme/lib/pulls?"):
            result = pulls
        elif path == "repos/acme/lib/pulls":
            branch = json.loads(kwargs["input"])["head"]
            pulls.append({"html_url": "https://github.com/acme/lib/pull/5", "state": "open",
                          "user": {"login": "green-elf[bot]"},
                          "head": {"ref": branch, "sha": git("rev-parse", branch), "repo": {"full_name": "acme/lib"}},
                          "base": {"ref": "main", "sha": git("rev-parse", "main")}})
            raise ConnectionError("PR accepted")
        elif path == "repos/acme/lib/pulls/5":
            result = pulls[0]
        elif "/commits/" in path:
            result = {"check_runs": [], "statuses": []}
        elif path == "graphql":
            result = {"data": {"repository": {"pullRequest": {"mergeStateStatus": "CLEAN", "baseRefName": "main",
                      "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}}
        else:
            assert "--include" in argv
            result = []
        headers = "HTTP/2.0 200 OK\n\n" if "--include" in argv else ""
        return subprocess.CompletedProcess(argv, 0, headers + json.dumps(result), "")

    def model(stage, checkout, prompt):
        if stage == "planning":
            plan = checkout / "docs/plans/greeting.md"
            plan.parent.mkdir(parents=True)
            plan.write_text("Add greeting.")
            return '{"plan_path":"docs/plans/greeting.md"}'
        assert stage == "implementing"
        (checkout / "hello.txt").write_text("Hello")
        return '{"public_summary":"Adds a greeting."}'

    monkeypatch.setattr(subprocess, "run", controller)
    harness = Mock()
    harness.ask.side_effect = model
    worker = Workflow(cfg, harness, Mock())
    job = Store(cfg, Mock()).next_job(spec, eligible=worker.eligible)
    with pytest.raises(ConnectionError, match="PR accepted"):
        worker.run(job)
    _installation.cache_clear()
    worker = Workflow(cfg, harness, Mock())
    job = Store(cfg, Mock()).next_job(spec, eligible=worker.eligible)
    worker.run(job)
    assert job.meta["claimed_by"] == "worker"
    assert job.meta["implementation_pr"] == pulls[0]["html_url"]
    assert "pending" not in job.local
    assert len(pulls) == len(pushes) == 1
    assert git("log", "-1", "--format=%an <%ae>", job.local["branch"]) == (
        "green-elf[bot] <789+green-elf[bot]@users.noreply.github.com>"
    )
    worker.monitor(job)
    assert worker.emit.call_args.kwargs["stage"] == "merge_ready"


def test_rejected_token_is_replaced_without_retrying_a_write(app_config, monkeypatch):
    cfg, calls = app_config
    gh = GitHub(app=app_for(cfg, "pr_review"))
    run = Mock(side_effect=[subprocess.CompletedProcess([], 1, "", "HTTP 401 installation-2"),
                            subprocess.CompletedProcess([], 0, "{}", "")])
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GitHubError, match="HTTP 401") as error:
        gh.review("acme/lib", 1, {"body": "Hello"})
    assert "installation" not in str(error.value)
    run.assert_called_once()
    gh.pull("acme/lib", 1)
    assert len(calls) == 4 and run.call_args.kwargs["env"]["GH_TOKEN"] == "installation-4"


@pytest.mark.parametrize("reply", [
    {"token": "token-sentinel", "expires_at": "bad date"},
    {"token": "token-sentinel", "expires_at": "2000-01-01T00:00:00Z"},
    {"expires_at": "2099-01-01T00:00:00Z"},
    {"token": "", "expires_at": "2099-01-01T00:00:00Z"},
    {"token": "a\ntoken-sentinel", "expires_at": "2099-01-01T00:00:00Z"},
])
def test_unusable_installation_credentials_fail_closed(app_config, monkeypatch, reply):
    cfg, _ = app_config
    app = app_for(cfg, "pr_review")
    monkeypatch.setattr(app, "_request", Mock(side_effect=[{"id": 42, "slug": "green-elf"}, reply]))
    with pytest.raises(GitHubError, match="installation token") as error:
        GitHub(app=app).login()
    assert "sentinel" not in str(error.value)


def test_wrong_app_identity_never_requests_an_installation_token(app_config, monkeypatch):
    cfg, _ = app_config
    app = app_for(cfg, "pr_review")
    request = Mock(return_value={"id": 43, "slug": "some-other-app"})
    monkeypatch.setattr(app, "_request", request)
    with pytest.raises(GitHubError, match="identity"):
        app.token()
    request.assert_called_once()


@pytest.mark.parametrize("status, headers, reason", [
    (302, {}, "request failed"), (401, {}, "authentication failed"),
    (403, {}, "access denied"), (403, {"X-RateLimit-Remaining": "0"}, "rate limit"),
    (403, {"Retry-After": "30"}, "rate limit"), (429, {}, "rate limit"),
    (404, {}, "not found"), (503, {}, "unavailable"),
])
def test_only_send_app_jwt_to_github_and_sanitize_errors(tmp_path, monkeypatch, signing_key, status, headers, reason):
    cfg = settings(tmp_path, '[github]\ndefault = "app"\n' + APP + 'private_key_file = "signing.pem"')
    (tmp_path / "signing.pem").write_bytes(signing_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    conn = Mock()
    monkeypatch.setattr("http.client.HTTPSConnection", conn)
    response = conn.return_value.getresponse.return_value
    response.status = status
    response.getheader.side_effect = headers.get
    response.read.return_value = b"secret-response"
    with pytest.raises(GitHubError, match=rf"{reason}.*{status}") as error:
        app_for(cfg, "implementation").token()
    conn.assert_called_once_with("api.github.com", timeout=90)
    call = conn.return_value.request.call_args
    assert call.args == ("GET", "/app")
    assert call.kwargs["headers"]["Authorization"].startswith("Bearer ")
    assert "secret-response" not in str(error.value)
    conn.return_value.close.assert_called_once()


def test_multi_installation_config_validation(tmp_path):
    from arondir.config import parse

    only_map = (
        '[github]\npr_review = "app"\n[github.app]\nid = 42\n'
        '[github.app.installations]\ntomusdrw = 111\nFluffyLabs = 222\n'
    )
    cfg = settings(tmp_path, only_map)
    assert cfg["github"]["app"] == {"id": 42, "installations": {"tomusdrw": 111, "fluffylabs": 222}}
    # Strict schema validation also accepts installations without installation_id.
    strict_cfg = parse((tmp_path / "config.toml").read_text(), tmp_path / "config.toml", strict=True)
    assert strict_cfg["github"]["app"]["installations"] == {"tomusdrw": 111, "fluffylabs": 222}

    with_default = (
        '[github]\npr_review = "app"\n[github.app]\nid = 42\ninstallation_id = 111\n'
        '[github.app.installations]\nFluffyLabs = 222\n'
    )
    cfg_default = settings(tmp_path, with_default)
    assert cfg_default["github"]["app"]["installation_id"] == 111
    assert cfg_default["github"]["app"]["installations"] == {"fluffylabs": 222}


@pytest.mark.parametrize("extra", [
    '[github]\npr_review = "app"\n[github.app]\nid = 42\n',
    '[github]\npr_review = "app"\n[github.app]\nid = 42\n[github.app.installations]\n',
    '[github]\npr_review = "app"\n[github.app]\nid = 42\ninstallations = [123]\n',
    '[github]\npr_review = "app"\n[github.app]\nid = 42\n[github.app.installations]\n"org/repo" = 111\n',
    '[github]\npr_review = "app"\n[github.app]\nid = 42\n[github.app.installations]\n"-bad" = 111\n',
    '[github]\npr_review = "app"\n[github.app]\nid = 42\n[github.app.installations]\nFluffyLabs = 111\nfluffylabs = 222\n',
    '[github]\npr_review = "app"\n[github.app]\nid = 42\n[github.app.installations]\nFluffyLabs = true\n',
    '[github]\npr_review = "app"\n[github.app]\nid = 42\n[github.app.installations]\nFluffyLabs = 0\n',
])
def test_bad_multi_installation_config_fails_at_load(tmp_path, extra):
    with pytest.raises(ValueError, match="github"):
        settings(tmp_path, extra)


def _patch_multi_install_app(monkeypatch, signing_key):
    _installation.cache_clear()
    pem = signing_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ).decode()
    monkeypatch.setenv(KEY, pem.replace("\n", "\\n"))
    minted = []

    def request(self, method, path, bearer):
        if path == "/users/green-elf%5Bbot%5D":
            return {"id": 789, "type": "Bot", "login": "green-elf[bot]"}
        claims = jwt.decode(bearer, signing_key.public_key(), algorithms=["RS256"], issuer="42")
        if path == "/app":
            return {"id": 42, "slug": "green-elf"}
        inst_id = int(path.split("/")[3])
        assert path == f"/app/installations/{inst_id}/access_tokens"
        minted.append(inst_id)
        return {
            "token": f"tok-{inst_id}-{len(minted)}",
            "expires_at": datetime.fromtimestamp(claims["iat"] + 3660, UTC).isoformat(),
        }

    monkeypatch.setattr(GitHubApp, "_request", request)
    return minted


def test_multi_installation_routing_caching_invalidation_and_git(tmp_path, monkeypatch, signing_key):
    minted = _patch_multi_install_app(monkeypatch, signing_key)
    try:
        cfg = settings(
            tmp_path,
            'specs_url = "https://github.com/FluffyLabs/specs.git"\n'
            '[github]\ndefault = "app"\n'
            '[github.app]\nid = 42\n'
            '[github.app.installations]\nacme = 111\nFluffyLabs = 222\n',
        )
        cfg["allowed_repos"] = ["acme/*", "fluffylabs/*"]
        app = app_for(cfg, "pr_review")
        gh = GitHub(app=app)
        seen_tokens = []

        def fake_run(argv, **kwargs):
            seen_tokens.append((argv, kwargs["env"].get("GH_TOKEN")))
            if argv[0] == "git":
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            if argv[:3] == ["gh", "api", "--hostname"] and argv[4] == "graphql":
                payload = json.loads(kwargs["input"])
                if "reviewThreads" in payload["query"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"repository": {"pullRequest": {
                        "reviewThreads": {"nodes": [{"id": "T_ACME", "isResolved": False}],
                                          "pageInfo": {"hasNextPage": False}},
                    }}}}), "")
                if "resolveReviewThread" in payload["query"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {
                        "resolveReviewThread": {"thread": {"isResolved": True}},
                    }}), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"repository": {
                    "pullRequest": {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"},
                }}}), "")
            if argv[:3] == ["gh", "search", "issues"]:
                return subprocess.CompletedProcess(argv, 0, "[]", "")
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        monkeypatch.setattr(subprocess, "run", fake_run)

        gh.pull("acme/lib", 1)
        gh.pull("FluffyLabs/typeberry", 2)
        gh.decision("FluffyLabs/typeberry", 2)
        gh.review_threads("acme/lib", 1)
        gh.resolve_thread("T_ACME", repo="acme/lib")
        gh.resolve_thread("T_FLUFFY", repo="FluffyLabs/typeberry")
        gh.assigned_issue_urls("FluffyLabs/*", "worker")
        gh.failed_logs("FluffyLabs/typeberry", [{"details_url": "https://github.com/FluffyLabs/typeberry/actions/runs/9"}])

        assert minted == [111, 222]
        assert [tok for _, tok in seen_tokens] == [
            "tok-111-1", "tok-222-2", "tok-222-2", "tok-111-1",
            "tok-111-1", "tok-222-2", "tok-222-2", "tok-222-2",
        ]

        # Owner-less calls fail closed when multiple installations exist without a default,
        # while app-identity methods (login, commit_email) still work.
        assert app.login() == "green-elf[bot]"
        assert app.commit_email == "789+green-elf[bot]@users.noreply.github.com"
        with pytest.raises(MissingInstallationError, match="owner-less"):
            app.installation_id_for(None)
        with pytest.raises(MissingInstallationError, match="owner-less"):
            gh.resolve_thread("T_ACME")

        # TargetGit routes remote operations by target repository owner and maps missing
        # installations to TargetGitError (matching maintenance blocker detection).
        worker = Workflow(cfg, None, Mock())
        job = SimpleNamespace(key="job")
        with worker.github_task("implementation"):
            target_a = worker._target(job, "acme/lib")
            target_b = worker._target(job, "FluffyLabs/typeberry")
            target_missing = worker._target(job, "other/repo")
        seen_tokens.clear()
        target_a.git("fetch")
        target_b.git("fetch")
        assert [tok for _, tok in seen_tokens] == ["tok-111-1", "tok-222-2"]
        with pytest.raises(TargetGitError, match="authentication failed.*other"):
            target_missing.git("fetch")

        # Coordination specs git routes by GitHub specs_url owner.
        seen_tokens.clear()
        with Store(cfg, Mock())._git() as specs_git:
            specs_git.run("push")
        remote_tokens = [tok for argv, tok in seen_tokens if any(op in argv for op in ("fetch", "push"))]
        assert remote_tokens == ["tok-222-2", "tok-222-2"]

        # Unknown owner without fallback default fails closed without invoking gh.
        seen_tokens.clear()
        with pytest.raises(MissingInstallationError, match="other"):
            gh.pull("other/repo", 1)
        assert seen_tokens == []

        # 401 on acme invalidates only installation 111; FluffyLabs keeps its cached token.
        monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "HTTP 401"))
        with pytest.raises(GitHubError, match="401"):
            gh.pull("acme/lib", 1)
        monkeypatch.setattr(subprocess, "run", fake_run)
        seen_tokens.clear()
        gh.pull("FluffyLabs/typeberry", 2)
        gh.pull("acme/lib", 1)
        assert [tok for _, tok in seen_tokens] == ["tok-222-2", "tok-111-3"]
        assert minted == [111, 222, 111]

        # With default installation_id set, unlisted owners fall back to the default.
        cfg_fallback = settings(
            tmp_path,
            '[github]\ndefault = "app"\n[github.app]\nid = 42\ninstallation_id = 111\n'
            '[github.app.installations]\nFluffyLabs = 222\n',
        )
        fallback_app = app_for(cfg_fallback, "pr_review")
        assert fallback_app.installation_id_for("other/repo") == 111
        assert fallback_app.installation_id_for("FluffyLabs/typeberry") == 222
    finally:
        _installation.cache_clear()


def test_multi_installation_open_review_pulls_splits_batches_and_marks_missing_failed(tmp_path, monkeypatch, signing_key):
    _patch_multi_install_app(monkeypatch, signing_key)
    try:
        cfg = settings(
            tmp_path,
            '[github]\npr_review = "app"\n[github.app]\nid = 42\n'
            '[github.app.installations]\nacme = 111\nFluffyLabs = 222\n',
        )
        gh = GitHub(app=app_for(cfg, "pr_review"))
        batches_seen = []

        def fake_run(argv, **kwargs):
            payload = json.loads(kwargs["input"])
            variables = payload["variables"]
            repos_in_call = [
                f'{variables[f"owner{i}"]}/{variables[f"name{i}"]}'
                for i in range(len(variables) // 3)
            ]
            batches_seen.append((kwargs["env"]["GH_TOKEN"], repos_in_call))
            data = {
                f"r{i}": {
                    "nameWithOwner": repo,
                    "pullRequests": {"nodes": [{"number": i + 10}], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                }
                for i, repo in enumerate(repos_in_call)
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps({"data": data}), "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        urls, failed = gh.open_review_pulls(["acme/a", "fluffylabs/typeberry", "unknown/repo", "acme/b"])
        assert failed == {"unknown/repo"}
        assert urls == [
            "https://github.com/acme/a/pull/10",
            "https://github.com/acme/b/pull/11",
            "https://github.com/fluffylabs/typeberry/pull/10",
        ]
        assert batches_seen == [
            ("tok-111-1", ["acme/a", "acme/b"]),
            ("tok-222-2", ["fluffylabs/typeberry"]),
        ]
    finally:
        _installation.cache_clear()


def test_multi_installation_review_search_and_activity_union(tmp_path, monkeypatch, signing_key):
    _patch_multi_install_app(monkeypatch, signing_key)
    try:
        cfg = settings(
            tmp_path,
            '[github]\npr_review = "app"\n[github.app]\nid = 42\n'
            '[github.app.installations]\nacme = 111\nFluffyLabs = 222\n',
        )
        gh = GitHub(app=app_for(cfg, "pr_review"))
        search_tokens = []
        activity_calls = []

        def fake_run(argv, **kwargs):
            tok = kwargs["env"]["GH_TOKEN"]
            if argv[:3] == ["gh", "search", "prs"]:
                search_tokens.append(tok)
                if tok.startswith("tok-111-"):
                    items = [{"url": "https://github.com/acme/lib/pull/1"},
                             {"url": "https://github.com/shared/pub/pull/9"}]
                else:
                    items = [{"url": "https://github.com/shared/pub/pull/9"},
                             {"url": "https://github.com/fluffylabs/typeberry/pull/42"}]
                return subprocess.CompletedProcess(argv, 0, json.dumps(items), "")
            assert argv[:3] == ["gh", "api", "--hostname"] and argv[4] == "graphql"
            ids = json.loads(kwargs["input"])["variables"]["ids"]
            activity_calls.append((tok, list(ids)))
            if tok.startswith("tok-111-"):
                return subprocess.CompletedProcess(argv, 0, json.dumps({
                    "data": {"nodes": [
                        {"id": "PR_ACME", "url": "https://github.com/acme/lib/pull/1", "state": "OPEN",
                         "updatedAt": "2026-01-01T00:00:00Z", "headRefOid": "a" * 40, "baseRefName": "main",
                         "isDraft": False, "reviewRequests": {"pageInfo": {"hasNextPage": False}, "nodes": []}},
                    ]},
                }), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "data": {"nodes": [
                    {"id": "PR_FLUFFY", "url": "https://github.com/fluffylabs/typeberry/pull/42", "state": "OPEN",
                     "updatedAt": "2026-01-02T00:00:00Z", "headRefOid": "b" * 40, "baseRefName": "main",
                     "isDraft": False, "reviewRequests": {"pageInfo": {"hasNextPage": False}, "nodes": []}},
                ]},
            }), "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        urls = gh.review_requests("worker")
        assert urls == [
            "https://github.com/acme/lib/pull/1",
            "https://github.com/shared/pub/pull/9",
            "https://github.com/fluffylabs/typeberry/pull/42",
        ]
        assert len(search_tokens) == 2 and {t.split("-")[1] for t in search_tokens} == {"111", "222"}

        # review_activity routes explicitly by installation_id and fails closed without one.
        act_a = gh.review_activity(["PR_ACME"], "worker", installation_id=111)
        act_b = gh.review_activity(["PR_FLUFFY"], "worker", installation_id=222)
        assert set(act_a) == {"PR_ACME"} and set(act_b) == {"PR_FLUFFY"}
        assert activity_calls[0][1] == ["PR_ACME"] and activity_calls[0][0].startswith("tok-111-")
        assert activity_calls[1][1] == ["PR_FLUFFY"] and activity_calls[1][0].startswith("tok-222-")
        with pytest.raises(MissingInstallationError, match="owner-less"):
            gh.review_activity(["PR_ACME"], "worker")

        # Multi-installation search errors identify the failing installation ID.
        def fail_second(argv, **kwargs):
            if kwargs["env"]["GH_TOKEN"].startswith("tok-222-"):
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 403 rate limit exceeded")
            return subprocess.CompletedProcess(argv, 0, "[]", "")

        monkeypatch.setattr(subprocess, "run", fail_second)
        with pytest.raises(GitHubError, match=r"installation 222.*HTTP 403"):
            gh.review_requests("worker")
    finally:
        _installation.cache_clear()


@pytest.mark.parametrize("installations", [
    "not-a-dict",
    {"": 111},
    {"org/repo": 111},
    {"acme": 0},
    {"acme": True},
    {"FluffyLabs": 111, "fluffylabs": 222},
])
def test_app_for_rejects_malformed_programmatic_installations(installations):
    _installation.cache_clear()
    cfg = {"github": {"pr_review": "app", "app": {"id": 42, "installations": installations}}}
    with pytest.raises(GitHubError):
        app_for(cfg, "pr_review")
