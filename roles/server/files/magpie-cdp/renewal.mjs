// Magpie loads every provider in one Bun host. Only wrap Gemini Web's browser
// import, leaving its npm files, sign-in flow and other providers untouched.
import { plugin } from "bun"

const relay = "http://127.0.0.1:9222/"

async function renew(browser, profile, options) {
  if (options?.cdpURL !== relay || !options.browserContextId) return browser.renew(profile, options)

  const started = performance.now()
  const report = event => console.error(`gemini-cdp ${event} elapsed_ms=${Math.round(performance.now() - started)}`)

  // Keep one discovery request queued across systemd activation. The launcher's
  // budget is 17s, and the model hook can stop waiting for page tokens at 20s.
  // Leave the plugin's short per-command timeouts in place once Chrome is up.
  try {
    const response = await fetch(relay + "json/version", {
      signal: AbortSignal.timeout(18_000), redirect: "error", headers: { connection: "close" },
    })
    const endpoint = response.ok && (await response.json())?.webSocketDebuggerUrl
    if (typeof endpoint !== "string" || !/^wss?:\/\//.test(endpoint) || !URL.canParse(endpoint)) {
      report("discovery_invalid")
      return null
    }
  } catch (error) {
    report(error?.name === "TimeoutError" ? "discovery_timeout" : "discovery_failed")
    return null // the plugin applies its normal renewal backoff
  }
  report("discovery_ready")

  // Only the plugin can verify the account and save its replacement context.
  // An existing context can return unchanged cookies without that verification.
  let outcome
  if (options.onRecovered) {
    const verify = options.onRecovered
    options = { ...options, async onRecovered(...args) {
      outcome = "verification_failed"
      const accepted = await verify(...args)
      outcome = accepted ? "session_verified" : "session_rejected"
      return accepted
    } }
  }
  try {
    const fresh = await browser.renew(profile, options)
    report(outcome ?? (fresh ? "context_reused" : "session_unconfirmed"))
    return fresh
  } catch (error) {
    const code = error?.code
    if (code === "cdp_timeout") report("connection_timeout")
    else if (code === "cdp_unreachable" || code === "cdp_closed" || code === "cdp_error") report("connection_failed")
    else throw error
    return null
  }
}

if (/\/plugin-host\/host-[a-f0-9]+\.js$/.test(process.argv[1])) {
  plugin({
    name: "gemini-cdp",
    setup(build) {
      build.onResolve({ filter: /^\.\/browser\.mjs$/ }, ({ importer }) => {
        if (importer.endsWith("/@magpie-community/opencode-gemini-web-auth/index.mjs")) {
          return { path: importer.replace(/index\.mjs$/, "browser.mjs"), namespace: "gemini-cdp" }
        }
      })
      build.onLoad({ filter: /.*/, namespace: "gemini-cdp" }, async ({ path }) => {
        const browser = await import(path)
        if (typeof browser.renew !== "function") return { loader: "object", exports: browser }
        console.error("gemini-cdp hook_loaded")
        return { loader: "object", exports: {
          ...browser, renew: (profile, options) => renew(browser, profile, options),
        } }
      })
    },
  })
}
