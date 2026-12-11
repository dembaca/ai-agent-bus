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

describe("#793: the login returns to the page and the ask it started from", () => {
  it("passes the web app's address as back, nothing else", async () => {
    const http = await fresh()
    vi.stubGlobal("window", { location: { assign, pathname: "/", search: "?view=asks&ask=a1&agent=x" },
                              addEventListener: () => {} })
    expect(http.loginHref()).toBe("/login?back=%2F%3Fview%3Dasks%26ask%3Da1%26agent%3Dx")
    expect(http.loginHref("/login?fresh=1")).toBe("/login?fresh=1&back=%2F%3Fview%3Dasks%26ask%3Da1%26agent%3Dx")
    http.startLogin()
    expect(assign).toHaveBeenCalledWith("/login?back=%2F%3Fview%3Dasks%26ask%3Da1%26agent%3Dx")
  })
  it("leaves back out on the start page and on any other path", async () => {
    const http = await fresh()
    vi.stubGlobal("window", { location: { assign, pathname: "/", search: "" }, addEventListener: () => {} })
    expect(http.loginHref()).toBe("/login")
    vi.stubGlobal("window", { location: { assign, pathname: "/join/x", search: "?owner=a" }, addEventListener: () => {} })
    expect(http.loginHref("/login?fresh=1")).toBe("/login?fresh=1")
  })
})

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

describe("an answer from the console (RT-6.43 step 14)", () => {
  const ask = {
    id: "n1:dev:2105", by: "agent-x", displayName: "x", home: "dev", kind: "approval" as const,
    human: "dion", need: "Ship it?", at: 0, end: "open" as const, forMe: true, mayAnswer: true,
    agentGone: false, threadId: "n1:dev:2105", cardSha256: "c".repeat(64), consoleAnswer: true,
  }
  const sent: { url: string; init: RequestInit }[] = []
  const answerWith = (status: number, body: unknown) => {
    sent.length = 0
    vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
      sent.push({ url, init })
      return new Response(JSON.stringify(body), { status })
    }))
  }

  it("posts the ask, the choice and the card hash as same-origin JSON, nothing about who answers", async () => {
    const http = await fresh()
    answerWith(202, { state: "sent" })
    expect(await http.httpApi("").answerAsk(ask, "go")).toBe("sent")
    expect(sent[0].url).toBe("/v1/asks/answer")
    expect(sent[0].init.method).toBe("POST")
    expect(sent[0].init.credentials).toBe("same-origin")
    expect((sent[0].init.headers as Record<string, string>)["Content-Type"]).toBe("application/json")
    expect(JSON.parse(sent[0].init.body as string)).toEqual(
      { ask: "n1:dev:2105", choice: "go", card: "c".repeat(64) })
    answerWith(200, { state: "confirmed" })
    expect(await http.httpApi("").answerAsk(ask, "no")).toBe("confirmed")
  })

  it("throws the server's refusal with its state, and the fresh login's path only for a stale login", async () => {
    const http = await fresh()
    const { AnswerRefused } = await import("./types")
    answerWith(409, { state: "card" })
    await expect(http.httpApi("").answerAsk(ask, "go")).rejects.toMatchObject(
      { state: "card", status: 409, login: null })
    answerWith(403, { state: "login_stale", login: "/login?fresh=1" })
    const stale = await http.httpApi("").answerAsk(ask, "go").catch((e: unknown) => e)
    expect(stale).toBeInstanceOf(AnswerRefused)
    expect(stale).toMatchObject({ state: "login_stale", login: "/login?fresh=1" })
    answerWith(403, { state: "login_stale", login: "https://evil.example/" })
    await expect(http.httpApi("").answerAsk(ask, "go")).rejects.toMatchObject({ login: null })
  })
})

describe("/v1/me's login window (RT-6.43 step 14)", () => {
  const meWith = (extra: Record<string, unknown>) => vi.stubGlobal("fetch", vi.fn(async () =>
    new Response(JSON.stringify({ username: "dion", display_name: "Dion", groups: [], ...extra }),
                 { status: 200, headers: { "Content-Type": "application/json" } })))

  it("counts the server's seconds from when the answer came, and keeps its fresh login path", async () => {
    meWith({ login_fresh_sec: 120, fresh_login: "/login?fresh=1" })
    const before = Date.now()
    const me = await (await fresh()).httpApi("").me()
    expect(me.loginFreshUntil).toBeGreaterThanOrEqual(before + 120_000)
    expect(me.loginFreshUntil).toBeLessThanOrEqual(Date.now() + 120_000)
    expect(me.freshLogin).toBe("/login?fresh=1")
  })

  it("a stale login is a window already past; an older server names none", async () => {
    meWith({ login_fresh_sec: 0 })
    const stale = await (await fresh()).httpApi("").me()
    expect(stale.loginFreshUntil).toBeLessThanOrEqual(Date.now())
    meWith({})
    const older = await (await fresh()).httpApi("").me()
    expect(older.loginFreshUntil).toBeUndefined()
    expect(older.freshLogin).toBeUndefined()
  })

  it("takes no other origin's path as the way to a fresh login", async () => {
    for (const path of ["https://elsewhere.example/login", "//elsewhere.example/login", "/\\elsewhere.example"]) {
      meWith({ login_fresh_sec: 60, fresh_login: path })
      expect((await (await fresh()).httpApi("").me()).freshLogin).toBeUndefined()
    }
  })
})
