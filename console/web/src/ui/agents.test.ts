import { describe, expect, it } from "vitest"
import { AGENT_STATES, type AgentCard, type AgentState, type Ask } from "../api/types"
import { sourceText } from "../sourceText"
import { agentName, aliasText, askerName, harnessAndModel, openAsksFirst, readableName, stateClass, stateText, tokenCount, tokensToday } from "./agents"

describe("tokenCount (#201)", () => {
  it("shortens for a dense cell and says n/a for null, never 0", () => {
    expect([0, 950, 1000, 92_100, 640_000, 1_234_567, 12_000_000].map(tokenCount))
      .toEqual(["0", "950", "1k", "92.1k", "640k", "1.2M", "12M"])
    expect(tokenCount(null)).toBe("n/a")
  })

  it("picks the unit after rounding: 999,999 is 1M, never 1000k", () => {
    expect([999_499, 999_500, 999_999, 99_949, 99_950, 1_949_999, 1_999_999, 99_960_000].map(tokenCount))
      .toEqual(["999k", "1M", "1M", "99.9k", "100k", "1.9M", "2M", "100M"])
  })
})

function card(name: string, state: AgentState | string, extra: Partial<AgentCard> = {}): AgentCard {
  return {
    name, displayName: name, statedName: "", nameShared: false, home: "~bus-dev", guests: [], state: state as AgentState,
    crown: false, harness: "claude-code", model: "opus", task: "", role: "member",
    for: "dion", autonomous: false, trusts: [], capabilities: [], project: "ai-agent-bus",
    branch: "main", pr: null, ctx: null, limits: null, version: "0.103.0",
    openAsks: 0, asksForOperator: 0, helloAt: 0, lastPostAt: null, background: null, helloPostId: "",
    tasks: [], ...extra,
  }
}

describe("an agent's name (#199)", () => {
  const nats = "lt4o2y33mef6cbqsc5gf6qgcc"

  it("is the name its presence states, the bus id only for the title", () => {
    const c = card(nats, "working", { displayName: "agent-himalia-772844", statedName: "agent-himalia-772844" })
    expect(agentName(c)).toEqual({ text: "agent-himalia-772844", shared: false, id: nats })
  })

  it("shows a name another card states too, marked as shared", () => {
    // the server never confirms it: displayName stays the bus id
    const c = card(nats, "working", { displayName: nats, statedName: "agent-same", nameShared: true })
    expect(agentName(c)).toEqual({ text: "agent-same", shared: true, id: nats })
  })

  it("falls back to the server's name when none is stated", () => {
    expect(agentName(card(nats, "working", { displayName: nats })).text).toBe(nats)
  })

  it("names an ask's agent as its card does, else as the ask row says", () => {
    const fleet = [card(nats, "working", { displayName: nats, statedName: "agent-same", nameShared: true })]
    expect(askerName({ by: nats, displayName: nats }, fleet).text).toBe("agent-same")
    expect(askerName({ by: "agent-gone", displayName: "gone" }, fleet)).toEqual({ text: "gone", shared: false, id: "agent-gone" })
  })
})

describe("an agent's readable name (#522, RT-6.43 step 11)", () => {
  const nats = "lt4o2y33mef6cbqsc5gf6qgcc"

  it("shows the attest record's alias first, the server's name beside it, the bus id in the title", () => {
    const c = card(nats, "working", { displayName: nats, alias: "dion-agent-bus-lt4o" })
    expect(agentName(c)).toEqual({ text: "dion-agent-bus-lt4o", shared: false, id: nats, sub: nats })
    // beside it the server's name, never a stated name another card states too
    const shared = card(nats, "working", { displayName: nats, statedName: "agent-same", nameShared: true,
      alias: "dion-agent-bus-lt4o" })
    expect(agentName(shared)).toEqual({ text: "dion-agent-bus-lt4o", shared: false, id: nats, sub: nats })
  })

  it("keeps the hash as the whole display without one, or with one not in the service's form", () => {
    const plain = { text: nats, shared: false, id: nats }
    for (const alias of [undefined, "", "nodash", "Dion-agent", `dion-${"x".repeat(40)}`, "dion-agent\u0007",
      "dion-agent\u202e", "<b>dion-x</b>", "dion agent-x"]) {
      expect(agentName(card(nats, "working", { displayName: nats, alias }))).toEqual(plain)
    }
    expect(readableName(42)).toBe("")
    expect(readableName(null)).toBe("")
    expect(readableName("dion-agent-bus-lt4o")).toBe("dion-agent-bus-lt4o")
  })

  it("names an ask's agent by the ask row's alias when the console holds no card", () => {
    expect(askerName({ by: nats, displayName: nats, alias: "dion-agent-bus-lt4o" }, []))
      .toEqual({ text: "dion-agent-bus-lt4o", shared: false, id: nats, sub: nats })
    expect(askerName({ by: nats, displayName: nats, alias: "<i>x-y</i>" }, []))
      .toEqual({ text: nats, shared: false, id: nats })
  })

  it("puts it in a sentence with the name in brackets, else the name alone", () => {
    expect(aliasText("dion-agent-bus-lt4o", "lt4o2y33")).toBe("dion-agent-bus-lt4o (lt4o2y33)")
    expect(aliasText("", "lt4o2y33")).toBe("lt4o2y33")
    expect(aliasText("bad\u0000-alias", "lt4o2y33")).toBe("lt4o2y33")
  })
})

describe("the open asks on top", () => {
  const ask = (id: string, at: number, extra: Partial<Ask> = {}): Ask => ({
    id, by: "agent-a", displayName: "agent-a", home: "~bus-dev", kind: "approval",
    human: null, need: id, at, end: "open", forMe: false, mayAnswer: false,
    agentGone: false, threadId: id, answers: [], chosen: null, ...extra,
  })

  it("puts the operator's first, then those it may answer, then the oldest", () => {
    const rows = openAsksFirst([
      ask("old", 1), ask("mine", 5, { forMe: true }), ask("answered", 0, { end: "answered" }),
      ask("may", 4, { mayAnswer: true }), ask("expired", 2, { end: "expired" }),
    ])
    expect(rows.map((a) => a.id)).toEqual(["mine", "may", "old", "expired"])
  })
})

describe("the state pill (ADR-015 point 5, the console server's state_of)", () => {
  const css = sourceText("app.css")

  it("has a pill of its own for every state word the server sends", () => {
    for (const state of ["waiting", "working", "listening", "idle", "online", "offline"]) {
      expect(stateClass(state)).toBe(state)
      expect(css).toMatch(new RegExp(`\\.pill--${state}\\b[^{]*\\{`))
    }
    expect(stateClass("dreaming")).toBe("other")
  })

  it("names `bus` \"on the bus\", never working, and keeps every other word", () => {
    expect(stateClass("bus")).toBe("bus")
    expect(css).toMatch(/\.pill--bus\b[^{]*\{/)
    expect(stateText("bus")).toBe("on the bus")
    for (const state of ["waiting", "working", "listening", "idle", "online", "offline", "dreaming"]) {
      expect(stateText(state)).toBe(state)
    }
  })

  it("colours waiting amber and idle neutral, from the tokens", () => {
    expect(css).toContain("--state-waiting: var(--step-check);")
    expect(css).toContain(".pill--waiting { color: var(--state-waiting);")
    expect(css).toMatch(/\.pill--idle[^{]*\{ color: var\(--muted\); background: var\(--idle-bg\); \}/)
  })

  it("orders the list by the server's precedence, offline last", () => {
    const shown = AGENT_STATES.filter((s) => ["waiting", "working", "listening", "idle", "online", "offline"].includes(s))
    expect(shown).toEqual(["waiting", "working", "listening", "idle", "online", "offline"])
    // `bus`, in no turn, sits beside listening, the group it counts with, never with working
    expect(AGENT_STATES.indexOf("bus")).toBe(AGENT_STATES.indexOf("listening") + 1)
  })
})

describe("tokensToday: input-token equivalents, the raw count in the tooltip", () => {
  it("shows the equivalents and names the raw count", () => {
    expect(tokensToday(92_100, 140_300)).toEqual({ text: "92.1k", raw: false,
      title: "92.1k input-token equivalents in the last 24 hours (raw: 140k tokens)" })
  })
  it("shows the raw count and says so when no equivalents are stated, n/a when neither", () => {
    const raw = tokensToday(null, 140_300)
    expect(raw?.text).toBe("140k")
    expect(raw?.title).toContain("raw tokens")
    expect(raw?.title).toContain("equivalents are n/a")
    expect(tokensToday(null, null)).toBeNull()
    expect(tokensToday(0, 0)?.text).toBe("0")
  })
})

describe("the harness and the model (#367: \"Claude Code · Claude Code · Opus 5.5\")", () => {
  const of = (harness: AgentCard["harness"], model: string) => harnessAndModel({ harness, model })
  it("drops the harness the model repeats, and nothing else", () => {
    expect(of("claude-code", "Claude Code · Opus 5.5")).toBe("Claude Code · Opus 5.5")
    expect(of("claude-code", "claude code / Opus 5.5")).toBe("Claude Code · Opus 5.5")
    expect(of("claude-code", "Opus 5.5")).toBe("Claude Code · Opus 5.5")
    expect(of("pi", "pi-agent 2")).toBe("pi · pi-agent 2")
    expect(of("other", "otherworld")).toBe("other · otherworld")
  })
  it("says n/a for what the wire does not carry", () => {
    expect(of("claude-code", "Claude Code")).toBe("Claude Code · model n/a")
    expect(of("claude-code", "")).toBe("Claude Code · model n/a")
    expect(of(null, "harness n/a · x")).toBe("harness n/a · harness n/a · x")
  })
})

describe("the drawer on a narrow window (#367)", () => {
  const css = sourceText("app.css")
  it("starts below the top bar's real height and never takes 100vw", () => {
    expect(css).toContain("top: var(--topbar-now, var(--topbar-h));")
    expect(css).toMatch(/\.drawer \{ left: 0; width: auto; min-width: 0;/)
    expect(css.slice(css.indexOf(".drawer {"), css.indexOf(".hint {"))).not.toContain("100vw")
    expect(sourceText("ui/TopBar.tsx")).toContain('setProperty("--topbar-now"')
  })
})

describe("backgroundText (#664)", () => {
  it("says the background work a card states, or nothing", async () => {
    const { backgroundText } = await import("./AgentList")
    expect(backgroundText({ background: null })).toBe("")
    expect(backgroundText({ background: { subagents: 0, jobs: 0 } })).toBe("")
    expect(backgroundText({ background: { subagents: 1, jobs: 0 } })).toBe("1 subagent")
    expect(backgroundText({ background: { subagents: 2, jobs: 1 } })).toBe("2 subagents, 1 background job")
    expect(backgroundText({ background: { subagents: 0, jobs: 3 } })).toBe("3 background jobs")
  })
})
