import { useCallback, useEffect, useRef, useState } from "react"
import {
  Background, Controls, ReactFlow, ReactFlowProvider,
  useEdgesState, useNodesInitialized, useNodesState, useReactFlow,
} from "@xyflow/react"
import type { Edge, Node } from "@xyflow/react"
import "@xyflow/react/dist/style.css"
import type { AgentCard, ConsoleApi, GraphData, Scope } from "../api/types"
import { reconcile, toFlow } from "./graph/model"
import { nodeTypes } from "./graph/nodes"
import type { Theme } from "../theme"
import "./GraphView.css"

/** The graph endpoint is read again this long after the agents, their homes,
 * guest channels or owners changed; a burst costs one read. */
const GRAPH_AGAIN_MS = 500

export type GraphProps = {
  api: ConsoleApi
  /** The list's scope: the server answers only its agents. */
  scope: Scope
  /** The list's search. */
  query: string
  /** What the list shows of the scope (GraphStrip's `listedMark` over `/v1/groups`):
   * it changes when the login's own record brings the operator's anchor, so "Mine"
   * and "Trusting me" fill, and the graph is read again with them. */
  listed: string
  cards: AgentCard[]
  fleetSeen: boolean
  /** The agent whose detail is open. */
  selected: string | null
  /** The theme in use: React Flow draws its controls in it. */
  theme: Theme
  onOpenAgent: (card: AgentCard) => void
  onFail: (what: string, error: unknown) => void
}

/** The graph in the strip beside the agents list (#353), on React Flow: the
 * people, agents and channels of the list's scope and search, left to right.
 * This module and its drawing libraries load only when the strip unfolds
 * (GraphStrip's dynamic import). The graph endpoint is read on unfolding, when
 * the scope changes and again when the agents change; the fleet's cards keep
 * the nodes live: a status recolors an agent in place. A new layout runs only
 * when a node or an edge comes or goes, and the nodes already shown keep their
 * place. A click on an agent opens the same detail drawer as the list. */
export default function GraphView({
  api, scope, query, listed, cards, fleetSeen, selected, theme, onOpenAgent, onFail,
}: GraphProps) {
  const [graph, setGraph] = useState<GraphData | null>(null)
  // read again when an agent, its home, guest channels, owner or trusts change, and
  // when the list's scope fills (the operator's anchor came after the first read)
  const mark = cards.map((c) => `${c.name}:${c.home}:${c.guests.join("+")}:${c.for}:${c.trusts.join("+")}`)
    .sort().join(",") + `|${listed}`
  const graphRead = useRef(0)
  const loaded = useRef<Scope | null>(null)
  useEffect(() => {
    // Each read is numbered: only the newest answer is shown.
    const mine = ++graphRead.current
    const read = () => {
      api.graph(scope)
        .then((g) => {
          if (mine !== graphRead.current) return
          loaded.current = scope
          setGraph(g)
        })
        .catch((error: unknown) => { if (mine === graphRead.current) onFail("graph", error) })
    }
    // The first read and a new scope at once, a changed flock after a short wait.
    const timer = setTimeout(read, loaded.current === scope ? GRAPH_AGAIN_MS : 0)
    return () => { clearTimeout(timer); graphRead.current += 1 }
  }, [api, onFail, scope, mark])

  const onNodeClick = useCallback((_: unknown, node: Node) => {
    const [kind, ...rest] = node.id.split(":")
    if (kind !== "agent") return
    const card = cards.find((c) => c.name === rest.join(":"))
    if (card) onOpenAgent(card)
  }, [cards, onOpenAgent])

  return (
    <ReactFlowProvider>
      <LiveGraph graph={graph} cards={cards} fleetSeen={fleetSeen} query={query} selected={selected}
        theme={theme} onNodeClick={onNodeClick} />
    </ReactFlowProvider>
  )
}

function LiveGraph({ graph, cards, fleetSeen, query, selected, theme, onNodeClick }: {
  graph: GraphData | null
  cards: AgentCard[]
  fleetSeen: boolean
  query: string
  selected: string | null
  theme: Theme
  onNodeClick: (event: unknown, node: Node) => void
}) {
  const [nodes, setNodes, onNodesChange] = useNodesState<Node>([])
  const [edges, setEdges] = useEdgesState<Edge>([])
  const shown = useRef<{ nodes: Node[]; edges: Edge[] }>({ nodes: [], edges: [] })
  shown.current = { nodes, edges }
  // The viewport is fitted when the set of nodes changed (a scope, a search, an
  // agent that came or went); a status change never moves it.
  const fitted = useRef(false)

  useEffect(() => {
    if (!graph) return
    const next = toFlow({ graph, cards, fleetSeen, query, selected })
    const r = reconcile(shown.current.nodes, shown.current.edges, next.nodes, next.edges)
    setNodes(r.nodes)
    setEdges(r.edges)
    if (r.relayout) fitted.current = false  // a new set of nodes is fitted again
  }, [graph, cards, fleetSeen, query, selected, setNodes, setEdges])

  const { fitView } = useReactFlow()
  const ready = useNodesInitialized()
  useEffect(() => {
    if (ready && !fitted.current && nodes.length > 0) {
      fitted.current = true
      void fitView({ padding: 0.1 })
    }
  }, [ready, nodes, fitView])

  if (!graph) return <p className="hint">reading the graph…</p>
  if (nodes.length === 0) {
    return <p className="hint">{query.trim() ? "No agent matches this search." : "No agent in this scope."}</p>
  }
  return (
    <div className="graph__canvas" role="group" aria-label="The graph: people, agents and channels of the list">
      <ReactFlow
        nodes={nodes}
        edges={edges}
        onNodesChange={onNodesChange}
        onNodeClick={onNodeClick}
        nodeTypes={nodeTypes}
        nodesConnectable={false}
        edgesFocusable={false}
        elementsSelectable={false}
        colorMode={theme}
        minZoom={0.2}
      >
        <Background gap={24} size={1} />
        <Controls showInteractive={false} />
      </ReactFlow>
    </div>
  )
}
