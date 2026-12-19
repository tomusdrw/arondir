"""Print a Docker/Podman seccomp profile for nested, unprivileged bubblewrap."""

import hashlib
import json
import urllib.request

# Retain the rest of Docker's default syscall filter. Pin the source and digest
# so deploying the same release does not silently change its permissions.
REVISION = "a0fa70805f742f7da15b367770d802ea2a86c68b"
URL = f"https://raw.githubusercontent.com/moby/profiles/{REVISION}/seccomp/default.json"
SHA256 = "3320527d4568265ac97a077609b1bfd4cfd0d789eeb9239b7e094b1526675406"


def main():
    with urllib.request.urlopen(URL, timeout=30) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise SystemExit("Unexpected Docker seccomp profile digest")

    profile = json.loads(data)
    profile["syscalls"].append(
        {"names": ["clone", "unshare", "mount", "umount2", "pivot_root"], "action": "SCMP_ACT_ALLOW"}
    )
    print(json.dumps(profile))


if __name__ == "__main__":
    main()
