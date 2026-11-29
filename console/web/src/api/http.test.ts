import { afterEach, describe, expect, it, vi } from "vitest"
import type { ConnState } from "./types"
import { httpApi } from "./http"

// A stand-in for the browser's EventSource: the test opens, fails and closes it.
class FakeSource {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSED = 2
  static last: FakeSource | null = null
  readyState = FakeSource.CONNECTING
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  constructor(readonly url: string) { FakeSource.last = this }
  close() { this.readyState = FakeSource.CLOSED }
}

function watch(): { states: ConnState[]; source: FakeSource } {
  vi.stubGlobal("EventSource", FakeSource)
  const states: ConnState[] = []
  httpApi("/").watchFleet(() => {}, (s) => { states.push(s) })
  return { states, source: FakeSource.last! }
}

afterEach(() => { vi.unstubAllGlobals() })

describe("the flock stream's state (#367)", () => {
  it("is an error only when the browser gave the stream up", () => {
    const { states, source } = watch()
    expect(source.url).toBe("/v1/fleet")
    // a 429 (four streams per session) or any answer that is no stream: CLOSED
    source.readyState = FakeSource.CLOSED
    source.onerror!()
    expect(states).toEqual(["error"])
  })

  it("is connecting while the browser tries again before the first open, never an error", () => {
    const { states, source } = watch()
    source.onerror!()  // readyState stays CONNECTING: the browser retries by itself
    source.readyState = FakeSource.OPEN
    source.onopen!()
    expect(states).toEqual(["connecting", "live"])
  })

  it("is reconnecting after it was live", () => {
    const { states, source } = watch()
    source.onopen!()
    source.readyState = FakeSource.CONNECTING
    source.onerror!()
    expect(states).toEqual(["live", "reconnecting"])
  })
})
