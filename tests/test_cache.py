import os
from unittest.mock import Mock

from arondir.cache import prune
from arondir.provision import _cache_lock


VERSION = "linux-x64-node-24-pnpm-10.9.0"


def create(path, *, size=8192, at=1):
    path.mkdir(parents=True)
    (path / "payload").write_bytes(b"x" * size)
    os.utime(path, (at, at))
    return path


def allocated(path):
    return sum(p.stat().st_blocks * 512 for p in (path, path / "payload"))


def test_global_budget_recency_and_shared_blocks(tmp_path):
    root = tmp_path / "project-cache"
    recent = create(root / "a/repo/stores-v2" / VERSION / ("a" * 64))
    old = create(root / "b/repo/stores-v2" / VERSION / ("b" * 64), at=2)
    runtime = create(root / "a/repo/runtimes-v1" / VERSION, at=3)
    (runtime / "payload").unlink()
    os.link(recent / "payload", runtime / "payload")
    os.utime(runtime, (3, 3))
    # A hit must refresh a legacy entry even though its frozen tree is unchanged.
    with _cache_lock(recent):
        pass
    recent.chmod(0o555)
    old.chmod(0o555)
    budget = allocated(recent) + runtime.stat().st_blocks * 512
    old_bytes = allocated(old)
    emit = Mock()
    prune(root, budget, emit)
    emit.assert_called_once_with("preparation_cache_pruned", limit_bytes=budget,
                                 before_bytes=budget + old_bytes, retained_bytes=budget, evicted_entries=1)
    assert recent.is_dir() and runtime.is_dir() and not old.exists()
    prune(root, budget, emit)
    assert emit.call_count == 1
    prune(root, 1, emit)
    assert not recent.exists() and not runtime.exists()


def test_interrupted_removal_and_unmanaged_paths(tmp_path):
    root = tmp_path / "project-cache"
    bucket = root / "example/repo/stores-v2" / VERSION
    name = "a" * 64
    trash = create(bucket / (".evict-" + name))
    staging = create(bucket / ("." + name + "-tmp_abcd"))
    unmanaged = create(bucket / "unmanaged")
    bundle = create(tmp_path / "provided-runtimes" / "operator")
    (bucket / ("b" * 64)).symlink_to(bundle)
    (trash / "link").symlink_to(bundle)
    prune(root, 1, Mock())
    assert not trash.exists() and not staging.exists()
    assert unmanaged.is_dir() and (bundle / "payload").is_file()


def test_cleanup_waits_for_an_active_builder(tmp_path, monkeypatch):
    import fcntl
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from arondir.cache import cache_lock

    root = tmp_path / "cache"
    entry = create(root / "org/repo/runtimes-v1" / VERSION)
    waiting = Event()
    flock = fcntl.flock

    def observe(fd, operation):
        if operation == fcntl.LOCK_EX:
            waiting.set()
        return flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with cache_lock(root, fcntl.LOCK_SH):
            cleanup = pool.submit(prune, root, 1, Mock())
            assert waiting.wait(timeout=5) and entry.is_dir()
        cleanup.result(timeout=5)
    assert not entry.exists()
