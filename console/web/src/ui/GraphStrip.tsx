import { lazy, Suspense } from "react"
import { ChevronRight } from "lucide-react"
import type { GroupsAnswer } from "../api/types"
import type { Prefs } from "../prefs"
import type { GraphProps } from "./GraphView"
import { GraphIcon } from "./icons"
import "./GraphStrip.css"

/** The graph and its drawing libraries (React Flow, dagre) as a chunk of their
 * own: imported the first time the strip unfolds, never at the page's load. */
const GraphView = lazy(() => import("./GraphView"))

/** What the list shows of its scope, as one string for the graph's re-read key: the
 * listed agents and the operator's own count. Both change when the login's own record
 * brings the operator's anchor after the first read ("Mine" was empty before it). */
export function listedMark(answer: GroupsAnswer | null): string {
  if (!answer) return ""
  const names = answer.groups.flatMap((g) => g.agents).sort().join(",")
  return `${answer.scope}:${answer.glance.mine.total}:${names}`
}

/** The remembered change a click on the strip makes (prefs.ts, per person). */
export function graphPatch(open: boolean): Pick<Prefs, "graph"> {
  return { graph: open ? "open" : "folded" }
}

/** The graph as a strip at the right edge of the Agents page (#353, the owner's
 * design note of 2026-11-28): folded, a narrow unlabeled strip with one icon;
 * a click unfolds the graph from the right, 400 to 460 px wide, with the
 * people, channels and agents of the list's scope and search. A click on an
 * agent opens the detail drawer, which lies over the graph. Not in the menu:
 * the strip belongs to the Agents page. */
export function GraphStrip({ open, onToggle, ...graph }: GraphProps & {
  open: boolean
  onToggle: (open: boolean) => void
}) {
  if (!open) {
    return (
      <aside className="graph-strip graph-strip--folded" aria-label="Graph, folded">
        <button type="button" className="graph-strip__toggle" aria-expanded={false}
          aria-label="Unfold the graph" title="Graph" onClick={() => onToggle(true)}>
          <GraphIcon />
        </button>
      </aside>
    )
  }
  return (
    <aside className="graph-strip" aria-label="Graph">
      <div className="graph-strip__head">
        <h2>Graph</h2>
        <button type="button" className="graph-strip__toggle" aria-expanded={true}
          aria-label="Fold the graph" title="Fold the graph" onClick={() => onToggle(false)}>
          <ChevronRight size={15} aria-hidden="true" />
        </button>
      </div>
      <p className="hint graph-strip__hint">
        People, homes and agents of the list beside it. A click on an agent opens its detail.
      </p>
      <Suspense fallback={<p className="hint">loading the graph…</p>}>
        <GraphView {...graph} />
      </Suspense>
    </aside>
  )
}
