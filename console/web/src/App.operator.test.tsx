import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"
import type { ConsoleApi, Operator } from "./api/types"
import { mockApi } from "./api/mock"

// Effects do not run when rendering to a string: collect them, then run them by hand.
const effects: (() => void | (() => void))[] = []
vi.mock("react", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react")>()
  return { ...actual, useEffect: (fn: () => void | (() => void)) => { effects.push(fn) } }
})
vi.stubGlobal("window", {
  addEventListener: () => {}, removeEventListener: () => {}, location: { search: "", pathname: "/" },
  history: { pushState: () => {}, replaceState: () => {} }, matchMedia: () => ({ matches: false }),
  localStorage: { getItem: () => null, setItem: () => {} },
})
vi.stubGlobal("document", { documentElement: { dataset: {}, style: { setProperty: () => {}, removeProperty: () => {} } },
  visibilityState: "visible", addEventListener: () => {}, removeEventListener: () => {} })
const { App } = await import("./App")

const who = (over: Partial<Operator>): Operator =>
  ({ username: "ann", displayName: "ann", groups: [], build: { version: null, revision: null }, ...over })

function calls(me: Operator): string[] {
  const seen: string[] = []
  const base = mockApi()
  const spy = new Proxy(base, {
    get(target, key: string) {
      const v = (target as unknown as Record<string, unknown>)[key]
      return typeof v === "function"
        ? (...args: unknown[]) => { seen.push(key); return (v as (...a: unknown[]) => unknown).apply(target, args) }
        : v
    },
  }) as ConsoleApi
  effects.length = 0
  const html = renderToStaticMarkup(<App api={spy} initialMe={me} />)
  const stops = effects.map((e) => e())
  stops.forEach((stop) => { if (typeof stop === "function") stop() })
  expect(html).toContain("Homes")
  return seen
}

describe("a person who is not an operator", () => {
  it("makes no fleet, asks, notices, groups, goals, graph or stats call, and sees Homes", () => {
    const seen = calls(who({ operator: false, homes: true }))
    for (const key of ["watchFleet", "asks", "notices", "groups", "goals", "graph", "stats", "agentStats"]) {
      expect(seen).not.toContain(key)
    }
    expect(seen).toContain("homes")
    const html = renderToStaticMarkup(<App api={mockApi()} initialMe={who({ operator: false, homes: true })} />)
    expect(html).toContain("<h1>Homes</h1>")
    expect(html).not.toContain(">Asks<")
  })
})

describe("an operator", () => {
  it("keeps today's reads, with or without the new field", () => {
    for (const me of [who({ operator: true }), who({})]) {
      const seen = calls(me)
      for (const key of ["watchFleet", "asks", "notices", "agentStats"]) expect(seen).toContain(key)
    }
  })
})
