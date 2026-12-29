"""Exercise Magpie's Bun invocation against an isolated provider, without Google or Chrome."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HOOK = Path(__file__).resolve().parents[1] / "roles/server/files/magpie-cdp/renewal.mjs"


@unittest.skipUnless(shutil.which("bun"), "Bun is required for the Magpie host tests")
class GeminiRenewal(unittest.TestCase):
    def run_host(self, body):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("@magpie-community/opencode-gemini-web-auth", "other"):
                module = root / "node_modules" / name
                module.mkdir(parents=True)
                (module / "index.mjs").write_text('''
                    import { renew, signIn } from "./browser.mjs"
                    export default { renew, signIn }
                ''')
                (module / "browser.mjs").write_text('''
                    export const signIn = () => "manual"
                    export async function renew(profile, options) {
                      calls.push("renew")
                      if (options.error) throw options.error
                      if (options.onRecovered) {
                        // Gemini Web treats a failed verification or save as an unconfirmed recovery.
                        try {
                          if (!await options.onRecovered("private", "context")) return null
                        } catch { return null }
                      }
                      return options.before
                    }
                ''')
            (root / "opens.js").write_text('globalThis.calls = []')
            host = root / "plugin-host/host-012345abcdef.js"
            host.parent.mkdir()
            host.write_text('''
                import assert from "node:assert/strict"
                const module = await import("../node_modules/@magpie-community/opencode-gemini-web-auth/index.mjs")
                const { renew, signIn } = module.default
                const options = {cdpURL: "http://127.0.0.1:9222/", browserContextId: "private", before: {key: "private"}}
                const ready = () => Response.json({webSocketDebuggerUrl: "ws://127.0.0.1:9222/devtools/browser/private"})
                globalThis.fetch = async () => { throw new Error("unexpected discovery") }
            ''' + body)
            result = subprocess.run(
                ["bun", "run", "--preload", "./opens.js", str(host)], cwd=root,
                env=dict(os.environ, BUN_OPTIONS=f"--preload={HOOK}"),
                capture_output=True, text=True, timeout=12,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")  # Magpie reserves stdout for its protocol.
            loaded, *events = result.stderr.splitlines()
            self.assertEqual(loaded, "gemini-cdp hook_loaded")
            for line in events:
                self.assertRegex(line, r"^gemini-cdp [a-z_]+ elapsed_ms=\d+$")
            return [line.split()[1] for line in events]

    def test_slow_discovery_before_account_verification(self):
        events = self.run_host('''
            globalThis.fetch = async (url, init) => {
              assert.equal(String(url), options.cdpURL + "json/version")
              assert.equal(init.redirect, "error")
              calls.push("discovery")
              await new Promise(resolve => setTimeout(resolve, 5100))
              init.signal.throwIfAborted()
              return ready()
            }
            options.onRecovered = async (session, context) => {
              assert.equal(session, "private")
              assert.equal(context, "context")
              calls.push("verify")
              return true
            }
            assert.equal(await renew("", options), options.before)
            assert.deepEqual(calls, ["discovery", "renew", "verify"])
        ''')
        self.assertEqual(events, ["discovery_ready", "session_verified"])

    def test_connection_failures_do_not_attempt_authentication(self):
        events = self.run_host('''
            for (const answer of [() => {throw new DOMException("private", "TimeoutError")},
                                  () => {throw new Error("private")}, () => Response.json({error: "private"}),
                                  () => Response.json({webSocketDebuggerUrl: "ws://"})]) {
              globalThis.fetch = answer
              assert.equal(await renew("", options), null)
            }
            assert.deepEqual(calls, [])
            globalThis.fetch = ready
            for (const code of ["cdp_closed", "cdp_timeout"]) {
              options.error = Object.assign(new Error("private"), {code})
              assert.equal(await renew("", options), null)
            }
            options.error = Object.assign(new Error("private"), {code: 42})
            await assert.rejects(renew("", options), error => error === options.error)
        ''')
        self.assertEqual(events, ["discovery_timeout", "discovery_failed", "discovery_invalid", "discovery_invalid",
                                  "discovery_ready", "connection_failed", "discovery_ready", "connection_timeout",
                                  "discovery_ready"])

    def test_existing_context_and_rejected_account_are_distinct(self):
        events = self.run_host('''
            globalThis.fetch = ready
            assert.equal(await renew("", options), options.before)
            options.onRecovered = async () => false
            assert.equal(await renew("", options), null)
            options.onRecovered = async () => { throw new Error("private") }
            assert.equal(await renew("", options), null)
            assert.equal(await renew("", {...options, onRecovered: null, before: null}), null)
        ''')
        self.assertEqual(events, ["discovery_ready", "context_reused", "discovery_ready", "session_rejected",
                                  "discovery_ready", "verification_failed", "discovery_ready", "session_unconfirmed"])

    def test_does_not_touch_other_providers_sign_in_or_local_profiles(self):
        events = self.run_host('''
            const other = (await import("../node_modules/other/index.mjs")).default
            assert.equal(await other.renew("", options), options.before)
            assert.equal(signIn(), "manual")
            assert.equal(await renew("profile", {...options, cdpURL: ""}), options.before)
            assert.equal(await renew("", {...options, browserContextId: ""}), options.before)
            assert.equal(await renew("", {...options, cdpURL: "http://other.invalid/"}), options.before)
            assert.deepEqual(calls, ["renew", "renew", "renew", "renew"])
        ''')
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
