"""Populate repo-scoped Node and pnpm caches without executing checkout code."""

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import fcntl
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from threading import Lock
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

import yaml

from .discovery import PreparationBlocked, ProjectMetadataError


class ProvisionError(PreparationBlocked):
    """The pinned toolchain or its dependency store could not be prepared."""


_NODE_ORIGIN = "https://nodejs.org/dist"
_REGISTRY = "https://registry.npmjs.org"
_VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
_PACKAGE = re.compile(
    rf"(?P<name>(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*)"
    rf"@(?P<version>{_VERSION}(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?)"
)
_LOCK_LIMIT = 16 * 1024**2
_DOWNLOAD_LIMIT = 512 * 1024**2
_STORE_DOWNLOAD_LIMIT = 4 * 1024**3
_STORE_DOWNLOAD_TIMEOUT = 600


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProvisionError("A trusted download endpoint returned an unexpected redirect")


_OPENER = build_opener(ProxyHandler({}), _NoRedirect())


class _LockLoader(yaml.BaseLoader):
    def compose_node(self, parent, index):
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None:
            raise yaml.YAMLError("Lockfile aliases are unsupported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise yaml.YAMLError("Lockfile mapping keys must be unique strings")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def provision(recipe, checkout: Path, cache: Path, emit) -> Path:
    node = recipe.node.removeprefix("v")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", node):
        raise ProvisionError("Node must be pinned to a numeric major, minor or full version")
    if not re.fullmatch(_VERSION, recipe.pnpm):
        raise ProvisionError("pnpm must be pinned to a full stable version")
    if not re.fullmatch("[a-f0-9]{64}", recipe.lock_digest):
        raise ProvisionError("The preparation recipe has an invalid lockfile digest")
    architecture = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())
    if platform.system() != "Linux" or architecture is None:
        raise ProvisionError("Node provisioning requires Linux on x86-64 or ARM64")

    try:
        lockfile = _read_lock(checkout, recipe.lock_digest)
        key = f"linux-{architecture}-node-{node}-pnpm-{recipe.pnpm}"
        runtime = cache / "runtimes-v1" / key
        ready = cache / "stores-v2" / key / recipe.lock_digest
        with _cache_lock(ready):
            if ready.is_dir():
                emit("preparation_cache_hit", component="pnpm-store")
                return ready
            packages = _packages(lockfile)
            with _cache_lock(runtime):
                if not runtime.is_dir():
                    emit("preparation_cache_miss", component="node-pnpm")
                    with _staging(runtime) as staging:
                        _build_runtime(staging, architecture, _node_version(node, staging), recipe.pnpm)
                else:
                    emit("preparation_cache_hit", component="node-pnpm")
            emit("preparation_cache_miss", component="pnpm-store")
            with _staging(ready) as staging:
                shutil.copytree(runtime, staging, dirs_exist_ok=True, copy_function=os.link)
                # copytree preserves the read-only mode of the runtime root.
                staging.chmod(0o700)
                _build_store(staging / "store", runtime, packages)
        return ready
    except (OSError, tarfile.TarError, subprocess.SubprocessError) as error:
        raise ProvisionError("Could not provision Node and pnpm; check cache space, runtime archives and bubblewrap") from error


def _read_lock(checkout, expected):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with os.fdopen(os.open(checkout / "pnpm-lock.yaml", flags), "rb") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise ProvisionError("pnpm-lock.yaml must be a regular file")
            lockfile = stream.read(_LOCK_LIMIT + 1)
    except OSError as error:
        raise ProvisionError("Cannot read pnpm-lock.yaml as a regular file") from error
    if len(lockfile) > _LOCK_LIMIT:
        raise ProvisionError("pnpm-lock.yaml exceeds the supported size")
    if hashlib.sha256(lockfile).hexdigest() != expected:
        raise ProvisionError("pnpm-lock.yaml changed after preparation discovery")
    return lockfile


def _packages(lockfile):
    try:
        lock = yaml.load(lockfile, Loader=_LockLoader)
    except (yaml.parser.ParserError, yaml.scanner.ScannerError) as error:
        raise ProjectMetadataError("Fix the invalid YAML in pnpm-lock.yaml.") from error
    except (yaml.YAMLError, RecursionError, ValueError) as error:
        raise ProvisionError("Could not parse pnpm-lock.yaml") from error
    if not isinstance(lock, dict) or lock.get("lockfileVersion") != "9.0":
        raise ProvisionError("Offline provisioning requires pnpm lockfile version 9.0")
    packages = lock.get("packages", {})
    if not isinstance(packages, dict) or len(packages) > 10_000:
        raise ProvisionError("pnpm-lock.yaml has an invalid or oversized package table")
    result = []
    for key, entry in packages.items():
        package = _PACKAGE.fullmatch(key)
        resolution = entry.get("resolution") if isinstance(entry, dict) else None
        if package is None or not isinstance(resolution, dict) or set(resolution) - {"tarball", "integrity"}:
            raise ProvisionError("Only pinned public npm registry packages are supported in pnpm-lock.yaml")
        name, version = package.group("name", "version")
        url = _registry_tarball(name, version)
        if "tarball" in resolution and resolution["tarball"] != url:
            raise ProvisionError("A lockfile tarball URL differs from the canonical public npm registry URL")
        integrity = resolution.get("integrity")
        _integrity(integrity)
        result.append((key, url, integrity))
    return result


def _registry_tarball(name, version):
    return f"{_REGISTRY}/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"


def _integrity(value):
    if isinstance(value, str) and value.startswith("sha512-"):
        try:
            digest = base64.b64decode(value[7:], validate=True)
        except ValueError:
            digest = b""
        if len(digest) == 64:
            return ("sha512", digest)
    raise ProvisionError("Public npm registry packages must have a valid sha512 integrity pin")


@contextmanager
def _cache_lock(target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with (target.parent / f".{target.name}.lock").open("a") as lockfile:
        fcntl.flock(lockfile, fcntl.LOCK_EX)
        os.utime(lockfile.fileno())
        yield


@contextmanager
def _staging(target):
    with tempfile.TemporaryDirectory(prefix=f".{target.name}-", dir=target.parent) as scratch:
        staging = Path(scratch)
        yield staging
        _freeze(staging)
        staging.chmod(0o555)
        staging.rename(target)


def _freeze(root):
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ProvisionError("The preparation sandbox did not produce a regular cache directory")
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ProvisionError("The preparation cache contains an unsupported file type")
            path.chmod(0o555 if stat.S_ISDIR(mode) or mode & 0o111 else 0o444)


class _DownloadBudget:
    def __init__(self):
        self.remaining = _STORE_DOWNLOAD_LIMIT
        self.deadline = time.monotonic() + _STORE_DOWNLOAD_TIMEOUT
        self.lock = Lock()

    def consume(self, size):
        with self.lock:
            self.remaining -= size
            if self.remaining < 0:
                raise ProvisionError("The dependency tarballs exceed the total preparation download limit")
            if time.monotonic() >= self.deadline:
                raise ProvisionError("Dependency downloads exceeded the preparation time limit")


def _download(url, destination, *, digest=None, limit=_DOWNLOAD_LIMIT, budget=None):
    location = urlsplit(url)
    if (location.scheme != "https" or location.netloc not in {"nodejs.org", "registry.npmjs.org"}
            or location.query or location.fragment):
        raise ProvisionError("Preparation downloads require an approved public HTTPS registry")
    hasher = hashlib.new(digest[0]) if digest is not None else None
    size = 0
    deadline = time.monotonic() + 120
    if budget is not None:
        budget.consume(0)
    try:
        with _OPENER.open(url, timeout=30) as response, destination.open("xb") as target:
            while chunk := response.read1(128 * 1024):
                if time.monotonic() >= deadline:
                    raise ProvisionError("A trusted registry download exceeded the supported time")
                size += len(chunk)
                if budget is not None:
                    budget.consume(len(chunk))
                if size > limit:
                    raise ProvisionError("A trusted registry download exceeded the supported size")
                if hasher is not None:
                    hasher.update(chunk)
                target.write(chunk)
    except (URLError, TimeoutError, HTTPException) as error:
        raise ProvisionError("Could not download from the public Node or npm registry; check network access and pinned versions") from error
    if hasher is not None and hasher.digest() != digest[1]:
        raise ProvisionError("A registry download failed its integrity check")


def _json_download(url, scratch):
    _download(url, scratch, limit=8 * 1024**2)
    try:
        return json.loads(scratch.read_bytes())
    except (ValueError, RecursionError) as error:
        raise ProvisionError("A trusted registry returned invalid release metadata") from error


def _node_version(selector, staging):
    if re.fullmatch(_VERSION, selector):
        return selector
    with tempfile.TemporaryDirectory(dir=staging) as tmp:
        releases = _json_download(f"{_NODE_ORIGIN}/index.json", Path(tmp) / "releases.json")
    versions = [
        release["version"][1:] for release in releases
        if isinstance(release, dict) and isinstance(release.get("version"), str)
        and re.fullmatch(rf"v{_VERSION}", release["version"])
        and release["version"].startswith(f"v{selector}.")
    ] if isinstance(releases, list) else []
    if not versions:
        raise ProvisionError("No matching official Node release exists for the configured selector")
    return max(versions, key=lambda version: tuple(map(int, version.split("."))))


def _build_runtime(directory, architecture, node_version, pnpm_version):
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        scratch = Path(tmp)
        release = f"{_NODE_ORIGIN}/v{node_version}"
        name = f"node-v{node_version}-linux-{architecture}"
        checksums = scratch / "SHASUMS256.txt"
        _download(f"{release}/SHASUMS256.txt", checksums, limit=128 * 1024)
        checksum = re.search(rf"^([a-f0-9]{{64}})  {re.escape(name)}\.tar\.xz$", checksums.read_text(), re.M)
        if checksum is None:
            raise ProvisionError("The official Node release has no checksum for this Linux architecture")
        node_archive = scratch / "node.tar.xz"
        _download(f"{release}/{name}.tar.xz", node_archive, digest=("sha256", bytes.fromhex(checksum[1])))
        with tarfile.open(node_archive) as archive:
            try:
                binary = archive.getmember(f"{name}/bin/node")
            except KeyError as error:
                raise ProvisionError("The official Node archive has no node binary") from error
            if not binary.isfile():
                raise ProvisionError("The official Node archive has no regular node binary")
            with archive.extractfile(binary) as source, (bin_dir / "node").open("xb") as target:
                shutil.copyfileobj(source, target)
        (bin_dir / "node").chmod(0o755)
        metadata = _json_download(f"{_REGISTRY}/pnpm/{pnpm_version}", scratch / "pnpm.json")
        dist = metadata.get("dist") if isinstance(metadata, dict) else None
        url = _registry_tarball("pnpm", pnpm_version)
        if not isinstance(dist, dict) or dist.get("tarball") != url:
            raise ProvisionError("The public npm registry returned invalid pnpm release metadata")
        pnpm_archive = scratch / "pnpm.tgz"
        _download(url, pnpm_archive, digest=_integrity(dist.get("integrity")))
        _extract_pnpm(pnpm_archive, directory / "pnpm")
    launcher = bin_dir / "pnpm"
    launcher.write_text('#!/bin/sh\nexec "${0%/*}/node" "${0%/*}/../pnpm/bin/pnpm.cjs" "$@"\n')
    launcher.chmod(0o755)


def _extract_pnpm(source, destination):
    destination.mkdir()
    with tarfile.open(source) as archive:
        for member in archive:
            path = Path(member.name)
            if path.parts[:1] != ("package",) or ".." in path.parts or not (member.isdir() or member.isfile()):
                raise ProvisionError("The official pnpm archive contains an unsupported path or file type")
            output = destination.joinpath(*path.parts[1:])
            if member.isdir():
                output.mkdir(parents=True, exist_ok=True)
            else:
                output.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as content, output.open("xb") as file:
                    shutil.copyfileobj(content, file)
                output.chmod(0o755 if member.mode & 0o111 else 0o644)
    if not (destination / "bin" / "pnpm.cjs").is_file():
        raise ProvisionError("The official pnpm archive has no CLI entrypoint")


def _build_store(destination, runtime, packages):
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise ProvisionError("Install bubblewrap to populate the pnpm offline store")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        scratch = Path(tmp)
        tarballs = scratch / "tarballs"
        tarballs.mkdir()
        work = scratch / "work"
        work.mkdir()
        synthetic_packages = {}
        dependencies = {}
        budget = _DownloadBudget()
        with ThreadPoolExecutor(max_workers=12) as executor:
            downloads = []
            for index, (package, url, integrity) in enumerate(packages):
                tarball = f"{index}.tgz"
                downloads.append(executor.submit(
                    _download, url, tarballs / tarball, digest=_integrity(integrity), budget=budget,
                ))
                synthetic_packages[package] = {"resolution": {"integrity": integrity, "tarball": f"file:/tarballs/{tarball}"}}
                dependencies[f"arondir-pkg-{index}"] = {"specifier": f"npm:{package}", "version": package}
            try:
                for download in as_completed(downloads):
                    download.result()
            except BaseException:
                executor.shutdown(cancel_futures=True)
                raise
        # Fetch all locked versions as independent roots. Shared snapshot
        # objects would be written as YAML aliases and mutated by pnpm.
        lockfile = {
            "lockfileVersion": "9.0",
            "importers": {".": {"dependencies": dependencies}},
            "packages": synthetic_packages,
            "snapshots": {package: {} for package in synthetic_packages},
        }
        (work / "pnpm-lock.yaml").write_text(yaml.safe_dump(lockfile))
        sandbox = [
            bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--new-session",
            "--clearenv", "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--dir", "/home/pnpm",
            "--ro-bind", str(runtime.resolve()), "/runtime",
            "--ro-bind", str(tarballs.resolve()), "/tarballs",
            "--bind", str(work.resolve()), "/work", "--chdir", "/work",
            "--setenv", "HOME", "/home/pnpm", "--setenv", "PATH", "/runtime/bin:/usr/bin:/bin",
            "--setenv", "CI", "true", "--setenv", "LANG", "C.UTF-8",
            # pnpm 10 interprets this as the number of CPUs to leave idle.
            "--setenv", "PNPM_WORKERS", str(max(1, len(os.sched_getaffinity(0)) - 5)),
            "--setenv", "NPM_CONFIG_USERCONFIG", "/dev/null", "--setenv", "NPM_CONFIG_GLOBALCONFIG", "/dev/null",
        ]
        for path in ("/bin", "/lib", "/lib64"):
            if Path(path).is_symlink():
                sandbox.extend(("--symlink", os.readlink(path), path))
            elif Path(path).is_dir():
                sandbox.extend(("--ro-bind", path, path))
        result = subprocess.run(
            [*sandbox, "--", "/runtime/bin/pnpm", "fetch", "--offline", "--ignore-scripts",
             "--ignore-pnpmfile", "--store-dir=/work/store", "--config.manage-package-manager-versions=false",
             "--package-import-method=hardlink", "--network-concurrency=8"],
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, check=False,
        )
        if result.returncode or not (work / "store").is_dir():
            raise ProvisionError(
                f"Sandboxed pnpm could not populate its offline store (exit {result.returncode}); "
                "check pinned runtime compatibility and bubblewrap"
            )
        (work / "store").rename(destination)
