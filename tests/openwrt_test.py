"""Run with Ansible's Python interpreter; no router or live inventory is used."""

import io, json, os, runpy, shlex, shutil, subprocess, tarfile, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import yaml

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
        self.assertEqual(t["ansible.builtin.reboot"].get("test_command"), "id")
        self.assertTrue(t["ansible.builtin.reboot"]["reboot_command"].startswith("/sbin/sysupgrade -v -f "))
        restore = next(task for task in tasks if task.get("ansible.builtin.import_tasks") == "bootstrap_python.yml")
        self.assertGreater(tasks.index(restore), tasks.index(t))
        self.assertEqual(restore["vars"]["openwrt_apk_expected_release"], "{{ openwrt_version }}")

    def test_vantage_isolation_and_release_guards(self):
        # Feed packages only: upstream sing-box APK is included when sing_box_on_openwrt.
        sing_box_distro = read_yaml(ROOT / "roles/sing-box_client/vars/main.yml")["sing_box_openwrt_packages"]
        self.assertNotIn("sing-box", sing_box_distro)
        feed_world = {"python3", "xray-core", *sing_box_distro}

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
                ts[0]["ansible.builtin.raw"] = ts[2]["block"][-1]["ansible.builtin.raw"] = "test -e {{ fixture_python | quote }}"
                ts[1:2] = [dict(task, when=ts[1]["when"]) for task in repo_tasks()]
                return ts
            def play(tasks, **extra):
                pb = root / "play.yml"
                pb.write_text(yaml.safe_dump([{"hosts": "localhost", "connection": "local", "gather_facts": False,
                    "vars": read_yaml(OPENWRT / "defaults/main.yml") | {
                        "openwrt_package_mirror": "https://mirror.invalid/openwrt/", "openwrt_vantage_repository": VANTAGE,
                        "openwrt_vantage_packages": ["luci-theme-vantage"], "fixture_release": str(root / "os-release"),
                        "fixture_distfeeds": str(root / "distfeeds.list"), "fixture_python": str(root / "python-present"),
                        "xray_openwrt_packages": ["xray-core"], "sing_box_openwrt_packages": sing_box_distro,
                        "sing_box_on_openwrt": False,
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
            return root, set_rel, boot_tasks, play, prov

        root, _, _, play, prov = setup_root()
        r = play(prov(key_down=True)); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("synthetic Vantage key outage", r.stdout)
        calls = [json.loads(l) for l in (root / "apk.log").read_text().splitlines()]
        self.assertFalse(any("sing-box" in arg for c in calls for arg in c))
        self.assertEqual(set((root / "world").read_text().split()), feed_world)
        self.assertNotIn("sing-box", (root / "world").read_text().split())

        root, _, _, play, prov = setup_root()
        (root / "broken-feed").touch()
        tasks = prov(); r = play(tasks); self.assertEqual(r.returncode, 0, r.stdout + r.stderr); self.assertIn("synthetic Vantage feed outage", r.stdout)
        calls = [json.loads(l) for l in (root / "apk.log").read_text().splitlines()]
        self.assertNotIn(VANTAGE, [x for c in calls[:-1] for x in c]); self.assertIn(VANTAGE, calls[-1])
        self.assertFalse(any("sing-box" in arg for c in calls for arg in c))
        self.assertEqual(set((root / "world").read_text().split()), feed_world)
        self.assertNotIn("sing-box", (root / "world").read_text().split())
        (root / "apk.log").unlink(); self.assertEqual(play(tasks).returncode, 0)
        self.assertFalse(any("add" in c for c in [json.loads(l) for l in (root / "apk.log").read_text().splitlines()]))

        root, set_rel, boot_tasks, play, _ = setup_root()
        for rel, feeds in [(OLD, OLD), (TARGET, OLD)]:
            set_rel(rel, feeds)
            for python_present in (False, True):
                marker = root / "python-present"
                if python_present:
                    marker.touch()
                else:
                    marker.unlink(missing_ok=True)
                result = play(boot_tasks(), openwrt_apk_expected_release=TARGET)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("OpenWrt release/feed mismatch", result.stdout)
            self.assertFalse((root / "apk.log").exists())

    def test_install_tag_selection_reaches_packages_and_keeps_skip(self):
        """--tags install must gather facts and install through dynamic includes; --skip-tags must not."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roles = ["openwrt", "xray_client", "sing-box_client"]
            for role in roles:
                shutil.copytree(ROOT / "roles" / role, root / "roles" / role)

            release, feeds = root / "os-release", root / "distfeeds.list"
            release.write_text(f'ID=openwrt\nVERSION_ID="{TARGET}"\n')
            feeds.write_text(f"https://old.invalid/releases/{TARGET}/packages/base/packages.adb\n")
            repo_tasks = root / "roles/openwrt/tasks/apk_repositories.yml"
            repo_tasks.write_text(repo_tasks.read_text().replace("/etc/os-release", shlex.quote(str(release)))
                                  .replace("/etc/apk/repositories.d/distfeeds.list", shlex.quote(str(feeds))))
            world = root / "world"
            world.touch()
            apk = root / "apk"
            apk.write_text(FAKE_APK)
            apk.chmod(0o700)

            env = os.environ | {"PATH": f"{root}:{os.environ['PATH']}", "ANSIBLE_INVENTORY_ENABLED": "host_list"}
            play = {"hosts": "localhost", "connection": "local", "gather_facts": False, "roles": roles,
                    "module_defaults": {"community.general.apk": {"world": str(world)}},
                    "environment": {"PATH": env["PATH"]}}
            # Select the real OpenWrt package tasks while skipping host init-script and UCI writes.
            variables = {"ansible_facts": {"distribution": "OpenWrt", "system": "Linux"},
                         "sing_box_on_openwrt": False, "openwrt_package_mirror": "https://mirror.invalid/openwrt/"}

            def invoke(*args):
                play_path = root / "play.yml"
                play_path.write_text(yaml.safe_dump([play]))
                result = subprocess.run(["ansible-playbook", "-i", "localhost,", str(play_path), "-e",
                                         json.dumps(variables), *args], cwd=ROOT, env=env,
                                        capture_output=True, text=True, timeout=90)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout

            output = invoke("--tags", "install")
            for name in ("Check whether Python is available on OpenWrt", "Gather OpenWrt facts"):
                self.assertIn(name, output)
            sing_box_distro = read_yaml(ROOT / "roles/sing-box_client/vars/main.yml")["sing_box_openwrt_packages"]
            self.assertNotIn("sing-box", sing_box_distro)
            expected = set(sing_box_distro)
            expected.update(read_yaml(ROOT / "roles/xray_client/vars/main.yml")["xray_openwrt_packages"])
            installed = set(world.read_text().split())
            self.assertEqual(installed, expected)
            self.assertNotIn("sing-box", installed)
            self.assertFalse(any("sing-box" in arg for line in (root / "apk.log").read_text().splitlines() for arg in json.loads(line)))

            skipped = invoke("--list-tasks", "--skip-tags", "install")
            self.assertIn("Gather OpenWrt facts", skipped)
            self.assertIn("Setup sing-box config", skipped)
            self.assertNotIn("OS-specific install tasks", skipped)
            (root / "apk.log").unlink()
            output = invoke("--tags", "service", "--skip-tags", "install")
            self.assertIn("Gather OpenWrt facts", output)
            self.assertFalse((root / "apk.log").exists())


if __name__ == "__main__":
    unittest.main()
