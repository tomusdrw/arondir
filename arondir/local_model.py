"""Bounded JSON replies for the worker's tool-free drafting assistants."""

import http.client
import json
import time

from .sandbox import _endpoint


class ModelHTTPError(Exception):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"HTTP {status}")


def request_json(
    active: dict, messages: list[dict], *, timeout_limit: int, max_bytes: int, reasoning_effort: str | None = None,
) -> dict:
    """Use only the active loopback endpoint. Never forward credentials or follow redirects."""
    scheme, host, port, path = _endpoint(active["endpoint"])
    connection = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    timeout = min(active["timeout"], timeout_limit)
    deadline = time.monotonic() + timeout
    client = connection(host, port=port, timeout=timeout)
    payload = {"model": active["model"], "messages": messages, "stream": False}
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    try:
        client.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
        with client.getresponse() as response:
            if response.status != 200:
                raise ModelHTTPError(response.status)
            raw = bytearray()
            while chunk := response.read1(min(65536, max_bytes + 1 - len(raw))):
                raw.extend(chunk)
                if len(raw) > max_bytes:
                    raise ValueError("Model response too large")
                if time.monotonic() >= deadline:
                    raise TimeoutError
    finally:
        client.close()

    choice = json.loads(raw)["choices"][0]
    if choice.get("finish_reason") not in (None, "stop"):
        raise ValueError("Incomplete response")
    content = choice["message"]["content"].strip()
    if content.startswith(("```json\n", "```\n")) and content.endswith("```"):
        content = content.partition("\n")[2][:-3]
    answer = json.loads(content)
    if not isinstance(answer, dict):
        raise ValueError("Expected a JSON object")
    return answer
