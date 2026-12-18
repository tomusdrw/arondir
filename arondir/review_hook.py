"""Authenticated GitHub wakeups. The worker always obtains the actual PR from GitHub."""
import hashlib
import hmac
import json
from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response

from .autoresearch_store import _atomic_write_json, _check_not_symlink
from .github import REPO


def queue_review_refresh(inbox: Path, repo: str, number: int):
    """Coalesce dashboard and webhook wakeups for the same PR."""
    repo = repo.lower()
    key = hashlib.sha256(f"{repo}#{number}".encode()).hexdigest()[:32]
    _check_not_symlink(inbox)
    _atomic_write_json(inbox / "review-events", f"{key}.json", {"repo": repo, "number": number})


def review_webhook(inbox: Path, secret: str):
    async def receive(request: Request) -> Response:
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 2 * 1024 * 1024:
                return Response(status_code=413)
            raw.extend(chunk)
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
            if (not REPO.fullmatch(repo) or repo.split("/")[1] in {".", ".."}
                    or type(number) is not int or number < 1):
                return Response(status_code=400)
        except (ValueError, KeyError, TypeError, RecursionError):
            return Response(status_code=400)

        queue_review_refresh(inbox, repo, number)
        return Response(status_code=202)

    return receive
