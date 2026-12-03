// RT-6.43 step 1 (#526): a 401 sends the page to the server's /login once per
// page load, never from a hidden tab, and no request leaves after it.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

type Http = typeof import("./http")

let assign: ReturnType<typeof vi.fn>
let fetches: string[]
let visibility: "visible" | "hidden"
let listeners: Map<string, Set<() => void>>
let pageshow: Set<(event: { persisted: boolean }) => void>
let streams: FakeSource[]

class FakeSource {
  static CLOSED = 2
  readyState = 0
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  constructor(readonly url: string) { streams.push(this) }
  close(): void { this.readyState = FakeSource.CLOSED }
}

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
  pageshow = new Set()
  streams = []
  vi.stubGlobal("window", {
    location: { assign },
    addEventListener: (type: string, fn: (event: { persisted: boolean }) => void) => {
      if (type === "pageshow") pageshow.add(fn)
    },
  })
  vi.stubGlobal("EventSource", FakeSource)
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

  it("closes the fleet stream at a sign-out and opens none after it", async () => {
    const http = await fresh()
    const api = http.httpApi("")
    const stop = api.watchFleet(() => {})
    expect(streams.map((x) => x.url)).toEqual(["/v1/fleet"])
    await expect(api.asks()).rejects.toBeInstanceOf(http.SignedOutError)
    expect(streams[0].readyState).toBe(FakeSource.CLOSED)
    api.watchFleet(() => {})  // the App reopening it: nothing leaves
    expect(streams).toHaveLength(1)
    stop()
  })

  it("a page restored from the back/forward cache may go to the login once more", async () => {
    const http = await fresh()
    const api = http.httpApi("")
    await expect(api.asks()).rejects.toBeInstanceOf(http.SignedOutError)
    expect(assign).toHaveBeenCalledTimes(1)
    for (const fn of pageshow) fn({ persisted: false })  // a plain load: nothing changes
    expect(http.signedOutState()).toBe("redirecting")
    for (const fn of pageshow) fn({ persisted: true })   // "Back" from Keycloak
    expect(http.signedOutState()).toBe("in")
    await expect(api.asks()).rejects.toBeInstanceOf(http.SignedOutError)
    expect(assign).toHaveBeenCalledTimes(2)
    expect(fetches).toEqual(["/v1/asks", "/v1/asks"])
  })
})
