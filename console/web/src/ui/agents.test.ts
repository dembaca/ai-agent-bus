import { describe, expect, it } from "vitest"
import type { AgentCard, AgentState, Ask } from "../api/types"
import {
  NOT_HELD, agentName, askerName, harnessAndModel, heldOrder, hold, isHeld, keyboardFocus, openAskCount,
  openAsksFirst, tokenCount, type HoldEvent,
} from "./agents"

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
    for: "dembaca", autonomous: false, trusts: [], capabilities: [], project: "ai-agent-bus",
    branch: "main", pr: null, ctx: null, limits: null, version: "0.103.0",
    openAsks: 0, asksForOperator: 0, helloAt: 0, lastPostAt: null, helloPostId: "",
    tasks: [], ...extra,
  }
}

describe("an agent's name (#199)", () => {
  const nats = "oudzj4bhpl62iahctur5s5sf4"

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

describe("the harness and the model (#367)", () => {
  it("names the harness once when the agent wrote it into the model too", () => {
    expect(harnessAndModel({ harness: "claude-code", model: "Claude Code · Opus 5.5" })).toBe("Claude Code · Opus 5.5")
    expect(harnessAndModel({ harness: "claude-code", model: "claude code: Opus 5.5" })).toBe("Claude Code · Opus 5.5")
    expect(harnessAndModel({ harness: "claude-code", model: "Opus 5.5" })).toBe("Claude Code · Opus 5.5")
    expect(harnessAndModel({ harness: "claude-code", model: "Claude Code" })).toBe("Claude Code · model n/a")
    expect(harnessAndModel({ harness: "claude-code", model: "" })).toBe("Claude Code · model n/a")
    expect(harnessAndModel({ harness: null, model: "GLM 5.3" })).toBe("harness n/a · GLM 5.3")
  })

  it("keeps a model that only starts like the harness's name", () => {
    expect(harnessAndModel({ harness: "claude-code", model: "Claude Codex 2" })).toBe("Claude Code · Claude Codex 2")
  })
})

describe("the top bar's open asks (#367)", () => {
  const ask = (id: string, by: string, extra: Partial<Ask> = {}): Ask => ({
    id, by, displayName: by, home: "~bus-dev", kind: "approval",
    human: null, need: id, at: 1, end: "open", forMe: false, mayAnswer: false,
    agentGone: false, threadId: id, answers: [], chosen: null, ...extra,
  })

  it("counts an ask its agent's card states that the list cannot show: asked over NATS", () => {
    // the badge said 0 while an agent waited: its ask has no Mattermost id, so the
    // ask record counts it only in `more` and /v1/asks has no row for it
    expect(openAskCount([], [card("a", "working", { openAsks: 1 })])).toEqual({ open: 1, forMe: 0, unlisted: 1 })
  })

  it("counts a listed ask once, an answered one not at all, and an unknown count as none", () => {
    const asks = [ask("x", "a", { forMe: true }), ask("y", "a", { end: "answered" }), ask("z", "gone", { end: "expired" })]
    const cards = [card("a", "working", { openAsks: 2 }), card("b", "idle", { openAsks: null }),
                   card("c", "idle", { openAsks: 0 })]
    expect(openAskCount(asks, cards)).toEqual({ open: 3, forMe: 1, unlisted: 1 })
    // a card that states fewer than are listed takes nothing away
    expect(openAskCount(asks, [card("a", "working", { openAsks: 0 })])).toEqual({ open: 2, forMe: 1, unlisted: 0 })
  })
})

describe("the list's order while it is held (#367)", () => {
  it("keeps the order drawn, drops the gone and puts the new after it", () => {
    // an ask opened: the server moves group "z" first; under the pointer it stays where it was
    expect(heldOrder(["z", "a", "m"], ["a", "m", "z"])).toEqual(["a", "m", "z"])
    expect(heldOrder(["z", "new", "a"], ["a", "gone", "z"])).toEqual(["a", "z", "new"])
    expect(heldOrder(["b", "a"], [])).toEqual(["b", "a"])  // nothing drawn yet: the live order
  })
})

describe("what holds the list (#367, the review of #372)", () => {
  const run = (...events: HoldEvent[]) => events.reduce(hold, NOT_HELD)

  it("releases when the pointer leaves after a click, though the row keeps the focus", () => {
    const clicked = run({ type: "enter" }, { type: "focus", keys: false })
    expect(isHeld(clicked)).toBe(true)  // still over the list
    expect(isHeld(hold(clicked, { type: "leave" }))).toBe(false)
  })

  it("holds while the keys have the focus in it, the pointer gone or not, until it leaves", () => {
    const keyed = run({ type: "focus", keys: true }, { type: "enter" }, { type: "leave" })
    expect(isHeld(keyed)).toBe(true)
    expect(isHeld(hold(keyed, { type: "blur" }))).toBe(false)
    // a click after the keys: the focus is the pointer's now
    expect(isHeld(run({ type: "focus", keys: true }, { type: "focus", keys: false }))).toBe(false)
  })

  it("takes a focus right after a press for the pointer's, else :focus-visible", () => {
    const visible = { matches: (q: string) => q === ":focus-visible" }
    const hidden = { matches: () => false }
    const unknown = { matches: (): boolean => { throw new SyntaxError("unknown pseudo-class") } }
    expect(keyboardFocus(visible, true)).toBe(false)
    expect(keyboardFocus(visible, false)).toBe(true)
    expect(keyboardFocus(hidden, false)).toBe(false)
    expect(keyboardFocus(unknown, false)).toBe(true)
    expect(keyboardFocus(null, false)).toBe(false)
  })
})
