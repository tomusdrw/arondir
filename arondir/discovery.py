"""Discover project preparation inputs and validate proposed local checks."""

import hashlib
import json
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

import yaml

from .autoresearch_store import command_contains_credentials, sanitize_diagnostic_text


class PreparationBlocked(RuntimeError):
    """Preparation needs an environment change or an operator-provided runtime."""


class ProjectMetadataError(PreparationBlocked):
    """The repository files themselves need correction before preparation can proceed."""

    def __init__(self, message, *, evidence=None):
        super().__init__(message)
        # The public blocker stays generic. Only the local repair prompt receives the diagnostic.
        self.evidence = sanitize_diagnostic_text(evidence, max_chars=3500) if evidence else ""


@dataclass(frozen=True)
class Recipe:
    node: str
    pnpm: str
    lock_digest: str
    checks: tuple[str, ...]
    registry_blocker: str | None = None


_NODE_VERSION = re.compile(r"v?([0-9]+(?:\.[0-9]+){0,2})(?:\.[x*])?")
_PNPM_VERSION = re.compile(
    r"([0-9]+\.[0-9]+\.[0-9]+)(?:\+sha(?:224|256|384|512)\.[0-9a-fA-F]+)?"
)
_VERSION_FILE = re.compile(r"[A-Za-z0-9._/-]{1,256}")
_CI_CHECK = re.compile(r"pnpm[ \t]+(?:run[ \t]+)?([A-Za-z0-9:_-]+)")
_PUBLIC_REGISTRIES = ("https://registry.npmjs.org", "https://registry.npmjs.org/")
_LOCAL_NPM_SETTINGS = {
    "audit",
    "auto-install-peers",
    "engine-strict",
    "fund",
    "ignore-scripts",
    "legacy-peer-deps",
    "link-workspace-packages",
    "node-linker",
    "package-manager-strict",
    "prefer-workspace-packages",
    "public-hoist-pattern",
    "save-exact",
    "shamefully-hoist",
    "strict-peer-dependencies",
}
_LOCAL_CHECKS = (
    "docs:check",
    "lint",
    "typecheck",
    "type-check",
    "check",
    "verify",
    "test:unit",
    "test",
)

# Never interpolate a workflow's shell or expressions. Even documented checks
# have to be single invocations and run in the disposable offline sandbox.
_INVOCATION = re.compile(
    r"(?:\./)?[a-zA-Z0-9_][\w.+-]*(?:/[\w.+-]+)*(?: [\w.-][\w./:+,=-]*)*", re.ASCII,
)
_SCRIPT_CHECK = re.compile(r"(pnpm|npm|yarn|bun) (?:run )?([A-Za-z0-9][A-Za-z0-9_.:-]*)")
# Projects with tests but no published instructions can also use conventional runners.
_PYTEST = "python3 -m pytest -q"
_CONVENTIONAL_CHECK = re.compile(
    r"(?:(?:uv run (?:--offline )?)?(?:python3? -m )?(?:(?P<pytest>pytest)|unittest|ruff check|mypy|flake8)"
    r"|cargo (?:test|check|clippy)|go (?:test|vet)|dotnet test|node --test|vitest run|jest|eslint"
    r"|(?:make|just) (?:test|check|verify|validate|lint|typecheck|build|qa))(?: |$)"
)
_UNSAFE_ACTION = re.compile(
    r"(?i)(?<![a-z0-9])(?:deploy|publish|release|push|migrate|migrations?|seed|credentials?|secrets?|"
    r"login|upload|install|curl|wget|ssh|sudo|kubectl|terraform|docker|token|password)(?![a-z0-9])"
)


def _documented_checks(root):
    """Find exact project invocations without evaluating CI or build file contents."""
    try:
        for step, directory in _workflow_steps(root):
            run = step.get("run")
            if directory in (".", "./") and isinstance(run, str):
                yield run.strip()
    except PreparationBlocked:
        pass  # Optional discovery must not make unrelated, unreadable metadata mandatory.
    for name in ("README.md", "CONTRIBUTING.md", "AGENTS.md", "Makefile", "justfile", "Justfile"):
        try:
            data = (_read(root, name) or b"").decode("utf-8", errors="replace")
        except PreparationBlocked:
            continue
        if name.endswith(".md"):
            for line in data.splitlines():
                yield line.strip().removeprefix("$ ")
                yield from re.findall(r"`([^`]+)`", line)
        else:
            runner = "make" if name == "Makefile" else "just"
            for target in re.findall(r"^([\w.-]+)\s*:", data, re.MULTILINE):
                yield f"{runner} {target}"


def _local_executable(root, path):
    try:
        entry = _entry(root, Path(path))
    except PreparationBlocked:
        return False
    return entry is not None and stat.S_ISREG(entry[1]) and bool(entry[1] & 0o111)


def proposed_checks(checkout, proposals, *, required=()):
    """Return bounded, non-shell verification commands in the agent's order."""
    if not isinstance(proposals, list):
        return []
    scripts = None
    documented = None
    result = []
    for command in proposals[:16]:
        if (not isinstance(command, str) or not 1 <= len(command) <= 256
                or not _INVOCATION.fullmatch(command) or command_contains_credentials(command)
                or _UNSAFE_ACTION.search(command) or re.search(r"(?:^|[ /:=])\.\.(?:/|$| )|[=:]/", command)
                or re.search(r" --?(?:help|version|fix|write|exec|watch|h|V)\b", command)):
            continue
        executable = command.partition(" ")[0]
        if executable in {"true", "false", "echo", "printf", "exit", "sh", "bash", "git", "gh", "rm", "env"}:
            continue
        if match := _SCRIPT_CHECK.fullmatch(command):
            if scripts is None:
                try:
                    manifest = json.loads(_read(checkout, "package.json") or b"{}")
                except (PreparationBlocked, UnicodeError, ValueError, RecursionError):
                    continue
                scripts = _mapping(_mapping(manifest).get("scripts"))
            runner, name = match.groups()
            body = scripts.get(name)
            if not isinstance(body, str) or not body.strip():
                continue
            hooks = (scripts.get(prefix + name, "") for prefix in ("", "pre", "post"))
            if any(not isinstance(cmd, str) or command_contains_credentials(cmd)
                   or _UNSAFE_ACTION.search(cmd) for cmd in hooks):
                continue
            # Always use run for custom names, which may collide with built-ins.
            command = (f"pnpm {name}" if runner == "pnpm" and name in _LOCAL_CHECKS
                       else f"{runner} run {name}")
        elif "/" in executable:
            if not _local_executable(checkout, executable):
                continue
        elif match := _CONVENTIONAL_CHECK.match(command):
            # The required full suite already covers proposed flags and test paths.
            if match["pytest"] and _PYTEST in required:
                continue
        else:
            if documented is None:
                documented = set(_documented_checks(checkout))
            if command not in documented:
                continue
        if command not in result:
            result.append(command)
    return result


def _entry(root, relative):
    """Inspect path components before accessing a repository file."""
    path = root
    for part in relative.parts:
        path = path / part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        except OSError:
            raise PreparationBlocked(
                "Cannot inspect project preparation metadata."
            ) from None
        if stat.S_ISLNK(mode):
            raise ProjectMetadataError(
                "Replace the symbolic link in project preparation metadata with a regular file or directory."
            )
    return path, mode


def _read(root, name, limit=1024 * 1024):
    entry = _entry(root, Path(name))
    if entry is None:
        return None
    path, mode = entry
    if not stat.S_ISREG(mode):
        raise ProjectMetadataError("Project preparation metadata must be a regular file.")
    try:
        with path.open("rb") as stream:
            content = stream.read(limit + 1)
    except OSError:
        raise PreparationBlocked("Cannot read project preparation metadata.") from None
    if len(content) > limit:
        raise PreparationBlocked(
            "Project preparation metadata exceeds the supported size."
        )
    return content


def _mapping(value):
    return value if isinstance(value, dict) else {}


def pytest_checks(checkout: Path) -> tuple[str, ...]:
    """Recognize pytest projects without running or interpolating manifest text."""
    try:
        data = _read(checkout, "pyproject.toml")
        manifest = tomllib.loads(data.decode("utf-8")) if data else {}
    except (PreparationBlocked, ValueError, RecursionError):
        return ()
    groups = _mapping(manifest.get("dependency-groups"))
    project = _mapping(manifest.get("project"))
    extras = _mapping(project.get("optional-dependencies"))
    dependencies = [project.get("dependencies"), *groups.values(), *extras.values()]
    if "pytest" in _mapping(manifest.get("tool")) or any(
        isinstance(item, str) and re.match(r"(?i)^\s*pytest\s*(?:[<>=!~;\[]|$)", item)
        for items in dependencies if isinstance(items, list) for item in items
    ):
        return (_PYTEST,)
    return ()


def _registry_blocker(root):
    npmrc = _read(root, ".npmrc")
    if npmrc is not None:
        # A lockfile may omit registry URLs. Unknown INI settings can include
        # credentials or routing, so only recognize a small set of local settings.
        lines = npmrc.decode("utf-8-sig", errors="replace").splitlines()
        for number, line in enumerate(lines, 1):
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            key, separator, value = line.partition("=")
            key = key.strip().lower()
            if separator and key == "registry" and value.strip() in _PUBLIC_REGISTRIES:
                continue
            if key == "registry" or key.endswith(":registry"):
                return f"Registry routing in .npmrc line {number} requires an operator-provided offline store."
            if not separator or key not in _LOCAL_NPM_SETTINGS:
                # A key may itself contain a private host, scope, or credential.
                return (f"Automatic preparation cannot interpret .npmrc line {number}. "
                        "Remove the setting if unnecessary or provide an offline store.")

    workspace = _read(root, "pnpm-workspace.yaml")
    if workspace is None:
        return None
    try:
        settings = yaml.safe_load(workspace)
    except (yaml.YAMLError, RecursionError, ValueError):
        raise ProjectMetadataError("Fix the invalid YAML in pnpm-workspace.yaml.") from None
    if settings is None:
        return None
    if not isinstance(settings, dict):
        raise ProjectMetadataError("Set pnpm-workspace.yaml to a mapping of workspace settings.")
    for key, value in settings.items():
        if not isinstance(key, str):
            raise ProjectMetadataError("Use string setting names in pnpm-workspace.yaml.")
        normalized = key.lower().replace("-", "").replace("_", "")
        if normalized == "registry":
            if value not in _PUBLIC_REGISTRIES:
                return "Check the registry settings in pnpm-workspace.yaml or provide an offline store."
        elif normalized.endswith(("registry", "registries")) or normalized in {
            "auth",
            "authtoken",
            "npmregistryserver",
            "npmscopes",
        }:
            return "Check the registry settings in pnpm-workspace.yaml or provide an offline store."
    return None


def _version(pattern, value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    match = pattern.fullmatch(str(value).strip())
    return match.group(1) if match else None


def _node_file(root, name):
    content = _read(root, name)
    if content is None:
        return None
    node = _version(_NODE_VERSION, content.decode("ascii", errors="replace"))
    if node is None:
        raise ProjectMetadataError("Set the Node version file to a numeric Node version.")
    return node


def _workflow_steps(root):
    workflows = Path(".github/workflows")
    entry = _entry(root, workflows)
    if entry is None:
        return
    path, mode = entry
    if not stat.S_ISDIR(mode):
        raise ProjectMetadataError(
            "Put GitHub Actions workflows in a regular .github/workflows directory."
        )
    try:
        paths = sorted(path.iterdir())
    except OSError:
        raise PreparationBlocked("Cannot list GitHub Actions workflows.") from None
    for path in paths:
        if path.suffix not in {".yaml", ".yml"}:
            continue
        data = _read(root, workflows / path.name)
        if data is None:
            continue
        try:
            workflow = _mapping(yaml.safe_load(data))
        except (yaml.YAMLError, RecursionError):
            continue
        workflow_run = _mapping(_mapping(workflow.get("defaults")).get("run"))
        for raw_job in _mapping(workflow.get("jobs")).values():
            job = _mapping(raw_job)
            job_run = _mapping(_mapping(job.get("defaults")).get("run"))
            default_directory = job_run.get(
                "working-directory",
                workflow_run.get("working-directory", "."),
            )
            steps = job.get("steps")
            if isinstance(steps, list):
                for raw_step in steps:
                    step = _mapping(raw_step)
                    yield step, step.get("working-directory", default_directory)


def _ci_inputs(root, manifest, *, infer_node, infer_pnpm):
    scripts = {
        name
        for name, value in _mapping(manifest.get("scripts")).items()
        if name in _LOCAL_CHECKS and isinstance(value, str) and value.strip()
    }
    nodes, pnpms, checks = set(), set(), []
    for step, directory in _workflow_steps(root):
        uses = step.get("uses")
        options = _mapping(step.get("with"))
        if (
            infer_node
            and isinstance(uses, str)
            and uses.startswith("actions/setup-node@")
        ):
            node = _version(_NODE_VERSION, options.get("node-version"))
            filename = options.get("node-version-file")
            if (
                node is None
                and isinstance(filename, str)
                and _VERSION_FILE.fullmatch(filename)
            ):
                path = Path(filename)
                if path.parts and not path.is_absolute() and ".." not in path.parts:
                    node = _node_file(root, path)
            if node:
                nodes.add(node)
        if (
            infer_pnpm
            and isinstance(uses, str)
            and uses.startswith("pnpm/action-setup@")
        ):
            pnpm = _version(_PNPM_VERSION, options.get("version"))
            if pnpm:
                pnpms.add(pnpm)
        run = step.get("run")
        if directory not in (".", "./") or not isinstance(run, str):
            continue
        match = _CI_CHECK.fullmatch(run.strip())
        if match and match[1] in scripts and match[1] not in checks:
            checks.append(match[1])
    if not checks:
        if "test:unit" in scripts:
            scripts.discard("test")
        checks = [script for script in _LOCAL_CHECKS if script in scripts]
    return nodes, pnpms, tuple(f"pnpm {script}" for script in checks)


def _pnpm_manager(manager):
    return isinstance(manager, str) and (manager == "pnpm" or manager.startswith("pnpm@"))


def manifest_checks(checkout: Path) -> tuple[str, ...] | None:
    """Keep checks from a broken pnpm project. None means pnpm was not required."""
    try:
        manifest = _mapping(json.loads(_read(checkout, "package.json") or b"{}"))
    except (ProjectMetadataError, UnicodeError, ValueError, RecursionError):
        manifest = {}
    if not (_pnpm_manager(manifest.get("packageManager"))
            or any((checkout / name).is_symlink() or (checkout / name).exists()
                   for name in ("pnpm-lock.yaml", "pnpm-workspace.yaml"))):
        return None
    return _ci_inputs(checkout, manifest, infer_node=False, infer_pnpm=False)[2]


def _package_manifest(checkout: Path) -> dict | None:
    content = _read(checkout, "package.json")
    if content is None:
        return None
    try:
        manifest = json.loads(content)
    except (UnicodeError, ValueError, RecursionError):
        raise ProjectMetadataError("Fix the invalid JSON in package.json.") from None
    if not isinstance(manifest, dict):
        raise ProjectMetadataError("Set package.json to a JSON object.")
    return manifest


def discover(checkout: Path) -> Recipe | None:
    lockfile = _read(checkout, "pnpm-lock.yaml", limit=64 * 1024 * 1024)
    workspace = _entry(checkout, Path("pnpm-workspace.yaml"))
    manifest = _package_manifest(checkout)
    if manifest is None:
        if lockfile is None and workspace is None:
            return None
        raise ProjectMetadataError("Add a root package.json for the pnpm project.")

    manager = manifest.get("packageManager")
    uses_pnpm = _pnpm_manager(manager)
    if lockfile is None:
        if not uses_pnpm and workspace is None:
            return None
        raise ProjectMetadataError(
            "Commit pnpm-lock.yaml to enable a frozen dependency install."
        )
    if not lockfile.strip():
        raise ProjectMetadataError("Regenerate the empty pnpm-lock.yaml and commit it.")
    pnpm = _version(_PNPM_VERSION, manager[5:]) if uses_pnpm else None
    if manager is not None and pnpm is None:
        raise ProjectMetadataError(
            "Pin an exact pnpm version in package.json packageManager."
        )

    node = _node_file(checkout, ".node-version") or _node_file(checkout, ".nvmrc")
    nodes, pnpms, checks = _ci_inputs(
        checkout,
        manifest,
        infer_node=node is None,
        infer_pnpm=pnpm is None,
    )
    if pnpm is None:
        pnpm = next(iter(pnpms)) if len(pnpms) == 1 else None
        pnpm = pnpm or _version(
            _PNPM_VERSION, _mapping(manifest.get("engines")).get("pnpm")
        )
        if pnpm is None:
            raise ProjectMetadataError(
                "Pin an exact pnpm version in package.json packageManager."
            )
    if node is None:
        node = next(iter(nodes)) if len(nodes) == 1 else None
        node = node or _version(
            _NODE_VERSION, _mapping(manifest.get("engines")).get("node")
        )
        if node is None:
            raise ProjectMetadataError(
                "Pin a numeric Node version in .node-version or .nvmrc."
            )

    return Recipe(
        node=node,
        pnpm=pnpm,
        lock_digest=hashlib.sha256(lockfile).hexdigest(),
        checks=checks,
        registry_blocker=_registry_blocker(checkout),
    )


def project_scripts(checkout: Path) -> tuple[str, dict[str, str]]:
    """Read root package scripts even when a project supplies its own toolchain."""
    manifest = _package_manifest(checkout)
    if manifest is None:
        return "", {}
    scripts = {name: script for name, script in _mapping(manifest.get("scripts")).items()
               if isinstance(script, str) and script.strip()}
    manager = str(manifest.get("packageManager", "")).partition("@")[0]
    if manager not in ("pnpm", "npm", "yarn", "bun"):
        manager = next((name for name, lock in (
            ("pnpm", "pnpm-lock.yaml"), ("yarn", "yarn.lock"), ("bun", "bun.lock"),
        ) if (checkout / lock).is_file()), "npm")
    return manager, scripts
