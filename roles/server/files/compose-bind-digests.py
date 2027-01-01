#!/usr/bin/env python3
"""Fingerprint configuration bind mounts managed by the server role."""

import hashlib, json, stat, sys
from pathlib import Path

BINDS = {
    "caddy": ("caddy/Caddyfile", "caddy/site"),
    "xray": ("xray",),
    "magpie": ("magpie-cdp/renewal.mjs",),
    "gemini_web2api": ("gemini-web2api/config.json",),
    "prometheus": ("prometheus.yml",),
    "grafana": ("grafana/provisioning", "grafana/dashboards"),
}


def digest(root, sources):
    h = hashlib.sha256()
    for src in sources:
        p = root / src
        for e in [p, *(sorted(p.rglob("*")) if p.is_dir() and not p.is_symlink() else [])]:
            try: mode = e.lstat().st_mode
            except FileNotFoundError: continue
            val = str(e.readlink()) if stat.S_ISLNK(mode) else hashlib.sha256(e.read_bytes()).hexdigest() if stat.S_ISREG(mode) else ""
            h.update(json.dumps([str(e.relative_to(root)), mode, val]).encode())
    return h.hexdigest()


if __name__ == "__main__":
    r = Path(sys.argv[1])
    print(json.dumps({f"PROXY_{k.upper()}_BIND_SHA256": digest(r, v) for k, v in BINDS.items()}))
