import html
import json
import re

from arondir import ui
from arondir.dashboard import render


def test_run_views(tmp_path):
    run_id = "a" * 32
    path = tmp_path / f"run-{run_id}.jsonl"
    record = dict(command="run", event="workflow", stage="<verify>", secret="top-secret-token")
    path.write_text(json.dumps(record) + '\n{"partial"')
    for route in ["/", f"/runs/{run_id}"]:
        page = render(tmp_path, route)
        assert "&lt;verify&gt;" in page
        assert "top-secret-token" not in page
        assert "partial" not in page
    assert render(tmp_path, "/runs/../../secret") is None
    path.unlink()
    assert render(tmp_path, f"/runs/{run_id}") is None
    assert "No run events" in render(tmp_path, "/")


def test_run_without_session_keeps_plain_log_lines_in_latest_events(tmp_path):
    run_id = "a" * 32
    records = [
        {"event": "workflow", "stage": "verify", "time": "2026-12-19T16:39:59.883+01:00"},
        {"event": "harness_event", "kind": "tool_use", "tool_status": "completed"},
        {
            "event": "pi_event", "kind": "tool_execution_end", "tool": "read",
            "duration_ms": 0, "is_error": False, "time": "2026-12-19T15:40:00Z",
        },
        {"event": "job.finished", "repo": "example/service", "blocker": "Needs\n</pre><script>input</script>"},
    ]
    trace = [dict(record, detail="private", secret="private") for record in records]
    trace[0].update(kind="private", tool="private")
    path = tmp_path / f"run-{run_id}.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in trace))
    page = render(tmp_path, f"/runs/{run_id}")
    assert '<details class="diag-box"><summary>' in page
    assert 'Latest events <span class="ui-count">4</span>' in page
    assert "private" not in page and "<script>" not in page
    log = re.search(r'<pre [^>]*id="event-log"[^>]*>(.*?)</pre>', page, re.S)
    assert log
    lines = html.unescape(re.sub(r"<[^>]+>", "", log[1])).splitlines()
    assert [" ".join(line.split()) for line in lines] == [
        """--:--:--.--- job.finished blocker="Needs </pre><script>input</script>" repo=example/service""",
        "15:40:00.000Z pi.tool_execution_end tool=read duration_ms=0 is_error=false",
        "--:--:--.--- harness.tool_use tool_status=completed",
        "15:39:59.883Z workflow stage=verify",
    ]


def test_event_log_only_repeats_context_fields_that_change(tmp_path):
    run_id = "a" * 32
    fields = dict(event="pi_event", repo="acme/app", pr="https://github.com/acme/app/pull/51", stage="autoresearch")
    events = [
        dict(fields, job="a" * 64, stage="verify", kind="turn_end"),
        dict(fields, job="a" * 64, kind="message_start"),
        dict(fields, job="b" * 64, kind="turn_start"),
        dict(fields, job="b" * 64, kind="message_end", stop_reason="stop"),
    ]
    (tmp_path / f"run-{run_id}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    page = render(tmp_path, f"/runs/{run_id}")
    lines = page.split('aria-label="Worker event log">')[1].split("</pre>")[0].splitlines()
    assert len(lines) == 4
    assert "pi.message_end" in lines[0] and "stop_reason=stop" in lines[0]
    assert "repo=acme/app" in lines[0] and "pr=https://github.com/acme/app/pull/51" in lines[0]
    assert "job=" + "b" * 64 in lines[0]
    assert lines[1].endswith("pi.turn_start")
    assert "job=" + "a" * 64 in lines[2]
    assert lines[3].endswith("stage=verify")
    assert page.count("repo=acme/app") == 1
    assert page.count("pr=https://github.com/acme/app/pull/51") == 1
    assert page.count("stage=autoresearch") == 1
    assert page.count("job=") == 2


def test_http_errors_and_recovery(tmp_path, monkeypatch):
    with _start_dashboard_harness(tmp_path, monkeypatch, logs_only=True) as (_, _, request, (logs, *_)):
        logs.rmdir()
        assert request("GET", "http://[x")[0] in (400, 404)
        assert request("GET", "/")[0] == 500
        logs.mkdir()
        assert request("GET", "/unknown")[0] == 404
        assert request("GET", "/")[0] == 200


def test_blocked_job_is_visible_after_successful_run_exit(tmp_path):
    run_id = "b" * 32
    events = [
        {"event": "job.finished", "repo": "example/service", "blocker": "Needs input"},
        {"event": "run.finished", "command": "run", "success": True},
    ]
    (tmp_path / f"run-{run_id}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    overview = render(tmp_path, "/")
    assert "example/service" in overview
    assert '<span class="pill attention">Attention</span>' in overview
    detail = render(tmp_path, f"/runs/{run_id}")
    assert "Needs input" in detail.split("<details", 1)[0]


def test_run_timeline_keeps_refreshing_while_recent_blocked_run_is_still_running(tmp_path):
    from datetime import UTC, datetime

    recent_ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    stale_ts = "2020-01-01T00:00:00Z"

    active_id = "c" * 32
    (tmp_path / f"run-{active_id}.jsonl").write_text(
        json.dumps({"event": "job.finished", "repo": "example/service", "blocker": "Needs input", "time": recent_ts})
        + "\n",
    )
    assert 'data-refresh-seconds="15"' in render(tmp_path, f"/runs/{active_id}")

    stale_id = "d" * 32
    (tmp_path / f"run-{stale_id}.jsonl").write_text(
        json.dumps({"event": "job.finished", "repo": "example/service", "blocker": "Needs input", "time": stale_ts})
        + "\n",
    )
    assert 'data-refresh-seconds=' not in render(tmp_path, f"/runs/{stale_id}")

    finished_id = "e" * 32
    (tmp_path / f"run-{finished_id}.jsonl").write_text(
        json.dumps({"event": "job.finished", "repo": "example/service", "blocker": "Needs input", "time": recent_ts})
        + "\n"
        + json.dumps({"event": "run.finished", "command": "run", "success": True, "time": recent_ts})
        + "\n",
    )
    assert 'data-refresh-seconds=' not in render(tmp_path, f"/runs/{finished_id}")


def _browser_dom(tmp_path, url):
    import os
    import shutil
    import subprocess

    import pytest

    # The Ubuntu CI runner's Chromium aborts on startup. Prefer its Chrome installation.
    browser = shutil.which("google-chrome") or shutil.which("google-chrome-stable") or shutil.which("chromium")
    if not browser or os.geteuid() == 0:
        pytest.skip("Requires a sandboxed Chromium or Chrome installation")

    return subprocess.run(
        [
            browser, "--headless", "--no-first-run", "--disable-background-networking",
            f"--user-data-dir={tmp_path / 'profile'}", "--virtual-time-budget=9000", "--dump-dom", url,
        ],
        stdout=subprocess.PIPE, text=True, timeout=25, check=True,
    ).stdout


def _exercise_refresh(tmp_path, initial, responses, actions, *, seconds=0):
    """Run the bundled module against server-rendered fragments with deterministic fetch responses."""
    page = ui.render_page("Test", initial, refresh_seconds=seconds)
    fragments = [ui.render_page("Test", body, fragment=True) for body in responses]
    driver = """
        const fragments = FRAGMENTS;
        window.fetch = async () => new Response(fragments.shift(), {headers: {"Content-Type": "text/html"}});
        const find = selector => document.querySelector(selector);
        async function click(selector) {
          const control = find(selector);
          // Keep the link on this temporary document, just like the dashboard's same-page links.
          if (control.matches("a")) control.href = location.href;
          control.click();
          while (control.hasAttribute("aria-busy")) await new Promise(resolve => setTimeout(resolve, 10));
        }
        try {
          const result = await (async () => { ACTIONS })();
          document.body.textContent = JSON.stringify(result);
        } catch (error) {
          document.body.textContent = error.stack;
        }
    """.replace("FRAGMENTS", json.dumps(fragments).replace("<", r"\u003c")).replace("ACTIONS", actions)
    path = tmp_path / "dashboard.html"
    path.write_text(page.replace("</html>", f'<script type="module">{driver}</script></html>'), encoding="utf-8")
    dom = _browser_dom(tmp_path, path.as_uri())
    result = html.unescape(re.search(r"<body>(.*?)</body>", dom, re.S)[1])
    assert result.startswith("["), result[:500]
    return json.loads(result)


def test_browser_copies_only_the_prompt_after_the_agent_reply_arrives(tmp_path):
    result = _exercise_refresh(
        tmp_path, '<div id="diagnosis">Waiting</div>',
        ['<div id="diagnosis"><button data-copy-prompt><span>Copy prompt</span></button>'
         '<p id="fix-prompt">Fix &lt;input&gt; and verify.</p></div>'],
        """
        const copied = [];
        Object.defineProperty(navigator, "clipboard", {configurable: true,
          value: {writeText: async text => copied.push(text)}});
        while (!find("button")) await new Promise(resolve => setTimeout(resolve, 10));
        await click("button span");
        const label = find("button").textContent;
        Object.defineProperty(navigator, "clipboard", {value: undefined});
        document.execCommand = action => action === "copy" && copied.push(window.getSelection().toString());
        await click("button");
        return [label, ...copied, document.querySelector("main").dataset.refreshSeconds];
        """, seconds=1,
    )
    assert result == ["Copied", "Fix <input> and verify.", "Fix <input> and verify.", None]


def test_browser_keeps_focus_on_the_same_entry_when_the_run_finishes(tmp_path):
    from arondir.dashboard_session import run_session
    from arondir.telemetry import Trace

    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="planning")
    tool = trace.session.tool("planning", "bash", {"command": "pytest -q"}, "Passed")
    live = run_session(trace.path.parent, trace.run_id, active=True, paused=False, before=None)
    trace.emit("run.finished", success=True)
    finished = run_session(trace.path.parent, trace.run_id, active=False, paused=False, before=None)
    result = _exercise_refresh(tmp_path, live, [finished], """
        const entry = find("#session-log .session-line:last-child");
        entry.focus();
        while (find("main").hasAttribute("data-refresh-seconds")) {
          await new Promise(resolve => setTimeout(resolve, 10));
        }
        return [entry.tagName, document.activeElement.tagName, document.activeElement.id];
    """, seconds=2)
    assert result == ["A", "SUMMARY", f"entry-{tool}"]


def test_browser_pausing_a_live_log_supersedes_an_unfinished_poll(tmp_path):
    from arondir.dashboard_session import run_session
    from arondir.telemetry import Trace

    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="planning")

    def panel(paused):
        return run_session(trace.path.parent, trace.run_id, active=True, paused=paused, before=None)

    live = panel(False)
    paused = panel(True)
    trace.session.record("planning", "message", "Assistant", "Late response")
    result = _exercise_refresh(tmp_path, live, [paused, panel(False)], """
        const respond = window.fetch;
        let release;
        const poll = await new Promise(started => {
          window.fetch = (url, options) => {
            window.fetch = respond;
            started(options.signal);
            return new Promise(resolve => { release = resolve; });
          };
        });
        await click("#session-log h2 a");
        release(await respond());
        await new Promise(resolve => setTimeout(resolve, 0));
        return [poll.aborted, find("#session-log h2 a").textContent.trim(),
                find("main").hasAttribute("data-refresh-seconds"), !!find(".session-message")];
    """, seconds=2)
    assert result == [True, "Resume live", False, False]


def test_browser_checking_config_reply_keeps_validation_and_reloading_only_resets_file(tmp_path):
    from arondir.dashboard_config import _render

    info = dict(config_repo="acme/conf", config_branch="main", config_path="config.toml",
                github=True, pending=False, initial=True)
    draft = {"revision": "a" * 64, "text": "version = 1"}
    turn = dict(id=1, message="Check version", error=None, result=None)
    pending = dict(latest=1, turns=[turn], has_earlier=False)
    answered = dict(latest=2, turns=[dict(turn, id=2, result=dict(reply="All good", text=""))], has_earlier=True)
    initial = _render("csrf", draft, info, pending, validated=True, message="Unsent question")
    reply = _render("csrf", draft, info, answered, message="Unsent question")
    saved = _render("csrf", dict(text="version = 2", revision="b" * 64), info, answered)
    result = _exercise_refresh(tmp_path, initial, [reply, saved], """
        await click('#config-messages button[value="latest"]');
        const validated = !!find(".config-validation details[open]");
        const cursor = find('[name="after"]').value;
        const answer = find("#config-messages > article:last-of-type .markdown p:last-child").textContent;
        await click("#config-editor a[data-refresh]");
        return [answer, cursor, validated, !!find(".config-validation"), find("#config-message").value,
                find("#config-text").value, find('[name="revision"]').value];
    """)
    assert result == ["All good", "2", True, False, "Unsent question", "version = 2", "b" * 64]


def test_browser_history_reads_use_the_form_url_and_discard_stale_proposals(tmp_path):
    form = (
        '<form id="config-editor" method="post"><textarea id="config-text" name="text">initial</textarea>'
        '<div id="config-agent" data-refresh-scope><button data-refresh name="action" value="latest">'
        'Check reply</button></div></form>'
    )
    stale = form.replace("Check reply", "Apply to editor")
    result = _exercise_refresh(tmp_path, form, [stale, form, form], """
        const base = document.createElement("base");
        base.href = new URL("other/", location.href);
        document.head.append(base);
        const respond = window.fetch;
        const urls = [];
        window.fetch = url => {
          urls.push(url.href);
          return respond();
        };
        const editor = find("#config-text");
        const pending = click("button");
        editor.value = "changed while checking";
        await pending;
        const label = find("button").textContent;
        find("form").setAttribute("action", "");
        await click("button");
        find("form").setAttribute("action", "config");
        await click("button");
        return [label, editor.value, urls[0] === location.href, urls[1] === location.href,
                urls[2] === new URL("config", base.href).href];
    """)
    assert result == ["Check reply", "changed while checking", True, True, True]


def test_browser_only_the_current_request_can_clear_the_busy_indicator(tmp_path):
    initial = ui.refresh_link("") + ui.refresh_link("", "Another")
    result = _exercise_refresh(tmp_path, initial, [initial] * 3, """
        const respond = window.fetch;
        const pending = [];
        window.fetch = () => new Promise(resolve => pending.push(resolve));
        const [first, second] = document.querySelectorAll("a[data-refresh]");
        first.click();
        first.click();
        pending.shift()(await respond());
        await new Promise(resolve => setTimeout(resolve, 0));
        const repeated = first.ariaBusy;
        second.click();
        const moved = [first.ariaBusy, second.ariaBusy];
        pending.shift()(await respond());
        pending.shift()(await respond());
        while (second.ariaBusy) await new Promise(resolve => setTimeout(resolve, 10));
        return [repeated, ...moved, second.ariaBusy];
    """)
    assert result == ["true", None, "true", None]


def test_browser_applies_new_disclosure_defaults_unless_the_reader_toggled_them(tmp_path):
    def body(failed):
        state = " open" if failed else ""
        return ui.refresh_link("") + "".join(
            f'<details class="diag-box" id="{key}"{state}><summary>{key}</summary></details>'
            for key in ("diagnostics", "closed", "opened")
        )

    result = _exercise_refresh(tmp_path, body(False), [body(True), body(False)], """
        find("#closed summary").click();
        find("#closed summary").click();
        find("#opened summary").click();
        const states = () => [...document.querySelectorAll("details")].map(item => item.open);
        await click("a");
        const failed = states();
        await click("a");
        return [failed, states()];
    """)
    assert result == [[True, False, True], [False, False, True]]


def test_browser_backs_off_transient_refresh_errors_and_resets_after_success(tmp_path):
    delays = _exercise_refresh(tmp_path, "Live", [], """
        const now = Date.UTC(2026, 11, 21);
        Date.now = () => now;
        const delays = [];
        return await new Promise(done => {
          window.fetch = async () => {
            // Advance the scheduled polls without waiting minutes for the retries.
            window.setTimeout = (run, ms) => {
              delays.push(ms);
              if (delays.length === 9) done(delays);
              else queueMicrotask(run);
            };
            const attempt = delays.length;
            if (attempt === 0) throw new TypeError("Offline");
            if (attempt < 5) return new Response("", {status: 503});
            if (attempt < 7) {
              const retry = attempt === 5 ? "75" : new Date(now + 90000).toUTCString();
              return new Response("", {status: 429, headers: {"Retry-After": retry}});
            }
            if (attempt === 7) return new Response('<main data-refresh-seconds="2">Recovered</main>',
                                                 {headers: {"Content-Type": "text/html"}});
            return new Response("", {status: 503});
          };
        });
    """, seconds=2)
    assert 2000 < delays[0] < delays[1] < delays[2] < delays[3] < delays[4] <= 60000
    assert delays[5:8] == [75000, 90000, 2000]
    assert 2000 < delays[8] <= 4000


def test_browser_task_refresh_keeps_the_open_batch_and_original_draft_revision(tmp_path):
    from arondir.dashboard_chat import _conversation, _started

    def batch(key):
        task = dict(job_id=key, job_type="implementation", title=key, pr_url=None, pr_from=None,
                    depends_on=[], options={}, target_repo="acme/app", draft="Measure latency")
        return {"plan_id": key, "tasks": [task]}

    def body(*batches):
        chat = dict(conversation_id="c" * 32, revision=len(batches), messages=[], status="submitted",
                    draft="", tasks=[], batches=batches)
        return _conversation(chat, "csrf") + _started(chat, False)

    first = batch("first")
    result = _exercise_refresh(tmp_path, body(first), [body(first, batch("second"))], """
        const original = find(".chat-task");
        original.open = true;
        find("#message").value = "My reply";
        await click("#started a[data-refresh]");
        return [find(".chat-task").dataset.key, original.isConnected && original.open,
                find("#message").value, find('[name="revision"]').value];
    """)
    assert result == ["second", True, "My reply", "1"]


def test_browser_reviews_refresh_preserves_open_row_and_radio_selection(tmp_path):
    from arondir import dashboard_reviews

    public = tmp_path / "public-state"
    public.mkdir()
    pending_id = "a" * 32
    reviewing_id = "b" * 32
    run_id = "c" * 32

    def snapshot(progress):
        (public / "reviews.json").write_text(json.dumps({
            "enabled": True,
            "delay_seconds": 1800,
            "requests": [
                {"id": pending_id, "repo": "acme/app", "number": 1, "title": "Pending PR", "author": "alice", "status": "pending"},
                {"id": reviewing_id, "repo": "acme/app", "number": 2, "title": "Active PR", "author": "bob",
                 "status": "reviewing", "progress": progress, "run_id": run_id},
            ],
            "trusted_repos": [],
            "configured_repos": [],
        }), encoding="utf-8")
        body, _ = dashboard_reviews.render_view(public, "csrf-token", queued=False)
        return body

    initial = snapshot("Review pass 1/2 · default")
    updated = snapshot("Review pass 2/2 · security")
    result = _exercise_refresh(tmp_path, initial, [updated], f"""
        const row = find("#review-{reviewing_id}");
        row.open = true;
        const trust = find('#pending-{pending_id} input[value="trust"]');
        trust.checked = true;
        await click('a[data-refresh]');
        return [
          row.isConnected && row.open,
          trust.isConnected && trust.checked,
          find("#review-{reviewing_id} .rv-progress span").textContent,
        ];
    """, seconds=5)
    assert result == [True, True, "Review pass 2/2 · security"]


def test_browser_updates_a_live_log_without_navigating_and_stops_at_completion(tmp_path, monkeypatch):
    from arondir.dashboard import DashboardApp
    from arondir.telemetry import Trace

    requests = []
    original = DashboardApp.handle_get

    def handle_get(self, route, headers, **options):
        requests.append(headers.get("X-Arondir-Refresh"))
        if len(requests) == 2:
            trace.session.record("planning", "message", "Assistant", "Reply from the first poll")
            trace.emit("run.finished", success=True)
        return original(self, route, headers, **options)

    monkeypatch.setattr(DashboardApp, "handle_get", handle_get)
    with _start_dashboard_harness(tmp_path, monkeypatch, logs_only=True) as (_, base_url, _, _):
        trace = Trace(tmp_path, "run")
        trace.emit("sandbox_started", stage="planning")
        dom = _browser_dom(tmp_path, f"{base_url}/runs/{trace.run_id}")
    assert requests == [None, "1"]
    assert "Reply from the first poll" in dom
    assert "data-refresh-seconds=" not in dom


def _start_dashboard_harness(tmp_path, monkeypatch, *, logs_only=False, state_only=False, extra_argv=()):
    from contextlib import contextmanager
    from http.client import HTTPConnection
    from threading import Thread

    from arondir import dashboard

    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    state = tmp_path / "autoresearch-state"
    meta = tmp_path / "meta"
    inbox = tmp_path / "inbox"

    @contextmanager
    def run_server():
        argv = ["dashboard", "--logs", str(logs), "--port", "0"]
        if state_only:
            state.mkdir(exist_ok=True)
            argv.extend(["--state", str(state)])
        elif not logs_only:
            argv.extend(["--state", str(state), "--meta", str(meta), "--inbox", str(inbox)])
        argv.extend(extra_argv)
        monkeypatch.setattr("sys.argv", argv)

        import socket
        import time

        import uvicorn

        # Use the actual CLI and ASGI server, with an ephemeral loopback socket even
        # when testing a proxy bind. Some tests send raw HTTP over this socket.
        def capture(app, **kwargs):
            nonlocal server
            server = uvicorn.Server(uvicorn.Config(app, **kwargs, log_level="error"))

        server = None
        monkeypatch.setattr(uvicorn, "run", capture)
        dashboard.main()
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        connect_host, port = listener.getsockname()
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        base_url = f"http://{connect_host}:{port}"

        def request(method, path, body=None, headers=None):
            client = HTTPConnection(connect_host, port, timeout=5)
            try:
                req_headers = {"Host": f"{connect_host}:{port}"}
                if headers:
                    req_headers.update(headers)
                client.request(method, path, body=body, headers=req_headers)
                resp = client.getresponse()
                data = resp.read()
                return resp.status, resp.headers, resp.headers.get_all("Set-Cookie") or [], data
            finally:
                client.close()

        try:
            deadline = time.monotonic() + 5.0
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("dashboard server failed to start")
                time.sleep(0.01)
            yield listener.getsockname(), base_url, request, (logs, state, meta, inbox)
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            listener.close()
            assert not thread.is_alive()

    return run_server()


def _seed_meta(meta_dir, *, allowed_repos=None, max_iterations_limit=50, max_minutes_limit=120):
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "allowed-repos.json").write_text(
        json.dumps(
            {
                "allowed_repos": allowed_repos if allowed_repos is not None else ["acme/app"],
                "enabled": True,
                "default_max_iterations": 10,
                "max_iterations_limit": max_iterations_limit,
                "default_max_minutes": 30,
                "max_minutes_limit": max_minutes_limit,
                "default_open_pr": True,
            }
        )
    )


def _extract_csrf(set_cookies, html_body):
    cookie_match = None
    for header in set_cookies:
        m = re.search(r"arondir_csrf=([^;]+)", header)
        if m:
            cookie_match = m.group(1)
            assert "HttpOnly" in header
            assert "SameSite=Strict" in header
            assert "Path=/" in header
    assert cookie_match, f"missing arondir_csrf cookie in {set_cookies}"
    field_match = re.search(r'name="_csrf"\s+value="([^"]+)"', html_body)
    assert field_match, "missing hidden _csrf field in HTML"
    assert field_match.group(1) == cookie_match
    return cookie_match


def test_autoresearch_html_pages_and_svg_sparkline(tmp_path, monkeypatch):
    from arondir.autoresearch_store import enqueue_job, write_state

    strict_csp = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"

    with _start_dashboard_harness(tmp_path, monkeypatch) as (_, _, request, (logs, state, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"])
        meta_data = json.loads((meta / "allowed-repos.json").read_text())

        queued = enqueue_job(
            inbox,
            {"repo": "acme/app", "goal": "Optimize <script>alert(1)</script> latency"},
            meta_data,
        )

        running_id = "1" * 32
        write_state(
            state,
            running_id,
            {
                "job_id": running_id,
                "repo": "acme/app",
                "base_branch": "main",
                "goal_summary": "Speed up <script>alert(1)</script> parser",
                "status": "researching",
                "stop_reason": None,
                "started_at": "2026-12-11T09:00:00Z",
                "finished_at": None,
                "iterations_completed": 3,
                "max_iterations": 10,
                "max_minutes": 30,
                "metric": {
                    "name": "latency",
                    "unit": "ms",
                    "direction": "lower",
                    "baseline": 120.0,
                    "best": 95.0,
                    "delta_pct": -20.83,
                },
                "kept_count": 2,
                "discarded_count": 1,
                "crashed_count": 0,
                "experiments": [
                    {
                        "index": 1,
                        "status": "keep",
                        "metric": 120.0,
                        "commit": "aaa1111",
                        "description": "baseline <script>x</script>",
                        "duration_ms": 1000,
                    },
                    {
                        "index": 2,
                        "status": "discard",
                        "metric": 130.0,
                        "commit": "bbb2222",
                        "description": "regression",
                        "duration_ms": 1100,
                    },
                    {
                        "index": 3,
                        "status": "keep",
                        "metric": 95.0,
                        "commit": "ccc3333",
                        "description": "fast path <img src=x onerror=alert(1)>",
                        "duration_ms": 900,
                    },
                ],
                "branch": "arondir/autoresearch-111111111111",
                "head": "ccc3333",
                "pr_url": "https://github.com/acme/app/pull/42",
                "verification_summary": "2 checks passed",
                "run_id": None,
            },
        )

        done_id = "2" * 32
        write_state(
            state,
            done_id,
            {
                "job_id": done_id,
                "repo": "acme/app",
                "base_branch": "main",
                "goal_summary": "Done job",
                "status": "completed",
                "stop_reason": "max_iterations",
                "started_at": "2026-12-11T08:00:00Z",
                "finished_at": "2026-12-11T08:10:00Z",
                "iterations_completed": 1,
                "max_iterations": 1,
                "max_minutes": 30,
                "metric": {
                    "name": "latency",
                    "unit": "ms",
                    "direction": "lower",
                    "baseline": 100.0,
                    "best": 90.0,
                    "delta_pct": -10.0,
                },
                "kept_count": 1,
                "discarded_count": 0,
                "crashed_count": 0,
                "experiments": [
                    {
                        "index": 1,
                        "status": "keep",
                        "metric": 90.0,
                        "commit": "ddd4444",
                        "description": "improved",
                        "duration_ms": 500,
                    }
                ],
                "branch": "arondir/autoresearch-222222222222",
                "head": "ddd4444",
                "pr_url": "javascript:alert(1)",
                "verification_summary": None,
                "run_id": None,
            },
        )

        status_root, _, _, root_body = request("GET", "/")
        assert status_root == 200
        assert 'href="/autoresearch"' in root_body.decode()

        status_list, hdrs_list, cookies_list, list_body = request("GET", "/autoresearch")
        assert status_list == 200
        assert hdrs_list.get("Content-Security-Policy") == f"{strict_csp}; {ui.REFRESH_CSP}"
        assert hdrs_list.get("Cache-Control") == "no-store"
        assert hdrs_list.get("X-Content-Type-Options") == "nosniff"
        list_html = list_body.decode()
        assert 'href="/autoresearch/new"' in list_html
        assert queued["job_id"] in list_html
        assert running_id in list_html
        assert "<script>" not in list_html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in list_html

        status_new, hdrs_new, cookies_new, new_body = request("GET", "/autoresearch/new")
        assert status_new == 200
        assert hdrs_new.get("Content-Security-Policy") == strict_csp
        new_html = new_body.decode()
        _extract_csrf(cookies_new, new_html)
        assert 'data-refresh-seconds=' not in new_html
        assert 'action="/autoresearch/new"' in new_html

        status_run, hdrs_run, _, run_body = request("GET", f"/autoresearch/{running_id}")
        assert status_run == 200
        assert hdrs_run.get("Content-Security-Policy") == f"{strict_csp}; {ui.REFRESH_CSP}"
        assert hdrs_run.get("Cache-Control") == "no-store"
        assert hdrs_run.get("X-Content-Type-Options") == "nosniff"
        run_html = run_body.decode()
        assert 'data-refresh-seconds="5"' in run_html
        assert "<svg" in run_html
        assert "<script>" not in run_html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in run_html
        assert "&lt;img src=x onerror=alert(1)&gt;" in run_html
        assert 'href="https://github.com/acme/app/pull/42"' in run_html
        assert 'action="/autoresearch/' + running_id + '/cancel"' in run_html

        status_done, hdrs_done, _, done_body = request("GET", f"/autoresearch/{done_id}")
        assert status_done == 200
        assert hdrs_done.get("Content-Security-Policy") == strict_csp
        done_html = done_body.decode()
        assert 'data-refresh-seconds=' not in done_html
        assert "<svg" in done_html
        assert 'href="javascript:' not in done_html


def test_autoresearch_form_post_csrf_origin_and_redirect(tmp_path, monkeypatch):
    from urllib.parse import urlencode

    with _start_dashboard_harness(tmp_path, monkeypatch) as (_, base_url, request, (_, state, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"])
        status, _, cookies, body = request("GET", "/autoresearch/new")
        assert status == 200
        csrf = _extract_csrf(cookies, body.decode())

        form_fields = {
            "_csrf": csrf,
            "repo": "acme/app",
            "goal": "Speed up query planner",
            "public_title": "Optimize query planner",
            "base_branch": "main",
            "max_iterations": "5",
            "max_minutes": "15",
            "open_pr": "false",
        }
        encoded = urlencode(form_fields).encode()

        # Cross-origin Origin -> 403, writes zero files
        st_bad_origin, _, _, _ = request(
            "POST",
            "/autoresearch/new",
            body=encoded,
            headers={
                "Origin": "https://evil.example",
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_bad_origin == 403
        assert not inbox.exists() or list(inbox.iterdir()) == []

        # Missing CSRF token -> 403, writes zero files
        no_csrf_encoded = urlencode({k: v for k, v in form_fields.items() if k != "_csrf"}).encode()
        st_no_csrf, _, _, _ = request(
            "POST",
            "/autoresearch/new",
            body=no_csrf_encoded,
            headers={
                "Origin": base_url,
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_no_csrf == 403
        assert not inbox.exists() or list(inbox.iterdir()) == []

        # Mismatched CSRF cookie -> 403, writes zero files
        st_bad_csrf, _, _, _ = request(
            "POST",
            "/autoresearch/new",
            body=encoded,
            headers={
                "Origin": base_url,
                "Cookie": "arondir_csrf=forged.token",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_bad_csrf == 403
        assert not inbox.exists() or list(inbox.iterdir()) == []

        # Missing both Origin and Referer -> 403
        st_no_origin, _, _, _ = request(
            "POST",
            "/autoresearch/new",
            body=encoded,
            headers={
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_no_origin == 403

        # Invalid numeric field -> 400 inline on the same form with preserved values and opened advanced options
        bad_num = dict(form_fields, max_iterations="not-a-number", metric_name="latency <ms>")
        st_bad_num, hdrs_bad_num, _, body_bad_num = request(
            "POST",
            "/autoresearch/new",
            body=urlencode(bad_num).encode(),
            headers={
                "Origin": base_url,
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_bad_num == 400
        assert "text/html" in (hdrs_bad_num.get("Content-Type") or "")
        bad_html = body_bad_num.decode("utf-8")
        assert 'class="banner error" role="alert"' in bad_html
        assert 'action="/autoresearch/new"' in bad_html
        assert "Speed up query planner" in bad_html
        assert 'value="not-a-number"' in bad_html
        assert 'value="latency &lt;ms&gt;"' in bad_html
        assert '<details class="ui-advanced" open>' in bad_html
        assert '<option value="false" selected>No (local only)</option>' in bad_html
        assert "data-refresh-seconds=" not in bad_html

        # Valid POST -> 303 redirect and creates inbox/job-<id>.json
        st_ok, hdrs_ok, _, _ = request(
            "POST",
            "/autoresearch/new",
            body=encoded,
            headers={
                "Origin": base_url,
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_ok == 303
        location = hdrs_ok.get("Location") or ""
        assert location.startswith("/autoresearch/")
        job_id = location.rsplit("/", 1)[-1]
        job_file = inbox / f"job-{job_id}.json"
        assert job_file.is_file()
        job_data = json.loads(job_file.read_text())
        assert job_data["repo"] == "acme/app"
        assert job_data["max_iterations"] == 5
        assert job_data["max_minutes"] == 15
        assert job_data["open_pr"] is False

        # Cross-origin cancel -> 403
        cancel_body = urlencode({"_csrf": csrf}).encode()
        st_cancel_evil, _, _, _ = request(
            "POST",
            f"/autoresearch/{job_id}/cancel",
            body=cancel_body,
            headers={
                "Origin": "https://evil.example",
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_cancel_evil == 403
        assert not (inbox / f"cancel-{job_id}.json").exists()

        # Valid cancel via same-origin Referer -> 303 and creates inbox/cancel-<id>.json
        st_cancel_ok, hdrs_cancel, _, _ = request(
            "POST",
            f"/autoresearch/{job_id}/cancel",
            body=cancel_body,
            headers={
                "Referer": f"{base_url}/autoresearch/{job_id}",
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_cancel_ok == 303
        assert hdrs_cancel.get("Location") == f"/autoresearch/{job_id}"
        assert (inbox / f"cancel-{job_id}.json").is_file()


def test_autoresearch_json_api_validation_and_hardening(tmp_path, monkeypatch):
    import socket

    with _start_dashboard_harness(tmp_path, monkeypatch) as (address, base_url, request, (_, state, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"], max_iterations_limit=20)

        # Wrong Content-Type -> 415
        st_ct, hdrs_ct, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=b"repo=acme/app&goal=test",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st_ct in (400, 415)
        assert hdrs_ct.get("Cache-Control") == "no-store"
        assert hdrs_ct.get("X-Content-Type-Options") == "nosniff"

        st_txt, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=b'{"repo":"acme/app","goal":"test"}',
            headers={"Content-Type": "text/plain"},
        )
        assert st_txt == 415

        # Cross-origin Origin -> 403
        st_origin, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json.dumps({"repo": "acme/app", "goal": "test"}).encode(),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
        )
        assert st_origin == 403

        # Opaque "null" Origin -> 403
        st_null_origin, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json.dumps({"repo": "acme/app", "goal": "test"}).encode(),
            headers={"Content-Type": "application/json", "Origin": "null"},
        )
        assert st_null_origin == 403

        # Body > 64 KiB -> 413
        oversized = json.dumps({"repo": "acme/app", "goal": "x" * 70000}).encode()
        st_big, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=oversized,
            headers={"Content-Type": "application/json"},
        )
        assert st_big == 413

        # Uvicorn rejects malformed lengths before the application sees them.
        host, port = address
        for expected, framing in (
            (411, "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n\r\n"),
            (411, "Connection: close\r\n\r\n"),
            (400, "Content-Length: -5\r\nConnection: close\r\n\r\n"),
            (413, "Content-Length: 75000\r\nConnection: close\r\n\r\n"),
        ):
            request_bytes = (
                f"POST /api/autoresearch/jobs HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Content-Type: application/json\r\n{framing}"
            ).encode()
            with socket.create_connection(address, timeout=5) as sock:
                sock.sendall(request_bytes)
                assert int(sock.makefile("rb").readline().split()[1]) == expected
        assert not inbox.exists() or not list(inbox.iterdir())

        # Disallowed repo -> 400
        st_repo, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json.dumps({"repo": "other/evil", "goal": "test"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st_repo == 400

        # max_iterations > max_iterations_limit -> 400
        st_iter, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json.dumps({"repo": "acme/app", "goal": "test", "max_iterations": 21}).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st_iter == 400

        # Valid POST without Origin (non-browser CLI/MCP client) -> 201
        st_create, hdrs_create, _, body_create = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json.dumps({"repo": "acme/app", "goal": "Optimize JSON parser", "max_iterations": 5}).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st_create == 201
        assert hdrs_create.get("Cache-Control") == "no-store"
        assert hdrs_create.get("X-Content-Type-Options") == "nosniff"
        created = json.loads(body_create)
        job_id = created["job_id"]
        assert created == {"job_id": job_id, "status": "queued"}

        # GET list -> 200
        st_list, hdrs_list, _, body_list = request("GET", "/api/autoresearch/jobs")
        assert st_list == 200
        assert hdrs_list.get("Cache-Control") == "no-store"
        assert hdrs_list.get("X-Content-Type-Options") == "nosniff"
        listed = json.loads(body_list)
        assert any(item["job_id"] == job_id for item in listed["jobs"])
        assert listed["meta"]["allowed_repos"] == ["acme/app"]

        # GET detail -> 200
        st_get, _, _, body_get = request("GET", f"/api/autoresearch/jobs/{job_id}")
        assert st_get == 200
        detail = json.loads(body_get)
        assert detail["job_id"] == job_id
        assert detail["status"] == "queued"

        # POST cancel -> 202
        st_cancel, _, _, body_cancel = request(
            "POST",
            f"/api/autoresearch/jobs/{job_id}/cancel",
            body=b"{}",
            headers={"Content-Type": "application/json", "Origin": base_url},
        )
        assert st_cancel == 202
        assert json.loads(body_cancel) == {"job_id": job_id, "cancel_requested": True}
        assert (inbox / f"cancel-{job_id}.json").is_file()

        # Invalid/traversal job_id -> 404 or 400
        for bad_target in (
            "/api/autoresearch/jobs/not-a-valid-id",
            "/api/autoresearch/jobs/../../etc/passwd",
            "/api/autoresearch/jobs/..%2fsecret",
            "/autoresearch/../../etc/passwd",
        ):
            st_bad_id, _, _, _ = request("GET", bad_target)
            assert st_bad_id in (400, 404)

        # Symlinked state file -> 404 (HTML 404 under /autoresearch* uses strict CSP + nosniff + no-store)
        state.mkdir(parents=True, exist_ok=True)
        sym_id = "f" * 32
        secret_target = tmp_path / "secret.json"
        secret_target.write_text(json.dumps({"job_id": sym_id, "status": "completed"}))
        (state / f"{sym_id}.json").symlink_to(secret_target)
        st_sym_api, _, _, _ = request("GET", f"/api/autoresearch/jobs/{sym_id}")
        assert st_sym_api == 404
        st_sym_html, hdrs_sym_html, _, sym_html_body = request("GET", f"/autoresearch/{sym_id}")
        assert st_sym_html == 404
        assert hdrs_sym_html.get("Content-Security-Policy") == "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
        assert hdrs_sym_html.get("X-Content-Type-Options") == "nosniff"
        assert hdrs_sym_html.get("Cache-Control") == "no-store"
        assert b"Request error (404)" in sym_html_body

        # Missing autoresearch job HTML route -> 404 with strict security headers
        st_missing_html, hdrs_missing_html, _, _ = request("GET", f"/autoresearch/{'9' * 32}")
        assert st_missing_html == 404
        assert hdrs_missing_html.get("Content-Security-Policy") == "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"
        assert hdrs_missing_html.get("X-Content-Type-Options") == "nosniff"
        assert hdrs_missing_html.get("Cache-Control") == "no-store"

        # Non-string metric["name"] in state snapshot renders detail page cleanly
        from arondir.autoresearch_store import write_state

        num_metric_id = "c" * 32
        write_state(
            state,
            num_metric_id,
            {
                "job_id": num_metric_id,
                "repo": "acme/app",
                "status": "completed",
                "metric": {"name": 123, "unit": "ms", "direction": "lower", "baseline": 10.0, "best": 5.0},
            },
        )
        st_num_metric, _, _, body_num_metric = request("GET", f"/autoresearch/{num_metric_id}")
        assert st_num_metric == 200
        assert b"Metric (123)" in body_num_metric

        # 5000-digit integer JSON payload and deeply nested JSON payload return 400 cleanly
        huge_int_body = ('{"repo":"acme/app","goal":"test","max_iterations":' + ("9" * 5000) + "}").encode("utf-8")
        st_huge_int, _, _, body_huge_int = request(
            "POST",
            "/api/autoresearch/jobs",
            body=huge_int_body,
            headers={"Content-Type": "application/json"},
        )
        assert st_huge_int == 400
        assert json.loads(body_huge_int)["error"] == "Invalid JSON payload"

        deep_json_body = (('{"a":' * 10000) + "1" + ("}" * 10000)).encode("utf-8")
        st_deep_json, _, _, body_deep_json = request(
            "POST",
            "/api/autoresearch/jobs",
            body=deep_json_body,
            headers={"Content-Type": "application/json"},
        )
        assert st_deep_json == 400
        # Python <3.15 hits RecursionError -> "Invalid JSON payload"; Python 3.15+ parses iteratively
        # and fails submission validation cleanly with 400.
        assert json.loads(body_deep_json)["error"] in {
            "Invalid JSON payload",
            "repo must be a valid owner/repository",
        }

        # Symlinked inbox job file -> 404
        sym_inbox_id = "e" * 32
        (inbox / f"job-{sym_inbox_id}.json").symlink_to(secret_target)
        st_sym_inbox, _, _, _ = request("GET", f"/api/autoresearch/jobs/{sym_inbox_id}")
        assert st_sym_inbox == 404

        # HTML POST > 64 KiB -> 413
        _, _, cookies_html, body_html = request("GET", "/autoresearch/new")
        csrf_html = _extract_csrf(cookies_html, body_html.decode())
        st_html_big, _, _, _ = request(
            "POST",
            "/autoresearch/new",
            body=f"_csrf={csrf_html}&repo=acme/app&goal=" + ("a" * 70000),
            headers={
                "Origin": base_url,
                "Cookie": f"arondir_csrf={csrf_html}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_html_big == 413


def test_legacy_dashboard_command_uses_web_health_and_authentication(tmp_path, monkeypatch):
    monkeypatch.setenv("ARONDIR_ADMIN_PASSWORD", "test-password")
    with _start_dashboard_harness(tmp_path, monkeypatch) as (_, _, request, _):
        status, _, _, body = request("GET", "/healthz")
        assert status == 200 and json.loads(body) == {"ok": True}
        for path in ("/", "/autoresearch"):
            status, headers, _, _ = request("GET", path)
            assert status == 303 and headers["Location"].startswith("/login?")
        assert request("GET", "/api/autoresearch/jobs")[0] == 401


def test_dashboard_logs_only_mode_remains_read_only(tmp_path, monkeypatch):
    with _start_dashboard_harness(tmp_path, monkeypatch, logs_only=True) as (_, _, request, _):
        st_root, _, _, body_root = request("GET", "/")
        assert st_root == 200
        assert "/autoresearch" not in body_root.decode()
        assert 'href="/monitoring"' in body_root.decode()
        status, _, cookies, checks = request("GET", "/monitoring")
        assert status == 200 and b"No checks recorded yet" in checks
        assert b'action="/queue"' not in checks and not cookies

        for method, path, headers, body in (
            ("GET", "/queue", {}, None),
            ("POST", "/queue", {}, None),
            ("GET", "/autoresearch", {}, None),
            ("GET", f"/autoresearch/{'a' * 32}", {}, None),
            ("POST", "/autoresearch/new", {"Content-Type": "application/x-www-form-urlencoded"}, b"repo=acme/app"),
            ("GET", "/api/autoresearch/jobs", {}, None),
            ("POST", "/api/autoresearch/jobs", {"Content-Type": "application/json"}, b"{}"),
        ):
            status, _, _, _ = request(method, path, body=body, headers=headers)
            assert status == 404


def test_dashboard_inbox_without_metadata_can_list_and_cancel_queued_jobs(tmp_path, monkeypatch):
    from arondir.autoresearch_store import enqueue_job, is_cancelled

    inbox = tmp_path / "inbox"
    payload = {"repo": "acme/app", "goal": "Reduce latency"}
    job = enqueue_job(inbox, payload, {"enabled": True, "allowed_repos": ["acme/app"]})
    job_id = job["job_id"]
    with _start_dashboard_harness(
        tmp_path, monkeypatch, logs_only=True, extra_argv=("--inbox", str(inbox)),
    ) as (_, base_url, request, _):
        assert b'href="/autoresearch"' in request("GET", "/")[3]
        status, _, _, page = request("GET", "/autoresearch")
        assert status == 200 and job_id.encode() in page
        status, _, _, body = request("GET", "/api/autoresearch/jobs")
        assert status == 200
        assert [item["job_id"] for item in json.loads(body)["jobs"]] == [job_id]

        headers = {"Content-Type": "application/json", "Origin": base_url}
        status, _, _, body = request("POST", "/api/autoresearch/jobs", json.dumps(payload), headers)
        assert status == 400 and json.loads(body)["error"] == "autoresearch is disabled"
        status, _, _, _ = request("POST", f"/api/autoresearch/jobs/{job_id}/cancel", b"{}", headers)
        assert status == 202
        assert is_cancelled(inbox, job_id)


def test_dashboard_state_only_mode_is_read_only(tmp_path, monkeypatch):
    with _start_dashboard_harness(tmp_path, monkeypatch, state_only=True) as (_, _, request, _):
        st_list, _, _, body_list = request("GET", "/autoresearch")
        assert st_list == 200
        assert 'action="/autoresearch/new"' not in body_list.decode()

        st_api, _, _, _ = request("GET", "/api/autoresearch/jobs")
        assert st_api == 200

        for method, path, headers, body in (
            ("POST", "/autoresearch/new", {"Content-Type": "application/x-www-form-urlencoded"}, b"repo=acme/app"),
            ("POST", "/api/autoresearch/jobs", {"Content-Type": "application/json"}, b"{}"),
        ):
            status, _, _, _ = request(method, path, body=body, headers=headers)
            assert status == 404


def test_non_ascii_csrf_and_overlong_content_length_rejected(tmp_path, monkeypatch):
    import socket
    from urllib.parse import urlencode

    with _start_dashboard_harness(tmp_path, monkeypatch) as (address, base_url, request, (_, _, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"])
        host, port = address

        # Non-ASCII CSRF cookie on GET /autoresearch mints a fresh cookie and returns 200
        with socket.create_connection((host, port), timeout=5) as sock:
            raw_get = (
                f"GET /autoresearch HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Cookie: arondir_csrf=caf\xe9.sig\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("latin-1")
            sock.sendall(raw_get)
            raw_resp = sock.makefile("rb").read().decode("utf-8", errors="replace")
        assert raw_resp.splitlines()[0].startswith("HTTP/1.0 200") or raw_resp.splitlines()[0].startswith("HTTP/1.1 200")
        assert "set-cookie: arondir_csrf=" in raw_resp.lower()

        # Fetch valid CSRF token for comparison
        st, _, cookies, body = request("GET", "/autoresearch/new")
        assert st == 200
        csrf = _extract_csrf(cookies, body.decode())

        # Non-ASCII CSRF cookie on POST /autoresearch/new -> 403, writes zero files
        form_bytes = urlencode({"_csrf": csrf, "repo": "acme/app", "goal": "test"}).encode("utf-8")
        with socket.create_connection((host, port), timeout=5) as sock:
            raw_post = (
                f"POST /autoresearch/new HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Origin: {base_url}\r\n"
                f"Cookie: arondir_csrf=caf\xe9.sig\r\n"
                f"Content-Type: application/x-www-form-urlencoded\r\n"
                f"Content-Length: {len(form_bytes)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("latin-1") + form_bytes
            sock.sendall(raw_post)
            raw_post_resp = sock.makefile("rb").read().decode("utf-8", errors="replace")
        assert "403" in raw_post_resp.splitlines()[0]
        assert not inbox.exists() or list(inbox.iterdir()) == []

        # Non-ASCII _csrf form value with valid ASCII cookie -> 403, writes zero files
        non_ascii_form = urlencode({"_csrf": "café.sig", "repo": "acme/app", "goal": "test"}).encode("utf-8")
        st_non_ascii_form, _, _, _ = request(
            "POST",
            "/autoresearch/new",
            body=non_ascii_form,
            headers={
                "Origin": base_url,
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_non_ascii_form == 403
        assert not inbox.exists() or list(inbox.iterdir()) == []

        # Overlong lengths may be rejected by the HTTP parser before reaching the app.
        huge_cl = "9" * 5000
        with socket.create_connection((host, port), timeout=5) as sock:
            raw_cl_req = (
                f"POST /api/autoresearch/jobs HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {huge_cl}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(raw_cl_req)
            raw_cl_resp = sock.makefile("rb").read().decode("utf-8", errors="replace")
        assert int(raw_cl_resp.splitlines()[0].split()[1]) in (400, 413)


def test_autoresearch_retry_routes_csrf_and_privacy(tmp_path, monkeypatch):
    from urllib.parse import urlencode

    from arondir.autoresearch_store import enqueue_job, write_state

    strict_csp = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"

    with _start_dashboard_harness(tmp_path, monkeypatch) as (_, base_url, request, (_, state, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"])
        meta_data = json.loads((meta / "allowed-repos.json").read_text())

        failed_id = "1" * 32
        secret_goal = "Secret full goal text with internal constraint XYZ-999"
        write_state(
            state,
            failed_id,
            {
                "job_id": failed_id,
                "repo": "acme/app",
                "base_branch": "main",
                "goal_summary": "Secret full goal text",
                "status": "failed",
                "stop_reason": "verification_failed",
                "retry_spec": {
                    "repo": "acme/app",
                    "goal": secret_goal,
                    "base_branch": "main",
                    "public_title": "Public title",
                    "max_iterations": 7,
                    "max_minutes": 20,
                    "open_pr": True,
                    "measure_cmd": "./private-bench.sh --token=secret",
                    "checks_cmd": "pytest -q --private",
                    "metric_name": "latency",
                    "metric_unit": "ms",
                    "metric_direction": "lower",
                },
            },
        )

        git_spec_id = "2" * 32
        write_state(
            state,
            git_spec_id,
            {
                "job_id": git_spec_id,
                "repo": "acme/app",
                "goal_summary": "Git-queued spec",
                "status": "failed",
                "stop_reason": "error",
            },
        )

        active_id = "3" * 32
        write_state(
            state,
            active_id,
            {
                "job_id": active_id,
                "repo": "acme/app",
                "goal_summary": "Currently running",
                "status": "researching",
                "retry_spec": {"repo": "acme/app", "goal": "Still running"},
            },
        )

        queued = enqueue_job(inbox, {"repo": "acme/app", "goal": "Still queued"}, meta_data)

        # Public JSON endpoints never expose retry_spec, measure_cmd, checks_cmd, or full goal.
        st_list, _, _, body_list = request("GET", "/api/autoresearch/jobs")
        assert st_list == 200
        raw_list = body_list.decode("utf-8")
        for secret in ("retry_spec", "measure_cmd", "checks_cmd", "private-bench.sh", "--private", "XYZ-999"):
            assert secret not in raw_list

        st_get, _, _, body_get = request("GET", f"/api/autoresearch/jobs/{failed_id}")
        assert st_get == 200
        raw_get = body_get.decode("utf-8")
        for secret in ("retry_spec", "measure_cmd", "checks_cmd", "private-bench.sh", "--private", "XYZ-999"):
            assert secret not in raw_get
        detail_failed = json.loads(raw_get)
        assert detail_failed["retryable"] is True

        detail_git = json.loads(request("GET", f"/api/autoresearch/jobs/{git_spec_id}")[3].decode("utf-8"))
        assert detail_git["retryable"] is False

        detail_active = json.loads(request("GET", f"/api/autoresearch/jobs/{active_id}")[3].decode("utf-8"))
        assert detail_active["retryable"] is False

        # Detail HTML shows Retry job button ONLY for retryable jobs.
        st_html, _, cookies, html_failed_bytes = request("GET", f"/autoresearch/{failed_id}")
        assert st_html == 200
        html_failed = html_failed_bytes.decode("utf-8")
        csrf = _extract_csrf(cookies, html_failed)
        assert f'action="/autoresearch/{failed_id}/retry"' in html_failed
        assert "Retry job</button>" in html_failed

        html_git = request("GET", f"/autoresearch/{git_spec_id}")[3].decode("utf-8")
        assert "/retry" not in html_git

        html_active = request("GET", f"/autoresearch/{active_id}")[3].decode("utf-8")
        assert "/retry" not in html_active

        # HTML POST /autoresearch/<id>/retry: cross-origin/missing CSRF -> 403
        st_bad_csrf, _, _, _ = request(
            "POST",
            f"/autoresearch/{failed_id}/retry",
            body=urlencode({"_csrf": "wrong.token"}).encode("utf-8"),
            headers={
                "Origin": base_url,
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_bad_csrf == 403

        st_bad_origin, _, _, _ = request(
            "POST",
            f"/autoresearch/{failed_id}/retry",
            body=urlencode({"_csrf": csrf}).encode("utf-8"),
            headers={
                "Origin": "https://evil.example",
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_bad_origin == 403

        # HTML POST /autoresearch/<id>/retry: valid CSRF + same-origin -> 303 to new job
        st_html_retry, hdrs_retry, _, _ = request(
            "POST",
            f"/autoresearch/{failed_id}/retry",
            body=urlencode({"_csrf": csrf}).encode("utf-8"),
            headers={
                "Origin": base_url,
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_html_retry == 303
        new_loc = hdrs_retry.get("Location") or ""
        assert new_loc.startswith("/autoresearch/")
        new_html_id = new_loc.rsplit("/", 1)[-1]
        assert new_html_id != failed_id
        enqueued_html = json.loads((inbox / f"job-{new_html_id}.json").read_text(encoding="utf-8"))
        assert enqueued_html["goal"] == secret_goal
        assert enqueued_html["measure_cmd"] == "./private-bench.sh --token=secret"
        assert enqueued_html["checks_cmd"] == "pytest -q --private"
        assert enqueued_html["max_iterations"] == 7

        # HTML POST on active job -> 409 inline on detail page with strict CSP and no refresh
        st_html_conflict, hdrs_conflict, _, body_conflict = request(
            "POST",
            f"/autoresearch/{active_id}/retry",
            body=urlencode({"_csrf": csrf}).encode("utf-8"),
            headers={
                "Origin": base_url,
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_html_conflict == 409
        assert "text/html" in (hdrs_conflict.get("Content-Type") or "")
        assert hdrs_conflict.get("Content-Security-Policy") == strict_csp
        conflict_html = body_conflict.decode("utf-8")
        assert 'class="banner error" role="alert"' in conflict_html
        assert "Cannot retry an active job" in conflict_html
        assert "Experiments" in conflict_html
        assert "data-refresh-seconds=" not in conflict_html

        # JSON POST /api/autoresearch/jobs/<id>/retry -> 201
        st_api_retry, _, _, body_api_retry = request(
            "POST",
            f"/api/autoresearch/jobs/{failed_id}/retry",
            body=b"",
            headers={"Content-Type": "application/json", "Origin": base_url},
        )
        assert st_api_retry == 201
        retry_resp = json.loads(body_api_retry.decode("utf-8"))
        new_api_id = retry_resp["job_id"]
        assert retry_resp == {"job_id": new_api_id, "status": "queued", "retried_from": failed_id}
        assert (inbox / f"job-{new_api_id}.json").is_file()

        # JSON POST on active & queued jobs -> 409
        assert (
            request(
                "POST",
                f"/api/autoresearch/jobs/{active_id}/retry",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )[0]
            == 409
        )
        assert (
            request(
                "POST",
                f"/api/autoresearch/jobs/{queued['job_id']}/retry",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )[0]
            == 409
        )

        # JSON POST on terminal job without retry_spec -> 400
        assert (
            request(
                "POST",
                f"/api/autoresearch/jobs/{git_spec_id}/retry",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )[0]
            == 400
        )

        # JSON POST on missing job -> 404
        assert (
            request(
                "POST",
                f"/api/autoresearch/jobs/{'9' * 32}/retry",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )[0]
            == 404
        )

        # Symlinked state file -> 404
        sym_id = "e" * 32
        secret_file = tmp_path / "secret_state.json"
        secret_file.write_text(json.dumps({"job_id": sym_id, "status": "failed", "retry_spec": {"repo": "acme/app", "goal": "x"}}))
        (state / f"{sym_id}.json").symlink_to(secret_file)
        assert (
            request(
                "POST",
                f"/api/autoresearch/jobs/{sym_id}/retry",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )[0]
            == 404
        )


def test_autoresearch_retry_disabled_in_read_only_mode(tmp_path, monkeypatch):
    from arondir.autoresearch_store import write_state

    with _start_dashboard_harness(tmp_path, monkeypatch, state_only=True) as (_, _, request, (_, state, _, _)):
        job_id = "4" * 32
        write_state(
            state,
            job_id,
            {
                "job_id": job_id,
                "repo": "acme/app",
                "status": "failed",
                "retry_spec": {"repo": "acme/app", "goal": "Retry me"},
            },
        )
        st_page, _, _, body_page = request("GET", f"/autoresearch/{job_id}")
        assert st_page == 200
        assert "/retry" not in body_page.decode("utf-8")
        assert (
            request(
                "POST",
                f"/api/autoresearch/jobs/{job_id}/retry",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )[0]
            == 404
        )


def test_autoresearch_diagnostics_and_playbook_rendering_and_xss_escaping(tmp_path, monkeypatch):
    from arondir.autoresearch_store import write_state

    strict_csp = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"

    with _start_dashboard_harness(tmp_path, monkeypatch) as (_, _, request, (_, state, meta, _)):
        _seed_meta(meta, allowed_repos=["acme/app"])

        failed_id = "a" * 32
        write_state(
            state,
            failed_id,
            {
                "job_id": failed_id,
                "repo": "acme/app",
                "status": "failed",
                "stop_reason": "verification_failed",
                "diagnostic_tail": (
                    "\x1b[31mFAIL <script>alert(1)</script>\x1b[0m "
                    "at /home/alice/repo/test.py with ghp_1234567890abcdef"
                ),
                "prompt_summary": "Playbook <img src=x onerror=alert(2)> at /Users/bob/proj",
                "experiments": [
                    {"index": 1, "status": "keep", "metric": 10, "description": "Baseline"},
                    {
                        "index": 2,
                        "status": "crash",
                        "metric": None,
                        "commit": "abc1234",
                        "description": "Crash step",
                        "duration_ms": 200,
                        "diagnostic": "Trace <script>exp()</script> sk-1234567890",
                    }
                ],
            },
        )

        done_id = "b" * 32
        write_state(
            state,
            done_id,
            {
                "job_id": done_id,
                "repo": "acme/app",
                "status": "completed",
                "stop_reason": "completed",
                "diagnostic_tail": "minor warning",
                "prompt_summary": "Done playbook",
                "experiments": [],
            },
        )

        # JSON API returns sanitized bounded diagnostics.
        st_api, _, _, body_api = request("GET", f"/api/autoresearch/jobs/{failed_id}")
        assert st_api == 200
        api_snap = json.loads(body_api.decode("utf-8"))
        assert api_snap["diagnostic_tail"] == "FAIL <script>alert(1)</script> at [redacted-path] with [redacted]"
        assert api_snap["prompt_summary"] == "Playbook <img src=x onerror=alert(2)> at [redacted-path]"
        assert api_snap["experiments"][1]["diagnostic"] == "Trace <script>exp()</script> [redacted]"

        # Failed job HTML opens diagnostic tail <details> by default, escapes XSS, preserves strict CSP.
        st_fail, hdrs_fail, _, body_fail = request("GET", f"/autoresearch/{failed_id}")
        assert st_fail == 200
        assert hdrs_fail.get("Content-Security-Policy") == strict_csp
        html_fail = body_fail.decode("utf-8")
        assert '<details class="diag-box" open><summary>Diagnostic tail</summary><pre class="diag">' in html_fail
        assert '<details class="diag-box" id="research-playbook"><summary>Research playbook (.auto/prompt.md)</summary>' in html_fail
        assert '<details class="exp-diag"><summary>Output</summary><pre>Trace &lt;script&gt;exp()&lt;/script&gt; [redacted]</pre></details>' in html_fail
        assert "<script>" not in html_fail
        assert "<img src=x" not in html_fail
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_fail
        assert "&lt;img src=x onerror=alert(2)&gt;" in html_fail
        assert "ghp_" not in html_fail
        assert "/home/" not in html_fail

        # Completed job renders diagnostic tail collapsed (no open attribute).
        st_done, _, _, body_done = request("GET", f"/autoresearch/{done_id}")
        assert st_done == 200
        html_done = body_done.decode("utf-8")
        assert '<details class="diag-box"><summary>Diagnostic tail</summary><pre class="diag">minor warning</pre></details>' in html_done
        assert '<details class="diag-box" open>' not in html_done


def test_dashboard_host_allowlist_blocks_dns_rebinding_and_supports_proxied_mode(tmp_path, monkeypatch):
    from urllib.parse import urlencode

    # 1. Default loopback bind rejects DNS-rebinding Host even when Origin matches forged Host.
    with _start_dashboard_harness(tmp_path / "loopback", monkeypatch) as (address, _, request, (_, _, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"])
        _, port = address
        st_get, _, cookies, body_get = request("GET", "/autoresearch/new")
        assert st_get == 200
        csrf = _extract_csrf(cookies, body_get.decode("utf-8"))
        assert csrf

        rebind_host = f"evil.example:{port}"
        form_body = urlencode({"_csrf": csrf, "repo": "acme/app", "goal": "Rebind HTML"}).encode("utf-8")
        st_html, _, _, _ = request(
            "POST",
            "/autoresearch/new",
            body=form_body,
            headers={
                "Host": rebind_host,
                "Origin": f"http://{rebind_host}",
                "Cookie": f"arondir_csrf={csrf}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert st_html == 403

        json_body = json.dumps({"repo": "acme/app", "goal": "Rebind JSON"}).encode("utf-8")
        st_json_origin, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json_body,
            headers={
                "Host": rebind_host,
                "Origin": f"http://{rebind_host}",
                "Content-Type": "application/json",
            },
        )
        assert st_json_origin == 403

        st_json_no_origin, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json_body,
            headers={"Host": rebind_host, "Content-Type": "application/json"},
        )
        assert st_json_no_origin == 403
        assert not inbox.exists() or list(inbox.iterdir()) == []

    # 2. Explicit --allowed-host allows configured proxy host and blocks unallowlisted hosts.
    with _start_dashboard_harness(
        tmp_path / "explicit",
        monkeypatch,
        extra_argv=("--allowed-host", "arondir.example.com"),
    ) as (_, _, request, (_, _, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"])
        json_body = json.dumps({"repo": "acme/app", "goal": "Allowed host"}).encode("utf-8")
        st_ok, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json_body,
            headers={
                "Host": "arondir.example.com",
                "Origin": "https://arondir.example.com",
                "Content-Type": "application/json",
            },
        )
        assert st_ok == 201

        st_denied, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json_body,
            headers={
                "Host": "evil.example",
                "Origin": "https://evil.example",
                "Content-Type": "application/json",
            },
        )
        assert st_denied == 403
        assert len(list(inbox.glob("job-*.json"))) == 1

    # 3. Non-loopback bind (e.g. Nori --bind 0.0.0.0) without --allowed-host preserves proxy Host forwarding.
    with _start_dashboard_harness(
        tmp_path / "proxied",
        monkeypatch,
        extra_argv=("--bind", "0.0.0.0"),
    ) as (_, _, request, (_, _, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"])
        json_body = json.dumps({"repo": "acme/app", "goal": "Proxied Nori host"}).encode("utf-8")
        st_proxy, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json_body,
            headers={
                "Host": "arondir.nori.internal",
                "Origin": "https://arondir.nori.internal",
                "Content-Type": "application/json",
            },
        )
        assert st_proxy == 201

        st_cross, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json_body,
            headers={
                "Host": "arondir.nori.internal",
                "Origin": "https://evil.example",
                "Content-Type": "application/json",
            },
        )
        assert st_cross == 403


def test_dashboard_list_jobs_avoids_per_inbox_read_state_and_handles_bad_meta(tmp_path, monkeypatch):
    from arondir import dashboard_autoresearch
    from arondir.autoresearch_store import enqueue_job, read_meta, write_state

    with _start_dashboard_harness(tmp_path, monkeypatch) as (_, _, request, (_, state, meta, inbox)):
        _seed_meta(meta, allowed_repos=["acme/app"])

        # Seed 55 state snapshots so oldest 5 fall outside the top-50 list_states window.
        oldest_ids = []
        for idx in range(55):
            jid = f"{idx + 1:032x}"
            write_state(
                state,
                jid,
                {
                    "job_id": jid,
                    "repo": "acme/app",
                    "status": "completed",
                    "updated_at": f"2026-12-01T00:{idx // 60:02d}:{idx % 60:02d}+00:00",
                },
            )
            if idx < 3:
                oldest_ids.append(jid)

        # Create leftover inbox files matching older states plus one genuinely queued job.
        inbox.mkdir(parents=True, exist_ok=True)
        for jid in oldest_ids:
            (inbox / f"job-{jid}.json").write_text(
                json.dumps({"job_id": jid, "repo": "acme/app", "goal": "Old already materialized"}),
                encoding="utf-8",
            )
        queued = enqueue_job(inbox, {"repo": "acme/app", "goal": "Freshly queued"}, read_meta(meta))

        # Corrupt meta numeric fields with float/bool to verify _meta_public falls back safely.
        bad_meta = {
            "allowed_repos": ["acme/app"],
            "enabled": True,
            "default_max_iterations": 2.5,
            "max_iterations_limit": True,
            "default_max_minutes": 0,
            "max_minutes_limit": "bad",
        }
        (meta / "allowed-repos.json").write_text(json.dumps(bad_meta), encoding="utf-8")

        def forbid_read_state(*args, **kwargs):
            raise AssertionError("read_state must not be called per inbox item during _list_jobs")

        monkeypatch.setattr(dashboard_autoresearch, "read_state", forbid_read_state)
        st, _, _, body = request("GET", "/api/autoresearch/jobs")
        assert st == 200
        payload = json.loads(body.decode("utf-8"))
        returned_ids = [job["job_id"] for job in payload["jobs"]]
        assert queued["job_id"] in returned_ids
        for old_id in oldest_ids:
            assert old_id not in returned_ids
        assert payload["meta"]["default_max_iterations"] == 25
        assert payload["meta"]["max_iterations_limit"] == 100
        assert payload["meta"]["default_max_minutes"] == 60
        assert payload["meta"]["max_minutes_limit"] == 480

        # Strict submission against malformed meta returns 400 instead of truncating.
        st_post, _, _, _ = request(
            "POST",
            "/api/autoresearch/jobs",
            body=json.dumps({"repo": "acme/app", "goal": "Should fail strict meta"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert st_post == 400


def test_benchmark_setup_is_separate_on_legacy_dashboard_and_api(tmp_path, monkeypatch):
    from arondir.autoresearch_store import write_state

    with _start_dashboard_harness(tmp_path, monkeypatch) as (_, _, request, (_, state, meta, _)):
        _seed_meta(meta)
        jid = "c" * 32
        path = write_state(state, jid, {
            "repo": "acme/app", "status": "completed", "iterations_completed": 5,
            "kept_count": 2, "crashed_count": 3, "max_iterations": 10,
            "metric": {"name": "size", "unit": "kB", "baseline": 100, "best": 90, "delta_pct": -10},
            "experiments": [
                {"index": 1, "status": "crash", "metric": 0, "description": "Font download",
                 "diagnostic": "<script>unsafe</script> token=abc123"},
                {"index": 2, "status": "crash", "metric": 0, "description": "Bad manifest"},
                {"index": 3, "status": "keep", "metric": 100, "description": "Original code"},
                {"index": 4, "status": "keep", "metric": 90, "description": "Lazy import"},
                {"index": 5, "status": "crash", "metric": 0, "description": "Failed candidate"},
            ],
        })
        before = path.read_bytes()
        api = json.loads(request("GET", f"/api/autoresearch/jobs/{jid}")[3])
        assert api["setup_count"] == 2 and api["crashed_count"] == 1
        assert api["experiments"][0]["phase"] == "setup"
        assert api["experiments"][0]["metric"] is None
        assert api["experiments"][2]["phase"] == "baseline"
        listing = request("GET", "/autoresearch")[3].decode()
        assert "2 setup failures" in listing and "1 change kept" in listing
        page = request("GET", f"/autoresearch/{jid}")[3].decode()
        assert "Benchmark setup" in page and "Baseline" in page and "1 crashed" in page
        assert "Font download" in page and "Failed candidate" in page
        assert "token=[redacted]" in page and "<script>" not in page and "abc123" not in page
        assert page.count("<circle cx=") >= 2 and "(crash)" not in page and "min 0kB" not in page
        assert path.read_bytes() == before

        write_state(state, jid, {"status": "researching", "repo": "acme/app", "benchmark_reused": True,
                                "setup_count": 0, "experiments": []})
        assert "Reused measurement scripts" in request("GET", f"/autoresearch/{jid}")[3].decode()


def test_task_and_monitoring_histories_have_independent_limits_and_detail_links(tmp_path):
    import os

    def trace(n, command, *events):
        run_id = f"{n:032x}"
        path = tmp_path / f"run-{run_id}.jsonl"
        path.write_text("".join(json.dumps(dict(e, command=command)) + "\n" for e in events))
        os.utime(path, (n, n))
        return f"/runs/{run_id}"

    done = {"event": "run.finished", "success": True}
    tasks = [trace(n, "run", {"event": "job.finished", "repo": f"team/task-{n}"}, done)
             for n in range(1, 32)]
    checks = [trace(n, "monitor", {"event": "job.finished", "repo": f"team/check-{n}"}, done)
              for n in range(32, 70)]

    home = render(tmp_path, "/")
    monitoring = render(tmp_path, "/monitoring")
    assert re.findall('href="(/runs/[^"]+)"', home) == list(reversed(tasks[-30:]))
    assert re.findall('href="(/runs/[^"]+)"', monitoring) == list(reversed(checks[-30:]))
    for path, tab in [(tasks[-1], "/"), (checks[-1], "/monitoring")]:
        detail = render(tmp_path, path)
        assert 'href="/" class="active" aria-current="page">Tasks</a>' in detail
        assert f'class="ui-back" href="{tab}"' in detail


def test_monitoring_separates_scans_from_executed_jobs_even_in_logs_only_mode(tmp_path):
    from arondir.telemetry import Trace

    def run(command, event, **fields):
        trace = Trace(tmp_path, command)
        trace.emit(event, **fields)
        trace.emit("run.finished", success=True)
        return f"/runs/{trace.run_id}"

    checks = [
        run("run", "queue.idle"), run("run", "job.dispatched", job_run_id="a" * 32),
        run("reviews", "review_discovery_failed"), run("review-events", "run.started"),
        run("monitor", "job.finished", repo="acme/checks", pr="https://github.com/acme/checks/pull/42"),
    ]
    tasks = [
        run("reviews", "job.finished", repo="acme/reviews", stage="reviewed"),
        run("run", "job.started", work_type="pr_maintenance", repo="acme/fix"),
        run("autoresearch", "job.finished", repo="acme/research"),
    ]
    home = render(tmp_path / "logs", "/")
    monitoring = render(tmp_path / "logs", "/monitoring")
    assert all(path in home and path not in monitoring for path in tasks)
    assert all(path in monitoring and path not in home for path in checks)
    assert "acme/checks #42" in monitoring and "#https" not in monitoring
    assert 'action="/queue"' not in home + monitoring
    assert "queue.idle" not in monitoring and "job.dispatched" not in monitoring


def test_scan_cache_skips_unchanged_checks_but_reclassifies_new_work(tmp_path, monkeypatch):
    from arondir import dashboard_runs
    from arondir.telemetry import Trace

    scan = Trace(tmp_path, "reviews")
    scan.emit("run.started")
    index = dashboard_runs.RunIndex()
    logs = scan.path.parent
    reads = []
    read = dashboard_runs.recent_events

    def record(path):
        reads.append(path.name)
        return read(path)

    monkeypatch.setattr(dashboard_runs, "recent_events", record)
    for _ in range(2):
        assert scan.run_id not in render(logs, "/", run_index=index)
    assert reads == [scan.path.name]
    scan.emit("job.started", work_type="pr_review", repo="acme/service")
    assert scan.run_id in render(logs, "/", run_index=index)
    assert scan.run_id not in render(logs, "/monitoring", run_index=index)
    scan.path.unlink()
    scan.path.symlink_to(tmp_path / "outside")
    (tmp_path / "outside").write_text('{"event":"job.finished","repo":"private/file"}\n')
    assert "private/file" not in render(logs, "/", run_index=index)
    assert render(logs, f"/runs/{scan.run_id}") is None


def test_overview_shows_only_the_latest_failed_check_of_each_kind(tmp_path):
    import os

    from arondir.dashboard_runs import RunIndex

    index = RunIndex()

    def finish(n, command, success):
        path = tmp_path / f"run-{n:032x}.jsonl"
        path.write_text(json.dumps(dict(command=command, event="run.finished", success=success)) + "\n")
        os.utime(path, (n, n))

    finish(1, "monitor", False)
    finish(2, "monitor", False)
    finish(3, "reviews", True)
    render(tmp_path, "/monitoring", run_index=index)
    page = render(tmp_path, "/", run_index=index)
    assert 'href="/monitoring?view=attention"' in page and "PR monitor failed" in page
    assert 'href="/runs/' not in page
    finish(4, "monitor", True)
    assert "PR monitor failed" not in render(tmp_path, "/", run_index=index)
    assert render(tmp_path, "/monitoring", run_index=index).count('href="/runs/') == 4


def test_monitoring_alert_uses_the_check_history_window_independently_of_task_volume(tmp_path):
    import os

    from arondir.dashboard_runs import HISTORY_SIZE, RunIndex
    from arondir.telemetry import timestamp

    index = RunIndex()

    def write(n, command, event="run.finished", **fields):
        path = tmp_path / f"run-{n:032x}.jsonl"
        path.write_text(json.dumps(dict(command=command, event=event, **fields)) + "\n")
        os.utime(path, (n, n))

    write(1, "monitor", success=False)
    for n in range(2, HISTORY_SIZE + 3):
        write(n, "run", success=True)
    for _ in range(2):
        home = render(tmp_path, "/", run_index=index)
        assert "PR monitor failed" in home
        assert home.count('href="/runs/') == HISTORY_SIZE
        checks = render(tmp_path, "/monitoring", run_index=index, query={"view": "attention"})
        assert f'href="/runs/{1:032x}"' in checks

    # Incomplete scans take up history rows too. Never advertise an unreachable failure.
    for n in range(100, 100 + HISTORY_SIZE - 1):
        write(n, "reviews", "run.started")
    write(200, "reviews", "run.started", time=timestamp())
    assert "PR monitor failed" in render(tmp_path, "/", run_index=index)
    write(200, "reviews", "run.started")
    assert "PR monitor failed" not in render(tmp_path, "/", run_index=index)
    assert f'href="/runs/{1:032x}"' not in render(tmp_path, "/monitoring", run_index=index)


def test_long_assignment_keeps_its_type_when_the_start_event_leaves_the_log_tail(tmp_path):
    from types import SimpleNamespace

    from arondir.cli import process_job
    from arondir.telemetry import Alerts, Trace

    trace = Trace(tmp_path, "run")
    job = SimpleNamespace(key="job-1", meta={"work_type": "pr_maintenance", "target_repo": "team/app"})

    def work(_job):
        for _ in range(130):
            trace.emit("github.request")

    assert process_job(job, work, trace, Alerts(tmp_path, {}, trace))
    trace.emit("run.finished", success=True)
    home = render(tmp_path / "logs", "/")
    assert "team/app" in home and "PR maintenance" in home


def test_executed_review_stays_in_tasks_after_its_job_events_leave_the_log_tail(tmp_path):
    from arondir.telemetry import Trace

    for command in ("reviews", "review-events"):
        trace = Trace(tmp_path, command)
        trace.emit("run.started")
        trace.emit("job.started", work_type="pr_review")
        trace.emit("job.finished")
        for i in range(130):
            trace.emit("github.request", number=i)
        trace.emit("run.finished", success=True)
        logs = trace.path.parent
        assert trace.run_id in render(logs, "/")
        assert trace.run_id not in render(logs, "/monitoring")
        assert 'class="ui-back" href="/"' in render(logs, f"/runs/{trace.run_id}")


def test_empty_and_incomplete_traces_are_visible_on_cached_and_initial_loads(tmp_path):
    from arondir.dashboard_runs import RunIndex

    index = RunIndex()
    paths = []
    for n, content in enumerate(("", '{"event":', "malformed\n")):
        (tmp_path / f"run-{n:032x}.jsonl").write_text(content)
        paths.append(f"/runs/{n:032x}")
    for _ in range(2):
        page = render(tmp_path, "/", query={"view": "attention"}, run_index=index)
        assert all(f'href="{path}"' in page for path in paths)
        assert page.count(">Incomplete</span>") == len(paths)


def test_resumed_task_uses_latest_attempt_and_keeps_old_log_addressable(tmp_path):
    import os

    for n, job in [(1, "job-first"), (2, "job-first"), (3, "job-other")]:
        path = tmp_path / f"run-{n:032x}.jsonl"
        path.write_text(json.dumps(dict(command="run", event="run.finished", repo="acme/app",
                                        job_id=job, success=n != 1)) + "\n")
        os.utime(path, (n, n))
    page = render(tmp_path, "/")
    assert re.findall('href="(/runs/[^"]+)"', page) == [f"/runs/{n:032x}" for n in (3, 2)]
    assert "Attention" in render(tmp_path, f"/runs/{1:032x}")


def test_browser_task_controls_keep_their_state_and_focus_during_refresh(tmp_path):
    from arondir.dashboard import overview
    from arondir.dashboard_runs import RunIndex

    choice = ui.TaskChoice("Implementation", "terminal", "Change a repository", "/tasks/new/implementation")

    def body(view):
        return overview(tmp_path, "/", RunIndex(), {"view": view},
                        navigation=ui.TaskNavigation(pending=1, choices=[choice]))[1]

    result = _exercise_refresh(tmp_path, body(""), [body("running"), body("running")], """
        const filter = find(".run-filters");
        const summary = filter.querySelector("summary");
        summary.click();
        await click("#filter-running");
        const focus = document.activeElement === summary;
        const picker = find("#task-picker");
        find("button[popovertarget]").click();
        await click(".run-refresh a");
        const open = picker.matches(":popover-open");
        picker.querySelector("button").click();
        return [filter.open, focus, find("#filter-running").ariaCurrent, open, picker.matches(":popover-open")];
    """)
    assert result == [False, True, "true", True, False]


def test_browser_overview_refresh_keeps_cancel_on_the_same_task_after_reorder(tmp_path):
    from arondir.dashboard import overview
    from arondir.dashboard_runs import RunIndex
    from arondir.inbox import InboxClient, InboxWorker
    from arondir.job_queue import QueueOrder

    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    worker.write_capabilities({"allowed_repos": ["acme/app"], "mcp": {"enabled": True}}, ["implementation"])
    inbox = InboxClient(worker.inbox_dir, worker.public_state_dir, worker.logs_dir)
    for name in ("first", "second"):
        worker.write_job_projection(dict(job_id=f"job-{name}", title=name, target_repo="acme/app", status="queued",
                                         stage="queued", job_type="implementation"))

    def body(token):
        return overview(worker.logs_dir, "/", RunIndex(), {}, inbox=inbox, token=token)[1]

    initial = body("original")
    QueueOrder().save(worker.inbox_dir, ["mcp:job-second", "mcp:job-first"])
    result = _exercise_refresh(tmp_path, initial, [body("fresh")], """
        const cancel = find("#waiting details");
        cancel.querySelector("summary").click();
        await click(".run-refresh a");
        const form = cancel.closest("form");
        return [find("#waiting .queue-row").dataset.key, cancel.isConnected && cancel.open,
                form.elements.ref.value, form.elements._csrf.value];
    """)
    assert result == ["mcp:job-second", True, "mcp:job-first", "fresh"]


def test_browser_config_poll_preserves_edits_updates_status_and_respects_folded_toggle(tmp_path):
    from arondir.dashboard_config import _render

    info_pending = dict(config_repo="acme/conf", config_branch="main", config_path="config.toml",
                        github=True, pending=True, initial=False, saved=True, active="old", digest="new")
    info_active = dict(info_pending, pending=False, active="new", digest="new")
    draft = {"revision": "a" * 64, "text": "version = 1"}
    git_latest = {"revision": "b" * 64, "text": "version = 2"}
    t1 = dict(id=1, message="Earlier Q", error=None, result=dict(reply="Earlier A", text=""))
    t2_wait = dict(id=2, message="Live Q", error=None, result=None)
    t2_done = dict(id=2, message="Live Q", error=None, result=dict(reply="Live A", text=""))
    initial = _render(
        "csrf", draft, info_pending, dict(latest=2, folded_through=1, turns=[t1, t2_wait], has_earlier=False),
        notice="Configuration saved to Git. Applying to the worker after its current pass.",
    )
    polled = _render(
        "csrf", git_latest, info_active, dict(latest=2, folded_through=1, turns=[t1, t2_done], has_earlier=False),
        notice="Configuration saved and active.",
    )
    reloaded = _render(
        "csrf", git_latest, info_active, dict(latest=2, folded_through=1, turns=[t1, t2_done], has_earlier=False),
    )
    result = _exercise_refresh(tmp_path, initial, [polled, reloaded], """
        const editor = find("#config-text");
        const msg = find("#config-message");
        editor.value = "version = 99";
        msg.value = "Follow-up";
        const folded = find("#config-folded-1");
        const foldedBefore = folded.open;
        while (find("main").hasAttribute("data-refresh-seconds")) {
          await new Promise(resolve => setTimeout(resolve, 10));
        }
        const afterPoll = [
          find(".banner.token").textContent,
          find("#config-messages > article:last-of-type .markdown p:last-child").textContent,
          find("#config-save").disabled,
          find("#config-send").disabled,
          editor.value,
          find('[name="revision"]').value,
          msg.value,
          find("#config-folded-1").open,
        ];
        find("#config-folded-1 summary").click();
        const toggledOpen = find("#config-folded-1").open;
        await click("#config-editor a[data-reload-draft]");
        return [foldedBefore, afterPoll, toggledOpen, editor.value, find('[name="revision"]').value,
                find("#config-folded-1").open];
    """, seconds=1)
    assert result == [
        False,
        ["Configuration saved and active.", "Live A", False, False, "version = 99", "a" * 64, "Follow-up", False],
        True,
        "version = 2",
        "b" * 64,
        True,
    ]


def test_browser_single_task_chat_transitions_from_waiting_to_editable_draft(tmp_path):
    from arondir.dashboard_chat import _editor

    caps = {"autoresearch": {}}
    waiting = dict(
        conversation_id="c" * 32, job_type="implementation", target_repo="acme/app", pr_url=None,
        revision=2, status="waiting", draft="Original draft", options={},
        messages=[{"role": "user", "content": "Refine this"}],
    )
    ready = dict(
        waiting, revision=3, status="draft", draft="Updated draft",
        messages=[*waiting["messages"], {"role": "assistant", "content": "Updated it."}],
    )
    result = _exercise_refresh(tmp_path, _editor(waiting, caps, "csrf"), [_editor(ready, caps, "csrf")], """
        const draftBox = find("#draft");
        const initialReadonly = draftBox.readOnly;
        draftBox.focus();
        draftBox.select();
        while (find("main").hasAttribute("data-refresh-seconds")) {
          await new Promise(resolve => setTimeout(resolve, 10));
        }
        return [
          initialReadonly,
          find("#draft").readOnly,
          find("#draft").getAttribute("name"),
          find("#draft").value,
          find('button[value="save"]').disabled,
          find('button[value="submit"]').disabled,
          !!find("#message"),
        ];
    """, seconds=1)
    assert result == [True, False, "draft", "Updated draft", False, False, True]


def test_browser_scoped_check_keeps_url_and_non_reload_check_preserves_draft(tmp_path):
    from arondir.dashboard_config import _render

    info_pending = dict(config_repo="acme/conf", config_branch="main", config_path="config.toml",
                        github=True, pending=True, initial=False, saved=True, active="old", digest="new")
    draft = {"revision": "a" * 64, "text": "version = 1"}
    turn_wait = dict(id=2, message="Live Q", error=None, result=None)
    turn_done = dict(id=2, message="Live Q", error=None, result=dict(reply="Done", text=""))
    initial = _render(
        "csrf", draft, info_pending, dict(latest=2, folded_through=0, turns=[turn_wait], has_earlier=False),
        notice="Configuration saved to Git. Applying to the worker after its current pass.",
        notice_action=ui.refresh_link("/config?saved=1", "Check status"),
    )
    scoped_reply = _render(
        "csrf", draft, info_pending, dict(latest=2, folded_through=0, turns=[turn_done], has_earlier=False),
        notice="Configuration saved to Git. Applying to the worker after its current pass.",
        notice_action=ui.refresh_link("/config?saved=1", "Check status"),
    )
    status_checked = _render(
        "csrf", {"revision": "b" * 64, "text": "version = 2"}, info_pending,
        dict(latest=2, folded_through=0, turns=[turn_done], has_earlier=False),
        notice="Configuration saved to Git. Applying to the worker after its current pass.",
        notice_action=ui.refresh_link("/config?saved=1", "Check status"),
    )
    result = _exercise_refresh(tmp_path, initial, [scoped_reply, status_checked], """
        history.replaceState(null, "", location.pathname + "?turn=2&until=9999999999");
        const beforeSearch = location.search;
        const editor = find("#config-text");
        editor.value = "version = 42";
        await click('#config-messages button[value="latest"]');
        const afterScopedSearch = location.search;
        const scopedAnswer = find("#config-messages > article:last-of-type .markdown p:last-child").textContent;
        await click('.config-banner a[data-refresh]');
        const warningBanner = document.querySelector(".banner.notice");
        return [
          afterScopedSearch === beforeSearch,
          scopedAnswer,
          editor.value,
          find('[name="revision"]').value,
          !!warningBanner && warningBanner.textContent.includes("cancelled"),
        ];
    """)
    assert result == [True, "Done", "version = 42", "a" * 64, False]


def test_browser_config_messages_scroll_to_latest_on_load_and_update(tmp_path):
    from arondir.dashboard_config import _render

    info = dict(config_repo="acme/conf", config_branch="main", config_path="config.toml",
                github=True, pending=False, initial=False, saved=True, active="x", digest="x")
    draft = {"revision": "a" * 64, "text": "version = 1"}
    turns = [
        dict(id=i, message=f"Question {i}", draft="version = 1", revision="a" * 64, error=None,
             result=dict(reply=f"Reply {i}\n\n" + ("Line\n" * 6), text=""))
        for i in range(1, 7)
    ]
    initial = _render(
        "csrf", draft, info,
        dict(latest=7, folded_through=0, has_earlier=False,
             turns=[*turns, dict(id=7, message="Latest Q", draft="version = 1", revision="a" * 64, error=None, result=None)]),
    )
    replied = _render(
        "csrf", draft, info,
        dict(latest=7, folded_through=0, has_earlier=False,
             turns=[*turns, dict(id=7, message="Latest Q", draft="version = 1", revision="a" * 64, error=None,
                                 result=dict(reply="Final reply\n\n" + ("More\n" * 8), text=""))]),
    )
    result = _exercise_refresh(tmp_path, initial, [replied], """
        const box = find(".config-messages-scroll");
        const initialAtBottom = box.scrollHeight > box.clientHeight &&
          Math.abs(box.scrollHeight - box.clientHeight - box.scrollTop) <= 2;
        box.scrollTop = 0;
        await click('#config-messages button[value="latest"]');
        const afterAtBottom = box.scrollHeight > box.clientHeight &&
          Math.abs(box.scrollHeight - box.clientHeight - box.scrollTop) <= 2;
        return [initialAtBottom, afterAtBottom];
    """)
    assert result == [True, True]


def test_browser_config_editor_updates_toml_highlight_overlay_on_input_scroll_and_reload(tmp_path):
    from arondir.dashboard_config import _render

    info = dict(config_repo="acme/conf", config_branch="main", config_path="config.toml",
                github=True, pending=False, initial=False, saved=True, active="x", digest="x")
    initial_text = "\n".join([f'key_{i} = "val_{i}"' for i in range(40)])
    reloaded_text = '[reviews]\nenabled = true\n# reloaded\n'
    initial = _render("csrf", {"revision": "a" * 64, "text": initial_text}, info, dict(latest=0, turns=[], has_earlier=False))
    reloaded = _render("csrf", {"revision": "b" * 64, "text": reloaded_text}, info, dict(latest=0, turns=[], has_earlier=False))
    result = _exercise_refresh(tmp_path, initial, [reloaded], """
        const wrap = find(".config-editor-wrap");
        const editor = find("#config-text");
        const code = find("#config-highlight-code");
        const initialHighlighted = wrap.classList.contains("is-highlighted");
        editor.value = '[reviews]\\nenabled = false # changed\\n';
        editor.dispatchEvent(new Event("input", {bubbles: true}));
        await new Promise(resolve => setTimeout(resolve, 20));
        const typedHtml = code.innerHTML;
        editor.value = Array.from({length: 50}, (_, i) => `item_${i} = ${i}`).join("\\n");
        editor.dispatchEvent(new Event("input", {bubbles: true}));
        await new Promise(resolve => setTimeout(resolve, 20));
        editor.scrollTop = 120;
        editor.dispatchEvent(new Event("scroll"));
        const scrolledTransform = code.style.transform;
        await click("#config-editor a[data-reload-draft]");
        return [
          initialHighlighted,
          typedHtml.includes('class="toml-section"') && typedHtml.includes('class="toml-atom"') && typedHtml.includes('class="toml-comment"'),
          scrolledTransform.includes("-120px"),
          code.innerHTML.includes('class="toml-section"') && code.textContent.includes("# reloaded"),
        ];
    """)
    assert result == [True, True, True, True]


def test_overview_renders_direct_pr_links_and_rejects_untrusted_urls(tmp_path):
    from arondir.telemetry import Trace, timestamp

    active = Trace(tmp_path, "reviews")
    active.emit(
        "job.started",
        work_type="pr_review",
        repo="tomusdrw/arondir",
        pr="https://github.com/tomusdrw/arondir/pull/51",
        time=timestamp(),
    )
    failed = Trace(tmp_path, "reviews")
    failed.emit(
        "job.failed",
        work_type="pr_review",
        repo="tomusdrw/arondir",
        pr="https://github.com/tomusdrw/arondir/pull/50",
        stage="reviewing",
    )
    failed.emit("run.finished", success=False)
    cross_repo = Trace(tmp_path, "reviews")
    cross_repo.emit(
        "job.finished",
        work_type="pr_review",
        repo="tomusdrw/arondir",
        pr="https://github.com/other/repo/pull/99",
    )
    cross_repo.emit("run.finished", success=True)

    home = render(tmp_path / "logs", "/")
    assert "tomusdrw/arondir #51" in home
    assert (
        '<a class="ui-row-action ui-source-link" href="https://github.com/tomusdrw/arondir/pull/51" '
        'rel="noopener noreferrer">PR #51 '
    ) in home
    assert "tomusdrw/arondir #50" in home
    assert (
        '<a class="ui-row-action ui-source-link" href="https://github.com/tomusdrw/arondir/pull/50" '
        'rel="noopener noreferrer">PR #50 '
    ) in home
    assert "other/repo/pull/99" not in home


def test_autoresearch_summary_links_repository_and_full_head_sha(tmp_path):
    from arondir.autoresearch_store import write_state
    from arondir.dashboard import DashboardApp

    jid = "a" * 32
    head_sha = "0123456789abcdef0123456789abcdef01234567"
    write_state(tmp_path / "state", jid, {
        "job_id": jid, "repo": "acme/app", "goal_summary": "Speed up",
        "status": "completed", "head": head_sha, "experiments": [],
    })
    app = DashboardApp(tmp_path / "logs", state=tmp_path / "state")
    page = app._render_autoresearch_detail(app._load_job(jid), "tok")
    assert 'href="https://github.com/acme/app"' in page
    assert f'href="https://github.com/acme/app/commit/{head_sha}"' in page
    assert f'title="{head_sha}"' in page and head_sha[:12] in page


def test_repeated_failures_collapse_per_task_count_streak_and_reuse_cache(tmp_path, monkeypatch):
    import os

    from arondir import dashboard_runs

    index = dashboard_runs.RunIndex()

    def write(n, events):
        path = tmp_path / f"run-{n:032x}.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        os.utime(path, (n, n))
        return f"{n:032x}"

    def fail_events(job_key, reason, *, work_type="pr_review", repo="acme/app"):
        return [
            {"event": "run.started", "command": "reviews", "job": job_key, "repo": repo, "work_type": work_type},
            {"event": "github", "command": "reviews", "job": job_key, "operation": "GET", "endpoint": "pull",
             "exit_status": 1, "http_status": 502, "reason": reason},
            {"event": "run.failed", "command": "reviews", "job": job_key, "error_type": "GitHubError"},
            {"event": "run.finished", "command": "reviews", "job": job_key, "success": False},
        ]

    # Review job: older failure, then success (breaks streak), then 3 consecutive failures.
    review_key = "a" * 64
    write(1, fail_events(review_key, "HTTP 500"))
    write(2, [
        {"event": "job.started", "command": "reviews", "job": review_key, "repo": "acme/app", "work_type": "pr_review"},
        {"event": "run.finished", "command": "reviews", "job": review_key, "success": True},
    ])
    old_fail = write(3, fail_events(review_key, "HTTP 502"))
    write(4, fail_events(review_key, "HTTP 502"))
    latest_review = write(5, fail_events(review_key, "HTTP 502, bad gateway"))

    # Git-backed spec job: 2 consecutive failures collapse into 1 entry.
    spec_key = "b" * 64
    write(6, fail_events(spec_key, "HTTP 403, access denied", work_type="implementation", repo="acme/spec"))
    latest_spec = write(7, fail_events(spec_key, "HTTP 403, access denied", work_type="implementation", repo="acme/spec"))

    page = render(tmp_path, "/", run_index=index)
    assert re.findall('href="(/runs/[^"]+)"', page) == [f"/runs/{latest_spec}", f"/runs/{latest_review}"]
    assert "Failed 3 times" in page
    assert "Failed 2 times" in page
    assert "Failed 4 times" not in page
    assert "GitHub GET pull failed (HTTP 502, bad gateway)." in page
    assert "GitHub GET pull failed (HTTP 403, access denied)." in page

    attention = render(tmp_path, "/", query={"view": "attention"}, run_index=index)
    assert 'id="filter-attention" href="/?view=attention" aria-current="true" class="has-alerts">Attention<span class="ui-count">2</span>' in attention

    latest_detail = render(tmp_path, f"/runs/{latest_review}", run_index=index)
    assert "Failed 3 times" in latest_detail
    assert "Previous attempts" in latest_detail
    assert f'href="/runs/{old_fail}"' in latest_detail and f'href="/runs/{4:032x}"' in latest_detail

    older_detail = render(tmp_path, f"/runs/{old_fail}", run_index=index)
    assert "Attention" in older_detail
    assert "Other attempts" in older_detail
    assert f'href="/runs/{latest_review}"' in older_detail and "Latest" in older_detail

    # Cached refresh must not re-read duplicate collapsed task traces.
    reads = []
    orig_read = dashboard_runs.recent_events

    def track(path):
        reads.append(path.name)
        return orig_read(path)

    monkeypatch.setattr(dashboard_runs, "recent_events", track)
    cached_page = render(tmp_path, "/", run_index=index)
    assert "Failed 3 times" in cached_page and "Failed 2 times" in cached_page
    assert sorted(reads) == [f"run-{latest_review}.jsonl", f"run-{latest_spec}.jsonl"]

    # A later successful retry clears the failure count for that task.
    write(8, [
        {"event": "job.started", "command": "reviews", "job": review_key, "repo": "acme/app", "work_type": "pr_review"},
        {"event": "run.finished", "command": "reviews", "job": review_key, "success": True},
    ])
    recovered = render(tmp_path, "/", run_index=index)
    assert f"/runs/{8:032x}" in recovered and f"/runs/{latest_review}" not in recovered
    assert "Failed 3 times" not in recovered and "Failed 2 times" in recovered
    recovered_detail = render(tmp_path, f"/runs/{8:032x}", run_index=index)
    assert "Previous attempts" in recovered_detail and f'href="/runs/{latest_review}"' in recovered_detail
    assert "Failed 3 times" not in recovered_detail


def test_repeated_failed_queue_scans_move_to_monitoring_and_clear_on_recovery(tmp_path):
    import os

    from arondir import dashboard_runs

    index = dashboard_runs.RunIndex()

    def write(n, events):
        path = tmp_path / f"run-{n:032x}.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        os.utime(path, (n, n))
        return f"{n:032x}"

    ids = [
        write(n, [
            {"event": "run.started", "command": "run"},
            {"event": "github", "command": "run", "operation": "assigned issues", "exit_status": 1,
             "http_status": 403, "reason": "HTTP 403, access denied"},
            {"event": "run.failed", "command": "run", "error_type": "GitHubError"},
            {"event": "run.finished", "command": "run", "success": False},
        ])
        for n in (1, 2, 3)
    ]

    home = render(tmp_path, "/", run_index=index)
    assert "Queue scan failed" in home
    assert 'href="/monitoring?view=attention"' in home
    assert not any(f"/runs/{rid}" in home for rid in ids)

    monitoring = render(tmp_path, "/monitoring", query={"view": "attention"}, run_index=index)
    assert re.findall('href="(/runs/[^"]+)"', monitoring) == [f"/runs/{ids[-1]}"]
    assert "Failed 3 times" in monitoring
    assert "GitHub assigned issues failed (HTTP 403, access denied)." in monitoring

    latest_scan = render(tmp_path, f"/runs/{ids[-1]}", run_index=index)
    assert "Failed 3 times" in latest_scan
    assert "Previous attempts" in latest_scan and '<span class="ui-count">2</span>' in latest_scan
    assert f'href="/runs/{ids[1]}"' in latest_scan and f'href="/runs/{ids[0]}"' in latest_scan

    first_scan = render(tmp_path, f"/runs/{ids[0]}", run_index=index)
    assert "Other attempts" in first_scan and "Latest" in first_scan
    assert f'href="/runs/{ids[-1]}"' in first_scan

    # A different error creates a separate row instead of collapsing into the 403 streak.
    other_err = write(4, [
        {"event": "run.started", "command": "run"},
        {"event": "github", "command": "run", "operation": "assigned issues", "exit_status": 1,
         "http_status": 502, "reason": "HTTP 502, bad gateway"},
        {"event": "run.failed", "command": "run", "error_type": "GitHubError"},
        {"event": "run.finished", "command": "run", "success": False},
    ])
    mixed = render(tmp_path, "/monitoring", query={"view": "attention"}, run_index=index)
    assert re.findall('href="(/runs/[^"]+)"', mixed) == [f"/runs/{other_err}", f"/runs/{ids[-1]}"]

    # A healthy queue.idle scan clears the overview banner and breaks the streak.
    write(5, [
        {"event": "run.started", "command": "run"},
        {"event": "queue.idle", "command": "run"},
        {"event": "run.finished", "command": "run", "success": True},
    ])
    assert "Queue scan failed" not in render(tmp_path, "/", run_index=index)

    after_recovery = write(6, [
        {"event": "run.started", "command": "run"},
        {"event": "github", "command": "run", "operation": "assigned issues", "exit_status": 1,
         "http_status": 403, "reason": "HTTP 403, access denied"},
        {"event": "run.failed", "command": "run", "error_type": "GitHubError"},
        {"event": "run.finished", "command": "run", "success": False},
    ])
    broken = render(tmp_path, "/monitoring", query={"view": "attention"}, run_index=index)
    assert re.findall('href="(/runs/[^"]+)"', broken) == [
        f"/runs/{after_recovery}", f"/runs/{other_err}", f"/runs/{ids[-1]}",
    ]
    assert "Previous attempts" not in render(tmp_path, f"/runs/{after_recovery}", run_index=index)


def test_failure_streak_counts_beyond_the_history_window(tmp_path):
    import os

    from arondir import dashboard_runs

    index = dashboard_runs.RunIndex()

    def write(n, events):
        path = tmp_path / f"run-{n:032x}.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        os.utime(path, (n, n))
        return f"{n:032x}"

    def fail_events(job_key):
        return [
            {"event": "run.started", "command": "reviews", "job": job_key, "repo": "acme/app", "work_type": "pr_review"},
            {"event": "github", "command": "reviews", "job": job_key, "operation": "GET", "endpoint": "pull",
             "exit_status": 1, "http_status": 502, "reason": "HTTP 502, bad gateway"},
            {"event": "run.failed", "command": "reviews", "job": job_key, "error_type": "GitHubError"},
            {"event": "run.finished", "command": "reviews", "job": job_key, "success": False},
        ]

    key = "c" * 64
    write(1, fail_events(key))
    for n in range(2, dashboard_runs.HISTORY_SIZE + 1):
        write(n, [
            {"event": "job.started", "command": "reviews", "job": f"{n:064x}", "repo": "acme/app", "work_type": "pr_review"},
            {"event": "run.finished", "command": "reviews", "job": f"{n:064x}", "success": True},
        ])
    latest = write(dashboard_runs.HISTORY_SIZE + 1, fail_events(key))

    page = render(tmp_path, "/", run_index=index)
    assert page.count('href="/runs/') == dashboard_runs.HISTORY_SIZE
    assert "Failed 2 times" in page
    assert f"/runs/{latest}" in page


def test_related_attempts_reuses_cached_attempt_metadata(tmp_path, monkeypatch):
    import os

    from arondir import dashboard_runs

    index = dashboard_runs.RunIndex()

    def write(n, events):
        path = tmp_path / f"run-{n:032x}.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        os.utime(path, (n, n))
        return f"{n:032x}"

    key = "d" * 64
    for n in (1, 2, 3):
        write(n, [
            {"event": "run.started", "command": "reviews", "job": key, "repo": "acme/app", "work_type": "pr_review"},
            {"event": "run.failed", "command": "reviews", "job": key, "error_type": "GitHubError",
             "error": "GitHub GET pull failed (HTTP 502, bad gateway)."},
            {"event": "run.finished", "command": "reviews", "job": key, "success": False},
        ])
    latest = f"{3:032x}"
    run = dashboard_runs.Run(tmp_path, latest, dashboard_runs.read_run(tmp_path, latest))

    reads = []
    orig_read = dashboard_runs.read_run

    def track(logs, run_id):
        reads.append(run_id)
        return orig_read(logs, run_id)

    monkeypatch.setattr(dashboard_runs, "read_run", track)
    first, streak = index.related_attempts(tmp_path, run)
    assert streak == 3 and len(first) == 2 and index._attempts
    assert reads  # first render reads the matched attempts
    reads.clear()
    second, streak2 = index.related_attempts(tmp_path, run)
    assert (second, streak2) == (first, streak)
    assert reads == []


def test_supervisor_dispatch_with_mcp_submission_stays_in_monitoring(tmp_path):
    from arondir import dashboard_runs, run_diagnostics

    run_id = "a" * 32
    events = [
        {"event": "run.started", "command": "run"},
        {"event": "mcp_job_submitted", "assignment": "mcp-1",
         "job_id": "mcp-111122223333444455556666", "work_type": "implementation"},
        {"event": "job.dispatched", "assignment": "mcp-1", "job_run_id": "b" * 32},
        {"event": "run.finished", "success": False},
    ]
    (tmp_path / f"run-{run_id}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    run = dashboard_runs.Run(tmp_path, run_id, events)
    assert run.check == "Task dispatch"
    assert run.job_id == ""
    assert run.kind == ""
    assert run_diagnostics.failure_for(tmp_path, None, run, automatic=True) is None

    assert f"/runs/{run_id}" in render(tmp_path, "/monitoring")
    assert f"/runs/{run_id}" not in render(tmp_path, "/")


def test_browser_copy_steps_restores_label_and_error_trace_stays_open_across_refresh(tmp_path):
    fragment = (
        '<details class="error-trace" id="error-trace"><summary>Traceback (2 frames)</summary>'
        '<pre class="diag">cli.py:1 a\ngithub.py:2 b</pre></details>'
        '<details class="diag-box run-attempts" id="run-attempts"><summary>Previous attempts</summary>'
        '<div class="run-attempts-list"><a class="run-attempt-row" href="/runs/0001">0001</a></div></details>'
        '<div id="diagnosis"><button data-copy-prompt><span>Copy steps</span></button>'
        '<p id="fix-prompt">Check GitHub App permissions.</p></div>'
        '<a data-refresh href="?r=1">Refresh</a>'
    )
    result = _exercise_refresh(tmp_path, fragment, [fragment], """
        const copied = [];
        const resetTimers = new Map();
        let nextTimerId = 0;
        const origTimeout = window.setTimeout;
        const origClearTimeout = window.clearTimeout;
        window.setTimeout = (fn, ms, ...args) => {
          if (ms === 2500) {
            const id = ++nextTimerId;
            resetTimers.set(id, fn);
            return id;
          }
          return origTimeout.call(window, fn, ms, ...args);
        };
        window.clearTimeout = id => resetTimers.delete(id);
        Object.defineProperty(navigator, "clipboard", {configurable: true,
          value: {writeText: async text => copied.push(text)}});
        find("details#error-trace summary").click();
        find("details#run-attempts summary").click();
        await click("a[data-refresh]");
        await click("button[data-copy-prompt]");
        await click("button[data-copy-prompt]");
        const whileCopied = find("button[data-copy-prompt]").textContent;
        const pendingTimers = resetTimers.size;
        for (const fn of [...resetTimers.values()]) fn();
        return [
          whileCopied,
          pendingTimers,
          find("button[data-copy-prompt]").textContent,
          find("#error-trace").open,
          find("#run-attempts").open,
          copied,
        ];
    """)
    assert result == [
        "Copied",
        1,
        "Copy steps",
        True,
        True,
        ["Check GitHub App permissions.", "Check GitHub App permissions."],
    ]
