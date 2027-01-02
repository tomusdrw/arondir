"""Target checkout boundaries for repository work and authenticated publication."""
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from .github import SHA
from .github_auth import GitHubError, MissingInstallationError, github_env

_SAFE_WORK_GIT_CONFIG = (
    "[core]\n"
    "\trepositoryformatversion = 0\n"
    "\tfilemode = true\n"
    "\tbare = false\n"
    "\tlogallrefupdates = false\n"
    "\thooksPath = /dev/null\n"
    "\tfsmonitor = false\n"
    "[commit]\n"
    "\tgpgsign = false\n"
    "[user]\n"
    "\tname = Arondir\n"
    "\temail = arondir@example.invalid\n"
)


class TargetGitError(RuntimeError):
    pass


def truncate_utf8(text: str, max_bytes: int, marker: str = "\n...[truncated]") -> str:
    """Truncate text to at most max_bytes UTF-8 bytes without splitting code points."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    marker_bytes = marker.encode("utf-8")
    if max_bytes <= len(marker_bytes):
        return marker_bytes[:max(0, max_bytes)].decode("utf-8", errors="ignore")
    return raw[:max_bytes - len(marker_bytes)].decode("utf-8", errors="ignore") + marker


class TargetGit:
    def __init__(self, root, repo, owner, timeout=90, *, emit=lambda *args, **kwargs: None, app=None):
        self.root = Path(root)
        self.repo = repo
        self.owner = owner
        self.app = app
        self.timeout = timeout
        self.emit = emit
        self.control = self.root / "controller"
        self.work = self.root / "work"
        self.remote = f"https://github.com/{repo}.git"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def git(self, *args, cwd=None, soft=False, local_only=False, git_dir=None, work_tree=None, index_file=None):
        remote = not local_only and args[0] in {"ls-remote", "fetch", "push"}
        try:
            env = {
                k: v for k, v in github_env(self.app, remote=remote, repo=self.repo).items()
                if not k.startswith("GIT_")
            }
        except MissingInstallationError as error:
            self.emit("target_git", operation=args[0], elapsed=0.0, reason=str(error))
            raise TargetGitError(f"Git {args[0]} authentication failed: {error}") from None
        except GitHubError as error:
            self.emit("target_git", operation=args[0], elapsed=0.0, reason=str(error))
            raise TargetGitError(f"Git {args[0]} failed: {error}") from None
        env.update(
            GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
            GIT_TERMINAL_PROMPT="0",
        )
        argv = ["git"]
        if index_file is not None:
            env["GIT_INDEX_FILE"] = str(index_file)
        if git_dir is not None:
            argv.extend(["--git-dir", str(git_dir)])
        if work_tree is not None:
            argv.extend(["--work-tree", str(work_tree)])
        argv.extend([
            "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never",
            "-c", "http.followRedirects=false",
            "-c", "core.protectNTFS=true", "-c", "core.protectHFS=true", "-c", "credential.helper=",
        ])
        if local_only:
            argv.extend(["-c", "user.name=Arondir", "-c", "user.email=arondir@example.invalid"])
        else:
            email = f"{self.owner}@users.noreply.github.com"
            if self.app and args[0] in {"commit", "merge"}:
                try:
                    email = self.app.commit_email
                except GitHubError as error:
                    self.emit("target_git", operation=args[0], elapsed=0.0, reason=str(error))
                    raise TargetGitError(f"Git {args[0]} failed: {error}") from None
            argv.extend([
                "-c", "protocol.https.allow=always",
                "-c", "credential.helper=!gh auth git-credential",
                "-c", f"user.name={self.owner}",
                "-c", f"user.email={email}",
            ])
        argv.extend(["-c", "commit.gpgsign=false", "-c", "core.fsmonitor=false", *args])
        start = time.monotonic()
        try:
            result = subprocess.run(argv, cwd=cwd or self.control, env=env, capture_output=True,
                                    timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.emit("target_git", operation=args[0], elapsed=round(time.monotonic() - start, 3), reason="timeout")
            raise TargetGitError(f"Git {args[0]} timed out") from None
        detail = result.stderr.decode(errors="replace")
        if remote and self.app and result.returncode and "authentication failed" in detail.lower():
            self.app.invalidate(env["GH_TOKEN"])
        for secret in (env.get("GH_TOKEN"), env.get("GITHUB_TOKEN")):
            if secret:
                detail = detail.replace(secret, "[redacted]")
        detail = detail[-1200:].strip()
        detail = detail.replace(self.remote, "[remote]").replace(str(self.root), "[checkout]").replace(
            str(Path.home()), "[home]",
        )
        detail = re.sub(r"(?:https?://\S+|(?:gh[pousr]_|github_pat_)[A-Za-z0-9_.-]+)", "[redacted]", detail)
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

    def commit_summary(self, sha: str, *, max_bytes: int = 32768) -> str | None:
        """Extract commit stat and bounded UTF-8 patch from the controller repository only."""
        if not isinstance(sha, str) or not SHA.fullmatch(sha) or not (self.control / ".git").is_dir():
            return None
        stat_code, stat_out = self.git("show", "--first-parent", "-m", "--stat=1000,960", "--format=%H %s", sha, soft=True, local_only=True)
        if stat_code != 0:
            return None
        patch_code, patch_out = self.git("show", "--first-parent", "-m", "--format=", "--patch", sha, soft=True, local_only=True)
        if patch_code != 0:
            return None
        stat_text = stat_out.decode("utf-8", errors="replace").strip()
        patch_text = patch_out.decode("utf-8", errors="replace").strip("\n")
        if not patch_text:
            return stat_text
        return f"{stat_text}\n\n{truncate_utf8(patch_text, max_bytes)}"

    def _work_git(self, *args, soft=False):
        if self.work.is_symlink() or not self.work.is_dir():
            raise TargetGitError("Missing repository work directory")
        return self.git(
            *args,
            cwd=self.work,
            soft=soft,
            local_only=True,
            git_dir=self.work / ".git",
            work_tree=self.work,
        )

    @staticmethod
    def _write_safe_work_config(git_dir: Path) -> None:
        config_path = git_dir / "config"
        try:
            cfg_mode = config_path.lstat().st_mode
        except FileNotFoundError:
            cfg_mode = None
        except OSError as exc:
            raise TargetGitError("Cannot inspect disposable Git config") from exc
        if cfg_mode is not None:
            if stat.S_ISLNK(cfg_mode):
                raise TargetGitError("Symbolic link in disposable Git metadata")
            if not stat.S_ISREG(cfg_mode):
                raise TargetGitError("Invalid disposable Git config entry")
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=git_dir,
                prefix=".config.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                try:
                    os.chmod(tmp_path, 0o600)
                    tmp.write(_SAFE_WORK_GIT_CONFIG)
                    tmp.flush()
                    os.replace(tmp_path, config_path)
                finally:
                    tmp_path.unlink(missing_ok=True)
        except OSError as exc:
            raise TargetGitError("Cannot write disposable Git config") from exc

    def _sanitize_disposable_git(self) -> Path:
        if self.work.is_symlink() or not self.work.is_dir():
            raise TargetGitError("Missing repository work directory")
        git_dir = self.work / ".git"
        if git_dir.is_symlink() or not git_dir.is_dir():
            raise TargetGitError("Missing disposable Git repository in work")

        def unreadable(error: OSError) -> None:
            raise TargetGitError("Cannot inspect disposable Git metadata") from error

        for directory, dirs, files in os.walk(git_dir, onerror=unreadable):
            cur = Path(directory)
            for name in (*dirs, *files):
                entry = cur / name
                try:
                    mode = entry.lstat().st_mode
                except OSError as exc:
                    raise TargetGitError("Cannot inspect disposable Git metadata") from exc
                if stat.S_ISLNK(mode):
                    raise TargetGitError("Symbolic link in disposable Git metadata")
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise TargetGitError("Unexpected special file in disposable Git metadata")
        for forbidden in (
            git_dir / "objects" / "info" / "alternates",
            git_dir / "objects" / "info" / "http-alternates",
            git_dir / "info" / "grafts",
            git_dir / "commondir",
            git_dir / "gitdir",
        ):
            try:
                forbidden.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise TargetGitError(f"Cannot inspect disposable Git metadata: {forbidden.name}") from exc
            raise TargetGitError(f"Unsupported disposable Git metadata: {forbidden.name}")
        self._write_safe_work_config(git_dir)
        return git_dir

    def _validate_copy_source(self, source, *, skip_top=None):
        source = Path(source)
        if source.is_symlink():
            raise TargetGitError("Repository work directory must not be a symbolic link")
        try:
            source_root = source.resolve(strict=True)
        except OSError as exc:
            raise TargetGitError("Missing repository work directory") from exc
        if not source_root.is_dir():
            raise TargetGitError("Missing repository work directory")

        def unreadable(error: OSError) -> None:
            raise TargetGitError("Cannot inspect repository work directory") from error

        for directory, dirs, files in os.walk(source, onerror=unreadable):
            directory = Path(directory)
            if directory == source and skip_top is not None:
                dirs[:] = [name for name in dirs if not skip_top(name)]
                files = [name for name in files if not skip_top(name)]
            elif directory == self.control and ".git" in dirs:
                dirs.remove(".git")
            for name in dirs + files:
                entry = directory / name
                if name.lower() == ".git":
                    raise TargetGitError("Nested Git metadata in repository work")
                if entry.is_symlink():
                    try:
                        link = os.readlink(entry)
                        resolved = entry.resolve()
                        if os.path.isabs(link) or not resolved.is_relative_to(source_root):
                            raise TargetGitError("Symlink leaves repository work directory")
                        rel_parts = resolved.relative_to(source_root).parts
                        if ".git" in {part.lower() for part in rel_parts} or (
                            skip_top is not None and rel_parts and skip_top(rel_parts[0])
                        ):
                            raise TargetGitError("Symlink leaves repository work directory")
                    except (OSError, RuntimeError) as error:
                        raise TargetGitError("Invalid repository symlink") from error
                elif not entry.is_file() and not entry.is_dir():
                    raise TargetGitError("Unexpected special file in repository work")
        return source

    def _copy_validated(self, source, destination, *, skip_top=None):
        source = self._validate_copy_source(source, skip_top=skip_top)

        def ignore(directory, names):
            cur = Path(directory)
            if cur == source and skip_top is not None:
                return {name for name in names if skip_top(name)}
            if cur == self.control:
                return {".git"}
            return set()

        shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True, ignore=ignore)

    def transfer(self, source, destination):
        self._copy_validated(source, destination)

    def prepare(self, sha, *, fresh=False):
        self.reset(sha)
        if fresh and self.work.exists():
            shutil.rmtree(self.work)
        if not self.work.exists():
            self.work.mkdir(mode=0o700)
            self.transfer(self.control, self.work)
        return self.work

    def init_disposable_git(self, baseline_message: str = "Arondir autoresearch baseline") -> str:
        """Initialize a remote-free, hook-free local git repository inside work/."""
        if self.work.is_symlink() or not self.work.is_dir():
            raise TargetGitError("Missing repository work directory")
        git_dir = self.work / ".git"
        if git_dir.is_symlink() or (git_dir.exists() and not git_dir.is_dir()):
            raise TargetGitError("Nested Git metadata in repository work")
        if git_dir.exists():
            self._sanitize_disposable_git()
        else:
            self._work_git("-c", "init.defaultBranch=main", "init", "--template=", "--quiet")
            self._write_safe_work_config(git_dir)
        info_dir = git_dir / "info"
        if info_dir.is_symlink():
            raise TargetGitError("Invalid Git info directory in repository work")
        info_dir.mkdir(mode=0o700, exist_ok=True)
        exclude = info_dir / "exclude"
        if exclude.is_symlink():
            raise TargetGitError("Invalid Git exclude file in repository work")
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        lines = existing.splitlines()
        additions = [entry for entry in (".auto/", ".pi-session/") if entry not in lines]
        if additions:
            prefix = "" if not existing or existing.endswith("\n") else "\n"
            exclude.write_text(existing + prefix + "\n".join(additions) + "\n", encoding="utf-8")
        if self._work_git("rev-parse", "--verify", "HEAD", soft=True)[0] != 0:
            self._work_git("add", "--all", "--", ".")
            self._work_git("commit", "--no-verify", "--allow-empty", "-m", baseline_message)
        return self._work_git("rev-parse", "HEAD")[1].decode("utf-8", errors="replace").strip()

    def reset_work_commit(self, sha: str) -> None:
        """Reset work/ to a kept commit SHA while preserving .auto/ logs."""
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{7,40}", sha):
            raise TargetGitError("Invalid checkout SHA")
        self._sanitize_disposable_git()
        code, out = self._work_git("rev-parse", "--verify", f"{sha}^{{commit}}", soft=True)
        resolved = out.decode("utf-8", errors="replace").strip()
        if code != 0 or not SHA.fullmatch(resolved):
            raise TargetGitError("Invalid checkout SHA")
        self._work_git("reset", "--hard", resolved)
        self._work_git("clean", "-ffdx", "-e", "/.auto")

    def _stage_work(self, source, *, skip_top=None) -> bytes:
        # Validate work/ before wiping controller/ so validation failures leave controller/ intact.
        self._validate_copy_source(source, skip_top=skip_top)
        # Remove the controller worktree contents so deletions are carried across.
        for entry in self.control.iterdir():
            if entry.name == ".git":
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        self._copy_validated(source, self.control, skip_top=skip_top)
        self.git("add", "--all", "--", ".")
        return self.git("diff", "--cached", "--no-ext-diff", "--binary")[1]

    def stage(self):
        return self._stage_work(self.work)

    def stage_autoresearch(self, source=None) -> bytes:
        """Stage a winner or its repaired copy without .git, .auto, or .pi*."""
        source = self.work if source is None else source
        top_git = source / ".git"
        if top_git.is_symlink() or (top_git.exists() and not top_git.is_dir()):
            raise TargetGitError("Nested Git metadata in repository work")
        return self._stage_work(
            source,
            skip_top=lambda name: name.lower() == ".git" or name == ".auto" or name.startswith(".pi")
        )

    def export_index(self, destination: Path, *, tree=None):
        """Export exactly the staged files, excluding even ignored files in the controller."""
        destination.mkdir(mode=0o700)
        try:
            export = ("checkout-index", "--all", f"--prefix={destination.absolute()}/")
            if tree is None:
                self.git(*export)
            else:
                # Read the original baseline without touching staged repairs or a pending merge.
                if not SHA.fullmatch(tree):
                    raise TargetGitError("Invalid baseline tree")
                with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                    index = Path(tmp).absolute() / "index"
                    self.git("read-tree", tree, index_file=index)
                    self.git(*export, index_file=index)
            self._validate_copy_source(destination)
        except BaseException:
            shutil.rmtree(destination)
            raise

    def restore_setup_tree(self, tree):
        """Restore the verified pre-search index while keeping the original commit as the parent."""
        if not SHA.fullmatch(tree):
            raise TargetGitError("Invalid setup tree")
        self.git("read-tree", "--reset", "-u", tree)

    def staged_paths(self, base=None):
        """Include both sides of renames when checking protected inputs."""
        if base is not None and not SHA.fullmatch(base):
            raise TargetGitError("Invalid comparison tree")
        names = self.git("diff", "--cached", "--no-renames", "--name-only", "-z", base or "HEAD")[1]
        return [os.fsdecode(name) for name in names.split(b"\0") if name]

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
