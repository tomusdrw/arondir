"""Private, untrusted Pi benchmark files must stay within the experiment workspace."""

import json
from types import SimpleNamespace

import pytest

from arondir import autoresearch_benchmark as benchmark


def test_cache_key_isolates_mcp_clients_branches_and_checks(tmp_path):
    def key(session="s1", branch="main", command="true"):
        job = SimpleNamespace(body="speed", meta={}, local={"base": branch}, source="manual",
                              record={"source": "mcp", "mcp": {"session_id": session}})
        return benchmark.cache_path(tmp_path, job, "example/app", [command])

    assert len({key(), key("s2"), key(branch="other"), key(command="test")}) == 4


@pytest.mark.parametrize("kind", ["crash", "other_commit", "link", "fifo", "large", "secret", "cli_token", "unsafe_dir"])
def test_cache_rejects_unproven_or_unsafe_scripts(tmp_path, kind):
    work = tmp_path / "work"
    auto = work / ".auto"
    auto.mkdir(parents=True)
    (auto / "measure.sh").write_text("#!/bin/bash\necho METRIC size=10")
    helper = auto / "helper.js"
    if kind == "link":
        helper.symlink_to(tmp_path / "private")
    if kind == "fifo":
        import os
        os.mkfifo(helper)
    if kind == "large":
        helper.write_text("x" * 512_000)
    if kind == "secret":
        helper.write_text("password=never-persist-this")
    if kind == "cli_token":
        helper.write_text("bench --token never-persist-this")
    if kind == "unsafe_dir":
        auto.rename(tmp_path / "elsewhere")
        auto.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    row = {"phase": "baseline", "status": "crash" if kind == "crash" else "keep", "metric": 10,
           "commit": "aaaaaaa" if kind != "other_commit" else "bbbbbbb"}
    cache = tmp_path / "private-cache/entry.json"
    benchmark.remember(cache, work, "a" * 40, {"experiments": [row], "metric": {"name": "size"}})
    assert not cache.exists()


def test_restore_never_writes_through_links_or_accepts_invalid_names(tmp_path):
    cache = tmp_path / "entry.json"
    work = tmp_path / "work"
    work.mkdir()
    scripts = {"measure.sh": "echo METRIC size=10", "../bad.py": "exit(1)"}
    cache.write_text(json.dumps({"scripts": scripts, "metric": "size"}))
    assert not benchmark.restore(cache, work)
    assert list(work.iterdir()) == []
    scripts.pop("../bad.py")
    cache.write_text(json.dumps({"scripts": scripts, "metric": "size"}))
    outside = tmp_path / "outside"
    outside.mkdir()
    (work / ".auto").symlink_to(outside, target_is_directory=True)
    assert not benchmark.restore(cache, work)
    assert list(outside.iterdir()) == []
