"""Commit-bound GitHub App checks. Review receipts remain the source of truth."""
from uuid import uuid4

from .github import GitHubError


NAME = "Arondir Review"
_RESULTS = {
    "approved": ("success", "Approved"),
    "commented": ("neutral", "Review comments published"),
    "changes_requested": ("failure", "Changes requested"),
    "stopped": ("cancelled", "Review stopped or superseded"),
    "failed": ("action_required", "Review interrupted"),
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
                job.row.pop("check_warning", None)
                job.save_local()
                break


def is_running_check(job, run):
    """Only exempt this exact in-progress run from waiting for its own verdict."""
    check = job.row.get("check") if job else None
    return (check and run.get("status") == "in_progress" and check.get("id") == run.get("id")
            and _matches(check, run))


def start(job, head):
    watch, row = job.watch, job.row
    if not job.auto_review or not watch.policy["publish_checks"] or row.get("check"):
        return
    job.assert_current()
    app = watch.worker.github_app
    row["check"] = {
        "head": head, "app_id": app.app_id, "installation": app.installation_id,
        "external_id": f"arondir-review:{uuid4().hex}",
    }
    watch.save()
    _sync(watch, row, row["check"], creating=True)
    watch.save()


def finish(row, result, url=None):
    # Persist the desired conclusion with the confirmed review before the PATCH.
    if check := row.pop("check", None):
        # A failed PATCH on one head must not block a new check on the next head.
        check.pop("retry_at", None)
        row.setdefault("check_updates", []).append(dict(check, result=result, url=url))


def reconcile(watch, row, *, cancel=False):
    """Repair interrupted writes without running the model or submitting the review again."""
    if not row.get("check") and not row.get("check_updates"):
        return
    app = watch.worker.github_app
    if cancel:
        finish(row, "stopped")
    watch.save()

    # A replacement identity must never recover the previous app's writes.
    def owned(check):
        return (row["repo"] in watch.auto_repos and watch.policy["publish_checks"] and app
                and (app.app_id, app.installation_id) == (check["app_id"], check["installation"]))

    if check := row.get("check"):
        if not owned(check):
            row.pop("check")
        elif not check.get("id"):
            _sync(watch, row, check)
    for update in list(row.get("check_updates", [])):
        if not owned(update) or _sync(watch, row, update):
            row["check_updates"].remove(update)
    watch.save()


def _sync(watch, row, check, *, creating=False):
    """Return whether a completed update can leave the retry queue."""
    if watch.now < check.get("retry_at", 0):
        return False
    repo = row["repo"]
    path = f"repos/{repo}/check-runs"
    github = watch.github
    try:
        if not check.get("id"):
            if creating:
                run = github.api(path, {
                    "name": NAME, "head_sha": check["head"], "external_id": check["external_id"],
                    "status": "in_progress",
                })
            else:
                runs = github.review_check_runs(repo, check["head"], NAME, check["app_id"])
                run = next((item for item in runs if _matches(check, item)), None)
            if not _matches(check, run):
                row["check_warning"] = "Could not verify the GitHub review check."
                if not creating and not check.get("result"):
                    # The worker may have exited after saving the intent but before POST.
                    # A new attempt must pass live review authorization again.
                    row.pop("check")
                return True
            check["id"] = run["id"]
            watch.save()
        if result := check.get("result"):
            conclusion, title = _RESULTS[result]
            payload = {"status": "completed", "conclusion": conclusion,
                       "output": {"title": title, "summary": f"{title} for PR #{row['number']}."}}
            if check.get("url"):
                payload["details_url"] = check["url"]
            github.api(f"{path}/{check['id']}", payload, method="PATCH")
        row.pop("check_warning", None)
        return True
    except (GitHubError, ValueError, OSError) as exc:
        # Check permissions and service availability must not block a public review.
        row["check_warning"] = "Could not publish the review check. Verify GitHub App Checks write access."
        watch.worker.emit("review_check_failed", repo=repo, number=row["number"])
        if any(code in str(exc) for code in ("HTTP 403", "HTTP 404", "HTTP 422")):
            if creating:
                row.pop("check")
            return True
        if not creating:
            check["retry_at"] = watch.clock() + 60
        return False
