import fcntl
import importlib.util
import json
import os
import signal
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "gemini_login.py"
_CDP = _PATH.parents[1] / "roles" / "server" / "files" / "magpie-cdp"
_SPEC = importlib.util.spec_from_file_location("gemini_login", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)

IDENT = "abcdefgh"
PATH_ID = "/devtools/browser/" + IDENT
OTHER = "zzzzzzzz"


class Alive:
    pid = 4321

    def poll(self):
        return None


def _exe(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o700)


def _tools(directory):
    flock = r"""#!/usr/bin/env python3
import fcntl, sys
kind = fcntl.LOCK_SH if "-s" in sys.argv else fcntl.LOCK_EX
try:
    fcntl.flock(int(sys.argv[-1]), kind | fcntl.LOCK_NB)
except OSError:
    raise SystemExit(1)
"""
    move = r"""#!/usr/bin/env python3
import os, sys
os.rename(sys.argv[-2], sys.argv[-1])
"""
    docker = "#!/bin/sh\nprintf '%s\\n' \"$GEMINI_TEST_VERSION\"\n"
    _exe(os.path.join(directory, "flock"), flock)
    _exe(os.path.join(directory, "mv"), move)
    _exe(os.path.join(directory, "docker"), docker)
    return directory


def _sock(path):
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen(1)
    return listener


def _run(directory, name, tools):
    env = os.environ.copy()
    env["PATH"] = tools + os.pathsep + env.get("PATH", "")
    env["GEMINI_TEST_VERSION"] = json.dumps({"webSocketDebuggerUrl": "ws://127.0.0.1:9222" + PATH_ID})
    return subprocess.Popen(
        ["sh", "-c", mod.remote_script(name, directory)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        cwd=directory,
    )

class ChromiumLauncher(unittest.TestCase):
    def launch(self, port="43123", *, elapsed=6, browser="exec /bin/sleep 10"):
        with tempfile.TemporaryDirectory(prefix="cdp-") as directory:
            root = Path(directory)
            (root / "profile").mkdir()
            (root / "uptime").write_text("100.09 0.00\n")
            _exe(root / "browser", "#!/bin/sh\n" + browser + "\n")
            _exe(root / "proxy", '#!/bin/sh\nprintf "%s %s\\n" "$1" "$2" >&3\n')
            # Advance the clock between polls. A partial port line must not
            # hand the proxy to a different listener before the write finishes.
            (root / "profile/DevToolsActivePort").write_text("43")
            script = (_CDP / "launch.sh").read_text().replace("/proc/uptime", "./uptime")
            script = script.replace("/usr/bin/chromium", "./browser")
            script = script.replace("/usr/lib/systemd/systemd-socket-proxyd", "./proxy")
            setup = r'''
exec 3>&1
sleep() {
    if [ "$EXIT_EARLY" = 1 ]; then
        wait "$browser" || :
        return
    fi
    printf '%s.09 0.00\n' "$READY_AT" > uptime
    printf '%s\n/devtools/browser/private\n' "$PORT" > profile/DevToolsActivePort
}
'''
            proc = subprocess.Popen(
                ["sh", "-c", setup + script], cwd=root, start_new_session=True,
                env=dict(os.environ, RUNTIME_DIRECTORY=directory, PORT=port,
                         READY_AT=str(100 + elapsed), EXIT_EARLY=str(int(browser == "exit 1"))),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                out, err = proc.communicate(timeout=3)
                return proc.returncode, out, err
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()

    def test_delayed_readiness_and_socket_handoff(self):
        self.assertEqual(self.launch(), (0, "--exit-idle-time=60s 127.0.0.1:43123\n",
                                         "magpie-cdp port_published elapsed_ms=6000\n"))

    def test_deadline_and_early_exit(self):
        self.assertEqual(self.launch(elapsed=17), (1, "", "magpie-cdp startup_timeout elapsed_ms=17000\n"))
        self.assertEqual(self.launch(browser="exit 1"), (1, "", "magpie-cdp startup_failed elapsed_ms=0\n"))

    def test_invalid_port_never_reaches_proxy_or_logs(self):
        for port in ("", "0", "65536", "not-a-port", "9" * 30):
            with self.subTest(port=port):
                self.assertEqual(self.launch(port), (1, "", "magpie-cdp invalid_port elapsed_ms=6000\n"))


class GeminiLogin(unittest.TestCase):
    def test_renewal_socket_unless_ssh_owns_the_directory(self):
        with tempfile.TemporaryDirectory(prefix="cdp-", dir="/tmp") as directory:
            script = (_CDP / "connect.sh").read_text().replace("/cdp", directory)
            _tools(directory)
            _exe(directory + "/socat", '#!/bin/sh\nprintf "%s\\n" "$@"\n')

            def check(name):
                env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"])
                result = subprocess.check_output(["sh", "-c", script], env=env, text=True)
                options = ["-T30"] if name == "renew.sock" else []
                self.assertEqual(result.splitlines(), [*options, "STDIO", "UNIX-CONNECT:" + directory + "/" + name])

            check("renew.sock")
            with _sock(directory + "/chrome.sock"):
                check("renew.sock")  # Abandoned socket, no SSH lock.
                fd = os.open(directory, os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    check("chrome.sock")
                finally:
                    os.close(fd)
                check("renew.sock")

    def test_explicit_loopback_port(self):
        port = mod.choose_port()
        self.assertTrue(0 < port <= 65535)
        args = mod.chrome_command("/private/profile", port)
        self.assertIn("--user-data-dir=/private/profile", args)
        self.assertIn("--remote-debugging-address=127.0.0.1", args)
        self.assertIn("--remote-debugging-port=%d" % port, args)
        self.assertNotIn("--remote-debugging-port=0", args)

    def test_listener_must_match_process_and_address(self):
        with patch.object(mod.subprocess, "run") as run:
            run.return_value.returncode = 0
            for name in ("*:43123", "127.0.0.1:4312", "127.0.0.1:431234"):
                run.return_value.stdout = "p4321\nn" + name + "\n"
                self.assertFalse(mod.owns_listener(4321, 43123))
            run.return_value.stdout = "p4321\nn127.0.0.1:43123\n"
            self.assertTrue(mod.owns_listener(4321, 43123))
            args = run.call_args[0][0]
            self.assertIn("-a", args)
            self.assertEqual(args[args.index("-p") + 1], "4321")
            run.return_value.returncode = 1
            self.assertFalse(mod.owns_listener(4321, 43123))

    def test_wait_for_own_listener_before_querying_chrome(self):
        good = json.dumps({"webSocketDebuggerUrl": "ws://127.0.0.1:43123" + PATH_ID}).encode()
        with patch.object(mod, "owns_listener", side_effect=[False, True, True]) as owns, \
                patch.object(mod, "fetch_version", side_effect=[ConnectionRefusedError, good]) as fetch:
            self.assertEqual(mod.wait_browser(43123, Alive()), PATH_ID)
            owns.assert_called_with(Alive.pid, 43123)
            self.assertEqual(owns.call_count, 3)
            self.assertEqual(fetch.call_count, 2)
            fetch.assert_called_with(43123)

    def test_endpoint_must_match_exactly(self):
        local = "ws://127.0.0.1:43123"
        body = json.dumps({"webSocketDebuggerUrl": local + PATH_ID}).encode()
        path = mod.browser_path(body, 43123)
        self.assertEqual(path, PATH_ID)
        good = json.dumps({"webSocketDebuggerUrl": "ws://127.0.0.1:9222" + PATH_ID}).encode()
        mod.same_browser(good, "ws://127.0.0.1:9222" + path)
        for bad in (
            {"webSocketDebuggerUrl": "ws://127.0.0.1:43123" + PATH_ID},
            {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/" + OTHER},
            {"webSocketDebuggerUrl": "ws://user@127.0.0.1:9222" + PATH_ID},
        ):
            with self.assertRaises(SystemExit) as caught:
                mod.same_browser(json.dumps(bad).encode(), "ws://127.0.0.1:9222" + PATH_ID)
            self.assertNotIn(IDENT, str(caught.exception))
            self.assertNotIn(OTHER, str(caught.exception))
            self.assertNotIn("ws://", str(caught.exception))
        for bad_body in (b"{}", b"not-json " + good):
            with self.assertRaises(ValueError) as garbled:
                mod.same_browser(bad_body, "ws://127.0.0.1:9222" + PATH_ID)
            self.assertNotIn(IDENT, str(garbled.exception))
        for url in (
            None, "ws://127.0.0.1:9222" + PATH_ID, "ws://localhost:43123" + PATH_ID,
            local + "/devtools/page/" + IDENT, local + "/devtools/browser/*", local + PATH_ID + "?extra",
        ):
            with self.assertRaises(ValueError):
                mod.browser_path(json.dumps({"webSocketDebuggerUrl": url}).encode(), 43123)

    def test_socket_replace_lock_and_cleanup(self):
        with tempfile.TemporaryDirectory(prefix="gemini-sock-", dir="/tmp") as directory:
            os.chmod(directory, 0o700)
            tools = _tools(os.path.join(directory, "bin"))
            pending = os.path.join(directory, "pending.sock")
            target = os.path.join(directory, "chrome.sock")
            stale = _sock(target)
            fresh = _sock(pending)
            inode = os.stat(pending).st_ino
            first = _run(directory, "pending.sock", tools)
            second = None
            try:
                body = mod.read_until(first, Alive(), timeout=5)
                mod.same_browser(body, "ws://127.0.0.1:9222" + PATH_ID)
                self.assertEqual(os.stat(target).st_ino, inode)
                self.assertFalse(os.path.exists(pending))
                self.assertTrue(stat.S_ISSOCK(os.stat(target).st_mode))
                other_pending = os.path.join(directory, "other.sock")
                other = _sock(other_pending)
                second = _run(directory, "other.sock", tools)
                try:
                    self.assertNotEqual(second.wait(timeout=5), 0)
                finally:
                    other.close()
                self.assertFalse(os.path.exists(other_pending))
                self.assertEqual(os.stat(target).st_ino, inode)
            finally:
                fresh.close()
                stale.close()
                if first.poll() is None and first.stdin is not None:
                    first.stdin.close()
                first.wait(timeout=5)
                if second is not None and second.poll() is None:
                    second.kill()
                    second.wait(timeout=5)
                if second is not None and second.stdin is not None and not second.stdin.closed:
                    second.stdin.close()
                if first.stdout is not None:
                    first.stdout.close()
                if second is not None and second.stdout is not None:
                    second.stdout.close()
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(pending))

    def test_non_socket_is_left_in_place(self):
        with tempfile.TemporaryDirectory(prefix="gemini-sock-", dir="/tmp") as directory:
            os.chmod(directory, 0o700)
            tools = _tools(os.path.join(directory, "bin"))
            pending = os.path.join(directory, "pending.sock")
            target = os.path.join(directory, "chrome.sock")
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("x")
            fresh = _sock(pending)
            proc = _run(directory, "pending.sock", tools)
            try:
                self.assertNotEqual(proc.wait(timeout=5), 0)
            finally:
                fresh.close()
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
            self.assertTrue(os.path.isfile(target))
            with open(target, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "x")
            self.assertFalse(os.path.exists(pending))


if __name__ == "__main__":
    unittest.main()
