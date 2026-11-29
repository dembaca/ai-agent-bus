import { afterEach, describe, expect, it, vi } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import type { TheftNotice } from "../api/types"
import { httpApi } from "../api/http"
import { noticeText, Notices } from "./Notices"

// RT-6.34, the ADR-015 addition of 2026-11-29 "a theft notice stays until its owner confirms
// it": the entry on the Asks page with its "Seen" button; a copied one stays unconfirmed past the
// old 24 h + 24 h, a moved one goes after its day; nothing is kept in the browser.

const NOW = 1_764_061_800_000
const HOUR = 3_600_000
const base: TheftNotice = {
  id: "k3x9q2m4n5p6r7s8", agent: "agent-b", kind: "session", verdict: "copied",
  at: NOW - HOUR, exp: NOW - HOUR + 30 * 24 * HOUR, state: "unconfirmed",
}
const noSeen = () => Promise.resolve()

afterEach(() => { vi.unstubAllGlobals() })

describe("the theft notice (RT-6.34)", () => {
  it("names the agent, what was copied and its age, with Seen, never a session id", () => {
    const html = renderToStaticMarkup(<Notices notices={[base]} onSeen={noSeen} nowMs={NOW} />)
    expect(html).toContain("Your login key was copied: agent-b")
    expect(html).toContain("Keycloak session")
    expect(html).toContain("1 h")
    expect(html).toContain(">Seen</button>")
    expect(html).toContain("unconfirmed")
    expect(html).not.toContain("dismiss")
    expect(html).not.toContain("expired")
    expect(noticeText({ ...base, kind: "host_key" })).toContain("Rotate the host key")
    expect(noticeText({ ...base, verdict: "moved" })).toContain("Nothing is refused")
  })

  it("keeps an unconfirmed copied notice past the old 24 h + 24 h", () => {
    const later = renderToStaticMarkup(<Notices notices={[base]} onSeen={noSeen} nowMs={NOW + 49 * HOUR} />)
    expect(later).toContain("unconfirmed")
    expect(later).toContain(">Seen</button>")
    expect(renderToStaticMarkup(<Notices notices={[base]} onSeen={noSeen} nowMs={base.exp + 1} />)).toBe("")
  })

  it("shows a moved notice as a report of a day", () => {
    const moved: TheftNotice = { ...base, verdict: "moved", exp: base.at + 24 * HOUR }
    const html = renderToStaticMarkup(<Notices notices={[moved]} onSeen={noSeen} nowMs={NOW} />)
    expect(html).toContain("until ")
    expect(html).not.toContain("unconfirmed")
    expect(renderToStaticMarkup(<Notices notices={[moved]} onSeen={noSeen} nowMs={moved.exp} />)).toBe("")
  })

  it("keeps nothing in the browser", () => {
    const touched: string[] = []
    vi.stubGlobal("window", { get localStorage(): unknown { touched.push("localStorage"); throw new Error("no") } })
    renderToStaticMarkup(<Notices notices={[base]} onSeen={noSeen} nowMs={NOW} />)
    expect(touched).toEqual([])
  })

  it("sends Seen as a same-origin POST with the key alone", async () => {
    const calls: [string, RequestInit | undefined][] = []
    const answer = (status: number, state: string) => new Response(JSON.stringify({ state }), { status })
    const replies = [answer(200, "confirmed"), answer(202, "sent"), answer(404, "unknown")]
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      calls.push([url, init])
      return Promise.resolve(replies.shift())
    })
    const api = httpApi("")
    expect(await api.confirmNotice(base.id)).toBe("confirmed")
    expect(await api.confirmNotice(base.id)).toBe("sent")
    await expect(api.confirmNotice("zzzzzzzzzzzzzzzz")).rejects.toThrow("no longer open")
    expect(calls[0]).toEqual([`/v1/notices/confirm?id=${base.id}`, { method: "POST", credentials: "same-origin" }])
  })
})
