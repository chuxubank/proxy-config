#!/usr/bin/env python3
"""Select and grow the OpenWrt disk on the Proxmox host."""

import contextlib, fcntl, json, os, re, subprocess, sys
from pathlib import Path


class DiskError(Exception):
    pass


# qm start / HA / the GUI all enter PVE::QemuConfig->lock_config and then check_lock.
# "import" is the QemuServer lock enum value that vm_start does not special-case (unlike backup
# and suspended) and that HA fence recovery does not strip. A separate perl process runs that
# critical section: PVE::Tools::lock_file only nests in-process, so holding the same flock while
# exec'ing qm deadlocks qm's own lock_config. Later qm set/resize use --skiplock for our lock.
OUR_LOCK = "import"
STATE_DIR = Path("/var/lib/pve-openwrt")
PART_TYPES = {"dos": "83", "gpt": "0fc63daf-8483-4772-8e79-3d69d8477de4"}
# ptgen GPT entry 128: BIOS boot at LBA 34, 478 sectors, up to the -l 256 image start at LBA 512.
BIOS_BOOT_TYPE = "21686148-6449-6e6f-744e-656564454649"
BIOS_BOOT_START, BIOS_BOOT_SECTORS, STOCK_BOOT_START = 34, 478, 512
PVE_LOCK_PROGRAM = r"""
use strict;
use warnings;
use PVE::QemuConfig;
use PVE::QemuServer::Helpers;

my ($vmid, $action, $slot, $vol, $marker, $ourlock) = @ARGV;
die "invalid OpenWrt disk lock request\n"
    if @ARGV != 6
    || $vmid !~ /^\d+$/
    || $action !~ /^(acquire|release)$/
    || $slot !~ /^scsi\d+$/
    || $ourlock ne "import"
    || $vol =~ /[\r\n]/
    || $marker !~ m{^/[A-Za-z0-9_./+-]+\z}
    || $marker =~ m{\.\.};

my $disk_re = qr/^(?:ide|sata|scsi|virtio|unused|efidisk|tpmstate)\d+\z/;

my $marker_text = "openwrt-disk\n$vmid\n$slot\n";

sub marker_is_ours {
    open my $fh, "<", $marker or return 0;
    local $/;
    return (<$fh> // "") eq $marker_text;
}

sub disk_volid {
    my ($conf, $key) = @_;
    my $raw = $conf->{$key} // "";
    return "" if ref($raw) || $raw eq "";
    my ($id) = split(/,/, $raw, 2);
    $id =~ s/^file=//;
    $id =~ s/^\s+//;
    $id =~ s/\s+\z//;
    return $id;
}

sub pending_disk_change {
    my ($conf) = @_;
    my $pending = $conf->{pending};
    return 0 if !$pending || ref($pending) ne "HASH";
    foreach my $key (keys %$pending) {
        return 1 if $key =~ $disk_re;
    }
    if (defined $pending->{delete} && !ref($pending->{delete})) {
        foreach my $key (split /[\s,;]+/, $pending->{delete}) {
            return 1 if $key =~ $disk_re;
        }
    }
    return 0;
}

sub assert_disk_refs {
    my ($conf) = @_;
    my $have = disk_volid($conf, $slot);
    die "VM $vmid disk references changed or are ambiguous for $slot\n" if $have ne $vol;
    return if $vol eq "";
    my $matches = 0;
    foreach my $key (keys %$conf) {
        $matches++ if $key =~ $disk_re && disk_volid($conf, $key) eq $vol;
    }
    die "VM $vmid disk references changed or are ambiguous for $slot\n" if $matches != 1;
}

my $code = sub {
    my $conf = PVE::QemuConfig->load_config($vmid);
    my $lock = $conf->{lock} // "";
    die "VM is locked ($lock)\n" if $lock ne "" && $lock ne $ourlock;
    die "VM is locked ($lock)\n" if $lock eq $ourlock && !marker_is_ours();
    die "VM $vmid must be stopped to change $slot\n"
        if PVE::QemuServer::Helpers::vm_running_locally($vmid);
    die "VM $vmid has pending disk configuration changes\n" if pending_disk_change($conf);
    if ($action eq "acquire") {
        assert_disk_refs($conf);
        if ($lock eq $ourlock) {
            print "resume\n";
            return;
        }
        open my $fh, ">", $marker or die "Cannot record OpenWrt disk lock for VM $vmid: $!\n";
        print {$fh} $marker_text or die "Cannot record OpenWrt disk lock for VM $vmid: $!\n";
        close $fh or die "Cannot record OpenWrt disk lock for VM $vmid: $!\n";
        $conf->{lock} = $ourlock;
        PVE::QemuConfig->write_config($vmid, $conf);
    } else {
        die "OpenWrt disk lock marker is missing for VM $vmid\n" if !$lock && !marker_is_ours();
        if ($lock eq $ourlock) {
            delete $conf->{lock};
            PVE::QemuConfig->write_config($vmid, $conf);
        }
        unlink $marker or die "Cannot remove OpenWrt disk lock marker for VM $vmid: $!\n";
    }
};

PVE::QemuConfig->lock_config($vmid, $code);
"""


def run(*cmd, stdin=None, allowed=(0,)):
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, check=False, env={**os.environ, "LC_ALL": "C"})
    if r.returncode not in allowed:
        raise DiskError(f"{cmd[0]} {cmd[1]} failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")
    return r


def pve_guest_lock(action, vmid, slot, vol):
    return run(
        "perl", "-e", PVE_LOCK_PROGRAM, "--",
        vmid, action, slot, "" if vol is None else vol, str(STATE_DIR / f"{vmid}.marker"), OUR_LOCK,
    ).stdout.strip()


@contextlib.contextmanager
def offline_exclusion(vmid, slot, vol):
    """Own the QEMU config lock for one stopped guest, then drop it before any qm command."""
    acquisition = pve_guest_lock("acquire", vmid, slot, vol)
    state = {"mutated": acquisition == "resume"}
    try:
        yield state
    except Exception as exc:
        if state["mutated"]:
            raise DiskError(f"{exc}; VM {vmid} remains locked ({OUR_LOCK}) until preparation succeeds") from exc
        with contextlib.suppress(DiskError, OSError):
            pve_guest_lock("release", vmid, slot, vol)
        raise
    else:
        pve_guest_lock("release", vmid, slot, vol)


def disk_config(vmid):
    def parse(*opts):
        disks = {}
        text = run("qm", "config", vmid, *opts).stdout
        for k, v in re.findall(r"^((?:ide|sata|scsi|virtio|unused|efidisk|tpmstate)\d+):([^\n]*)", text, re.M):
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
            compared = run("qemu-img", "compare", "-f", "raw", "-F", "raw", image, path, allowed=(0, 1))
            if size >= img_size and compared.returncode == 0:
                matches.append(vol)
        except (DiskError, OSError, ValueError) as e:
            print(f"Could not verify unused volume {vol}: {e}", file=sys.stderr)
    if len(matches) != 1:
        raise DiskError(f"Expected one unused volume matching {image}, found {len(matches)}. Unused volumes: {listed}")
    return matches[0]


@contextlib.contextmanager
def loop_device(path, read_only=False):
    flags = ("--read-only",) if read_only else ()
    loop = run("losetup", "--find", "--show", "--partscan", *flags, path).stdout.strip()
    if not re.fullmatch(r"/dev/loop\d+", loop):
        raise DiskError(f"Unexpected loop device for {path}: {loop}")
    try:
        yield loop
    finally:
        run("losetup", "--detach", loop)


def probe_layout(loop):
    table = json.loads(run("sfdisk", "--json", loop).stdout)["partitiontable"]
    parts, sec, label = table["partitions"], table["sectorsize"], table["label"]
    root_type, disk_bytes = PART_TYPES.get(label), int(run("blockdev", "--getsize64", loop).stdout)
    if root_type is None or table.get("unit") != "sectors" or sec not in (512, 4096):
        raise DiskError(f"Unexpected OpenWrt partition layout on {loop}")
    by_node = {}
    for part in parts:
        node = part.get("node")
        if not node or node in by_node:
            raise DiskError(f"Unexpected OpenWrt partition layout on {loop}")
        by_node[node] = part
    boot_node, root_node, bios_node = f"{loop}p1", f"{loop}p2", f"{loop}p128"
    boot, root = by_node.get(boot_node), by_node.get(root_node)
    if boot is None or root is None:
        raise DiskError(f"Unexpected OpenWrt partition layout on {loop}")
    bios = by_node.get(bios_node) if label == "gpt" else None
    allowed = {boot_node, root_node, *([bios_node] if bios is not None else [])}
    if set(by_node) != allowed:
        raise DiskError(f"Unexpected OpenWrt partition layout on {loop}")
    if bios is not None and (
        sec != 512 or str(bios.get("type", "")).lower() != BIOS_BOOT_TYPE or bios.get("start") != BIOS_BOOT_START
        or bios.get("size") != BIOS_BOOT_SECTORS or boot.get("start") != STOCK_BOOT_START
    ):
        raise DiskError(f"Unsafe OpenWrt BIOS boot partition on {loop}")
    try:
        fits = (
            0 < boot["start"] < boot["start"] + boot["size"] <= root["start"]
            < root["start"] + root["size"] <= disk_bytes // sec
            and str(root["type"]).lower() == root_type
            and (label != "gpt" or root["start"] + root["size"] - 1 <= table["lastlba"])
        )
    except (KeyError, TypeError) as exc:
        raise DiskError(f"Unexpected OpenWrt partition layout on {loop}") from exc
    if not fits:
        raise DiskError(f"Unsafe OpenWrt partition boundaries or root type on {loop}")
    if int(run("blockdev", "--getsize64", root["node"]).stdout) != root["size"] * sec:
        raise DiskError(f"Kernel partition size differs from the partition table on {loop}")
    return label, disk_bytes, sec, boot, root, bios


def _part_key(part, drop=()):
    if part is None:
        return None
    return {k: v for k, v in part.items() if k != "node" and k not in drop}


def layout_key(info, keep_size=True):
    return info[0], info[2], _part_key(info[3]), _part_key(info[4], () if keep_size else ("size",)), _part_key(info[5])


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
    release = run("debugfs", "-R", "cat /etc/openwrt_release", dev).stdout
    meta = {k: v.strip("'\"") for k, v in re.findall(r"^(DISTRIB_ID|DISTRIB_TARGET)=(.*)$", release, re.M)}
    if meta != {"DISTRIB_ID": "OpenWrt", "DISTRIB_TARGET": "x86/64"}:
        raise DiskError(f"OpenWrt x86/64 release markers were not found on {dev}")


def inspect_openwrt(path, vol, target_bytes):
    """Read partition, filesystem type, and filesystem size before any writer is started."""
    with loop_device(path, read_only=True) as loop:
        info = probe_layout(loop)
        needs_fs = fs_needs_growth(info[4], info[2])
        need_disk = info[1] < target_bytes
        need_part = info[1] - (info[4]["start"] + info[4]["size"]) * info[2] > 2 * 1024**2
        if need_disk or need_part or needs_fs:
            require_openwrt(info[4]["node"])
            if info[0] == "dos" and max(info[1], target_bytes) // info[2] > 2**32:
                raise DiskError(f"Disk size for {vol} exceeds the MBR sector limit")
        return info, need_disk, need_part, needs_fs


def grow_ext4(state, vmid, slot, vol, path, target, target_bytes):
    info, need_disk, need_part, needs_fs = inspect_openwrt(path, vol, target_bytes)
    if not (need_disk or need_part or needs_fs):
        return
    require_stopped(vmid, slot, vol)
    if need_disk:
        state["mutated"] = True
        run("qm", "resize", vmid, slot, target, "--skiplock", "1")
        print(f"Changed OpenWrt disk: grew {vol} to {target}")
        resized, _, need_part, needs_fs = inspect_openwrt(path, vol, target_bytes)
        if layout_key(resized) != layout_key(info) or resized[1] < target_bytes:
            raise DiskError(f"Disk geometry unexpectedly changed on {vol}")
        info = resized
        require_stopped(vmid, slot, vol)
    if need_part:
        state["mutated"] = True
        require_stopped(vmid, slot, vol)
        with loop_device(path) as loop:
            run("sfdisk", "-N", "2", loop, stdin=f"{info[4]['start']},+\n")
        print(f"Changed OpenWrt disk: grew partition 2 on {vol}")
        grown, _, _, needs_fs = inspect_openwrt(path, vol, target_bytes)
        if layout_key(grown, False) != layout_key(info, False) or grown[4]["size"] <= info[4]["size"]:
            raise DiskError(f"Unexpected partition layout after growing {vol}")
        info = grown
    if needs_fs:
        state["mutated"] = True
        require_stopped(vmid, slot, vol)
        with loop_device(path) as loop:
            probed = probe_layout(loop)
            if layout_key(probed) != layout_key(info) or not fs_needs_growth(probed[4], probed[2]):
                raise DiskError(f"Unexpected partition layout after growing {vol}")
            require_openwrt(probed[4]["node"])
            run("e2fsck", "-f", "-y", probed[4]["node"], allowed=(0, 1))
            run("resize2fs", probed[4]["node"])
            print(f"Changed OpenWrt disk: grew the ext4 root on {vol}")


def resize_attached(state, vmid, slot, vol, path, size, image, image_type, target, target_bytes):
    if "ext4" in image_type:
        grow_ext4(state, vmid, slot, vol, path, target, target_bytes)
    elif size < target_bytes:
        compared = run("qemu-img", "compare", "-f", "raw", "-F", "raw", image, path, allowed=(0, 1))
        if size < Path(image).stat().st_size or compared.returncode != 0:
            raise DiskError(f"Cannot verify {vol} against {image} before virtual disk growth")
        require_stopped(vmid, slot, vol)
        state["mutated"] = True
        run("qm", "resize", vmid, slot, target, "--skiplock", "1")
        print(f"Changed OpenWrt disk: grew {vol} to {target}")


def prepare_unused(vmid, slot, storage, image, image_type, target, target_bytes):
    with offline_exclusion(vmid, slot, None) as state:
        cfg = disk_config(vmid)
        if cfg.get(slot) is not None:
            raise DiskError(f"VM {vmid} disk references changed before attaching a volume")
        vol = verified_import(vmid, cfg, storage, image)
        if require_stopped(vmid, slot, None) != cfg:
            raise DiskError(f"VM {vmid} disk references changed before attaching {vol}")
        state["mutated"] = True
        run("qm", "set", vmid, f"--{slot}", vol, "--skiplock", "1")
        print(f"Changed OpenWrt disk: attached {vol} to {slot}")
        require_stopped(vmid, slot, vol)
        path, size = owned_raw(vmid, vol)
        resize_attached(state, vmid, slot, vol, path, size, image, image_type, target, target_bytes)


def manage_disk(vmid, slot, storage, image, image_type, target, target_bytes):
    cfg = disk_config(vmid)
    vol = cfg.get(slot)
    if run("qm", "status", vmid).stdout.strip() != "status: stopped":
        if vol is None:
            raise DiskError(f"VM {vmid} must be stopped to attach {slot}")
        print(f"VM {vmid} is running. OpenWrt disk growth is deferred until it is stopped.")
        return
    if vol is None:
        if not any(k.startswith("unused") for k in cfg):
            run("qm", "importdisk", vmid, image, storage, "--format", "raw")
            print(f"Changed OpenWrt disk: imported {image}")
        prepare_unused(vmid, slot, storage, image, image_type, target, target_bytes)
        return
    with offline_exclusion(vmid, slot, vol) as state:
        require_stopped(vmid, slot, vol)
        path, size = owned_raw(vmid, vol)
        resize_attached(state, vmid, slot, vol, path, size, image, image_type, target, target_bytes)


if __name__ == "__main__":
    try:
        vmid, slot, storage, image, image_type, target, target_bytes = sys.argv[1:]
        if not vmid.isdecimal() or not re.fullmatch(r"scsi\d+", slot):
            raise DiskError(f"Invalid VM ID or slot: {vmid}/{slot}")
        # This flock only serializes our own script. It is not the QEMU config lock.
        STATE_DIR.mkdir(mode=0o700, exist_ok=True)
        with (STATE_DIR / f"{vmid}.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manage_disk(vmid, slot, storage, image, image_type, target, int(target_bytes))
    except (DiskError, OSError, ValueError, KeyError) as error:
        sys.exit(f"OpenWrt disk preparation failed: {error}")
