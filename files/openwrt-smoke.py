"""Read-only checks for the deployed OpenWrt guest. Uses only system Python."""

import http.client, json, re, socket, ssl, subprocess
from pathlib import Path


def probe_socks(port):
    host = b"controlplane.tailscale.com"
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.settimeout(15)
        with s.makefile("rb") as r:
            s.sendall(b"\x05\x01\x00")
            if r.read(2) != b"\x05\x00": raise ValueError("SOCKS5 negotiation failed")
            s.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host + (443).to_bytes(2, "big"))
            ver, st, _, fam = r.read(4)
            if ver != 5 or st != 0: raise ValueError(f"SOCKS5 CONNECT failed ({st})")
            r.read((r.read(1)[0] if fam == 3 else {1: 4, 4: 16}[fam]) + 2)
        with ssl.create_default_context().wrap_socket(s, server_hostname=host.decode()) as tls:
            tls.sendall(b"GET /key?v=131 HTTP/1.1\r\nHost: " + host + b"\r\nConnection: close\r\n\r\n")
            with http.client.HTTPResponse(tls) as resp:
                resp.begin()
                if resp.status != 200: raise ValueError(f"control plane returned HTTP {resp.status}")
    return "HTTP 200"


def check_login(pid):
    logs = subprocess.check_output(["logread", "-e", "sing-box"], text=True, errors="replace")
    states = re.findall(rf"sing-box\[{pid}\]:[^\n]*endpoint/tailscale\[ts-ep\]:[^\n]*Switching ipn state \w+ -> (\w+)", logs)
    if not states: raise ValueError("no login state for this process in retained log")
    if states[-1] != "Running": raise ValueError(states[-1])
    return states[-1]


def check_relay(pid, port):
    for line in subprocess.check_output(["netstat", "-lnup"], text=True).splitlines():
        f = line.split()
        if len(f) >= 6 and f[0].startswith("udp") and f[3].endswith(f":{port}") and f[-1] == f"{pid}/sing-box":
            return f"UDP {port} listening"
    raise ValueError(f"sing-box has no UDP listener on {port}")


def main():
    cfg = json.loads(Path("/etc/sing-box/50-config.json").read_text())
    outs = {o["tag"]: o for o in cfg["outbounds"]}
    ep = next(e for e in cfg["endpoints"] if e["tag"] == "ts-ep")
    pid = subprocess.check_output(["pidof", "sing-box"], text=True).strip()
    ok = True
    for name, fn, args in (("REALITY", probe_socks, [outs["proxy-self"]["server_port"]]),
                           ("XHTTP", probe_socks, [outs["proxy-self-xhttp"]["server_port"]]),
                           ("Tailscale login", check_login, [pid]),
                           ("Peer relay listener", check_relay, [pid, ep["relay_server_port"]])):
        try: print(name, fn(*args))
        except Exception as exc: print(name, "FAILED", exc); ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
