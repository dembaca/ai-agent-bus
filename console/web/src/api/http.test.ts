// RT-6.43 step 1 (#526): a 401 sends the page to the server's /login once per
// page load, never from a hidden tab, and no request leaves after it.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

type Http = typeof import("./http")

let assign: ReturnType<typeof vi.fn>
let fetches: string[]
let visibility: "visible" | "hidden"
let listeners: Map<string, Set<() => void>>

async function fresh(): Promise<Http> {
  vi.resetModules()  // a new page load: the module's flag starts over
  return await import("./http")
}

function show(): void {
  visibility = "visible"
  for (const fn of [...(listeners.get("visibilitychange") ?? [])]) fn()
}

beforeEach(() => {
  assign = vi.fn()
  fetches = []
  visibility = "visible"
  listeners = new Map()
  vi.stubGlobal("window", { location: { assign } })
  vi.stubGlobal("document", {
    get visibilityState() { return visibility },
    addEventListener: (type: string, fn: () => void) => {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type)!.add(fn)
    },
    removeEventListener: (type: string, fn: () => void) => { listeners.get(type)?.delete(fn) },
  })
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    fetches.push(url)
    return new Response(JSON.stringify({ error: "operator login required" }), { status: 401 })
  }))
})

afterEach(() => { vi.unstubAllGlobals() })

describe("a 401 (RT-6.43 step 1, #526)", () => {
  it("redirects a visible tab once, and later polls send no request", async () => {
    const http = await fresh()
    const api = http.httpApi("")
    await expect(api.asks()).rejects.toBeInstanceOf(http.SignedOutError)
    expect(assign).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledWith("/login")
    expect(http.signedOutState()).toBe("redirecting")
    // the 30 s polls and every other call after it: refused before a fetch
    await expect(api.asks()).rejects.toBeInstanceOf(http.SignedOutError)
    await expect(api.notices()).rejects.toBeInstanceOf(http.SignedOutError)
    await expect(api.me()).rejects.toBeInstanceOf(http.SignedOutError)
    await expect(api.confirmNotice("x")).rejects.toBeInstanceOf(http.SignedOutError)
    expect(fetches).toEqual(["/v1/asks"])
    http.startLogin()  // a click after it: still the one redirect
    expect(assign).toHaveBeenCalledTimes(1)
  })

  it("two 401s at once redirect once", async () => {
    const http = await fresh()
    const api = http.httpApi("")
    await Promise.allSettled([api.asks(), api.notices(), api.me()])
    expect(assign).toHaveBeenCalledTimes(1)
  })

  it("waits in a hidden tab until it is shown, then redirects once", async () => {
    visibility = "hidden"
    const http = await fresh()
    const api = http.httpApi("")
    await expect(api.asks()).rejects.toBeInstanceOf(http.SignedOutError)
    expect(http.signedOutState()).toBe("waiting")
    expect(assign).not.toHaveBeenCalled()
    await expect(api.notices()).rejects.toBeInstanceOf(http.SignedOutError)
    expect(fetches).toEqual(["/v1/asks"])  // the polls stopped here too
    show()
    expect(assign).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledWith("/login")
    show()
    expect(assign).toHaveBeenCalledTimes(1)
  })

  it("a hidden tab's 'sign in again' starts the login at once, and showing it later adds nothing", async () => {
    visibility = "hidden"
    const http = await fresh()
    await expect(http.httpApi("").asks()).rejects.toBeInstanceOf(http.SignedOutError)
    http.startLogin()
    expect(assign).toHaveBeenCalledTimes(1)
    show()
    expect(assign).toHaveBeenCalledTimes(1)
  })
})
