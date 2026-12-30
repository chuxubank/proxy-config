"""Exercise Magpie's Bun invocation against an isolated provider, without Google or Chrome."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HOOK = Path(__file__).resolve().parents[1] / "roles/server/files/magpie-cdp/renewal.mjs"

# Short stand-in for gemini.mjs: rotate, took, page, and renew follow the real decisions,
# but the fixture imports nothing and never talks to Google or Chrome.
GEMINI_SESSION = r'''
const ROTATE = "https://accounts.google.com/RotateCookies"
const PAGE = "https://gemini.google.com/app"

function mergeSetCookie(cookies, setCookies = []) {
  let changed = false
  for (const sc of setCookies) {
    const first = String(sc).split(";")[0], eq = first.indexOf("=")
    if (eq <= 0) continue
    const name = first.slice(0, eq).trim(), value = first.slice(eq + 1).trim()
    if (cookies[name] !== value) { cookies[name] = value; changed = true }
  }
  return changed
}

export class Session {
  constructor({ cookies = null, fetchImpl = fetch, renew = null, onCookies = null } = {}) {
    this.cookies = cookies ? { ...cookies } : null
    this.fetch = fetchImpl
    this.renewProfile = renew
    this.onCookies = onCookies
    this.renewing = null
  }
  saveCookies() { try { this.onCookies?.({ ...this.cookies }) } catch {} }
  took(res) {
    const list = typeof res.headers?.getSetCookie === "function" ? res.headers.getSetCookie() : []
    if (this.cookies && mergeSetCookie(this.cookies, list)) this.saveCookies()
  }
  async rotate(signal) {
    if (!this.cookies?.["__Secure-1PSID"]) return false
    try {
      const res = await this.fetch(ROTATE, { method: "POST", signal })
      if (!res.ok) return false
      this.took(res)
      return true
    } catch { return false }
  }
  async page(signal) {
    const res = await this.fetch(PAGE, { redirect: "manual", signal })
    this.took(res)
    if (res.status >= 300 && res.status < 400) {
      const moved = res.headers.get("location") ?? ""
      if (moved.includes("/sorry/")) throw Object.assign(new Error("blocked"), { code: "gemini_blocked" })
      return { at: "", bl: "", moved }
    }
    if (!res.ok) throw new Error("page")
    return await res.json()
  }
  async renew(signal) {
    if (this.renewing) return this.renewing
    const run = (async () => {
      if (await this.rotate(signal)) {
        const t = await this.page(signal).catch(() => null)
        if (t?.at) return
      }
      const fresh = await this.renewProfile?.()
      if (fresh && typeof fresh === "object") {
        this.cookies = { ...this.cookies, ...fresh }
        this.saveCookies()
        const t = await this.page(signal).catch(() => null)
        if (t?.at) return
      }
    })()
    this.renewing = run
    try { return await run } finally { this.renewing = null }
  }
  async isEnterprise() { return false }
  async models(signal) {
    const res = await this.fetch("https://gemini.google.com/models", { signal })
    if (!res.ok) throw new Error("models")
    return await res.json()
  }
}
'''

SESSION_DRIVER = r'''
const ROTATE = "https://accounts.google.com/RotateCookies"
const PAGE = "https://gemini.google.com/app"
function response(status, { json, location, cookies = [] } = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: {
      get(name) { return String(name).toLowerCase() === "location" ? (location ?? null) : null },
      getSetCookie() { return cookies },
    },
    json: async () => json,
  }
}
function trackSession() {
  const urls = [], saved = []
  let mode = "ok"
  const fetchImpl = async (url, init) => {
    const target = String(url)
    urls.push(target + " " + (init?.method ?? "GET"))
    if (target === ROTATE) {
      if (mode === "http") return response(401)
      if (mode === "network") throw new Error("offline")
      const cookies = mode === "changed" || mode === "login" ? ["__Secure-1PSIDTS=ts-next"]
        : mode === "same" ? ["__Secure-1PSIDTS=ts-secret"] : []
      return response(200, { cookies })
    }
    if (target === PAGE) {
      if (mode === "auth") return response(200, { json: { at: "at-secret", bl: "bl-secret" } })
      if (mode === "login") return response(302, { location: "https://accounts.google.com/ServiceLogin?continue=continue-secret" })
      if (mode === "out") return response(200, { json: { at: "", bl: "" } })
      if (mode === "blocked") return response(302, { location: "https://www.google.com/sorry/index?continue=continue-secret" })
      throw new Error("unexpected page")
    }
    throw new Error("unexpected url")
  }
  const session = new Session({
    cookies: { "__Secure-1PSID": "psid-secret", "__Secure-1PSIDTS": "ts-secret" },
    fetchImpl,
    onCookies(cookies) { saved.push({ ...cookies }) },
    async renew() { calls.push("profile"); return null },
  })
  const took = session.took.bind(session)
  let tookCount = 0
  session.took = (res) => { tookCount += 1; return took(res) }
  return { session, urls, saved, took: () => tookCount, set(next) { mode = next } }
}
'''

SESSION_SECRETS = ("psid-secret", "ts-secret", "ts-next", "at-secret", "bl-secret", "continue-secret")


@unittest.skipUnless(shutil.which("bun"), "Bun is required for the Magpie host tests")
class GeminiRenewal(unittest.TestCase):
    def run_host(self, body, sessions=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("@magpie-community/opencode-gemini-web-auth", "other"):
                module = root / "node_modules" / name
                module.mkdir(parents=True)
                if name == "@magpie-community/opencode-gemini-web-auth":
                    (module / "browser-runtime.mjs").write_text('''
                        export async function connectCDP() {
                          return { send: async () => ({}), close() {}, exited: false }
                        }
                        export async function openIsolatedTab() {
                          return {
                            async goto() {},
                            async cookies() {
                              return [
                                {name: "__Secure-1PSID", value: "private", domain: ".google.com", path: "/"},
                                {name: "__Secure-1PSIDTS", value: "timestamp", domain: ".google.com", path: "/"},
                              ]
                            },
                          }
                        }
                    ''')
                if sessions and name == "@magpie-community/opencode-gemini-web-auth":
                    (module / "gemini.mjs").write_text(GEMINI_SESSION)
                    (module / "index.mjs").write_text('''
                        import { renew, signIn } from "./browser.mjs"
                        import { Session } from "./gemini.mjs"
                        export default { renew, signIn, Session }
                    ''')
                else:
                    (module / "index.mjs").write_text('''
                        import { renew, signIn } from "./browser.mjs"
                        export default { renew, signIn }
                    ''')
                if name == "other":
                    (module / "browser.mjs").write_text('''
                    export const signIn = () => "manual"
                    export async function renew(profile, options) {
                      calls.push("renew")
                      return options.before
                    }
                ''')
                else:
                    (module / "browser.mjs").write_text('''
                    import { connectCDP, openIsolatedTab } from "./browser-runtime.mjs"
                    export const signIn = () => "manual"
                    export async function renew(profile, options) {
                      calls.push("renew")
                      if (options.runtimeTest) {
                        const connection = await connectCDP(options.cdpURL)
                        const tab = await openIsolatedTab(connection, {url: "about:blank", createContext: true})
                        await connection.send("Storage.setCookies", {cookies: []})
                        await tab.goto("https://gemini.google.com/app")
                        await tab.cookies()
                        return null
                      }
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
            binding = "renew, signIn, Session" if sessions else "renew, signIn"
            host.write_text('''
                import assert from "node:assert/strict"
                const module = await import("../node_modules/@magpie-community/opencode-gemini-web-auth/index.mjs")
                const { ''' + binding + ''' } = module.default
                const options = {cdpURL: "http://127.0.0.1:9222/", browserContextId: "private", before: {key: "private"}}
                const ready = () => Response.json({webSocketDebuggerUrl: "ws://127.0.0.1:9222/devtools/browser/private"})
                globalThis.fetch = async () => { throw new Error("unexpected discovery") }
            ''' + body)
            env = dict(os.environ, BUN_OPTIONS=f"--preload={HOOK}")
            if sessions:
                env["GEMINI_WEB_BROWSER_CDP"] = "http://127.0.0.1:9222"
            result = subprocess.run(
                ["bun", "run", "--preload", "./opens.js", str(host)], cwd=root,
                env=env, capture_output=True, text=True, timeout=12,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")  # Magpie reserves stdout for its protocol.
            self.assertNotIn("private", result.stderr)
            self.assertNotIn("timestamp", result.stderr)
            if sessions:
                for secret in SESSION_SECRETS:
                    self.assertNotIn(secret, result.stderr)
            lines = result.stderr.splitlines()
            if sessions:
                hooks = [line for line in lines if line in ("gemini-cdp hook_loaded", "gemini-cdp session_hook_loaded")]
                self.assertCountEqual(hooks, ["gemini-cdp hook_loaded", "gemini-cdp session_hook_loaded"])
                events = [line for line in lines if line not in ("gemini-cdp hook_loaded", "gemini-cdp session_hook_loaded")]
            else:
                loaded, *events = lines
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

    def test_diagnostic_runtime_stages_are_fixed_and_private(self):
        events = self.run_host('''
            globalThis.fetch = ready
            options.runtimeTest = true
            options.before = {}
            assert.equal(await renew("", options), null)
        ''')
        self.assertEqual(events, [
            "discovery_ready", "cdp_connected", "context_created", "cookies_injected",
            "navigation_completed", "session_cookie_seen", "cookie_rotation_timeout",
            "session_unconfirmed",
        ])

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

    def test_rotation_reports_fixed_http_and_cookie_events(self):
        events = self.run_host(SESSION_DRIVER + '''
            const box = trackSession()
            box.set("same")
            assert.equal(await box.session.rotate(), true)
            assert.equal(box.took(), 1)
            assert.deepEqual(box.saved, [])
            assert.equal(box.session.cookies["__Secure-1PSIDTS"], "ts-secret")
            box.set("changed")
            assert.equal(await box.session.rotate(), true)
            assert.equal(box.took(), 2)
            assert.deepEqual(box.saved, [{ "__Secure-1PSID": "psid-secret", "__Secure-1PSIDTS": "ts-next" }])
            assert.equal(box.session.cookies["__Secure-1PSIDTS"], "ts-next")
            box.set("ok")
            assert.equal(await box.session.rotate(), true)
            assert.equal(box.took(), 3)
            assert.equal(box.saved.length, 1)
            box.set("http")
            assert.equal(await box.session.rotate(), false)
            assert.equal(box.took(), 3)
            box.set("network")
            assert.equal(await box.session.rotate(), false)
            assert.equal(box.took(), 3)
            assert.equal(box.saved.length, 1)
            assert.deepEqual(box.urls, Array(5).fill("https://accounts.google.com/RotateCookies POST"))
            assert.deepEqual(calls, [])
        ''', sessions=True)
        self.assertEqual(events, [
            "rotate_started", "rotate_http_ok", "rotate_cookie_unchanged",
            "rotate_started", "rotate_http_ok", "rotate_cookie_changed",
            "rotate_started", "rotate_http_ok", "rotate_cookie_unchanged",
            "rotate_started", "rotate_http_failed",
            "rotate_started", "rotate_network_failed",
        ])

    def test_renew_reads_the_page_only_after_rotate_succeeds(self):
        events = self.run_host(SESSION_DRIVER + '''
            async function once(mode) {
              calls.length = 0
              const box = trackSession()
              box.set(mode)
              assert.equal(await box.session.renew(), undefined)
              return box
            }
            const failed = await once("http")
            assert.deepEqual(failed.urls, ["https://accounts.google.com/RotateCookies POST"])
            assert.equal(failed.took(), 0)
            assert.deepEqual(failed.saved, [])
            assert.deepEqual(calls, ["profile"])
            const offline = await once("network")
            assert.deepEqual(offline.urls, ["https://accounts.google.com/RotateCookies POST"])
            assert.equal(offline.took(), 0)
            assert.deepEqual(calls, ["profile"])
            const authed = await once("auth")
            assert.deepEqual(authed.urls, [
              "https://accounts.google.com/RotateCookies POST",
              "https://gemini.google.com/app GET",
            ])
            assert.equal(authed.took(), 2)
            assert.deepEqual(authed.saved, [])
            assert.deepEqual(calls, [])
            assert.equal(authed.session.cookies["__Secure-1PSID"], "psid-secret")
            const login = await once("login")
            assert.deepEqual(login.urls, [
              "https://accounts.google.com/RotateCookies POST",
              "https://gemini.google.com/app GET",
            ])
            assert.equal(login.took(), 2)
            assert.deepEqual(login.saved, [{ "__Secure-1PSID": "psid-secret", "__Secure-1PSIDTS": "ts-next" }])
            assert.equal(login.session.cookies["__Secure-1PSIDTS"], "ts-next")
            assert.deepEqual(calls, ["profile"])
            const signedOut = await once("out")
            assert.equal(signedOut.urls.length, 2)
            assert.equal(signedOut.took(), 2)
            assert.deepEqual(signedOut.saved, [])
            assert.deepEqual(calls, ["profile"])
            const blocked = await once("blocked")
            assert.equal(blocked.urls.length, 2)
            assert.equal(blocked.took(), 2)
            assert.deepEqual(calls, ["profile"])
        ''', sessions=True)
        self.assertEqual(events, [
            "rotate_started", "rotate_http_failed",
            "rotate_started", "rotate_network_failed",
            "rotate_started", "rotate_http_ok", "rotate_cookie_unchanged", "page_authenticated", "rotate_session_valid",
            "rotate_started", "rotate_http_ok", "rotate_cookie_changed", "page_redirect_login", "rotate_session_invalid",
            "rotate_started", "rotate_http_ok", "rotate_cookie_unchanged", "page_signed_out", "rotate_session_invalid",
            "rotate_started", "rotate_http_ok", "rotate_cookie_unchanged", "page_blocked", "rotate_session_check_failed",
        ])

    def test_page_diagnostics_outside_renew_do_not_judge_the_session(self):
        events = self.run_host(SESSION_DRIVER + '''
            const box = trackSession()
            box.set("ok")
            assert.equal(await box.session.rotate(), true)
            box.set("auth")
            assert.deepEqual(await box.session.page(), { at: "at-secret", bl: "bl-secret" })
            box.set("login")
            const login = await box.session.page()
            assert.equal(login.at, "")
            assert.equal(login.bl, "")
            assert.equal(login.moved, "https://accounts.google.com/ServiceLogin?continue=continue-secret")
            box.set("out")
            const signedOut = await box.session.page()
            assert.deepEqual(signedOut, { at: "", bl: "" })
            assert.equal("moved" in signedOut, false)
            box.set("blocked")
            await assert.rejects(box.session.page(), (error) => error.code === "gemini_blocked")
            assert.equal(box.took(), 5)
            assert.deepEqual(calls, [])
            assert.deepEqual(box.saved, [])
        ''', sessions=True)
        self.assertEqual(events, [
            "rotate_started", "rotate_http_ok", "rotate_cookie_unchanged",
            "page_authenticated", "page_redirect_login", "page_signed_out", "page_blocked",
        ])

    def test_model_diagnostics_classify_the_resolved_list(self):
        events = self.run_host('''
            const auto = { "gemini-auto": { name: "Auto" } }
            const neon = { "gemini-neon": { name: "Neon" } }
            const helium = { "gemini-auto": { name: "Auto" }, "gemini-helium": { name: "Helium" } }
            const failure = new Error("offline")
            let payload = auto, fail = false
            const session = new Session({
              cookies: { "__Secure-1PSID": "psid-secret", "__Secure-1PSIDTS": "ts-secret" },
              fetchImpl: async () => {
                if (fail) throw failure
                return { ok: true, status: 200, headers: { get() { return null }, getSetCookie() { return [] } }, json: async () => payload }
              },
              onCookies: () => calls.push("save"),
              renew: async () => { calls.push("profile"); return null },
            })
            assert.equal(await session.models(), auto)
            payload = neon
            assert.equal(await session.models(), neon)
            payload = helium
            assert.equal(await session.models(), helium)
            fail = true
            await assert.rejects(session.models(), (error) => error === failure)
            assert.deepEqual(calls, [])
        ''', sessions=True)
        self.assertEqual(events, [
            "models_auto_only", "models_subscription", "models_subscription", "models_fallback",
        ])

    def test_manual_sign_in_does_not_renew_the_session(self):
        events = self.run_host('''
            assert.equal(signIn(), "manual")
            assert.equal(await renew("profile", { ...options, cdpURL: "" }), options.before)
            assert.equal(await renew("", { ...options, browserContextId: "" }), options.before)
            assert.equal(await renew("", { ...options, cdpURL: "http://other.invalid/" }), options.before)
            const session = new Session({
              cookies: { "__Secure-1PSID": "psid-secret", "__Secure-1PSIDTS": "ts-secret" },
              fetchImpl: async () => { calls.push("fetch"); throw new Error("offline") },
              onCookies: () => calls.push("save"),
              renew: async () => { calls.push("session-renew"); return null },
            })
            const probe = new Session({
              cookies: { "__Secure-1PSID": "psid-secret" },
              fetchImpl: async () => Response.json({at: "at-secret", bl: "bl-secret"}),
            })
            assert.equal((await probe.page()).at, "at-secret")
            assert.equal(await session.isEnterprise(), false)
            assert.deepEqual(calls, ["renew", "renew", "renew"])
        ''', sessions=True)
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
