"""Run with Ansible's Python interpreter; no router or live inventory is used."""

import io, json, os, runpy, subprocess, tarfile, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import yaml
from ansible.errors import AnsibleConnectionFailure
from ansible.plugins.action import reboot

ROOT, VANTAGE, OLD, TARGET = Path(__file__).resolve().parents[1], "https://theme.invalid/packages.adb", "25.12.4", "25.12.5"
OPENWRT = ROOT / "roles/openwrt"
FAKE_APK = """#!/usr/bin/env python3
import json, sys
from pathlib import Path
root, args = Path(__file__).parent, sys.argv[1:]
with (root / "apk.log").open("a") as f: print(json.dumps(args), file=f)
assert "--allow-untrusted" not in args and args[args.index("--repositories-file") + 1] == "/dev/null"
repos = [b for a, b in zip(args, args[1:]) if a == "--repository"]
assert any(r.startswith("https://mirror.invalid/openwrt/") for r in repos)
if "https://theme.invalid/packages.adb" in repos and (root / "broken-feed").exists(): sys.exit("synthetic Vantage feed outage")
if "add" in args and "--simulate" not in args:
    with (root / "world").open("a") as f:
        for p in args[args.index("add") + 1:]:
            if not p.startswith("--"): print(p, file=f)
            if p == "python3": (root / "python-present").touch()
"""
read_yaml = lambda p: yaml.safe_load(p.read_text())


class OpenwrtTests(unittest.TestCase):
    def test_backup_keep_files_and_reboot_contract(self):
        helper = runpy.run_path(str(OPENWRT / "files/prepare-sysupgrade-backup.py"))["prepare_backup"]
        df, arch, world = "etc/apk/repositories.d/distfeeds.list", "etc/apk/distfeeds.list.pre-sysupgrade", "etc/apk/world"
        native = {"etc/config/network": b"net", "usr/share/sing-box/tailscale/tailscaled.state": b"ts", arch: b"prev"}
        for overlay in (False, True):
            with self.subTest(overlay=overlay), tempfile.TemporaryDirectory() as tmp:
                root, extra = Path(tmp), {"etc/user.conf": b"pref", df: b"old"}
                for n, d in extra.items(): (root / n).parent.mkdir(parents=True, exist_ok=True); (root / n).write_bytes(d)
                def make_native(args, *, check):
                    assert check and args[:3] == ["sysupgrade", "-k", "-b"]
                    with tarfile.open(args[3], "w:gz") as t:
                        for n, d in (native | {world: b"w"} | ({} if overlay else {df: b"old"})).items():
                            m = tarfile.TarInfo(n); m.size = len(d); t.addfile(m, io.BytesIO(d))
                orig_add = tarfile.TarFile.add
                with patch.object(subprocess, "run", side_effect=make_native),                      patch.object(subprocess, "check_output", return_value="\n".join("/" + k for k in extra)) as listed,                      patch.object(tarfile.TarFile, "add", lambda t, n, **kw: orig_add(t, root / n.lstrip("/"), **kw)):
                    helper(root, overlay)
                    (listed.assert_called_once_with(["sysupgrade", "-c", "-l"], text=True) if overlay else listed.assert_not_called())
                with tarfile.open(root / "config.tar.gz") as b:
                    self.assertNotIn(df, b.getnames()); self.assertNotIn(world, b.getnames())
                    self.assertEqual((b.extractfile(arch + ".old").read(), b.extractfile(world + ".pre-sysupgrade").read()), (b"old", b"w"))
                    for n, d in native.items(): self.assertEqual(b.extractfile(n).read(), d)
                    self.assertEqual("etc/user.conf" in b.getnames(), overlay)

        block = next(t["ansible.builtin.blockinfile"]["block"] for t in read_yaml(OPENWRT / "tasks/main.yml") if "ansible.builtin.blockinfile" in t)
        self.assertTrue({"/etc/sing-box/", "/etc/xray/", "/etc/init.d/sing-box", "/etc/nftables.d/10-side-router-masq.nft",
                         "/etc/sysctl.d/12-side-router.conf", "/usr/share/sing-box/tailscale/", "/etc/tailscale/"} <= set(block.splitlines()))

        tasks = read_yaml(OPENWRT / "tasks/sysupgrade.yml")
        t = next(x for x in tasks if "ansible.builtin.reboot" in x)
        self.assertNotIn("retries", t); self.assertNotIn("until", t)
        self.assertEqual([tasks[tasks.index(t) + 1]["ansible.builtin.import_tasks"], tasks[tasks.index(t) + 2]["ansible.builtin.import_tasks"]],
                         ["apk_repositories.yml", "bootstrap_python.yml"])
        act = object.__new__(reboot.ActionModule)
        act._task = SimpleNamespace(action="ansible.builtin.reboot", args=t["ansible.builtin.reboot"])
        act._connection = SimpleNamespace(reset=lambda: None, set_option=lambda *_: None, get_option=lambda _: 5)
        dist, flashes, probes = dict(name="openwrt", version=OLD, family="openwrt"), [], iter(["before", AnsibleConnectionFailure("drop"), "after"])
        def run_cmd(cmd, **_):
            if cmd.startswith("/sbin/sysupgrade"): flashes.append(cmd); raise AnsibleConnectionFailure("closed")
            if cmd == act.DEFAULT_BOOT_TIME_COMMAND:
                v = next(probes)
                if isinstance(v, Exception): raise v
                return dict(rc=0, stdout=v, stderr="")
            return dict(rc=0, stdout="root", stderr="")
        with patch.object(act, "_low_level_execute_command", side_effect=run_cmd), patch.object(reboot.time, "sleep"):
            self.assertFalse(act.perform_reboot({}, dist)["failed"])
            self.assertTrue(act.validate_reboot(dist, 5, {"previous_boot_time": "before"})["rebooted"])
        self.assertEqual(len(flashes), 1)
        with patch.object(act, "_low_level_execute_command", return_value=dict(rc=1, stdout="", stderr="flash failed")) as fl:
            r = act.perform_reboot({}, dist); fl.assert_called_once(); self.assertTrue(r["failed"])
        now = datetime.now(timezone.utc)
        with patch.object(act, "get_system_boot_time", return_value="before"), patch.object(reboot, "datetime") as clk, patch.object(reboot.time, "sleep"):
            clk.now.side_effect = [now, now, now + timedelta(seconds=361)]
            self.assertTrue(act.validate_reboot(dist, 5, {"previous_boot_time": "before"})["failed"])

    def test_vantage_isolation_and_release_guards(self):
        def setup_root():
            d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup); root = Path(d.name)
            (root / "world").touch(); apk = root / "apk"; apk.write_text(FAKE_APK); apk.chmod(0o700)
            def set_rel(rel, feeds):
                (root / "os-release").write_text(f'ID=openwrt\nVERSION_ID="{rel}"\n')
                (root / "distfeeds.list").write_text(f"# fixture\nhttps://old.invalid/releases/{feeds}/packages/base/packages.adb\n")
            def repo_tasks():
                ts = read_yaml(OPENWRT / "tasks/apk_repositories.yml")
                ts[0]["ansible.builtin.raw"] = ts[0]["ansible.builtin.raw"].replace("/etc/os-release", "{{ fixture_release | quote }}").replace("/etc/apk/repositories.d/distfeeds.list", "{{ fixture_distfeeds | quote }}")
                return ts
            def boot_tasks():
                ts = read_yaml(OPENWRT / "tasks/bootstrap_python.yml")
                ts[0]["ansible.builtin.raw"] = ts[1]["block"][-1]["ansible.builtin.raw"] = "test -e {{ fixture_python | quote }}"
                ts[1]["block"][0:1] = repo_tasks(); return ts
            def play(tasks, **extra):
                pb = root / "play.yml"
                pb.write_text(yaml.safe_dump([{"hosts": "localhost", "connection": "local", "gather_facts": False,
                    "vars": read_yaml(OPENWRT / "defaults/main.yml") | {
                        "openwrt_package_mirror": "https://mirror.invalid/openwrt/", "openwrt_vantage_repository": VANTAGE,
                        "openwrt_vantage_packages": ["luci-theme-vantage"], "fixture_release": str(root / "os-release"),
                        "fixture_distfeeds": str(root / "distfeeds.list"), "fixture_python": str(root / "python-present"),
                        "xray_openwrt_packages": ["xray-core"], "sing_box_openwrt_packages": ["kmod-tun", "sing-box"],
                    } | extra, "environment": {"PATH": f"{root}:{os.environ['PATH']}"},
                    "module_defaults": {"community.general.apk": {"world": str(root / "world")}}, "tasks": tasks}], sort_keys=False))
                return subprocess.run(["ansible-playbook", "-i", "localhost,", str(pb)], cwd=ROOT, text=True, capture_output=True,
                                      env=os.environ | {"PATH": f"{root}:{os.environ['PATH']}", "ANSIBLE_INVENTORY_ENABLED": "host_list"}, timeout=90)
            def prov(key_down=False):
                refresh = next(t for t in read_yaml(OPENWRT / "tasks/main.yml") if "community.general.apk" in t)
                clients = sum((read_yaml(ROOT / "roles" / c / "tasks/install_openwrt.yml") for c in ("xray_client", "sing-box_client")), [])
                opt = read_yaml(OPENWRT / "tasks/vantage.yml")[0]; key, keep, _, _, uci = opt["block"]
                feed = key.pop("community.openwrt.apk_feed"); assert "key_url" in feed and not feed["update_cache"]
                key["ansible.builtin.fail" if key_down else "ansible.builtin.debug"] = {"msg": "synthetic Vantage key outage" if key_down else "key ok"}
                keep["ansible.builtin.blockinfile"]["path"] = str(root / "sysupgrade.conf")
                uci.pop("community.openwrt.uci"); uci["ansible.builtin.fail"] = {"msg": "must not select theme"}
                return boot_tasks() + repo_tasks() + [refresh] + clients + [opt]
            set_rel(TARGET, TARGET)
            return root, set_rel, repo_tasks, boot_tasks, play, prov

        root, _, _, _, play, prov = setup_root()
        r = play(prov(key_down=True)); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("synthetic Vantage key outage", r.stdout)
        self.assertEqual(set((root / "world").read_text().split()), {"python3", "xray-core", "kmod-tun", "sing-box"})

        root, _, _, _, play, prov = setup_root()
        cf = root / "customfeeds.list"; cf.write_text(VANTAGE + "\n"); (root / "broken-feed").touch()
        tasks = prov(); r = play(tasks); self.assertEqual(r.returncode, 0, r.stdout + r.stderr); self.assertIn("synthetic Vantage feed outage", r.stdout)
        calls = [json.loads(l) for l in (root / "apk.log").read_text().splitlines()]
        self.assertNotIn(VANTAGE, [x for c in calls[:-1] for x in c]); self.assertIn(VANTAGE, calls[-1])
        self.assertEqual(set((root / "world").read_text().split()), {"python3", "xray-core", "kmod-tun", "sing-box"})
        (root / "apk.log").unlink(); self.assertEqual(play(tasks).returncode, 0)
        self.assertFalse(any("add" in c for c in [json.loads(l) for l in (root / "apk.log").read_text().splitlines()]))

        root, set_rel, repo_tasks, boot_tasks, play, _ = setup_root()
        for rel, feeds in [(OLD, OLD), (TARGET, OLD)]:
            set_rel(rel, feeds)
            self.assertNotEqual(play(repo_tasks() + boot_tasks(), openwrt_apk_expected_release=TARGET).returncode, 0)
            self.assertFalse((root / "apk.log").exists())


if __name__ == "__main__":
    unittest.main()
