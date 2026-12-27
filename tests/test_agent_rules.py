import os
import signal
from pathlib import Path

import pytest

from arondir.config import load
from arondir.harness import Harness


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("arondir.harness.shutil.which", lambda name: f"/usr/bin/{name}")
    checkout = tmp_path / "work"
    checkout.mkdir()

    def create(extra=""):
        config = tmp_path / "config.toml"
        config.write_text(
            'owner = "example-bot"\nallowed_repos = ["example/*"]\n'
            'endpoints = { default = { url = "http://127.0.0.1/v1" } }\n'
            'models = { default = { endpoint = "default", model = "test" } }\n'
            'routing = { default = "default" }\n' + extra,
            encoding="utf-8",
        )
        events = []
        harness = Harness(load(config), lambda event, **fields: events.append((event, fields)))
        assignments = []

        def capture(stage, checkout, mounts, command, *, limit, readonly, on_line, **kwargs):
            source = Path(mounts[mounts.index("/model/assignment.md") - 1])
            assignments.append(source.read_bytes())
            assert readonly == (stage in {"review", "reviewing"})
            assert not any(str(tmp_path) in arg for arg in mounts)
            on_line('{"type":"text","part":{"text":"ok"}}')
            on_line('{"type":"step_finish","part":{"reason":"stop"}}')

        monkeypatch.setattr(harness, "_run", capture)

        def ask(stage="planning"):
            harness.ask(stage, checkout, "Zadanie.\n")
            return assignments[-1]

        return ask, events

    return create


def test_default_rules_are_reread_for_each_stage(tmp_path, worker):
    rules = tmp_path / ".config/agents/AGENTS.md"
    rules.parent.mkdir(parents=True)
    ask, _ = worker()
    for stage in ("planning", "implementing", "maintaining", "review", "reviewing"):
        rules.write_text(f"Reguła {{{{KEY}}}} dla {stage}.\n", encoding="utf-8")
        assert ask(stage) == (
            f"# Reguły agentów (globalne)\n\nReguła {{{{KEY}}}} dla {stage}.\n\n---\n\nZadanie.\n"
        ).encode()


def test_relative_rules_follow_config_directory_across_working_directories(tmp_path, monkeypatch, worker):
    launch = tmp_path / "launch"
    launch.mkdir()
    (launch / "team.md").write_text("Reguły z katalogu startowego.", encoding="utf-8")
    (tmp_path / "team.md").write_text("Reguły obok pliku TOML.", encoding="utf-8")
    monkeypatch.chdir(launch)
    ask, _ = worker('rules_file = "team.md"')
    expected = "# Reguły agentów (globalne)\n\nReguły obok pliku TOML.\n\n---\n\nZadanie.\n".encode()
    assert ask() == expected
    monkeypatch.chdir(tmp_path / "work")
    assert ask("reviewing") == expected


@pytest.mark.parametrize(("setting", "contents"), [
    ('rules_file = ""', "Pomiń mnie."),
    ('rules_file = "  \\t  "', "Pomiń mnie."),
    ("", " \n\t"),
], ids=["disabled", "whitespace-setting", "blank-file"])
def test_no_rules_preserve_assignment_without_warning(tmp_path, worker, setting, contents):
    rules = tmp_path / ".config/agents/AGENTS.md"
    rules.parent.mkdir(parents=True)
    rules.write_text(contents, encoding="utf-8")
    ask, events = worker(setting)
    assert ask() == b"Zadanie.\n"
    assert not any(event == "rules_file_warning" for event, _ in events)


def test_custom_rules_accept_exactly_16_kib(tmp_path, worker):
    rules = "ą" * 8192
    (tmp_path / "custom.md").write_text(rules, encoding="utf-8")
    ask, _ = worker('rules_file = "~/custom.md"')
    assert ask() == f"# Reguły agentów (globalne)\n\n{rules}\n\n---\n\nZadanie.\n".encode()


@pytest.mark.parametrize("data", [None, "ą".encode() * 8192 + b"x", b"\xff"],
                         ids=["missing", "over-16-kib", "invalid-utf8"])
def test_unusable_rules_warn_and_preserve_assignment(tmp_path, worker, data):
    if data is not None:
        (tmp_path / "custom.md").write_bytes(data)
    ask, events = worker('rules_file = "~/custom.md"')
    assert ask("reviewing") == b"Zadanie.\n"
    assert any(event == "rules_file_warning" and fields["stage"] == "reviewing"
               for event, fields in events)


def test_rules_skip_fifo_and_follow_replaced_symlink(tmp_path, worker):
    rules = tmp_path / "rules.md"
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    rules.symlink_to(pipe)
    ask, events = worker('rules_file = "rules.md"')

    def blocked(*_):
        pytest.fail("Reading rules blocked on a FIFO")

    previous = signal.signal(signal.SIGALRM, blocked)
    try:
        signal.alarm(3)
        assert ask() == b"Zadanie.\n"
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert any(event == "rules_file_warning" for event, _ in events)

    target = tmp_path / "new.md"
    target.write_text("Nowe reguły.", encoding="utf-8")
    rules.unlink()
    rules.symlink_to(target)
    assert ask("review") == "# Reguły agentów (globalne)\n\nNowe reguły.\n\n---\n\nZadanie.\n".encode()


def test_rules_file_must_be_a_string(worker):
    with pytest.raises(ValueError, match="rules_file"):
        worker("rules_file = false")


def test_missing_default_rules_file_is_silent_but_unreadable_default_warns(tmp_path, worker):
    ask, events = worker()
    assert ask("reviewing") == b"Zadanie.\n"
    assert not any(event == "rules_file_warning" for event, _ in events)

    default_path = tmp_path / ".config/agents/AGENTS.md"
    default_path.parent.mkdir(parents=True)
    default_path.write_bytes(b"\xff")
    assert ask("reviewing") == b"Zadanie.\n"
    assert any(event == "rules_file_warning" and fields["stage"] == "reviewing"
               for event, fields in events)
