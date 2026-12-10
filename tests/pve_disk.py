"""Local fixture tests. Run with python3 -B tests/pve_disk.py."""

import contextlib, io, json, runpy, subprocess, tempfile, unittest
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
        self.running = self.start_after_probe = self.extra_part = self.fail_attach = False
        self.root_start, self.root_sectors, self.fs_blocks, self.openwrt_release, self.fsck_rc, self.loop = 34816, 131072, 131072 // 8, True, 0, None

    def add_vol(self, vol, *, content=None, size=128 * MIB, owner=VMID):
        p = self.dir / vol.partition(":")[2]; p.write_bytes(self.image.read_bytes() if content is None else content)
        self.vols[vol] = {"path": p, "size": size, "owner": owner}

    def run(self, cmd, *, input, capture_output, text, check, env):
        out = lambda s="", rc=0: subprocess.CompletedProcess(cmd, rc, stdout=s, stderr="")
        self.calls.append(cmd); b, v, *a = cmd
        if b == "qm":
            if v == "config": return out("\n".join(f"{k}: {x},size=128M" for k, x in (self.pending if self.pending is not None and len(a) == 1 else self.config).items()))
            if v == "status": return out("status: running" if self.running else "status: stopped")
            if v == "importdisk": self.writes.append(("import", IMPORTED)); self.add_vol(IMPORTED); self.config["unused0"] = IMPORTED; return out()
            if v == "set":
                if self.fail_attach: self.fail_attach = False; return out(rc=1)
                self.writes.append(("attach", a[2])); self.config = {k: x for k, x in self.config.items() if x != a[2]} | {a[1].removeprefix("--"): a[2]}; return out()
            if v == "resize": vol = self.config[a[1]]; self.writes.append(("virtual disk", vol)); self.vols[vol]["size"] = int(a[2].removesuffix("M")) * MIB; return out()
        if b == "pvesm": return out("\n".join(f"{k} raw images {i['size']} {i['owner']}" for k, i in self.vols.items() if k.startswith(f"{a[0]}:") and i["owner"] == a[2]) if v == "list" else str(self.vols[a[0]]["path"]))
        if b == "qemu-img": return out(rc=int(Path(a[-2]).read_bytes() != Path(a[-1]).read_bytes()))
        if b == "losetup": self.loop = None if v == "--detach" else next(k for k, i in self.vols.items() if str(i["path"]) == a[-1]); return out("" if v == "--detach" else "/dev/loop42")
        if b == "blockdev": return out(str(self.vols[self.loop]["size"] if a[0] == "/dev/loop42" else self.root_sectors * 512))
        if b == "sfdisk" and v == "--json":
            parts = [{"node": "/dev/loop42p1", "start": 2048, "size": 32768, "type": "83", "bootable": True}, {"node": "/dev/loop42p2", "start": self.root_start, "size": self.root_sectors, "type": "83"}]
            if self.extra_part: parts.append({"node": "/dev/loop42p3", "start": 200000, "size": 4096, "type": "83"})
            return out(json.dumps({"partitiontable": {"label": "dos", "unit": "sectors", "sectorsize": 512, "partitions": parts}}))
        if b == "sfdisk" and v == "-N":
            assert a == ["2", "/dev/loop42"] and input == f"{self.root_start},+\n"
            self.writes.append(("partition", self.loop)); self.root_sectors = self.vols[self.loop]["size"] // 512 - self.root_start; return out()
        if b == "blkid": return out("ext4")
        if b == "dumpe2fs": return out(f"Block count: {self.fs_blocks}\nBlock size: 4096\n")
        if b == "debugfs":
            if self.start_after_probe: self.running = True
            return out(f"DISTRIB_ID='{'OpenWrt' if self.openwrt_release else 'Other'}'\nDISTRIB_TARGET='x86/64'\n")
        if b == "e2fsck": self.writes.append(("fsck", self.loop)); return out(rc=self.fsck_rc)
        if b == "resize2fs": self.writes.append(("filesystem", self.loop)); self.fs_blocks = self.root_sectors // 8; return out()
        raise AssertionError(cmd)


class OpenWrtDiskTests(unittest.TestCase):
    def new_pve(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup); return ProxmoxFixture(Path(d.name))

    def manage(self, pve):
        with patch.object(subprocess, "run", pve.run), contextlib.redirect_stdout(io.StringIO()):
            DISK["manage_disk"](VMID, "scsi0", STORAGE, str(pve.image), "ext4-combined", "256M", 256 * MIB)

    def test_detached_import_recovery_and_idempotency(self):
        p = self.new_pve(); p.add_vol(UNRELATED, content=b"other"); p.config["unused0"] = UNRELATED
        with self.assertRaisesRegex(DISK["DiskError"], f"found 0.*{UNRELATED}"): self.manage(p)
        self.assertEqual((p.writes, p.config), ([], {"unused0": UNRELATED}))

        p.add_vol(IMPORTED); p.config["unused1"] = IMPORTED; self.manage(p)
        self.assertEqual(p.config, {"unused0": UNRELATED, "scsi0": IMPORTED})
        self.assertEqual(p.writes, [(op, IMPORTED) for op in ("attach", "virtual disk", "partition", "fsck", "filesystem")])

        p2 = self.new_pve(); p2.add_vol(IMPORTED); p2.add_vol(UNRELATED); p2.config.update(unused0=IMPORTED, unused1=UNRELATED)
        with self.assertRaisesRegex(DISK["DiskError"], f"found 2.*{IMPORTED}.*{UNRELATED}"): self.manage(p2)
        self.assertEqual(p2.writes, [])

        p3 = self.new_pve(); p3.fail_attach = True
        with self.assertRaisesRegex(DISK["DiskError"], "qm set failed"): self.manage(p3)
        self.assertEqual((p3.writes, p3.config), ([("import", IMPORTED)], {"unused0": IMPORTED}))
        self.manage(p3); p3.calls.clear(); p3.writes.clear(); self.manage(p3)
        self.assertEqual(p3.writes, []); self.assertFalse(any(c[0] in {"qemu-img", "debugfs"} for c in p3.calls)); self.assertIsNone(p3.loop)

    def test_unsafe_attached_disks_are_never_mutated(self):
        cases = [
            ("foreign", dict(vol=FOREIGN, owner="201"), {}, "not a raw image owned by VM 200", lambda p: not any(c[0] == "losetup" for c in p.calls)),
            ("non_openwrt", dict(content=b"other"), {"openwrt_release": False}, "release markers were not found", lambda p: all("--read-only" in c for c in p.calls if c[:2] == ("losetup", "--find"))),
            ("extra_part", {}, {"extra_part": True}, "Unexpected OpenWrt partition layout", lambda p: p.loop is None),
            ("pending", {}, {"pending": {"scsi0": UNRELATED}}, "pending disk configuration changes", lambda p: all(c[0] == "qm" for c in p.calls)),
            ("started", {}, {"start_after_probe": True}, "must be stopped to change scsi0", lambda p: p.loop is None),
        ]
        for name, vkw, attrs, pattern, check in cases:
            with self.subTest(name=name):
                p = self.new_pve(); vol = vkw.pop("vol", IMPORTED); p.add_vol(vol, **vkw); p.config["scsi0"] = vol
                for k, v in attrs.items(): setattr(p, k, v)
                with self.assertRaisesRegex(DISK["DiskError"], pattern): self.manage(p)
                self.assertEqual(p.writes, []); self.assertTrue(check(p))

    def test_fsck_retry_and_running_vm_deferral(self):
        p = self.new_pve(); p.add_vol(IMPORTED, size=256 * MIB); p.config["scsi0"] = IMPORTED; p.fsck_rc = 4
        with self.assertRaisesRegex(DISK["DiskError"], "e2fsck -f failed"): self.manage(p)
        self.assertEqual(p.writes, [("partition", IMPORTED), ("fsck", IMPORTED)])
        p.writes.clear(); p.fsck_rc = 1; self.manage(p)
        self.assertEqual(p.writes, [("fsck", IMPORTED), ("filesystem", IMPORTED)]); self.assertIsNone(p.loop)

        p2 = self.new_pve(); p2.add_vol(IMPORTED); p2.config["scsi0"] = IMPORTED; p2.running = True; self.manage(p2)
        self.assertEqual(p2.writes, []); self.assertTrue(all(c[0] == "qm" for c in p2.calls))


if __name__ == "__main__":
    unittest.main()
