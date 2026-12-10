#!/usr/bin/env python3
"""Keep new firmware distfeeds/world without dropping old copies or user files."""

import copy, subprocess, sys, tarfile
from pathlib import Path

ARCHIVE = {
    "etc/apk/repositories.d/distfeeds.list": "etc/apk/distfeeds.list.pre-sysupgrade",
    "etc/apk/world": "etc/apk/world.pre-sysupgrade",
}


def prepare_backup(directory, overlay):
    native = directory / "native.tar.gz"
    subprocess.run(["sysupgrade", "-k", "-b", str(native)], check=True)
    extra = {p.lstrip("/") for p in (subprocess.check_output(["sysupgrade", "-c", "-l"], text=True).splitlines() if overlay else []) if p.startswith("/")}
    with tarfile.open(native, "r:gz") as src, tarfile.open(directory / "config.tar.gz", "w:gz", format=tarfile.GNU_FORMAT) as dst:
        names = {m.name for m in src.getmembers()} | extra
        mapped = {}
        for k, v in ARCHIVE.items():
            while v in names: v += ".old"
            mapped[k] = v
        for m in src.getmembers():
            t = copy.copy(m); t.name = mapped.get(m.name, m.name)
            dst.addfile(t, src.extractfile(m) if m.isfile() else None); extra.discard(m.name)
        for name in sorted(extra):
            dst.add("/" + name, arcname=mapped.get(name, name), recursive=False)
    native.unlink()


if __name__ == "__main__":
    prepare_backup(Path(sys.argv[1]), Path("/overlay/upper/etc").is_dir())
