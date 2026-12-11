"""Run OpenCode and verification in separate Linux sandboxes."""

import contextlib
import http.client
import ipaddress
import json
import os
import re
import selectors
import shutil
import signal
import socketserver
import stat
import subprocess
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

from .discovery import PreparationBlocked, ProjectMetadataError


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


def _endpoint(value):
    try:
        url = urlsplit(value)
        host = url.hostname
        if host == "localhost":
            host = "127.0.0.1"
        if (url.scheme not in {"http", "https"} or not host or "%" in host or
                not ipaddress.ip_address(host).is_loopback or url.username is not None or
                url.query or url.fragment or not re.fullmatch(r"/[A-Za-z0-9._~/-]*", url.path or "/")):
            raise ValueError
        if any(segment in {".", ".."} for segment in url.path.split("/")):
            raise ValueError
        return url.scheme, host, url.port, url.path.rstrip("/") + "/chat/completions"
    except (TypeError, ValueError) as exc:
        raise HarnessError("The model endpoint must be a loopback HTTP OpenAI-compatible base URL") from exc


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
        scheme, host, port, path = self.server.endpoint
        client_type = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        timeout = max(0.01, self.server.deadline - time.monotonic())
        client = client_type(host, port=port, timeout=timeout)
        try:
            payload = json.loads(self.rfile.read(size))
            if (time.monotonic() >= self.server.deadline or not isinstance(payload, dict) or
                    payload.get("model") != self.server.model):
                self.send_error(400)
                return
            client.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
            with client.getresponse() as upstream:
                if upstream.status >= 300:
                    self.server.diagnostics.append(f"Local model endpoint returned HTTP {upstream.status}")
                self.send_response(upstream.status)
                self.send_header("Content-Type", upstream.getheader("Content-Type", "application/json"))
                self.end_headers()
                remaining = 32 * 1024 * 1024
                while remaining and time.monotonic() < self.server.deadline:
                    chunk = upstream.read1(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except ConnectionRefusedError:
            self.server.diagnostics.append("Local model endpoint refused the connection")
        except TimeoutError:
            self.server.diagnostics.append("Local model endpoint request timed out")
        except (OSError, ValueError, http.client.HTTPException):
            self.server.diagnostics.append("Local model endpoint request or response could not be read")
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
def _model_socket(path, endpoint, model, timeout):
    with _ModelSocket(str(path), _ModelRequest) as server:
        server.endpoint = endpoint
        server.model = model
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


def _duration(fields, start, end):
    if type(start) is int and type(end) is int and 0 <= end - start <= 86400000:
        fields["duration_ms"] = end - start


def _usage(part):
    counters = part.get("tokens")
    if not isinstance(counters, dict):
        return {}
    cache = counters.get("cache", {})
    if not isinstance(cache, dict):
        cache = {}
    fields = {key: counters.get(key) for key in ("input", "output", "reasoning")}
    fields.update(cache_read=cache.get("read"), cache_write=cache.get("write"))
    return {key: count for key, count in fields.items() if type(count) is int and count >= 0}


def _error_detail(event):
    error = event.get("error")
    if not isinstance(error, dict):
        return "OpenCode returned an error"
    data = error.get("data")
    if not isinstance(data, dict):
        data = {}
    name = _label(error.get("name"))
    code = data.get("statusCode")
    # Provider error bodies can echo the entire request. Classify the diagnostic
    # instead of reproducing fields containing arbitrary provider text.
    message = str(data.get("message", ""))[:2048].lower()
    problem = next((label for needle, label in (
        ("context length", "context limit exceeded"),
        ("model not found", "model unavailable"),
        ("connection refused", "connection refused"),
        ("timed out", "request timed out"),
        ("failed to connect", "connection failed"),
    ) if needle in message), "")
    details = [name]
    if type(code) is int and 100 <= code <= 599:
        details.append(f"HTTP {code}")
    if problem:
        details.append(problem)
    return f"OpenCode returned an error ({', '.join(details)})"


def _answer(stream, emit):
    texts = []
    reason = None
    step_start = None
    for line in stream.splitlines():
        try:
            event = json.loads(line)
            kind = event["type"]
            if not isinstance(kind, str):
                raise TypeError
            fields = {"kind": _label(kind)}
            part = event.get("part", {})
            if not isinstance(part, dict):
                raise TypeError
            if kind == "error":
                detail = _error_detail(event)
                emit("harness_event", **fields, detail=detail)
                raise HarnessError(detail)
            if kind == "step_start":
                texts = []
                reason = None
                step_start = event.get("timestamp")
            elif kind == "text":
                text = part["text"]
                if not isinstance(text, str):
                    raise TypeError
                texts.append(text)
            elif kind == "step_finish":
                reason = part["reason"]
                fields["reason"] = _label(reason)
                _duration(fields, step_start, event.get("timestamp"))
                if usage := _usage(part):
                    fields["usage"] = usage
            elif kind == "tool_use":
                fields["tool"] = _label(part.get("tool"))
                state = part.get("state")
                if isinstance(state, dict):
                    fields["tool_status"] = _label(state.get("status"))
                    timing = state.get("time")
                    if isinstance(timing, dict):
                        _duration(fields, timing.get("start"), timing.get("end"))
            emit("harness_event", **fields)
        except (ValueError, KeyError, TypeError) as exc:
            raise HarnessError("OpenCode emitted malformed JSON events") from exc
    answer = "\n".join(texts).strip()
    if reason != "stop" or not answer:
        raise HarnessError("OpenCode did not return a complete answer")
    return answer


class Harness:
    def __init__(self, config, emit):
        self.endpoint = _endpoint(config["endpoint"])
        self.model = config["model"]
        self.timeout = config["timeout"]
        self.emit = emit
        self.toolchains = []
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", self.model):
            raise HarnessError("Invalid local model identifier")
        names = config.get("toolchains", [])
        if (not isinstance(names, list) or
                any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name)
                    for name in names) or len(names) != len(set(names))):
            raise HarnessError("Toolchains must be a list of distinct directory names")
        if names:
            depot = Path(config["data_dir"]) / "toolchains"
            if depot.is_symlink():
                raise HarnessError("The toolchain directory must be a real directory under data_dir")
            for name in names:
                root = depot / name
                if root.is_symlink() or not root.is_dir():
                    raise HarnessError(f"Missing prepared toolchain directory {name}")
                self._check_toolchain(root)
                self.toolchains.append((name, root))

    @staticmethod
    def _check_toolchain(root):
        # A read-only mount still permits connections to Unix sockets.
        def unreadable(error):
            raise HarnessError(f"Cannot inspect prepared toolchain {root.name}") from error

        for directory, dirs, files in os.walk(root, onerror=unreadable):
            for entry in (*dirs, *files):
                mode = (Path(directory) / entry).lstat().st_mode
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                    raise HarnessError(f"Prepared toolchain {root.name} contains a special file")

    def ask(self, stage, checkout, prompt, *, runtime: Path | None = None, attachments: Path | None = None):
        opencode = shutil.which("opencode")
        if not opencode:
            raise HarnessError("OpenCode must be installed for model stages")
        permissions = {"*": "deny", "read": "allow", "list": "allow", "glob": "allow",
                       "grep": "allow", "edit": "allow", "write": "allow",
                       "bash": "allow", "shell": "allow",
                       "external_directory": "deny"}
        review = stage in {"review", "reviewing"}
        if review:
            permissions["edit"] = "deny"
            permissions["write"] = "deny"
        project_mounts = self._project_mounts(runtime) if runtime is not None and not review else []
        attachment_mounts = self._attachment_mounts(attachments) if attachments is not None else []
        provider = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Arondir local model",
            "options": {"baseURL": "http://127.0.0.1:18491/v1"},
            "models": {self.model: {"name": self.model}},
        }
        config = {"enabled_providers": ["arondir"], "provider": {"arondir": provider},
                  "permission": permissions, "autoupdate": False, "share": "disabled",
                  "instructions": [], "plugin": [], "lsp": False, "mcp": {}}
        with tempfile.TemporaryDirectory(prefix="arondir-model-", dir="/tmp") as directory:
            private = Path(directory)
            config_path = private / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            prompt_path = private / "assignment.md"
            prompt_path.write_text(prompt, encoding="utf-8")
            sock_path = private / "model.sock"
            with _model_socket(sock_path, self.endpoint, self.model, self.timeout) as broker:
                mounts = [
                    "--ro-bind", str(Path(opencode).resolve()), "/opt/opencode",
                    "--ro-bind", str(config_path), "/model/config.json",
                    "--ro-bind", str(prompt_path), "/model/assignment.md",
                    "--ro-bind", str(sock_path), "/model/socket",
                    "--setenv", "OPENCODE_CONFIG", "/model/config.json",
                    "--setenv", "OPENCODE_CONFIG_PROJECT_DISABLE", "1",
                    "--setenv", "OPENCODE_DISABLE_PROJECT_CONFIG", "1",
                    "--setenv", "OPENCODE_DISABLE_AUTOUPDATE", "1",
                    "--setenv", "OPENCODE_DISABLE_MODELS_FETCH", "1",
                    "--setenv", "OPENCODE_DISABLE_FREE_MODELS", "1",
                    "--setenv", "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS", "1",
                    *project_mounts,
                    *attachment_mounts,
                ]
                command = [
                    "/usr/bin/python3", "-I", "-c", _LAUNCH, "/opt/opencode", "run",
                    "--standalone", "--format", "json", "--model", f"arondir/{self.model}",
                    "--file", "/model/assignment.md", "--",
                    "Read the attached assignment and carry it out in /workspace.",
                ]
                try:
                    output = self._run(stage, checkout, mounts, command, limit=4 * 1024 * 1024,
                                       readonly=review)
                except HarnessError as exc:
                    if broker.diagnostics:
                        raise HarnessError(f"{exc}\n{broker.diagnostics[-1]}") from exc
                    raise
                finally:
                    for detail in dict.fromkeys(broker.diagnostics.copy()):
                        self.emit("model_endpoint_error", stage=stage, detail=detail)
        return _answer(output, lambda event, **fields: self.emit(event, stage=stage, **fields))

    def check(self, checkout, command):
        return self._run("verification", checkout, [], ["/bin/bash", "-c", command], limit=65536)

    def _attachment_mounts(self, attachments: Path) -> list[str]:
        attachments = Path(attachments)
        if attachments.is_symlink() or not attachments.is_dir():
            raise HarnessError("Attachments path must be a real directory")

        def unreadable(error):
            raise HarnessError("Cannot inspect attachments directory") from error

        for directory, dirs, files in os.walk(attachments, onerror=unreadable):
            for entry in (*dirs, *files):
                mode = (Path(directory) / entry).lstat().st_mode
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise HarnessError("Attachments directory must contain only regular files and directories")
        return ["--ro-bind", str(attachments), "/attachments"]

    def _project_mounts(self, runtime):
        for path in (runtime, runtime / "bin", runtime / "store"):
            if path.is_symlink() or not path.is_dir():
                raise PreparationBlocked("Rebuild the prepared runtime with its bin and store directories.")
        try:
            self._check_toolchain(runtime)
        except (HarnessError, OSError):
            raise PreparationBlocked("Rebuild the prepared runtime with regular files and directories.") from None
        for name in ("node", "pnpm"):
            executable = runtime / "bin" / name
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise PreparationBlocked(f"Rebuild the prepared runtime with an executable {name}.")
        paths = [f"{_PROJECT_RUNTIME}/bin", *(f"/toolchain/{name}/bin" for name, _ in self.toolchains),
                 "/usr/bin", "/bin"]
        mounts = ["--ro-bind", str(runtime), _PROJECT_RUNTIME, "--setenv", "PATH", ":".join(paths)]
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

    def project_checks(self, checkout: Path, runtime: Path, commands, on_check):
        mounts = self._project_mounts(runtime)
        with tempfile.TemporaryDirectory(prefix="arondir-verify-", dir="/tmp") as directory:
            workspace = Path(directory) / "workspace"
            try:
                shutil.copytree(checkout, workspace, symlinks=True,
                                ignore=self._verification_copy_filter(checkout), copy_function=shutil.copy)
                node_version = self._run("project_setup", workspace, mounts,
                                         [f"{_PROJECT_RUNTIME}/bin/node", "--version"], limit=65536).strip()
                if not re.fullmatch(r"v\d+\.\d+\.\d+", node_version):
                    raise PreparationBlocked("Rebuild the prepared runtime with a Node release.")
            except (HarnessError, OSError):
                raise PreparationBlocked(
                    "Could not set up sandboxed verification. Check Bubblewrap, the runtime, and workspace permissions."
                ) from None
            mounts.extend(("--setenv", "npm_config_use_node_version", node_version[1:]))
            try:
                self._run(
                    "project_setup", workspace, mounts,
                    [f"{_PROJECT_RUNTIME}/bin/pnpm", "install", "--offline", "--frozen-lockfile",
                     f"--store-dir={_PROJECT_RUNTIME}/store", "--package-import-method=copy",
                     "--side-effects-cache-readonly"],
                    limit=65536,
                )
            except HarnessError as exc:
                # pnpm diagnostics can contain repository text or credentials.
                output = str(exc)
                if "ERR_PNPM_NO_OFFLINE" in output:
                    detail = "Populate the prepared store with the packages and metadata from the candidate lockfile."
                elif any(code in output for code in (
                    "ERR_PNPM_OUTDATED_LOCKFILE", "ERR_PNPM_FROZEN_LOCKFILE", "ERR_PNPM_LOCKFILE",
                )):
                    raise ProjectMetadataError(
                        "Update pnpm-lock.yaml to match the project manifests and pnpm settings."
                    ) from None
                elif output.startswith("Sandbox project_setup exceeded"):
                    detail = "Check the sandbox timeout and output limits."
                else:
                    detail = "Check the candidate lockfile, prepared store, and install scripts."
                raise PreparationBlocked(f"Offline pnpm install failed. {detail}") from None
            except OSError:
                raise PreparationBlocked("Could not start offline pnpm install. Check the sandbox runtime.") from None

            for number, command in enumerate(commands, 1):
                on_check(number, command, lambda command=command: self._run(
                    "verification", workspace, mounts, ["/bin/bash", "-c", command], limit=65536,
                ))

    @staticmethod
    def _verification_copy_filter(checkout):
        root = checkout.resolve(strict=True)

        def ignore(directory, names):
            ignored = {name for name in names if name.lower() in {".git", "node_modules", ".pnpm-store"}}
            for name in set(names) - ignored:
                path = Path(directory) / name
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    try:
                        target = path.resolve()
                    except (OSError, RuntimeError):
                        raise PreparationBlocked("Fix the invalid symlink in the verification checkout.") from None
                    if Path(os.readlink(path)).is_absolute() or not target.is_relative_to(root):
                        raise PreparationBlocked("Use relative symlinks that stay inside the verification checkout.")
                elif not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise PreparationBlocked("Remove the special file from the verification checkout.")
            return ignored

        return ignore

    def _run(self, stage, checkout, mounts, command, *, limit, readonly=False):
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise HarnessError("Bubblewrap must be installed for sandboxed execution")
        checkout = Path(checkout).resolve(strict=True)
        metadata = checkout / ".git"
        if metadata.is_symlink():
            raise HarnessError("The checkout has a symbolic link at .git")
        sandbox = [
            bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--new-session",
            "--clearenv", "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--dir", "/home/sandbox", "--dir", "/etc",
            "--ro-bind" if readonly else "--bind", str(checkout), "/workspace", "--chdir", "/workspace",
            "--setenv", "HOME", "/home/sandbox",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "CI", "true",
        ]
        paths = []
        for name, source in self.toolchains:
            destination = f"/toolchain/{name}"
            paths.append(f"{destination}/bin")
            sandbox.extend(("--ro-bind", str(source), destination))
        sandbox.extend(("--setenv", "PATH", ":".join([*paths, "/usr/bin", "/bin"])))
        for path in ("/bin", "/sbin", "/lib", "/lib64"):
            if Path(path).exists():
                if Path(path).is_symlink():
                    sandbox.extend(("--symlink", os.readlink(path), path))
                else:
                    sandbox.extend(("--ro-bind", path, path))
        if metadata.is_dir():
            sandbox.extend(("--tmpfs", "/workspace/.git", "--remount-ro", "/workspace/.git"))
        elif metadata.is_file():
            sandbox.extend(("--ro-bind", "/dev/null", "/workspace/.git"))
        elif metadata.exists():
            raise HarnessError("Unsupported Git metadata in the checkout")
        self.emit("sandbox_started", stage=stage)
        start = time.monotonic()
        with subprocess.Popen(
            [*sandbox, *mounts, "--", *command], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        ) as process:
            output = {process.stdout: bytearray(), process.stderr: bytearray()}
            try:
                with selectors.DefaultSelector() as selector:
                    for pipe in output:
                        selector.register(pipe, selectors.EVENT_READ)
                    while selector.get_map():
                        remaining = self.timeout - (time.monotonic() - start)
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(command, self.timeout)
                        for key, _ in selector.select(remaining):
                            chunk = os.read(key.fd, 8192)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue
                            buffer = output[key.fileobj]
                            buffer.extend(chunk)
                            if len(buffer) > limit:
                                raise HarnessError(f"Sandbox {stage} exceeded its output limit")
                status = process.wait(timeout=max(0, self.timeout - (time.monotonic() - start)))
            except subprocess.TimeoutExpired as exc:
                self.emit("sandbox_finished", stage=stage, status="timeout",
                          duration_ms=int((time.monotonic() - start) * 1000))
                raise HarnessError(f"Sandbox {stage} exceeded its timeout") from exc
            except HarnessError:
                self.emit("sandbox_finished", stage=stage, status="output_limit",
                          duration_ms=int((time.monotonic() - start) * 1000))
                raise
            finally:
                if process.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
        stdout = output[process.stdout].decode("utf-8", errors="replace")
        stderr = output[process.stderr].decode("utf-8", errors="replace")
        self.emit("sandbox_finished", stage=stage, status=status,
                  duration_ms=int((time.monotonic() - start) * 1000))
        if status:
            message = f"Sandbox {stage} exited with status {status}"
            if stage in {"verification", "project_setup"} or stderr.startswith("bwrap:"):
                message += "\n" + (stderr or stdout)[-4000:]
            raise HarnessError(message)
        return stdout + stderr if stage == "verification" and stderr else stdout
