import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import { mockApi } from "../api/mock"
import type { AgentCard } from "../api/types"
import { Detail } from "./Detail"

function card(extra: Partial<AgentCard> = {}): AgentCard {
  return {
    name: "agent-a", displayName: "agent-a", statedName: "", nameShared: false, home: "~bus-dev", guests: [],
    state: "online", crown: false, harness: "claude-code", model: "opus", task: "", role: "member",
    for: "dion", autonomous: false, trusts: [], capabilities: [], project: "ai-agent-bus",
    branch: "main", pr: null, ctx: null, limits: null, version: "0.103.0",
    openAsks: 0, asksForOperator: 0, helloAt: null, lastPostAt: null, background: null, helloPostId: "",
    tasks: [], ...extra,
  }
}

const shown = (c: AgentCard) => renderToStaticMarkup(
  <Detail api={mockApi()} card={c} ask={null} asks={[]} onClose={() => {}} onFail={() => {}} />)

describe("the drawer's on-the-bus-since time (#367, RT-6.43)", () => {
  it("says n/a when the presence states no bus start, never a made-up time", () => {
    const html = shown(card())
    expect(html).toContain("on the bus for n/a")
    expect(html).toContain("<dt>On the bus since</dt><dd>n/a</dd>")
  })

  it("shows the stated bus start", () => {
    const html = shown(card({ helloAt: Date.now() - 3 * 3600 * 1000 }))
    expect(html).toContain("on the bus for 3 h")
    expect(html).toMatch(/<dt>On the bus since<\/dt><dd>[^<]+ · 3 h ago<\/dd>/)
  })
})
