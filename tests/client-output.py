#!/usr/bin/env python3
"""Exercise client output redaction and opt-in Xray sharing with synthetic stubs."""

import getpass, json, os, subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]
XRAY_ID, INVALLEY_ID = "d2000000-0000-4000-8000-000000000001", "d2000000-0000-4000-8000-000000000002"
TS_KEY, OLD_CRED, XHTTP = "tskey-auth-client-output-canary", "previous-client-output-canary", "/client-output-xhttp-canary"
CANARIES = (XRAY_ID, INVALLEY_ID, TS_KEY, OLD_CRED, XHTTP, XHTTP[1:], "vless://", "QR-STUB-OK")


def write_cmd(path, body):
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o700)


def run_play(play, scratch, extra, *flags, fail=False):
    env = {**os.environ, "ANSIBLE_CONFIG": str(REPO / "ansible.cfg"), "ANSIBLE_NOCOLOR": "1",
           "ANSIBLE_STDOUT_CALLBACK": "default", "PASSWORD_STORE_DIR": str(scratch),
           "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(scratch),
           "ANSIBLE_ROLES_PATH": str(REPO / "roles"),
           "PATH": str(scratch / "bin") + os.pathsep + os.environ["PATH"]}
    cmd = ["ansible-playbook", str(play), "-i", str(scratch / "inventory.yml"), "--skip-tags", "install,gateway", "-e", json.dumps(extra), "-v", *flags]
    res = subprocess.run(cmd, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
    if (res.returncode != 0) != fail:
        raise AssertionError(f"Unexpected status for {play} {flags}:\n{res.stdout}")
    return res.stdout


def require_task(out, task, *statuses):
    chunk = out[out.index(f" : {task}]"):].split("\nTASK [", 1)[0]
    if not any(s in chunk for s in statuses):
        raise AssertionError(f"Expected {statuses!r} from {task!r}:\n{chunk}")


def no_leaks(out):
    if any(t in out for t in CANARIES):
        raise AssertionError(f"Client credentials reached Ansible output:\n{out}")


def main():
    with TemporaryDirectory(prefix="client-output-") as d:
        s = Path(d); b = s / "bin"; b.mkdir(); (s / "group_vars").mkdir(); (s / "logrotate").mkdir()
        (s / "group_vars/xray_group.yml").write_bytes((REPO / "group_vars/xray_group.yml").read_bytes())
        (s / "inventory.yml").write_text(
            "all:\n  children:\n    local_group:\n      hosts:\n        localhost: {ansible_connection: local}\n"
            "    xray_group:\n      hosts:\n        localhost:\n      vars:\n"
            "        proxy_pass_path: Synthetic/Proxy\n        xray_client_pass_path: Synthetic/Xray\n"
            "        xray_reality_pass_path: Synthetic/Reality\n        xray_xhttp_pass_path: Synthetic/XHTTP\n")
        xray_play = s / "xray.yml"
        xray_play.write_text("- hosts: local_group\n  connection: local\n  gather_facts: false\n  roles: [xray_client]\n")
        write_cmd(b / "pass", f'''test "$1" = --version && {{ echo ok; exit 0; }}
test "$1" = show || exit 1
case "$2" in
  Synthetic/Proxy) printf 'x\nip: 203.0.113.10\ndomain: proxy.example.test\nalias: Canary\n' ;;
  Synthetic/Xray) echo '{XRAY_ID}' ;;
  Synthetic/Reality) printf '%s\n' x 'port: 443' 'target: reality.example.test' 'privateKey: x' 'publicKey: test' 'shortId: abcd1234' ;;
  Synthetic/XHTTP) echo '{XHTTP}' ;;
  *) exit 1 ;;
esac\n''')
        write_cmd(b / "validate-profile", 'for p do :; done\nexec python3 -m json.tool "$p" >/dev/null\n')
        write_cmd(b / "reject-profile", 'for p do :; done\ncat "$p" >&2\nexit 1\n')
        write_cmd(b / "brew", "echo '[]'\n"); write_cmd(b / "logrotate", "exit 0\n")
        write_cmd(b / "qrencode", f'test "$*" = "-t UTF8" || exit 2\ncase "$(cat)" in *{XRAY_ID}*type=tcp*vless://{XRAY_ID}*type=xhttp*) echo QR-STUB-OK ;; *) exit 3 ;; esac\n')

        extra = {
            "ansible_facts": {"distribution": "MacOSX", "system": "Darwin", "user_id": getpass.getuser(), "env": {"HOME": str(s)}},
            "use_become": False, "brew_path": str(s), "log_dir": str(s / "logs"), "logrotate_config_dir": str(s / "logrotate"),
            "xray_binary": str(b / "validate-profile"), "sing_box_binary": str(b / "validate-profile"),
            "sing_box_tailscale_auth_token": TS_KEY, "sing_box_invalley_server": "invalley.example.test",
            "sing_box_invalley_uuid": INVALLEY_ID, "sing_box_invalley_ws_path": "/test",
            "xray_env": {"ADDRESS": "203.0.113.10", "DOMAIN": "proxy.example.test", "ALIAS": "Canary", "CLIENT_ID": XRAY_ID,
                         "REALITY_TARGET": "reality.example.test", "REALITY_PORT": 443, "REALITY_PUBLIC_KEY": "pk",
                         "REALITY_SHORT_ID": "abcd1234", "XHTTP_PATH": XHTTP},
        }
        sb_files = {
            "Setup sing-box config": ".config/sing-box/50-config.json",
            "Export sing-box profile for Android": ".config/sing-box/android/sing-box.json",
            "Export sing-box profile for Windows": ".config/sing-box/windows/sing-box.json",
            "Export sing-box profile to iCloud": "Library/Mobile Documents/iCloud~io~nekohasekai~sfamt/Documents/sing-box.json",
        }
        xray_file = s / ".config/xray/50-config.json"
        for p in (xray_file, *(s / rel for rel in sb_files.values())):
            p.parent.mkdir(parents=True, exist_ok=True); p.write_text(json.dumps({"credential": OLD_CRED}))

        for play, tasks in (("local.yml", sb_files), (xray_play, ["Setup xray config"])):
            out = run_play(play, s, extra, "--check", "--diff")
            no_leaks(out); require_task(out, "Setup logrotate", "+++ after")
            for t in tasks: require_task(out, t, "changed:")
            no_leaks(run_play(play, s, extra))
        assert XRAY_ID in xray_file.read_text()
        assert all(TS_KEY in (s / rel).read_text() and INVALLEY_ID in (s / rel).read_text() for rel in sb_files.values())

        bad = {**extra, "xray_binary": str(b / "reject-profile"), "sing_box_binary": str(b / "reject-profile"),
               "xray_env": {**extra["xray_env"], "DOMAIN": "changed.example.test"}}
        for play, tags, task in ((xray_play, "all", "Setup xray config"), ("local.yml", "all", "Setup sing-box config"),
                                 ("local.yml", "android", "Export sing-box profile for Android"),
                                 ("local.yml", "windows", "Export sing-box profile for Windows"),
                                 ("local.yml", "icloud", "Export sing-box profile to iCloud")):
            out = run_play(play, s, bad, "--diff", "--tags", tags, fail=True)
            no_leaks(out); require_task(out, task, "fatal:", "failed:")

        share_vars = {k: v for k, v in bad.items() if k != "xray_env"}
        out = run_play("local.yml", s, share_vars, "--tags", "xray_share")
        require_task(out, "Display Xray share links and QR code", "QR-STUB-OK")
        assert out.count(f"vless://{XRAY_ID}") == 2 and "Setup sing-box config" not in out and "Setup xray config" not in out

        write_cmd(b / "pass", f"echo '{XRAY_ID}'\nexit 1\n")
        for args, override in ((("--tags", "xray_share", "--check", "--diff"), {}), (("--tags", "never"), {}),
                               (("--tags", "xray_share"), {"xray_service_enabled": False}),
                               (("--tags", "xray_share"), {"xray_on_openwrt": True})):
            no_leaks(run_play("local.yml", s, {**share_vars, **override}, *args))

        write_cmd(b / "pass", 'test "$1" = --version && exit 0\necho "entry unavailable" >&2\nexit 1\n')
        sb_lookup = {k: v for k, v in extra.items() if k != "sing_box_tailscale_auth_token"}
        for play, v, flags, task in ((xray_play, share_vars, ("--check", "--diff"), "Setup xray config"),
                                     ("local.yml", share_vars, ("--tags", "xray_share"), "Report Xray share preparation failure"),
                                     ("local.yml", sb_lookup, ("--check", "--diff"), "Setup sing-box config")):
            out = run_play(play, s, v, *flags, fail=True); no_leaks(out); require_task(out, task, "fatal:")

        write_cmd(b / "qrencode", "cat >&2\nexit 1\n")
        out = run_play("local.yml", s, extra, "--tags", "xray_share", fail=True)
        no_leaks(out); require_task(out, "Report Xray share preparation failure", "ensure qrencode is installed")
    print("Client configurations, exports and Xray sharing passed output checks.")


if __name__ == "__main__":
    main()
