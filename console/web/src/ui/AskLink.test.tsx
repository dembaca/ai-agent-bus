import type { ReactElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"
import { mockApi, mockGroups } from "../api/mock"
import type { AgentCard, Ask } from "../api/types"
import { askPlace, focusOf, placeOfSearch, searchOf } from "../nav"
import { AskLink } from "./AskLink"
import { Asks, focusedAsk } from "./Asks"
import { Detail } from "./Detail"
import { Glance } from "./Glance"

// #669: a click on an ask, in the panel's "Needs you" or in an agent's drawer,
// opens the Asks page with that ask unfolded; an ask not in view gets a note.

const ask: Ask = {
  id: "n1:web-app:2105", by: "agent-a", displayName: "agent-a", home: "web-app", kind: "approval",
  human: "dion", need: "Turn plan B piece 6 on?", at: Date.now() - 60_000, end: "open", forMe: true,
  mayAnswer: true, agentGone: false, threadId: "n1:web-app:2105", answers: [], chosen: null,
}
const other: Ask = { ...ask, id: "a2", need: "Ship it?", threadId: "a2", forMe: false }
const HREF = "?view=asks&amp;agent=agent-a&amp;ask=n1%3Aweb-app%3A2105"

function card(extra: Partial<AgentCard> = {}): AgentCard {
  return {
    name: "agent-a", displayName: "agent-a", statedName: "", nameShared: false, home: "~web-app", guests: [],
    state: "waiting", crown: false, harness: "claude-code", model: "opus", task: "", role: "member",
    for: "dion", autonomous: false, trusts: [], capabilities: [], project: "ai-agent-bus",
    branch: "main", pr: null, ctx: null, limits: null, version: "0.112.0",
    openAsks: 1, asksForOperator: 1, helloAt: null, lastPostAt: null, background: null, helloPostId: "",
    tasks: [], ...extra,
  }
}

/** A click as the browser hands it; `button` 0 is the main one. */
function click(extra: Partial<{ button: number; metaKey: boolean; ctrlKey: boolean }> = {}) {
  return { button: 0, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false,
    preventDefault: vi.fn(), stopPropagation: vi.fn(), ...extra }
}

describe("an ask's place on the Asks page (#669)", () => {
  it("names the Asks view, the asker and the ask, and reads back the same", () => {
    const place = askPlace(ask)
    expect(place).toEqual({ view: "asks", ask: ask.id, agent: "agent-a" })
    expect(placeOfSearch(searchOf(place))).toEqual(place)
    expect(focusOf(place)).toEqual({ id: ask.id, by: "agent-a" })
  })

  it("is no focus on another view, nor on the Asks view without an ask", () => {
    expect(focusOf({ view: "agents", ask: ask.id, agent: "agent-a" })).toBeNull()
    expect(focusOf({ view: "asks" })).toBeNull()
    expect(focusOf({ view: "asks", ask: ask.id })).toEqual({ id: ask.id })
  })

  it("finds the ask by id and asker, by id alone without an asker, else none", () => {
    const twin = { ...ask, by: "agent-b" }
    expect(focusedAsk([twin, ask], { id: ask.id, by: "agent-a" })).toBe(ask)
    expect(focusedAsk([twin, ask], { id: ask.id })).toBe(twin)
    expect(focusedAsk([ask], { id: "gone" })).toBeNull()
    expect(focusedAsk([ask], null)).toBeNull()
  })
})

describe("the ask link (#669)", () => {
  const link = (onShow?: (a: Pick<Ask, "id" | "by">) => void) =>
    AskLink({ ask, onShow, children: "x" }) as ReactElement<{ href: string; onClick: (e: unknown) => void }>

  it("carries the ask's address, so a new tab opens it too", () => {
    expect(link().props.href).toBe(searchOf(askPlace(ask)))
  })

  it("moves within the page on a plain click", () => {
    const onShow = vi.fn()
    const e = click()
    link(onShow).props.onClick(e)
    expect(onShow).toHaveBeenCalledWith(ask)
    expect(e.preventDefault).toHaveBeenCalled()
    expect(e.stopPropagation).toHaveBeenCalled()  // the agent row under it does not open
  })

  it("leaves a modified or middle click to the browser", () => {
    const onShow = vi.fn()
    for (const e of [click({ metaKey: true }), click({ ctrlKey: true }), click({ button: 1 })]) {
      link(onShow).props.onClick(e)
      expect(e.preventDefault).not.toHaveBeenCalled()
    }
    expect(onShow).not.toHaveBeenCalled()
  })
})

describe("a click on an ask leads to the Asks page (#669)", () => {
  it("in the panel's Needs you", async () => {
    const api = mockApi()
    const cards = [card()]
    const answer = mockGroups(cards, [ask], await api.agentStats(), "home", "mine")
    const html = renderToStaticMarkup(<Glance answer={answer} asks={[ask]} cards={cards} folded={false}
      onFold={() => {}} onShowAsk={() => {}} />)
    const needs = html.slice(html.indexOf('aria-label="Needs you"'))
    expect(needs).toContain(`<a class="glance__need" href="${HREF}"`)
  })

  it("in the agent's drawer, its open asks", () => {
    const html = renderToStaticMarkup(<Detail api={mockApi()} card={card()} ask={null} asks={[ask]}
      onClose={() => {}} onFail={() => {}} onShowAsk={() => {}} />)
    const side = html.slice(html.indexOf('aria-label="Waiting on you"'))
    expect(side).toContain(`<a class="detail__ask-link" href="${HREF}"`)
    expect(side).toContain("Turn plan B piece 6 on?</a>")
  })

  it("in the drawer of an ask whose agent is gone", () => {
    const html = renderToStaticMarkup(<Detail api={mockApi()} card={null} ask={ask} asks={[ask]}
      onClose={() => {}} onFail={() => {}} />)
    expect(html).toContain(`<a class="detail__ask-open" href="${HREF}"`)
  })
})

describe("the Asks page opened on one ask (#669)", () => {
  const page = (focus: { id: string; by?: string } | null, loaded = true) => renderToStaticMarkup(
    <Asks api={mockApi()} asks={[other, ask]} onThread={() => {}} focus={focus} loaded={loaded} />)

  it("unfolds and marks that ask alone", () => {
    const html = page({ id: ask.id, by: "agent-a" })
    // the ask rows only: the group heads (#800) are open too
    expect(html.match(/class="asks__row" role="button" tabindex="0" aria-expanded="true"/g)).toHaveLength(1)
    expect(html.match(/asks__item--focus/g)).toHaveLength(1)
    const focused = html.slice(html.indexOf("asks__item--focus"))
    expect(focused.slice(0, focused.indexOf("</li>"))).toContain("Turn plan B piece 6 on?")
    expect(focused).toContain("Chat with agent")
    expect(html).not.toContain("asks__missing")
  })

  it("says so when the ask is not in view, and offers all asks", () => {
    const html = page({ id: "gone", by: "agent-a" })
    expect(html).toContain('class="asks__missing" role="status"')
    expect(html).toContain("not in your view")
    expect(html).toContain("Show all asks")
    expect(html).not.toMatch(/class="asks__row"[^>]*aria-expanded="true"/)
  })

  it("waits for the first read before it says so", () => {
    expect(page({ id: "gone" }, false)).not.toContain("asks__missing")
  })

  it("without a link shows every ask folded", () => {
    const html = page(null)
    expect(html).not.toMatch(/class="asks__row"[^>]*aria-expanded="true"/)
    expect(html).not.toContain("asks__missing")
  })
})
