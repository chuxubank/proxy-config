#!/usr/bin/env python3
"""Manage the WARP proxy on Anthropic providers.

PATH PROXY updates that file and prints "updated" when it changes.
"- PROXY" reads JSON on stdin and, when it changes, writes JSON to stdout and
"updated" to stderr.
"--docker PROXY" reads and replaces /config/magpie/providers.json inside the
magpie container. The catalog is never written on the host.
Append --remove to clear a proxy only if it matches PROXY exactly.
"""

import json
import subprocess
import sys
from urllib.parse import urlparse

PROXY_HOSTS = {"api.anthropic.com"}
DOCKER_WRITE = (
    "umask 0077 && cat > /config/magpie/providers.json.tmp && "
    "chown 65532:65532 /config/magpie/providers.json.tmp && "
    "mv /config/magpie/providers.json.tmp /config/magpie/providers.json"
)


def anthropic(provider):
    if provider.get("preset") == "anthropic" or provider.get("id") in {"anthropic", "claude"}:
        return True
    for field in ("anthropic", "chat", "responses", "gemini"):
        host = urlparse(provider.get(field) or "").hostname
        if host in PROXY_HOSTS:
            return True
    return False


def apply_proxy(data, proxy, remove=False):
    """Set or clear the managed proxy. Return True when data changed."""
    providers = data.get("providers") if isinstance(data, dict) else None
    if not isinstance(providers, list):
        return False
    changed = False
    for provider in providers:
        if not isinstance(provider, dict) or not anthropic(provider):
            continue
        if remove and provider.get("proxy") == proxy:
            del provider["proxy"]
            changed = True
        elif not remove and provider.get("proxy") != proxy:
            provider["proxy"] = proxy
            changed = True
    return changed


def dump(data):
    return json.dumps(data, indent=2) + "\n"


def write_docker(payload):
    subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "--user",
            "0",
            "magpie",
            "/bin/bash",
            "-c",
            DOCKER_WRITE,
        ],
        input=payload.encode(),
        check=True,
    )


def update_docker(proxy, remove):
    raw = subprocess.check_output(
        ["docker", "exec", "magpie", "cat", "/config/magpie/providers.json"]
    )
    data = json.loads(raw)
    if not apply_proxy(data, proxy, remove):
        return False
    write_docker(dump(data))
    return True


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    remove = len(argv) == 3 and argv[-1] == "--remove"
    if len(argv) != 2 and not remove:
        print("usage: magpie-anthropic-proxy.py PATH|-|--docker PROXY [--remove]", file=sys.stderr)
        return 2
    target, proxy = argv[:2]
    if target == "--docker":
        if update_docker(proxy, remove):
            print("updated")
        return 0
    if target == "-":
        data = json.load(sys.stdin)
        if not apply_proxy(data, proxy, remove):
            return 0
        sys.stdout.write(dump(data))
        print("updated", file=sys.stderr)
        return 0
    with open(target, encoding="utf-8") as handle:
        data = json.load(handle)
    if not apply_proxy(data, proxy, remove):
        return 0
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(dump(data))
    print("updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
