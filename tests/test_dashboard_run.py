"""Run details, including older workers with no session database."""

import json

from arondir.dashboard import render


def _page(logs, events, **kwargs):
    run_id = "9" * 32
    (logs / f"run-{run_id}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    return render(logs, f"/runs/{run_id}", fragment=True, **kwargs)


def test_failed_check_explains_the_result_above_a_collapsed_log(tmp_path):
    events = [
        {"event": "run.started", "time": "2026-12-19T13:00:00Z"},
        *[{"event": "harness_event", "kind": "step_start"}] * 130,
        {"event": "sandbox_finished", "stage": "implementing", "duration_ms": 94000, "status": 0},
        {"event": "sandbox_finished", "stage": "project_setup", "duration_ms": 12, "status": 0},
        {"event": "sandbox_finished", "stage": "project_setup", "duration_ms": 1300, "status": 0},
        {"event": "sandbox_finished", "stage": "verification", "duration_ms": 68078, "status": 1},
        {"event": "workflow", "stage": "verification", "check_number": 1, "exit_status": 1, "error": "private-data"},
        {"event": "workflow", "stage": "failed"},
        {"event": "job.finished", "repo": "team/app", "work_type": "implementation", "stage": "failed",
         "blocker": "Verification check 1 failed with status 1", "output": "private-data"},
        {"event": "alert.delivered"},
        {"event": "run.finished", "success": False, "time": "2026-12-19T13:08:53Z", "elapsed_ms": 533955},
    ]
    page = _page(tmp_path, events)
    summary, log = page.split('<details class="diag-box"><summary>')
    assert "Verification failed on check 1" in summary and "locally" in summary
    assert "8m 53s" in summary and "1m 8s" in summary and "1m 34s" in summary
    assert "Started" not in summary and "Email" in summary and "Sent" in summary
    assert summary.count("<strong>Project setup</strong>") == 1
    assert summary.count("<strong>Verification check 1</strong>") == 1
    assert summary.index("Implementation") < summary.index("Project setup") < summary.index("Verification check 1")
    assert "120 worker events" not in summary and 'class="ui-count">120' in log
    assert "private-data" not in page and "sandbox_finished" in log
    assert '<details class="diag-box" open>' in _page(tmp_path, events, paused=True, open_target="event-log")


def test_response_correction_is_distinct_from_code_repair(tmp_path):
    events = [
        {"event": event, "stage": stage, "status": 0}
        for stage in ("discovering_checks", "correcting_response", "planning")
        for event in ("workflow", "sandbox_started", "sandbox_finished")
    ]
    summary = _page(tmp_path, events + [
        {"event": "job.finished", "repo": "team/app", "stage": "completed"},
        {"event": "run.finished", "success": True},
    ]).split("<details")[0]
    assert summary.count("<strong>Correcting the agent’s reply</strong>") == 1
    assert summary.index("Finding project checks") < summary.index("Correcting the agent’s reply") < summary.index("Planning")
    assert "Repair round" not in summary


def test_later_success_keeps_the_failed_attempt_in_the_timeline_only(tmp_path):
    events = [
        {"event": "run.started", "time": "2026-12-19T13:00:00Z"},
        {"event": "workflow", "stage": "verification", "check_number": 2, "exit_status": 1},
        {"event": "sandbox_finished", "stage": "implementing", "status": 0},
        {"event": "workflow", "stage": "verification", "check_number": 2, "exit_status": 0},
        {"event": "job.finished", "repo": "team/app", "stage": "pr_open", "pr": "https://github.com/team/app/pull/42",
         "next": "CI or review"},
        {"event": "run.finished", "success": True, "time": "2026-12-19T13:05:10Z"},
    ]
    summary = _page(tmp_path, events).split("<details")[0]
    assert "Pull request is open" in summary and "CI or review" in summary
    assert 'href="https://github.com/team/app/pull/42"' in summary
    assert "Verification failed" not in summary and "5m 10s" in summary
    assert summary.count("<strong>Verification check 2</strong>") == 2 and summary.count(">Retry<") == 1
    assert summary.index("Failed") < summary.index("Implementation") < summary.index("Passed")


def test_attention_without_a_blocker_uses_only_recorded_verification_metadata(tmp_path):
    events = [
        {"event": "workflow", "stage": "verification", "check_number": 3, "exit_status": 7},
        {"event": "job.failed", "stage": "implementing", "error_type": "VerificationFailure",
         "error": "private-data", "detail": "private-data"},
        {"event": "run.finished", "success": False},
    ]
    page = _page(tmp_path, events)
    assert "Verification failed on check 3" in page and "exit code 7" in page
    assert "private-data" not in page
    events[0].update(check_number=True, exit_status="private-data", duration_ms="private-data")
    page = _page(tmp_path, events)
    assert "private-data" not in page and "check True" not in page


def test_repeated_check_in_the_same_job_explains_the_retry(tmp_path):
    check = {"event": "workflow", "stage": "verification", "check_number": 1, "exit_status": 1}
    finished = {"event": "job.finished", "stage": "failed", "blocker": "Verification check 1 failed with status 1"}
    end = {"event": "run.finished", "success": False}
    page = _page(tmp_path, [check, check, finished, end])
    assert "Verification check 1 failed again" in page and ">Retry<" in page
    page = _page(tmp_path, [check, {"event": "job.started"}, check, finished, end])
    assert "failed again" not in page and ">Retry<" not in page


def test_blocker_and_next_steps_are_escaped_and_untrusted_urls_never_become_links(tmp_path):
    events = [
        {"event": "job.finished", "repo": "team/app", "stage": "blocked", "pr": "javascript:alert(1)",
         "blocker": "Needs <input>", "next": "<script>"},
        {"event": "run.finished", "success": True},
    ]
    page = _page(tmp_path, events)
    assert "Needs &lt;input&gt;" in page.split("<details")[0]
    assert 'href="javascript:' not in page and "<script>" not in page
    assert "Pull request is open" not in page
    events[0].update(pr="https://github.com/other/app/pull/42")
    assert 'href="https://github.com/other/app/' not in _page(tmp_path, events)


def test_workflow_and_sandbox_represent_one_step_during_refresh(tmp_path):
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    events = [
        {"event": "workflow", "stage": "planning", "time": now},
        {"event": "sandbox_started", "stage": "planning", "time": now},
        {"event": "harness_event", "kind": "tool_use", "time": now},
    ]
    live = _page(tmp_path, events)
    assert 'data-refresh-seconds="15"' in live and "Planning the changes" in live
    assert live.count("<strong>Planning</strong>") == 1 and ">Running<" in live
    events.extend([
        {"event": "sandbox_finished", "stage": "planning", "status": "timeout", "duration_ms": 120000},
        {"event": "run.finished", "success": False},
    ])
    finished = _page(tmp_path, events)
    assert "Timed out" in finished and "2m 0s" in finished
    assert "data-refresh-seconds" not in finished and ">Running<" not in finished


def test_incomplete_run_never_claims_an_unfinished_step_passed(tmp_path):
    page = _page(tmp_path, [
        {"event": "workflow", "stage": "reviewing", "time": "2021-01-02T03:04:05Z"},
        {"event": "sandbox_started", "stage": "reviewing", "time": "2021-01-02T03:04:05Z"},
    ])
    assert "No final result recorded" in page and "Code review" in page
    assert ">Running<" not in page and ">Done<" not in page and ">Duration<" not in page


def test_supervisor_does_not_link_or_explain_the_previous_job(tmp_path):
    events = [
        {"event": "job.started", "repo": "team/app"},
        {"event": "workflow", "stage": "verification", "check_number": 2, "exit_status": 1},
        {"event": "job.finished", "repo": "team/app", "pr": "https://github.com/team/app/pull/42",
         "issue": "https://github.com/team/app/issues/99", "blocker": "First job failed"},
        {"event": "alert.delivered"},
        {"event": "job.started", "repo": "team/app"},
        {"event": "job.finished", "repo": "team/app", "stage": "completed"},
        {"event": "run.finished", "success": True},
    ]
    summary = _page(tmp_path, events).split("<details")[0]
    assert 'href="https://github.com/team/app"' in summary
    assert "First job" not in summary and "Verification" not in summary and "Email alert" not in summary
    assert "pull/42" not in summary and "issues/99" not in summary and "#42" not in summary


def test_repair_rounds_group_sandbox_processes_and_record_the_real_outcome(tmp_path):
    check = {"event": "workflow", "stage": "verification", "check_number": 1}
    events = [dict(check, exit_status=1)]
    for attempt in (1, 2):
        events.extend([
            {"event": "workflow", "stage": "repairing", "repair_round": attempt},
            *[{"event": "sandbox_finished", "stage": "repairing", "duration_ms": 1000, "status": 0}] * 3,
            {"event": "repair.finished", "stage": "repairing", "repair_round": attempt,
             "duration_ms": 3000, "outcome": "changed"},
            dict(check, exit_status=int(attempt == 1)),
        ])
    summary = _page(tmp_path, events + [
        {"event": "job.finished", "repo": "team/app", "stage": "pr_open", "verified_checks": 1},
        {"event": "run.finished", "success": True},
    ]).split("<details")[0]
    assert "All checks passed after 2 repair rounds" in summary
    assert summary.count("Edited files") == 2 and summary.count("3.0s") == 2
    assert summary.index("Repair round 1") < summary.index("Retry") < summary.index("Repair round 2")
    assert "Ask agent" not in summary and "Attention" not in summary
    events[-2]["outcome"] = "unchanged"
    failure = _page(tmp_path, events[:-1] + [
        {"event": "job.finished", "stage": "failed", "blocker": "Verification check 1 failed with status 1"},
        {"event": "run.finished", "success": False},
    ])
    assert "made no further changes" in failure and "No new fix" in failure
    assert "All checks passed" not in failure


def test_failed_pr_review_shows_pr_link_across_header_links_and_details(tmp_path):
    import re
    from types import SimpleNamespace

    from arondir.cli import process_job
    from arondir.telemetry import Alerts, Trace

    pr_url = "https://github.com/tomusdrw/arondir/pull/51"
    trace = Trace(tmp_path, "reviews")
    job = SimpleNamespace(
        key="job-pr-51",
        meta={"work_type": "pr_review", "target_repo": "tomusdrw/arondir", "source_pr_url": pr_url},
    )

    def work(_job):
        for i in range(125):
            trace.emit("github.request", index=i)
        raise RuntimeError("Invalid reviewing response")

    assert not process_job(job, work, trace, Alerts(tmp_path, {}, trace))
    trace.emit("run.finished", success=False)
    page = render(tmp_path / "logs", f"/runs/{trace.run_id}", fragment=True)
    summary, log = page.split('<details class="diag-box"><summary>')
    assert "<h1>tomusdrw/arondir #51</h1>" in summary
    meta = re.search(r'<div class="ui-meta-strip">(.*?)</div>', summary, re.S)[1]
    assert f'href="{pr_url}"' in meta and "PR #51" in meta
    links = re.search(r'<div class="run-links">(.*?)</div>', summary, re.S)[1]
    assert f'href="{pr_url}"' in links and "PR #51" in links and "Repository" not in links
    facts = re.search(r'<dl class="run-facts">(.*?)</dl>', summary, re.S)[1]
    assert "Pull request" in facts and f'href="{pr_url}"' in facts and "#51" in facts
    assert log.count(f"pr={pr_url}") == 1


def test_review_fallback_uses_ledger_or_unique_active_review_from_reviews_json(tmp_path):
    from arondir.dashboard_runs import Run
    from arondir.inbox import InboxClient, InboxWorker
    from arondir.telemetry import timestamp

    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    worker.write_capabilities({"allowed_repos": ["tomusdrw/arondir", "other/repo"]}, ["pr_review"])
    inbox = InboxClient(worker.inbox_dir, worker.public_state_dir, worker.logs_dir)
    reviews_path = worker.public_state_dir / "reviews.json"

    ledger_run = "1" * 32
    (worker.logs_dir / f"run-{ledger_run}.jsonl").write_text(
        json.dumps({"event": "job.started", "work_type": "pr_review", "repo": "tomusdrw/arondir"}) + "\n"
        + json.dumps({"event": "run.finished", "success": False}) + "\n"
    )
    reviews_path.write_text(json.dumps({
        "enabled": True, "configured_repos": [], "trusted_repos": [], "requests": [],
        "ledger": {"events": [
            {"id": "x", "repo": "other/repo", "number": 9, "run_id": ledger_run, "kind": "failed", "at": 1},
            {"id": "y", "repo": "tomusdrw/arondir", "number": 51, "run_id": ledger_run, "kind": "failed", "at": 2},
        ]},
    }))
    ledger_page = render(worker.logs_dir, f"/runs/{ledger_run}", inbox_client=inbox, fragment=True)
    assert 'href="https://github.com/tomusdrw/arondir/pull/51"' in ledger_page
    assert "other/repo" not in ledger_page

    active_run = "2" * 32
    (worker.logs_dir / f"run-{active_run}.jsonl").write_text(
        json.dumps({"event": "job.started", "work_type": "pr_review", "repo": "tomusdrw/arondir", "time": timestamp()})
        + "\n"
    )
    base_state = {"enabled": True, "configured_repos": [], "trusted_repos": []}
    reviews_path.write_text(json.dumps({
        **base_state,
        "requests": [
            {"id": "a" * 32, "repo": "tomusdrw/arondir", "number": 51, "status": "reviewing", "run_id": active_run},
            {"id": "b" * 32, "repo": "other/repo", "number": 99, "status": "reviewing", "run_id": active_run},
        ],
    }))
    active_page = render(worker.logs_dir, f"/runs/{active_run}", inbox_client=inbox, fragment=True)
    assert 'href="https://github.com/tomusdrw/arondir/pull/51"' in active_page
    assert "pull/99" not in active_page

    # Active reviewing items without a matching run_id must not guess a PR number.
    for requests in (
        [{"id": "a" * 32, "repo": "tomusdrw/arondir", "number": 51, "status": "reviewing"}],
        [{"id": "a" * 32, "repo": "tomusdrw/arondir", "number": 51, "status": "reviewing", "run_id": "9" * 32}],
    ):
        reviews_path.write_text(json.dumps({**base_state, "requests": requests}))
        uncorrelated_page = render(worker.logs_dir, f"/runs/{active_run}", inbox_client=inbox, fragment=True)
        assert "pull/51" not in uncorrelated_page

    # Mismatched repo in reviews.json is ignored even for a matching run_id.
    assert Run(worker.logs_dir, active_run, [
        {"event": "job.started", "work_type": "pr_review", "repo": "tomusdrw/arondir", "time": timestamp()}
    ]).source_url == ""


def test_mcp_job_fallback_uses_matching_job_projection(tmp_path):
    from arondir.inbox import InboxClient, InboxWorker

    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    worker.write_capabilities({"allowed_repos": ["acme/app"]}, ["implementation"])
    inbox = InboxClient(worker.inbox_dir, worker.public_state_dir, worker.logs_dir)
    run_id = "3" * 32
    job_id = "mcp-job-42"
    (worker.logs_dir / f"run-{run_id}.jsonl").write_text(
        json.dumps({"event": "job.started", "job_id": job_id, "work_type": "implementation", "repo": "acme/app"})
        + "\n" + json.dumps({"event": "run.finished", "success": False}) + "\n"
    )
    job_file = inbox.jobs_dir / f"{job_id}.json"
    job_file.parent.mkdir(parents=True, exist_ok=True)
    job_file.write_text(json.dumps({
        "job_id": job_id, "target_repo": "acme/app", "title": "Fix widget",
        "pr_url": "https://github.com/acme/app/pull/42", "run_ids": ["4" * 32],
    }))
    assert "pull/42" not in render(worker.logs_dir, f"/runs/{run_id}", inbox_client=inbox, fragment=True)

    job_file.write_text(json.dumps({
        "job_id": job_id, "target_repo": "acme/app", "title": "Fix widget",
        "pr_url": "https://github.com/acme/app/pull/42", "run_ids": [run_id],
    }))
    page = render(worker.logs_dir, f"/runs/{run_id}", inbox_client=inbox, fragment=True)
    assert 'href="https://github.com/acme/app/pull/42"' in page and "PR #42" in page

    # Malformed, cross-repo, or non-string pr_url must not mask a valid source_issue_url.
    issue_url = "https://github.com/acme/app/issues/17"
    for bad_pr in ("javascript:alert(1)", "https://github.com/other/app/pull/42", 123):
        job_file.write_text(json.dumps({
            "job_id": job_id, "target_repo": "acme/app", "title": "Fix widget",
            "pr_url": bad_pr, "source_issue_url": issue_url, "run_ids": [run_id],
        }))
        fallback_page = render(worker.logs_dir, f"/runs/{run_id}", inbox_client=inbox, fragment=True)
        assert f'href="{issue_url}"' in fallback_page and "Issue #17" in fallback_page
        assert "pull/42" not in fallback_page


def test_pr_link_takes_precedence_over_source_issue_on_failure_and_completion(tmp_path):
    from types import SimpleNamespace

    from arondir.cli import process_job
    from arondir.telemetry import Alerts, Trace

    issue_url = "https://github.com/team/app/issues/12"
    pr_url = "https://github.com/team/app/pull/77"
    trace = Trace(tmp_path, "run")
    job = SimpleNamespace(
        key="job-issue-77",
        meta={"work_type": "implementation", "target_repo": "team/app", "source_issue_url": issue_url},
    )

    def fail_after_pr(j):
        j.meta["implementation_pr"] = pr_url
        raise RuntimeError("Checks failed")

    assert not process_job(job, fail_after_pr, trace, Alerts(tmp_path, {}, trace))
    trace.emit("run.finished", success=False)
    summary = render(tmp_path / "logs", f"/runs/{trace.run_id}", fragment=True).split("<details")[0]
    assert f'href="{pr_url}"' in summary and "PR #77" in summary
    assert f'href="{issue_url}"' not in summary and "Issue #12" not in summary


def test_cross_repo_url_does_not_leak_ref_and_valid_url_is_canonicalized(tmp_path):
    from arondir.dashboard_queue import Entry
    from arondir.dashboard_runs import Run, source_for_url

    assert source_for_url("team/app", "https://github.com/team/app/pull/42#issuecomment-99") == (
        "https://github.com/team/app/pull/42", "PR", "42",
    )
    cross_run = Run(tmp_path, "5" * 32, [
        {"event": "job.finished", "repo": "team/app", "pr": "https://github.com/other/app/pull/42"},
        {"event": "run.finished", "success": True},
    ])
    assert cross_run.source_url == "" and cross_run.ref == ""

    slot = Entry("mcp:job-1", "team/app", "pr_review", run="6" * 32,
                 source_url="https://github.com/team/app/pull/51/")
    active_run = Run(tmp_path, "6" * 32, [{"event": "run.started"}], slot=slot)
    assert active_run.source_url == "https://github.com/team/app/pull/51"
    assert active_run.ref == "#51"


def test_multipass_review_timeline_and_overview_stage(tmp_path):
    from datetime import UTC, datetime

    from arondir.dashboard import overview
    from arondir.dashboard_runs import RunIndex, review_step_label

    now = datetime.now(UTC).isoformat()
    assert review_step_label({"stage": "reviewing", "review_phase": "preparing"}) == "Preparing review"
    assert review_step_label({"stage": "reviewing", "review_phase": "verifying_findings"}) == "Verifying blocking findings"
    assert review_step_label({"stage": "reviewing", "review_phase": "publishing"}) == "Publishing review"
    assert review_step_label({"stage": "reviewing", "pass_name": "security", "pass_index": 2, "pass_total": 3}) == "Review pass 2/3 · security"
    assert review_step_label({"stage": "reviewing", "pass_name": "default", "pass_index": 1, "pass_total": 1}) == "Code review"
    assert review_step_label({"stage": "reviewing", "pass_name": "bad name!", "pass_index": 2, "pass_total": 3}) == "Review pass 2/3"
    assert review_step_label({"stage": "reviewing", "review_phase": "unknown"}) == ""
    assert review_step_label({"stage": "planning", "review_phase": "preparing"}) == ""

    events = [
        {"event": "run.started", "time": now, "work_type": "pr_review", "repo": "acme/app"},
        {"event": "workflow", "stage": "reviewing", "review_phase": "preparing", "time": now},
        {"event": "workflow", "stage": "verification", "check_number": 1, "exit_status": 0, "time": now},
        {"event": "workflow", "stage": "reviewing", "pass_name": "default", "pass_index": 1, "pass_total": 3, "time": now},
        {"event": "sandbox_started", "stage": "reviewing", "time": now},
        {"event": "sandbox_finished", "stage": "reviewing", "status": 0, "duration_ms": 1200, "time": now},
        {"event": "workflow", "stage": "reviewing", "pass_name": "security", "pass_index": 2, "pass_total": 3, "time": now},
        {"event": "sandbox_started", "stage": "reviewing", "time": now},
    ]
    live = _page(tmp_path, events)
    assert "Preparing review" in live
    assert "Verification check 1" in live
    assert "Review pass 1/3 · default" in live
    assert "Review pass 2/3 · security" in live
    assert "<h2>Review pass 2/3 · security</h2>" in live
    assert ">Running<" in live

    _, tasks_html = overview(tmp_path, "/", RunIndex(), {})
    assert "Review pass 2/3 · security" in tasks_html

    events.extend([
        {"event": "sandbox_finished", "stage": "reviewing", "status": 0, "duration_ms": 2300, "time": now},
        {"event": "workflow", "stage": "reviewing", "review_phase": "verifying_findings", "time": now},
        {"event": "sandbox_started", "stage": "reviewing", "time": now},
        {"event": "sandbox_finished", "stage": "reviewing", "status": 0, "duration_ms": 900, "time": now},
        {"event": "workflow", "stage": "reviewing", "review_phase": "publishing", "time": now},
        {"event": "job.finished", "stage": "review_followup", "outcome": "review_followup", "time": now},
        {"event": "run.finished", "success": True, "time": now},
    ])
    finished = _page(tmp_path, events)
    assert "Verifying blocking findings" in finished
    assert "Publishing review" in finished
    assert ">Running<" not in finished

    # Blocked finish must not mark Publishing review as Done.
    blocked_events = [
        {"event": "run.started", "time": now, "work_type": "pr_review", "repo": "acme/app"},
        {"event": "workflow", "stage": "reviewing", "review_phase": "publishing", "time": now},
        {"event": "job.finished", "stage": "blocked", "blocker": "Permission denied", "time": now},
        {"event": "run.finished", "success": False, "time": now},
    ]
    blocked_page = _page(tmp_path, blocked_events)
    assert "Publishing review" in blocked_page
    assert "<span>Done</span>" not in blocked_page

    # Truncated log tail with Preparing review directly followed by sandbox_finished settles Preparing review.
    truncated_events = [
        {"event": "run.started", "time": now, "work_type": "pr_review", "repo": "acme/app"},
        {"event": "workflow", "stage": "reviewing", "review_phase": "preparing", "time": now},
        {"event": "sandbox_finished", "stage": "reviewing", "status": 0, "duration_ms": 1500, "time": now},
        {"event": "run.finished", "success": True, "time": now},
    ]
    truncated_page = _page(tmp_path, truncated_events)
    assert "<strong>Preparing review</strong>" in truncated_page
    assert "<span>Done</span>" in truncated_page
    assert "<strong>Code review</strong>" in truncated_page
