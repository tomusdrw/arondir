from base64 import b64encode
from hashlib import sha256, sha512
from pathlib import Path
from types import SimpleNamespace

import pytest

from arondir import provision as provider


INTEGRITY = "sha512-" + b64encode(sha512(b"package").digest()).decode()


def project(tmp_path, resolution="", package="example@1.2.3"):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    lock = f"""lockfileVersion: '9.0'
packages:
  '{package}':
    resolution:
      integrity: {INTEGRITY}
{resolution}"""
    (checkout / "pnpm-lock.yaml").write_text(lock)
    recipe = SimpleNamespace(node="22.19.0", pnpm="10.17.1", lock_digest=sha256(lock.encode()).hexdigest())
    return checkout, recipe


@pytest.mark.parametrize(
    "extra, package",
    [
        ("      tarball: https://untrusted.invalid/package.tgz\n", "example@1.2.3"),
        ("      tarball: http://registry.npmjs.org/example/-/example-1.2.3.tgz\n", "example@1.2.3"),
        ("      type: git\n", "example@1.2.3"),
        ("", "../example@1.2.3"),
        ("", "@../example@1.2.3"),
        ("", "example@file:../project"),
    ],
)
def test_blocks_external_or_unsafe_resolutions_before_network(tmp_path, monkeypatch, extra, package):
    checkout, recipe = project(tmp_path, extra, package)
    monkeypatch.setattr(provider, "_download", lambda *args, **kwargs: pytest.fail("unexpected download"))
    with pytest.raises(provider.ProvisionError):
        provider.provision(recipe, checkout, tmp_path / "cache", lambda *args, **kwargs: None)


def test_refuses_changed_lock(tmp_path, monkeypatch):
    checkout, recipe = project(tmp_path)
    (checkout / "pnpm-lock.yaml").write_text("changed")
    monkeypatch.setattr(provider, "_download", lambda *args, **kwargs: pytest.fail("unexpected download"))
    with pytest.raises(provider.ProvisionError, match="changed"):
        provider.provision(recipe, checkout, tmp_path / "cache", lambda *args, **kwargs: None)


def test_reuses_runtime_across_locks_and_reuses_ready_store(tmp_path, monkeypatch):
    checkout, recipe = project(tmp_path)
    runtimes = []
    stores = []

    def make_runtime(directory, architecture, node_version, pnpm_version):
        runtimes.append((architecture, node_version, pnpm_version))
        (directory / "bin").mkdir()
        (directory / "bin/node").write_text("node")
        (directory / "bin/pnpm").write_text("pnpm")

    def make_store(directory, runtime, packages):
        stores.append(packages)
        directory.mkdir()

    monkeypatch.setattr(provider, "_build_runtime", make_runtime)
    monkeypatch.setattr(provider, "_build_store", make_store)
    cache = tmp_path / "cache"
    emit = lambda *args, **kwargs: None

    first = provider.provision(recipe, checkout, cache, emit)
    assert provider.provision(recipe, checkout, cache, emit) == first
    lock = checkout / "pnpm-lock.yaml"
    lock.write_bytes(lock.read_bytes() + b"\n")
    recipe.lock_digest = sha256(lock.read_bytes()).hexdigest()
    second = provider.provision(recipe, checkout, cache, emit)

    assert first != second
    assert len(runtimes) == 1
    assert len(stores) == 2
    assert (second / "bin/node").read_text() == "node"
    assert (second / "store").is_dir()
    assert not (second / "store").stat().st_mode & 0o222


def test_download_rejects_integrity_mismatch(tmp_path, monkeypatch):
    import io

    class Response(io.BytesIO):
        pass

    monkeypatch.setattr(provider._OPENER, "open", lambda *args, **kwargs: Response(b"different"))
    with pytest.raises(provider.ProvisionError, match="integrity"):
        provider._download(
            "https://registry.npmjs.org/example/-/example-1.2.3.tgz",
            tmp_path / "package.tgz",
            digest=("sha512", sha512(b"expected").digest()),
        )


def test_does_not_follow_redirects():
    from urllib.request import Request

    request = Request("https://registry.npmjs.org/example")
    with pytest.raises(provider.ProvisionError, match="redirect"):
        provider._NoRedirect().redirect_request(request, None, 302, "", {}, "https://untrusted.invalid")


def test_synthetic_snapshots_are_independent(tmp_path, monkeypatch):
    import yaml

    monkeypatch.setattr(provider.shutil, "which", lambda _name: "/usr/bin/bwrap")
    monkeypatch.setattr(provider, "_download", lambda _url, path, **_kwargs: path.touch())

    def sandbox(command, **_kwargs):
        work = Path(command[command.index("--bind") + 1])
        lock = yaml.safe_load((work / "pnpm-lock.yaml").read_text())
        first = lock["snapshots"]["example@1.2.3"]
        second = lock["snapshots"]["example@4.5.6"]
        assert first is not second
        assert "--unshare-all" in command
        assert "--offline" in command
        (work / "store").mkdir()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(provider.subprocess, "run", sandbox)
    provider._build_store(
        tmp_path / "store",
        tmp_path / "runtime",
        [
            ("example@1.2.3", provider._registry_tarball("example", "1.2.3"), INTEGRITY),
            ("example@4.5.6", provider._registry_tarball("example", "4.5.6"), INTEGRITY),
        ],
    )


def test_whole_store_download_budget(monkeypatch):
    monkeypatch.setattr(provider, "_STORE_DOWNLOAD_LIMIT", 4)
    budget = provider._DownloadBudget()
    budget.consume(3)
    with pytest.raises(provider.ProvisionError, match="total preparation download limit"):
        budget.consume(2)


def test_download_worker_environment_and_private_registry_gate(tmp_path, monkeypatch):
    from arondir.discovery import PreparationBlocked, Recipe
    from arondir.prepare_worker import prepare_runtime
    import json
    from unittest.mock import patch

    private = Recipe("24", "10.9.0", "a" * 64, (), registry_blocker="Registry routing requires an operator-provided offline store.")
    public = Recipe("24", "10.9.0", "a" * 64, ())
    monkeypatch.setenv("GH_TOKEN", "test-controller-token")
    with patch("arondir.prepare_worker.subprocess.run") as launch:
        with pytest.raises(PreparationBlocked, match="operator-provided"):
            prepare_runtime(private, tmp_path, tmp_path, "example/project", lambda *a, **k: None)
        launch.assert_not_called()
        launch.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({"runtime": str(tmp_path), "events": []}))
        assert prepare_runtime(public, tmp_path, tmp_path, "example/project", lambda *a, **k: None) == tmp_path
        assert set(launch.call_args.kwargs["env"]) == {"HOME", "LANG", "PATH"}
        assert "test-controller-token" not in launch.call_args.kwargs["input"]


def test_malformed_lockfile_round_trips_as_metadata_error(tmp_path):
    from arondir.discovery import ProjectMetadataError, Recipe
    from arondir.prepare_worker import prepare_runtime

    lockfile = b"packages: [unfinished\n"
    (tmp_path / "pnpm-lock.yaml").write_bytes(lockfile)
    recipe = Recipe("24", "10.9.0", sha256(lockfile).hexdigest(), ())
    with pytest.raises(ProjectMetadataError, match="Fix the invalid YAML") as failed:
        prepare_runtime(recipe, tmp_path, tmp_path / "cache", "example/project", lambda *a, **k: None)
    assert "unfinished" not in str(failed.value)
