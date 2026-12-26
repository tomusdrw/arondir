"""Narrow request channel between the credential-free dashboard and the worker."""

import asyncio
import fcntl
import json
import os
import socketserver
from contextlib import contextmanager
from threading import BoundedSemaphore, Thread

from .autoresearch_store import _ensure_dir
from .config_editor import EditorError, StaleRevision

MAX_REQUEST_BYTES = 512 * 1024
_MAX_RESPONSE_BYTES = 12 * 1024 * 1024


def _dispatch(editor, action, body):
    if not isinstance(body, dict):
        raise EditorError(400, "Expected a JSON object.")
    if action == "read":
        return editor.read()
    if action == "cached":
        return editor.cached()
    if action in ("save", "save_apply"):
        try:
            return editor.save(body, apply=action == "save_apply")
        except StaleRevision as exc:
            if action == "save_apply":
                # The write lock has been released. Only the interactive editor starts a merge.
                try:
                    editor.chat.remember(exc.latest)
                    exc.turn = editor.chat.submit(editor, body, merge_target=exc.latest)["submitted"]
                except EditorError as error:
                    raise EditorError(409, f"{exc} {error}") from None
            raise
    if action == "apply":
        return editor.apply(body)
    if action == "status":
        return editor.status()
    if action == "inspect":
        return editor.inspect(body)
    if action == "conversation":
        before = body.get("before", 0)
        if type(before) is not int or not 0 <= before < 2**63:
            raise EditorError(400, "Invalid conversation cursor.")
        return editor.chat.read(known=body.get("known", ""), before=before)
    if action == "message":
        return editor.chat.submit(editor, body)
    raise EditorError(404, "Unknown configuration action.")


class _Handler(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        try:
            raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            if len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
                raise EditorError(413, "Configuration request too large.")
            data = json.loads(raw)
            result = self.server.dispatch(data["action"], data["body"])
            response = [200, result]
        except StaleRevision as exc:
            response = [exc.status, {"error": str(exc), "code": "stale_revision", "revision": exc.latest["revision"]}]
            if exc.turn:
                response[1]["turn"] = exc.turn
        except EditorError as exc:
            response = [exc.status, {"error": str(exc), "line": exc.line}]
        except (ValueError, KeyError, TypeError, RecursionError):
            response = [400, {"error": "Invalid configuration request."}]
        except Exception:
            response = [503, {"error": "Worker configuration unavailable."}]
        try:
            self.wfile.write(json.dumps(response, ensure_ascii=False).encode())
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # A disconnected dashboard can recover a completed save by revision.
            pass


class _EditorServer(socketserver.ThreadingUnixStreamServer):
    """Keep status and chat responsive while Git is busy. Drain active handlers on close."""

    def server_bind(self):
        # Bind before starting the serving thread. Unix socket permissions apply at connect time.
        self.slots = BoundedSemaphore(12)
        # One writer can wait for the active writer without tying up the read and chat handlers.
        self.writers = BoundedSemaphore(2)
        previous = os.umask(0o177)
        try:
            super().server_bind()
        finally:
            os.umask(previous)

    def dispatch(self, action, body):
        if action not in ("save", "save_apply", "apply"):
            return _dispatch(self.editor, action, body)
        if not self.writers.acquire(blocking=False):
            raise EditorError(503, "A configuration change is already queued. Retry in a few seconds.")
        try:
            return _dispatch(self.editor, action, body)
        finally:
            self.writers.release()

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


@contextmanager
def serve_editor(root, editor):
    directory = _ensure_dir(root / "config-editor")
    path = directory / "worker.sock"
    with (directory / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.is_socket():
            path.unlink()
        with _EditorServer(str(path), _Handler) as server:
            server.editor = editor
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join()
                path.unlink(missing_ok=True)


async def request_editor(path, action, body):
    """One bounded JSON request per connection. Never proxy arbitrary URLs or file paths."""
    raw = json.dumps({"action": action, "body": body}, ensure_ascii=False).encode() + b"\n"
    if len(raw) > MAX_REQUEST_BYTES:
        return 413, {"error": "Configuration request too large."}
    try:
        async with asyncio.timeout(45):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                writer.write(raw)
                await writer.drain()
                data = bytearray()
                while chunk := await reader.read(65536):
                    data.extend(chunk)
                    if len(data) > _MAX_RESPONSE_BYTES:
                        raise ValueError
                return json.loads(data)
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, ValueError, RecursionError):
        return 503, {"error": "Cannot reach the configuration worker. Retry when it is running."}
