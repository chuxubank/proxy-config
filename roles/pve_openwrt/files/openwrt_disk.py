#!/usr/bin/env python3
"""Select and grow the OpenWrt disk on the Proxmox host."""

import contextlib, fcntl, json, os, re, subprocess, sys
from pathlib import Path


class DiskError(Exception):
    pass


def run(*cmd, stdin=None, allowed=(0,)):
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, check=False, env={**os.environ, "LC_ALL": "C"})
    if r.returncode not in allowed:
        raise DiskError(f"{cmd[0]} {cmd[1]} failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")
    return r


def disk_config(vmid):
    def parse(*opts):
        disks = {}
        for k, v in re.findall(r"^((?:ide|sata|scsi|virtio|unused|efidisk|tpmstate)\d+):([^\n]*)", run("qm", "config", vmid, *opts).stdout, re.M):
            vol = v.partition(",")[0].strip().removeprefix("file=")
            if not vol or k in disks:
                raise DiskError(f"Invalid or duplicate disk entry for VM {vmid}: {k}: {v}")
            disks[k] = vol
        return disks
    cur = parse("--current", "1")
    if parse() != cur:
        raise DiskError(f"VM {vmid} has pending disk configuration changes")
    return cur


def require_stopped(vmid, slot, vol):
    cfg = disk_config(vmid)
    if cfg.get(slot) != vol or (vol is not None and list(cfg.values()).count(vol) != 1):
        raise DiskError(f"VM {vmid} disk references changed or are ambiguous for {slot}")
    if run("qm", "status", vmid).stdout.strip() != "status: stopped":
        raise DiskError(f"VM {vmid} must be stopped to change {slot}")
    return cfg


def owned_raw(vmid, vol):
    storage, sep, _ = vol.partition(":")
    if not sep or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", storage):
        raise DiskError(f"Unsupported Proxmox volume ID {vol}")
    for row in run("pvesm", "list", storage, "--vmid", vmid).stdout.splitlines():
        f = row.split()
        if len(f) == 5 and f[:3] == [vol, "raw", "images"] and f[4] == vmid:
            path = run("pvesm", "path", vol).stdout.strip()
            if not Path(path).is_absolute():
                raise DiskError(f"Invalid path for Proxmox volume {vol}")
            return path, int(f[3])
    raise DiskError(f"Volume {vol} is not a raw image owned by VM {vmid}")


def verified_import(vmid, cfg, storage, image):
    cands = [v for k, v in cfg.items() if k.startswith("unused")]
    listed = ", ".join(cands) or "none"
    try:
        img_size = Path(image).stat().st_size
    except OSError as e:
        raise DiskError(f"Cannot inspect {image}. Unused volumes: {listed}: {e}") from e
    matches = []
    for vol in cands:
        if not vol.startswith(f"{storage}:") or list(cfg.values()).count(vol) != 1:
            continue
        try:
            path, size = owned_raw(vmid, vol)
            if size >= img_size and run("qemu-img", "compare", "-f", "raw", "-F", "raw", image, path, allowed=(0, 1)).returncode == 0:
                matches.append(vol)
        except (DiskError, OSError, ValueError) as e:
            print(f"Could not verify unused volume {vol}: {e}", file=sys.stderr)
    if len(matches) != 1:
        raise DiskError(f"Expected one unused volume matching {image}, found {len(matches)}. Unused volumes: {listed}")
    return matches[0]


@contextlib.contextmanager
def loop_device(path, read_only=False):
    loop = run("losetup", "--find", "--show", "--partscan", *(("--read-only",) if read_only else ()), path).stdout.strip()
    if not re.fullmatch(r"/dev/loop\d+", loop):
        raise DiskError(f"Unexpected loop device for {path}: {loop}")
    try:
        yield loop
    finally:
        run("losetup", "--detach", loop)


def probe_layout(loop):
    t = json.loads(run("sfdisk", "--json", loop).stdout)["partitiontable"]
    parts, sec, label, dsz = t["partitions"], t["sectorsize"], t["label"], int(run("blockdev", "--getsize64", loop).stdout)
    rtype = {"dos": "83", "gpt": "0fc63daf-8483-4772-8e79-3d69d8477de4"}.get(label)
    if rtype is None or t["unit"] != "sectors" or sec not in (512, 4096) or [p["node"] for p in parts] != [f"{loop}p1", f"{loop}p2"]:
        raise DiskError(f"Unexpected OpenWrt partition layout on {loop}")
    boot, root = parts
    if (not 0 < boot["start"] < boot["start"] + boot["size"] <= root["start"] < root["start"] + root["size"] <= dsz // sec
            or root["type"].lower() != rtype or (label == "gpt" and root["start"] + root["size"] - 1 > t["lastlba"])):
        raise DiskError(f"Unsafe OpenWrt partition boundaries or root type on {loop}")
    if int(run("blockdev", "--getsize64", root["node"]).stdout) != root["size"] * sec:
        raise DiskError(f"Kernel partition size differs from the partition table on {loop}")
    return label, dsz, sec, boot, root


def layout_key(info, keep_size=True):
    drop = {"node"} if keep_size else {"node", "size"}
    return info[0], info[2], {k: v for k, v in info[3].items() if k != "node"}, {k: v for k, v in info[4].items() if k not in drop}


def fs_needs_growth(root, sec):
    dev = root["node"]
    if (fs := run("blkid", "-p", "-s", "TYPE", "-o", "value", dev).stdout.strip()) != "ext4":
        raise DiskError(f"Expected ext4 on {dev}, found {fs}")
    f = dict(re.findall(r"^(Block count|Block size):\s*(\d+)\s*$", run("dumpe2fs", "-h", dev).stdout, re.M))
    blocks, limit = int(f["Block count"]), root["size"] * sec // int(f["Block size"])
    if not 0 < blocks <= limit:
        raise DiskError(f"Filesystem on {dev} exceeds partition bounds or is empty")
    return blocks < limit


def require_openwrt(dev):
    meta = {k: v.strip("'\"") for k, v in re.findall(r"^(DISTRIB_ID|DISTRIB_TARGET)=(.*)$", run("debugfs", "-R", "cat /etc/openwrt_release", dev).stdout, re.M)}
    if meta != {"DISTRIB_ID": "OpenWrt", "DISTRIB_TARGET": "x86/64"}:
        raise DiskError(f"OpenWrt x86/64 release markers were not found on {dev}")


def grow_ext4(vmid, slot, vol, path, target, target_bytes):
    can_grow = lambda i: i[1] - (i[4]["start"] + i[4]["size"]) * i[2] > 2 * 1024**2
    def grow_fs(info):
        if fs_needs_growth(info[4], info[2]):
            require_openwrt(info[4]["node"])
            run("e2fsck", "-f", "-y", info[4]["node"], allowed=(0, 1))
            run("resize2fs", info[4]["node"])
            print(f"Changed OpenWrt disk: grew the ext4 root on {vol}")
    with loop_device(path, read_only=True) as loop:
        orig = probe_layout(loop)
        need_disk = orig[1] < target_bytes
        if not (need_disk or can_grow(orig) or fs_needs_growth(orig[4], orig[2])):
            return
        require_openwrt(orig[4]["node"])
        if orig[0] == "dos" and max(orig[1], target_bytes) // orig[2] > 2**32:
            raise DiskError(f"Disk size for {vol} exceeds the MBR sector limit")
    if need_disk:
        require_stopped(vmid, slot, vol)
        run("qm", "resize", vmid, slot, target)
        print(f"Changed OpenWrt disk: grew {vol} to {target}")
    require_stopped(vmid, slot, vol)
    with loop_device(path) as loop:
        cur = probe_layout(loop)
        if layout_key(cur) != layout_key(orig) or cur[1] < target_bytes:
            raise DiskError(f"Disk geometry unexpectedly changed on {vol}")
        if (reprobe := can_grow(cur)):
            require_openwrt(cur[4]["node"])
            run("sfdisk", "-N", "2", loop, stdin=f"{cur[4]['start']},+\n")
            print(f"Changed OpenWrt disk: grew partition 2 on {vol}")
        else:
            grow_fs(cur)
    if reprobe:
        require_stopped(vmid, slot, vol)
        with loop_device(path) as loop:
            exp = probe_layout(loop)
            if layout_key(exp, False) != layout_key(cur, False) or exp[4]["size"] <= cur[4]["size"]:
                raise DiskError(f"Unexpected partition layout after growing {vol}")
            grow_fs(exp)


def manage_disk(vmid, slot, storage, image, image_type, target, target_bytes):
    cfg = disk_config(vmid)
    vol = cfg.get(slot)
    if run("qm", "status", vmid).stdout.strip() != "status: stopped":
        if vol is None:
            raise DiskError(f"VM {vmid} must be stopped to attach {slot}")
        print(f"VM {vmid} is running. OpenWrt disk growth is deferred until it is stopped.")
        return
    if vol is None:
        cfg = require_stopped(vmid, slot, None)
        if not any(k.startswith("unused") for k in cfg):
            run("qm", "importdisk", vmid, image, storage, "--format", "raw")
            print(f"Changed OpenWrt disk: imported {image}")
            cfg = require_stopped(vmid, slot, None)
        vol = verified_import(vmid, cfg, storage, image)
        if require_stopped(vmid, slot, None) != cfg:
            raise DiskError(f"VM {vmid} disk references changed before attaching {vol}")
        run("qm", "set", vmid, f"--{slot}", vol)
        print(f"Changed OpenWrt disk: attached {vol} to {slot}")
    require_stopped(vmid, slot, vol)
    path, size = owned_raw(vmid, vol)
    if "ext4" in image_type:
        grow_ext4(vmid, slot, vol, path, target, target_bytes)
    elif size < target_bytes:
        if size < Path(image).stat().st_size or run("qemu-img", "compare", "-f", "raw", "-F", "raw", image, path, allowed=(0, 1)).returncode != 0:
            raise DiskError(f"Cannot verify {vol} against {image} before virtual disk growth")
        require_stopped(vmid, slot, vol)
        run("qm", "resize", vmid, slot, target)
        print(f"Changed OpenWrt disk: grew {vol} to {target}")


if __name__ == "__main__":
    try:
        vmid, slot, storage, image, image_type, target, target_bytes = sys.argv[1:]
        if not vmid.isdecimal() or not re.fullmatch(r"scsi\d+", slot):
            raise DiskError(f"Invalid VM ID or slot: {vmid}/{slot}")
        with open(f"/run/lock/pve-openwrt-{vmid}.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manage_disk(vmid, slot, storage, image, image_type, target, int(target_bytes))
    except (DiskError, OSError, ValueError, KeyError) as error:
        sys.exit(f"OpenWrt disk preparation failed: {error}")
