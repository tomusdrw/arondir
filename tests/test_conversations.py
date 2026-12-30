"""Private task drafting, worker turns and explicit inbox submission."""

import json

import pytest

from arondir import draft_agent
from arondir.conversations import Conversations
from arondir.coordination import Store, WORK_TYPES
from arondir.draft_agent import process_turn
from arondir.inbox import InboxClient, InboxWorker


@pytest.fixture
def env(tmp_path):
    config = {
        "endpoints": {"default": {"url": "http://127.0.0.1:8080/v1"}},
        "models": {"default": {"endpoint": "default", "model": "local", "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": 900,
        "data_dir": str(tmp_path),
        "owner": "worker",
        "allowed_repos": ["example/*"],
        "mcp": {"enabled": True},
        "autoresearch": {"default_max_iterations": 5, "max_iterations_limit": 10},
    }
    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    worker.write_capabilities(config, sorted(WORK_TYPES))
    inbox = InboxClient(worker.inbox_dir, worker.public_state_dir, worker.logs_dir)
    chats = Conversations(inbox, "session-a", ["example/app"])
    return config, worker, inbox, chats


def test_upload_edit_and_submit_once_even_after_restart(env):
    config, worker, inbox, chats = env
    chat = chats.start(
        job_type="implementation", spec="---\ntarget_repo: Example/App\nbase_branch: next\nauto_merge: true\n---\n# First",
    )
    assert chat["draft"] == "# First"
    assert chat["options"] == {"base_branch": "next"}
    assert chat["target_repo"] == "example/app"
    assert not worker.pending_files()
    cid = chat["conversation_id"]
    resumed = Conversations(inbox, "session-a", ["example/app"])
    assert resumed.get(cid) == chat
    result = resumed.submit(cid, chat["revision"], draft="# Final")
    assert chats.submit(cid, chat["revision"])["job_id"] == result["job_id"]
    assert len(worker.pending_files()) == 1
    store = Store(config, lambda *_a, **_kw: None)
    assert store.ingest_inbox() == 1
    job = store._find_mcp_job(result["job_id"])
    assert job.body == "# Final" and job.meta["base_branch"] == "next"
    assert not job.local["auto_merge"]
    assert chats.get(cid)["status"] == "submitted"
    assert "# Final" not in json.dumps(inbox.get_job(result["job_id"]))
    with pytest.raises(ValueError, match="submitted"):
        chats.reply(cid, chat["revision"], "Change this")


@pytest.mark.parametrize(("job_type", "target", "options", "body_key"), [
    ("implementation", "example/app", {"title": "Small fix"}, "spec"),
    ("autoresearch", "example/app", {"open_pr": False, "measure_cmd": "make bench"}, "goal"),
    ("review", "https://github.com/example/app/pull/42", {}, "scope"),
    ("handoff_pr", "https://github.com/example/app/pull/42", {"initial_instruction": "Fix CI"}, "context"),
])
def test_each_task_routes_to_existing_worker(env, job_type, target, options, body_key):
    config, worker, inbox, chats = env
    chat = chats.start(job_type, target, spec="Private brief")
    result = chats.submit(chat["conversation_id"], chat["revision"], options=options)
    cmd = json.loads(worker.pending_files()[0].read_text())
    assert cmd["payload"][body_key] == "Private brief"
    assert cmd["granted_scopes"] == ["jobs:submit"]
    store = Store(config, lambda *_a, **_kw: None)
    assert store.ingest_inbox() == 1
    job = store._find_mcp_job(result["job_id"])
    assert job.body == "Private brief" and job.meta["work_type"] == chat["job_type"]
    if job_type == "autoresearch":
        assert job.meta["max_iterations"] == 5 and not job.meta["open_pr"]
        assert job.meta["measure_cmd"] == "make bench"
    elif job_type == "review":
        assert job.meta["publish_review"] is False
    elif job_type == "handoff_pr":
        assert job.record["mcp"]["steering"][0]["instruction"] == "Fix CI"


def test_turns_retain_context_and_do_not_dispatch_or_leak_transcript(env, monkeypatch):
    config, worker, inbox, chats = env
    requests = []

    def answer(_config, messages):
        requests.append(messages)
        return ("Which timezone?", "Show dates") if len(requests) == 1 else ("Ready.", "Show dates in UTC")

    monkeypatch.setattr(draft_agent, "ask_agent", answer)
    chat = chats.start("implementation", "example/app", message="Private discussion")
    cid = chat["conversation_id"]
    assert chat["status"] == "waiting"
    with pytest.raises(ValueError, match="waiting"):
        chats.submit(cid, chat["revision"])
    assert process_turn(config)
    assert not process_turn(config)
    first = chats.get(cid)
    assert first["draft"] == "Show dates"
    assert first["messages"][-1]["content"] == "Which timezone?"
    with pytest.raises(ValueError, match="changed"):
        chats.reply(cid, chat["revision"], "Stale")
    chats.reply(cid, first["revision"], "UTC", draft="Show short dates")
    assert process_turn(config)
    assert "Show short dates" in str(requests[1])
    assert [m["role"] for m in requests[1]] == ["system", "user", "assistant", "user"]
    assert not worker.pending_files()
    final = chats.get(cid)
    chats.submit(cid, final["revision"])
    raw = worker.pending_files()[0].read_text()
    assert "Show dates in UTC" in raw and "Private discussion" not in raw
    assert "Private discussion" not in str(inbox.list_jobs())


def test_unauthorized_sessions_and_invalid_inputs(env):
    config, worker, inbox, chats = env
    chat = chats.start("implementation", "example/app", spec="Safe")
    cid = chat["conversation_id"]
    for other in (Conversations(inbox, "other"), Conversations(inbox, "session-a", ["example/other"])):
        assert other.recent() == []
        with pytest.raises(ValueError):
            other.get(cid)
        with pytest.raises(ValueError):
            other.submit(cid, chat["revision"])
    for args in (
        {"target": "other/repo"}, {"target": "example/no-access"},
        {"target": "example/app", "job_type": "bogus"},
        {"target": "example/app", "job_type": "pr_review"},
        {"target": "example/app", "spec": "---\ntarget_repo: example/other\n---\nunsafe"},
        {"target": "example/app", "spec": "x\x00y"},
        {"target": "example/app", "spec": "ą" * 32768},
        {"target": "example/app", "spec": "---\ninvalid: [\n---\nbody"},
    ):
        with pytest.raises(ValueError):
            chats.start(**({"job_type": "implementation", "spec": "body"} | args))
    for options in ({"auto_merge": True}, {"job_type": "pr_review"}, {"base_branch": "-bad"},
                    {"source_issue_url": "https://github.com/example/other/issues/2"}):
        with pytest.raises(ValueError):
            chats.submit(cid, chat["revision"], options=options)
    worker.write_capabilities(config | {"mcp": {"enabled": False}}, sorted(WORK_TYPES))
    with pytest.raises(ValueError, match="disabled"):
        chats.submit(cid, chat["revision"])
    assert not worker.pending_files()


def test_failed_turn_can_be_edited_and_retry_cannot_overwrite_a_newer_draft(env, monkeypatch):
    config, worker, inbox, chats = env

    def fail(*args):
        raise OSError("private exception body")

    monkeypatch.setattr(draft_agent, "ask_agent", fail)
    chat = chats.start("implementation", "example/app", message="Refine", spec="Keep this")
    cid = chat["conversation_id"]
    assert process_turn(config)
    failed = chats.get(cid)
    assert failed["draft"] == "Keep this" and failed["status"] == "failed"
    assert "private exception" not in str(failed)
    retry = chats.reply(cid, failed["revision"], "Try again")

    def late(*args):
        chats.stop(cid, retry["revision"])
        return "Old answer", "Stale"

    monkeypatch.setattr(draft_agent, "ask_agent", late)
    assert process_turn(config)
    assert chats.get(cid)["draft"] == "Keep this"
    assert not worker.pending_files()


def test_restart_after_enqueue_preserves_confirmed_edits(env, monkeypatch):
    from arondir import conversations

    config, worker, inbox, chats = env
    chat = chats.start("implementation", "example/app", spec="Old draft")
    cid = chat["conversation_id"]
    real_save = conversations.save_chat

    def stop_after_enqueue(root, data):
        if data["status"] == "submitted":
            raise OSError("process stopped before saving the receipt")
        real_save(root, data)

    monkeypatch.setattr(conversations, "save_chat", stop_after_enqueue)
    with pytest.raises(OSError):
        chats.submit(cid, chat["revision"], draft="Confirmed at submission")
    store = Store(config, lambda *_a, **_kw: None)
    assert store.ingest_inbox() == 1
    resumed = Conversations(inbox, "session-a", ["example/app"])
    result = resumed.submit(cid, chat["revision"])
    assert result["status"] == "submitted" and result["draft"] == "Confirmed at submission"
    assert result["job_id"] == next(store._mcp_jobs()).mcp_id and not worker.pending_files()


def test_worker_checks_revocation_before_using_model(env, monkeypatch):
    config, worker, _, chats = env
    chat = chats.start("implementation", "example/app", message="Refine this")
    (worker.mcp_auth_dir / "revoked.json").write_text(json.dumps({"revoked_sessions": ["session-a"]}))
    monkeypatch.setattr(draft_agent, "ask_agent", lambda *_: pytest.fail("revoked session reached the model"))
    assert process_turn(config)
    assert chats.get(chat["conversation_id"])["status"] == "failed"
    assert not worker.pending_files()


def test_invalid_record_does_not_block_the_next_turn(env, monkeypatch):
    config, _, _, chats = env
    broken = chats.start("implementation", "example/app", message="First")["conversation_id"]
    (chats.root / f"{broken}.json").write_text(json.dumps({"conversation_id": broken, "session_id": "session-a"}))
    valid = chats.start("implementation", "example/app", message="Second")["conversation_id"]
    monkeypatch.setattr(draft_agent, "ask_agent", lambda *_: ("Ready", "Second draft"))
    assert process_turn(config)
    assert not process_turn(config)
    assert [row["conversation_id"] for row in chats.recent()] == [valid]
    assert chats.get(valid)["draft"] == "Second draft"


def test_stop_allows_manual_submission_even_before_first_reply(env):
    config, worker, _, chats = env
    chat = chats.start("implementation", "example/app", message="Help write this")
    cid = chat["conversation_id"]
    stopped = chats.stop(cid, chat["revision"])
    assert not process_turn(config)
    result = chats.submit(cid, stopped["revision"], draft="Manual task")
    assert result["status"] == "submitted"
    assert len(worker.pending_files()) == 1
    assert json.loads(worker.pending_files()[0].read_text())["payload"]["spec"] == "Manual task"


def test_recent_uses_only_this_session_and_returns_newest_edits_first(env, monkeypatch):
    import os

    from arondir import conversations

    _, _, inbox, chats = env
    first = chats.start("implementation", "example/app", spec="Early")
    for number in range(31):
        chats.start("implementation", "example/app", spec=f"Task {number}")
    chats.reply(first["conversation_id"], first["revision"], draft="Revised")
    # Filesystems with coarse timestamps can give two consecutive edits the same mtime.
    edited = chats.root / f'{first["conversation_id"]}.json'
    newest = edited.stat().st_mtime + 1
    os.utime(edited, (newest, newest))
    other = Conversations(inbox, "unrelated/session")
    other.start("implementation", "example/app", spec="Other session")
    seen = []
    real_read = conversations.read_chat

    def observe(root, cid):
        data = real_read(root, cid)
        seen.append(data["session_id"])
        return data

    monkeypatch.setattr(conversations, "read_chat", observe)
    rows = chats.recent()
    assert len(rows) == 30 and rows[0]["summary"] == "Revised"
    assert seen == ["session-a"] * 30


def test_concurrent_starts_cannot_exceed_session_capacity(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from arondir import conversations

    _, worker, inbox, chats = env
    monkeypatch.setattr(conversations, "MAX_CONVERSATIONS_PER_SESSION", 1)

    def start(_):
        try:
            return chats.start("implementation", "example/app", spec="First")
        except ValueError as exc:
            assert "limit" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, range(2)))
    assert results.count(None) == 1
    chat = next(r for r in results if r)
    chats.submit(chat["conversation_id"], chat["revision"])
    assert len(worker.pending_files()) == 1
    assert Conversations(inbox, "other").start("implementation", "example/app", spec="Unrelated")


def test_turn_capacity_preserves_drafts_and_recovers_after_stop(env, monkeypatch):
    from arondir import conversations

    config, _, inbox, chats = env
    monkeypatch.setattr(conversations, "MAX_PENDING_TURNS", 1)
    first = chats.start("implementation", "example/app", message="Waiting")
    other = Conversations(inbox, "other")
    with pytest.raises(ValueError, match="queue"):
        other.start(target="example/app", message="Too many")
    assert not other.recent()
    created = other.start("implementation", "example/app", spec="Still editable")
    cid = created["conversation_id"]
    with pytest.raises(ValueError, match="queue"):
        other.reply(cid, created["revision"], "Please help", draft="A new edit")
    assert other.get(cid) == created
    chats.stop(first["conversation_id"], first["revision"])
    other.reply(cid, created["revision"], "Please help")
    monkeypatch.setattr(draft_agent, "ask_agent", lambda *_: ("Ready", "With help"))
    assert process_turn(config) and not process_turn(config)
    assert other.get(cid)["draft"] == "With help"


def test_upgrade_preserves_flat_draft_and_pending_turn_across_restarts(env, monkeypatch):
    from arondir.conversations import upgrade_layout

    config, worker, _, chats = env
    store = worker.inbox_dir / "conversations"
    store.mkdir(exist_ok=True)
    records = []
    for status in ("draft", "waiting"):
        cid = ("1" if status == "draft" else "2") * 32
        record = dict(conversation_id=cid, session_id="session-a", target_repo="example/app",
                      job_type="implementation", updated_at="2026-03-01T10:00:00Z", revision=3, status=status,
                      draft="Original", messages=[{"role": "user", "content": "Help"}],
                      options={}, pr_url=None, job_id=None)
        records.append(record)
        (store / f"{cid}.json").write_text(json.dumps(record))
    (store / f"{cid}.request").touch()
    upgrade_layout(store)
    assert [chats.get(row["conversation_id"]) for row in records] == records
    monkeypatch.setattr(draft_agent, "ask_agent", lambda *_: ("Ready", "Updated"))
    assert process_turn(config)
    upgrade_layout(store)
    assert not process_turn(config) and chats.get(cid)["draft"] == "Updated"


def test_second_worker_cannot_process_an_in_flight_turn(env, monkeypatch):
    config, _, _, chats = env
    chat = chats.start("implementation", "example/app", message="Refine")
    calls = []

    def answer(*_):
        calls.append(True)
        if len(calls) == 1:
            assert not process_turn(config)
        return "Done", "Final"

    monkeypatch.setattr(draft_agent, "ask_agent", answer)
    assert process_turn(config)
    assert calls == [True] and chats.get(chat["conversation_id"])["draft"] == "Final"


def test_storage_symlinks_are_never_followed(env, tmp_path):
    config, worker, _, chats = env
    outside = tmp_path / "outside"
    outside.mkdir()
    store = worker.inbox_dir / "conversations"
    store.mkdir(exist_ok=True)
    chats.root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        chats.start("implementation", "example/app", spec="No write")
    with pytest.raises(OSError):
        chats.recent()
    chats.root.unlink()
    (store / "turns").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        chats.start("implementation", "example/app", message="No wakeup")
    assert not list(outside.iterdir())


def test_interrupted_before_enqueue_recovers_the_confirmed_draft(env, monkeypatch):
    _, worker, inbox, chats = env
    chat = chats.start("implementation", "example/app", spec="Original")
    cid = chat["conversation_id"]

    def interrupted(*args, **kwargs):
        raise OSError("Interrupted before command write")

    with monkeypatch.context() as patch:
        patch.setattr(inbox, "enqueue_command", interrupted)
        with pytest.raises(OSError):
            chats.submit(cid, chat["revision"], draft="Confirmed")
    assert not worker.pending_files()
    resumed = Conversations(inbox, "session-a", ["example/app"])
    draft = resumed.get(cid)
    assert draft["status"] == "draft" and draft["draft"] == "Confirmed" and draft["job_id"] is None
    resumed.submit(cid, draft["revision"])
    assert len(worker.pending_files()) == 1


def test_browser_newlines_round_trip_a_full_size_draft(env):
    _, worker, _, chats = env
    original = "a\n" * 16384
    chat = chats.start("implementation", "example/app", spec=original)
    args = (chat["conversation_id"], chat["revision"])
    sent = chats.submit(*args, draft=original.replace("\n", "\r\n"))
    assert chats.submit(*args, draft=original)["job_id"] == sent["job_id"]
    assert json.loads(worker.pending_files()[0].read_text())["payload"]["spec"] == original


@pytest.mark.parametrize(("work_type", "expected"), [
    ("review", {"publish_review": False}), ("handover", {}),
])
def test_pr_file_cannot_choose_publication_steering_or_merge(env, work_type, expected):
    _, worker, _, chats = env
    chat = chats.start(job_type=work_type, spec=(
        f"---\nwork_type: {work_type}\nsource_pr_url: https://github.com/example/app/pull/42\n"
        "publish_review: true\ninitial_instruction: Push changes\nauto_merge: true\n---\nCheck tests"
    ))
    assert chat["options"] == expected
    chats.submit(chat["conversation_id"], chat["revision"])
    payload = json.loads(worker.pending_files()[0].read_text())["payload"]
    assert not payload.get("publish_review") and "initial_instruction" not in payload and "auto_merge" not in payload


@pytest.mark.parametrize("header", [
    "target_repo: example/app\ntarget_repo: example/other",
    "name: &repo example/app\ntarget_repo: *repo",
])
def test_ambiguous_specification_is_rejected_before_persistence(env, header):
    _, _, _, chats = env
    with pytest.raises(ValueError, match="frontmatter"):
        chats.start(spec=f"---\n{header}\n---\nAn ambiguous file")
    assert not chats.recent()
