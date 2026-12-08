import { Handle, Position } from "@xyflow/react"
import type { NodeProps, NodeTypes } from "@xyflow/react"
import type { FlowData } from "./model"
import { CrownIcon } from "../icons"
import { stateText } from "../agents"

/** The two fixed ends of a node: edges come in on the left, go out on the
 * right. Read-only: nothing connects by hand. */
function Ends() {
  return (
    <>
      <Handle type="target" position={Position.Left} isConnectable={false} />
      <Handle type="source" position={Position.Right} isConnectable={false} />
    </>
  )
}

const dataOf = (props: NodeProps) => props.data as FlowData

function PersonNode(props: NodeProps) {
  const d = dataOf(props)
  return (
    <div className={`gnode gnode--person${d.you ? " gnode--you" : ""}`}
         title={d.you ? `${d.label} (you)` : d.label}>
      <Ends />
      <span className="gnode__label">{d.label}</span>
      {d.you && <span className="gnode__you">you</span>}
    </div>
  )
}

function AgentNode(props: NodeProps) {
  const d = dataOf(props)
  return (
    <div className={`gnode gnode--agent${d.selected ? " gnode--selected" : ""}`} data-state={d.state}
         title={`${d.label}: ${d.state ? stateText(d.state) : "n/a"}`}>
      <Ends />
      <span className="gnode__label">
        {d.crown && <span className="gnode__crown"><CrownIcon size={11} label="coordinator" /></span>}
        {d.label}
      </span>
      <span className="gnode__meta">
        <span className="gnode__state">{d.state ? stateText(d.state) : "n/a"}</span>
        {d.shared && <span className="gnode__shared" title="another agent states this name too: not confirmed">shared name</span>}
      </span>
    </div>
  )
}

function ChannelNode(props: NodeProps) {
  const d = dataOf(props)
  return (
    <div className={`gnode gnode--channel gnode--${d.role ?? "home"}`} title={`${d.label} (${d.role ?? "home"})`}>
      <Ends />
      <span className="gnode__label">{d.label}</span>
    </div>
  )
}

export const nodeTypes: NodeTypes = {
  person: PersonNode,
  agent: AgentNode,
  channel: ChannelNode,
}
