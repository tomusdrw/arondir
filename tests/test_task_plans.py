"""A single conversation can ask, revise, queue related jobs and continue."""

import json
from types import SimpleNamespace

import pytest

from arondir import conversations, draft_agent, inbox
from arondir.conversations import Conflict, Conversations
from arondir.coordination import Store, WORK_TYPES
from arondir.inbox import InboxClient, InboxWorker

IMPLEMENT = dict(job_type="implementation", title="Add CSV", target_repo="example/app", draft="Export orders.")
REVIEW = dict(job_type="pr_review", title="Check CSV", pr_from=1, draft="Check escaping.")
RESEARCH = dict(job_type="autoresearch", title="Profile CSV", target_repo="example/app", draft="Reduce time.",
                options={"max_iterations": 4, "open_pr": False})
HANDOFF = dict(job_type="pr_maintenance", title="Follow CI", draft="Monitor CI.",
               pr_url="https://github.com/example/app/pull/42")


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = {
        "endpoints": {"default": {"url": "http://127.0.0.1:8080/v1"}},
        "models": {"default": {"endpoint": "default", "model": "local", "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": 900,
        "data_dir": str(tmp_path),
        "owner": "worker",
        "allowed_repos": ["example/*"],
        "mcp": {"enabled": True},
    }
    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    worker.write_capabilities(cfg, sorted(WORK_TYPES))
    client = InboxClient(worker.inbox_dir, worker.public_state_dir, worker.logs_dir)
    chats = Conversations(client, "owner", ["example/app"])

    def turn(chat, tasks, reply="Ready"):
        requests = []

        def answer(config, messages, **kwargs):
            requests.append(messages)
            return {"reply": reply, "tasks": tasks, "submit": True}

        monkeypatch.setattr(draft_agent, "request_json", answer)
        assert draft_agent.process_turn(cfg)
        turn.messages = requests[0]
        return chats.get(chat["conversation_id"])

    return cfg, worker, chats, turn, Store(cfg, lambda *_a, **_kw: None)


def test_attachment_clarification_revision_and_follow_up_in_one_thread(env):
    cfg, worker, chats, turn, store = env
    chat = chats.start(spec="A private document about exports")
    cid = chat["conversation_id"]
    assert chat["status"] == "waiting"
    question = turn(chat, [], "Which format?")
    assert "A private document" in turn.messages[-1]["content"]
    assert "example/app" in turn.messages[0]["content"] and "example/*" not in str(turn.messages)
    assert question["messages"][-1]["content"] == "Which format?"
    with pytest.raises(ValueError, match="proposal"):
        chats.submit(cid, question["revision"])
    first = turn(chats.reply(cid, question["revision"], "CSV, please"), [IMPLEMENT])
    updated = turn(chats.reply(cid, first["revision"], "Review the new PR too"), [IMPLEMENT, REVIEW])
    assert "Add CSV" in turn.messages[-1]["content"] and "Which format?" in str(turn.messages)
    assert updated["tasks"][1]["depends_on"] == [1]
    with pytest.raises(Conflict):
        chats.submit(cid, first["revision"])
    with pytest.raises(ValueError):
        chats.submit(cid, updated["revision"], options={"auto_merge": True})
    assert not worker.pending_files()
    result = chats.submit(cid, updated["revision"])
    assert len(result["job_ids"]) == 2 and result["tasks"] == []
    assert chats.submit(cid, updated["revision"]) == result
    assert "private document" not in "".join(p.read_text() for p in worker.pending_files())
    assert store.ingest_inbox() == 1
    build, review = result["job_ids"]
    assert chats.inbox.get_job(review)["stage"] == "waiting_for_dependency"
    url = "https://github.com/example/app/pull/66"
    store._find_mcp_job(build).update(implementation_pr=url, implementation_status="pr_open")
    release_pending(worker)
    assert store.ingest_inbox() == 1
    job = store._find_mcp_job(review)
    assert job.meta["source_pr_url"] == url and not job.meta["publish_review"]
    assert job.record["mcp"]["plan"]["depends_on"] == [build]
    assert not list(worker.pending_dir.iterdir())
    more = turn(chats.reply(cid, result["revision"], "Also profile it"), [RESEARCH, HANDOFF])
    assert url in turn.messages[-1]["content"]
    assert more["batches"][0]["tasks"][1]["stage"] == "reviewing"
    with pytest.raises(Conflict):
        chats.submit(cid, updated["revision"])
    second = chats.submit(cid, more["revision"])
    assert len(second["batches"]) == 2 and len(set(second["job_ids"])) == 4
    assert store.ingest_inbox() == 2
    assert store._find_mcp_job(second["job_ids"][2]).meta["max_iterations"] == 4
    assert store._find_mcp_job(second["job_ids"][3]).meta["source_pr_url"] == HANDOFF["pr_url"]
    assert chats.recent()[0]["task_count"] == 4
    assert Conversations(chats.inbox, "owner", ["example/else"]).recent() == []


def release_pending(worker):
    for path in worker.pending_files():
        data = json.loads(path.read_text())
        data.pop("retry_after_ts", None)
        path.write_text(json.dumps(data))


@pytest.mark.parametrize("outcome", ["cancelled", "completed", "rejected"])
def test_failed_or_missing_pull_request_does_not_run_review(env, outcome):
    cfg, worker, chats, turn, store = env
    chat = turn(chats.start(message="Build and check"), [IMPLEMENT, REVIEW])
    build, review = chats.submit(chat["conversation_id"], chat["revision"])["job_ids"]
    if outcome == "rejected":
        cfg["allowed_repos"] = []
        store = Store(cfg, lambda *_a, **_kw: None)
        assert store.ingest_inbox() == 0
    else:
        assert store.ingest_inbox() == 1
        store._find_mcp_job(build).update(status=outcome, implementation_status=outcome)
    release_pending(worker)
    assert store.ingest_inbox() == 0 and not worker.pending_files()
    assert chats.inbox.get_job(review)["status"] == "rejected"
    assert not store._find_mcp_job(review)


@pytest.mark.parametrize("invalid", [
    [IMPLEMENT, REVIEW | {"pr_from": 2}], [RESEARCH, REVIEW], [IMPLEMENT | {"depends_on": [True]}],
    [IMPLEMENT, HANDOFF | {"options": {"initial_instruction": "do it"}}],
    [IMPLEMENT, REVIEW | {"options": {"publish_review": True}}], [IMPLEMENT | {"auto_merge": True}],
    [IMPLEMENT, RESEARCH | {"target_repo": "example/else"}], [IMPLEMENT] * 9,
    [IMPLEMENT | {"draft": "a" * 32768}] * 2, [HANDOFF | {"target_repo": "example/else"}],
    [IMPLEMENT, REVIEW | {"pr_url": HANDOFF["pr_url"]}], [RESEARCH | {"options": {"max_minutes": 9999}}],
])
def test_bad_proposal_fails_as_a_whole(env, invalid):
    _, worker, chats, turn, _ = env
    chat = turn(chats.start(message="Plan"), invalid)
    assert chat["status"] == "failed" and chat["tasks"] == []
    with pytest.raises(ValueError):
        chats.submit(chat["conversation_id"], chat["revision"])
    assert not worker.pending_files()


@pytest.mark.parametrize("kind", ["pr_maintenance", "pr_review"])
def test_missing_pr_field_uses_only_the_current_message_and_needs_approval(env, kind):
    _, worker, chats, turn, _ = env
    old = "https://github.com/example/app/pull/40"
    first = turn(chats.start(message=f"Watch {old}"), [], "Which PR?")
    url = HANDOFF["pr_url"]
    task = dict(job_type=kind, title="Watch CI", target_repo="example/app", draft=f"Check {url}.")
    request = chats.reply(first["conversation_id"], first["revision"], f"Watch [this PR]({url}) instead.")
    chat = turn(request, [task], "I already merged it.")
    assert chat["status"] == "draft" and chat["tasks"][0]["pr_url"] == url
    assert chat["messages"][-1]["role"] == "assistant"
    reply = chat["messages"][-1]["content"]
    assert "link" in reply and "#42" in reply and "already merged" not in reply
    assert not worker.pending_files()
    chats.submit(chat["conversation_id"], chat["revision"])
    job = json.loads(worker.pending_files()[0].read_text())
    assert job["payload"]["pr_url"] == url and not job["payload"].get("auto_merge")


@pytest.mark.parametrize("message", [
    "Follow this PR", "Check https://github.com/example/app/pull/42/files",
    "Check https://github.com/example/app/pull/42 and https://github.com/example/app/pull/43",
    "Check https://github.com/example/app/pull/43",
])
def test_missing_pr_field_never_guesses_from_previous_turns_or_model_text(env, message):
    _, worker, chats, turn, _ = env
    first = turn(chats.start(message=HANDOFF["pr_url"]), [], "Which PR?")
    task = dict(job_type="pr_maintenance", title="Watch CI", draft=f"Monitor {HANDOFF['pr_url']}.")
    chat = turn(chats.reply(first["conversation_id"], first["revision"], message), [task])
    assert chat["status"] == "failed" and not chat["tasks"]
    assert chat["messages"][-1]["role"] == "assistant"
    assert "pull request" in chat["messages"][-1]["content"]
    assert not worker.pending_files()


@pytest.mark.parametrize(("repo", "hint"), [("private/app", "allowed_repos"), ("example/other", "session")])
def test_recovered_link_must_still_pass_worker_and_session_policy(env, repo, hint, capsys):
    _, worker, chats, turn, _ = env
    task = dict(job_type="pr_maintenance", title="Watch CI", draft="Private proposal")
    chat = turn(chats.start(message=f"Watch https://github.com/{repo}/pull/42"), [task], "Starting now")
    assert chat["status"] == "failed" and not chat["tasks"] and not worker.pending_files()
    assert chat["messages"][-1]["role"] == "assistant"
    assert hint in chat["messages"][-1]["content"] and "Starting now" not in str(chat)
    log = capsys.readouterr().err
    assert repo not in log and "Private proposal" not in log + str(chat)


@pytest.mark.parametrize("fields", [
    {"pr_url": "https://github.com/example/app/pull/40"},
    {"title": "Monitor PR #40"},
    {"title": "Monitor #40"},
    {"draft": "Watch pull request #40 and fix CI."},
    {"pr_url": HANDOFF["pr_url"], "draft": "Fix PR #40."},
    {"pr_url": HANDOFF["pr_url"], "title": "Monitor https://github.com/example/app/pull/40"},
])
def test_current_pr_link_cannot_be_substituted_for_a_conflicting_target(env, fields):
    _, worker, chats, turn, _ = env
    task = dict(job_type="pr_maintenance", title="Watch CI", draft="Check CI.") | fields
    result = turn(chats.start(message=f"Watch {HANDOFF['pr_url']}"), [task])
    assert result["status"] == "failed" and not result["tasks"] and not worker.pending_files()
    assert "pull request" in result["messages"][-1]["content"]


@pytest.mark.parametrize("tasks", [[HANDOFF], [IMPLEMENT, HANDOFF]])
def test_explicit_target_must_be_among_the_links_in_the_request(env, tasks):
    _, worker, chats, turn, _ = env
    result = turn(chats.start(message="Watch https://github.com/example/app/pull/40 "
                                     "and https://github.com/example/app/pull/41"), tasks)
    assert result["status"] == "failed" and "different pull request" in result["messages"][-1]["content"]
    assert not result["tasks"] and not worker.pending_files()


def test_each_pr_task_checks_its_own_brief_against_its_target(env):
    _, worker, chats, turn, _ = env
    other = "https://github.com/example/app/pull/40"
    message = f"Watch {other} and {HANDOFF['pr_url']}"
    first = HANDOFF | {"pr_url": other, "title": "Monitor #40"}
    good = turn(chats.start(message=message), [first, HANDOFF])
    assert [t["pr_url"] for t in good["tasks"]] == [other, HANDOFF["pr_url"]]
    bad = turn(chats.start(message=message), [first, HANDOFF | {"draft": f"Watch {other}"}])
    assert bad["status"] == "failed" and not bad["tasks"] and not worker.pending_files()


def test_one_missing_pr_link_in_a_mixed_proposal_preserves_the_full_plan(env):
    _, worker, chats, turn, _ = env
    chats.repos.append("example/other")
    task = dict(job_type="pr_maintenance", title="Monitor #42", draft="Follow CI", depends_on=[1])
    chat = chats.start(message=f"Export in example/other, then check {HANDOFF['pr_url']}")
    result = turn(chat, [IMPLEMENT | {"target_repo": "example/other"}, task])
    assert result["status"] == "draft" and len(result["tasks"]) == 2
    assert result["tasks"][0]["target_repo"] == "example/other"
    assert result["tasks"][1]["pr_url"] == HANDOFF["pr_url"] and result["tasks"][1]["depends_on"] == [1]
    assert "example/app #42" in result["messages"][-1]["content"] and not worker.pending_files()


def test_two_missing_targets_are_ambiguous_even_with_one_link(env):
    _, worker, chats, turn, _ = env
    task = dict(job_type="pr_maintenance", title="Check CI", draft="Follow CI")
    result = turn(chats.start(message=f"Check {HANDOFF['pr_url']}"), [task, task])
    assert result["status"] == "failed" and not result["tasks"] and not worker.pending_files()


def test_repairs_use_all_validation_feedback_and_publish_only_the_final_reply(env, monkeypatch):
    cfg, worker, chats, _, _ = env
    chat = chats.start(message="Plan the CSV export")
    calls = []

    def answer(config, messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return {"reply": "Private invalid reply", "tasks": [IMPLEMENT | {"depends_on": [1]}]}
        if len(calls) == 2:
            return {"reply": "Private second reply", "tasks": [IMPLEMENT | {"draft": ""}]}
        if len(calls) == 3:
            raise json.JSONDecodeError("private response", "private body", 0)
        return {"reply": "Ready for review.", "tasks": [IMPLEMENT]}

    monkeypatch.setattr(draft_agent, "request_json", answer)
    assert draft_agent.process_turn(cfg)
    result = chats.get(chat["conversation_id"])
    assert len(calls) == 4
    assert "Task dependencies" in calls[1][0]["content"] and "Task dependencies" not in calls[0][0]["content"]
    assert "Each task needs a brief" in calls[2][0]["content"]
    assert all(reason in calls[3][0]["content"] for reason in ("Task dependencies", "Each task needs a brief", "JSON"))
    assert all("Plan the CSV export" in call[-1]["content"] for call in calls)
    assert all(text not in str(calls) for text in ("Private invalid reply", "Private second reply", "private body"))
    assert result["status"] == "draft" and result["tasks"][0]["title"] == "Add CSV"
    assert [m["role"] for m in result["messages"]] == ["user", "assistant"]
    assert "Private" not in str(result) and not worker.pending_files()


def test_repairs_share_the_original_turn_deadline(env, monkeypatch):
    cfg, worker, chats, _, _ = env
    cfg["task_timeout"] = 20
    chat = chats.start(message="Plan the CSV export")
    clock = SimpleNamespace(now=500)
    monkeypatch.setattr(draft_agent, "time", SimpleNamespace(monotonic=lambda: clock.now))
    budgets = []

    def malformed(profile, messages, *, timeout_limit, **kwargs):
        budgets.append(min(profile.timeout, timeout_limit))
        clock.now += 10
        return {"reply": "Invalid", "tasks": [IMPLEMENT | {"draft": ""}]}

    monkeypatch.setattr(draft_agent, "request_json", malformed)
    assert draft_agent.process_turn(cfg)
    result = chats.get(chat["conversation_id"])
    assert budgets == [20, 10] and cfg["task_timeout"] == 20
    assert result["status"] == "failed" and "brief" in result["messages"][-1]["content"]
    assert not worker.pending_files()


def test_busy_model_can_recover_after_a_timeout_and_a_plan_error(env, monkeypatch, capsys):
    cfg, worker, chats, _, _ = env
    cfg["task_timeout"] = 300
    chat = chats.start(message="Plan the CSV export")
    clock = SimpleNamespace(now=500)
    monkeypatch.setattr(draft_agent, "time", SimpleNamespace(monotonic=lambda: clock.now))
    budgets = []

    def recover(profile, messages, *, timeout_limit, **kwargs):
        budgets.append(min(profile.timeout, timeout_limit))
        clock.now += budgets[-1]
        if len(budgets) == 1:
            raise TimeoutError("private provider text")
        assert "private provider text" not in str(messages)
        if len(budgets) == 2:
            return {"reply": "Invalid", "tasks": [IMPLEMENT | {"draft": ""}]}
        assert "timed out" in messages[0]["content"] and "brief" in messages[0]["content"]
        return {"reply": "Ready", "tasks": [IMPLEMENT]}

    monkeypatch.setattr(draft_agent, "request_json", recover)
    assert draft_agent.process_turn(cfg)
    result = chats.get(chat["conversation_id"])
    assert budgets == [120, 120, 60]
    assert result["status"] == "draft" and result["tasks"][0]["title"] == "Add CSV"
    assert "private provider text" not in str(result) + capsys.readouterr().err
    assert len(result["messages"]) == 2 and not worker.pending_files()


@pytest.mark.parametrize("reason", ["HTTP 429", "allowed_repos", "different pull request"])
def test_repairs_stop_for_rate_limits_policy_and_ambiguous_targets(env, monkeypatch, reason):
    cfg, worker, chats, _, _ = env
    chat = chats.start(message=f"Watch {HANDOFF['pr_url']}")
    calls = []

    def blocked(config, messages, **kwargs):
        calls.append(messages)
        if reason == "HTTP 429":
            raise draft_agent.ModelHTTPError(429)
        if reason == "allowed_repos":
            return {"reply": "Blocked", "tasks": [IMPLEMENT | {"target_repo": "private/other"}]}
        return {"reply": "Wrong PR", "tasks": [HANDOFF | {"pr_url": "https://github.com/example/app/pull/8"}]}

    monkeypatch.setattr(draft_agent, "request_json", blocked)
    assert draft_agent.process_turn(cfg)
    result = chats.get(chat["conversation_id"])
    assert len(calls) == 1 and result["status"] == "failed"
    assert reason in result["messages"][-1]["content"] and not worker.pending_files()


def test_typed_draft_can_correct_multiple_model_errors_in_one_turn(env, monkeypatch):
    cfg, worker, chats, _, _ = env
    chat = chats.start("implementation", "example/app", message="Edit this", spec="Original")
    calls = []

    def answer(config, messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return {"reply": "Invalid draft", "draft": ["oops"]}
        if len(calls) == 2:
            return {"reply": " ", "draft": "Invalid reply"}
        return {"reply": "Ready", "draft": "Corrected"}

    monkeypatch.setattr(draft_agent, "request_json", answer)
    assert draft_agent.process_turn(cfg)
    result = chats.get(chat["conversation_id"])
    assert len(calls) == 3 and all("Original" in call[-1]["content"] for call in calls)
    assert result["status"] == "draft" and result["draft"] == "Corrected"
    assert [m["content"] for m in result["messages"]] == ["Edit this", "Ready"]
    assert not worker.pending_files()


def test_failed_repair_explains_the_issue_and_retains_the_last_valid_plan(env, monkeypatch, capsys):
    cfg, worker, chats, turn, _ = env
    previous = turn(chats.start(message="Build CSV"), [IMPLEMENT])
    cid = previous["conversation_id"]
    chats.reply(cid, previous["revision"], "Change it")
    attempts = []

    def malformed(*args, **kwargs):
        attempts.append(True)
        raise json.JSONDecodeError("private response", "private body", 0)

    monkeypatch.setattr(draft_agent, "request_json", malformed)
    assert draft_agent.process_turn(cfg)
    chat = chats.get(cid)
    assert len(attempts) == 4 and chat["status"] == "failed" and chat["tasks"] == previous["tasks"]
    assert chat["messages"][-1]["role"] == "assistant" and "JSON" in chat["messages"][-1]["content"]
    assert "private" not in str(chat) + capsys.readouterr().err
    with pytest.raises(ValueError):
        chats.submit(cid, chat["revision"])
    assert not worker.pending_files()
    followup = turn(chats.reply(cid, chat["revision"], "Why did that fail?"), [], "The reply was incomplete.")
    assert chat["messages"][-1] in turn.messages and followup["status"] == "draft"


@pytest.mark.parametrize("stop_at", [1, 3])
def test_stopping_during_inference_prevents_a_repair_request(env, monkeypatch, stop_at):
    cfg, _, chats, _, _ = env
    chat = chats.start(message="Check CI")
    cid = chat["conversation_id"]
    attempts = []

    def stop(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == stop_at:
            chats.stop(cid, chat["revision"])
        return {"reply": "Late", "tasks": [IMPLEMENT | {"depends_on": [1]}]}

    monkeypatch.setattr(draft_agent, "request_json", stop)
    assert draft_agent.process_turn(cfg)
    assert len(attempts) == stop_at and chats.get(cid)["messages"] == chat["messages"]


def test_revoking_during_inference_prevents_a_repair_request(env, monkeypatch):
    cfg, worker, chats, _, _ = env
    chat = chats.start(message="Plan a change")
    attempts = []

    def revoke(*args, **kwargs):
        attempts.append(True)
        (worker.mcp_auth_dir / "revoked.json").write_text(json.dumps({"revoked_sessions": ["owner"]}))
        return {"reply": "Bad", "tasks": [IMPLEMENT | {"depends_on": [1]}]}

    monkeypatch.setattr(draft_agent, "request_json", revoke)
    assert draft_agent.process_turn(cfg)
    result = chats.get(chat["conversation_id"])
    assert len(attempts) == 1 and result["status"] == "failed"
    assert "revoked" in result["messages"][-1]["content"] and not worker.pending_files()


def test_recheck_all_tasks_before_enqueuing(env):
    cfg, worker, chats, turn, _ = env
    chat = turn(chats.start(message="Plan"), [IMPLEMENT, HANDOFF])
    worker.write_capabilities(cfg | {"mcp": {"enabled": True, "allow_pr_maintenance": False}}, sorted(WORK_TYPES))
    with pytest.raises(ValueError, match="disabled"):
        chats.submit(chat["conversation_id"], chat["revision"])
    assert not worker.pending_files()


@pytest.mark.parametrize("fail_at", ["second_command", "receipt"])
def test_atomic_plan_publish_and_restart(env, monkeypatch, fail_at):
    _, worker, chats, turn, store = env
    chat = turn(chats.start(message="Plan"), [IMPLEMENT, RESEARCH])
    cid = chat["conversation_id"]
    write = inbox._atomic_write_json
    save = conversations.save_chat

    def write_command(path, data):
        if fail_at == "second_command" and data["payload"]["job_type"] == "autoresearch":
            assert not worker.pending_files()
            raise OSError("no space")
        write(path, data)

    def save_receipt(root, data):
        if fail_at == "receipt" and data["status"] == "submitted":
            raise OSError("interrupted")
        save(root, data)

    with monkeypatch.context() as patch:
        patch.setattr(inbox, "_atomic_write_json", write_command)
        patch.setattr(conversations, "save_chat", save_receipt)
        with pytest.raises(OSError):
            chats.submit(cid, chat["revision"])
    resumed = Conversations(chats.inbox, "owner", ["example/app"])
    if fail_at == "second_command":
        assert not worker.pending_files()
        chat = resumed.get(cid)
        assert chat["status"] == "draft"
    else:
        assert store.ingest_inbox() == 2
    result = resumed.submit(cid, chat["revision"])
    assert len(result["job_ids"]) == 2
    store.ingest_inbox()
    assert {job.mcp_id for job in store._mcp_jobs()} == set(result["job_ids"])


def test_cancel_waiting_job_respects_scope_and_prevents_dependent_execution(env):
    _, worker, chats, turn, store = env
    chat = turn(chats.start(message="Plan"), [IMPLEMENT, REVIEW, RESEARCH | {"depends_on": [2]}])
    build, review, research = chats.submit(chat["conversation_id"], chat["revision"])["job_ids"]
    assert store.ingest_inbox() == 1
    for repos, accepted in [(["example/other"], 0), (["example/app"], 1)]:
        chats.inbox.enqueue_command("cancel", job_id=review, session_id="operator",
                                    granted_scopes=["jobs:steer"], session_repos=repos, payload={})
        assert store.ingest_inbox() == accepted
    assert chats.inbox.get_job(review)["status"] == "cancelled"
    store._find_mcp_job(build).update(implementation_pr="https://github.com/example/app/pull/42")
    release_pending(worker)
    assert store.ingest_inbox() == 0
    assert not store._find_mcp_job(review) and not worker.pending_files()
    assert chats.inbox.get_job(research)["status"] == "rejected"


def test_research_following_a_review_waits_for_completion(env):
    _, worker, chats, turn, store = env
    review = dict(job_type="pr_review", title="Review PR", draft="Check API", pr_url=HANDOFF["pr_url"])
    chat = turn(chats.start(message="Plan"), [review, RESEARCH | {"depends_on": [1]}])
    first, second = chats.submit(chat["conversation_id"], chat["revision"])["job_ids"]
    assert store.ingest_inbox() == 1 and not store._find_mcp_job(second)
    store._find_mcp_job(first).update(status="reviewed", implementation_status="reviewed")
    release_pending(worker)
    assert store.ingest_inbox() == 1
    assert store._find_mcp_job(second).meta["work_type"] == "autoresearch"
