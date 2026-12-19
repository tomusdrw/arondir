"""Narrow request channel between the credential-free dashboard and the worker."""

import asyncio
import fcntl
import json
import socketserver
from contextlib import contextmanager
from threading import Thread

from .autoresearch_store import _ensure_dir
from .config_editor import EditorError

MAX_REQUEST_BYTES = 512 * 1024
_MAX_RESPONSE_BYTES = 12 * 1024 * 1024


def _dispatch(editor, action, body):
    if not isinstance(body, dict):
        raise EditorError(400, "Expected a JSON object.")
    if action == "read":
        return editor.read()
    if action == "save":
        return editor.save(body)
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
            result = _dispatch(self.server.editor, data["action"], data["body"])
            response = [200, result]
        except EditorError as exc:
            response = [exc.status, {"error": str(exc), "line": exc.line}]
        except (ValueError, KeyError, TypeError, RecursionError):
            response = [400, {"error": "Invalid configuration request."}]
        except Exception:
            response = [503, {"error": "Worker configuration unavailable."}]
        self.wfile.write(json.dumps(response, ensure_ascii=False).encode())


@contextmanager
def serve_editor(root, editor):
    directory = _ensure_dir(root / "config-editor")
    path = directory / "worker.sock"
    with (directory / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.is_socket():
            path.unlink()
        with socketserver.UnixStreamServer(str(path), _Handler) as server:
            path.chmod(0o600)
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
