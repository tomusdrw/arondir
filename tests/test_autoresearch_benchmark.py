"""Private, untrusted Pi benchmark files must stay within the experiment workspace."""

import json
import os
import subprocess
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
    assert benchmark.restore(cache, work, retention_days=30) is None
    assert list(work.iterdir()) == []
    scripts.pop("../bad.py")
    cache.write_text(json.dumps({"scripts": scripts, "metric": "size"}))
    outside = tmp_path / "outside"
    outside.mkdir()
    (work / ".auto").symlink_to(outside, target_is_directory=True)
    assert benchmark.restore(cache, work, retention_days=30) is None
    assert list(outside.iterdir()) == []


def test_repeated_preparation_refreshes_only_managed_checks(tmp_path):
    checks = tmp_path / ".auto/checks.sh"
    benchmark.prepare_checks(tmp_path, ["echo old"], None)
    with checks.open("a") as out:
        out.write("echo custom\n")
    for _ in range(2):
        benchmark.prepare_checks(tmp_path, ["echo lint"], "echo tests")
    assert subprocess.check_output([checks], cwd=tmp_path, text=True) == "lint\ntests\ncustom\n"
    benchmark.prepare_checks(tmp_path, ["false"], None)
    failed = subprocess.run([checks], cwd=tmp_path, capture_output=True)
    assert failed.returncode == 1 and not failed.stdout
    benchmark.prepare_checks(tmp_path, [], None)
    assert subprocess.check_output([checks], cwd=tmp_path, text=True) == "custom\n"


@pytest.mark.parametrize("kind", ["link", "fifo"])
def test_preparing_checks_rejects_non_regular_files(tmp_path, kind):
    from arondir.harness import HarnessError

    checks = tmp_path / ".auto/checks.sh"
    checks.parent.mkdir()
    target = tmp_path / "outside"
    target.write_text("unchanged")
    if kind == "link":
        checks.symlink_to(target)
    else:
        os.mkfifo(checks)
    with pytest.raises(HarnessError, match="checks.sh"):
        benchmark.prepare_checks(tmp_path, ["true"], None)
    assert target.read_text() == "unchanged"
