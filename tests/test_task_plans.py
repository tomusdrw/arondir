"""A single conversation can ask, revise, queue related jobs and continue."""

import json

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
    cfg = {"data_dir": str(tmp_path), "owner": "worker", "allowed_repos": ["example/*"], "mcp": {"enabled": True}}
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
