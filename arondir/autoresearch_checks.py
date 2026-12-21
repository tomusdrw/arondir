"""Project guardrails for research changes, including anonymous public assets."""

import re
import shlex
from pathlib import Path

from .discovery import project_scripts
from .sandbox import HarnessError


def required_checks(checkout, configured, detected, extra, previous):
    manager, scripts = project_scripts(checkout)
    commands = list(dict.fromkeys((*previous, *configured, *detected)))
    if "build" in scripts:
        build = f"{manager} run build" if manager in ("npm", "bun") else f"{manager} build"
        if build not in commands and f"{manager} run build" not in commands:
            commands.append(build)
    if extra and extra not in commands:
        commands.append(extra)
    return commands


# Run only through Harness in the same disposable project workspace as the
# production build. A static file server would bypass application middleware.
_ASSET_PROBE = """
import http.client, os, signal, subprocess, sys, time
from pathlib import Path
from urllib.parse import quote

def matches(response, stream):
    while chunk := stream.read(64 * 1024):
        if response.read(len(chunk)) != chunk:
            return False
    return not response.read(1)

port = 18387
server = subprocess.Popen([sys.argv[1], "run", "start"], start_new_session=True,
                          env=dict(os.environ, PORT=str(port), HOSTNAME="127.0.0.1"))
try:
    deadline = time.monotonic() + 30
    for name in sys.argv[2:]:
        path = "/" + quote(name.removeprefix("public/"))
        while True:
            if server.poll() is not None:
                raise SystemExit("Production server stopped before the anonymous asset check.")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", path)
                response = conn.getresponse()
                if response.status != 200:
                    raise SystemExit(f"Anonymous GET {path} returned {response.status}, expected 200.")
                with Path(name).open("rb") as stream:
                    if not matches(response, stream):
                        raise SystemExit(f"Anonymous GET {path} did not return the public file.")
                break
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    raise SystemExit("Production server unavailable for the anonymous asset check.")
                time.sleep(0.2)
            finally:
                conn.close()
finally:
    try:
        os.killpg(server.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    server.wait()
"""


def candidate_checks(base, candidate, changed, commands, contract):
    for file in map(Path, changed):
        if any(file.is_relative_to(path) or Path(path).is_relative_to(file) for path in contract["inputs"]):
            raise HarnessError("The candidate changed a fixed benchmark driver or fixture.")
        if not any(file == Path(path) or ((base / path).is_dir() and file.is_relative_to(path))
                   for path in contract.get("targets", ())):
            raise HarnessError("The candidate changed a file outside the reviewed application targets. "
                               "Benchmark drivers and other unreviewed files must stay unchanged.")
    manager, scripts = project_scripts(base)
    new_manager, updated = project_scripts(candidate)
    if manager != new_manager or any(updated.get(name) != script for name, script in scripts.items()):
        raise HarnessError("The candidate changed an existing package script or the package manager.")
    assets = sorted(p for p in changed if p.startswith("public/") and (candidate / p).is_file())
    if not assets:
        return 0
    if not manager or "start" not in scripts:
        raise HarnessError("Cannot verify anonymous public files without a production start script.")
    commands.append(shlex.join(["/usr/bin/python3", "-I", "-c", _ASSET_PROBE, manager, *assets]))
    return len(assets)


def summary(commands, assets):
    # Never publish arbitrary command text, arguments, or their output.
    labels = []
    custom = 0
    for command in (commands[:-1] if assets else commands):
        match = re.fullmatch(
            r"(?:pnpm|npm|yarn|bun) (?:run )?(build|test|typecheck|type-check|lint|docs:check|check|verify|test:unit)",
            command,
        )
        if match:
            labels.append(match[1])
        else:
            custom += 1
    if custom:
        labels.append("custom project check" if custom == 1 else f"{custom} custom project checks")
    if assets:
        labels.append(f"anonymous HTTP 200 and content match for {assets} public file{'s' if assets != 1 else ''}")
    if not labels:
        return "No project checks configured."
    return "Passed locally in the offline sandbox: " + ", ".join(labels) + "."
