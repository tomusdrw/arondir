"""Limit retained offline environments after the controller releases its checkouts."""

import fcntl
import hashlib
import os
import re
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path


_RUNTIME = re.compile(r"linux-(?:x64|arm64)-node-[0-9.]+-pnpm-[0-9.]+")
_STORE = re.compile(r"[a-f0-9]{64}")


@contextmanager
def cache_lock(root, mode):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, mode)
        yield fd
    finally:
        os.close(fd)


def _directories(parent):
    with os.scandir(parent) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield Path(entry.path)


def _buckets(root):
    for owner in _directories(root):
        for repo in _directories(owner):
            for bucket in _directories(repo):
                if bucket.name == "runtimes-v1":
                    yield bucket, _RUNTIME
                elif bucket.name == "stores-v2":
                    for version in _directories(bucket):
                        if _RUNTIME.fullmatch(version.name):
                            yield version, _STORE


def _remove(path):
    # Published directories are read-only. Files may share inodes with other
    # entries, so change directory permissions only.
    for directory, _, _ in os.walk(path, onerror=_raise):
        os.chmod(directory, 0o700)
    shutil.rmtree(path)


def _raise(error):
    raise error


def _allocated(path, shared):
    def blocks(info):
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            identity = (info.st_dev, info.st_ino)
            if identity in shared:
                return 0
            shared.add(identity)
        return info.st_blocks * 512

    total = 0
    for directory, dirs, files in os.walk(path, onerror=_raise):
        total += blocks(os.lstat(directory))
        for name in files:
            total += blocks(os.lstat(os.path.join(directory, name)))
        for name in dirs:
            child = os.path.join(directory, name)
            if os.path.islink(child):
                total += blocks(os.lstat(child))
    return total


def _signature(limit, entries):
    # Published cache trees are immutable. Changes to lockfile access times
    # affect eviction order but do not require remeasuring a cache under budget.
    digest = hashlib.sha256(str(limit).encode())
    for _, path, info in sorted(entries, key=lambda item: item[1]):
        digest.update(repr((str(path), info.st_ino, info.st_ctime_ns)).encode())
    return digest.hexdigest()


def prune(root, limit, emit):
    if not root.exists():
        return
    with cache_lock(root, fcntl.LOCK_EX):
        entries = []
        for bucket, pattern in _buckets(root):
            for path in _directories(bucket):
                if path.name.startswith(".evict-") and pattern.fullmatch(path.name[7:]):
                    _remove(path)
                    (bucket / f".{path.name[7:]}.lock").unlink(missing_ok=True)
                    continue
                if path.name.startswith("."):
                    # TemporaryDirectory names left by a terminated builder.
                    prefix, _, suffix = path.name[1:].rpartition("-")
                    if pattern.fullmatch(prefix) and re.fullmatch(r"[a-z0-9_]{8}", suffix):
                        _remove(path)
                    continue
                if not pattern.fullmatch(path.name):
                    continue
                info = path.stat()
                marker = bucket / f".{path.name}.lock"
                try:
                    used = marker.lstat().st_mtime_ns
                except FileNotFoundError:
                    used = info.st_mtime_ns
                entries.append((used, path, info))

        state = root / ".retention"
        if state.exists() and state.read_bytes() == _signature(limit, entries).encode():
            return
        shared = set()
        total = retained = 0
        kept = []
        by_recency = sorted(entries, reverse=True)
        for entry in by_recency:
            _, path, _ = entry
            total += _allocated(path, shared)
            if total <= limit:
                retained = total
                kept.append(entry)
        for _, path, _ in by_recency[len(kept):]:
            trash = path.with_name(f".evict-{path.name}")
            path.rename(trash)
            _remove(trash)
            path.with_name(f".{path.name}.lock").unlink(missing_ok=True)
        state.write_bytes(_signature(limit, kept).encode())
        emit("preparation_cache_pruned", limit_bytes=limit, before_bytes=total,
             retained_bytes=retained, evicted_entries=len(entries) - len(kept))
