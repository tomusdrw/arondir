"""Authenticated GitHub wakeups. The worker always obtains the actual PR from GitHub."""
import asyncio
import fcntl
import hashlib
import hmac
import json
from collections import deque
from itertools import islice
from pathlib import Path
from time import monotonic

from starlette.requests import Request
from starlette.responses import Response

from .autoresearch_store import _atomic_write_json, _check_not_symlink, read_meta
from .cache import cache_lock
from .github import REPO
from .inbox import _repo_allowed

_BODY_TIMEOUT_SECONDS = 30
_HINTS_PER_MINUTE = 60
_MAX_PENDING_HINTS = 256


def queue_review_refresh(inbox: Path, repo: str, number: int, *, webhook_times: deque[float] | None = None) -> bool:
    """Coalesce dashboard and webhook wakeups for the same PR."""
    repo = repo.lower()
    key = hashlib.sha256(f"{repo}#{number}".encode()).hexdigest()[:32]
    folder = inbox / "review-events"
    filename = f"{key}.json"
    payload = {"repo": repo, "number": number}
    _check_not_symlink(inbox)
    if webhook_times is None:
        # Operator decisions must still wake the worker during a webhook burst.
        _atomic_write_json(folder, filename, payload)
        return True

    # Serialize the count and insertion across web processes without blocking the event loop on a lock.
    try:
        with cache_lock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB):
            _check_not_symlink(folder / filename)
            if (folder / filename).is_file():
                # The worker always removes a hint before reading the live PR.
                return True
            now = monotonic()
            while webhook_times and webhook_times[0] <= now - 60:
                webhook_times.popleft()
            if len(webhook_times) >= _HINTS_PER_MINUTE:
                return False
            pending = islice(folder.glob("*.json"), _MAX_PENDING_HINTS)
            if sum(1 for _ in pending) >= _MAX_PENDING_HINTS:
                return False
            _atomic_write_json(folder, filename, payload)
            webhook_times.append(now)
            return True
    except BlockingIOError:
        return False


def _is_allowed_repo(meta_dir: Path, repo: str) -> bool:
    try:
        meta = read_meta(meta_dir)
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(meta, dict):
        return False
    allowed = meta.get("allowed_repos")
    if not isinstance(allowed, list) or not all(isinstance(entry, str) for entry in allowed):
        return False
    return _repo_allowed(repo, allowed)


def review_webhook(inbox: Path, secret: str, *, meta_dir: Path | None = None):
    webhook_times = deque()

    async def receive(request: Request) -> Response:
        raw = bytearray()
        try:
            async with asyncio.timeout(_BODY_TIMEOUT_SECONDS):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 2 * 1024 * 1024:
                        return Response(status_code=413)
                    raw.extend(chunk)
        except TimeoutError:
            return Response(status_code=408)
        signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        supplied = request.headers.get("x-hub-signature-256", "")
        if not hmac.compare_digest(signature.encode(), supplied.encode()):
            return Response(status_code=403)

        event = request.headers.get("x-github-event")
        if event == "ping":
            return Response(status_code=200)
        try:
            payload = json.loads(raw)
            repo = payload["repository"]["full_name"]
            if event == "pull_request":
                number = payload["number"]
            elif event in ("pull_request_review", "pull_request_review_comment"):
                number = payload["pull_request"]["number"]
            elif event == "issue_comment" and "pull_request" in payload["issue"]:
                number = payload["issue"]["number"]
            else:
                return Response(status_code=204)
            # Keep each hint below the worker's 1 KiB read limit.
            if (len(repo) > 255 or not REPO.fullmatch(repo) or repo.split("/")[1] in {".", ".."}
                    or type(number) is not int or not 1 <= number < 2**63):
                return Response(status_code=400)
        except (ValueError, KeyError, TypeError, RecursionError):
            return Response(status_code=400)

        if meta_dir is None or not _is_allowed_repo(meta_dir, repo):
            return Response(status_code=204)

        if not queue_review_refresh(inbox, repo, number, webhook_times=webhook_times):
            return Response(status_code=429, headers={"Retry-After": "60"})
        return Response(status_code=202)

    return receive
