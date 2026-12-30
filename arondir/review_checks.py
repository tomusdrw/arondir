"""Commit-bound GitHub App checks. Review receipts remain the source of truth."""
from uuid import uuid4

from .github import GitHubError
from .github_auth import app_installation_id


NAME = "Arondir Review"
_MAX_UPDATES = 8
_RETRIES_PER_SCAN = 2
_RETRY_SECONDS = 60
_RESULTS = {
    "approved": ("success", "Approved", "Arondir approved {commit} on PR #{pr}."),
    "commented": ("neutral", "Review comments published", "See the feedback on {commit} in PR #{pr}."),
    "changes_requested": ("failure", "Changes requested", "Address the findings on {commit} in PR #{pr}."),
    "stopped": ("cancelled", "Review stopped", "The review of {commit} on PR #{pr} is no longer active."),
    "failed": ("action_required", "Review interrupted", "No verdict was confirmed for {commit} on PR #{pr}."),
}
_PROGRESS = {
    "starting": ("Review in progress", "Arondir started reviewing {commit} on PR #{pr}."),
    "preparing": ("Preparing review", "Preparing checkout and review environment for {commit} on PR #{pr}."),
    "checks": ("Running local checks", "Running local repository checks on {commit} for PR #{pr}."),
    "reviewing": ("Reviewing changes", "Reviewing {commit} on PR #{pr}."),
    "reviewing_pass": (
        "Reviewing changes (pass {index} of {total})",
        "Running review pass {index} of {total} on {commit} for PR #{pr}.",
    ),
    "verifying": ("Verifying findings", "Verifying blocking findings on {commit} for PR #{pr}."),
    "publishing": ("Publishing review", "Formatting and publishing the review for {commit} on PR #{pr}."),
    "ci_waiting": (
        "Waiting for required checks",
        "Review of {commit} on PR #{pr} is ready and waiting for required checks to pass.",
    ),
}


def _matches(check, run):
    return (isinstance(run, dict) and type(run.get("id")) is int and run["id"] > 0
            and run.get("name") == NAME and run.get("head_sha") == check["head"]
            and isinstance(run.get("app"), dict) and run["app"].get("id") == check["app_id"]
            and run.get("external_id") == check["external_id"])


def observe(job, checks):
    """Recover a lost create response before testing the required checks for this same snapshot."""
    check = job.row.get("check")
    if check and not check.get("id"):
        for run in checks:
            if _matches(check, run):
                check["id"] = run["id"]
                check.pop("retry_at", None)
                job.row.pop("check_warning", None)
                job.save_local()
                break


def is_running_check(job, run):
    """Only exempt this exact in-progress run from waiting for its own verdict."""
    check = job.row.get("check") if job else None
    return (check and run.get("status") == "in_progress" and check.get("id") == run.get("id")
            and _matches(check, run))


def _owned(watch, check, repo):
    app = watch.worker.github_app
    if not app:
        return False
    try:
        inst_id = app_installation_id(app, repo)
    except GitHubError:
        return False
    return (app.app_id, inst_id) == (check["app_id"], check["installation"])


def bind_trigger(job, check, *, requested):
    """Bind a matching CI wait before reconciliation can cancel or retry it."""
    event = job.local["review_event"]
    if (job.watch.publish_checks and _owned(job.watch, check, job.row["repo"])
            and (requested or event.get("auto_review"))):
        check["auto_review"] = bool(event.get("auto_review"))


def start(job, head):
    watch, row = job.watch, job.row
    check = row.get("check")
    if not watch.checks_enabled(row, check):
        return
    first = check is None
    if check and (check.get("id") or not _owned(watch, check, row["repo"]) or check["head"] != head
                  or watch.now < check.get("retry_at", 0)):
        return
    job.assert_current()
    if first:
        app = watch.worker.github_app
        try:
            inst_id = app_installation_id(app, row["repo"])
        except GitHubError:
            row["check_warning"] = "Could not publish the review check. Verify GitHub App installation for this repository."
            watch.save()
            return
        event = job.local["review_event"]
        check = row["check"] = {
            "head": head, "app_id": app.app_id, "installation": inst_id,
            "draft": bool(event.get("draft")),
            "own_pr": job.own_pr,
            "auto_review": bool(event.get("auto_review")), "command": event.get("command"),
            "external_id": f"arondir-review:{uuid4().hex}",
        }
        watch.save()
    if _sync(watch, row, check, first=first, create=True) and not check.get("id"):
        row.pop("check")
    elif first and check.get("id") and check.get("progress_stage") != "ci_waiting":
        job._check_progress_key = (check["id"], "starting", None, None)
    watch.save()


def progress(job, stage, *, index=None, total=None):
    """Best-effort live output update on an active in-progress check run."""
    if stage not in _PROGRESS or getattr(job, "_check_progress_disabled", False):
        return
    watch, row = job.watch, job.row
    check = row.get("check")
    if (not check or not check.get("id") or not watch.checks_enabled(row, check)
            or not _owned(watch, check, row["repo"]) or not watch.authorized(row)):
        return
    if stage == "ci_waiting":
        if check.get("progress_stage") in ("ci_waiting", "ci_waiting_failed"):
            return
    elif "progress_stage" in check:
        check.pop("progress_stage", None)
        watch.save()
    key = (check["id"], stage, index, total)
    if getattr(job, "_check_progress_key", None) == key:
        return
    payload = {
        "status": "in_progress",
        "output": _progress_output(row, check, stage, index=index, total=total),
    }
    try:
        watch.github.api(f"repos/{row['repo']}/check-runs/{check['id']}", payload, method="PATCH")
    except (GitHubError, ValueError, OSError):
        job._check_progress_disabled = True
        if stage == "ci_waiting":
            check["progress_stage"] = "ci_waiting_failed"
            watch.save()
        watch.worker.emit("review_check_progress_failed", repo=row["repo"], number=row["number"], stage=stage)
        return
    job._check_progress_key = key
    if stage == "ci_waiting":
        check["progress_stage"] = "ci_waiting"
        watch.save()


def finish(row, result, url=None):
    """Keep the original creation intent until the corresponding run is settled."""
    if check := row.pop("check", None):
        row.setdefault("check_updates", []).append(dict(check, result=result, url=url))
        bound_updates(row)


def bound_updates(row):
    """Keep one private diagnostic and a count, including for queues loaded from disk."""
    updates = row.get("check_updates", [])
    if len(updates) > _MAX_UPDATES:
        dropped = updates[-_MAX_UPDATES - 1]
        row["check_dropped"] = {
            "count": row.get("check_dropped", {}).get("count", 0) + len(updates) - _MAX_UPDATES,
            "head": dropped["head"], "id": dropped.get("id"),
        }
        del updates[:-_MAX_UPDATES]


def reconcile(watch, row, *, head=None, cancel=False, fresh_only=False):
    """Settle existing runs even after opt-out. Only a live grant permits a new run."""
    enabled = watch.checks_enabled(row, row.get("check"))
    if cancel or not enabled or (row.get("check") and not _owned(watch, row["check"], row["repo"])):
        finish(row, "stopped")
    elif (not fresh_only and (check := row.get("check")) and check["head"] == head
          and "retry_at" in check and watch.now >= check["retry_at"] and watch.authorized(row)):
        # A check creation retry can fall between two CI polls. Recover it
        # independently of the model and the review's own retry schedule.
        if _sync(watch, row, check, create=True) and not check.get("id"):
            row.pop("check")
        watch.save()
    updates = row.get("check_updates", [])
    if not updates:
        return
    if fresh_only:
        # The post-job pass handles the new verdict only. Historical retries
        # run once per inspection, after checking the live PR and commands.
        due = [updates[-1]] if "retry_at" not in updates[-1] else []
    else:
        due = sorted((u for u in updates if watch.now >= u.get("retry_at", 0)),
                     key=lambda u: u.get("retry_at", 0))[:_RETRIES_PER_SCAN]
    if not due:
        return
    watch.save()
    for update in due:
        if not _owned(watch, update, row["repo"]):
            row["check_warning"] = "Restore the original GitHub App to finish the review check."
            update["retry_at"] = watch.clock() + _RETRY_SECONDS
            continue
        create = (watch.checks_enabled(row, update) and not cancel and head == update["head"] and watch.authorized(row)
                  and update.get("url") and update["url"] == row.get("meta", {}).get("review_url"))
        if _sync(watch, row, update, create=create):
            updates.remove(update)
    watch.save()


def _progress_output(row, check, stage, *, index=None, total=None):
    title, summary = _PROGRESS[stage]
    values = {"commit": check["head"][:8], "pr": row["number"]}
    if index is not None:
        values["index"] = int(index)
    if total is not None:
        values["total"] = int(total)
    return {"title": title.format(**values), "summary": summary.format(**values)}


def _completion(row, check):
    conclusion, title, summary = _RESULTS[check["result"]]
    payload = {"status": "completed", "conclusion": conclusion,
               "output": {"title": title, "summary": summary.format(commit=check["head"][:8], pr=row["number"])}}
    if check.get("url"):
        payload["details_url"] = check["url"]
    return payload


def _sync(watch, row, check, *, first=False, create=False):
    """Return False to retry the same external ID or confirmed check ID later."""
    repo = row["repo"]
    path = f"repos/{repo}/check-runs"
    github = watch.github
    completion = _completion(row, check) if check.get("result") else None
    try:
        if not first and not check.get("id"):
            runs = github.review_check_runs(repo, check["head"], NAME, check["app_id"])
            run = next((item for item in runs if _matches(check, item)), None)
            if run:
                check["id"] = run["id"]
                watch.save()
        if not check.get("id"):
            if not create or (not first and not watch.can_recreate_check(row, check)):
                # A superseded or withdrawn attempt has no remote run to settle.
                return True
            initial_stage = "ci_waiting" if row.get("local", {}).get("ci_waiting") else "starting"
            run = github.api(path, {
                "name": NAME, "head_sha": check["head"], "external_id": check["external_id"],
                **(completion or {"status": "in_progress", "output": _progress_output(row, check, initial_stage)}),
            })
            if not _matches(check, run):
                raise GitHubError("Could not verify the GitHub review check")
            check["id"] = run["id"]
            if completion is None:
                if initial_stage == "ci_waiting":
                    check["progress_stage"] = "ci_waiting"
                else:
                    check.pop("progress_stage", None)
        elif completion:
            github.api(f"{path}/{check['id']}", completion, method="PATCH")
        row.pop("check_warning", None)
        check.pop("retry_at", None)
        return True
    except (GitHubError, ValueError, OSError) as exc:
        # Check permissions and service availability must not block a public review.
        row["check_warning"] = "Could not publish the review check. Verify GitHub App Checks write access."
        watch.worker.emit("review_check_failed", repo=repo, number=row["number"])
        if first and any(code in str(exc) for code in ("HTTP 403", "HTTP 404", "HTTP 422")):
            return True
        check["retry_at"] = watch.clock() + _RETRY_SECONDS
        return False
