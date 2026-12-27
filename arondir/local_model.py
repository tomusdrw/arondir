"""Shared model replies and bounded, tool-free calls to configured model endpoints."""

from __future__ import annotations

import http.client
import json
import re
import ssl
import time

from .models import ResolvedModel, resolve_api_key
from .sandbox import _endpoint, _is_loopback_host, apply_reasoning


class ModelHTTPError(Exception):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"HTTP {status}")


class InvalidReply(ValueError):
    """A completed model response did not contain one JSON object."""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise InvalidReply("Each JSON field must occur only once")
    return fields


def _invalid_constant(_):
    raise InvalidReply("JSON numbers must be finite")


def json_object(output: str) -> dict:
    """Accept one complete object, optionally enclosed in a single Markdown fence."""
    if not isinstance(output, str):
        raise InvalidReply("Harness result must be JSON text")
    output = output.strip().removeprefix("\ufeff").strip()
    fence = re.fullmatch(r"(```|~~~)[ \t]*(?:json)?[ \t]*\r?\n(.*)\n[ \t]*\1", output, re.I | re.S)
    if fence:
        output = fence[2]
    try:
        data = json.loads(output, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
    except InvalidReply:
        raise
    except json.JSONDecodeError as error:
        raise InvalidReply(
            f"Harness returned invalid JSON at line {error.lineno}, column {error.colno}: {error.msg}"
        ) from None
    except (ValueError, RecursionError):
        raise InvalidReply("Harness returned invalid or excessively nested JSON") from None
    if not isinstance(data, dict):
        raise InvalidReply("Harness result must be a JSON object")
    return data


def request_json(
    profile: ResolvedModel,
    messages: list[dict],
    *,
    timeout_limit: int,
    max_bytes: int,
    retry_format: bool = False,
) -> dict:
    """Call a configured model endpoint without tools and without following redirects."""
    deadline = time.monotonic() + min(profile.timeout, timeout_limit)
    content = _complete(profile, messages, deadline, max_bytes)
    try:
        return json_object(content)
    except InvalidReply:
        if not retry_format:
            raise
    # Retry the original request once, without replaying malformed provider text.
    feedback = "Return just the requested JSON object, without commentary."
    retry = list(messages)
    if retry and retry[0]["role"] == "system":
        retry[0] = retry[0] | {"content": retry[0]["content"] + "\n" + feedback}
    else:
        retry.insert(0, {"role": "system", "content": feedback})
    return json_object(_complete(profile, retry, deadline, max_bytes))


def _complete(profile: ResolvedModel, messages: list[dict], deadline: float, max_bytes: int) -> str:
    scheme, host, port, path = _endpoint(profile.endpoint_url)
    api_key = resolve_api_key(profile.api_key_env)
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError
    if scheme == "https":
        client = http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ssl.create_default_context())
    else:
        client = http.client.HTTPConnection(host, port=port, timeout=timeout)
    payload = {"model": profile.model, "messages": messages, "stream": False}
    apply_reasoning(payload, profile.reasoning_effort)
    headers = {"Content-Type": "application/json"}
    if api_key is not None:
        if scheme != "https" and not _is_loopback_host(host):
            raise ValueError("Refusing to send an API key over non-loopback plain HTTP")
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        client.request("POST", path, json.dumps(payload), headers)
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
    return choice["message"]["content"]
