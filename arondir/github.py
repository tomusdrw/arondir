"""Controller-side GitHub API operations."""
import json
import re
import subprocess
import time
from urllib.parse import quote, urlencode

from .github_auth import GitHubError, github_env

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", re.ASCII)
SOURCE = re.compile(
    r"https://github\.com/(?P<repo>[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)/"
    r"(?P<kind>issues|pull)/(?P<number>[1-9][0-9]*)(?P<anchor>#[a-z-]+[1-9][0-9]*)?",
    re.ASCII,
)
SHA = re.compile(r"[a-f0-9]{40}")


def _failure(result):
    # stderr can include credentials, URLs and response bodies. Only expose
    # numeric codes and fixed descriptions in both the trace and the exception.
    match = re.search(r"\bHTTP(?:/\d(?:\.\d)?)?\s+([1-5][0-9]{2})\b", result.stderr)
    status = int(match[1]) if match else None
    detail = f"HTTP {status}" if status else f"gh exit {result.returncode}"
    stderr = result.stderr.lower()
    if status == 429 or "rate limit" in stderr:
        detail += ", rate limit exceeded"
    elif status == 401:
        detail += ", authentication failed"
    elif status == 403:
        detail += ", access denied"
    elif "unknown flag" in stderr:
        detail += ", unsupported gh flag"
    return status, detail


def _page_items(output, key=None):
    # gh 2.46 joins REST arrays. Other versions and object endpoints can
    # produce adjacent JSON documents, with no delimiter between pages.
    decoder = json.JSONDecoder()
    output = output.strip()
    offset = 0
    items = []
    while True:
        try:
            page, offset = decoder.raw_decode(output, offset)
        except ValueError:
            raise GitHubError("Invalid paginated GitHub response") from None
        if key is not None:
            page = page.get(key) if isinstance(page, dict) else None
        if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
            raise GitHubError("Unexpected paginated GitHub response shape")
        items.extend(page)
        while offset < len(output) and output[offset].isspace():
            offset += 1
        if offset == len(output):
            return items


class GitHub:
    def __init__(self, timeout=90, *, emit=lambda *args, **kwargs: None, app=None):
        self.timeout = timeout
        self.emit = emit
        self.app = app

    def _run(self, argv, operation, *, endpoint=None, **kwargs):
        started = time.monotonic()
        fields = {"endpoint": endpoint} if endpoint else {}
        try:
            env = github_env(self.app)
            result = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout, cwd="/",
                                    env=env, **kwargs)
        except subprocess.TimeoutExpired:
            self.emit("github", operation=operation, elapsed=round(time.monotonic() - started, 3),
                      reason="timeout", **fields)
            raise GitHubError(f"GitHub {operation} timed out") from None
        if result.returncode:
            status, reason = _failure(result)
            fields["reason"] = reason
            if status:
                fields["http_status"] = status
            if self.app and status == 401:
                # Refresh on the next operation. Only the workflow may replay a write.
                self.app.invalidate(env["GH_TOKEN"])
        self.emit("github", operation=operation, elapsed=round(time.monotonic() - started, 3),
                  exit_status=result.returncode, **fields)
        return result

    def api(self, path, payload=None, *, pages=False, method=None, accept=None, endpoint=None):
        argv = ["gh", "api", "--hostname", "github.com", path]
        if accept:
            argv += ["-H", f"Accept: {accept}"]
        if payload is not None:
            argv += ["--method", method or "POST", "--input", "-"]
        elif method:
            argv += ["--method", method]
        if pages:
            argv.append("--paginate")
        operation = method or ("POST" if payload is not None else "GET")
        result = self._run(argv, operation, endpoint=endpoint, input=json.dumps(payload) if payload is not None else "")
        if result.returncode:
            _, detail = _failure(result)
            if endpoint:
                detail = f"{endpoint}, {detail}"
            raise GitHubError(f"GitHub {operation} failed ({detail})")
        if accept:
            return result.stdout
        if pages:
            return _page_items(result.stdout)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def repository(self, repo):
        return self.api(f"repos/{repo}")

    def login(self):
        if self.app:
            return self.app.login()
        return self.api("user")["login"]

    def assigned_issue_urls(self, scope, login):
        flag, value = ("--owner", scope[:-2]) if scope.endswith("/*") else ("--repo", scope)
        limit = 1000
        command = ["gh", "search", "issues", flag, value, "--assignee", login, "--state", "open",
                   "--sort", "created", "--order", "asc", "--limit", str(limit), "--json", "url,createdAt"]
        urls = []
        since = None
        while True:
            result = self._run(command + (["--created", ">=" + since] if since else []), "assigned issues")
            if result.returncode:
                _, detail = _failure(result)
                raise GitHubError(f"GitHub assignment reconciliation failed for {scope} ({detail})")
            issues = json.loads(result.stdout)
            urls.extend(item["url"] for item in issues)
            if len(issues) < limit:
                return list(dict.fromkeys(urls))
            # Search caps each query at 1,000. Include ties at the last creation time.
            boundary = issues[-1].get("createdAt")
            if not boundary or (since and boundary <= since):
                raise GitHubError(f"GitHub assignment search limit reached for {scope} at one timestamp")
            since = boundary

    def review_requests(self, login):
        result = self._run([
            "gh", "search", "prs", "--review-requested", login, "--state", "open",
            "--limit", "1000", "--sort", "updated", "--json", "url",
        ], "review requests")
        if result.returncode:
            raise GitHubError("GitHub review request discovery failed")
        return [item["url"] for item in json.loads(result.stdout)]

    def review_activity(self, ids, login):
        """Return freshness signals only. Missing or partial nodes require a regular PR read."""
        query = """query($ids: [ID!]!) {
          nodes(ids: $ids) { ... on PullRequest {
            id url state updatedAt headRefOid baseRefName isDraft
            reviewRequests(first: 100) {
              pageInfo { hasNextPage }
              nodes { requestedReviewer { ... on User { login } } }
            }
          } }
        }"""
        activity = {}
        for start in range(0, len(ids), 50):
            result = self.api("graphql", {"query": query, "variables": {"ids": ids[start:start + 50]}})
            if not result or result.get("errors"):
                continue
            for node in (result.get("data") or {}).get("nodes") or []:
                if not node or node.get("state") != "OPEN" or not node.get("id"):
                    continue
                requests = node.get("reviewRequests") or {}
                if (requests.get("pageInfo") or {}).get("hasNextPage") is not False or requests.get("nodes") is None:
                    continue
                direct = any(((entry or {}).get("requestedReviewer") or {}).get("login", "").lower() == login
                             for entry in requests["nodes"])
                activity[node["id"]] = [(node.get("url") or "").lower(), node.get("updatedAt"),
                                        node.get("headRefOid"), node.get("baseRefName"), node.get("isDraft"), direct]
        return activity

    def issue(self, repo, number):
        return self.api(f"repos/{repo}/issues/{number}", endpoint="issue")

    def _assigned_items(self, repo, login):
        query = urlencode({"state": "open", "assignee": login, "per_page": 100})
        return self.api(f"repos/{repo}/issues?{query}", pages=True)

    def assigned(self, repo, login):
        return [item for item in self._assigned_items(repo, login) if "pull_request" not in item]

    def assigned_pull_numbers(self, repo, login):
        return [item["number"] for item in self._assigned_items(repo, login) if "pull_request" in item]

    def comments(self, repo, number):
        return self.api(f"repos/{repo}/issues/{number}/comments?per_page=100", pages=True, endpoint="issue_comments")

    def comment(self, repo, number, body):
        return self.api(f"repos/{repo}/issues/{number}/comments", {"body": body})

    def pull(self, repo, number):
        return self.api(f"repos/{repo}/pulls/{number}")

    def open_pull(self, repo, branch, base):
        query = urlencode({"state": "all", "head": f"{repo.split('/')[0]}:{branch}", "per_page": 100})
        candidates = self.api(f"repos/{repo}/pulls?{query}", pages=True)
        matches = [pull for pull in candidates
                   if pull["head"]["repo"] and pull["head"]["repo"]["full_name"].lower() == repo.lower()
                   and pull["head"]["ref"] == branch]
        if len(matches) > 1:
            raise GitHubError("More than one pull request uses the assignment branch")
        return matches[0] if matches else None

    def create_pull(self, repo, payload):
        return self.api(f"repos/{repo}/pulls", payload)

    def merge_pull(self, repo, number, *, sha, method="squash"):
        if method not in {"squash", "merge", "rebase"}:
            raise ValueError(f"Invalid merge method: {method}")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise ValueError("Invalid commit SHA")
        return self.api(
            f"repos/{repo}/pulls/{number}/merge",
            {"sha": sha, "merge_method": method},
            method="PUT",
        )

    def reviews(self, repo, number):
        return self.api(f"repos/{repo}/pulls/{number}/reviews?per_page=100", pages=True)

    def review_comments(self, repo, number):
        return self.api(f"repos/{repo}/pulls/{number}/comments?per_page=100", pages=True)

    def review(self, repo, number, payload):
        return self.api(f"repos/{repo}/pulls/{number}/reviews", payload)

    def reply(self, repo, number, comment_id, body):
        return self.api(f"repos/{repo}/pulls/{number}/comments/{comment_id}/replies", {"body": body})

    def checks(self, repo, sha):
        # Check runs and legacy commit statuses both contribute to the rollup.
        items = []
        for key, path in (
            ("check_runs", f"repos/{repo}/commits/{sha}/check-runs?filter=latest&per_page=100"),
            ("statuses", f"repos/{repo}/commits/{sha}/status?per_page=100"),
        ):
            # The paginated endpoints return objects rather than arrays.
            result = self._run(
                ["gh", "api", "--hostname", "github.com", path, "--paginate"], "checks", endpoint=key,
            )
            if result.returncode:
                raise GitHubError("Unable to read pull request checks")
            items.extend(_page_items(result.stdout, key))
        return items

    def decision(self, repo, number):
        owner, name = repo.split("/")
        query = """query($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) { pullRequest(number: $number) {
            mergeStateStatus reviewDecision
          }}
        }"""
        response = self.api("graphql", {"query": query, "variables": {
            "owner": owner, "name": name, "number": int(number),
        }})
        return response["data"]["repository"]["pullRequest"]

    def failed_logs(self, repo, checks):
        seen = set()
        output = []
        for check in checks:
            details = check.get("details_url") or ""
            match = re.fullmatch(
                rf"https://github\.com/{re.escape(repo)}/actions/runs/(\d+)(?:/job/\d+)?",
                details, re.IGNORECASE,
            )
            if not match or match[1] in seen:
                continue
            seen.add(match[1])
            result = self._run(
                ["gh", "run", "view", match[1], "--repo", f"github.com/{repo}", "--log-failed"], "logs",
            )
            if result.returncode == 0:
                output.append(result.stdout[-8000:])
            if len(seen) >= 3:
                break
        return "\n".join(output)

    def retry_failed(self, repo, checks):
        # Only explicit transient runner failures qualify for a rerun.
        runs = set()
        for check in checks:
            if check.get("conclusion") not in {"startup_failure", "stale"}:
                continue
            match = re.fullmatch(
                rf"https://github\.com/{re.escape(repo)}/actions/runs/(\d+)(?:/job/\d+)?",
                check.get("details_url") or "", re.IGNORECASE,
            )
            if match:
                runs.add(match[1])
        return sorted(runs)

    def timeline(self, repo, number):
        return self.api(f"repos/{repo}/issues/{number}/timeline?per_page=100", pages=True)

    def run_attempt(self, repo, run):
        return self.api(f"repos/{repo}/actions/runs/{int(run)}")["run_attempt"]

    def rerun(self, repo, run):
        self.api(f"repos/{repo}/actions/runs/{int(run)}/rerun-failed-jobs", method="POST")

    def review_threads(self, repo, number):
        owner, name = repo.split("/")
        query = """query($owner:String!, $name:String!, $number:Int!, $cursor:String) {
          repository(owner:$owner, name:$name) { pullRequest(number:$number) {
            reviewThreads(first:100, after:$cursor) {
              nodes { id isResolved comments(first:1) { nodes { databaseId } } }
              pageInfo { hasNextPage endCursor }
            }
          } }
        }"""
        variables = {"owner": owner, "name": name, "number": int(number)}
        threads = []
        while True:
            response = self.api("graphql", {"query": query, "variables": variables})
            page = response["data"]["repository"]["pullRequest"]["reviewThreads"]
            threads.extend(page["nodes"])
            if not page["pageInfo"]["hasNextPage"]:
                return threads
            variables["cursor"] = page["pageInfo"]["endCursor"]

    def resolve_thread(self, thread_id):
        query = """mutation($id:ID!) {
          resolveReviewThread(input:{threadId:$id}) { thread { isResolved } }
        }"""
        response = self.api("graphql", {"query": query, "variables": {"id": thread_id}})
        if not response["data"]["resolveReviewThread"]["thread"]["isResolved"]:
            raise GitHubError("Thread resolution was not confirmed")

    def required_checks(self, repo, number):
        owner, name = repo.split("/")
        query = """query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
          repository(owner: $owner, name: $name) { pullRequest(number: $number) {
            baseRefName
            baseRef { refUpdateRule { requiredStatusCheckContexts } }
            statusCheckRollup { contexts(first: 100, after: $cursor) {
              pageInfo { hasNextPage endCursor }
              nodes {
                ... on CheckRun { name isRequired(pullRequestNumber: $number) }
                ... on StatusContext { context isRequired(pullRequestNumber: $number) }
              }
            }}
          }}
        }"""
        cursor = None
        names = set()
        while True:
            response = self.api("graphql", {"query": query, "variables": {
                "owner": owner, "name": name, "number": int(number), "cursor": cursor,
            }})
            pull = response["data"]["repository"]["pullRequest"]
            names.update(((pull.get("baseRef") or {}).get("refUpdateRule") or {}).get(
                "requiredStatusCheckContexts",
            ) or [])
            rollup = pull.get("statusCheckRollup")
            if not rollup:
                break
            contexts = rollup["contexts"]
            names.update((item.get("name") or item.get("context")) for item in contexts["nodes"]
                         if item and item.get("isRequired"))
            if not contexts["pageInfo"]["hasNextPage"]:
                break
            cursor = contexts["pageInfo"]["endCursor"]
        base = quote(pull["baseRefName"], safe="")
        rules = self.api(f"repos/{repo}/rules/branches/{base}?per_page=100", pages=True)
        for rule in rules:
            if rule["type"] == "required_status_checks":
                names.update(item["context"] for item in rule["parameters"]["required_status_checks"])
        return sorted(names)

    def closing_pulls(self, repo, number):
        owner, name = repo.split("/")
        query = """query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
          repository(owner: $owner, name: $name) { issue(number: $number) {
            closedByPullRequestsReferences(first: 100, after: $cursor) {
              pageInfo { hasNextPage endCursor }
              nodes { url state baseRefName author { __typename login } }
            }
          }}
        }"""
        cursor = None
        pulls = []
        while True:
            response = self.api("graphql", {"query": query, "variables": {
                "owner": owner, "name": name, "number": int(number), "cursor": cursor,
            }})
            issue = response["data"]["repository"]["issue"]
            if not issue:
                raise GitHubError("Source issue is unavailable during pull request recovery")
            connection = issue["closedByPullRequestsReferences"]
            for item in connection["nodes"]:
                if not item:
                    continue
                author = item.get("author") or {}
                # GraphQL Bot.login can omit the REST suffix. A User may have the same slug.
                if author.get("__typename") == "Bot" and not author["login"].endswith("[bot]"):
                    author["login"] += "[bot]"
                pulls.append(item)
            if not connection["pageInfo"]["hasNextPage"]:
                return pulls
            cursor = connection["pageInfo"]["endCursor"]
