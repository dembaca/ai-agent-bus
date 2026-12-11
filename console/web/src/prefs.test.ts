import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { DEFAULT_PREFS, isFolded, linkedPrefs, loadPrefs, picked, savePrefs, type Prefs } from "./prefs"
import { foldPatch } from "./ui/AgentList"
import { agentOf, asPlace, deepLinkOf, neighbour, placeOfSearch, searchOf } from "./nav"

function fakeStorage(): Storage {
  const data = new Map<string, string>()
  return {
    get length() { return data.size },
    clear: () => data.clear(),
    getItem: (k) => data.get(k) ?? null,
    key: (i) => [...data.keys()][i] ?? null,
    removeItem: (k) => { data.delete(k) },
    setItem: (k, v) => { data.set(k, v) },
  }
}

describe("what the console remembers per person (#283)", () => {
  beforeEach(() => { vi.stubGlobal("window", { localStorage: fakeStorage() }) })
  afterEach(() => { vi.unstubAllGlobals() })

  it("keeps the panel, the grouping, the folded groups and the scope per person", () => {
    savePrefs("dion", { panel: "folded", by: "owner", scope: "everyone", folded: { "owner:carol": false }, range: "7d", graph: "folded",
      goalsBy: "repo", goalsFolded: { "dev/plan-b": true }, goalSections: { "repo:acme/bus:paused": false },
      asksBy: "owner", asksFolded: { "owner\u001fcarol": true } })
    expect(loadPrefs("dion")).toEqual({ panel: "folded", by: "owner", scope: "everyone",
      folded: { "owner:carol": false }, range: "7d", graph: "folded",
      goalsBy: "repo", goalsFolded: { "dev/plan-b": true }, goalSections: { "repo:acme/bus:paused": false },
      asksBy: "owner", asksFolded: { "owner\u001fcarol": true } })
    expect(loadPrefs("carol")).toEqual(DEFAULT_PREFS)  // another person on the same browser
    expect(loadPrefs(null)).toEqual(DEFAULT_PREFS)     // not known yet
  })

  it("remembers the Progress page's grouping, folded goals, groups and sections per person (#326, #785)", () => {
    expect(DEFAULT_PREFS.goalsBy).toBe("home")
    expect(DEFAULT_PREFS.goalSections).toEqual({})
    window.localStorage.setItem("choirbus.console.x", JSON.stringify({
      goalsBy: "status", goalsFolded: { "dev/a": true, "dev/b": "yes" }, finished: "open",
      goalSections: { "home:dev": true, "home:dev:done": "open" } }))
    const got = loadPrefs("x")
    expect(got.goalsBy).toBe("home")           // status is no grouping of goals
    expect(got.goalsFolded).toEqual({ "dev/a": true })
    expect(got.goalSections).toEqual({ "home:dev": true })
    expect(got).not.toHaveProperty("finished")  // the list of 0.116.0 and before is gone
  })

  it("remembers the Asks page's grouping and folded groups per person, home by default (#800)", () => {
    expect(DEFAULT_PREFS.asksBy).toBe("home")
    window.localStorage.setItem("choirbus.console.y", JSON.stringify({ asksBy: "status", asksFolded: { a: true, b: 1 } }))
    const got = loadPrefs("y")
    expect(got.asksBy).toBe("home")  // status is no grouping of asks
    expect(got.asksFolded).toEqual({ a: true })
  })

  it("remembers the Stats range per person, 7 d by default, and drops an unknown one (#284)", () => {
    expect(DEFAULT_PREFS.range).toBe("7d")
    savePrefs("dion", { ...DEFAULT_PREFS, range: "90d" })
    expect(loadPrefs("dion").range).toBe("90d")
    expect(loadPrefs("carol").range).toBe("7d")
    window.localStorage.setItem("choirbus.console.x", JSON.stringify({ range: "3y" }))
    expect(loadPrefs("x").range).toBe("7d")
    window.localStorage.setItem("choirbus.console.x", JSON.stringify({ range: 7 }))
    expect(loadPrefs("x").range).toBe("7d")
  })

  it("remembers the graph strip per person, folded at start and for any other word (#353)", () => {
    expect(DEFAULT_PREFS.graph).toBe("folded")
    savePrefs("dion", { ...DEFAULT_PREFS, graph: "open" })
    expect(loadPrefs("dion").graph).toBe("open")
    expect(loadPrefs("carol").graph).toBe("folded")  // another person on the same browser
    for (const word of ["wide", true, 1, null]) {
      window.localStorage.setItem("choirbus.console.x", JSON.stringify({ graph: word }))
      expect(loadPrefs("x").graph).toBe("folded")
    }
  })

  it("drops what is no longer a known word, never trusts it", () => {
    window.localStorage.setItem("choirbus.console.x",
      JSON.stringify({ panel: "wide", by: "colour", scope: "all", folded: { a: "yes", b: true } }))
    expect(loadPrefs("x")).toEqual({ ...DEFAULT_PREFS, folded: { b: true } })
    window.localStorage.setItem("choirbus.console.x", "{not json")
    expect(loadPrefs("x")).toEqual(DEFAULT_PREFS)
  })

  it("is no error when the storage refuses", () => {
    vi.stubGlobal("window", { get localStorage(): Storage { throw new Error("blocked") } })
    expect(loadPrefs("dion")).toEqual(DEFAULT_PREFS)
    expect(() => savePrefs("dion", DEFAULT_PREFS)).not.toThrow()
  })

  it("folds by the scope's default until the person picks", () => {
    const everyone = { ...DEFAULT_PREFS, scope: "everyone" as const }
    expect(isFolded(everyone, "~dev", false)).toBe(true)
    expect(isFolded(everyone, "~dev", true)).toBe(false)           // needs the operator
    expect(isFolded({ ...everyone, folded: { "home:~dev": false } }, "~dev", false)).toBe(false)
    expect(isFolded(DEFAULT_PREFS, "~dev", false)).toBe(false)      // Mine starts open
    expect(isFolded({ ...DEFAULT_PREFS, folded: { "home:~dev": true } }, "~dev", false)).toBe(true)
  })
})

describe("the address and the places (#283)", () => {
  it("puts the open agent in the address and reads it back", () => {
    expect(searchOf({ view: "agents" })).toBe("")
    expect(searchOf({ view: "agents", agent: "a b" })).toBe("?agent=a+b")
    expect(searchOf({ view: "asks", ask: "p1", agent: "x" })).toBe("?view=asks&agent=x&ask=p1")
    expect(placeOfSearch("?agent=a+b")).toEqual({ view: "agents", agent: "a b" })
    expect(placeOfSearch("?view=stats")).toEqual({ view: "stats" })
    expect(placeOfSearch("?view=progress")).toEqual({ view: "progress" })   // #326
    expect(placeOfSearch("?view=graph")).toEqual({ view: "agents" })   // a view that is gone
    expect(placeOfSearch("")).toEqual({ view: "agents" })
  })

  it("reads only places it wrote", () => {
    expect(asPlace({ view: "agents", agent: "agent-a", ask: "p1" }))
      .toEqual({ view: "agents", agent: "agent-a", ask: "p1" })
    expect(asPlace({ view: "overview" })).toBeNull()
    expect(asPlace({ view: "graph" })).toBeNull()
    expect(asPlace(null)).toBeNull()
  })

  it("finds the agent of a drawer by name, or by the ask's asker; none for one that left", () => {
    const cards = [{ name: "a" }, { name: "b" }]
    expect(agentOf({ view: "agents", agent: "a" }, cards, undefined)).toBe(cards[0])
    expect(agentOf({ view: "asks", ask: "p" }, cards, "b")).toBe(cards[1])
    expect(agentOf({ view: "agents", agent: "gone" }, cards, undefined)).toBeNull()
    expect(agentOf({ view: "agents" }, cards, undefined)).toBeNull()
  })

  it("moves to the next agent with the arrow keys and stops at the ends", () => {
    const order = ["a", "b", "c"]
    expect(neighbour(order, "a", 1)).toBe("b")
    expect(neighbour(order, "b", -1)).toBe("a")
    expect(neighbour(order, "c", 1)).toBe("c")
    expect(neighbour(order, "a", -1)).toBe("a")
    expect(neighbour(order, "folded-away", 1)).toBe("a")   // not in the list: the first
    expect(neighbour(order, null, -1)).toBe("c")
    expect(neighbour([], "a", 1)).toBeNull()
  })
})

describe("the channel header's deep link (RT-6.6 step 7, #541)", () => {
  // the link the bridge and the MCP server write: <console origin>/?group=home&open=<home>
  const header = "?group=home&open=team-a_2"

  it("groups the Agents page by home and unfolds that home", () => {
    expect(deepLinkOf(header)).toEqual({ group: "home", open: "team-a_2" })
    expect(placeOfSearch(header)).toEqual({ view: "agents" })  // the Agents page
    const prefs = linkedPrefs({ ...DEFAULT_PREFS, by: "repo", scope: "everyone",
      folded: { "home:team-a_2": true, "home:other": true } }, deepLinkOf(header))
    expect(prefs.by).toBe("home")
    expect(isFolded(prefs, "team-a_2", false)).toBe(false)   // unfolded, also in "Everyone"
    expect(isFolded(prefs, "other", false)).toBe(true)       // the others as they were
  })

  it("reads the home URL-encoded, as the writers encode it", () => {
    expect(deepLinkOf("?group=home&open=a+b%2B%C3%BC")).toEqual({ group: "home", open: "a b+\u00fc" })
  })

  it("an unknown home just shows the page; no link changes nothing", () => {
    const prefs = linkedPrefs(DEFAULT_PREFS, deepLinkOf("?group=home&open=nobody"))
    expect(prefs.by).toBe("home")
    expect(isFolded(prefs, "team-a_2", false)).toBe(false)
    for (const search of ["", "?agent=a", "?group=nonsense&open=x", "?open=x", "?group=Home"]) {
      expect(deepLinkOf(search)).toBeNull()
      expect(linkedPrefs(DEFAULT_PREFS, deepLinkOf(search))).toBe(DEFAULT_PREFS)
    }
    expect(deepLinkOf("?group=home")).toEqual({ group: "home" })
    expect(deepLinkOf(`?group=home&open=${"x".repeat(65)}`)).toEqual({ group: "home" })
    expect(deepLinkOf("?group=home&open=a%0Ab")).toEqual({ group: "home" })
  })

  it("the next move drops the link from the address", () => {
    expect(searchOf(placeOfSearch(header))).toBe("")
    expect(searchOf({ ...placeOfSearch(header), agent: "agent-a" })).toBe("?agent=agent-a")
  })
})

describe("a deep link is never stored (RT-6.6 step 7, #541)", () => {
  // anyone who may edit a channel header can write such a link: the stored prefs stay
  // the operator's own picks, the link shows for this page load only
  let storage: Storage
  beforeEach(() => { storage = fakeStorage(); vi.stubGlobal("window", { localStorage: storage }) })
  afterEach(() => { vi.unstubAllGlobals() })
  const own: Prefs = { ...DEFAULT_PREFS, by: "repo", folded: { "repo:bus": true } }
  const link = deepLinkOf("?group=home&open=team-a_2")

  // what App does with a pick: store picked(...).stored
  const pick = (stored: Prefs, l: typeof link, patch: Partial<Prefs>) => {
    const next = picked(stored, l, patch)
    savePrefs("dion", next.stored)
    return next
  }

  it("leaves the stored prefs as they were after a deep-linked load", () => {
    savePrefs("dion", own)
    const before = storage.getItem("choirbus.console.dion")
    const shown = linkedPrefs(loadPrefs("dion"), link)
    expect(shown.by).toBe("home")
    expect(isFolded(shown, "team-a_2", false)).toBe(false)
    expect(storage.getItem("choirbus.console.dion")).toBe(before)
    expect(loadPrefs("dion")).toEqual(own)
  })

  it("stores a later fold of another group without the link's unfold", () => {
    const shown = linkedPrefs(own, link)
    const next = pick(own, link, foldPatch(shown, "other", true, false) ?? {})
    expect(loadPrefs("dion")).toEqual({ ...own, folded: { "repo:bus": true, "home:other": true } })
    expect(next.link).toEqual(link)  // the link still shows its home unfolded
    expect(isFolded(linkedPrefs(next.stored, next.link), "team-a_2", false)).toBe(false)
  })

  it("keeps an earlier own pick for the linked group when the link's unfold is not touched", () => {
    const mine: Prefs = { ...own, folded: { "home:team-a_2": true } }
    const shown = linkedPrefs(mine, link)
    pick(mine, link, foldPatch(shown, "other", true, false) ?? {})
    expect(loadPrefs("dion").folded).toEqual({ "home:team-a_2": true, "home:other": true })
  })

  it("stores an explicit pick as before: a grouping ends the link, folding its home is the operator's", () => {
    let next = pick(own, link, foldPatch(linkedPrefs(own, link), "team-a_2", true, false) ?? {})
    expect(loadPrefs("dion").folded["home:team-a_2"]).toBe(true)
    expect(next.link).toEqual({ group: "home" })
    next = pick(next.stored, next.link, { by: "owner" })
    expect(loadPrefs("dion").by).toBe("owner")
    expect(next.link).toBeNull()
    expect(linkedPrefs(next.stored, next.link).by).toBe("owner")
    // without a link a pick is stored whole, as always
    expect(picked(own, null, { scope: "everyone" })).toEqual({ stored: { ...own, scope: "everyone" }, link: null })
  })
})
