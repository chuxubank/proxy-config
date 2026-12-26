#!/usr/bin/env python3
"""Forward a dedicated local Chrome to Magpie and keep it in the foreground.

Chrome listens on 127.0.0.1 with a dynamic port and a fresh private profile.
One ssh -R publishes a pending socket under /run/magpie-cdp. The remote shell
locks that directory, rejects a non-socket chrome.sock, and renames the pending
socket onto it. Stdin stays open so the forward stays up; SSH prompts still use
/dev/tty. GEMINI_SSH_HOST overrides the destination (default bwg-cn2).
"""

import http.client
import json
import os
import secrets
import select
import signal
import socket
import subprocess
import tempfile
import time

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SOCK_DIR = "/run/magpie-cdp"
MARKER = b"\nREADY\n"
LIMIT = 65536


def ssh_host():
    host = os.environ.get("GEMINI_SSH_HOST", "bwg-cn2")
    if not host or host.startswith("-") or any(c.isspace() for c in host):
        raise SystemExit("GEMINI_SSH_HOST is not a usable SSH destination")
    return host


def choose_port():
    # Let the OS pick a port here. Passing zero to Chrome enables its automation flag.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def chrome_command(profile, port):
    return [
        CHROME,
        "--user-data-dir=" + profile,
        "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=%d" % port,
        "--no-first-run",
        "--no-default-browser-check",
    ]


def owns_listener(pid, port):
    # The bind above is released before launch. Never forward a competing listener.
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-iTCP:%d" % port, "-sTCP:LISTEN", "-Fn"],
        stdout=subprocess.PIPE, text=True, timeout=3,
    )
    return result.returncode == 0 and "n127.0.0.1:%d" % port in result.stdout.splitlines()


def browser_url(body):
    if not isinstance(body, (bytes, bytearray)) or len(body) > LIMIT:
        raise ValueError("endpoint")
    try:
        return json.loads(body)["webSocketDebuggerUrl"]
    except (json.JSONDecodeError, TypeError, KeyError, ValueError):
        raise ValueError("endpoint")


def browser_path(body, port):
    ws = browser_url(body)
    prefix = "ws://127.0.0.1:%d/devtools/browser/" % port
    ident = ws[len(prefix):] if isinstance(ws, str) and ws.startswith(prefix) else ""
    if len(ident) < 8 or not ident.isascii() or not ident.replace("-", "").isalnum():
        raise ValueError("endpoint")
    return "/devtools/browser/" + ident


def same_browser(body, expected):
    if browser_url(body) != expected:
        raise SystemExit("debugging endpoint does not match this Chrome")


def fetch_version(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/json/version", headers={"Host": "127.0.0.1:%d" % port})
        res = conn.getresponse()
        body = res.read(LIMIT + 1)
        status = res.status
    finally:
        conn.close()
    if status != 200 or len(body) > LIMIT:
        raise OSError("version")
    return body


def remote_script(name, directory=SOCK_DIR):
    pending = directory + "/" + name
    target = directory + "/chrome.sock"
    return "\n".join([
        "set -eu",
        "trap 'rm -f %s' EXIT" % pending,
        "trap 'exit 1' HUP INT TERM",
        "cd %s" % directory,
        "exec 9< .",
        "flock -n 9 || { echo 'CDP socket lock is busy' >&2; exit 1; }",
        'if [ -e chrome.sock ] && [ ! -S chrome.sock ]; then',
        '  echo "chrome.sock is not a socket" >&2',
        "  exit 1",
        "fi",
        "mv -fT %s chrome.sock" % name,
        "trap 'rm -f %s' EXIT" % target,
        "docker exec magpie_cdp wget -T 5 -qO- http://127.0.0.1:9222/json/version",
        "printf '\\nREADY\\n'",
        "cat >/dev/null",
    ])


def read_until(proc, chrome, timeout=20):
    buf = b""
    deadline = time.monotonic() + timeout
    fd = proc.stdout.fileno()
    while MARKER not in buf:
        if time.monotonic() >= deadline:
            raise SystemExit("timed out waiting for Magpie")
        if chrome.poll() is not None:
            raise SystemExit("Chrome exited")
        if proc.poll() is not None:
            raise SystemExit("SSH exited")
        if not select.select([fd], [], [], 0.2)[0]:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            raise SystemExit("SSH exited")
        buf += chunk
        if len(buf) > LIMIT:
            raise SystemExit("debugging endpoint reply is too large")
    return buf.partition(MARKER)[0]


def wait_browser(port, chrome, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if chrome.poll() is not None:
            raise SystemExit("Chrome exited before its debugging port was ready")
        try:
            if owns_listener(chrome.pid, port):
                return browser_path(fetch_version(port), port)
        except (OSError, http.client.HTTPException, ValueError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.1)
    raise SystemExit("Chrome did not publish a matching debugging port")


def stop(proc, group=False):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM) if group else proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL) if group else proc.kill()
        except OSError:
            pass
        proc.wait(timeout=3)


def _halt(*_args):
    raise KeyboardInterrupt


def main():
    if not os.path.isfile(CHROME):
        raise SystemExit("Chrome is not at " + CHROME)
    host = ssh_host()
    os.umask(0o077)
    signal.signal(signal.SIGTERM, _halt)
    signal.signal(signal.SIGHUP, _halt)
    name = secrets.token_hex(8) + ".sock"
    with tempfile.TemporaryDirectory(prefix="gemini-chrome-") as profile:
        os.chmod(profile, 0o700)
        chrome = ssh = None
        try:
            port = choose_port()
            chrome = subprocess.Popen(
                chrome_command(profile, port),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            path = wait_browser(port, chrome)
            ssh = subprocess.Popen(
                [
                    "ssh", "-T", "-S", "none",
                    "-o", "ExitOnForwardFailure=yes",
                    "-o", "ServerAliveInterval=30",
                    "-R", "%s/%s:127.0.0.1:%d" % (SOCK_DIR, name, port),
                    host,
                    remote_script(name),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            try:
                same_browser(read_until(ssh, chrome), "ws://127.0.0.1:9222" + path)
            except ValueError:
                raise SystemExit("Magpie network namespace returned an unusable debugging endpoint")
            print("Forwarding Chrome to Magpie. Sign in in the Chrome window; leave this running.", flush=True)
            while chrome.poll() is None and ssh.poll() is None:
                time.sleep(0.2)
            code = ssh.poll()
            raise SystemExit(chrome.returncode or 1 if code is None else code or 0)
        except KeyboardInterrupt:
            raise SystemExit(130)
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            if ssh is not None and ssh.stdin is not None and not ssh.stdin.closed:
                try:
                    ssh.stdin.close()
                except OSError:
                    pass
            if ssh is not None and ssh.poll() is None:
                try:
                    ssh.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            stop(ssh)
            if ssh is not None and ssh.stdout is not None:
                try:
                    ssh.stdout.close()
                except OSError:
                    pass
            stop(chrome, group=True)


if __name__ == "__main__":
    main()
