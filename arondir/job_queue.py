"""Scheduling preferences shared by the dashboard and the inbox consumer."""

from __future__ import annotations

import fcntl
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .autoresearch_store import JOB_ID_RE
from .cache import cache_lock
from .inbox import MAX_COMMAND_BYTES, _atomic_write_json, _is_valid_id, _read_json


GIT_REF = re.compile(r"git:[0-9a-f]{64}")


def queue_lock(inbox: Path):
    # Both processes have the same inbox mount. Only lock the final handoff,
    # never GitHub eligibility checks or execution.
    return cache_lock(inbox, fcntl.LOCK_EX)


def _valid_ref(ref, git):
    if not isinstance(ref, str):
        return False
    if git:
        return GIT_REF.fullmatch(ref)
    source, _, job_id = ref.partition(":")
    return (source == "mcp" and _is_valid_id(job_id)) or (source == "research" and JOB_ID_RE.fullmatch(job_id))


@dataclass
class QueueOrder:
    revision: str = ""
    positions: dict[str, int] = field(default_factory=dict)
    paused: set[str] = field(default_factory=set)
    cancelling: set[str] = field(default_factory=set)
    git: bool = False

    @classmethod
    def read(cls, inbox: Path, *, git=False) -> QueueOrder:
        path = inbox / ("git-queue.json" if git else "queue.json")
        data = _read_json(path)
        if data is None and not path.exists():
            return cls(git=git)
        if not (isinstance(data, dict) and isinstance(data.get("revision"), str)
                and all(isinstance(data.get(key), list) and all(_valid_ref(ref, git) for ref in data[key])
                        for key in ("order", "paused", "cancelling"))):
            raise ValueError("Invalid inbox queue state")
        return cls(data["revision"], {ref: i for i, ref in enumerate(data["order"])},
                   set(data["paused"]), set(data["cancelling"]), git)

    def key(self, ref: str, created_at):
        # Keep the existing source preference for new arrivals. An operator
        # can explicitly move a standalone experiment ahead of a Chat job.
        research = ref.startswith("research:")
        # list_inbox_jobs already resolves same-second ties by file creation order.
        return (self.positions.get(ref, len(self.positions)), research, str(created_at or ""), "" if research else ref)

    def save(self, inbox: Path, order: list[str]) -> None:
        if sum(len(ref) + 4 for group in (order, self.paused, self.cancelling) for ref in group) + 256 > MAX_COMMAND_BYTES:
            raise ValueError("Queue exceeds the inbox size limit")
        self.revision = uuid.uuid4().hex
        _atomic_write_json(inbox / ("git-queue.json" if self.git else "queue.json"), {
            "revision": self.revision,
            "order": order,
            "paused": sorted(self.paused),
            "cancelling": sorted(self.cancelling),
        })


class GitQueue:
    """Project only eligible Git identities and reserve them before a remote claim."""

    def __init__(self, inbox, ready):
        self.directory = inbox.inbox_dir
        self.path = inbox.public_state_dir / "git-queue.json"
        with queue_lock(self.directory):
            self.order = QueueOrder.read(self.directory, git=True)
            self.jobs = sorted(ready, key=lambda job: self.order.positions.get(job.queue_ref, len(self.order.positions)))
            self.rows = {job.queue_ref: self._summary(job) for job in self.jobs}
            self._publish()
            # Retire completed and superseded cancellation requests, including
            # after a restart between a successful push and acknowledgement.
            if self.order.cancelling - self.rows.keys():
                self.order.cancelling.intersection_update(self.rows)
                self.order.save(self.directory, list(self.rows))

    @staticmethod
    def _summary(job):
        title = ""
        for field, label in (("source_issue_url", "Issue"), ("source_pr_url", "PR")):
            if url := job.meta.get(field):
                title = f"{label} #{url.rstrip('/').rsplit('/', 1)[-1]}"
                break
        kind = job.meta["work_type"]
        return {"ref": job.queue_ref, "repo": job.meta["target_repo"], "title": title,
                "kind": kind if kind in job.store.registered_work_types else "unsupported"}

    def _publish(self):
        _atomic_write_json(self.path, {"jobs": list(self.rows.values())})

    def reserve(self, job):
        # A Git push can take seconds. Withdraw the selected job from the
        # editable snapshot first so a concurrent form cannot report success.
        with queue_lock(self.directory):
            current = QueueOrder.read(self.directory, git=True)
            if (current.revision != self.order.revision or job.queue_ref in current.cancelling
                    or job.queue_ref in current.paused):
                return False
            self.rows.pop(job.queue_ref)
            self._publish()
        return True
