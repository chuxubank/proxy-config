// Magpie loads every provider in one Bun host. Only wrap Gemini Web's imports,
// leaving its npm files, sign-in flow and other providers untouched.
import { AsyncLocalStorage } from "node:async_hooks"
import { plugin } from "bun"

const relay = "http://127.0.0.1:9222/"
const diagnostics = new AsyncLocalStorage()
const REQUIRED_COOKIE_NAMES = new Set(["__Secure-1PSID", "__Secure-1PSIDTS"])

const activeDiagnostics = () => diagnostics.getStore()
function timer() {
  const started = performance.now()
  return event => console.error(`gemini-cdp ${event} elapsed_ms=${Math.round(performance.now() - started)}`)
}

// Only renew() checks the page immediately after a successful direct rotation.
// Do not attribute concurrent page reads or a later browser recovery to it.
const directCheck = new AsyncLocalStorage()
const rotations = new WeakMap()

function observeSession(Session) {
  return class extends Session {
    constructor(options) {
      // Anonymous sessions and sign-in/recovery probes have no renewal callback.
      if (!options?.cookies || !options.renew || process.env.GEMINI_WEB_BROWSER_CDP !== "http://127.0.0.1:9222") {
        return new Session(options)
      }
      super(options)
      const fetch = this.fetch
      this.fetch = (url, init) => url === "https://accounts.google.com/RotateCookies"
        ? this.rotateRequest(fetch, url, init) : fetch.call(this, url, init)
    }

    async rotateRequest(fetch, ...args) {
      const report = timer()
      report("rotate_started")
      let response
      try {
        response = await fetch.apply(this, args)
      } catch (error) {
        report("rotate_network_failed")
        throw error
      }
      report(response.ok ? "rotate_http_ok" : "rotate_http_failed")
      if (response.ok) rotations.set(response, report)
      return response
    }

    took(response) {
      const report = rotations.get(response)
      if (!report) return super.took(response)
      rotations.delete(response)
      // Compare only across the provider's synchronous Set-Cookie merge. Other
      // requests can update the same session while RotateCookies is in flight.
      const before = this.cookies?.["__Secure-1PSIDTS"]
      const result = super.took(response)
      const after = this.cookies?.["__Secure-1PSIDTS"]
      report(after && after !== before ? "rotate_cookie_changed" : "rotate_cookie_unchanged")
      const check = directCheck.getStore()
      if (check) check.report = report
      return result
    }

    renew(...args) {
      return directCheck.run({}, () => super.renew(...args))
    }

    async page(...args) {
      const check = directCheck.getStore()
      const verify = check?.report
      if (verify) check.report = null
      const report = timer()
      let page
      try {
        page = await super.page(...args)
      } catch (error) {
        report(error?.code === "gemini_blocked" ? "page_blocked" : "page_failed")
        verify?.("rotate_session_check_failed")
        throw error
      }
      if (page.at) report(page.bl ? "page_authenticated" : "page_missing_config")
      else if (!page.moved) report("page_signed_out")
      else {
        const login = URL.canParse(page.moved, "https://gemini.google.com") &&
          new URL(page.moved, "https://gemini.google.com").hostname === "accounts.google.com"
        report(login ? "page_redirect_login" : "page_redirect_other")
      }
      verify?.(page.at ? "rotate_session_valid" : "rotate_session_invalid")
      return page
    }

    async isEnterprise(...args) {
      const report = timer()
      try {
        return await super.isEnterprise(...args)
      } catch (error) {
        // This preflight runs before both listing and chat, even if models()
        // is never reached (e.g. the shared token read outlives its caller).
        report(error?.name === "TimeoutError" ? "token_check_timeout" : "token_check_failed")
        throw error
      }
    }

    async models(...args) {
      const report = timer()
      let table
      try {
        table = await super.models(...args)
      } catch (error) {
        report("models_fallback")
        throw error
      }
      if (table["gemini-neon"] || table["gemini-helium"]) report("models_subscription")
      else if (table["gemini-auto"] && Object.keys(table).length === 1) report("models_auto_only")
      else report("models_other")
      return table
    }
  }
}

const markActive = (key, event) => {
  const state = activeDiagnostics()
  if (!state || state[key]) return
  state[key] = true
  state.report(event)
}

const filteredCookies = list => {
  const values = new Map()
  for (const cookie of list ?? []) {
    const domain = String(cookie?.domain ?? "").replace(/^\./, "")
    if (!REQUIRED_COOKIE_NAMES.has(cookie?.name) || !["google.com", "gemini.google.com"].includes(domain)) continue
    if ((cookie?.path ?? "/") !== "/" || typeof cookie?.value !== "string" || !cookie.value) continue
    values.set(cookie.name, cookie.value)
  }
  return values
}

function wrapConnection(connection) {
  const send = connection?.send
  if (typeof send !== "function") return connection
  return new Proxy(connection, {
    get(target, property, receiver) {
      if (property !== "send") return Reflect.get(target, property, receiver)
      return async (...args) => {
        try {
          const result = await Reflect.apply(send, target, args)
          if (args[0] === "Storage.setCookies") markActive("cookiesInjected", "cookies_injected")
          return result
        } catch (error) {
          if (args[0] === "Storage.setCookies") markActive("cookiesInjectionFailed", "cookie_injection_failed")
          else if (/^(Target\.|Page\.)/.test(String(args[0]))) markActive("cdpCommandFailed", "cdp_command_failed")
          throw error
        }
      }
    },
  })
}

function wrapRuntime(runtime) {
  return {
    ...runtime,
    async connectCDP(...args) {
      const connection = await runtime.connectCDP(...args)
      const state = activeDiagnostics()
      if (!state) return connection
      markActive("cdpConnected", "cdp_connected")
      return wrapConnection(connection)
    },
    async openIsolatedTab(...args) {
      const options = args[1] ?? {}
      let tab
      try {
        tab = await runtime.openIsolatedTab(...args)
      } catch (error) {
        markActive("cdpCommandFailed", "cdp_command_failed")
        throw error
      }
      if (!activeDiagnostics()) return tab
      if (!tab) {
        if (!options.createContext) markActive("contextMissing", "context_missing")
        return tab
      }
      if (options.createContext) markActive("contextCreated", "context_created")

      const goto = tab.goto?.bind(tab)
      if (goto) {
        tab.goto = async (...gotoArgs) => {
          try {
            const result = await goto(...gotoArgs)
            markActive("navigated", "navigation_completed")
            return result
          } catch (error) {
            markActive("navigationFailed", "navigation_failed")
            throw error
          }
        }
      }

      const cookies = tab.cookies?.bind(tab)
      if (cookies) {
        tab.cookies = async (...cookieArgs) => {
          let list
          try {
            list = await cookies(...cookieArgs)
          } catch (error) {
            markActive("cookieReadFailed", "cookie_read_failed")
            throw error
          }
          const state = activeDiagnostics()
          const values = filteredCookies(list)
          if (values.size === REQUIRED_COOKIE_NAMES.size) {
            markActive("sessionCookieSeen", "session_cookie_seen")
            if (state?.before?.["__Secure-1PSID"] && values.get("__Secure-1PSID") !== state.before["__Secure-1PSID"]) {
              markActive("accountMismatch", "cookie_account_mismatch")
            } else if (state?.before?.["__Secure-1PSIDTS"] && values.get("__Secure-1PSIDTS") !== state.before["__Secure-1PSIDTS"]) {
              markActive("cookieRotationObserved", "cookie_rotation_observed")
            }
          }
          return list
        }
      }
      return tab
    },
  }
}

function renewalFailure(report, state) {
  if (state.contextMissing && !state.contextCreated) return
  if (state.cookieReadFailed || state.cookiesInjectionFailed || state.navigationFailed) return
  if (state.accountMismatch) return
  if (state.sessionCookieSeen && !state.cookieRotationObserved && !state.cookieRotationTimeout) {
    state.cookieRotationTimeout = true
    report("cookie_rotation_timeout")
  } else if (state.navigated && !state.sessionCookieSeen && !state.cookieSessionMissing) {
    state.cookieSessionMissing = true
    report("session_cookie_missing")
  }
}

async function renew(browser, profile, options) {
  if (options?.cdpURL !== relay || !options.browserContextId) return browser.renew(profile, options)

  const report = timer()
  const state = {
    report,
    before: options.before,
    cdpConnected: false,
    cdpCommandFailed: false,
    contextMissing: false,
    contextCreated: false,
    cookiesInjected: false,
    cookiesInjectionFailed: false,
    navigated: false,
    navigationFailed: false,
    sessionCookieSeen: false,
    cookieRotationObserved: false,
    cookieReadFailed: false,
    cookieRotationTimeout: false,
    cookieSessionMissing: false,
  }

  return diagnostics.run(state, async () => {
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
      if (!outcome && !fresh) renewalFailure(report, state)
      report(outcome ?? (fresh ? "context_reused" : "session_unconfirmed"))
      return fresh
    } catch (error) {
      const code = error?.code
      if (code === "cdp_timeout") report("connection_timeout")
      else if (code === "cdp_unreachable" || code === "cdp_closed" || code === "cdp_error") report("connection_failed")
      else throw error
      return null
    }
  })
}

if (/\/plugin-host\/host-[a-f0-9]+\.js$/.test(process.argv[1])) {
  plugin({
    name: "gemini-cdp",
    setup(build) {
      build.onResolve({ filter: /^\.\/gemini\.mjs$/ }, ({ importer }) => {
        if (importer.endsWith("/@magpie-community/opencode-gemini-web-auth/index.mjs")) {
          return { path: importer.replace(/index\.mjs$/, "gemini.mjs"), namespace: "gemini-session" }
        }
      })
      build.onLoad({ filter: /.*/, namespace: "gemini-session" }, async ({ path }) => {
        const gemini = await import(path)
        const { Session } = gemini
        if (!["took", "renew", "page", "isEnterprise", "models"].every(k => typeof Session?.prototype?.[k] === "function")) {
          return { loader: "object", exports: gemini }
        }
        console.error("gemini-cdp session_hook_loaded")
        return { loader: "object", exports: { ...gemini, Session: observeSession(Session) } }
      })
      build.onResolve({ filter: /^\.\/browser-runtime\.mjs$/ }, ({ importer }) => {
        if (importer.endsWith("/@magpie-community/opencode-gemini-web-auth/browser.mjs")) {
          return { path: importer.replace(/browser\.mjs$/, "browser-runtime.mjs"), namespace: "gemini-cdp-runtime" }
        }
      })
      build.onLoad({ filter: /.*/, namespace: "gemini-cdp-runtime" }, async ({ path }) => ({
        loader: "object", exports: wrapRuntime(await import(path)),
      }))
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
