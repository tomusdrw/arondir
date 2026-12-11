"""Run pi --mode rpc with pi-autoresearch inside Arondir's networkless sandbox."""

from __future__ import annotations

import contextlib
import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .autoresearch_store import parse_experiment_log
from .harness import _LAUNCH, Harness, HarnessError, _label, _model_socket

_DEFAULT_PI_BIN = Path("/opt/pi/bin/pi")
_DEFAULT_EXTENSION_PATH = Path("/opt/pi/pi-autoresearch")
_MAX_LINE_BYTES = 16 * 1024 * 1024
_MAX_STDERR_BYTES = 64 * 1024
_UI_DIALOG_METHODS = frozenset({"select", "confirm", "input", "editor"})


@dataclass
class PiRunResult:
    """Outcome of a single sandboxed pi-autoresearch execution."""

    stop_reason: str
    exit_status: int | None
    best_commit: str | None
    log: dict
    error_detail: str = ""


def _check_tree(path: Path, label: str) -> None:
    """Reject special files/sockets in a file or directory tree mounted into bwrap."""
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
            entry_mode = (Path(directory) / entry).lstat().st_mode
            if not (stat.S_ISDIR(entry_mode) or stat.S_ISREG(entry_mode) or stat.S_ISLNK(entry_mode)):
                raise HarnessError(f"{label} contains a special file")


def _uses_node_shebang(path: Path) -> bool:
    """Return True if path begins with a #! shebang that invokes node."""
    try:
        with path.open("rb") as fh:
            head = fh.readline(256)
    except OSError:
        return False
    if not head.startswith(b"#!"):
        return False
    line = head[2:].decode("utf-8", errors="replace").strip()
    parts = line.split()
    if not parts:
        return False
    interp = Path(parts[0]).name
    if interp == "node":
        return True
    if interp == "env":
        for token in parts[1:]:
            if token.startswith("-") or "=" in token:
                continue
            return Path(token).name == "node"
    return False


def _resolve_sandbox_node(sandbox_pi: str, opt_pi_root: Path | None) -> str | None:
    """Return a co-located sandbox node path when sandbox_pi is a node-shebang script."""
    sandbox_pi_path = Path(sandbox_pi)
    if opt_pi_root is not None and sandbox_pi_path.is_relative_to(Path("/opt/pi")):
        host_pi = opt_pi_root / sandbox_pi_path.relative_to("/opt/pi")
        host_node = opt_pi_root / "bin" / "node"
        allowed_root = opt_pi_root
        sandbox_node = "/opt/pi/bin/node"
    elif opt_pi_root is None and sandbox_pi_path.is_relative_to(Path("/usr")):
        host_pi = sandbox_pi_path
        host_node = sandbox_pi_path.parent / "node"
        allowed_root = Path("/usr")
        sandbox_node = str(host_node)
    else:
        return None
    try:
        pi_target = host_pi.resolve(strict=True)
        node_target = host_node.resolve(strict=True)
    except OSError:
        return None
    if not _uses_node_shebang(pi_target):
        return None
    if (
        not node_target.is_relative_to(allowed_root)
        or not stat.S_ISREG(node_target.lstat().st_mode)
        or not os.access(node_target, os.X_OK)
    ):
        return None
    return sandbox_node


def _extract_pi_usage(message: dict) -> dict[str, int]:
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return {}
    mapping = (
        ("input", "input"),
        ("output", "output"),
        ("cacheRead", "cache_read"),
        ("cacheWrite", "cache_write"),
        ("totalTokens", "total_tokens"),
    )
    out: dict[str, int] = {}
    for src_key, dst_key in mapping:
        val = usage.get(src_key)
        if type(val) is int and val >= 0:
            out[dst_key] = val
    return out


class PiHarness:
    """Manage disposable sandbox setup, RPC driving, live tailing, and shutdown for pi."""

    def __init__(
        self,
        config: dict,
        harness: Harness,
        emit: Callable,
        *,
        clock: Callable[[], float] = time.monotonic,
        poll_interval: float = 2.0,
        grace_seconds: float = 30.0,
    ) -> None:
        self.config = config
        self.harness = harness
        self.emit = emit
        self._clock = clock
        self._poll_interval = max(0.01, float(poll_interval))
        self._grace_seconds = max(0.05, float(grace_seconds))

    def _autoresearch_config(self) -> dict:
        ar = self.config.get("autoresearch") or {}
        return ar if isinstance(ar, dict) else {}

    def _resolve_pi_bin(self, resolved_checkout: Path) -> tuple[list[str], str, str | None, Path | None]:
        ar_cfg = self._autoresearch_config()
        configured = ar_cfg.get("pi_bin")
        if configured:
            pi_path = Path(configured).expanduser().absolute()
            if not pi_path.exists():
                raise HarnessError(f"Configured pi binary not found: {configured}")
        elif _DEFAULT_PI_BIN.exists():
            pi_path = _DEFAULT_PI_BIN.absolute()
        else:
            found = shutil.which("pi")
            if not found:
                raise HarnessError("pi binary must be installed for autoresearch jobs")
            pi_path = Path(found).expanduser().absolute()

        try:
            pi_resolved = pi_path.resolve(strict=True)
        except OSError as exc:
            raise HarnessError(f"pi binary is not accessible: {pi_path}") from exc
        if not stat.S_ISREG(pi_resolved.lstat().st_mode) or not os.access(pi_resolved, os.X_OK):
            raise HarnessError(f"pi binary is not an executable regular file: {pi_path}")

        opt_pi = Path("/opt/pi")
        if (
            opt_pi.exists()
            and not opt_pi.is_symlink()
            and opt_pi.is_dir()
            and pi_path.is_relative_to(opt_pi)
            and (pi_resolved.is_relative_to(opt_pi) or pi_resolved.is_relative_to(Path("/usr")))
        ):
            _check_tree(opt_pi, "pi runtime")
            return ["--ro-bind", str(opt_pi), "/opt/pi"], str(pi_path), "/opt/pi/bin", opt_pi.resolve()

        usr = Path("/usr")
        if pi_path.is_relative_to(usr) and pi_resolved.is_relative_to(usr):
            parent = str(pi_path.parent)
            extra_bin = parent if parent not in {"/usr/bin", "/bin"} else None
            return [], str(pi_path), extra_bin, None

        home_resolved = Path.home().resolve()
        local_dir = home_resolved / ".local"
        excluded_bundle_roots = {
            Path("/"),
            home_resolved,
            local_dir,
            *home_resolved.parents,
            *(
                p.resolve()
                for p in (Path("/tmp"), Path("/var"), Path("/etc"), Path("/opt"), Path("/usr"), Path("/usr/local"), local_dir)
                if p.exists()
            ),
        }

        for candidate in (pi_path, pi_resolved):
            if candidate.parent.name != "bin":
                continue
            bundle_root = candidate.parent.parent
            try:
                bundle_resolved = bundle_root.resolve(strict=True)
            except OSError as exc:
                raise HarnessError("Invalid pi runtime directory") from exc
            is_bundle = (
                (bundle_root / "lib").is_dir()
                or (bundle_root / "bin" / "node").exists()
                or pi_resolved != candidate
            )
            if (
                is_bundle
                and bundle_resolved not in excluded_bundle_roots
                and not resolved_checkout.is_relative_to(bundle_resolved)
                and pi_resolved.is_relative_to(bundle_resolved)
            ):
                _check_tree(bundle_resolved, "pi runtime")
                return (
                    ["--ro-bind", str(bundle_resolved), "/opt/pi"],
                    f"/opt/pi/bin/{candidate.name}",
                    "/opt/pi/bin",
                    bundle_resolved,
                )

        return ["--ro-bind", str(pi_resolved), "/opt/pi/bin/pi"], "/opt/pi/bin/pi", "/opt/pi/bin", None

    def _resolve_extension_path(self, opt_pi_bound_root: Path | None) -> tuple[list[str], str]:
        ar_cfg = self._autoresearch_config()
        configured = ar_cfg.get("extension_path")
        if configured:
            ext_path = Path(configured).expanduser().absolute()
        elif _DEFAULT_EXTENSION_PATH.exists():
            ext_path = _DEFAULT_EXTENSION_PATH
        else:
            raise HarnessError("pi-autoresearch extension must be installed for autoresearch jobs")

        if not ext_path.exists():
            raise HarnessError(f"pi-autoresearch extension not found: {ext_path}")
        try:
            ext_resolved = ext_path.resolve(strict=True)
        except OSError as exc:
            raise HarnessError(f"pi-autoresearch extension is not accessible: {ext_path}") from exc
        _check_tree(ext_resolved, "pi-autoresearch extension")

        if opt_pi_bound_root is not None and ext_resolved.is_relative_to(opt_pi_bound_root):
            return [], "/opt/pi/" + str(ext_resolved.relative_to(opt_pi_bound_root))
        if ext_resolved.is_relative_to(Path("/usr")):
            return [], str(ext_resolved)
        return ["--ro-bind", str(ext_resolved), "/opt/pi-autoresearch"], "/opt/pi-autoresearch"

    @staticmethod
    def _seed_workspace(checkout: Path, max_iterations: int) -> None:
        git_dir = checkout / ".git"
        if git_dir.is_symlink() or not git_dir.is_dir():
            raise HarnessError("Autoresearch checkout requires a local .git directory")

        info_dir = git_dir / "info"
        if info_dir.is_symlink():
            raise HarnessError("The checkout has a symbolic link at .git/info")
        info_dir.mkdir(mode=0o700, exist_ok=True)
        exclude = info_dir / "exclude"
        if exclude.is_symlink():
            raise HarnessError("The checkout has a symbolic link at .git/info/exclude")
        existing_exclude = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if ".auto/" not in existing_exclude.splitlines():
            prefix = "" if not existing_exclude or existing_exclude.endswith("\n") else "\n"
            exclude.write_text(existing_exclude + prefix + ".auto/\n", encoding="utf-8")

        auto_dir = checkout / ".auto"
        if auto_dir.is_symlink():
            raise HarnessError("The checkout has a symbolic link at .auto")
        auto_dir.mkdir(mode=0o700, exist_ok=True)
        config_path = auto_dir / "config.json"
        if config_path.is_symlink():
            raise HarnessError("The checkout has a symbolic link at .auto/config.json")
        existing_cfg: dict = {}
        if config_path.exists():
            try:
                loaded = json.loads(config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing_cfg = loaded
            except ValueError:
                existing_cfg = {}
        existing_cfg["maxIterations"] = int(max_iterations)
        config_path.write_text(json.dumps(existing_cfg, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _log_signature(checkout: Path) -> tuple[str, int, int] | None:
        auto_dir = checkout / ".auto"
        if auto_dir.is_symlink():
            raise HarnessError("Refusing symbolic link at .auto")
        if auto_dir.exists() and not auto_dir.is_dir():
            raise HarnessError("Expected directory at .auto")
        for candidate in (auto_dir / "log.jsonl", checkout / "autoresearch.jsonl"):
            if candidate.is_symlink():
                raise HarnessError(f"Refusing symbolic link at experiment log: {candidate.name}")
            if candidate.is_file():
                st = candidate.stat(follow_symlinks=False)
                return (str(candidate), st.st_mtime_ns, st.st_size)
        return None

    @staticmethod
    def _parse_log(checkout: Path, *, default_direction: str | None = None) -> dict:
        try:
            return parse_experiment_log(checkout, default_direction=default_direction)
        except ValueError as exc:
            raise HarnessError(str(exc)) from exc

    def _poll_progress(
        self,
        checkout: Path,
        last_sig: tuple[str, int, int] | None,
        on_progress: Callable[[dict], None] | None,
        *,
        default_direction: str | None = None,
    ) -> tuple[tuple[str, int, int] | None, dict | None]:
        sig = self._log_signature(checkout)
        if sig is None or sig == last_sig:
            return last_sig, None
        parsed = self._parse_log(checkout, default_direction=default_direction)
        if on_progress is not None:
            on_progress(parsed)
        return sig, parsed

    @staticmethod
    def _send_rpc(process: subprocess.Popen, payload: dict) -> bool:
        if process.stdin is None or process.stdin.closed:
            return False
        try:
            process.stdin.write(json.dumps(payload).encode("utf-8") + b"\n")
            process.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    @staticmethod
    def _close_stdin(process: subprocess.Popen) -> None:
        if process.stdin is not None and not process.stdin.closed:
            with contextlib.suppress(BrokenPipeError, OSError, ValueError):
                process.stdin.close()

    def _handle_rpc_line(self, raw_line: bytes, process: subprocess.Popen, state: dict) -> None:
        try:
            record = json.loads(raw_line.decode("utf-8", errors="replace"))
        except ValueError:
            self.emit("pi_event", stage="autoresearch", kind="malformed")
            return
        if not isinstance(record, dict):
            self.emit("pi_event", stage="autoresearch", kind="malformed")
            return

        raw_type = record.get("type")
        if raw_type in {"message_update", "tool_execution_update", "bash_execution_update"}:
            return

        kind = _label(raw_type)
        fields: dict[str, object] = {"kind": kind}

        if raw_type == "response":
            fields["command"] = _label(record.get("command"))
            success = bool(record.get("success"))
            fields["success"] = success
            if not success and record.get("command") == "prompt":
                state["prompt_failed"] = True
                state["error_detail"] = "Pi rejected the autoresearch prompt"
                self._close_stdin(process)
        elif raw_type == "tool_execution_start":
            fields["tool"] = _label(record.get("toolName"))
        elif raw_type == "tool_execution_end":
            fields["tool"] = _label(record.get("toolName"))
            fields["is_error"] = bool(record.get("isError"))
            duration = record.get("durationMs")
            if isinstance(duration, (int, float)) and not isinstance(duration, bool) and 0 <= duration <= 86400000:
                fields["duration_ms"] = int(duration)
        elif raw_type == "message_end":
            message = record.get("message")
            if isinstance(message, dict):
                role = message.get("role")
                fields["role"] = _label(role)
                if "stopReason" in message:
                    stop_reason_val = message.get("stopReason")
                    fields["stop_reason"] = _label(stop_reason_val)
                    if role == "assistant":
                        state["last_assistant_stop_reason"] = stop_reason_val
                if usage := _extract_pi_usage(message):
                    fields["usage"] = usage
        elif raw_type == "turn_end":
            results = record.get("toolResults")
            if isinstance(results, list):
                fields["tool_result_count"] = len(results)
        elif raw_type == "agent_end":
            if isinstance(record.get("willRetry"), bool):
                fields["will_retry"] = record["willRetry"]
        elif raw_type == "agent_settled":
            aborted = bool(record.get("aborted"))
            fields["aborted"] = aborted
            if aborted and state["stop_reason"] is None:
                state["unexpected_abort"] = True
            self._close_stdin(process)
        elif raw_type == "auto_retry_start":
            state["retry_failed"] = False
            if type(record.get("attempt")) is int:
                fields["attempt"] = record["attempt"]
            if type(record.get("maxAttempts")) is int:
                fields["max_attempts"] = record["maxAttempts"]
        elif raw_type == "auto_retry_end":
            if type(record.get("attempt")) is int:
                fields["attempt"] = record["attempt"]
            if isinstance(record.get("success"), bool):
                fields["success"] = record["success"]
                state["retry_failed"] = not record["success"]
        elif raw_type == "extension_error":
            fields["extension_event"] = _label(record.get("event"))
            state["extension_errored"] = True
            state["error_detail"] = f"Extension error during {fields['extension_event']}"
        elif raw_type == "extension_ui_request":
            method = record.get("method")
            fields["method"] = _label(method)
            if method in _UI_DIALOG_METHODS and "id" in record and not state["stopping"]:
                self._send_rpc(
                    process,
                    {"type": "extension_ui_response", "id": record["id"], "cancelled": True},
                )

        self.emit("pi_event", stage="autoresearch", **fields)

    def _resolve_sandbox_inputs(self, resolved_checkout: Path, runtime: Path | None) -> dict:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise HarnessError("Bubblewrap must be installed for sandboxed execution")
        pi_mounts, sandbox_pi, extra_bin, opt_pi_root = self._resolve_pi_bin(resolved_checkout)
        sandbox_node = _resolve_sandbox_node(sandbox_pi, opt_pi_root)
        ext_mounts, sandbox_ext = self._resolve_extension_path(opt_pi_root)
        project_mounts = self.harness._project_mounts(runtime) if runtime is not None else []
        return {
            "bwrap": bwrap,
            "pi_mounts": pi_mounts,
            "sandbox_pi": sandbox_pi,
            "sandbox_node": sandbox_node,
            "extra_bin": extra_bin,
            "ext_mounts": ext_mounts,
            "sandbox_ext": sandbox_ext,
            "project_mounts": project_mounts,
        }

    def _build_sandbox_argv(
        self,
        checkout: Path,
        models_path: Path,
        sock_path: Path,
        runtime: Path | None,
        resolved_inputs: dict,
    ) -> list[str]:
        bwrap = resolved_inputs["bwrap"]
        pi_mounts = resolved_inputs["pi_mounts"]
        sandbox_pi = resolved_inputs["sandbox_pi"]
        sandbox_node = resolved_inputs.get("sandbox_node")
        extra_bin = resolved_inputs["extra_bin"]
        ext_mounts = resolved_inputs["ext_mounts"]
        sandbox_ext = resolved_inputs["sandbox_ext"]
        project_mounts = resolved_inputs["project_mounts"]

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
            "/home/sandbox/.pi",
            "--dir",
            "/home/sandbox/.pi/agent",
            "--dir",
            "/etc",
            "--bind",
            str(checkout),
            "/workspace",
            "--chdir",
            "/workspace",
            "--setenv",
            "HOME",
            "/home/sandbox",
            "--setenv",
            "PI_CODING_AGENT_DIR",
            "/home/sandbox/.pi/agent",
            "--setenv",
            "LANG",
            "C.UTF-8",
            "--setenv",
            "CI",
            "true",
            "--setenv",
            "PI_OFFLINE",
            "1",
            "--setenv",
            "PI_SKIP_VERSION_CHECK",
            "1",
        ]
        toolchain_paths: list[str] = []
        for name, source in self.harness.toolchains:
            destination = f"/toolchain/{name}"
            toolchain_paths.append(f"{destination}/bin")
            sandbox.extend(("--ro-bind", str(source), destination))
        for sys_path in ("/bin", "/sbin", "/lib", "/lib64"):
            p = Path(sys_path)
            if p.exists():
                if p.is_symlink():
                    sandbox.extend(("--symlink", os.readlink(p), sys_path))
                else:
                    sandbox.extend(("--ro-bind", sys_path, sys_path))

        mounts = [
            "--ro-bind",
            str(models_path),
            "/home/sandbox/.pi/agent/models.json",
            "--ro-bind",
            str(sock_path),
            "/model/socket",
            *pi_mounts,
            *ext_mounts,
            *project_mounts,
        ]
        path_parts: list[str] = []
        if runtime is not None:
            path_parts.append("/project-runtime/bin")
        if extra_bin and extra_bin not in path_parts:
            path_parts.append(extra_bin)
        path_parts.extend([*toolchain_paths, "/usr/bin", "/bin"])
        mounts.extend(("--setenv", "PATH", ":".join(path_parts)))

        launch_argv = [sandbox_node, sandbox_pi] if sandbox_node else [sandbox_pi]
        command = [
            "/usr/bin/python3",
            "-I",
            "-c",
            _LAUNCH,
            *launch_argv,
            "--mode",
            "rpc",
            "--no-session",
            "--no-approve",
            "--provider",
            "arondir",
            "--model",
            self.harness.model,
            "-e",
            sandbox_ext,
        ]
        return [*sandbox, *mounts, "--", *command]

    def _consume_stdout(
        self,
        chunk: bytes,
        stdout_buf: bytearray,
        process: subprocess.Popen,
        state: dict,
    ) -> bool:
        stdout_buf.extend(chunk)
        while True:
            nl = stdout_buf.find(b"\n")
            if nl < 0:
                break
            raw_line = bytes(stdout_buf[:nl]).rstrip(b"\r")
            del stdout_buf[: nl + 1]
            if raw_line:
                self._handle_rpc_line(raw_line, process, state)
        if len(stdout_buf) > _MAX_LINE_BYTES:
            state["prompt_failed"] = True
            state["error_detail"] = "Pi RPC output line exceeded 16 MiB limit"
            self._close_stdin(process)
            state["killed"] = True
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            return False
        return True

    def _drive_process(
        self,
        process: subprocess.Popen,
        resolved_checkout: Path,
        prompt: str,
        deadline: float,
        effective_grace: float,
        on_progress: Callable[[dict], None] | None,
        is_cancelled: Callable[[], bool] | None,
        state: dict,
        *,
        default_direction: str | None = None,
    ) -> tuple[int | None, bytes, tuple[str, int, int] | None]:
        assert process.stdout is not None and process.stderr is not None
        last_sig: tuple[str, int, int] | None = None
        stderr_buf = bytearray()
        stdout_buf = bytearray()
        status: int | None = None

        try:
            self._send_rpc(
                process,
                {"id": "prompt-1", "type": "prompt", "message": f"/autoresearch {prompt.strip()}"},
            )

            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                selector.register(process.stderr, selectors.EVENT_READ)

                while selector.get_map():
                    now = self._clock()
                    if not state["stopping"]:
                        reason = (
                            "cancelled"
                            if (is_cancelled is not None and is_cancelled())
                            else ("timeout" if now >= deadline else None)
                        )
                        if reason is not None:
                            state["stop_reason"] = reason
                            state["stopping"] = True
                            state["grace_deadline"] = now + effective_grace
                            self._send_rpc(process, {"id": "abort-1", "type": "abort"})
                            self._close_stdin(process)

                    if state["stopping"] and now >= state["grace_deadline"]:
                        state["killed"] = True
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                        break

                    limit_at = state["grace_deadline"] if state["stopping"] else deadline
                    wait_for = min(self._poll_interval, max(0.0, limit_at - now))
                    oversized = False
                    for key, _ in selector.select(wait_for):
                        chunk = os.read(key.fd, 8192)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        if key.fileobj is process.stdout:
                            if not self._consume_stdout(chunk, stdout_buf, process, state):
                                oversized = True
                                break
                        else:
                            stderr_buf.extend(chunk)
                            if len(stderr_buf) > _MAX_STDERR_BYTES:
                                del stderr_buf[:-_MAX_STDERR_BYTES]
                    if oversized:
                        break
                    last_sig, _ = self._poll_progress(
                        resolved_checkout, last_sig, on_progress, default_direction=default_direction
                    )

            if stdout_buf and len(stdout_buf) <= _MAX_LINE_BYTES and not state.get("killed"):
                raw_tail = bytes(stdout_buf).rstrip(b"\r")
                if raw_tail:
                    self._handle_rpc_line(raw_tail, process, state)

            self._close_stdin(process)
            wait_timeout = max(0.1, (state["grace_deadline"] or deadline) - self._clock())
            try:
                status = process.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                state["killed"] = True
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                status = process.wait()
        finally:
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                    status = process.wait()
        return status, bytes(stderr_buf), last_sig

    def run(
        self,
        checkout: Path,
        prompt: str,
        *,
        max_iterations: int,
        max_minutes: int,
        runtime: Path | None = None,
        on_progress: Callable[[dict], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        deadline_seconds: float | None = None,
        grace_seconds: float | None = None,
        default_direction: str | None = None,
    ) -> PiRunResult:
        """Run pi --mode rpc with pi-autoresearch inside an isolated bwrap sandbox."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise HarnessError("Autoresearch prompt must be a non-empty string")
        checkout_path = Path(checkout)
        if checkout_path.is_symlink():
            raise HarnessError("Autoresearch checkout must not be a symbolic link")
        resolved_checkout = checkout_path.resolve(strict=True)

        effective_deadline = float(deadline_seconds) if deadline_seconds is not None else float(max_minutes) * 60.0
        if effective_deadline <= 0:
            raise HarnessError("Autoresearch deadline must be positive")
        effective_grace = max(0.05, float(grace_seconds)) if grace_seconds is not None else self._grace_seconds

        resolved_inputs = self._resolve_sandbox_inputs(resolved_checkout, runtime)
        self._seed_workspace(resolved_checkout, max_iterations)

        if is_cancelled is not None and is_cancelled():
            log = self._parse_log(resolved_checkout, default_direction=default_direction)
            return PiRunResult(
                stop_reason="cancelled",
                exit_status=None,
                best_commit=log["best_commit"],
                log=log,
            )

        models_payload = {
            "providers": {
                "arondir": {
                    "baseUrl": "http://127.0.0.1:18491/v1",
                    "api": "openai-completions",
                    "apiKey": "arondir-local",
                    "models": [{"id": self.harness.model, "name": self.harness.model}],
                }
            }
        }

        with tempfile.TemporaryDirectory(prefix="arondir-pi-", dir="/tmp") as directory:
            private = Path(directory)
            models_path = private / "models.json"
            models_path.write_text(json.dumps(models_payload), encoding="utf-8")
            sock_path = private / "model.sock"

            argv = self._build_sandbox_argv(resolved_checkout, models_path, sock_path, runtime, resolved_inputs)

            with _model_socket(sock_path, self.harness.endpoint, self.harness.model, effective_deadline) as broker:
                self.emit("sandbox_started", stage="autoresearch")
                start = self._clock()
                deadline = start + effective_deadline
                state: dict = {
                    "stop_reason": None,
                    "stopping": False,
                    "grace_deadline": None,
                    "prompt_failed": False,
                    "unexpected_abort": False,
                    "extension_errored": False,
                    "last_assistant_stop_reason": None,
                    "retry_failed": False,
                    "killed": False,
                    "error_detail": "",
                }
                finished_status: object = "error"
                try:
                    with subprocess.Popen(
                        argv,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        start_new_session=True,
                        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                    ) as process:
                        status, stderr_bytes, last_sig = self._drive_process(
                            process,
                            resolved_checkout,
                            prompt,
                            deadline,
                            effective_grace,
                            on_progress,
                            is_cancelled,
                            state,
                            default_direction=default_direction,
                        )
                    finished_status = state["stop_reason"] or status
                finally:
                    for detail in dict.fromkeys(broker.diagnostics.copy()):
                        self.emit("model_endpoint_error", stage="autoresearch", detail=detail)
                    duration_ms = int((self._clock() - start) * 1000)
                    self.emit("sandbox_finished", stage="autoresearch", status=finished_status, duration_ms=duration_ms)

        _, polled = self._poll_progress(
            resolved_checkout, last_sig, on_progress, default_direction=default_direction
        )
        final_log = polled if polled is not None else self._parse_log(
            resolved_checkout, default_direction=default_direction
        )

        if state["stop_reason"] == "cancelled":
            return PiRunResult(
                stop_reason="cancelled",
                exit_status=status,
                best_commit=final_log["best_commit"],
                log=final_log,
            )
        if state["stop_reason"] == "timeout":
            return PiRunResult(
                stop_reason="timeout",
                exit_status=status,
                best_commit=final_log["best_commit"],
                log=final_log,
                error_detail="Autoresearch run exceeded its max_minutes budget",
            )

        max_reached = max_iterations > 0 and len(final_log["experiments"]) >= max_iterations
        unexpected_abort = state["unexpected_abort"] and not max_reached
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        has_provider_failure = (
            state["last_assistant_stop_reason"] == "error"
            or state["retry_failed"]
            or (bool(broker.diagnostics) and final_log["kept_count"] == 0)
        )
        if (
            state["prompt_failed"]
            or unexpected_abort
            or state["extension_errored"]
            or bool(state["error_detail"])
            or has_provider_failure
            or status != 0
        ):
            parts = []
            if state["error_detail"]:
                parts.append(state["error_detail"])
            elif unexpected_abort:
                parts.append("Pi aborted unexpectedly")
            elif state["retry_failed"]:
                parts.append("Pi model retry failed")
            elif state["last_assistant_stop_reason"] == "error":
                parts.append("Pi model turn ended with error")
            elif status != 0:
                parts.append(f"Sandbox autoresearch exited with status {status}")
            elif broker.diagnostics:
                parts.append(broker.diagnostics[-1])
            else:
                parts.append("Pi autoresearch failed")
            if broker.diagnostics and broker.diagnostics[-1] not in parts:
                parts.append(broker.diagnostics[-1])
            elif stderr_text and not broker.diagnostics:
                parts.append(stderr_text[-1000:])
            return PiRunResult(
                stop_reason="error",
                exit_status=status,
                best_commit=final_log["best_commit"],
                log=final_log,
                error_detail="\n".join(parts),
            )

        stop_reason = "max_iterations" if max_reached else "completed"
        return PiRunResult(
            stop_reason=stop_reason,
            exit_status=status,
            best_commit=final_log["best_commit"],
            log=final_log,
        )
