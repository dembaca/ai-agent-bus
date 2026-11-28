// The graph strip's model (#353, restored from the graph view of #145): the
// graph endpoint's scope and the list's search in, React Flow nodes and edges
// out, and live updates that keep the picture still where nothing moved.
import { describe, expect, it } from "vitest"
import type { AgentCard, GraphData } from "../../api/types"
import { mockApi, mockGraph } from "../../api/mock"
import { layout, NODE_SIZE, reconcile, toFlow, type FlowData } from "./model"

const card = (name: string, over: Partial<AgentCard> = {}): AgentCard => ({
  name, displayName: name.slice(-6), statedName: "", nameShared: false, home: "dev", guests: [], state: "working",
  crown: false, harness: "claude-code", model: "Opus 5.5", task: "a task", role: "member",
  for: "dembaca", autonomous: false, trusts: ["dembaca"], capabilities: [],
  project: "dembaca/ai-agent-bus", branch: null, pr: null, ctx: null,
  limits: null, version: "0.105.0", openAsks: 0, asksForOperator: 0,
  helloAt: 0, lastPostAt: null, helloPostId: `hello-${name}`, tasks: [],
  ...over,
})

const A = "agent-mac-aaaaaa"
const B = "agent-mac-bbbbbb"
const C = "agent-mac-cccccc"

/** The server's answer for "Mine": A and B are dembaca's, C (carol's) is not in it. */
const mine: GraphData = {
  nodes: [
    { id: "person:dembaca", kind: "person", label: "dembaca", you: true },
    { id: "dev", kind: "channel", label: "dev" },
    { id: "ops", kind: "channel", label: "ops" },
    { id: A, kind: "agent", label: A, state: "working" },
    { id: B, kind: "agent", label: B, state: "idle" },
  ],
  edges: [
    { id: `e-${A}-owner`, from: A, to: "person:dembaca", kind: "trusts" },
    { id: `e-${B}-owner`, from: B, to: "person:dembaca", kind: "trusts" },
    { id: `e-${A}-dev`, from: A, to: "dev", kind: "coordinates" },
    { id: `e-${B}-ops`, from: B, to: "ops", kind: "coordinates" },
    { id: `e-${A}-ops`, from: A, to: "ops", kind: "guest" },
  ],
}
const cards = [card(A), card(B, { home: "ops", state: "listening", crown: true, guests: [] }),
  card(C, { for: "carol", trusts: [], home: "lab" })]

const ids = (g: { nodes: { id: string }[] }) => g.nodes.map((n) => n.id)
const dataOf = (g: { nodes: { id: string; data: unknown }[] }, id: string) =>
  g.nodes.find((n) => n.id === id)?.data as FlowData

describe("the strip's nodes (#353)", () => {
  it("draws only the agents of the server's scope, never every card of the flock", () => {
    const flow = toFlow({ graph: mine, cards, fleetSeen: true })
    expect(ids(flow)).toEqual([`agent:${A}`, `agent:${B}`, "channel:dev", "channel:ops", "person:dembaca"])
    expect(ids(flow)).not.toContain(`agent:${C}`)
    // the live card's state and crown, the server's only before the snapshot
    expect(dataOf(flow, `agent:${B}`)).toMatchObject({ state: "listening", crown: true })
    expect(dataOf(flow, "person:dembaca").you).toBe(true)
    expect(dataOf(flow, "channel:ops")).toMatchObject({ label: "~ops", role: "home" })
    expect(flow.edges.map((e) => e.id)).toEqual([
      `coordinates:agent:${A}->channel:dev`, `coordinates:agent:${B}->channel:ops`,
      `guest:agent:${A}->channel:ops`, `trusts:agent:${A}->person:dembaca`, `trusts:agent:${B}->person:dembaca`])
    // edges run left to right: people, agents, channels
    const owner = flow.edges.find((e) => e.id === `trusts:agent:${A}->person:dembaca`)!
    expect([owner.source, owner.target]).toEqual(["person:dembaca", `agent:${A}`])
  })

  it("takes the list's search, and keeps only the people and channels of the agents it holds", () => {
    const flow = toFlow({ graph: mine, cards: [card(A, { task: "the graph strip" }), card(B, { home: "ops" })],
      fleetSeen: true, query: "STRIP graph" })
    expect(ids(flow)).toEqual([`agent:${A}`, "channel:dev", "channel:ops", "person:dembaca"])
    // B's home is not shown any more: ~ops is only A's guest channel now
    expect(dataOf(flow, "channel:ops").role).toBe("guest")
    expect(toFlow({ graph: mine, cards, fleetSeen: true, query: "nobody" }).nodes).toEqual([])
  })

  it("leaves out an agent the fleet no longer has, and stands in with the server's before the snapshot", () => {
    expect(ids(toFlow({ graph: mine, cards: [card(B, { home: "ops" })], fleetSeen: true })))
      .toEqual([`agent:${B}`, "channel:ops", "person:dembaca"])
    const before = toFlow({ graph: mine, cards: [], fleetSeen: false })
    expect(ids(before)).toContain(`agent:${A}`)
    expect(dataOf(before, `agent:${B}`).state).toBe("idle")
  })

  it("marks the operator only by the server's `you: true` and the open agent by its name", () => {
    const odd = { ...mine, nodes: mine.nodes.map((n) =>
      n.kind === "person" ? { ...n, you: "true" as unknown as boolean } : n) }
    expect(dataOf(toFlow({ graph: odd, cards, fleetSeen: true }), "person:dembaca").you).toBeUndefined()
    const flow = toFlow({ graph: mine, cards, fleetSeen: true, selected: B })
    expect(dataOf(flow, `agent:${B}`).selected).toBe(true)
    expect(dataOf(flow, `agent:${A}`).selected).toBeUndefined()
  })

  it("draws the mock's graph in each scope with the list's agents", async () => {
    const api = mockApi()
    const all: AgentCard[] = await new Promise((done) => {
      const stop = api.watchFleet((e) => { if (e.type === "snapshot") { done(e.cards); queueMicrotask(() => stop()) } })
    })
    for (const scope of ["mine", "trusting", "everyone"] as const) {
      const listed = new Set((await api.groups("none", scope)).groups.flatMap((g) => g.agents))
      const drawn = toFlow({ graph: mockGraph(all, scope), cards: all, fleetSeen: true }).nodes
        .filter((n) => (n.data as FlowData).kind === "agent").map((n) => n.id.slice("agent:".length))
      expect(new Set(drawn)).toEqual(listed)
    }
  })
})

describe("the strip's layout (#353)", () => {
  it("puts people, agents and channels in three columns", () => {
    const flow = toFlow({ graph: mine, cards, fleetSeen: true })
    const placed = layout(flow.nodes, flow.edges)
    const x = (id: string) => placed.find((n) => n.id === id)!.position.x
    expect(x("person:dembaca")).toBeLessThan(x(`agent:${A}`))
    expect(x(`agent:${A}`)).toBe(x(`agent:${B}`))
    expect(x(`agent:${A}`)).toBeLessThan(x("channel:dev"))
    // the three columns fit the strip at a zoom near 0.8
    expect(x("channel:dev") + NODE_SIZE.channel.width).toBeLessThan(560)
  })

  it("recolors in place, and a new agent takes a free slot without moving the others", () => {
    const flow = toFlow({ graph: mine, cards, fleetSeen: true })
    const first = reconcile([], [], flow.nodes, flow.edges)
    expect(first.relayout).toBe(true)
    const recolored = toFlow({ graph: mine, cards: cards.map((c) => ({ ...c, state: "offline" as const })), fleetSeen: true })
    const same = reconcile(first.nodes, first.edges, recolored.nodes, recolored.edges)
    expect(same.relayout).toBe(false)
    expect(same.nodes.map((n) => n.position)).toEqual(first.nodes.map((n) => n.position))
    expect(dataOf(same, `agent:${A}`).state).toBe("offline")
    const D = "agent-mac-dddddd"
    const grown: GraphData = {
      nodes: [...mine.nodes, { id: D, kind: "agent", label: D, state: "working" }],
      edges: [...mine.edges, { id: `e-${D}-dev`, from: D, to: "dev", kind: "coordinates" }],
    }
    const next = toFlow({ graph: grown, cards: [...cards, card(D)], fleetSeen: true })
    const moved = reconcile(first.nodes, first.edges, next.nodes, next.edges)
    expect(moved.relayout).toBe(true)
    for (const n of first.nodes) {
      expect(moved.nodes.find((m) => m.id === n.id)!.position).toEqual(n.position)
    }
    const d = moved.nodes.find((n) => n.id === `agent:${D}`)!
    const others = moved.nodes.filter((n) => n.id !== d.id && n.position.x === d.position.x)
    for (const o of others) {
      const apart = Math.abs(o.position.y - d.position.y)
      expect(apart).toBeGreaterThanOrEqual(NODE_SIZE.agent.height)
    }
  })
})
