// The graph strip at the right edge of the Agents page (#353): folded at start,
// unfolded by a click, the graph's module loaded only then, the choice
// remembered per person.
import { isValidElement, type ReactElement, type ReactNode } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { mockApi } from "../api/mock"
import { DEFAULT_PREFS, loadPrefs, savePrefs } from "../prefs"
import { GraphStrip, graphPatch, listedMark } from "./GraphStrip"

// The graph's module stands in here: the counter says whether it was imported.
const graphModule = vi.hoisted(() => ({ imports: 0 }))
vi.mock("./GraphView", () => {
  graphModule.imports += 1
  return { default: () => <div className="graph-drawn">drawn</div> }
})

const props = {
  api: mockApi(), scope: "mine" as const, query: "", listed: "", cards: [], fleetSeen: true,
  selected: null, theme: "light" as const, onOpenAgent: () => {}, onFail: () => {},
}

describe("the graph's re-read key (#353, Fable's review)", () => {
  it("changes when the operator's anchor arrives and Mine fills", async () => {
    const api = mockApi()
    const before = await api.groups("home", "mine")
    // the server's answer before the login's own record: nothing is mine yet
    const empty = { ...before, groups: [], glance: { ...before.glance, mine: { ...before.glance.mine, total: 0 } } }
    expect(listedMark(null)).toBe("")
    expect(listedMark(empty)).not.toBe(listedMark(before))
    expect(listedMark(before)).toBe(listedMark({ ...before, groups: [...before.groups].reverse() }))
  })
})

/** The button with this aria-label in an element tree the strip returned. */
function button(node: ReactNode, label: string): ReactElement<{ onClick: () => void }> | null {
  if (!isValidElement(node)) return null
  const p = node.props as { "aria-label"?: string; children?: ReactNode }
  if (node.type === "button" && p["aria-label"] === label) return node as ReactElement<{ onClick: () => void }>
  for (const child of ([] as ReactNode[]).concat(p.children ?? [])) {
    const hit = button(child, label)
    if (hit) return hit
  }
  return null
}

describe("the graph strip (#353)", () => {
  it("is a narrow unlabeled strip with one icon button at start, and loads no graph", async () => {
    const html = renderToStaticMarkup(<GraphStrip open={false} onToggle={() => {}} {...props} />)
    expect(html).toContain('aria-label="Graph, folded"')
    expect(html).toMatch(/<button[^>]*aria-expanded="false"[^>]*aria-label="Unfold the graph"/)
    expect(html).toContain("<svg")
    expect(html).not.toContain("<h2>")       // no label on the strip
    expect(html).not.toContain("graph-drawn")
    await vi.dynamicImportSettled()
    expect(graphModule.imports).toBe(0)       // the drawing libraries are not loaded
  })

  it("unfolds and folds with a click on its button", () => {
    const toggle = vi.fn()
    button(GraphStrip({ open: false, onToggle: toggle, ...props }), "Unfold the graph")?.props.onClick()
    expect(toggle).toHaveBeenLastCalledWith(true)
    button(GraphStrip({ open: true, onToggle: toggle, ...props }), "Fold the graph")?.props.onClick()
    expect(toggle).toHaveBeenLastCalledWith(false)
  })

  it("imports the graph's module only when it unfolds, then draws it", async () => {
    const first = renderToStaticMarkup(<GraphStrip open onToggle={() => {}} {...props} />)
    expect(first).toContain('aria-label="Graph"')
    expect(first).toMatch(/<button[^>]*aria-expanded="true"[^>]*aria-label="Fold the graph"/)
    expect(first).toContain("loading the graph")  // while the chunk loads
    await vi.dynamicImportSettled()
    expect(graphModule.imports).toBe(1)
    const after = renderToStaticMarkup(<GraphStrip open onToggle={() => {}} {...props} />)
    expect(after).toContain("graph-drawn")
    expect(graphModule.imports).toBe(1)           // loaded once
  })
})

describe("the strip's open state, remembered per person (#353)", () => {
  const store = new Map<string, string>()
  beforeEach(() => {
    store.clear()
    vi.stubGlobal("window", { localStorage: {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => { store.set(k, v) },
    } })
  })
  afterEach(() => { vi.unstubAllGlobals() })

  it("comes back unfolded after a reload for the person who unfolded it, folded for anyone else", () => {
    expect(loadPrefs("dembaca").graph).toBe("folded")
    savePrefs("dembaca", { ...DEFAULT_PREFS, ...graphPatch(true) })
    const back = loadPrefs("dembaca")
    expect(back.graph).toBe("open")
    expect(renderToStaticMarkup(<GraphStrip open={back.graph === "open"} onToggle={() => {}} {...props} />))
      .toContain('aria-label="Fold the graph"')
    expect(loadPrefs("carol").graph).toBe("folded")
    savePrefs("dembaca", { ...back, ...graphPatch(false) })
    expect(loadPrefs("dembaca").graph).toBe("folded")
  })
})
