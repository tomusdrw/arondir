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
    benchmark.prepare_checks(tmp_path, ["echo old"])
    with checks.open("a") as out:
        out.write("echo custom\n")
    for _ in range(2):
        benchmark.prepare_checks(tmp_path, ["echo lint", "echo tests"])
    assert subprocess.check_output([checks], cwd=tmp_path, text=True) == "lint\ntests\ncustom\n"
    benchmark.prepare_checks(tmp_path, ["false"])
    failed = subprocess.run([checks], cwd=tmp_path, capture_output=True)
    assert failed.returncode == 1 and not failed.stdout
    benchmark.prepare_checks(tmp_path, [])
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
        benchmark.prepare_checks(tmp_path, ["true"])
    assert target.read_text() == "unchanged"


@pytest.mark.parametrize("output", [
    "METRIC startup_images=10", "METRIC startup_ms=NaN", "METRIC startup_ms=1e999",
    "METRIC startup_ms=12ms", "METRIC startup_ms=10\nMETRIC startup_ms=1",
    "METRIC startup_ms=1\nMETRIC startup_ms=bad", "METRIC startup_ms=0x10",
])
def test_measurement_requires_one_finite_primary(output):
    from arondir.autoresearch_validation import Unmeasurable, parse_output

    with pytest.raises(Unmeasurable):
        parse_output(output, "startup_ms")
    assert parse_output("METRIC other=3\nMETRIC startup_ms=1.2e2", "startup_ms") == 120


def test_optimization_targets_never_include_fixed_inputs_or_unreviewed_directories(tmp_path):
    from arondir.autoresearch_checks import candidate_checks
    from arondir.autoresearch_validation import Unmeasurable, _definition
    from arondir.harness import HarnessError

    job = SimpleNamespace(body="Make the app faster", meta={}, local={"start": "a" * 40})
    (tmp_path / "src").mkdir()
    (tmp_path / "src/bench.py").write_text("import app")
    (tmp_path / "src/app.py").touch()
    result = dict(name="elapsed", unit="ms", direction="lower", inputs=["src/bench.py"],
                  problem="Slow start.", method="Time to ready.")
    scripts = {"measure.sh": "cd src && python3 -m bench"}

    def freeze(**fields):
        return _definition(job, result | fields, scripts, tmp_path, True)

    for targets in ([], ["."], [".."], ["src/bench.py"], [".git/config"]):
        with pytest.raises(Unmeasurable):
            freeze(targets=targets)
    with pytest.raises(Unmeasurable, match="exact application files"):
        freeze(targets=["src"], inputs=[])
    contract = freeze(targets=["src"])
    assert candidate_checks(tmp_path, tmp_path, ["src/app.py"], [], contract) == 0
    for changed in ("src/bench.py", "src", "outside.py"):
        with pytest.raises(HarnessError):
            candidate_checks(tmp_path, tmp_path, [changed], [], contract)


@pytest.fixture
def sandbox():
    import shutil

    if not shutil.which("bwrap") or subprocess.run(
        ["bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--ro-bind", "/", "/", "--", "true"],
        capture_output=True,
    ).returncode:
        if os.getenv("ARONDIR_REQUIRE_SANDBOX_TESTS") == "1":
            pytest.fail("No sandbox available")
        pytest.skip("No sandbox available")


def test_measurement_is_isolated_and_frozen(tmp_path, sandbox):
    from arondir.harness import Harness

    harness = Harness({
        "endpoints": {"default": {"url": "http://127.0.0.1/v1"}},
        "models": {"default": {"endpoint": "default", "model": "test"}},
        "routing": {"default": "default"},
        "task_timeout": 5,
        "data_dir": str(tmp_path),
    }, lambda *a, **k: None)
    root = tmp_path / "source"
    (root / ".git").mkdir(parents=True)
    (root / "app").write_text("baseline")
    scripts = tmp_path / "bench"
    benchmark.write_scripts(scripts, {"measure.sh": """
set -eu
test ! -e .git
test ! -e /model/socket
test ! -w .auto/measure.sh
test "$(cat app)" = baseline
echo mutated > app
echo METRIC elapsed=10
echo METRIC elapsed=1 >&2
"""})
    for _ in range(2):
        assert harness.measure(root, None, scripts) == "METRIC elapsed=10\n"
    assert (root / "app").read_text() == "baseline"


@pytest.mark.parametrize(("response", "error"), [
    ("redirect", "returned 302"), ("login", "did not return the public file"), ("file", ""),
    ("truncated", "did not return the public file"), ("longer", "did not return the public file"),
    ("different_tail", "did not return the public file"),
])
def test_public_asset_is_retrieved_anonymously_from_built_application(tmp_path, response, error, sandbox):
    from arondir.autoresearch_checks import candidate_checks, required_checks
    from arondir.harness import Harness, HarnessError

    root = tmp_path / "source"
    (root / "public").mkdir(parents=True)
    (root / "public/start up.png").write_bytes(b"actual image" * 14000)
    (root / "package.json").write_text(json.dumps({
        "scripts": {"build": "make", "start": "serve"},
    }))
    (root / "response").write_text(response)
    (root / "server.py").write_text("""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import os

assert Path("built").exists()
class App(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path == "/start%20up.png" and not self.headers.get("Cookie")
        mode = Path("response").read_text()
        self.send_response(302 if mode == "redirect" else 200)
        if mode == "redirect":
            self.send_header("Location", "/login")
        self.end_headers()
        expected = b"actual image" * 14000
        bodies = {"file": expected, "truncated": expected[:-1], "longer": expected + b"!",
                  "different_tail": expected[:-1] + b"!"}
        self.wfile.write(bodies.get(mode, b"<html>Login</html>"))

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
""")
    tools = tmp_path / "toolchains/fixture/bin"
    tools.mkdir(parents=True)
    npm = tools / "npm"
    npm.write_text('#!/bin/bash\nif [[ "$*" == "run build" ]]; then touch built; else exec python3 server.py; fi\n')
    npm.chmod(0o755)
    harness = Harness({
        "endpoints": {"default": {"url": "http://127.0.0.1/v1"}},
        "models": {"default": {"endpoint": "default", "model": "test"}},
        "routing": {"default": "default"},
        "task_timeout": 10,
        "data_dir": str(tmp_path),
        "toolchains": ["fixture"],
    }, lambda *a, **k: None)
    commands = required_checks(root, [], [], None, [])
    assert commands == ["npm run build"]
    assert candidate_checks(root, root, ["public/start up.png"], commands, {"inputs": [], "targets": ["public"]}) == 1
    harness.check(root, commands[0])
    if error:
        with pytest.raises(HarnessError, match=error):
            harness.check(root, commands[1])
    else:
        harness.check(root, commands[1])
