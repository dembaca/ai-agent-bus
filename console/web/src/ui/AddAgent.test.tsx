import type { ReactElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { afterEach, describe, expect, it, vi } from "vitest"
import type { AgentCard, HomesAnswer, Operator } from "../api/types"
import { AddAgent, Checks, TabBody, WaitingLine, copyText, homeChoices, urlWithoutOwner, waitingFor, type Choice } from "./AddAgent"

const NOOP = () => {}
const JOIN = {
  url: "https://c.example/join?owner=ann", record: "_choirbus.c.example",
  commands: ["uvx choirbus@0.116.0 join 'https://c.example/join?owner=ann'", "second"],
  base: "https://c.example", owner: "ann",
}
const me = (join: Partial<typeof JOIN> & { release?: string | null; marketplace?: string | null; marketplace_name?: string } | null = {
  release: "v0.116.0", marketplace: "https://c.example/marketplace.json" }): Operator => ({
  username: "ann", displayName: "ann", groups: [], build: { version: null, revision: null },
  join: join === null ? null : { ...JOIN, ...join },
})
const homes = (): HomesAnswer => ({
  owned: [{ name: "alpha", owner: "u", public: false }, { name: "gone", owner: "u", public: false, retired: true },
    { name: "nojoin", owner: "u", public: false }],
  offered: [], names: {}, join: {
    alpha: { url: "https://c.example/join?home=alpha&owner=ann", record: null, commands: ["alpha-cmd"] },
    gone: { url: "https://c.example/join?home=gone", record: null, commands: [] },
  },
} as unknown as HomesAnswer)
const card = (over: Partial<AgentCard> = {}): AgentCard =>
  ({ name: "a1", displayName: "bot-a1", home: "alpha", state: "idle", for: "ann", ...over }) as AgentCard
const html = (el: ReactElement) => renderToStaticMarkup(el)
const drawer = (o: { me?: Operator; homes?: HomesAnswer | null; cards?: AgentCard[]; home?: string } = {}) =>
  html(<AddAgent me={o.me ?? me()} homes={o.homes === undefined ? homes() : o.homes} cards={o.cards} home={o.home} onClose={NOOP} />)
const choice = (over: Partial<Choice> = {}): Choice =>
  ({ key: "alpha", label: "alpha", channel: "alpha", entry: { url: "u", record: null, commands: [] }, ...over })

describe("the home choices", () => {
  it("lists the default home and own homes with a join, not retired ones", () => {
    expect(homeChoices(me(), homes()).map((c) => c.label)).toEqual(["the default home", "alpha"])
    expect(homeChoices(me(null), homes()).map((c) => c.label)).toEqual(["alpha"])
    expect(homeChoices(me(), null).map((c) => c.label)).toEqual(["the default home"])
  })
  it("says so when there is none", () => {
    const out = drawer({ me: me(null), homes: null })
    expect(out).toContain("No home to add agents to yet: make one on the Homes page.")
    expect(out).not.toContain("Where")
  })
  it("the preselected home gives the URL and the commands", () => {
    const d = drawer({ home: "" })
    expect(d).toContain("https://c.example/join?owner=ann")
    expect(d).toContain("uvx choirbus@0.116.0 join")
    expect(d).toContain("<option value=\"\" selected=\"\">the default home</option>")
    const a = drawer({ home: "alpha" })
    expect(a).toContain("https://c.example/join?home=alpha&amp;owner=ann")
    expect(a).toContain("alpha-cmd")
    expect(a).toContain("Waiting for your agent in alpha")
  })
})

describe("the drawer", () => {
  it("is a dialog with owner, lede, tabs and the later harnesses", () => {
    const d = drawer()
    expect(d).toContain('role="dialog"')
    expect(d).toContain('aria-label="Add an agent"')
    expect(d).toContain("An agent on your machine joins a home on this console and works for you.")
    expect(d).toContain("ann (you)")
    expect(d).toContain("Not a secret.")
    for (const t of ["Claude Code", "OpenCode", ">pi<", "Cloud agent"]) expect(d).toContain(t)
    expect(d).toContain('role="tab" aria-selected="true"')
    expect(d).toContain("Codex, Cursor: later")
    expect(d).toContain('aria-label="Close"')
    expect(d).toContain("Joining, step by step for every harness →")
  })
  it("folds the quick try and the checks", () => {
    const d = drawer()
    expect(d).toMatch(/<details[^>]*><summary>Quick try without step 2<\/summary>/)
    expect(d).toContain("CB_JOIN_URL=&#x27;https://c.example/join?owner=ann&#x27; claude")
    expect(d).toMatch(/<details[^>]*><summary>Check before you trust/)
    expect(d).toContain("Less safe")
  })
  it("never shows a fingerprint", () => {
    for (const d of [drawer(), drawer({ me: me({ release: null, marketplace: null }) })]) {
      expect(d).not.toMatch(/[0-9a-f]{64}/)
      expect(d).not.toMatch(/sha256:/)
    }
  })
})

describe("the tabs", () => {
  const body = (tab: "claude" | "opencode" | "pi" | "cloud", who: Operator = me()) =>
    html(<TabBody tab={tab} me={who} entry={who.join ?? JOIN} />)
  it("Claude Code: the marketplace and the pinned release, or the repository", () => {
    const withMp = body("claude")
    expect(withMp).toContain("/plugin marketplace add https://c.example/marketplace.json")
    expect(withMp).toContain("/plugin install choirbus@choirbus")
    expect(withMp).toContain("the release it pinned and verified: v0.116.0.")
    expect(withMp).toContain("uvx choirbus@0.116.0 join")
    expect(withMp).not.toContain(">second<")
    expect(withMp).toContain("not in Claude Code and not in a sandbox")
    expect(withMp).toContain("<code>claude</code>")
    const without = body("claude", me({ release: null, marketplace: null }))
    expect(without).toContain("/plugin marketplace add dembaca/choirbus")
    expect(without).toContain("serves no marketplace")
    expect(without).not.toContain("pinned and verified")
  })
  it("OpenCode", () => {
    const o = body("opencode")
    expect(o).toContain("opencode plugin add @choirbus/opencode@0.116.0")
    expect(o).toContain("The version this console pinned, published from the signed tag.")
    expect(o).toContain("not in OpenCode")
    expect(o).toContain("<code>opencode</code>")
    expect(o).toContain("opencode run")
    const unpinned = body("opencode", me({ release: null }))
    expect(unpinned).toContain("opencode plugin add @choirbus/opencode<")
    expect(unpinned).toContain("This console pins no verified release")
  })
  it("pi: the version from the release, or the word", () => {
    expect(body("pi")).toContain("npm install --prefix ~/.pi/agent/choirbus @choirbus/pi@0.116.0")
    expect(body("pi", me({ release: null }))).toContain("@choirbus/pi@&lt;version&gt;")
    expect(body("pi")).toContain("not in pi")
    expect(body("pi")).toContain("<code>pi</code>")
  })
  it("Cloud agent: four lines, the URL without its owner", () => {
    const c = body("cloud")
    expect(c).toContain("CB_JOIN_URL=https://c.example/join\nCB_RESPONSIBLE_HUMAN=ann\nCB_TRUSTED_HUMANS=ann\n"
      + "CB_SETTINGS_FINGERPRINT=&lt;from your operator, only where they publish no TXT record&gt;")
    expect(c).toContain("No terminal on the host")
    expect(urlWithoutOwner("https://c/join?home=a&owner=b")).toBe("https://c/join?home=a")
    expect(urlWithoutOwner("https://c/join?owner=b&home=a")).toBe("https://c/join?home=a")
  })
})

describe("the checks", () => {
  it("five items; the release and record only when there are some", () => {
    const full = html(<Checks me={me()} entry={JOIN} />)
    expect(full.match(/<li>/g)?.length).toBe(5)
    expect(full).toContain("git verify-tag v0.116.0")
    expect(full).toContain("DNS record _choirbus.c.example")
    expect(full).toContain("Logged in as ann")
    const bare = html(<Checks me={me({ release: null })} entry={{ ...JOIN, record: null }} />)
    expect(bare).toContain("pins no verified release")
    expect(bare).toContain("has no DNS name for a record")
  })
})

describe("waiting for the agent", () => {
  const seen = new Set(["old"])
  it("turns green only for a new, live card of this person in that home", () => {
    const w = (cards: AgentCard[]) => waitingFor(cards, "ann", choice(), seen)
    expect(w([])).toEqual({ live: true, agent: null })
    expect(w([card()])).toEqual({ live: true, agent: "bot-a1" })
    expect(w([card({ home: "~alpha" })])).toEqual({ live: true, agent: "bot-a1" })
    expect(w([card({ name: "old" })]).live && (w([card({ name: "old" })]) as { agent: string | null }).agent).toBeNull()
    expect((w([card({ for: "bob" })]) as { agent: string | null }).agent).toBeNull()
    expect((w([card({ state: "offline" })]) as { agent: string | null }).agent).toBeNull()
    expect((w([card({ home: "beta" })]) as { agent: string | null }).agent).toBeNull()
  })
  it("has no live state without cards or for the default home", () => {
    expect(waitingFor(undefined, "ann", choice(), seen)).toEqual({ live: false })
    expect(waitingFor([card()], "ann", choice({ channel: null }), seen)).toEqual({ live: false })
    expect(html(<WaitingLine label="x" waiting={{ live: false }} />)).toContain("shows on the Agents page")
  })
  it("says it in green", () => {
    const ok = html(<WaitingLine label="alpha" waiting={{ live: true, agent: "bot-a1" }} />)
    expect(ok).toContain("addagent__waiting--ok")
    expect(ok).toContain("Your agent bot-a1 is here.")
    expect(html(<WaitingLine label="alpha" waiting={{ live: true, agent: null }} />))
      .toContain("this turns green when it says HELLO.")
    expect(drawer({ home: "alpha", cards: [card({ name: "old" })] })).not.toContain("is here")
  })
})

describe("Copy", () => {
  afterEach(() => { vi.unstubAllGlobals() })
  it("writes to navigator.clipboard and then calls done", async () => {
    const writeText = vi.fn(() => Promise.resolve())
    vi.stubGlobal("navigator", { clipboard: { writeText } })
    const done = vi.fn()
    copyText("hello", done)
    await Promise.resolve()
    await Promise.resolve()
    expect(writeText).toHaveBeenCalledWith("hello")
    expect(done).toHaveBeenCalled()
  })
  it("survives a missing clipboard", () => {
    vi.stubGlobal("navigator", {})
    expect(() => { copyText("x", NOOP) }).not.toThrow()
  })
  it("the buttons are there", () => {
    expect(drawer()).toContain(">Copy<")
  })
})


describe("#801's read", () => {
  const body = (tab: "claude" | "opencode" | "pi" | "cloud", who: Operator = me()) =>
    html(<TabBody tab={tab} me={who} entry={who.join ?? JOIN} />)
  it("installs from this console's marketplace by its own name, and the repo's as choirbus", () => {
    const named = body("claude", me({ release: "v0.116.0", marketplace: "https://c.example/marketplace.json", marketplace_name: "team-bus" }))
    expect(named).toContain("/plugin install choirbus@team-bus")
    expect(body("claude", me({ release: null, marketplace: null, marketplace_name: "team-bus" }))).toContain("/plugin install choirbus@choirbus")
  })
  it("pi links the extension after the install", () => {
    expect(body("pi")).toContain("ln -s ~/.pi/agent/choirbus/node_modules/@choirbus/pi/choirbus.ts ~/.pi/agent/extensions/choirbus.ts")
  })
  it("says so when the homes could not be read", () => {
    const d = renderToStaticMarkup(<AddAgent me={me()} homes={null} homesFailed home="" onClose={NOOP} />)
    expect(d).toContain("Your own homes could not be read just now")
  })
})
