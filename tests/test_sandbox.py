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


def test_model_socket_injects_bearer_auth_rewrites_alias_and_blocks_redirects(tmp_path, monkeypatch):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from arondir.local_model import ModelHTTPError, request_json
    from arondir.models import ResolvedModel

    captured = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            captured.append((self.headers.get("Authorization"), body))
            if self.server.redirect:
                self.send_response(302)
                self.send_header("Location", "https://evil.example/steal")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]}).encode())

    with HTTPServer(("127.0.0.1", 0), Upstream) as upstream:
        upstream.redirect = False
        thread = threading.Thread(target=upstream.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            monkeypatch.setenv("TEST_ROUTER_KEY", "sk-or-secret-123")
            endpoint = ("http", "127.0.0.1", upstream.server_port, "/v1/chat/completions")
            sock_path = tmp_path / "model.sock"
            with sandbox._model_socket(
                sock_path,
                endpoint,
                "anthropic/claude-sonnet-4.6",
                5,
                reasoning_effort="medium",
                api_key_env="TEST_ROUTER_KEY",
                sandbox_model="or-smart",
            ) as broker:
                # 1. Valid sandbox alias is rewritten to upstream model ID with Bearer header
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(sock_path))
                    payload = json.dumps({"model": "or-smart", "messages": []}).encode()
                    client.sendall(
                        f"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                        + payload
                    )
                    resp = client.recv(65536).decode()
                assert "200 OK" in resp
                assert captured[-1][0] == "Bearer sk-or-secret-123"
                assert captured[-1][1]["model"] == "anthropic/claude-sonnet-4.6"
                assert captured[-1][1]["reasoning_effort"] == "medium"

                # 2. Mismatched sandbox model is rejected with 400
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(sock_path))
                    payload = json.dumps({"model": "anthropic/claude-sonnet-4.6", "messages": []}).encode()
                    client.sendall(
                        f"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                        + payload
                    )
                    resp = client.recv(65536).decode()
                assert "400" in resp

                # 3. Missing env var returns 502 with safe diagnostic (never leaking secret)
                monkeypatch.delenv("TEST_ROUTER_KEY")
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(sock_path))
                    payload = json.dumps({"model": "or-smart", "messages": []}).encode()
                    client.sendall(
                        f"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                        + payload
                    )
                    resp = client.recv(65536).decode()
                assert "502" in resp
                assert any("TEST_ROUTER_KEY" in d for d in broker.diagnostics)

                # 4. Redirect 302 is NOT followed by either relay or request_json
                monkeypatch.setenv("TEST_ROUTER_KEY", "sk-or-secret-123")
                upstream.redirect = True
                count_before = len(captured)
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(sock_path))
                    payload = json.dumps({"model": "or-smart", "messages": []}).encode()
                    client.sendall(
                        f"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                        + payload
                    )
                    resp = client.recv(65536).decode()
                assert "302" in resp
                assert len(captured) == count_before + 1

            profile = ResolvedModel(
                label="or-smart",
                endpoint_name="openrouter",
                endpoint_url=f"http://127.0.0.1:{upstream.server_port}/v1",
                api_key_env="TEST_ROUTER_KEY",
                model="google/gemini-2.5-flash:nitro",
                reasoning_effort="low",
                timeout=5,
            )
            with pytest.raises(ModelHTTPError, match="^HTTP 302$"):
                request_json(profile, [{"role": "user", "content": "hi"}], timeout_limit=5, max_bytes=4096)

            upstream.redirect = False
            result = request_json(profile, [{"role": "user", "content": "hi"}], timeout_limit=5, max_bytes=4096)
            assert result == {"ok": True}
            assert captured[-1][0] == "Bearer sk-or-secret-123"
            assert captured[-1][1]["model"] == "google/gemini-2.5-flash:nitro"
            assert captured[-1][1]["reasoning_effort"] == "low"

            # 5. Non-loopback plain HTTP with api_key_env is refused inline before sending Authorization.
            non_loopback_sock = tmp_path / "remote-http.sock"
            with sandbox._model_socket(
                non_loopback_sock,
                ("http", "192.168.1.50", 8080, "/v1/chat/completions"),
                "remote-model",
                5,
                api_key_env="TEST_ROUTER_KEY",
            ) as remote_broker:
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(non_loopback_sock))
                    payload = json.dumps({"model": "remote-model", "messages": []}).encode()
                    client.sendall(
                        f"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                        + payload
                    )
                    resp = client.recv(65536).decode()
                assert "502" in resp
                assert any("non-loopback plain HTTP" in d for d in remote_broker.diagnostics)
        finally:
            upstream.shutdown()
            thread.join(timeout=3)
