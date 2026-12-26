"""Shared helpers for building multi-model configuration dicts and TOML in tests."""

from __future__ import annotations

import json


def model_config(
    endpoint: str = "http://127.0.0.1:8080/v1",
    model: str = "local",
    *,
    reasoning_effort: str = "high",
    timeout: int = 900,
    model_timeout: int | None = None,
    api_key_env: str | None = None,
    label: str = "default",
    endpoint_name: str = "default",
    **extra,
) -> dict:
    ep_spec: dict[str, str] = {"url": endpoint}
    if api_key_env is not None:
        ep_spec["api_key_env"] = api_key_env
    model_spec: dict[str, object] = {
        "endpoint": endpoint_name,
        "model": model,
        "reasoning_effort": reasoning_effort,
    }
    if model_timeout is not None:
        model_spec["timeout"] = model_timeout
    return {
        "endpoints": {endpoint_name: ep_spec},
        "models": {label: model_spec},
        "routing": {"default": label},
        "timeout": timeout,
        **extra,
    }


def model_toml(
    endpoint: str = "http://127.0.0.1:8080/v1",
    model: str = "local",
    *,
    reasoning_effort: str | None = None,
    api_key_env: str | None = None,
    label: str = "default",
    endpoint_name: str = "default",
) -> str:
    lines = [
        f"[endpoints.{endpoint_name}]",
        f"url = {json.dumps(endpoint)}",
    ]
    if api_key_env is not None:
        lines.append(f"api_key_env = {json.dumps(api_key_env)}")
    lines.extend([
        "",
        f"[models.{label}]",
        f"endpoint = {json.dumps(endpoint_name)}",
        f"model = {json.dumps(model)}",
    ])
    if reasoning_effort is not None:
        lines.append(f"reasoning_effort = {json.dumps(reasoning_effort)}")
    lines.extend([
        "",
        "[routing]",
        f"default = {json.dumps(label)}",
        "",
    ])
    return "\n".join(lines)
