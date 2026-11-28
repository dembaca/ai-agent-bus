import dagre from "@dagrejs/dagre"
import type { Edge, Node } from "@xyflow/react"
import type { AgentCard, AgentState, GraphData } from "../../api/types"
import { agentName } from "../agents"
import { matches } from "../AgentList"

/** What the graph strip is drawn from (#353, restored from the graph view of
 * #145): the graph endpoint over the list's scope (people, channels, agents and
 * the edges between them), the fleet's live cards and the list's search. */
export type GraphInput = {
  graph: GraphData | null
  cards: AgentCard[]
  /** True once the fleet stream's first snapshot came: from then on an agent
   * without a card is gone. Left out it counts as true once any card is there. */
  fleetSeen?: boolean
  /** The list's search: only the agents it holds, and their people and channels. */
  query?: string
  /** The agent whose detail is open: its node is marked. */
  selected?: string | null
}

export type FlowKind = "person" | "agent" | "channel"

/** What a custom node renders. `kind` doubles as the React Flow node type. */
export type FlowData = {
  kind: FlowKind
  label: string
  /** person: the logged-in operator's own node, from the graph endpoint's
   * `you` (ADR-015 point 7), never guessed from a name. */
  you?: boolean
  /** agent */
  state?: AgentState
  crown?: boolean
  /** agent: its stated name is another card's too (#199): marked */
  shared?: boolean
  /** agent: its detail is open */
  selected?: boolean
  /** channel: some shown agent's home, else a guest channel */
  role?: "home" | "guest"
}

export type FlowEdgeKind = "trusts" | "coordinates" | "guest"

/** The column a kind stands in, left to right: people, agents, channels. */
const COLUMN: Record<FlowKind, number> = { person: 0, agent: 1, channel: 2 }
const COLUMN_GAP = 190

/** Node sizes for the layout; the CSS gives the nodes the same width. The
 * strip is 400 to 460 px wide: three columns fit it at a zoom near 0.8. */
export const NODE_SIZE: Record<FlowKind, { width: number; height: number }> = {
  person: { width: 120, height: 32 },
  agent: { width: 150, height: 44 },
  channel: { width: 130, height: 30 },
}

const channelName = (name: string): string => name.replace(/^~/, "")
const channelId = (name: string): string => `channel:${channelName(name)}`
const agentId = (name: string): string => `agent:${name}`
/** The graph endpoint's ids carry their kind (`agent:<name>`, `channel:<name>`,
 * `person:<opaque>`): the name after the first colon is the card's or the channel's. */
const nameOf = (id: string): string => id.slice(id.indexOf(":") + 1)
const personId = (id: string): string => `person:${nameOf(id)}`

/** The edge kinds the strip draws: only these words go into a class name, as wire.ts
 * holds the fixture's words; an edge of any other kind is not drawn. */
const EDGE_KINDS: readonly string[] = ["trusts", "coordinates", "guest"] satisfies FlowEdgeKind[]

const kindOf = (node: Node): FlowKind => (node.data as FlowData).kind

/** The space between two nodes of one column, as dagre's `nodesep`. */
const NODE_GAP = 14

/** Every word of the search in `text` (any order, any case), as the list's search. */
const holds = (text: string, query: string): boolean =>
  query.trim().toLowerCase().split(/\s+/).filter(Boolean).every((w) => text.toLowerCase().includes(w))

/** The strip's nodes and edges. The agents are the graph endpoint's, which holds
 * the list's scope (the server filters it); their state, crown and name come
 * from the live card, and an agent the fleet no longer has is left out. The
 * search keeps the agents it holds, as the list's does; a person or channel is
 * shown only when an edge ties it to a shown agent. Every id is derived from a
 * name on the wire, so the same input gives the same ids. Positions are all
 * 0,0: `layout` or `reconcile` places them. */
export function toFlow(input: GraphInput): { nodes: Node[]; edges: Edge[] } {
  const { graph, cards, query = "", selected = null } = input
  const live = input.fleetSeen === true || cards.length > 0
  const byName = new Map(cards.map((c) => [c.name, c]))
  const nodes = new Map<string, Node>()
  const edges = new Map<string, Edge>()
  // Every person node gets React Flow's own label, so tabbing to it says the
  // name (and whether it is the operator's).
  const add = (id: string, data: FlowData) => {
    if (!nodes.has(id)) nodes.set(id, {
      id, type: data.kind, position: { x: 0, y: 0 }, data, connectable: false,
      ...(data.kind === "person"
        ? { ariaLabel: data.you ? `${data.label}: you, the logged-in operator` : data.label }
        : {}),
    })
  }
  const link = (kind: FlowEdgeKind, from: string, to: string) => {
    if (from === to || !nodes.has(from) || !nodes.has(to)) return
    // Drawn left to right whatever the edge's direction.
    const [source, target] = COLUMN[kindOf(nodes.get(from)!)] <= COLUMN[kindOf(nodes.get(to)!)]
      ? [from, to] : [to, from]
    const id = `${kind}:${from}->${to}`
    if (edges.has(id)) return
    edges.set(id, {
      id, source, target, type: "default", className: `graph__edge graph__edge--${kind}`,
      data: { kind, from, to },
    })
  }

  const raw = new Map((graph?.nodes ?? []).map((n) => [n.id, n]))
  for (const n of graph?.nodes ?? []) {
    if (n.kind !== "agent") continue
    const bare = nameOf(n.id)
    const card = byName.get(bare)
    if (live && !card) continue
    if (query.trim() && !(card ? matches(card, query) : holds(`${bare} ${n.label}`, query))) continue
    const name = card ? agentName(card) : { text: n.label, shared: false }
    add(agentId(bare), {
      kind: "agent", label: name.text, state: card?.state ?? n.state,
      crown: card ? card.crown : n.crown === true,
      ...(name.shared ? { shared: true } : {}),
      ...(selected === bare ? { selected: true } : {}),
    })
  }
  for (const e of graph?.edges ?? []) {
    if (!EDGE_KINDS.includes(e.kind)) continue
    const kind = e.kind as FlowEdgeKind
    const ends = [raw.get(e.from), raw.get(e.to)]
    const agent = ends.find((n) => n?.kind === "agent")
    const other = ends.find((n) => n !== undefined && n.kind !== "agent")
    if (!agent || !other) continue
    const from = agentId(nameOf(agent.id))
    if (!nodes.has(from)) continue
    if (other.kind === "person") {
      if (kind !== "trusts") continue
      // `=== true`: `/v1/graph` is not decoded, so "false" or 1 must not mark anyone
      add(personId(other.id), { kind: "person", label: other.label, ...(other.you === true ? { you: true } : {}) })
      link(kind, from, personId(other.id))
    } else if (other.kind === "channel" && kind !== "trusts") {
      const id = channelId(nameOf(other.id))
      add(id, { kind: "channel", label: `~${channelName(other.label)}`, role: "guest" })
      // a home of any shown agent is a home, a guest channel of all of them a guest's
      if (kind === "coordinates") {
        const node = nodes.get(id)!
        nodes.set(id, { ...node, data: { ...(node.data as FlowData), role: "home" } })
      }
      link(kind, from, id)
    }
  }

  const order = (a: { id: string }, b: { id: string }) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0)
  return { nodes: [...nodes.values()].sort(order), edges: [...edges.values()].sort(order) }
}

/** Places the nodes in three columns, left to right: people, agents, channels.
 * Dagre (LR) orders the nodes inside each column to keep edges from crossing;
 * the column itself is fixed by the node's kind: every edge gets the column
 * distance as its minimum length, and a hidden root ties each node to its
 * column, so a rank is a column. */
export function layout(nodes: Node[], edges: Edge[]): Node[] {
  const g = new dagre.graphlib.Graph()
  g.setGraph({ rankdir: "LR", nodesep: NODE_GAP, ranksep: 60, marginx: 0, marginy: 0 })
  g.setDefaultEdgeLabel(() => ({}))
  const ROOT = "\u0000root"
  g.setNode(ROOT, { width: 1, height: 1 })
  const byId = new Map(nodes.map((n) => [n.id, n]))
  for (const n of nodes) {
    const kind = kindOf(n)
    g.setNode(n.id, { ...NODE_SIZE[kind] })
    g.setEdge(ROOT, n.id, { minlen: COLUMN[kind] + 1, weight: 1 })
  }
  for (const e of edges) {
    const s = byId.get(e.source)
    const t = byId.get(e.target)
    if (!s || !t) continue
    const span = COLUMN[kindOf(t)] - COLUMN[kindOf(s)]
    if (span <= 0) continue
    g.setEdge(e.source, e.target, { minlen: span, weight: 2 })
  }
  dagre.layout(g)
  return nodes.map((n) => {
    const kind = kindOf(n)
    const p = g.node(n.id)
    return {
      ...n,
      position: { x: COLUMN[kind] * COLUMN_GAP, y: Math.round(p.y - NODE_SIZE[kind].height / 2) },
    }
  })
}

type Box = { x: number; y: number; width: number; height: number }

/** Where a node stands and how big it is: React Flow's measure, else the
 * layout's size. */
const box = (n: Node): Box => ({
  x: n.position.x,
  y: n.position.y,
  width: n.measured?.width ?? NODE_SIZE[kindOf(n)].width,
  height: n.measured?.height ?? NODE_SIZE[kindOf(n)].height,
})

/** The y nearest to `want.y` at which `want` overlaps none of `taken` (with
 * NODE_GAP around it): dagre's own place if free, else just above or below
 * a node in the way. Only nodes whose x range meets want's take part. */
const freeY = (want: Box, taken: Box[]): number => {
  const inColumn = taken.filter((t) => t.x < want.x + want.width && want.x < t.x + t.width)
  const fits = (y: number) => inColumn.every((t) =>
    y + want.height + NODE_GAP <= t.y || t.y + t.height + NODE_GAP <= y)
  const candidates = [want.y]
  for (const t of inColumn) {
    candidates.push(t.y - want.height - NODE_GAP, t.y + t.height + NODE_GAP)
  }
  const free = candidates.filter(fits).sort((a, b) => Math.abs(a - want.y) - Math.abs(b - want.y) || a - b)
  // Below every node is always free; the candidates include it.
  return free[0]
}

const sameIds = (a: { id: string }[], b: { id: string }[]): boolean => {
  if (a.length !== b.length) return false
  const ids = new Set(a.map((x) => x.id))
  return b.every((x) => ids.has(x.id))
}

/** Folds a new model into the shown one. The same nodes and edges: next's
 * data (a status recolors in place) at prev's positions, no layout. A node
 * or edge came or went: a new layout, in which the nodes that were there
 * keep where they stood, so only the new ones take dagre's place and nothing
 * jumps. */
export function reconcile(
  prev: Node[], prevEdges: Edge[], next: Node[], nextEdges: Edge[],
): { nodes: Node[]; edges: Edge[]; relayout: boolean } {
  const before = new Map(prev.map((n) => [n.id, n]))
  const keep = (n: Node): Node => {
    const old = before.get(n.id)
    return old ? { ...old, ...n, position: old.position } : n
  }
  if (sameIds(prev, next) && sameIds(prevEdges, nextEdges)) {
    return { nodes: next.map(keep), edges: nextEdges, relayout: false }
  }
  const placed = layout(next, nextEdges)
  // The nodes that stay are held where they were; a new node takes the free
  // slot of its column nearest to dagre's place.
  const held = placed.filter((n) => before.has(n.id)).map(keep)
  const fresh = placed.filter((n) => !before.has(n.id))
  const taken = held.map(box)
  for (const n of fresh) {
    const b = box(n)
    const y = freeY(b, taken)
    taken.push({ ...b, y })
    held.push({ ...n, position: { x: b.x, y } })
  }
  const order = new Map(next.map((n, i) => [n.id, i]))
  held.sort((a, b) => order.get(a.id)! - order.get(b.id)!)
  return { nodes: held, edges: nextEdges, relayout: true }
}
