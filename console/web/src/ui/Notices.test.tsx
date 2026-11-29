import { afterEach, describe, expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import type { TheftNotice } from "../api/types"
import { dismiss, dismissed, noticeText, Notices } from "./Notices"

// RT-6.34, the ADR-015 addition "the theft notice in the console": the entry on the Asks page,
// a dismiss kept in this browser only, "expired, unconfirmed" after the record's end.

const NOW = 1_764_061_800_000
const base: TheftNotice = {
  id: "0123456789abcdef", agent: "agent-b", kind: "session", verdict: "copied",
  at: NOW - 3_600_000, exp: NOW + 20 * 3_600_000, end: "live",
}

class MemoryStorage {
  private m = new Map<string, string>()
  getItem(k: string) { return this.m.get(k) ?? null }
  setItem(k: string, v: string) { this.m.set(k, v) }
  removeItem(k: string) { this.m.delete(k) }
  clear() { this.m.clear() }
}

const g = globalThis as unknown as { window?: { localStorage: unknown } }
afterEach(() => { delete g.window })

describe("the theft notice (RT-6.34)", () => {
  it("names the agent, what was copied and its age, never a session id", () => {
    g.window = { localStorage: new MemoryStorage() }
    const html = renderToStaticMarkup(<Notices notices={[base]} nowMs={NOW} />)
    expect(html).toContain("Your login key was copied: agent-b")
    expect(html).toContain("Keycloak session")
    expect(html).toContain("1 h")
    expect(html).toContain("dismiss")
    expect(html).not.toContain("expired")
    expect(noticeText({ ...base, kind: "host_key" })).toContain("Rotate the host key")
    expect(noticeText({ ...base, verdict: "moved" })).toContain("Nothing is refused")
  })

  it("says expired, unconfirmed after the record's end", () => {
    g.window = { localStorage: new MemoryStorage() }
    const html = renderToStaticMarkup(<Notices notices={[{ ...base, end: "expired" }]} nowMs={NOW} />)
    expect(html).toContain("expired, unconfirmed")
    const late = renderToStaticMarkup(<Notices notices={[base]} nowMs={base.exp + 1} />)
    expect(late).toContain("expired, unconfirmed")
  })

  it("keeps a dismiss in this browser's storage, by the notice's id", () => {
    const store = new MemoryStorage()
    g.window = { localStorage: store }
    expect(dismissed(base.id)).toBe(false)
    dismiss(base.id)
    expect(store.getItem(`choirbus.console.notice.${base.id}`)).toBe("1")
    expect(renderToStaticMarkup(<Notices notices={[base]} nowMs={NOW} />)).toBe("")
    const other = { ...base, id: "fedcba9876543210" }
    expect(renderToStaticMarkup(<Notices notices={[other]} nowMs={NOW} />)).toContain("agent-b")
  })

  it("works without storage: shown, a dismiss is not kept", () => {
    g.window = { get localStorage(): unknown { throw new Error("blocked") } }
    expect(dismissed(base.id)).toBe(false)
    dismiss(base.id)
    expect(renderToStaticMarkup(<Notices notices={[base]} nowMs={NOW} />)).toContain("agent-b")
  })
})
