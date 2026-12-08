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
