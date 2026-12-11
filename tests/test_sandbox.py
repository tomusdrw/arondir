"""Focused unit tests for shared sandbox primitives in arondir.sandbox."""

from __future__ import annotations

import os
import socket

import pytest

from arondir import harness, sandbox
from arondir.sandbox import HarnessError, build_base_bwrap, check_tree


def test_harness_reexports_sandbox_primitives():
    assert harness.HarnessError is sandbox.HarnessError
    assert harness._LAUNCH is sandbox._LAUNCH
    assert harness._model_socket is sandbox._model_socket
    assert harness._label is sandbox._label
    assert callable(harness._answer)
    assert harness.Harness is not None


def test_build_base_bwrap_git_masking_and_readonly(tmp_path):
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    toolchain = tmp_path / "tc"
    (toolchain / "bin").mkdir(parents=True)

    argv_ro, tc_paths = build_base_bwrap(
        "/usr/bin/bwrap",
        checkout,
        [("rust", toolchain)],
        readonly=True,
        mask_git=True,
    )
    assert tc_paths == ["/toolchain/rust/bin"]
    assert ["--ro-bind", str(checkout.resolve()), "/workspace"] == argv_ro[
        argv_ro.index("--ro-bind", argv_ro.index("/etc")) : argv_ro.index("--chdir")
    ]
    assert "--tmpfs" in argv_ro
    idx = argv_ro.index("/workspace/.git")
    assert argv_ro[idx - 1 : idx + 3] == ["--tmpfs", "/workspace/.git", "--remount-ro", "/workspace/.git"]
    assert ["--ro-bind", str(toolchain), "/toolchain/rust"] == [
        argv_ro[argv_ro.index(str(toolchain)) - 1],
        argv_ro[argv_ro.index(str(toolchain))],
        argv_ro[argv_ro.index(str(toolchain)) + 1],
    ]

    # Git file (.git pointing to gitdir) masked with /dev/null when mask_git=True.
    gitfile_repo = tmp_path / "gitfile-repo"
    gitfile_repo.mkdir()
    (gitfile_repo / ".git").write_text("gitdir: ../real.git\n", encoding="utf-8")
    argv_file, _ = build_base_bwrap("/usr/bin/bwrap", gitfile_repo, [], mask_git=True)
    assert ["--ro-bind", "/dev/null", "/workspace/.git"] == argv_file[-3:]

    # mask_git=False uses rw bind by default and leaves .git unmasked.
    argv_unmasked, tc_paths_unmasked = build_base_bwrap(
        "/usr/bin/bwrap",
        checkout,
        [("rust", toolchain)],
        readonly=False,
        mask_git=False,
    )
    assert tc_paths_unmasked == ["/toolchain/rust/bin"]
    assert "--bind" in argv_unmasked
    assert "/workspace/.git" not in argv_unmasked


def test_build_base_bwrap_symlinked_git_rejection(tmp_path):
    checkout = tmp_path / "repo"
    checkout.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (checkout / ".git").symlink_to(target)

    with pytest.raises(HarnessError, match=r"symbolic link at \.git"):
        build_base_bwrap("/usr/bin/bwrap", checkout, [], mask_git=True)

    # mask_git=False does not enforce .git masking/rejection itself.
    argv, _ = build_base_bwrap("/usr/bin/bwrap", checkout, [], mask_git=False)
    assert "/workspace/.git" not in argv


def test_check_tree_accepts_regular_and_rejects_special_or_unreadable(tmp_path):
    reg = tmp_path / "binary"
    reg.write_text("ok\n", encoding="utf-8")
    check_tree(reg, "regular file")

    good_dir = tmp_path / "good"
    (good_dir / "sub").mkdir(parents=True)
    (good_dir / "sub" / "file.txt").write_text("hello\n", encoding="utf-8")
    (good_dir / "link").symlink_to("sub/file.txt")
    check_tree(good_dir, "valid dir")

    # Symlink at root is rejected.
    root_link = tmp_path / "root-link"
    root_link.symlink_to(good_dir)
    with pytest.raises(HarnessError, match="special file"):
        check_tree(root_link, "symlink root")

    # Special file (Unix socket) inside directory is rejected.
    sock_dir = tmp_path / "sock-dir"
    sock_dir.mkdir()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(sock_dir / "evil.sock"))
        with pytest.raises(HarnessError, match="special file"):
            check_tree(sock_dir, "socket tree")

    # Special file (FIFO) inside directory is rejected.
    fifo_dir = tmp_path / "fifo-dir"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "pipe")
    with pytest.raises(HarnessError, match="special file"):
        check_tree(fifo_dir, "fifo tree")

    # Missing path fails cleanly.
    with pytest.raises(HarnessError, match="Cannot inspect"):
        check_tree(tmp_path / "does-not-exist", "missing tree")

    # Unreadable subdirectory fails cleanly when not running as root.
    if os.geteuid() != 0:
        unreadable_root = tmp_path / "unreadable-tree"
        locked = unreadable_root / "locked"
        locked.mkdir(parents=True)
        locked.chmod(0o000)
        try:
            with pytest.raises(HarnessError, match="Cannot inspect"):
                check_tree(unreadable_root, "unreadable tree")
        finally:
            locked.chmod(0o755)
