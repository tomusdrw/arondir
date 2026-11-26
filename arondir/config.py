"""Load operator settings without expanding arbitrary environment variables."""

import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*/(?:[A-Za-z0-9_.-]+|\*)\Z")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\Z")


def load(path: Path) -> dict:
    with path.expanduser().open("rb") as stream:
        config = tomllib.load(stream)
    for name in ("owner", "model", "endpoint"):
        if not isinstance(config.get(name), str) or not config[name].strip():
            raise ValueError(f"set {name} in the configuration file")
    if not LOGIN.fullmatch(config["owner"]):
        raise ValueError("owner must be a GitHub login")
    allowed = config.get("allowed_repos")
    if not isinstance(allowed, list) or not allowed or not all(
        isinstance(scope, str) and REPO_NAME.fullmatch(scope) and scope.split("/")[1] not in {".", ".."}
        for scope in allowed
    ):
        raise ValueError("allowed_repos must list owner/repository or owner/* entries")
    data = config.get("data_dir", "~/.local/state/arondir")
    config["data_dir"] = str(Path(data).expanduser().resolve())
    config.setdefault("specs_url", "")
    config.setdefault("specs_branch", "main")
    if config["specs_url"] and "://" in config["specs_url"]:
        u = urlsplit(config["specs_url"])
        if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("specs_url must be a credential-free HTTPS URL or a local path")
    elif config["specs_url"]:
        config["specs_url"] = str(Path(config["specs_url"]).expanduser().resolve())
    for key, default in (("timeout", 900), ("retention_days", 30), ("monitor_limit", 20)):
        if type(config.setdefault(key, default)) is not int or config[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    checks = config.setdefault("checks", {})
    if not isinstance(checks, dict) or not all(
        isinstance(cmds, list) and cmds and all(isinstance(c, str) and c.strip() for c in cmds)
        for cmds in checks.values()
    ):
        raise ValueError("checks must map repositories (or *) to nonempty lists of shell commands")
    email = config.setdefault("email", {})
    if not isinstance(email, dict):
        raise ValueError("email must be a configuration table")
    if type(email.get("enabled", False)) is not bool:
        raise ValueError("email.enabled must be a boolean")
    if email.get("enabled"):
        if not all(isinstance(email.get(k), str) and email[k].strip() for k in ("host", "from")):
            raise ValueError("email.host and email.from are required")
        if not isinstance(email.get("to"), list) or not email["to"] or not all(
            isinstance(v, str) and v.strip() and "\n" not in v and "\r" not in v for v in email["to"]
        ):
            raise ValueError("email.to must be a list of recipient addresses")
        if email.get("security", "starttls") not in {"tls", "starttls"}:
            raise ValueError("email.security must be tls or starttls")
        if email.get("username") and not email.get("password_env"):
            raise ValueError("set email.password_env to the name of the SMTP password variable")
    return config
