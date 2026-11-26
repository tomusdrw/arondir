"""Target checkout boundaries for repository work and authenticated publication."""
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .github import SHA


class TargetGitError(RuntimeError):
    pass


class TargetGit:
    def __init__(self, root, repo, owner, timeout=90, *, emit=lambda *args, **kwargs: None):
        self.root = Path(root)
        self.repo = repo
        self.owner = owner
        self.timeout = timeout
        self.emit = emit
        self.control = self.root / "controller"
        self.work = self.root / "work"
        self.remote = f"https://github.com/{repo}.git"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def git(self, *args, cwd=None, soft=False):
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        env.update(
            GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
            GIT_TERMINAL_PROMPT="0",
        )
        argv = [
            "git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never",
            "-c", "protocol.https.allow=always", "-c", "http.followRedirects=false",
            "-c", "core.protectNTFS=true", "-c", "core.protectHFS=true", "-c", "credential.helper=",
            "-c", "credential.helper=!gh auth git-credential",
            "-c", f"user.name={self.owner}", "-c", f"user.email={self.owner}@users.noreply.github.com",
            "-c", "commit.gpgsign=false", "-c", "core.fsmonitor=false", *args,
        ]
        start = time.monotonic()
        try:
            result = subprocess.run(argv, cwd=cwd or self.control, env=env, capture_output=True,
                                    timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.emit("target_git", operation=args[0], elapsed=round(time.monotonic() - start, 3), reason="timeout")
            raise TargetGitError(f"Git {args[0]} timed out") from None
        detail = result.stderr.decode(errors="replace")[-1200:].strip()
        detail = detail.replace(self.remote, "[remote]").replace(str(self.root), "[checkout]").replace(
            str(Path.home()), "[home]",
        )
        detail = re.sub(r"(?:https?://\S+|(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+)", "[redacted]", detail)
        self.emit("target_git", operation=args[0], elapsed=round(time.monotonic() - start, 3),
                  exit_status=result.returncode, **({"reason": detail} if result.returncode and detail else {}))
        if result.returncode and not soft:
            raise TargetGitError(f"Git {args[0]} exited with status {result.returncode}: {detail}")
        return result.returncode, result.stdout

    def text(self, *args, **kwargs):
        return self.git(*args, **kwargs)[1].decode("utf-8", errors="replace").strip()

    def init(self):
        if not (self.control / ".git").is_dir():
            self.control.mkdir(mode=0o700, exist_ok=True)
            self.git("init", "--template=", "--quiet")

    def branch_ref(self, branch):
        candidate = f"refs/heads/{branch}"
        if self.git("check-ref-format", candidate, soft=True)[0] != 0:
            raise TargetGitError("Invalid branch")
        return candidate

    def remote_head(self, branch):
        self.init()
        ref = self.branch_ref(branch)
        head = self.text("ls-remote", "--refs", self.remote, ref).split()
        if head and not SHA.fullmatch(head[0]):
            raise TargetGitError("Invalid remote head")
        return head[0] if head else None

    def fetch_branch(self, branch):
        self.init()
        self.git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", self.remote, self.branch_ref(branch))
        return self.text("rev-parse", "FETCH_HEAD")

    def fetch_pull(self, number, sha):
        if not str(number).isdigit() or not SHA.fullmatch(sha):
            raise TargetGitError("Invalid review head")
        self.init()
        self.git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                 self.remote, f"refs/pull/{number}/head")
        if self.text("rev-parse", "FETCH_HEAD") != sha:
            raise TargetGitError("Pull request head changed during fetch")

    def reset(self, sha):
        if not SHA.fullmatch(sha):
            raise TargetGitError("Invalid checkout SHA")
        self.git("reset", "--hard", sha)
        self.git("clean", "-ffdx")

    def transfer(self, source, destination):
        for directory, dirs, files in os.walk(source):
            directory = Path(directory)
            if directory == self.control and ".git" in dirs:
                dirs.remove(".git")
            for name in dirs + files:
                entry = directory / name
                if name.lower() == ".git":
                    raise TargetGitError("Nested Git metadata in repository work")
                if entry.is_symlink():
                    try:
                        link = os.readlink(entry)
                        resolved = entry.resolve()
                        if (os.path.isabs(link) or not resolved.is_relative_to(source)
                                or ".git" in {part.lower() for part in resolved.relative_to(source).parts}):
                            raise TargetGitError("Symlink leaves repository work directory")
                    except (OSError, RuntimeError) as error:
                        raise TargetGitError("Invalid repository symlink") from error
                elif not entry.is_file() and not entry.is_dir():
                    raise TargetGitError("Unexpected special file in repository work")
        shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True,
                        ignore=lambda directory, names: {".git"} if Path(directory) == self.control else set())

    def prepare(self, sha, *, fresh=False):
        self.reset(sha)
        if fresh and self.work.exists():
            shutil.rmtree(self.work)
        if not self.work.exists():
            self.work.mkdir(mode=0o700)
            self.transfer(self.control, self.work)
        return self.work

    def stage(self):
        # Remove the controller worktree contents so deletions are carried across.
        for entry in self.control.iterdir():
            if entry.name == ".git":
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        self.transfer(self.work, self.control)
        self.git("add", "--all", "--", ".")
        return self.git("diff", "--cached", "--no-ext-diff", "--binary")[1]

    def changed_files(self):
        names = self.git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACDMRT")[1]
        return [os.fsdecode(name) for name in names.split(b"\0") if name]

    def merge(self, base):
        code, _ = self.git("merge", "--no-edit", "--no-commit", "--no-ff", base, soft=True)
        if code:
            conflict = self.text("diff", "--name-only", "--diff-filter=U")
            if not conflict:
                raise TargetGitError("Unable to merge the current pull request base")
            return conflict
        return ""

    def commit(self, message):
        self.git("commit", "--no-verify", "-m", message)
        return self.text("rev-parse", "HEAD")

    def push(self, branch, sha, expected):
        ref = self.branch_ref(branch)
        if not SHA.fullmatch(sha) or (expected and not SHA.fullmatch(expected)):
            raise TargetGitError("Invalid push SHA")
        if expected:
            self.git("merge-base", "--is-ancestor", expected, sha)
        self.git("push", f"--force-with-lease={ref}:{expected or ''}", self.remote, f"{sha}:{ref}")
