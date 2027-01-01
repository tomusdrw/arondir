"""Regression tests for the unified Arondir UI system, tokens, routes, and alert emails."""

import base64
import hashlib
import json
import re
from pathlib import Path

from starlette.testclient import TestClient

from arondir import ui
from arondir.autoresearch_store import write_state
from arondir.email_template import AlertLinks, render_alert
from arondir.telemetry import Trace
from arondir.web import create_app

_LEGACY_PARCHMENT_HEX = ("#f4f4ed", "#fffefa", "#e9e2d2", "#faf5e8", "#d8c9a6", "#ccd4c9")


def test_palette_matches_ui_css_tokens():
    assert ui.PALETTE
    for key, value in ui.PALETTE.items():
        css_var = f"--{key.replace('_', '-')}"
        match = re.search(rf"{re.escape(css_var)}\s*:\s*([^;]+);", ui.STYLE)
        assert match is not None, f"Missing CSS variable {css_var} in arondir/ui.css"
        assert match.group(1).strip().lower() == value.lower(), (
            f"CSS variable {css_var}={match.group(1).strip()!r} != PALETTE[{key!r}]={value!r}"
        )


def test_landscapes_share_canvas_fade_and_unique_ids():
    expected = {"activity", "queue", "chat", "reviews", "autoresearch", "mcp", "config"}
    assert set(ui.LANDSCAPES) == expected

    seen_ids: dict[str, str] = {}
    for name, svg in ui.LANDSCAPES.items():
        assert 'viewBox="0 0 420 133"' in svg, f"{name} landscape must use 420x133 viewBox"
        assert 'class="ui-landscape"' in svg, f"{name} landscape must use .ui-landscape class"
        assert 'aria-hidden="true"' in svg, f"{name} landscape must be decorative (aria-hidden)"
        assert ui.PALETTE["bg"] in svg.lower(), f"{name} landscape must fade into --bg ({ui.PALETTE['bg']})"
        ids = re.findall(r'\bid="([^"]+)"', svg)
        assert ids, f"{name} landscape should define reusable SVG defs"
        for svg_id in ids:
            assert svg_id not in seen_ids, f"Duplicate SVG id {svg_id!r} in {name} and {seen_ids[svg_id]}"
            seen_ids[svg_id] = name


def test_render_page_shell_nav_active_logout_and_escaping():
    nav = ui.primary_links(chat=True, config=True, mcp=True)
    page = ui.render_page(
        "Reviews <script>",
        ui.page_heading("Reviews <script>", landscape="reviews", back=("/", "All <runs>"))
        + ui.section_heading("Queue <tag>", count=3)
        + ui.status_pill("Attention <x>", "attention"),
        nav_links=nav,
        active_href="/",
        refresh_seconds=15,
        show_logout=True,
    )
    assert f"<style>{ui.STYLE}</style>" in page
    assert "<script>" not in page
    assert "Reviews &lt;script&gt;" in page
    assert "All &lt;runs&gt;" in page
    assert "Queue &lt;tag&gt;" in page
    assert "Attention &lt;x&gt;" in page
    assert '<a href="/" class="active" aria-current="page">Tasks</a>' in page
    assert page.count('aria-current="page"') == 1
    assert 'action="/logout"' in page
    assert 'data-refresh-seconds="15"' in page
    assert 'http-equiv="refresh"' not in page

    login_page = ui.render_page(
        "Sign in",
        ui.page_heading("Sign in"),
        nav_links=None,
        show_logout=False,
        main_class="ui-main-narrow",
    )
    assert 'action="/logout"' not in login_page
    assert "<nav" not in login_page
    assert '<main class="ui-main-narrow">' in login_page


def _seed_full_dashboard(tmp_path: Path) -> tuple[str, str, dict[str, Path]]:
    dirs = {
        name: tmp_path / name
        for name in ("logs", "public-state", "autoresearch-state", "meta", "inbox", "mcp-auth")
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)

    run_id = "a" * 32
    (dirs["logs"] / f"run-{run_id}.jsonl").write_text(
        json.dumps({"command": "run", "event": "run.finished", "repo": "acme/app", "stage": "done", "time": "2026-12-19T12:00:00Z"})
        + "\n",
        encoding="utf-8",
    )
    (dirs["public-state"] / "reviews.json").write_text(
        json.dumps({
            "enabled": True,
            "delay_seconds": 600,
            "ledger": {
                "owner": "worker", "allowed_repos": ["acme/app"], "poll_seconds": 30, "cache_seconds": 120,
                "last_search_at": 1_800_000_000, "scans": [{"source": "github", "at": 1_800_000_000}],
                "events": [{"repo": "acme/app", "number": 42, "kind": "pending", "at": 1_800_000_000}],
            },
            "requests": [
                {"id": "b" * 32, "repo": "acme/app", "number": 42, "title": "Polish UI", "author": "alice", "status": "pending"},
            ],
            "trusted_repos": ["acme/docs"],
            "configured_repos": ["acme/app"],
        }),
        encoding="utf-8",
    )
    (dirs["public-state"] / "capabilities.json").write_text(
        json.dumps({
            "schema_version": 1,
            "allowed_repos": ["acme/app"],
            "supported_job_types": ["implementation", "pr_review", "pr_maintenance"],
            "allow_auto_merge": True,
            "max_scopes": ["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
            "worker_busy": False,
            "worker_ready": True,
        }),
        encoding="utf-8",
    )
    (dirs["meta"] / "allowed-repos.json").write_text(
        json.dumps({"allowed_repos": ["acme/app"], "enabled": True}),
        encoding="utf-8",
    )
    job_id = "1" * 32
    write_state(
        dirs["autoresearch-state"],
        job_id,
        {
            "job_id": job_id,
            "repo": "acme/app",
            "goal_summary": "Reduce startup latency",
            "status": "completed",
            "iterations_completed": 2,
            "max_iterations": 5,
            "metric": {"name": "latency", "unit": "ms", "direction": "lower", "baseline": 100.0, "best": 80.0, "delta_pct": -20.0},
            "kept_count": 1,
            "discarded_count": 1,
            "crashed_count": 0,
            "experiments": [
                {"index": 1, "status": "keep", "metric": 100.0, "commit": "abc1111", "description": "baseline", "duration_ms": 500},
                {"index": 2, "status": "discard", "metric": 105.0, "commit": "abc1112", "description": "slower", "duration_ms": 480},
                {"index": 3, "status": "crash", "metric": None, "commit": "abc1113", "description": "oom", "duration_ms": 120},
                {"index": 4, "status": "keep", "metric": 80.0, "commit": "abc2222", "description": "cache init", "duration_ms": 420},
            ],
        },
    )
    return run_id, job_id, dirs


def _assert_unified_style(html_doc: str, route: str) -> None:
    assert 'http-equiv="refresh"' not in html_doc, route
    styles = re.findall(r"<style>(.*?)</style>", html_doc, re.S)
    assert len(styles) == 1, f"{route} should have exactly one <style> block, found {len(styles)}"
    assert styles[0] == ui.STYLE, f"{route} <style> block diverges from arondir/ui.css"
    lowered = html_doc.lower()
    for legacy in _LEGACY_PARCHMENT_HEX:
        assert legacy not in lowered, f"{route} still contains legacy parchment color {legacy}"
    assert "style=" not in lowered, f"{route} should not contain ad-hoc inline style attributes"


def _assert_refresh_content(client, route, *, seconds=0):
    response = client.get(route, headers={"X-Arondir-Refresh": "1"})
    assert response.status_code == 200, route
    assert response.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in response.headers["content-security-policy"]
    content = response.text
    assert content.startswith("<main") and content.endswith("</main>"), route
    assert "<header" not in content and "<style" not in content and "<script" not in content
    assert 'http-equiv="refresh"' not in content
    assert "script-src" not in response.headers["content-security-policy"]
    if seconds:
        assert f'data-refresh-seconds="{seconds}"' in content
    else:
        assert 'data-refresh-seconds=' not in content
    return content


def _assert_script_policy(response, *, interactive):
    policy = response.headers["content-security-policy"]
    if not interactive:
        assert "<script" not in response.text
        assert "script-src" not in policy and "connect-src" not in policy
        return
    assert response.text.count("<script") == 1
    script = re.search(r'<script type="module">(.*?)</script>', response.text, re.S)[1]
    assert script == (Path(ui.__file__).parent / "refresh.js").read_text(encoding="utf-8")
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert policy.endswith(f"; script-src 'sha256-{digest}'; connect-src 'self'")
    assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy


def test_refresh_reports_live_changes_and_stops_when_work_ends(tmp_path):
    _, job_id, dirs = _seed_full_dashboard(tmp_path)
    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="autoresearch")
    run = f"/runs/{trace.run_id}"
    job = f"/autoresearch/{job_id}"
    state = {"repo": "acme/app", "run_id": trace.run_id}
    write_state(dirs["autoresearch-state"], job_id, state | {"status": "researching"})
    app = create_app(logs_dir=dirs["logs"], state_dir=dirs["autoresearch-state"])
    with TestClient(app) as client:
        _assert_refresh_content(client, "/autoresearch", seconds=5)
        _assert_refresh_content(client, job, seconds=5)
        _assert_refresh_content(client, run, seconds=2)
        trace.session.record("autoresearch", "message", "Assistant", "New <result>")
        assert "New &lt;result&gt;" in _assert_refresh_content(client, run, seconds=2)
        assert "New &lt;result&gt;" not in _assert_refresh_content(client, run + "?before=2")

        trace.emit("run.finished", success=True)
        write_state(dirs["autoresearch-state"], job_id, state | {"status": "completed"})
        assert "Finished" in _assert_refresh_content(client, run)
        assert "Completed" in _assert_refresh_content(client, job)
        _assert_refresh_content(client, "/autoresearch", seconds=15)


def test_all_web_routes_share_single_stylesheet_shell_and_logout(tmp_path, monkeypatch):
    async def editor_request(path, action, body):
        if action == "read":
            return 200, {"text": "owner = 'operator'", "revision": "a" * 64}
        if action == "conversation":
            return 200, {"turns": []}
        assert action == "inspect"
        return 200, {
            "config_repo": "acme/specs", "config_branch": "main", "config_path": "arondir/config.toml",
            "github": True, "pending": False, "initial": True, "saved": False,
        }

    monkeypatch.setattr("arondir.dashboard_config.request_editor", editor_request)
    run_id, job_id, dirs = _seed_full_dashboard(tmp_path)
    live = Trace(tmp_path, "run")
    live.emit("sandbox_started", stage="planning")
    app = create_app(
        logs_dir=dirs["logs"],
        public_state_dir=dirs["public-state"],
        state_dir=dirs["autoresearch-state"],
        meta_dir=dirs["meta"],
        inbox_dir=dirs["inbox"],
        mcp_auth_dir=dirs["mcp-auth"],
        mcp_enabled=True,
        public_url="https://arondir.example.test",
        admin_password="secret",
        allowed_hosts={"testserver"},
        config_socket=tmp_path / "worker.sock",
    )

    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        # Unauthenticated /login uses narrow unified shell without nav links or logout
        login_resp = client.get("/login")
        assert login_resp.status_code == 200
        _assert_unified_style(login_resp.text, "/login")
        _assert_script_policy(login_resp, interactive=False)
        assert '<main class="ui-main-narrow">' in login_resp.text
        assert '<input type="checkbox" name="remember" value="1">' in login_resp.text
        assert "Remember me for 30 days" in login_resp.text
        assert "<nav" not in login_resp.text
        assert 'action="/logout"' not in login_resp.text
        assert 'class="ui-landscape"' not in login_resp.text
        denied = client.get(f"/runs/{live.run_id}", headers={"X-Arondir-Refresh": "1"})
        assert denied.status_code == 401 and "Session log" not in denied.text

        # Authenticate as admin
        assert client.post("/login", data={"password": "secret", "next": "/"}).status_code == 303

        for route, label, seconds in [
            ("/", "Run history", 15),
            ("/queue", "Run history", 15),
            ("/monitoring", "No checks recorded yet.", 15),
            (f"/runs/{live.run_id}", "Session log", 2),
            (f"/runs/{live.run_id}?paused=1", "Resume live", 0),
            (f"/runs/{run_id}", "Finished", 0),
            ("/autoresearch", "Reduce startup latency", 15),
            (f"/autoresearch/{job_id}", "Experiments", 0),
            ("/reviews", "Review ledger", 15),
            ("/mcp/sessions", "Active sessions", 0),
            ("/config", "Configuration TOML", 0),
        ]:
            assert label in _assert_refresh_content(client, route, seconds=seconds)

        reviews_path = dirs["public-state"] / "reviews.json"
        original_reviews = reviews_path.read_text(encoding="utf-8")
        reviewing_state = json.loads(original_reviews)
        reviewing_state["requests"].append({
            "id": "c" * 32, "repo": "acme/app", "number": 43, "title": "Live review",
            "author": "bob", "status": "reviewing", "progress": "Review pass 1/2 · default",
        })
        reviews_path.write_text(json.dumps(reviewing_state), encoding="utf-8")
        assert "Review pass 1/2 · default" in _assert_refresh_content(client, "/reviews", seconds=5)
        reviews_path.write_text(json.dumps({"enabled": False}), encoding="utf-8")
        _assert_refresh_content(client, "/reviews", seconds=0)
        reviews_path.write_text(original_reviews, encoding="utf-8")

        # Primary and local navigation each have exactly one current destination.
        tab_specs = [
            ("/", "queue", "Overview"),
            ("/monitoring", "activity", "Monitoring"),
            ("/chat", "chat", "Chat"),
            ("/reviews", "reviews", "Reviews"),
            ("/autoresearch", "autoresearch", "Autoresearch"),
            ("/mcp/sessions", "mcp", "MCP Sessions"),
            ("/config", "config", "Configuration"),
        ]
        for route, landscape_key, nav_label in tab_specs:
            resp = client.get(route)
            assert resp.status_code == 200, route
            _assert_unified_style(resp.text, route)
            primary = re.search(r'<nav class="nav" aria-label="Primary">(.*?)</nav>', resp.text, re.S)[1]
            assert re.findall(r'<a href="([^"]+)"', primary) == ["/", "/chat", "/config"]
            assert "Tasks</a>" in primary and "Chat</a>" in primary and "Settings</a>" in primary
            settings = route in ("/config", "/mcp/sessions")
            active = "/config" if settings else "/chat" if route == "/chat" else "/"
            assert f'href="{active}" class="active" aria-current="page">' in primary
            assert primary.count('aria-current="page"') == 1
            if route != "/chat":
                tabs = re.search(r'<nav aria-label="[^"]+" class="ui-tabs">(.*?)</nav>', resp.text, re.S)[1]
                destinations = ["/config", "/mcp/sessions"] if settings else ["/", "/reviews", "/autoresearch", "/monitoring"]
                assert re.findall(r'<a href="([^"]+)"', tabs) == destinations
                assert f'href="{route}" aria-current="page">{nav_label}' in tabs
                assert tabs.count('aria-current="page"') == 1
                if not settings:
                    assert 'Reviews<span class="ui-count">1</span>' in tabs
                    assert 'id="task-picker" popover' in resp.text
                    for target in ("implementation", "pr_review", "pr_maintenance"):
                        assert f'href="/tasks/new/{target}"' in resp.text
                    assert 'href="/autoresearch/new"' in resp.text
                    assert 'href="/tasks/new/autoresearch"' not in resp.text
                else:
                    assert 'id="task-picker"' not in resp.text
            assert re.search(
                r'<form method="post" action="/logout"><input type="hidden" name="logout_csrf" value="[0-9a-f]{64}">',
                resp.text,
            ), f"{route} missing CSRF-protected logout form"
            assert ui.LANDSCAPES[landscape_key] in resp.text
            assert 'href="/config"' in resp.text
            _assert_script_policy(resp, interactive=route != "/chat")
            if route != "/chat":
                assert f'<a data-refresh class="ui-refresh" href="{route}"' in resp.text
            if route in ("/config", "/mcp/sessions"):
                assert 'data-refresh-seconds=' not in resp.text
            if route in ("/", "/monitoring", "/reviews", "/config", "/mcp/sessions"):
                assert "form-action 'self'" in resp.headers["content-security-policy"]
            if route == "/reviews":
                assert "PR history" in resp.text and "Scan history" in resp.text

        token = re.search(r'name="_csrf" value="([^"]+)"', client.get("/chat").text)[1]
        created = client.post(
            "/chat", data={"_csrf": token},
            files={"spec_file": ("task.md", b"# Feature")}, headers={"Origin": "https://testserver"},
        )
        assert created.status_code == 303
        chat_url = created.headers["location"]
        waiting = client.get(chat_url)
        _assert_unified_style(waiting.text, chat_url)
        _assert_script_policy(waiting, interactive=True)
        assert "Stop waiting" in _assert_refresh_content(client, chat_url, seconds=3)
        assert 'data-refresh-seconds="3"' in waiting.text and 'name="message"' not in waiting.text
        stopped = client.post(
            chat_url, data={"_csrf": token, "revision": "1", "action": "stop"},
            headers={"Origin": "https://testserver"},
        )
        assert stopped.status_code == 303 and 'name="message"' in client.get(chat_url).text
        assert 'name="message"' in _assert_refresh_content(client, chat_url)

        # Detail, form & error pages: unified shell + logout + no decorative landscape
        for route, expected_status in [
            (f"/runs/{run_id}", 200),
            (f"/runs/{live.run_id}?paused=1", 200),
            (chat_url, 200),
            ("/chat/unknown", 404),
            ("/tasks/new/implementation", 200),
            ("/tasks/new/pr_review", 200),
            ("/tasks/new/pr_maintenance", 200),
            ("/tasks/new/unknown", 404),
            ("/autoresearch/new", 200),
            (f"/autoresearch/{job_id}", 200),
            ("/autoresearch/" + "9" * 32, 404),
            ("/oauth/consent?request=unknown", 400),
        ]:
            resp = client.get(route)
            assert resp.status_code == expected_status, route
            _assert_unified_style(resp.text, route)
            _assert_script_policy(resp, interactive=route.endswith("?paused=1"))
            assert re.search(
                r'<form method="post" action="/logout"><input type="hidden" name="logout_csrf" value="[0-9a-f]{64}">',
                resp.text,
            ), f"{route} missing CSRF-protected logout form"
            assert 'class="ui-landscape"' not in resp.text
            assert 'data-refresh-seconds=' not in resp.text

        # Experiment statuses render distinct semantic pills (not green for crash/discard)
        detail_html = client.get(f"/autoresearch/{job_id}").text
        assert '<span class="pill">Keep</span>' in detail_html
        assert '<span class="pill muted">Discard</span>' in detail_html
        assert '<span class="pill attention">Crash</span>' in detail_html


def test_email_alert_uses_unified_palette_and_no_legacy_parchment():
    expected_accents = {
        "completed": ui.PALETTE["pine"],
        "blocked": ui.PALETTE["warn_fg"],
        "failed": ui.PALETTE["danger_fg"],
    }
    for kind, accent in expected_accents.items():
        html_doc = render_alert(
            kind,
            "Sample detail line",
            "acme/app#12",
            "acme/app",
            AlertLinks(repo="acme/app", url="https://github.com/acme/app/pull/12",
                       origin="https://example.org", run_id="a" * 32),
            "a" * 32,
            "run.jsonl",
        )
        lowered = html_doc.lower()
        assert ui.PALETTE["bg"] in lowered
        assert ui.PALETTE["paper"] in lowered
        assert ui.PALETTE["header_bg"] in lowered
        assert ui.PALETTE["accent_gold"] in lowered
        assert accent in lowered
        assert 'font:14px/1.45 -apple-system,blinkmacsystemfont,\'segoe ui\'' in lowered
        for legacy in _LEGACY_PARCHMENT_HEX:
            assert legacy not in lowered, f"Email ({kind}) still contains legacy color {legacy}"


def test_render_markdown_formats_agent_replies_without_passing_through_html():
    html_doc = ui.render_markdown(
        "# Heading\n\nAdded `min_confidence = \"medium\"` and **bold** text.\n\n"
        "- one\n- two\n\n```toml\nmin_confidence = \"medium\"\n```\n\n"
        "See [docs](https://example.org/docs) and [bad](javascript:alert(1)).\n\n"
        "<script>alert(1)</script>"
    )
    assert "<h1>Heading</h1>" in html_doc
    assert "<code>min_confidence = &quot;medium&quot;</code>" in html_doc
    assert "<strong>bold</strong>" in html_doc
    assert "<ul><li>one</li><li>two</li></ul>" in html_doc
    assert (
        '<pre class="markdown-code"><code class="language-toml">'
        '<span class="toml-key">min_confidence</span> = <span class="toml-str">&quot;medium&quot;</span>'
        in html_doc
    )
    assert '<a href="https://example.org/docs" rel="noopener noreferrer">docs</a>' in html_doc
    assert 'href="javascript:' not in html_doc
    assert "<script>" not in html_doc and "&lt;script&gt;" in html_doc
    # snake_case identifiers must not become italic
    assert "<em>" not in ui.render_markdown("Use `min_confidence` or min_confidence.")


def test_highlight_toml_handles_tables_inline_tables_multiline_strings_and_escapes():
    sample = (
        '# Top comment <script>\n'
        'owner = "bot"\n'
        'allowed_repos = [\n'
        '  "acme/app", # repo\n'
        ']\n'
        '[reviews]\n'
        'enabled = true\n'
        'delay_seconds = 600\n'
        'models = { fast = "gpt", count = 2 }\n'
        'prompt = """\n'
        'line 1\n'
        'line 2 <img onerror=alert(1)>\n'
        '"""\n'
    )
    rendered = ui.highlight_toml(sample)
    assert "<script>" not in rendered and "<img " not in rendered
    assert '<span class="toml-comment"># Top comment &lt;script&gt;</span>' in rendered
    assert '<span class="toml-key">owner</span> = <span class="toml-str">&quot;bot&quot;</span>' in rendered
    assert '<span class="toml-section">[reviews]</span>' in rendered
    assert '<span class="toml-key">enabled</span> = <span class="toml-atom">true</span>' in rendered
    assert '<span class="toml-key">delay_seconds</span> = <span class="toml-num">600</span>' in rendered
    assert '<span class="toml-key">fast</span> = <span class="toml-str">&quot;gpt&quot;</span>' in rendered
    assert '<span class="toml-str">line 2 &lt;img onerror=alert(1)&gt;</span>' in rendered
    # Array items must be highlighted as strings, not keys.
    assert '<span class="toml-str">&quot;acme/app&quot;</span>' in rendered


def test_config_render_is_chronological_and_reference_is_a_tab(tmp_path):
    from arondir.dashboard_config import _render

    info = dict(config_repo="acme/conf", config_branch="main", config_path="config.toml",
                github=True, pending=False, initial=False, saved=True, active="x", digest="x")
    draft = {"revision": "a" * 64, "text": "version = 1\n"}
    history = dict(latest=2, folded_through=1, has_earlier=False, turns=[
        dict(id=1, message="First question", error=None, result=dict(reply="**First** reply", text="")),
        dict(id=2, message="Second question", draft="version = 1\n", revision="a" * 64, error=None, result=dict(
            reply="Updated ```toml\nversion = 2\n```",
            text="version = 2\n",
        )),
    ])
    page = _render("csrf", draft, info, history)
    assert 'id="config-view-file"' in page and 'id="config-view-reference"' in page
    assert 'id="config-reference"' in page and 'id="config-file-pane"' in page
    assert 'name="config-view"' in page
    assert 'id="config-highlight-code"' in page
    assert '<span class="toml-key">version</span> = <span class="toml-num">1</span>' in page
    assert '<pre class="toml-code"><span class="toml-key">version</span> = <span class="toml-num">2</span>\n</pre>' in page
    assert page.index("First question") < page.index("Second question")
    assert page.index('id="config-folded-1"') < page.index("First question")
    assert "<strong>First</strong> reply" in page
    assert "body:has(.config-layout) .wrap" in ui.STYLE
    assert "main:has(.config-layout)" in ui.STYLE
    assert "config-toolbar" not in page
    assert "Configuration agent" not in page
    assert page.index('id="config-chat-clear"') < page.index('id="config-messages"')
    empty = _render("csrf", draft, info, dict(latest=0, folded_through=0, has_earlier=False, turns=[]))
    assert 'id="config-chat-clear"' not in empty

    applied = _render(
        "csrf", {"revision": "a" * 64, "text": "version = 2"}, info,
        dict(latest=1, folded_through=0, has_earlier=False, turns=[
            dict(id=1, message="Bump", draft="version = 1", revision="a" * 64, error=None,
                 result=dict(reply="Done", text="version = 2")),
        ]),
    )
    assert "config-proposal-compact" in applied
    assert "In editor" in applied and "<summary>Show diff" in applied
    pending_apply = _render(
        "csrf", {"revision": "a" * 64, "text": "version = 1"}, info,
        dict(latest=1, folded_through=0, has_earlier=False, turns=[
            dict(id=1, message="Bump", draft="version = 1", revision="a" * 64, error=None,
                 result=dict(reply="Ready", text="version = 2")),
        ]),
    )
    assert "config-proposal-compact" not in pending_apply
    assert "Apply to editor" in pending_apply
