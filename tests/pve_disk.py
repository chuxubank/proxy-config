"""Local fixture tests. Run with python3 -B tests/pve_disk.py."""

import contextlib, io, json, os, runpy, subprocess, tempfile, textwrap, unittest
from pathlib import Path
from unittest.mock import patch

DISK = runpy.run_path(str(Path(__file__).resolve().parents[1] / "roles/pve_openwrt/files/openwrt_disk.py"))
VMID, STORAGE, MIB = "200", "local-lvm", 1024**2
IMPORTED, UNRELATED, FOREIGN = "local-lvm:vm-200-disk-0", "local-lvm:vm-200-disk-1", "local-lvm:vm-201-disk-0"


class ProxmoxFixture:
    def __init__(self, d):
        self.dir, self.image = d, d / "openwrt.img"
        self.image.write_bytes(b"synthetic OpenWrt image")
        self.config, self.pending, self.vols, self.calls, self.writes = {}, None, {}, [], []
        self.running = self.start_after_probe = self.extra_part = self.fail_attach = self.fail_resize = False
        self.efi = self.remove_bios_on_grow = False
        self.root_start, self.root_sectors = 34816, 131072
        self.boot_start, self.fs_blocks, self.fs_type = 2048, 131072 // 8, "ext4"
        self.openwrt_release, self.fsck_rc, self.loop = True, 0, None
        self.config_lock = self.marker = self.bios_present = None
        self.bios_type, self.bios_seen = DISK["BIOS_BOOT_TYPE"], 0

    def add_vol(self, vol, *, content=None, size=128 * MIB, owner=VMID):
        p = self.dir / vol.partition(":")[2]
        p.write_bytes(self.image.read_bytes() if content is None else content)
        self.vols[vol] = {"path": p, "size": size, "owner": owner}

    def lock_op(self, action, vmid, slot, vol, ourlock):
        token = f"{vmid}:{slot}"
        if ourlock != DISK["OUR_LOCK"]:
            return "unsupported Proxmox lock"
        if action == "acquire":
            if self.running:
                return f"VM {vmid} must be stopped to change {slot}"
            if self.pending is not None:
                return "pending disk configuration changes"
            if self.config_lock and self.config_lock != ourlock:
                return f"VM is locked ({self.config_lock})"
            if self.config_lock == ourlock and self.marker != token:
                return f"VM is locked ({self.config_lock})"
            self.config_lock, self.marker = ourlock, token
            return None
        if self.running:
            return f"VM {vmid} must be stopped to change {slot}"
        if self.marker != token:
            return f"OpenWrt disk lock marker is missing for VM {vmid}"
        if self.config_lock not in (None, ourlock):
            return f"VM is locked ({self.config_lock})"
        self.config_lock = self.marker = None
        return None

    def config_text(self, mapping):
        lines = [f"{k}: {x},size=128M" for k, x in mapping.items()]
        if self.config_lock:
            lines.append(f"lock: {self.config_lock}")
        return "\n".join(lines)

    def partition_table(self):
        ptype = DISK["PART_TYPES"]["gpt" if self.efi else "dos"]
        parts = [
            {"node": "/dev/loop42p1", "start": self.boot_start, "size": self.root_start - self.boot_start, "type": ptype, "bootable": True},
            {"node": "/dev/loop42p2", "start": self.root_start, "size": self.root_sectors, "type": ptype},
        ]
        show_bios = self.efi if self.bios_present is None else self.bios_present
        if show_bios:
            parts.append({"node": "/dev/loop42p128", "start": DISK["BIOS_BOOT_START"], "size": DISK["BIOS_BOOT_SECTORS"], "type": self.bios_type})
            self.bios_seen += 1
        if self.extra_part:
            parts.append({"node": "/dev/loop42p3", "start": 200000, "size": 4096, "type": ptype})
        table = {"label": "gpt" if self.efi else "dos", "unit": "sectors", "sectorsize": 512, "partitions": parts}
        if self.efi:
            table["lastlba"] = self.vols[self.loop]["size"] // 512 - 34
        return {"partitiontable": table}

    def run(self, cmd, *, input, capture_output, text, check, env):
        def out(s="", rc=0, err=""):
            return subprocess.CompletedProcess(cmd, rc, stdout=s, stderr=err)

        self.calls.append(tuple(cmd))
        b, v, *a = cmd
        if b == "perl":
            vmid_a, action, slot, vol, _marker, ourlock = a[a.index("--") + 1 :]
            resumed = action == "acquire" and self.config_lock == ourlock
            err = self.lock_op(action, vmid_a, slot, vol, ourlock)
            return out(rc=1, err=err) if err else out("resume" if resumed else "")
        if b == "qm":
            if v == "config":
                mapping = self.pending if self.pending is not None and len(a) == 1 else self.config
                return out(self.config_text(mapping))
            if v == "status":
                return out("status: running" if self.running else "status: stopped")
            if v == "importdisk":
                if self.config_lock:
                    return out(rc=1, err=f"VM is locked ({self.config_lock})")
                self.writes.append(("import", IMPORTED))
                self.add_vol(IMPORTED)
                self.config["unused0"] = IMPORTED
                return out()
            if v == "set":
                if self.config_lock and "--skiplock" not in a:
                    return out(rc=1, err=f"VM is locked ({self.config_lock})")
                if self.fail_attach:
                    self.fail_attach = False
                    return out(rc=1, err="qm set failed")
                self.writes.append(("attach", a[2]))
                self.config = {k: x for k, x in self.config.items() if x != a[2]} | {a[1].removeprefix("--"): a[2]}
                return out()
            if v == "resize":
                if self.config_lock and "--skiplock" not in a:
                    return out(rc=1, err=f"VM is locked ({self.config_lock})")
                if self.fail_resize:
                    self.fail_resize = False
                    return out(rc=1, err="qm resize failed")
                vol = self.config[a[1]]
                self.writes.append(("virtual disk", vol))
                self.vols[vol]["size"] = int(a[2].removesuffix("M")) * MIB
                return out()
        if b == "pvesm":
            rows = "\n".join(f"{k} raw images {i['size']} {i['owner']}" for k, i in self.vols.items() if k.startswith(f"{a[0]}:") and i["owner"] == a[2])
            return out(rows if v == "list" else str(self.vols[a[0]]["path"]))
        if b == "qemu-img":
            return out(rc=int(Path(a[-2]).read_bytes() != Path(a[-1]).read_bytes()))
        if b == "losetup":
            self.loop = None if v == "--detach" else next(k for k, i in self.vols.items() if str(i["path"]) == a[-1])
            return out("" if v == "--detach" else "/dev/loop42")
        if b == "blockdev":
            return out(str(self.vols[self.loop]["size"] if a[0] == "/dev/loop42" else self.root_sectors * 512))
        if b == "sfdisk" and v == "--json":
            return out(json.dumps(self.partition_table()))
        if b == "sfdisk" and v == "-N":
            assert a == ["2", "/dev/loop42"] and input == f"{self.root_start},+\n"
            self.writes.append(("partition", self.loop))
            if self.efi:
                lastlba = self.vols[self.loop]["size"] // 512 - 34
                self.root_sectors = lastlba - self.root_start + 1
            else:
                self.root_sectors = self.vols[self.loop]["size"] // 512 - self.root_start
            if self.remove_bios_on_grow:
                self.bios_present = False
            return out()
        if b == "blkid":
            return out(self.fs_type)
        if b == "dumpe2fs":
            return out(f"Block count: {self.fs_blocks}\nBlock size: 4096\n")
        if b == "debugfs":
            if self.start_after_probe:
                self.running = True
            return out(f"DISTRIB_ID='{'OpenWrt' if self.openwrt_release else 'Other'}'\nDISTRIB_TARGET='x86/64'\n")
        if b == "e2fsck":
            self.writes.append(("fsck", self.loop))
            return out(rc=self.fsck_rc)
        if b == "resize2fs":
            self.writes.append(("filesystem", self.loop))
            self.fs_blocks = self.root_sectors // 8
            return out()
        raise AssertionError(cmd)


class OpenWrtDiskTests(unittest.TestCase):
    def new_pve(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return ProxmoxFixture(Path(d.name))

    def manage(self, pve, image_type="ext4-combined"):
        with patch.object(subprocess, "run", pve.run), contextlib.redirect_stdout(io.StringIO()):
            DISK["manage_disk"](VMID, "scsi0", STORAGE, str(pve.image), image_type, "256M", 256 * MIB)

    def test_detached_import_recovery_and_idempotency(self):
        p = self.new_pve()
        p.add_vol(UNRELATED, content=b"other")
        p.config["unused0"] = UNRELATED
        with self.assertRaisesRegex(DISK["DiskError"], f"found 0.*{UNRELATED}"):
            self.manage(p)
        self.assertEqual((p.writes, p.config), ([], {"unused0": UNRELATED}))
        self.assertIsNone(p.config_lock)

        p.add_vol(IMPORTED)
        p.config["unused1"] = IMPORTED
        self.manage(p)
        self.assertEqual(p.config, {"unused0": UNRELATED, "scsi0": IMPORTED})
        self.assertEqual(p.writes, [(op, IMPORTED) for op in ("attach", "virtual disk", "partition", "fsck", "filesystem")])
        self.assertIsNone(p.config_lock)
        self.assertTrue(all(c[:2] != ("qm", "resize") or "--skiplock" in c for c in p.calls))

        p2 = self.new_pve()
        p2.add_vol(IMPORTED)
        p2.add_vol(UNRELATED)
        p2.config.update(unused0=IMPORTED, unused1=UNRELATED)
        with self.assertRaisesRegex(DISK["DiskError"], f"found 2.*{IMPORTED}.*{UNRELATED}"):
            self.manage(p2)
        self.assertEqual(p2.writes, [])
        self.assertIsNone(p2.config_lock)

        p3 = self.new_pve()
        p3.fail_attach = True
        with self.assertRaisesRegex(DISK["DiskError"], "qm set failed"):
            self.manage(p3)
        self.assertEqual((p3.writes, p3.config), ([("import", IMPORTED)], {"unused0": IMPORTED}))
        self.assertEqual((p3.config_lock, p3.marker), (DISK["OUR_LOCK"], f"{VMID}:scsi0"))
        self.manage(p3)
        self.assertIsNone(p3.config_lock)
        p3.calls.clear()
        p3.writes.clear()
        self.manage(p3)
        self.assertEqual(p3.writes, [])
        self.assertFalse(any(c[0] in {"qemu-img", "debugfs"} for c in p3.calls))
        self.assertIsNone(p3.loop)
        self.assertIsNone(p3.config_lock)

    def test_unsafe_attached_disks_are_never_mutated(self):
        cases = [
            ("foreign", dict(vol=FOREIGN, owner="201"), {}, "not a raw image owned by VM 200", lambda p: not any(c[0] == "losetup" for c in p.calls)),
            ("non_openwrt", dict(content=b"other"), {"openwrt_release": False}, "release markers were not found", lambda p: all("--read-only" in c for c in p.calls if c[:2] == ("losetup", "--find"))),
            ("extra_part", {}, {"extra_part": True}, "Unexpected OpenWrt partition layout", lambda p: p.loop is None),
            ("pending", {}, {"pending": {"scsi0": UNRELATED}}, "pending disk configuration changes", lambda p: all(c[0] == "qm" for c in p.calls)),
            ("started", {}, {"start_after_probe": True}, "must be stopped to change scsi0", lambda p: p.loop is None),
            ("wrong_fs", {}, {"fs_type": "xfs"}, "Expected ext4", lambda p: not any(c[:2] in {("qm", "resize"), ("sfdisk", "-N")} for c in p.calls)),
            ("oversize_fs", {}, {"fs_blocks": 10**9}, "exceeds partition bounds", lambda p: all("--read-only" in c for c in p.calls if c[:2] == ("losetup", "--find"))),
        ]
        for name, vkw, attrs, pattern, check in cases:
            with self.subTest(name=name):
                p = self.new_pve()
                vol = vkw.pop("vol", IMPORTED)
                p.add_vol(vol, **vkw)
                p.config["scsi0"] = vol
                for k, v in attrs.items():
                    setattr(p, k, v)
                with self.assertRaisesRegex(DISK["DiskError"], pattern):
                    self.manage(p)
                self.assertEqual(p.writes, [])
                self.assertTrue(check(p))
                if name == "started":
                    self.assertEqual(p.config_lock, DISK["OUR_LOCK"])
                else:
                    self.assertIsNone(p.config_lock)
                    self.assertIsNone(p.marker)

    def test_fsck_retry_and_running_vm_deferral(self):
        p = self.new_pve()
        p.add_vol(IMPORTED, size=256 * MIB)
        p.config["scsi0"] = IMPORTED
        p.fsck_rc = 4
        with self.assertRaisesRegex(DISK["DiskError"], "e2fsck -f failed"):
            self.manage(p)
        self.assertEqual(p.writes, [("partition", IMPORTED), ("fsck", IMPORTED)])
        self.assertEqual((p.config_lock, p.marker), (DISK["OUR_LOCK"], f"{VMID}:scsi0"))
        p.writes.clear()
        p.fsck_rc = 1
        self.manage(p)
        self.assertEqual(p.writes, [("fsck", IMPORTED), ("filesystem", IMPORTED)])
        self.assertIsNone(p.loop)
        self.assertIsNone(p.config_lock)
        self.assertIsNone(p.marker)

        p2 = self.new_pve()
        p2.add_vol(IMPORTED)
        p2.config["scsi0"] = IMPORTED
        p2.running = True
        self.manage(p2)
        self.assertEqual(p2.writes, [])
        self.assertTrue(all(c[0] == "qm" for c in p2.calls))
        self.assertIsNone(p2.config_lock)

    def test_resize_failure_keeps_lock_until_retry(self):
        p = self.new_pve()
        p.fail_resize = True
        with self.assertRaisesRegex(DISK["DiskError"], "qm resize failed"):
            self.manage(p)
        self.assertEqual(p.config.get("scsi0"), IMPORTED)
        self.assertEqual((p.config_lock, p.marker), (DISK["OUR_LOCK"], f"{VMID}:scsi0"))
        self.assertEqual([op for op, _ in p.writes], ["import", "attach"])
        self.manage(p)
        self.assertIsNone(p.config_lock)
        self.assertIsNone(p.marker)
        self.assertIn(("filesystem", IMPORTED), p.writes)

    def test_foreign_and_recovered_config_locks(self):
        p = self.new_pve()
        p.add_vol(IMPORTED)
        p.config["scsi0"] = IMPORTED
        p.config_lock = "snapshot"
        with self.assertRaisesRegex(DISK["DiskError"], r"VM is locked \(snapshot\)"):
            self.manage(p)
        self.assertEqual(p.writes, [])
        self.assertEqual(p.config_lock, "snapshot")

        live = self.new_pve()
        live.add_vol(IMPORTED)
        live.config["scsi0"] = IMPORTED
        live.config_lock = DISK["OUR_LOCK"]
        live.marker = "not-ours"
        with self.assertRaisesRegex(DISK["DiskError"], r"VM is locked \(import\)"):
            self.manage(live)
        self.assertEqual(live.writes, [])
        self.assertEqual(live.marker, "not-ours")

        own = self.new_pve()
        own.add_vol(IMPORTED, size=256 * MIB)
        own.config["scsi0"] = IMPORTED
        own.config_lock = DISK["OUR_LOCK"]
        own.marker = f"{VMID}:scsi0"
        self.manage(own)
        self.assertIsNone(own.config_lock)
        self.assertIsNone(own.marker)
        self.assertIn(("filesystem", IMPORTED), own.writes)

    def test_readonly_filesystem_probe_precedes_growth(self):
        p = self.new_pve()
        p.add_vol(IMPORTED)
        p.config["scsi0"] = IMPORTED
        self.manage(p)

        def idx(pred):
            return next(i for i, c in enumerate(p.calls) if pred(c))

        ro = idx(lambda c: c[:2] == ("losetup", "--find") and "--read-only" in c)
        blkid = idx(lambda c: c[0] == "blkid")
        dump = idx(lambda c: c[0] == "dumpe2fs")
        debug = idx(lambda c: c[0] == "debugfs")
        resize = idx(lambda c: c[:2] == ("qm", "resize"))
        part = idx(lambda c: c[:2] == ("sfdisk", "-N"))
        self.assertLess(ro, blkid)
        self.assertLess(blkid, dump)
        self.assertLess(dump, debug)
        self.assertLess(debug, resize)
        self.assertLess(resize, part)
        writable = [i for i, c in enumerate(p.calls) if c[:2] == ("losetup", "--find") and "--read-only" not in c]
        self.assertLess(blkid, writable[0])
        self.assertLess(writable[0], part)
        self.assertIn("--skiplock", p.calls[resize])
        acquire = idx(lambda c: c[0] == "perl" and "acquire" in c)
        release = max(i for i, c in enumerate(p.calls) if c[0] == "perl" and "release" in c)
        self.assertLess(acquire, resize)
        self.assertLess(part, release)

    def test_stock_efi_bios_boot_partition(self):
        p = self.new_pve()
        p.efi = True
        p.boot_start = DISK["STOCK_BOOT_START"]
        p.root_start = DISK["STOCK_BOOT_START"] + 32768
        p.add_vol(IMPORTED)
        p.config["scsi0"] = IMPORTED
        self.manage(p, "ext4-combined-efi")
        self.assertGreaterEqual(p.bios_seen, 2)
        self.assertFalse(any(c[0] == "sfdisk" and "128" in c[1:] for c in p.calls))
        self.assertIn(("filesystem", IMPORTED), p.writes)
        self.assertIsNone(p.config_lock)
        part = next(i for i, c in enumerate(p.calls) if c[:2] == ("sfdisk", "-N"))
        blkid = next(i for i, c in enumerate(p.calls) if c[0] == "blkid")
        writable = [i for i, c in enumerate(p.calls) if c[:2] == ("losetup", "--find") and "--read-only" not in c]
        self.assertLess(blkid, writable[0])
        self.assertLess(writable[0], part)

        bad = self.new_pve()
        bad.efi = True
        bad.boot_start = DISK["STOCK_BOOT_START"]
        bad.root_start = DISK["STOCK_BOOT_START"] + 32768
        bad.bios_type = "00000000-0000-0000-0000-000000000000"
        bad.add_vol(IMPORTED)
        bad.config["scsi0"] = IMPORTED
        with self.assertRaisesRegex(DISK["DiskError"], "Unsafe OpenWrt BIOS boot partition"):
            self.manage(bad, "ext4-combined-efi")
        self.assertEqual(bad.writes, [])
        self.assertIsNone(bad.config_lock)

        extra = self.new_pve()
        extra.efi = True
        extra.boot_start = DISK["STOCK_BOOT_START"]
        extra.root_start = DISK["STOCK_BOOT_START"] + 32768
        extra.extra_part = True
        extra.add_vol(IMPORTED)
        extra.config["scsi0"] = IMPORTED
        with self.assertRaisesRegex(DISK["DiskError"], "Unexpected OpenWrt partition layout"):
            self.manage(extra, "ext4-combined-efi")
        self.assertEqual(extra.writes, [])

        dropped = self.new_pve()
        dropped.efi = True
        dropped.boot_start = DISK["STOCK_BOOT_START"]
        dropped.root_start = DISK["STOCK_BOOT_START"] + 32768
        dropped.remove_bios_on_grow = True
        dropped.add_vol(IMPORTED)
        dropped.config["scsi0"] = IMPORTED
        with self.assertRaisesRegex(DISK["DiskError"], "Unexpected partition layout after growing"):
            self.manage(dropped, "ext4-combined-efi")
        self.assertIn(("partition", IMPORTED), dropped.writes)
        self.assertNotIn(("filesystem", IMPORTED), dropped.writes)
        self.assertEqual(dropped.config_lock, DISK["OUR_LOCK"])


class GuestLockProgramTests(unittest.TestCase):
    def run_lock(self, root, action, conf, vol, *, running=False, marker=None):
        lib = root / "lib"
        (lib / "PVE" / "QemuServer").mkdir(parents=True, exist_ok=True)
        events, conf_path, marker_path = root / "events", root / "conf.json", root / "marker"
        events.write_text("")
        conf_path.write_text(json.dumps(conf))
        if marker_path.exists():
            marker_path.unlink()
        if marker is not None:
            marker_path.write_text(marker)
        (lib / "PVE" / "QemuConfig.pm").write_text(textwrap.dedent(r"""
            package PVE::QemuConfig;
            use strict;
            use warnings;
            use JSON::PP;
            sub note {
                open my $fh, ">>", $ENV{PVE_OPENWRT_FAKE_EVENTS} or die $!;
                print $fh $_[0], "\n";
                close $fh;
            }
            sub load_config {
                note("load");
                open my $fh, "<", $ENV{PVE_OPENWRT_FAKE_CONF} or die $!;
                local $/;
                my $raw = <$fh> // "";
                close $fh;
                return $raw eq "" ? {} : JSON::PP::decode_json($raw);
            }
            sub write_config {
                my ($class, $vmid, $conf) = @_;
                die "write outside qemu-server lock\n" if !$ENV{PVE_OPENWRT_LOCK_HELD};
                note("write:" . ($conf->{lock} // ""));
                open my $fh, ">", $ENV{PVE_OPENWRT_FAKE_CONF} or die $!;
                print $fh JSON::PP::encode_json($conf);
                close $fh;
            }
            sub lock_config {
                my ($class, $vmid, $code) = @_;
                die "nested qemu-server lock\n" if $ENV{PVE_OPENWRT_LOCK_HELD};
                $ENV{PVE_OPENWRT_LOCK_HELD} = 1;
                note("lock");
                my $res = eval { $code->() };
                my $err = $@;
                note("unlock");
                delete $ENV{PVE_OPENWRT_LOCK_HELD};
                die $err if $err;
                return defined $res ? $res : 1;
            }
            1;
        """))
        (lib / "PVE" / "QemuServer" / "Helpers.pm").write_text(textwrap.dedent(r"""
            package PVE::QemuServer::Helpers;
            use strict;
            use warnings;
            sub vm_running_locally {
                die "running check outside qemu-server lock\n" if !$ENV{PVE_OPENWRT_LOCK_HELD};
                PVE::QemuConfig::note("running");
                return $ENV{PVE_OPENWRT_RUNNING} ? 1 : 0;
            }
            1;
        """))
        env = {
            **os.environ,
            "LC_ALL": "C",
            "PVE_OPENWRT_FAKE_CONF": str(conf_path),
            "PVE_OPENWRT_FAKE_EVENTS": str(events),
            "PERL5LIB": str(lib),
        }
        if running:
            env["PVE_OPENWRT_RUNNING"] = "1"
        proc = subprocess.run(
            ["perl", "-e", DISK["PVE_LOCK_PROGRAM"], "--",
             VMID, action, "scsi0", vol, str(marker_path), DISK["OUR_LOCK"]],
            capture_output=True, text=True, check=False, env=env,
        )
        saved = json.loads(conf_path.read_text() or "{}")
        token = marker_path.read_text() if marker_path.exists() else None
        return proc, saved, token, events.read_text().splitlines() if events.exists() else []

    def test_acquire_checks_running_inside_lock_before_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc, saved, token, events = self.run_lock(root, "acquire", {"pending": {}, "scsi0": IMPORTED}, IMPORTED)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(saved.get("lock"), "import")
            self.assertEqual(token, f"openwrt-disk\n{VMID}\nscsi0\n")
            self.assertEqual(events, ["lock", "load", "running", "write:import", "unlock"])

            running, saved, token, events = self.run_lock(root, "acquire", {"pending": {}, "scsi0": IMPORTED}, IMPORTED, running=True)
            self.assertNotEqual(running.returncode, 0)
            self.assertIn("must be stopped", running.stderr)
            self.assertNotIn("lock", saved)
            self.assertIsNone(token)
            self.assertEqual(events, ["lock", "load", "running", "unlock"])

    def test_foreign_lock_pending_and_recovery_across_attach(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            foreign, saved, token, _ = self.run_lock(root, "acquire", {"lock": "snapshot", "pending": {}, "scsi0": IMPORTED}, IMPORTED)
            self.assertNotEqual(foreign.returncode, 0)
            self.assertIn("VM is locked (snapshot)", foreign.stderr)
            self.assertEqual(saved.get("lock"), "snapshot")
            self.assertIsNone(token)

            pending, saved, token, _ = self.run_lock(
                root, "acquire", {"pending": {"delete": "scsi0"}, "scsi0": IMPORTED}, IMPORTED,
            )
            self.assertNotEqual(pending.returncode, 0)
            self.assertIn("pending disk configuration changes", pending.stderr)
            self.assertNotIn("lock", saved)
            self.assertIsNone(token)

            live, saved, token, _ = self.run_lock(root, "acquire", {"lock": "import", "pending": {}, "scsi0": IMPORTED}, IMPORTED)
            self.assertNotEqual(live.returncode, 0)
            self.assertEqual(saved.get("lock"), "import")
            self.assertIsNone(token)

            first, saved, token, _ = self.run_lock(root, "acquire", {"pending": {}}, "")
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(token, f"openwrt-disk\n{VMID}\nscsi0\n")
            saved["scsi0"] = IMPORTED
            second, saved, token, events = self.run_lock(root, "acquire", saved, IMPORTED, marker=token)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(saved.get("lock"), "import")
            self.assertNotIn("write:import", events)
            released, saved, token, _ = self.run_lock(root, "release", saved, IMPORTED, marker=f"openwrt-disk\n{VMID}\nscsi0\n")
            self.assertEqual(released.returncode, 0, released.stderr)
            self.assertNotIn("lock", saved)
            self.assertIsNone(token)

            kept, saved, token, _ = self.run_lock(
                root, "release", {"lock": "snapshot", "pending": {}}, "", marker=f"openwrt-disk\n{VMID}\nscsi0\n",
            )
            self.assertNotEqual(kept.returncode, 0)
            self.assertEqual(saved.get("lock"), "snapshot")
            self.assertEqual(token, f"openwrt-disk\n{VMID}\nscsi0\n")


if __name__ == "__main__":
    unittest.main()
