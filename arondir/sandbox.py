"""Shared Bubblewrap sandbox construction and loopback model relay primitives."""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import os
import re
import socket
import socketserver
import ssl
import stat
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

from .config import DEFAULT_REASONING_EFFORT
from .discovery import PreparationBlocked


class HarnessError(RuntimeError):
    pass


_PROJECT_RUNTIME = "/project-runtime"


# The listener is inside the network namespace. Its only upstream is the
# controller-created Unix socket, which accepts one fixed HTTP operation.
_LAUNCH = """
import os
import socket
import socketserver
import sys

class Relay(socketserver.StreamRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as upstream:
            upstream.connect('/model/socket')
            headers = b''
            size = None
            while True:
                line = self.rfile.readline(65537)
                if not line or len(headers) + len(line) > 65536:
                    return
                headers += line
                if line.lower().startswith(b'content-length:'):
                    size = int(line.split(b':', 1)[1])
                if line == b'\\r\\n':
                    break
            if size is None or not 0 <= size <= 32 * 1024 * 1024:
                return
            upstream.sendall(headers)
            while size:
                data = self.rfile.read(min(size, 65536))
                if not data:
                    return
                upstream.sendall(data)
                size -= len(data)
            while data := upstream.recv(65536):
                self.wfile.write(data)

with socketserver.ThreadingTCPServer(('127.0.0.1', 18491), Relay) as listener:
    if os.fork() == 0:
        listener.serve_forever()
    listener.server_close()
    os.execv(sys.argv[1], sys.argv[1:])
"""


_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")


def _valid_remote_host(host: str) -> bool:
    if not host or len(host) > 253 or "%" in host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host.startswith(".") or host.endswith(".") or ".." in host:
            return False
        # Reject legacy non-dotted/octal/hex IPv4 forms (e.g. 2852039166, 0xa9fea9fe, 0251.0376...).
        try:
            socket.inet_aton(host)
        except OSError:
            pass
        else:
            return False
        labels = host.split(".")
        return all(_HOST_LABEL_RE.fullmatch(label) for label in labels)
    return not (ip.is_unspecified or ip.is_link_local or ip.is_multicast)


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _endpoint(value):
    try:
        url = urlsplit(value)
        host = url.hostname
        if host == "localhost":
            host = "127.0.0.1"
        if (url.scheme not in {"http", "https"} or not host or "%" in host or
                url.username is not None or url.password is not None or
                url.query or url.fragment or not re.fullmatch(r"/[A-Za-z0-9._~/-]*", url.path or "/")):
            raise ValueError
        if any(segment in {".", ".."} for segment in url.path.split("/")):
            raise ValueError
        is_loopback = False
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            pass
        if not is_loopback:
            if url.scheme != "https" or not _valid_remote_host(host):
                raise ValueError
        return url.scheme, host, url.port, url.path.rstrip("/") + "/chat/completions"
    except (TypeError, ValueError) as exc:
        raise HarnessError(
            "Model endpoint must be a loopback HTTP(S) or remote HTTPS OpenAI-compatible base URL"
        ) from exc


def apply_reasoning(payload, effort):
    """Apply the operator's choice even when a sandbox client supplies its own setting."""
    if effort == "default":
        payload.pop("reasoning_effort", None)
    else:
        payload["reasoning_effort"] = effort


class _ModelRequest(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(max(0.01, self.server.deadline - time.monotonic()))
        super().setup()

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        try:
            size = int(self.headers["Content-Length"])
        except (TypeError, ValueError):
            self.send_error(411)
            return
        if not 0 < size <= 32 * 1024 * 1024 or self.headers.get("Transfer-Encoding"):
            self.send_error(413)
            return
        from .models import resolve_api_key

        scheme, host, port, path = self.server.endpoint
        client_type = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        session_remaining = max(0.01, self.server.deadline - time.monotonic())
        req_timeout = (
            session_remaining
            if self.server.request_timeout is None
            else min(session_remaining, max(0.01, float(self.server.request_timeout)))
        )
        req_deadline = time.monotonic() + req_timeout
        client = (
            client_type(host, port=port, timeout=req_timeout, context=ssl.create_default_context())
            if scheme == "https"
            else client_type(host, port=port, timeout=req_timeout)
        )
        try:
            payload = json.loads(self.rfile.read(size))
            if (time.monotonic() >= self.server.deadline or not isinstance(payload, dict) or
                    payload.get("model") != self.server.sandbox_model):
                self.send_error(400)
                return
            try:
                api_key = resolve_api_key(self.server.api_key_env)
            except HarnessError as exc:
                self.server.diagnostics.append(str(exc))
                self.send_error(502)
                return
            if api_key is not None and scheme != "https" and not _is_loopback_host(host):
                self.server.diagnostics.append("Refusing to send an API key over non-loopback plain HTTP")
                self.send_error(502)
                return
            payload["model"] = self.server.model
            apply_reasoning(payload, self.server.reasoning_effort)
            headers = {"Content-Type": "application/json"}
            if api_key is not None:
                headers["Authorization"] = f"Bearer {api_key}"
            client.request("POST", path, json.dumps(payload), headers)
            with client.getresponse() as upstream:
                if upstream.status >= 300:
                    self.server.diagnostics.append(f"Model endpoint returned HTTP {upstream.status}")
                self.send_response(upstream.status)
                self.send_header("Content-Type", upstream.getheader("Content-Type", "application/json"))
                self.end_headers()
                remaining = 32 * 1024 * 1024
                while remaining and time.monotonic() < req_deadline:
                    chunk = upstream.read1(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                if remaining and time.monotonic() >= req_deadline:
                    self.server.diagnostics.append("Model endpoint request timed out")
        except ConnectionRefusedError:
            self.server.diagnostics.append("Model endpoint refused the connection")
        except TimeoutError:
            self.server.diagnostics.append("Model endpoint request timed out")
        except (OSError, ValueError, http.client.HTTPException):
            self.server.diagnostics.append("Model endpoint request or response could not be read")
        finally:
            client.close()


class _ModelSocket(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, *args):
        self.slots = threading.BoundedSemaphore(4)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        pass


@contextlib.contextmanager
def _model_socket(
    path,
    endpoint,
    model,
    timeout,
    *,
    reasoning_effort=DEFAULT_REASONING_EFFORT,
    api_key_env=None,
    sandbox_model=None,
    request_timeout=None,
):
    with _ModelSocket(str(path), _ModelRequest) as server:
        server.endpoint = endpoint
        server.model = model
        server.sandbox_model = sandbox_model or model
        server.api_key_env = api_key_env
        server.reasoning_effort = reasoning_effort
        server.request_timeout = request_timeout
        server.deadline = time.monotonic() + timeout
        server.diagnostics = deque(maxlen=8)
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def _label(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value) else "unknown"


def check_tree(path: Path, label: str) -> None:
    """Reject special files/sockets and unreadable directories in a tree mounted into bwrap."""
    # A read-only mount still permits connections to Unix sockets.
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        raise HarnessError(f"Cannot inspect {label}") from exc
    if stat.S_ISREG(mode):
        return
    if not stat.S_ISDIR(mode):
        raise HarnessError(f"{label} contains a special file")

    def unreadable(error: OSError) -> None:
        raise HarnessError(f"Cannot inspect {label}") from error

    for directory, dirs, files in os.walk(path, onerror=unreadable):
        for entry in (*dirs, *files):
            try:
                entry_mode = (Path(directory) / entry).lstat().st_mode
            except OSError as exc:
                raise HarnessError(f"Cannot inspect {label}") from exc
            if not (stat.S_ISDIR(entry_mode) or stat.S_ISREG(entry_mode) or stat.S_ISLNK(entry_mode)):
                raise HarnessError(f"{label} contains a special file")


def _sandbox_path(paths):
    # The worker image puts its test dependencies under the read-only /usr mount.
    # Operator bundles take precedence, including on source installations.
    return ":".join([*paths, "/usr/local/share/arondir/test-python/bin", "/usr/bin", "/bin"])


def build_base_bwrap(
    bwrap: str,
    checkout: Path,
    toolchains: list[tuple[str, Path]],
    *,
    readonly: bool = False,
    mask_git: bool = True,
) -> tuple[list[str], list[str]]:
    """Build base Bubblewrap arguments and toolchain PATH entries."""
    resolved_checkout = Path(checkout).resolve(strict=True)
    metadata = resolved_checkout / ".git"
    if mask_git and metadata.is_symlink():
        raise HarnessError("The checkout has a symbolic link at .git")
    sandbox = [
        bwrap,
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/home/sandbox",
        "--dir",
        "/etc",
        "--ro-bind" if readonly else "--bind",
        str(resolved_checkout),
        "/workspace",
        "--chdir",
        "/workspace",
        "--setenv",
        "HOME",
        "/home/sandbox",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "CI",
        "true",
    ]
    toolchain_paths: list[str] = []
    for name, source in toolchains:
        destination = f"/toolchain/{name}"
        toolchain_paths.append(f"{destination}/bin")
        sandbox.extend(("--ro-bind", str(source), destination))
    sandbox.extend(("--setenv", "PATH", _sandbox_path(toolchain_paths)))
    for sys_path in ("/bin", "/sbin", "/lib", "/lib64"):
        p = Path(sys_path)
        if p.exists():
            if p.is_symlink():
                sandbox.extend(("--symlink", os.readlink(p), sys_path))
            else:
                sandbox.extend(("--ro-bind", sys_path, sys_path))
    if mask_git:
        if metadata.is_dir():
            sandbox.extend(("--tmpfs", "/workspace/.git", "--remount-ro", "/workspace/.git"))
        elif metadata.is_file():
            sandbox.extend(("--ro-bind", "/dev/null", "/workspace/.git"))
        elif metadata.exists():
            raise HarnessError("Unsupported Git metadata in the checkout")
    return sandbox, toolchain_paths


def project_runtime_mounts(runtime: Path, toolchains: list[tuple[str, Path]]) -> list[str]:
    """Validate a prepared Node/pnpm runtime and build read-only sandbox mount flags."""
    for path in (runtime, runtime / "bin", runtime / "store"):
        if path.is_symlink() or not path.is_dir():
            raise PreparationBlocked("Rebuild the prepared runtime with its bin and store directories.")
    try:
        check_tree(runtime, f"prepared runtime {runtime.name}")
    except (HarnessError, OSError):
        raise PreparationBlocked("Rebuild the prepared runtime with regular files and directories.") from None
    for name in ("node", "pnpm"):
        executable = runtime / "bin" / name
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise PreparationBlocked(f"Rebuild the prepared runtime with an executable {name}.")
    paths = [
        f"{_PROJECT_RUNTIME}/bin",
        *(f"/toolchain/{name}/bin" for name, _ in toolchains),
    ]
    mounts = ["--ro-bind", str(runtime), _PROJECT_RUNTIME, "--setenv", "PATH", _sandbox_path(paths)]
    for name, value in {
        "npm_config_manage_package_manager_versions": "false",
        "npm_config_pm_on_fail": "error",
        "pnpm_config_pm_on_fail": "error",
        "pnpm_config_runtime_on_fail": "error",
        "npm_config_offline": "true",
        "npm_config_store_dir": f"{_PROJECT_RUNTIME}/store",
        "pnpm_config_store_dir": f"{_PROJECT_RUNTIME}/store",
        "npm_config_side_effects_cache_readonly": "true",
        "COREPACK_ENABLE_NETWORK": "0",
    }.items():
        mounts.extend(("--setenv", name, value))
    return mounts
