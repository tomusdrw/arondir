"""Named model endpoints, model profiles, task routing, and legacy config migration."""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass

from .sandbox import HarnessError, _endpoint

DEFAULT_REASONING_EFFORT = "high"
REASONING_EFFORTS: tuple[str, ...] = ("default", "low", "medium", "high")
ROUTING_TASKS: tuple[str, ...] = (
    "default",
    "implementation",
    "pr_review",
    "pr_review_verify",
    "pr_maintenance",
    "autoresearch",
    "chat",
    "config_editor",
    "diagnostics",
)
LEGACY_MODEL_KEYS = frozenset({"endpoint", "model", "reasoning_effort"})
LABEL_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
SANDBOX_SAFE_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
ENV_VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_LEGACY_ASSIGN_RE = re.compile(
    r"""^\s*(?:"(endpoint|model|reasoning_effort)"|'(endpoint|model|reasoning_effort)'|(endpoint|model|reasoning_effort))\s*=(.*)$"""
)


@dataclass(frozen=True)
class ResolvedModel:
    label: str
    endpoint_name: str
    endpoint_url: str
    api_key_env: str | None
    model: str
    reasoning_effort: str
    timeout: int
    explicit_task: bool = False


def validate_models(config: dict) -> None:
    """Validate [endpoints], [models], and [routing] tables and reject legacy top-level keys."""
    legacy = LEGACY_MODEL_KEYS & config.keys()
    if legacy:
        raise ValueError(
            "top-level endpoint, model, and reasoning_effort are replaced by [endpoints], [models], and [routing]"
        )

    endpoints = config.get("endpoints")
    if not isinstance(endpoints, dict) or not endpoints:
        raise ValueError("configure at least one [endpoints.<name>] table")
    for name, spec in endpoints.items():
        if not isinstance(name, str) or not LABEL_RE.fullmatch(name):
            raise ValueError(f"endpoints.{name} must match [a-z0-9][a-z0-9_-]{{0,31}}")
        if not isinstance(spec, dict) or spec.keys() - {"url", "api_key_env"}:
            raise ValueError(f"endpoints.{name} may contain only url and optional api_key_env")
        url = spec.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError(f"endpoints.{name}.url must be a non-empty URL string")
        try:
            _endpoint(url)
        except HarnessError as exc:
            raise ValueError(f"endpoints.{name}.url must be a loopback HTTP(S) or remote HTTPS URL") from exc
        if "api_key_env" in spec:
            key_env = spec["api_key_env"]
            if not isinstance(key_env, str) or not ENV_VAR_RE.fullmatch(key_env):
                raise ValueError(f"endpoints.{name}.api_key_env must name an environment variable")

    models = config.get("models")
    if not isinstance(models, dict) or not models:
        raise ValueError("configure at least one [models.<label>] table")
    for label, spec in models.items():
        if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
            raise ValueError(f"models.{label} must match [a-z0-9][a-z0-9_-]{{0,31}}")
        if not isinstance(spec, dict) or spec.keys() - {"endpoint", "model", "reasoning_effort", "timeout"}:
            raise ValueError(
                f"models.{label} may contain only endpoint, model, and optional reasoning_effort and timeout"
            )
        ep_name = spec.get("endpoint")
        if not isinstance(ep_name, str) or ep_name not in endpoints:
            raise ValueError(f"models.{label}.endpoint must reference a configured [endpoints.<name>]")
        model_id = spec.get("model")
        if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
            raise ValueError(f"models.{label}.model must be a valid model identifier")
        effort = spec.setdefault("reasoning_effort", DEFAULT_REASONING_EFFORT)
        if effort not in REASONING_EFFORTS:
            raise ValueError(f"models.{label}.reasoning_effort must be one of {', '.join(REASONING_EFFORTS)}")
        if "timeout" in spec:
            timeout = spec["timeout"]
            if type(timeout) is not int or timeout < 1:
                raise ValueError(f"models.{label}.timeout must be a positive integer")

    routing = config.get("routing")
    if not isinstance(routing, dict):
        raise ValueError("configure [routing] with at least default = \"<model-label>\"")
    unknown = routing.keys() - set(ROUTING_TASKS)
    if unknown:
        raise ValueError(f"routing contains unrecognized task keys: {', '.join(sorted(unknown))}")
    if "default" not in routing:
        raise ValueError("routing.default must name a configured model label")
    for task, target_label in routing.items():
        if not isinstance(target_label, str) or target_label not in models:
            raise ValueError(f"routing.{task} must reference a configured [models.<label>]")


def endpoint_secret_envs(config: dict) -> list[str]:
    """Return sorted unique api_key_env variable names configured across [endpoints.*]."""
    endpoints = config.get("endpoints")
    if not isinstance(endpoints, dict):
        return []
    envs = {
        spec["api_key_env"]
        for spec in endpoints.values()
        if isinstance(spec, dict) and isinstance(spec.get("api_key_env"), str) and spec["api_key_env"]
    }
    return sorted(envs)


def resolve_model(config: dict, task: str | None = None, *, label: str | None = None) -> ResolvedModel:
    """Resolve a concrete model profile for an explicit label or task routing key."""
    models = config["models"]
    endpoints = config["endpoints"]
    routing = config["routing"]
    explicit_task = False

    if label is not None:
        if label not in models:
            raise ValueError(f"unknown model label: {label}")
        chosen = label
    elif task == "pr_review_verify":
        if "pr_review_verify" in routing:
            chosen = routing["pr_review_verify"]
            explicit_task = True
        elif "pr_review" in routing:
            chosen = routing["pr_review"]
        else:
            chosen = routing["default"]
    elif task and task != "default" and task in routing:
        chosen = routing[task]
        explicit_task = True
    else:
        chosen = routing["default"]

    spec = models[chosen]
    ep_name = spec["endpoint"]
    ep = endpoints[ep_name]
    default_timeout = config.get("timeout", 900)
    return ResolvedModel(
        label=chosen,
        endpoint_name=ep_name,
        endpoint_url=ep["url"],
        api_key_env=ep.get("api_key_env"),
        model=spec["model"],
        reasoning_effort=spec.get("reasoning_effort", DEFAULT_REASONING_EFFORT),
        timeout=spec.get("timeout", default_timeout),
        explicit_task=explicit_task,
    )


def sandbox_model_id(profile: ResolvedModel) -> str:
    """Return a CLI-safe model identifier for OpenCode and Pi inside the sandbox."""
    if SANDBOX_SAFE_MODEL_RE.fullmatch(profile.model):
        return profile.model
    return profile.label


def resolve_api_key(api_key_env: str | None) -> str | None:
    """Read a Bearer token from the host environment without ever echoing its value."""
    if api_key_env is None:
        return None
    if not isinstance(api_key_env, str) or not ENV_VAR_RE.fullmatch(api_key_env):
        raise HarnessError("Invalid api_key_env name for model endpoint")
    raw = os.environ.get(api_key_env)
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or any(ord(ch) < 32 or ord(ch) >= 127 for ch in raw)
    ):
        raise HarnessError(f"Missing or invalid environment variable {api_key_env} for model endpoint")
    return raw


def _starts_unclosed_multiline(rhs: str) -> str | None:
    stripped = rhs.lstrip()
    for delim in ('"""', "'''"):
        if stripped.startswith(delim):
            rest = stripped[3:]
            # Single-line triple-quoted string closes on the same line.
            if delim not in rest:
                return delim
    return None


def migrate_legacy_config_text(text: str) -> tuple[str, bool]:
    """Migrate top-level endpoint/model/reasoning_effort TOML to [endpoints]/[models]/[routing]."""
    raw = tomllib.loads(text)
    legacy_present = LEGACY_MODEL_KEYS & raw.keys()
    new_present = {"endpoints", "models", "routing"} & raw.keys()
    if not legacy_present:
        return text, False
    if new_present:
        raise ValueError(
            "cannot mix legacy top-level endpoint/model/reasoning_effort with [endpoints]/[models]/[routing]"
        )

    endpoint_url = raw.get("endpoint")
    model_id = raw.get("model")
    reasoning_effort = raw.get("reasoning_effort", DEFAULT_REASONING_EFFORT)
    if not isinstance(endpoint_url, str) or not endpoint_url.strip():
        raise ValueError("legacy configuration requires a non-empty top-level endpoint")
    try:
        _endpoint(endpoint_url)
    except HarnessError as exc:
        raise ValueError("legacy endpoint must be a loopback HTTP(S) or remote HTTPS URL") from exc
    if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
        raise ValueError("legacy model must be a valid model identifier")
    if reasoning_effort not in REASONING_EFFORTS:
        raise ValueError(f"reasoning_effort must be one of {', '.join(REASONING_EFFORTS)}")

    line_ending = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    in_table = False
    skip_multiline: str | None = None

    for line in lines:
        if skip_multiline is not None:
            if skip_multiline in line:
                skip_multiline = None
            continue
        if not in_table:
            stripped = line.lstrip()
            if stripped.startswith("["):
                in_table = True
                kept.append(line)
                continue
            match = _LEGACY_ASSIGN_RE.match(line.rstrip("\r\n"))
            if match:
                skip_multiline = _starts_unclosed_multiline(match.group(4))
                continue
        kept.append(line)

    prefix = "".join(kept)
    if prefix and not prefix.endswith(("\n", "\r")):
        prefix += line_ending
    if prefix and not prefix.endswith((line_ending * 2, "\n\n")):
        prefix += line_ending

    block_lines = [
        "[endpoints.default]",
        f"url = {json.dumps(endpoint_url)}",
        "",
        "[models.default]",
        'endpoint = "default"',
        f"model = {json.dumps(model_id)}",
        f"reasoning_effort = {json.dumps(reasoning_effort)}",
        "",
        "[routing]",
        'default = "default"',
        "",
    ]
    migrated_text = prefix + line_ending.join(block_lines)

    try:
        migrated_raw = tomllib.loads(migrated_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            "Could not safely migrate legacy config.toml automatically; "
            "convert endpoint/model to [endpoints], [models], and [routing] manually."
        ) from exc

    expected = {k: v for k, v in raw.items() if k not in LEGACY_MODEL_KEYS}
    expected["endpoints"] = {"default": {"url": endpoint_url}}
    expected["models"] = {
        "default": {
            "endpoint": "default",
            "model": model_id,
            "reasoning_effort": reasoning_effort,
        }
    }
    expected["routing"] = {"default": "default"}
    if migrated_raw != expected:
        raise ValueError(
            "Could not safely migrate legacy config.toml automatically; "
            "convert endpoint/model to [endpoints], [models], and [routing] manually."
        )
    return migrated_text, True
