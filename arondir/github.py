"""Controller-side GitHub API operations."""
from collections.abc import Collection
import json
import re
import subprocess
import time
from urllib.parse import parse_qs, quote, urlencode

from .github_auth import GitHubError, MissingInstallationError, github_env

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", re.ASCII)
SOURCE = re.compile(
    r"https://github\.com/(?P<repo>[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)/"
    r"(?P<kind>issues|pull)/(?P<number>[1-9][0-9]*)(?P<anchor>#[a-z-]+[1-9][0-9]*)?",
    re.ASCII,
)
SHA = re.compile(r"[a-f0-9]{40}")
REST_PAGE_SIZE = 100
MAX_REST_PAGES = 20
_REVIEW_REPO_BATCH = 20
_REVIEW_PAGE_SIZE = 100
_REVIEW_PAGE_LIMIT = 20
_MAX_CLOSING_ISSUE_CANDIDATES = 20
_MAX_CLOSING_TEXT_CHARS = 128 * 1024
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})([^\n]*)$")
_ISSUE_REF_TARGET = (
    r"(?:(?P<ref_repo>[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9_.-]+)#(?P<repo_num>[1-9][0-9]*)"
    r"|#(?P<local_num>[1-9][0-9]*)"
    r"|https://github\.com/(?P<url_repo>[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9_.-]+)/issues/(?P<url_num>[1-9][0-9]*))"
)
_CLOSING_KEYWORD_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[:\s]+" + _ISSUE_REF_TARGET
)
_REFERENCED_KEYWORD_RE = re.compile(
    r"(?i)\b(?:ref|refs|references|part\s+of|relates\s+to|see)\b[:\s]+" + _ISSUE_REF_TARGET
)


def _strip_inline_code_line(line: str) -> str:
    """Linear-time O(N) removal of inline backtick spans and inline ~~~...~~~ spans on one line."""
    tokens: list[tuple[int, int, str, int]] = []
    n = len(line)
    i = 0
    while i < n:
        ch = line[i]
        if ch == "`" or ch == "~":
            j = i + 1
            while j < n and line[j] == ch:
                j += 1
            run_len = j - i
            if ch == "`" or run_len >= 3:
                tokens.append((i, j, ch, run_len))
            i = j
        else:
            i += 1
    if not tokens:
        return line

    next_match: dict[int, int] = {}
    last_by_key: dict[tuple[str, int], int] = {}
    for idx in range(len(tokens) - 1, -1, -1):
        key = (tokens[idx][2], tokens[idx][3])
        if key in last_by_key:
            next_match[idx] = last_by_key[key]
        last_by_key[key] = idx

    out: list[str] = []
    pos = 0
    idx = 0
    while idx < len(tokens):
        start, end, _, _ = tokens[idx]
        closer = next_match.get(idx)
        if closer is not None:
            if start > pos:
                out.append(line[pos:start])
            out.append("\x00")
            pos = tokens[closer][1]
            idx = closer + 1
        else:
            idx += 1
    if pos < n:
        out.append(line[pos:])
    return "".join(out)


def _strip_markdown_code(text: str, *, max_chars: int = _MAX_CLOSING_TEXT_CHARS) -> str:
    """Linear-time O(N) removal of fenced and inline Markdown code from bounded text."""
    bounded = text[:max_chars]
    out_lines: list[str] = []
    fence_char = ""
    fence_len = 0
    for raw_line in bounded.splitlines(keepends=True):
        stripped_nl = raw_line.rstrip("\r\n")
        if fence_char:
            close_match = _FENCE_OPEN_RE.match(stripped_nl)
            if (
                close_match
                and close_match.group(1)[0] == fence_char
                and len(close_match.group(1)) >= fence_len
                and not close_match.group(2).strip()
            ):
                fence_char = ""
                fence_len = 0
                out_lines.append("\x00\n")
            continue
        open_match = _FENCE_OPEN_RE.match(stripped_nl)
        if open_match:
            marker = open_match.group(1)
            rest = open_match.group(2)
            # A backtick info string cannot contain backticks in CommonMark; treat inline `...` on that line normally.
            if marker[0] == "~" and marker in rest:
                out_lines.append(_strip_inline_code_line(raw_line))
                continue
            if marker[0] == "`" and "`" in rest:
                out_lines.append(_strip_inline_code_line(raw_line))
                continue
            fence_char = marker[0]
            fence_len = len(marker)
            out_lines.append("\x00\n")
            continue
        out_lines.append(_strip_inline_code_line(raw_line))
    return "".join(out_lines)


def _parse_issue_numbers(pattern: re.Pattern[str], repo: str, *texts: str | None) -> list[int]:
    """Return deduplicated same-repository issue numbers matching keyword pattern."""
    repo_cf = repo.casefold()
    seen = set()
    numbers = []
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        cleaned = _strip_markdown_code(text)
        for match in pattern.finditer(cleaned):
            ref_repo = match.group("ref_repo")
            url_repo = match.group("url_repo")
            if ref_repo is not None:
                if ref_repo.casefold() != repo_cf:
                    continue
                num = int(match.group("repo_num"))
            elif url_repo is not None:
                if url_repo.casefold() != repo_cf:
                    continue
                num = int(match.group("url_num"))
            else:
                num = int(match.group("local_num"))
            if num not in seen:
                seen.add(num)
                numbers.append(num)
    return numbers


def parse_closing_issue_numbers(repo: str, *texts: str | None) -> list[int]:
    """Return deduplicated same-repository issue numbers from closing keywords."""
    return _parse_issue_numbers(_CLOSING_KEYWORD_RE, repo, *texts)


def parse_referenced_issue_numbers(repo: str, *texts: str | None) -> list[int]:
    """Return deduplicated same-repository issue numbers from non-closing reference keywords."""
    return _parse_issue_numbers(_REFERENCED_KEYWORD_RE, repo, *texts)


def _normalize_issue_comment(comment: dict) -> dict:
    user = comment.get("user")
    author = comment.get("author")
    if isinstance(user, dict):
        login = user.get("login") or ""
    elif isinstance(author, dict):
        login = author.get("login") or ""
    elif isinstance(author, str):
        login = author
    else:
        login = ""
    return {
        "id": comment.get("id"),
        "author": str(login),
        "created_at": str(comment.get("created_at") or comment.get("createdAt") or ""),
        "body": str(comment.get("body") or ""),
    }


def _normalize_closing_issue(repo: str, num: int, data: dict, raw_labels, raw_comments) -> dict:
    labels = []
    for label in raw_labels or []:
        if isinstance(label, dict) and label.get("name"):
            labels.append(str(label["name"]))
        elif isinstance(label, str) and label:
            labels.append(label)
    comments = [
        _normalize_issue_comment(comment)
        for comment in (raw_comments or [])
        if isinstance(comment, dict)
    ]
    return {
        "number": int(data.get("number") or num),
        "url": str(data.get("html_url") or data.get("url") or f"https://github.com/{repo}/issues/{num}"),
        "title": str(data.get("title") or ""),
        "state": str(data.get("state") or "").lower(),
        "updated_at": str(data.get("updated_at") or data.get("updatedAt") or ""),
        "labels": labels,
        "body": str(data.get("body") or ""),
        "comments": comments,
    }


def _closing_issues_json_bytes(issues: list[dict]) -> int:
    return len(json.dumps(issues).encode("utf-8"))


def _bound_closing_issues(issues: list[dict], max_bytes: int = 24 * 1024) -> list[dict]:
    """Cap closing issues at 5 entries and max_bytes UTF-8 serialized JSON."""
    marker = "\n...[truncated]"
    bounded = [
        {
            **issue,
            "labels": list(issue.get("labels") or []),
            "comments": list(issue.get("comments") or []),
            "body": str(issue.get("body") or ""),
        }
        for issue in issues[:5]
    ]
    while bounded and _closing_issues_json_bytes(bounded) > max_bytes:
        with_comments = [item for item in bounded if item["comments"]]
        if with_comments:
            most = max(with_comments, key=lambda item: len(item["comments"]))
            most["comments"].pop(0)
            continue
        longest = max(bounded, key=lambda item: len(item["body"]))
        body = longest["body"]
        if not body:
            bounded.pop()
            continue
        raw = body[:-len(marker)] if body.endswith(marker) else body
        if not raw:
            longest["body"] = ""
            continue
        longest["body"] = marker
        if _closing_issues_json_bytes(bounded) <= max_bytes:
            lo, hi, best = 0, len(raw) - 1, 0
            while lo <= hi:
                mid = (lo + hi) // 2
                longest["body"] = raw[:mid] + marker
                if _closing_issues_json_bytes(bounded) <= max_bytes:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            longest["body"] = raw[:best] + marker
            break
        if len(body) <= len(marker):
            longest["body"] = ""
    return bounded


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
    headers, _, body = output.replace("\r\n", "\n").partition("\n\n")
    if not re.match(r"HTTP/[\d.]+ 200\b", headers):
        raise GitHubError("Invalid GitHub pagination headers")
    try:
        page = json.loads(body)
    except ValueError:
        raise GitHubError("Invalid paginated GitHub response") from None
    if key is not None:
        page = page.get(key) if isinstance(page, dict) else None
    if (not isinstance(page, list) or len(page) > REST_PAGE_SIZE
            or not all(isinstance(item, dict) for item in page)):
        raise GitHubError("Unexpected paginated GitHub response shape")
    return page, _next_cursor(headers)


def _next_cursor(headers):
    # GitHub can rewrite /repos/owner/name to /repositories/id. Carry only
    # pagination values back to the original endpoint, filters and page size.
    for line in headers.splitlines():
        if not line.lower().startswith("link:"):
            continue
        for link in re.split(r",\s*(?=<)", line[5:]):
            if not re.search(r';\s*rel\s*=\s*"?next\b', link, re.I):
                continue
            match = re.match(r'\s*<https://api\.github\.com/[^?<>]+\?([^<>#]+)>;', link)
            if not match:
                raise GitHubError("Invalid GitHub pagination link")
            query = parse_qs(match[1], keep_blank_values=True)
            cursor = {}
            for name in ("page", "after", "before"):
                if name in query:
                    if len(query[name]) != 1 or not query[name][0]:
                        raise GitHubError("Invalid GitHub pagination cursor")
                    cursor[name] = query[name][0]
            if not cursor or ("page" in cursor and not re.fullmatch("[1-9][0-9]*", cursor["page"])):
                raise GitHubError("Invalid GitHub pagination cursor")
            return cursor
    return None


_ENDPOINT_PATTERNS = (
    (re.compile(r"repos/[^/]+/[^/]+"), "repository"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls/[0-9]+"), "pull"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls"), "pulls"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls/[0-9]+/merge"), "merge_pull"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls/[0-9]+/reviews"), "reviews"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls/[0-9]+/comments/[0-9]+/replies"), "review_reply"),
    (re.compile(r"repos/[^/]+/[^/]+/issues/[0-9]+/comments"), "issue_comments"),
    (re.compile(r"repos/[^/]+/[^/]+/collaborators/[^/]+/permission"), "collaborator_permission"),
    (re.compile(r"repos/[^/]+/[^/]+/actions/runs/[0-9]+"), "actions_run"),
    (re.compile(r"repos/[^/]+/[^/]+/actions/runs/[0-9]+/rerun-failed-jobs"), "rerun_failed_jobs"),
)


def _infer_endpoint(path: str) -> str | None:
    base = path.split("?", 1)[0].strip("/")
    if base in ("graphql", "user"):
        return base
    for pattern, name in _ENDPOINT_PATTERNS:
        if pattern.fullmatch(base):
            return name
    return None


def _infer_owner(path: str, payload=None) -> str | None:
    base = path.split("?", 1)[0].strip("/")
    parts = base.split("/")
    if len(parts) >= 2 and parts[0] in {"repos", "orgs", "users"} and parts[1]:
        return parts[1].lower()
    if base == "graphql" and isinstance(payload, dict):
        variables = payload.get("variables")
        if isinstance(variables, dict):
            for key in ("owner", "owner0"):
                owner = variables.get(key)
                if isinstance(owner, str) and owner:
                    return owner.lower()
            inp = variables.get("input")
            if isinstance(inp, dict):
                branch = inp.get("branch")
                if isinstance(branch, dict):
                    rwo = branch.get("repositoryNameWithOwner")
                    if isinstance(rwo, str) and "/" in rwo:
                        return rwo.split("/", 1)[0].lower()
    return None


def _valid_repo_name(value):
    return isinstance(value, str) and bool(REPO.fullmatch(value)) and value.split("/", 1)[1] not in {".", ".."}


class GitHub:
    def __init__(self, timeout=90, *, emit=lambda *args, **kwargs: None, app=None):
        self.timeout = timeout
        self.emit = emit
        self.app = app

    def _run(self, argv, operation, *, endpoint=None, timeout=None, owner=None, installation_id=None, **kwargs):
        started = time.monotonic()
        fields = {"endpoint": endpoint} if endpoint else {}
        try:
            env = github_env(self.app, owner=owner, installation_id=installation_id)
        except GitHubError as exc:
            self.emit("github", operation=operation, elapsed=round(time.monotonic() - started, 3),
                      reason=str(exc), **fields)
            raise
        try:
            result = subprocess.run(argv, capture_output=True, text=True, cwd="/", env=env,
                                    timeout=self.timeout if timeout is None else timeout, **kwargs)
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

    def api(self, path, payload=None, *, method=None, accept=None, endpoint=None, include=False, timeout=None,
            partial_graphql=False, owner=None, installation_id=None):
        argv = ["gh", "api", "--hostname", "github.com", path]
        if accept:
            argv += ["-H", f"Accept: {accept}"]
        if payload is not None:
            argv += ["--method", method or "POST", "--input", "-"]
        elif method:
            argv += ["--method", method]
        if include:
            argv.append("--include")
        operation = method or ("POST" if payload is not None else "GET")
        resolved_owner = owner if owner is not None else _infer_owner(path, payload)
        result = self._run(
            argv, operation, endpoint=endpoint or _infer_endpoint(path), timeout=timeout,
            owner=resolved_owner, installation_id=installation_id,
            input=json.dumps(payload) if payload is not None else "",
        )
        if result.returncode:
            if partial_graphql and path == "graphql":
                # gh reports a nonzero exit even for per-field errors. Only
                # discovery can consume partial data, after inspecting each alias.
                try:
                    partial = json.loads(result.stdout)
                except ValueError:
                    partial = None
                if isinstance(partial, dict) and partial.get("errors") and isinstance(partial.get("data"), dict):
                    return partial
            _, detail = _failure(result)
            if endpoint:
                detail = f"{endpoint}, {detail}"
            raise GitHubError(f"GitHub {operation} failed ({detail})")
        if accept or include:
            return result.stdout
        return json.loads(result.stdout) if result.stdout.strip() else None

    def _items(self, path, *, endpoint, key=None, **filters):
        # A partial list could hide a failed check or an already posted reply.
        # Limit the requests themselves and share one deadline across pages.
        deadline = time.monotonic() + self.timeout
        cursor = {}
        seen = set()
        items = []
        for page_number in range(1, MAX_REST_PAGES + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GitHubError(f"GitHub {endpoint} pagination timed out")
            query = urlencode({**filters, "per_page": REST_PAGE_SIZE, **cursor})
            output = self.api(f"{path}?{query}", endpoint=endpoint, include=True, timeout=remaining)
            page, following = _page_items(output, key)
            for item in page:
                ident = item.get("id")
                if endpoint in {"issue_comments", "review_comments"}:
                    # These two endpoints guarantee ascending, unique IDs.
                    if type(ident) is not int or (items and ident <= items[-1]["id"]):
                        raise GitHubError(f"GitHub {endpoint} returned invalid comment order")
                elif ident is not None:
                    if not isinstance(ident, (int, str)):
                        raise GitHubError(f"GitHub {endpoint} returned an invalid item ID")
                    if ident in seen:
                        raise GitHubError(f"GitHub {endpoint} returned a duplicate item")
                    seen.add(ident)
                items.append(item)
            if following is None:
                return items
            if (not page or following == cursor
                    or ("page" in following and following["page"] != str(page_number + 1))):
                raise GitHubError(f"GitHub {endpoint} pagination did not advance")
            cursor = following
        raise GitHubError(f"GitHub {endpoint} exceeded the page limit ({MAX_REST_PAGES})")

    def repository(self, repo):
        return self.api(f"repos/{repo}")

    def probe_repository(self, repo):
        if not _valid_repo_name(repo):
            return "transient", None
        try:
            data = self.repository(repo)
        except MissingInstallationError:
            return "transient", None
        except GitHubError as error:
            if "HTTP 404" in str(error) or "HTTP 410" in str(error):
                return "not_found", None
            return "transient", None
        if not isinstance(data, dict):
            return "transient", None
        actual = data.get("full_name")
        if not _valid_repo_name(actual):
            return "transient", None
        if actual.lower() != repo.lower():
            return "renamed", actual
        return "ok", None

    def owner_repos(self, owner):
        """Exact repo names visible to this identity, org first then user."""
        items = None
        for endpoint, path in (("owner_repos", f"orgs/{owner}/repos"), ("owner_repos", f"users/{owner}/repos")):
            try:
                items = self._items(path, endpoint=endpoint, sort="full_name", direction="asc")
                break
            except GitHubError as error:
                # Only a 404 means "not an org"; other failures must surface.
                if "HTTP 404" not in str(error):
                    raise
                continue
        if items is None:
            raise GitHubError(f"GitHub owner_repos failed for {owner}")
        repos = []
        for item in items:
            name = item.get("full_name") if isinstance(item, dict) else None
            if isinstance(name, str) and REPO.fullmatch(name) and name.split("/")[1] not in {".", ".."}:
                if name.lower() not in repos:
                    repos.append(name.lower())
        return repos

    def login(self):
        if self.app:
            return self.app.login()
        return self.api("user")["login"]

    def assigned_issue_urls(self, scope, login):
        flag, value = ("--owner", scope[:-2]) if scope.endswith("/*") else ("--repo", scope)
        owner = scope.split("/", 1)[0]
        limit = 1000
        command = ["gh", "search", "issues", flag, value, "--assignee", login, "--state", "open",
                   "--sort", "created", "--order", "asc", "--limit", str(limit), "--json", "url,createdAt"]
        urls = []
        since = None
        while True:
            result = self._run(
                command + (["--created", ">=" + since] if since else []), "assigned issues", owner=owner,
            )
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
        return self._review_search("--review-requested", login)

    def open_review_pulls(self, repos, *, progress=None, capacity=None, repo_issues=None):
        """Resume bounded discovery windows. URLs are only hints for a live PR read."""
        urls, failed = {}, set()
        deadline = time.monotonic() + self.timeout
        # Reserve a complete page before advancing any repository's cursor.
        budgets = dict.fromkeys(repos, _REVIEW_PAGE_LIMIT)
        if capacity is not None:
            for repo in repos:
                budgets[repo] = min(_REVIEW_PAGE_LIMIT, capacity[repo] // _REVIEW_PAGE_SIZE)
            repos = [repo for repo in repos if budgets[repo] > 0]
        cursors = progress.setdefault("cursors", {}) if progress is not None else {}
        if progress is not None and (resume := progress.pop("next_repo", None)) in repos:
            index = repos.index(resume)
            repos = repos[index:] + repos[:index]
        batches = []
        if self.app is not None:
            grouped = {}
            for repo in repos:
                try:
                    inst_id = self.app.installation_id_for(repo)
                except MissingInstallationError:
                    cursors.pop(repo, None)
                    failed.add(repo)
                    continue
                grouped.setdefault(inst_id, []).append(repo)
            for inst_id, group_repos in grouped.items():
                for offset in range(0, len(group_repos), _REVIEW_REPO_BATCH):
                    batches.append((inst_id, group_repos[offset:offset + _REVIEW_REPO_BATCH]))
        else:
            for offset in range(0, len(repos), _REVIEW_REPO_BATCH):
                batches.append((None, repos[offset:offset + _REVIEW_REPO_BATCH]))
        for batch_index, (inst_id, batch) in enumerate(batches):
            pending = {repo: cursors.get(repo) for repo in batch}
            seen = {repo: {cursor} for repo, cursor in pending.items()}
            for page_index in range(_REVIEW_PAGE_LIMIT):
                if not pending:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    failed.update(pending)
                    for _, rest_batch in batches[batch_index + 1:]:
                        failed.update(rest_batch)
                    # Give untouched batches first use of the next scan's budget.
                    if progress is not None:
                        next_batch = (batch_index + 1) % len(batches) if page_index else batch_index
                        progress["next_repo"] = batches[next_batch][1][0]
                    return list(urls), failed
                try:
                    data, rejected = self._review_pull_page(pending, timeout=remaining, installation_id=inst_id)
                except (GitHubError, ValueError):
                    failed.update(pending)
                    break
                following = {}
                for i, repo in enumerate(pending):
                    # Invalid or rejected cursors restart at the newest page next time.
                    cursors.pop(repo, None)
                    alias = f"r{i}"
                    result = data.get(alias)
                    if alias in rejected:
                        if repo_issues is not None and "NOT_FOUND" in rejected[alias]:
                            repo_issues[repo] = ("not_found", None)
                        failed.add(repo)
                        continue
                    if not isinstance(result, dict):
                        failed.add(repo)
                        continue
                    actual = result.get("nameWithOwner")
                    if not isinstance(actual, str) or actual.lower() != repo:
                        if repo_issues is not None and _valid_repo_name(actual):
                            repo_issues[repo] = ("renamed", actual)
                        failed.add(repo)
                        continue
                    if not isinstance(result.get("pullRequests"), dict):
                        failed.add(repo)
                        continue
                    pulls = result["pullRequests"]
                    nodes, page = pulls.get("nodes"), pulls.get("pageInfo")
                    if (not isinstance(nodes, list) or len(nodes) > _REVIEW_PAGE_SIZE or not isinstance(page, dict)
                            or type(page.get("hasNextPage")) is not bool
                            or any(not isinstance(node, dict) or type(node.get("number")) is not int
                                   or node["number"] < 1 for node in nodes)):
                        failed.add(repo)
                        continue
                    for node in nodes:
                        urls[f"https://github.com/{repo}/pull/{node['number']}"] = None
                    if page["hasNextPage"]:
                        # The connection cursor identifies an edge even when
                        # multiple PRs have the same creation timestamp.
                        cursor = page.get("endCursor")
                        if not nodes or not isinstance(cursor, str) or not cursor or cursor in seen[repo]:
                            failed.add(repo)
                            continue
                        seen[repo].add(cursor)
                        cursors[repo] = cursor
                        if page_index + 1 < budgets[repo]:
                            following[repo] = cursor
                        elif progress is None:
                            failed.add(repo)
                pending = following
        return list(urls), failed

    def _review_pull_page(self, pending, *, timeout, installation_id=None):
        fields, params, variables = [], [], {}
        for i, (repo, after) in enumerate(pending.items()):
            owner, name = repo.split("/")
            params.append(f"$owner{i}:String!,$name{i}:String!,$after{i}:String")
            variables.update({f"owner{i}": owner, f"name{i}": name, f"after{i}": after})
            fields.append(f"""r{i}: repository(owner:$owner{i}, name:$name{i}) {{
              nameWithOwner
              pullRequests(states: [OPEN], first:{_REVIEW_PAGE_SIZE}, after:$after{i},
                           orderBy:{{field:CREATED_AT,direction:DESC}}) {{
                nodes {{ number }} pageInfo {{ hasNextPage endCursor }}
              }}
            }}""")
        query = "query(" + ",".join(params) + ") { " + " ".join(fields) + " }"
        extra = {"installation_id": installation_id} if installation_id is not None else {}
        response = self.api(
            "graphql", {"query": query, "variables": variables}, partial_graphql=True, timeout=timeout, **extra,
        )
        if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
            raise GitHubError("Invalid open PR discovery response")
        errors = response.get("errors", [])
        aliases = {f"r{i}" for i in range(len(pending))}
        if not isinstance(errors, list) or any(
            not isinstance(error, dict) or not isinstance(error.get("path"), list)
            or not error["path"] or not isinstance(error["path"][0], str) or error["path"][0] not in aliases
            for error in errors
        ):
            raise GitHubError("Cannot attribute open PR discovery error to a repository")
        rejected = {}
        for error in errors:
            types = rejected.setdefault(error["path"][0], set())
            if len(error["path"]) == 1 and isinstance(error.get("type"), str):
                types.add(error["type"])
        return response["data"], rejected

    def review_command_pulls(self, slug):
        # A text search also finds app slugs that GitHub doesn't resolve as user mentions.
        return self._review_search("--match", "comments", f'"{slug}"')

    def _review_search(self, *query):
        argv = [
            "gh", "search", "prs", *query, "--state", "open",
            "--limit", "1000", "--sort", "updated", "--json", "url",
        ]
        inst_ids = self.app.all_installation_ids() if self.app else []
        if len(inst_ids) > 1:
            urls = []
            for inst_id in inst_ids:
                result = self._run(argv, "review requests", installation_id=inst_id)
                if result.returncode:
                    _, detail = _failure(result)
                    raise GitHubError(
                        f"GitHub review request discovery failed for installation {inst_id} ({detail})"
                    )
                urls.extend(item["url"] for item in json.loads(result.stdout))
            return list(dict.fromkeys(urls))
        result = self._run(argv, "review requests")
        if result.returncode:
            raise GitHubError("GitHub review request discovery failed")
        return [item["url"] for item in json.loads(result.stdout)]

    def can_command_review(self, repo, user):
        login = user.get("login") or ""
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", login) or type(user.get("id")) is not int:
            return False
        try:
            data = self.api(f"repos/{repo}/collaborators/{login}/permission")
        except GitHubError as error:
            if "HTTP 404" in str(error):
                return False
            raise
        # A login may have changed hands since this comment was written.
        return ((data.get("user") or {}).get("id") == user["id"]
                and data.get("permission") in {"write", "maintain", "admin"})

    def review_activity(self, ids, login, *, installation_id=None):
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
        extra = {"installation_id": installation_id} if installation_id is not None else {}
        for start in range(0, len(ids), 50):
            result = self.api("graphql", {"query": query, "variables": {"ids": ids[start:start + 50]}}, **extra)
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
        return self._items(f"repos/{repo}/issues", endpoint="assignments", state="open", assignee=login,
                           sort="created", direction="asc")

    def assigned(self, repo, login):
        return [item for item in self._assigned_items(repo, login) if "pull_request" not in item]

    def assigned_pull_numbers(self, repo, login):
        items = self._assigned_items(repo, login)
        prefix = "https://api.github.com/repos/"
        for item in items:
            repo_url = item.get("repository_url") if isinstance(item, dict) else None
            if isinstance(repo_url, str) and repo_url.startswith(prefix):
                actual = repo_url[len(prefix):].rstrip("/")
                if _valid_repo_name(actual) and actual.lower() != repo.lower():
                    raise GitHubError(f"Repository {repo} was renamed to {actual}")
        return [item["number"] for item in items if "pull_request" in item]

    def comments(self, repo, number, *, since: str | None = None):
        filters = {"since": since} if isinstance(since, str) and since.strip() else {}
        return self._items(f"repos/{repo}/issues/{number}/comments", endpoint="issue_comments", **filters)

    def comment(self, repo, number, body):
        return self.api(f"repos/{repo}/issues/{number}/comments", {"body": body})

    def update_issue_comment(self, repo, comment_id, body):
        if type(comment_id) is not int or comment_id <= 0:
            raise ValueError("Invalid GitHub comment ID")
        return self.api(f"repos/{repo}/issues/comments/{comment_id}", {"body": body},
                        method="PATCH", endpoint="issue_comment_update")

    def comment_reactions(self, repo, comment_id):
        return self._items(f"repos/{repo}/issues/comments/{comment_id}/reactions",
                           endpoint="comment_reactions")

    def react_to_comment(self, repo, comment_id, content):
        # PR conversation comments use the issue comment API. GitHub returns
        # the same reaction if the previous POST succeeded but its reply was lost.
        return self.api(f"repos/{repo}/issues/comments/{comment_id}/reactions", {"content": content},
                        endpoint="review_command_reaction", timeout=min(10, self.timeout))

    def react_to_issue(self, repo, number, content):
        output = self.api(
            f"repos/{repo}/issues/{number}/reactions",
            {"content": content},
            endpoint="review_pr_reaction",
            include=True,
            timeout=min(10, self.timeout),
        )
        headers, _, body = output.replace("\r\n", "\n").partition("\n\n")
        match = re.match(r"HTTP/[\d.]+ (\d{3})\b", headers)
        status = int(match[1]) if match else None
        try:
            data = json.loads(body)
        except ValueError:
            raise GitHubError("Unexpected GitHub reaction response") from None
        if not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] <= 0:
            raise GitHubError("Unexpected GitHub reaction response")
        return {"id": data["id"], "created": status == 201}

    def delete_issue_reaction(self, repo, number, reaction_id):
        if type(reaction_id) is not int or reaction_id <= 0:
            raise ValueError("Invalid GitHub reaction ID")
        return self.api(
            f"repos/{repo}/issues/{number}/reactions/{reaction_id}",
            method="DELETE",
            endpoint="review_pr_reaction_delete",
            timeout=min(10, self.timeout),
        )

    def issue_reactions(self, repo, number, content="eyes"):
        return self._items(f"repos/{repo}/issues/{number}/reactions", endpoint="issue_reactions", content=content)

    def add_label(self, repo: str, number: int, label: str) -> None:
        self.api(f"repos/{repo}/issues/{number}/labels", {"labels": [label]}, endpoint="issue_labels")

    def remove_label(self, repo: str, number: int, label: str) -> None:
        self.api(
            f"repos/{repo}/issues/{number}/labels/{quote(label, safe='')}",
            method="DELETE",
            endpoint="issue_label_remove",
        )

    def pull(self, repo, number):
        return self.api(f"repos/{repo}/pulls/{number}")

    def pull_files(self, repo: str, number: int) -> list[dict]:
        return self._items(f"repos/{repo}/pulls/{number}/files", endpoint="pulls.files")

    def open_pull(self, repo, branch, base):
        candidates = self._items(f"repos/{repo}/pulls", endpoint="pulls", state="all",
                                 head=f"{repo.split('/')[0]}:{branch}", sort="created", direction="asc")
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
        return self._items(f"repos/{repo}/pulls/{number}/reviews", endpoint="reviews")

    def review_comments(self, repo, number):
        return self._items(f"repos/{repo}/pulls/{number}/comments", endpoint="review_comments")

    def review(self, repo, number, payload):
        return self.api(f"repos/{repo}/pulls/{number}/reviews", payload)

    def reply(self, repo, number, comment_id, body):
        return self.api(f"repos/{repo}/pulls/{number}/comments/{comment_id}/replies", {"body": body})

    def checks(self, repo, sha):
        # Check runs and legacy commit statuses both contribute to the rollup.
        base = f"repos/{repo}/commits/{sha}"
        items = self._items(f"{base}/check-runs", endpoint="check_runs", key="check_runs", filter="latest")
        items.extend(self._items(f"{base}/status", endpoint="statuses", key="statuses"))
        return items

    def review_check_runs(self, repo, sha, name, app_id):
        # A newer run with the same name can hide a receipt from the latest-only rollup.
        return self._items(f"repos/{repo}/commits/{sha}/check-runs", endpoint="check_runs",
                           key="check_runs", filter="all", check_name=name, app_id=app_id)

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
                ["gh", "run", "view", match[1], "--repo", f"github.com/{repo}", "--log-failed"],
                "logs", owner=repo.split("/", 1)[0],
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
        return self._items(f"repos/{repo}/issues/{number}/timeline", endpoint="timeline")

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

    def resolve_thread(self, thread_id, *, repo=None):
        query = """mutation($id:ID!) {
          resolveReviewThread(input:{threadId:$id}) { thread { isResolved } }
        }"""
        owner = repo.split("/", 1)[0] if isinstance(repo, str) and "/" in repo else None
        extra = {"owner": owner} if owner else {}
        response = self.api("graphql", {"query": query, "variables": {"id": thread_id}}, **extra)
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
        rules = self._items(f"repos/{repo}/rules/branches/{base}", endpoint="branch_rules")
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

    def _fetch_issues_by_number(self, repo: str, numbers: Collection[int], *, limit: int = 5) -> list[dict]:
        if limit <= 0:
            return []
        candidates = list(dict.fromkeys(num for num in numbers if type(num) is int and num >= 1))[:_MAX_CLOSING_ISSUE_CANDIDATES]
        if not candidates:
            return []
        owner, name = repo.split("/")
        repo_cf = repo.casefold()
        aliases = {f"i{idx}": num for idx, num in enumerate(candidates)}
        selections = "\n".join(
            f"""            {alias}: issue(number: {num}) {{
              number url title body state updatedAt
              repository {{ nameWithOwner }}
              labels(first: 20) {{ nodes {{ name }} }}
              comments(first: 20) {{ nodes {{ id author {{ login }} body createdAt }} }}
            }}"""
            for alias, num in aliases.items()
        )
        batch_query = (
            "query($owner: String!, $name: String!) {\n"
            "          repository(owner: $owner, name: $name) {\n"
            f"{selections}\n"
            "          }\n"
            "        }"
        )
        batch_response = self.api(
            "graphql",
            {
                "query": batch_query,
                "variables": {"owner": owner, "name": name},
            },
            partial_graphql=True,
        )
        if not isinstance(batch_response, dict) or not isinstance(batch_response.get("data"), dict):
            raise GitHubError("Invalid GraphQL response fetching issues")
        raw_errors = batch_response.get("errors")
        if raw_errors is not None and not isinstance(raw_errors, list):
            raise GitHubError("Invalid GraphQL errors fetching issues")
        batch_errors = raw_errors or []
        for err in batch_errors:
            path = err.get("path") if isinstance(err, dict) else None
            err_type = err.get("type") if isinstance(err, dict) else None
            is_alias_not_found = (
                err_type == "NOT_FOUND"
                and isinstance(path, list)
                and len(path) == 2
                and path[0] == "repository"
                and path[1] in aliases
            )
            if not is_alias_not_found:
                message = err.get("message") if isinstance(err, dict) else str(err)
                raise GitHubError(f"GitHub GraphQL error fetching issues: {message}")
        repo_node = batch_response["data"].get("repository")
        if not isinstance(repo_node, dict):
            raise GitHubError("Invalid GraphQL response fetching issues")
        fetched = []
        for alias, num in aliases.items():
            node = repo_node.get(alias)
            if not isinstance(node, dict):
                continue
            node_repo = (node.get("repository") or {}).get("nameWithOwner") or ""
            if node_repo.casefold() != repo_cf:
                continue
            node_url = node.get("url") or ""
            if node_url:
                matched = SOURCE.match(node_url)
                if matched and (matched["kind"] != "issues" or matched["repo"].casefold() != repo_cf):
                    continue
            fetched.append(_normalize_closing_issue(
                repo,
                num,
                node,
                (node.get("labels") or {}).get("nodes"),
                (node.get("comments") or {}).get("nodes"),
            ))
            if len(fetched) >= limit:
                break
        return fetched

    def closing_issues(self, repo: str, number: int, pull: dict | None = None) -> list[dict]:
        """Fetch up to 5 bounded same-repository issues closed by a pull request."""
        owner, name = repo.split("/")
        query = """query($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              closingIssuesReferences(first: 20) {
                nodes {
                  number url title body state updatedAt
                  repository { nameWithOwner }
                  labels(first: 20) { nodes { name } }
                  comments(first: 20) { nodes { id author { login } body createdAt } }
                }
              }
            }
          }
        }"""
        response = self.api("graphql", {"query": query, "variables": {
            "owner": owner, "name": name, "number": int(number),
        }})
        data = (response or {}).get("data") or {}
        pull_node = (data.get("repository") or {}).get("pullRequest") or {}
        nodes = (pull_node.get("closingIssuesReferences") or {}).get("nodes") or []
        collected = []
        seen = set()
        repo_cf = repo.casefold()
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_repo = (node.get("repository") or {}).get("nameWithOwner") or ""
            if node_repo.casefold() != repo_cf:
                continue
            num = node.get("number")
            if type(num) is not int or num < 1 or num in seen:
                continue
            seen.add(num)
            collected.append(_normalize_closing_issue(
                repo,
                num,
                node,
                (node.get("labels") or {}).get("nodes"),
                (node.get("comments") or {}).get("nodes"),
            ))
            if len(collected) >= 5:
                break
        if len(collected) < 5 and isinstance(pull, dict):
            candidates = [
                num
                for num in parse_closing_issue_numbers(repo, pull.get("title"), pull.get("body"))
                if num not in seen
            ]
            if candidates:
                collected.extend(self._fetch_issues_by_number(repo, candidates, limit=5 - len(collected)))
        return _bound_closing_issues(collected)

    def referenced_issues(
        self,
        repo: str,
        number: int,
        pull: dict | None = None,
        *,
        exclude_numbers: Collection[int] = (),
    ) -> list[dict]:
        """Fetch up to 5 bounded same-repository issues referenced without closing keywords."""
        if pull is None:
            pull = self.pull(repo, number)
        if not isinstance(pull, dict):
            return []
        excluded = set(exclude_numbers)
        candidates = [
            num
            for num in parse_referenced_issue_numbers(repo, pull.get("title"), pull.get("body"))
            if num not in excluded
        ]
        if not candidates:
            return []
        return _bound_closing_issues(self._fetch_issues_by_number(repo, candidates, limit=5))
