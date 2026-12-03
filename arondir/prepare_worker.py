"""Run registry access in a separate process with a clean environment."""

import fcntl
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from .cache import cache_lock
from .discovery import PreparationBlocked, ProjectMetadataError, Recipe
from .provision import provision


def prepare_runtime(recipe, checkout, cache_root, repo, emit):
    if recipe.registry_blocker:
        raise PreparationBlocked(recipe.registry_blocker)
    request = {
        "checkout": str(checkout.resolve()), "cache": str((cache_root / repo).resolve()),
        "node": recipe.node, "pnpm": recipe.pnpm, "lock_digest": recipe.lock_digest,
    }
    # The downloader sees neither the controller's GitHub/mail credentials nor
    # project-specific Python startup files, proxy settings or package-manager config.
    with cache_lock(cache_root, fcntl.LOCK_SH) as lock, tempfile.TemporaryDirectory(prefix="arondir-download-") as home:
        process = subprocess.run(
            [sys.executable, "-I", "-m", "arondir.prepare_worker"], cwd=home,
            env={"HOME": home, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            input=json.dumps(request), text=True, capture_output=True, pass_fds=(lock,),
        )
    if process.returncode:
        raise PreparationBlocked("The preparation process stopped. Check worker storage and runtime installation.")
    result = json.loads(process.stdout)
    for event, fields in result["events"]:
        emit(event, **fields)
    if "metadata_error" in result:
        raise ProjectMetadataError(result["metadata_error"])
    if "request" in result:
        raise PreparationBlocked(result["request"])
    return Path(result["runtime"])


def main():
    request = json.load(sys.stdin)
    recipe = Recipe(node=request["node"], pnpm=request["pnpm"], lock_digest=request["lock_digest"], checks=())
    events = []
    result = {"events": events}
    try:
        runtime = provision(recipe, Path(request["checkout"]), Path(request["cache"]),
                            lambda event, **fields: events.append((event, fields)))
        result["runtime"] = str(runtime)
    except ProjectMetadataError as exc:
        result["metadata_error"] = str(exc)
    except PreparationBlocked as exc:
        result["request"] = str(exc)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
