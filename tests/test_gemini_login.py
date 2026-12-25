import importlib.util
import json
import os
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "gemini_login.py"
_SPEC = importlib.util.spec_from_file_location("gemini_login", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)

IDENT = "abcdefgh"
PATH_ID = "/devtools/browser/" + IDENT
OTHER = "zzzzzzzz"


class Alive:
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
try:
    fcntl.flock(int(sys.argv[2]), fcntl.LOCK_EX | fcntl.LOCK_NB)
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


class GeminiLogin(unittest.TestCase):
    def test_endpoint_must_match_exactly(self):
        port, path = mod.active_port("43123\n" + PATH_ID + "\n")
        self.assertEqual((port, path), (43123, PATH_ID))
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
        for text in ("0\n" + PATH_ID, "nope\n" + PATH_ID, "43123\n/devtools/browser/*", "43123\n" + PATH_ID + "\nextra"):
            with self.assertRaises(ValueError):
                mod.active_port(text)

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
