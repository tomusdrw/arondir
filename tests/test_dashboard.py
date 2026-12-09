import json

from arondir.dashboard import render


def test_run_views(tmp_path):
    run_id = "a" * 32
    path = tmp_path / f"run-{run_id}.jsonl"
    record = dict(command="run", event="workflow", stage="<verify>", secret="hidden")
    path.write_text(json.dumps(record) + '\n{"partial"')
    for route in ["/", f"/runs/{run_id}"]:
        page = render(tmp_path, route)
        assert "&lt;verify&gt;" in page
        assert "hidden" not in page
        assert "partial" not in page
    assert render(tmp_path, "/runs/../../secret") is None
    path.unlink()
    assert render(tmp_path, f"/runs/{run_id}") is None
    assert "No run events" in render(tmp_path, "/")


def test_http_errors_and_recovery(tmp_path, monkeypatch):
    from http.client import HTTPConnection
    from threading import Thread

    from arondir import dashboard

    logs = tmp_path / "logs"

    def exercise(server):
        def request(target):
            client = HTTPConnection(*server.server_address, timeout=5)
            try:
                thread = Thread(target=server.handle_request, daemon=True)
                thread.start()
                client.request("GET", target, headers={"Host": "localhost"})
                response = client.getresponse()
                response.read()
                thread.join(5)
                return response.status
            finally:
                client.close()

        assert request("http://[x") == 400
        assert request("/") == 500
        logs.mkdir()
        assert request("/unknown") == 404
        assert request("/") == 200

    monkeypatch.setattr("sys.argv", ["dashboard", "--logs", str(logs), "--port", "0"])
    monkeypatch.setattr(dashboard.ThreadingHTTPServer, "serve_forever", exercise)
    dashboard.main()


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
    assert "Needs input" in render(tmp_path, f"/runs/{run_id}")
