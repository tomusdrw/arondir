"""Call budgets and timing through the production GitHub client, with fixture responses."""
import json
from types import SimpleNamespace

import pytest

from arondir.github import GitHub
from arondir.github_auth import GitHubApp
from arondir.review_hook import queue_review_refresh
from arondir.review_watch import poll_reviews
from arondir.workflow import Workflow


class Polls:
    def __init__(self, path, count=20):
        self.root = path
        self.config = {"owner": "worker", "data_dir": str(path), "allowed_repos": ["acme/*"],
                       "scan_limit": 20, "reviews": {"enabled": True}}
        self.prs = {i: {
            "id": 100+i, "node_id": f"PR_{i}", "number": i, "state": "open", "user": {"login": "dev"},
            "title": f"PR {i}", "head": {"sha": "a" * 40}, "draft": False, "updated_at": "t0",
            "requested_reviewers": [{"login": "Worker"}],
            "base": {"ref": "main", "repo": {"id": 456, "full_name": "Acme/Lib"}},
        } for i in range(1, count+1)}
        self.searches, self.pulls, self.batches, self.jobs = [], [], [], []
        self.command_searches = []
        self.failure = ""
        self.comments = []
        self.posted_comments = []

    def gh(self, args, op, **kwargs):
        if args[:3] == ["gh", "search", "prs"]:
            if "--match" in args:
                self.command_searches.append(self.now)
            else:
                self.searches.append(self.now)
            result = [{"url": f"https://github.com/acme/lib/pull/{k}"} for k in self.prs]
            result.append({"url": "https://github.com/outside/repo/pull/42"})
        elif args[4] == "user":
            result = {"login": "worker"}
        elif args[4] == "graphql":
            request = json.loads(kwargs["input"])
            ids = request["variables"]["ids"]
            self.batches.append(ids)
            if self.failure == "error":
                return SimpleNamespace(returncode=1, stderr="API unavailable")
            nodes = []
            for node_id in ids:
                pr = self.prs[int(node_id.split("_")[1])]
                nodes.append({
                    "id": node_id, "url": f'https://github.com/Acme/Lib/pull/{pr["number"]}',
                    "state": pr["state"].upper(), "updatedAt": pr["updated_at"], "isDraft": pr["draft"],
                    "headRefOid": pr["head"]["sha"], "baseRefName": pr["base"]["ref"],
                    "reviewRequests": {"nodes": [{"requestedReviewer": reviewer} for reviewer in pr["requested_reviewers"]],
                                       "pageInfo": {"hasNextPage": self.failure == "incomplete"}},
                })
            result = {"data": {"nodes": [None] if self.failure == "missing" else nodes}}
            if self.failure == "partial":
                del nodes[0]["headRefOid"]
        elif args[4].startswith("repos/acme/lib/pulls/") and args[4].split("/")[-1].isdigit():
            number = int(args[4].split("/")[-1])
            self.pulls.append(number)
            result = self.prs[number]
        elif "/issues/" in args[4] and args[4].endswith("/comments") and "--method" in args:
            item = {"id": len(self.posted_comments) + 1, "body": json.loads(kwargs["input"])["body"]}
            self.posted_comments.append(item)
            result = item
        elif "/issues/comments/" in args[4] and "--method" in args:
            comment_id = int(args[4].split("/")[-1])
            item = next((c for c in self.posted_comments if c["id"] == comment_id), None)
            assert item is not None, args
            item["body"] = json.loads(kwargs["input"])["body"]
            result = item
        else:
            assert "--include" in args, args
            result = self.comments if "/issues/" in args[4] and "/comments?" in args[4] else []
        headers = "HTTP/2.0 200 OK\n\n" if "--include" in args else ""
        return SimpleNamespace(returncode=0, stdout=headers + json.dumps(result))

    def poll(self, now, **kwargs):
        self.now = now
        github = GitHub()
        github._run = self.gh
        worker = Workflow(self.config, None, lambda *a, **k: None, github=github)

        def process(job):
            self.jobs.append(job.row["number"])
            job.update(review_url=f'{job.meta["source_pr_url"]}#pullrequestreview-1')
            return True

        assert poll_reviews(self.config, worker, process, now=now, **kwargs)


def test_quiet_scans_batch_active_prs_and_cache_search_across_restarts(tmp_path):
    scans = Polls(tmp_path)
    scans.poll(0)
    assert len(scans.pulls) == 20
    scans.pulls.clear()
    for now in range(30, 121, 30):
        scans.poll(now)
    assert scans.searches == [0, 120]
    assert scans.pulls == []
    assert len(scans.batches) == 4 and all(len(ids) == 20 for ids in scans.batches)
    assert "outside/repo" not in (tmp_path / "review-watch.json").read_text()
    scans.prs[3]["updated_at"] = "comment"
    scans.prs[5]["head"]["sha"] = "b" * 40
    scans.prs[7]["requested_reviewers"] = []
    scans.prs[9]["state"] = "closed"
    scans.poll(150)
    assert set(scans.pulls) == {3, 5, 7, 9}


def test_hint_grant_and_forced_scan_bypass_quiet_period(tmp_path):
    scans = Polls(tmp_path, 1)
    scans.poll(0)
    queue_review_refresh(tmp_path / "inbox", "acme/lib", 1)
    scans.poll(1, wake_only=True)
    scans.config["reviews"]["trusted_repos"] = ["acme/lib"]
    scans.poll(2)
    assert scans.jobs == [1]
    scans.poll(3, force_scan=True)
    assert scans.pulls == [1, 1, 1, 1]
    assert scans.searches == [0, 3]
    assert not scans.batches


@pytest.mark.parametrize("failure", ["error", "incomplete", "missing", "partial"])
def test_failed_freshness_probe_falls_back_to_live_inspection(tmp_path, failure):
    scans = Polls(tmp_path, 1)
    scans.poll(0)
    scans.failure = failure
    scans.poll(30)
    assert len(scans.batches) == 1
    assert scans.pulls == [1, 1]


def test_search_candidates_survive_batch_limit_and_recheck_scope(tmp_path):
    scans = Polls(tmp_path, 4)
    scans.config["scan_limit"] = 2
    scans.poll(0)
    scans.poll(30)
    assert scans.searches == [0]
    assert scans.pulls == [1, 2, 3, 4]
    scans.config["allowed_repos"] = ["other/*"]
    scans.poll(60)
    assert scans.pulls == [1, 2, 3, 4]
    state = json.loads((tmp_path / "review-watch.json").read_text())
    assert not state["requests"] and not state["discovery"]["pulls"]


@pytest.mark.parametrize("pending", [False, True])
def test_switching_review_accounts_refreshes_visibility_and_rechecks_authorship(tmp_path, monkeypatch, pending):
    scans = Polls(tmp_path, 1)
    scans.prs[1]["user"]["login"] = "elf[bot]"
    scans.poll(0)
    path = tmp_path / "review-watch.json"
    if pending:
        state = json.loads(path.read_text())
        state["requests"]["acme/lib#1"]["local"] = {"pending": {"kind": "review", "actor": "worker"}}
        path.write_text(json.dumps(state))
    monkeypatch.setattr(GitHubApp, "login", lambda self: "elf[bot]")
    monkeypatch.setattr(GitHub, "_run", scans.gh)
    scans.config["github"] = {"pr_review": "app", "app": {"id": 42, "installation_id": 123}}
    scans.poll(30)
    state = json.loads(path.read_text())
    if pending:
        row = state["requests"]["acme/lib#1"]
        assert row["status"] == "blocked" and row["local"]["pending"]["actor"] == "worker"
    else:
        assert not state["requests"]  # The bot cannot review this PR.
    scans.config["github"]["app"]["installation_id"] = 456
    scans.poll(60)
    scans.poll(90)
    assert scans.searches == [0, 30, 60]
    assert scans.command_searches == [30, 60]
    assert not scans.batches


def test_scheduled_reviews_still_run_on_time_and_new_evidence_wakes_early(tmp_path):
    scans = Polls(tmp_path, 1)
    scans.config["reviews"].update(trusted_repos=["acme/lib"], delay_seconds=90)
    scans.poll(0)
    pr = scans.prs[1]
    pr.update(updated_at="completed", requested_reviewers=[])
    scans.poll(1)
    scans.pulls.clear()
    scans.poll(30)
    assert not scans.pulls
    pr["head"]["sha"] = "b" * 40
    scans.poll(60)
    scans.poll(149)
    assert scans.pulls == [1] and scans.jobs == [1]
    scans.poll(150)
    assert scans.jobs == [1, 1]
    pr["head"]["sha"] = "c" * 40
    scans.poll(151)
    scans.comments.append({"id": 13, "user": {"login": "dev"}, "body": "Ready for review"})
    pr["updated_at"] = "comment"
    scans.poll(152)
    assert len(scans.jobs) == 3
    scans.poll(153)
    pr["requested_reviewers"] = [{"login": "Worker"}]
    scans.poll(154)
    assert len(scans.jobs) == 4
    scans.poll(155)
    # Even an edit without a timestamp change is eventually seen on a full discussion refresh.
    scans.comments[0]["body"] = "Edited message"
    scans.poll(454)
    assert len(scans.jobs) == 5


def test_ledger_counts_candidates_beyond_batch_limit_without_logging_excluded_names(tmp_path):
    scans = Polls(tmp_path, 105)
    scans.config["scan_limit"] = 60
    scans.poll(100)
    ledger = json.loads((tmp_path / "public-state/reviews.json").read_text())["ledger"]
    first = ledger["scans"][0]
    assert (first["total"], first["selected"], first["excluded"]) == (105, 60, 1)
    scans.poll(130)
    ledger = json.loads((tmp_path / "public-state/reviews.json").read_text())["ledger"]
    assert len(ledger["events"]) == 100
    assert {e["at"] for e in ledger["events"]} == {100, 130}
    assert "outside/repo" not in json.dumps(ledger)


def test_full_refresh_does_not_repeat_pending_events_evicted_from_history(tmp_path):
    scans = Polls(tmp_path, 105)
    scans.config["scan_limit"] = 60
    path = tmp_path / "public-state/reviews.json"
    scans.poll(100)
    scans.poll(130)
    events = json.loads(path.read_text())["ledger"]["events"]
    scans.poll(430)
    scans.poll(460)
    assert json.loads(path.read_text())["ledger"]["events"] == events

    scans.config["allowed_repos"] = ["acme/lib"]
    scans.poll(490)
    refreshed = json.loads(path.read_text())["ledger"]["events"]
    assert len(refreshed) == 60 and all(event["at"] == 490 for event in refreshed)
