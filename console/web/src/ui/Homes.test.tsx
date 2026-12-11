import { isValidElement, type ReactElement, type ReactNode } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import type { AgentCard, HomeAct, HomeRecord } from "../api/types"
import { VIEW_LABEL, TopBar } from "./TopBar"
import { asPlace, placeOfSearch } from "../nav"
import { AddAgents, AdminLater, ADMIN_TEXT, agentCounts, agentsText, AgentsSection, AGENTS_BIND_TEXT, countText, CreateForm, Homes,
  HomeActions, HomeRow, Inbox, NO_RECORD_TEXT, OFF_TEXT, PurposeSetting, RETIRE_TEXT, RUN_TEXT, personName, Tabs, YourHomes } from "./Homes"
import { mockApi } from "../api/mock"

type Props = { children?: ReactNode; [k: string]: unknown }

/** Every host element of a tree of hook-free components, the components called. */
function hostElements(node: ReactNode, out: ReactElement<Props>[] = []): ReactElement<Props>[] {
  if (Array.isArray(node)) { node.forEach((n) => hostElements(n as ReactNode, out)); return out }
  if (!isValidElement(node)) return out
  const el = node as ReactElement<Props>
  if (typeof el.type === "function") {
    return hostElements((el.type as (p: Props) => ReactNode)(el.props), out)
  }
  out.push(el)
  return hostElements(el.props.children, out)
}

function button(tree: ReactNode, label: string): ReactElement<Props> {
  const found = hostElements(tree).find((e) => e.type === "button" && e.props["aria-label"] === label)
  if (!found) throw new Error(`no button ${label}`)
  return found
}

const names = { "u-dion-0001": "dion", "u-ann-0002": "ann" }
const home = (over: Partial<HomeRecord> = {}): HomeRecord =>
  ({ name: "alpha", owner: "u-dion-0001", public: false, members: ["u-ann-0002"],
     bindings: { mattermost: "alpha" }, ...over })
const noop = () => {}

describe("the top bar", () => {
  const bar = (homesOnly?: boolean) => renderToStaticMarkup(
    <TopBar view="homes" setView={noop} openAsks={3} forMe={1} conn="live" operator="ann"
      theme="light" onToggleTheme={noop} homesOnly={homesOnly} />)
  it("shows only Homes, no badge and no stream state for a person who is not an operator", () => {
    const html = bar(true)
    const menu = html.slice(html.indexOf('aria-label="Views"'), html.indexOf("</nav>"))
    expect(menu.match(/class="topbar__link/g)?.length).toBe(1)
    expect(menu).toContain(">Homes<")
    for (const gone of ["Agents", "Asks", "Progress", "Stats"]) expect(menu).not.toContain(`>${gone}<`)
    expect(html).not.toContain("topbar__badge")
    expect(html).not.toContain("topbar__conn")
    expect(html).toContain('aria-label="Choirbus, the homes"')
  })
  it("shows five tabs for an operator, Homes after Stats", () => {
    const html = bar()
    const menu = html.slice(html.indexOf('aria-label="Views"'), html.indexOf("</nav>"))
    expect(menu.match(/class="topbar__link/g)?.length).toBe(5)
    expect(menu.indexOf(">Stats<")).toBeLessThan(menu.indexOf(">Homes<"))
    expect(html).toContain("topbar__badge")
    expect(VIEW_LABEL.homes).toBe("Homes")
  })
})

describe("nav", () => {
  it("accepts ?view=homes", () => {
    expect(placeOfSearch("?view=homes")).toEqual({ view: "homes" })
    expect(asPlace({ view: "homes" })).toEqual({ view: "homes" })
  })
})

describe("the Homes page", () => {
  it("says when it is off", () => {
    const html = renderToStaticMarkup(<Homes api={mockApi()} me={{
      username: "ann", displayName: "ann", groups: [], build: { version: null, revision: null }, homes: false }} />)
    expect(html).toContain(OFF_TEXT.replace(/'/g, "&#x27;"))
  })

  const row = (h: HomeRecord, over: { agents?: number; open?: boolean; onAct?: (b: HomeAct) => void; ok?: boolean } = {}) =>
    <HomeRow home={h} names={names} agents={over.agents} open={over.open ?? false} onEdit={noop}
      onAct={over.onAct ?? noop} confirm={() => over.ok ?? true}><span>the forms</span></HomeRow>

  it("lists an own home as a compact row: state chip, members, the three summary cells", () => {
    const html = renderToStaticMarkup(row(home({ halt: { by: "u-ann-0002", admin: true, at: 1, why: "audit" } }), { agents: 3 }))
    expect(html).toContain("homes-chip--wait")
    expect(html).toContain("halted: audit (by an administrator)")
    expect(html).toContain("members: ann")
    expect(html).toContain("3 agents")
    expect(html).toMatch(/Chat mirror.*homes-dot--on.*Mattermost/)
    expect(html).toMatch(/Ask mode<\/span><span class="home-row__value">not set/)
    expect(html).toMatch(/Mandate<\/span><span class="home-row__value">off/)
    expect(html).toContain(">Edit<")
    expect(html).toContain(">Remove<")
    expect(html).not.toContain("the forms")
    expect(personName({}, "0123456789abcdef")).toBe("01234567…")
  })

  it("shows the summary of the agent settings and no chat channel", () => {
    const html = renderToStaticMarkup(row(home({ bindings: {}, agents: {
      ask_mode: "coordinator", mandate: { home: "ops", until: "2026-12-20", by: "dion", at: "x" } } })))
    expect(html).toContain("no chat channel")
    expect(renderToStaticMarkup(row(home({ purpose: "the shop's checkout" })))).toContain("the shop&#x27;s checkout")
    expect(html).not.toContain("homes-dot--on")
    expect(html).toContain(">coordinator<")
    expect(html).toContain(">ops until 2026-12-20<")
    expect(html).toContain("homes-chip--ok")
    expect(html).not.toContain("agent")
  })

  it("opens the forms below the row on Edit", () => {
    const html = renderToStaticMarkup(row(home(), { open: true }))
    expect(html).toContain('aria-expanded="true"')
    expect(html).toContain("home-row__edit")
    expect(html).toContain("the forms")
  })

  it("removes (retires) a home only when confirmed", () => {
    const sent: HomeAct[] = []
    ;(button(row(home(), { onAct: (b) => sent.push(b) }), "Remove alpha").props.onClick as () => void)()
    ;(button(row(home(), { onAct: (b) => sent.push(b), ok: false }), "Remove alpha").props.onClick as () => void)()
    expect(sent).toEqual([{ act: "retire", home: "alpha" }])
    expect(RETIRE_TEXT).toContain("cannot be undone")
  })

  it("shows no actions and no forms for a retired home, and the offer out", () => {
    const retired = renderToStaticMarkup(row(home({ retired: { by: "u-dion-0001", admin: false, at: 1 } }), { open: true }))
    expect(retired).toContain("homes-chip--idle")
    expect(retired).toContain(">retired<")
    expect(retired).not.toContain("<button")
    expect(retired).not.toContain("the forms")
    const offered = renderToStaticMarkup(row(home({ offer: { to: "u-ann-0002", by: "u-dion-0001", at: 1 } })))
    expect(offered).toContain("offered to ann")
  })

  it("says how many homes count against the limit", () => {
    expect(countText(3, 5)).toBe("3 of 5 · you are the owner")
    expect(countText(5, 5)).toContain("5 of 5: the limit, a retired home counts until its term ends")
    expect(countText(0, 0)).toContain("creating homes is off")
    expect(countText(undefined, undefined)).toBe("you are the owner")
  })

  it("offers New home under the limit, holds it back at the limit, and drops it while creating is off", () => {
    const card = (limit: number | undefined, held: number | undefined, newOpen = true) => renderToStaticMarkup(
      <YourHomes data={{ owned: [], offered: [], names: {}, join: {}, limit, held }} newOpen={newOpen} onNew={noop}
        form={<span>the form</span>} />)
    const under = card(5, 3)
    expect(under).toMatch(/<button[^>]*aria-expanded="true"[^>]*>New home</)
    expect(under).not.toMatch(/<button[^>]*disabled[^>]*>New home</)
    expect(under).toContain("the form")
    expect(under).toContain("You own no home yet.")
    const full = card(5, 5)
    expect(full).toMatch(/<button[^>]*disabled[^>]*>New home</)
    expect(full).not.toContain("the form")
    const off = card(0, 0)
    expect(off).not.toContain("New home")
    expect(off).not.toContain("the form")
    const older = card(undefined, undefined, false)
    expect(older).toContain(">New home<")
    expect(older).toContain("you are the owner")
    expect(renderToStaticMarkup(<YourHomes data={null} newOpen={false} onNew={noop} form={null} />)).toContain("Loading…")
  })

  it("counts a home's live agents from the cards, offline ones left out; nothing without cards", () => {
    const card = (home: string, state: AgentCard["state"]) => ({ home, state }) as AgentCard
    // the server's cards carry the bare channel (fleet.home_of); the mock writes "~": both count
    const count = agentCounts([card("alpha", "working"), card("alpha", "offline"), card("~alpha", "idle"), card("beta", "waiting")])!
    expect([count("alpha"), count("beta"), count("gamma"), count("~beta")]).toEqual([2, 1, 0, 1])
    expect(agentCounts(undefined)).toBeUndefined()
    expect([agentsText(0), agentsText(1), agentsText(4), agentsText(undefined)]).toEqual(["no agent yet", "1 agent", "4 agents", null])
  })

  it("has the Yours and Administration tabs, Administration saying it comes later", () => {
    const picked: string[] = []
    const tabs = <Tabs tab="yours" onTab={(t) => picked.push(t)} />
    const html = renderToStaticMarkup(tabs)
    expect(html).toContain('role="tablist"')
    expect(html).toMatch(/aria-selected="true"[^>]*>Yours</)
    const admin = hostElements(tabs).find((e) => e.type === "button" && e.props.children === "Administration")!
    ;(admin.props.onClick as () => void)()
    expect(picked).toEqual(["administration"])
    const later = renderToStaticMarkup(<AdminLater />)
    expect(later).toContain(">later<")
    expect(later).toContain(ADMIN_TEXT.replace(/'/g, "&#x27;"))
  })

  it("shows the inbox with who offers and the owner", () => {
    const html = renderToStaticMarkup(
      <Inbox offered={[home({ name: "beta", offer: { to: "u-ann-0002", by: "u-dion-0001", at: 1 } })]}
        names={names} onAct={noop} />)
    expect(html).toContain("Offered to you")
    expect(html).toContain("offered by dion")
    expect(html).toContain("owner dion")
    expect(html).toContain(">Accept<")
    expect(html).toContain(">Decline<")
  })

  it("shows Add agents with the commands and never a fingerprint", () => {
    const withRecord = renderToStaticMarkup(
      <AddAgents title="Add agents to alpha"
        join={{ url: "https://c.example/join?owner=dion", record: "_choirbus.c.example", commands: ["curl -fsS x | sh"] }} />)
    expect(withRecord).toContain("https://c.example/join?owner=dion")
    expect(withRecord).toContain("curl -fsS x | sh")
    expect(withRecord).toContain(RUN_TEXT)
    expect(withRecord).toContain("publishes in DNS at _choirbus.c.example.")
    expect(withRecord).toContain(">Copy<")
    const without = renderToStaticMarkup(
      <AddAgents title="t" join={{ url: "https://c.example/join", record: null, commands: [] }} />)
    expect(without).toContain(NO_RECORD_TEXT)
    for (const html of [withRecord, without]) expect(html).not.toMatch(/sha256:|[0-9a-f]{32}/)
  })
})

describe("Add agent on the Homes page", () => {
  it("has no join URL cards, but the buttons call onAddAgent with the home", () => {
    const me = { username: "ann", displayName: "ann", groups: [], build: { version: null, revision: null },
      join: { url: "https://c.example/join?owner=ann", record: null, commands: ["x"], base: "b", owner: "ann" } }
    const calls: string[] = []
    const page = renderToStaticMarkup(<Homes api={mockApi()} me={me} onAddAgent={(h) => calls.push(h)} />)
    expect(page).not.toContain("Add agents to")
    expect(page).not.toContain("https://c.example/join")
    expect(page).toContain('aria-label="Add agent"')
    const tree = <HomeRow home={home()} names={names} open={false} onEdit={noop} onAct={noop} confirm={() => true}
      onAddAgent={(h) => calls.push(h)} />
    ;(button(tree, "Add agent to alpha").props.onClick as () => void)()
    expect(calls).toEqual(["alpha"])
  })
})

describe("what the buttons post", () => {
  const run = (h: HomeRecord, draft = { members: "ann, bob  cy", why: " too loud ", to: " bob " }) => {
    const sent: HomeAct[] = []
    const tree = <HomeActions home={h} draft={draft} setDraft={noop} onAct={(b) => sent.push(b)} />
    return { sent, click: (label: string) => { (button(tree, label).props.onClick as () => void)() } }
  }

  it("adds and removes members by username", () => {
    const r = run(home())
    r.click("Add members to alpha"); r.click("Remove members from alpha")
    expect(r.sent).toEqual([
      { act: "members", home: "alpha", add_names: ["ann", "bob", "cy"] },
      { act: "members", home: "alpha", remove_names: ["ann", "bob", "cy"] },
    ])
  })
  it("halts with the reason and hands over; retiring is the row's Remove", () => {
    const r = run(home())
    r.click("Halt alpha"); r.click("Hand alpha over")
    expect(r.sent).toEqual([
      { act: "halt", home: "alpha", why: "too loud" },
      { act: "handover", home: "alpha", to: "bob" },
    ])
    expect(() => r.click("Retire alpha")).toThrow()
    const bare = run(home(), { members: "", why: "", to: "" })
    bare.click("Halt alpha")
    expect(bare.sent).toEqual([{ act: "halt", home: "alpha" }])
  })
  it("lifts a halt of the owner's own, not an administrator's, and withdraws an offer", () => {
    const own = run(home({ halt: { by: "u-dion-0001", admin: false, at: 1 } }))
    own.click("Lift the halt of alpha")
    expect(own.sent).toEqual([{ act: "lift", home: "alpha" }])
    const admin = run(home({ halt: { by: "u-ann-0002", admin: true, at: 1 } }))
    expect(() => admin.click("Lift the halt of alpha")).toThrow()
    const out = run(home({ offer: { to: "u-ann-0002", by: "u-dion-0001", at: 1 } }))
    out.click("Withdraw the offer of alpha")
    expect(out.sent).toEqual([{ act: "withdraw", home: "alpha" }])
  })
  it("accepts and declines an offered home", () => {
    const sent: HomeAct[] = []
    const tree = <Inbox offered={[home({ name: "beta" })]} names={names} onAct={(b) => sent.push(b)} />
    ;(button(tree, "Accept beta").props.onClick as () => void)()
    ;(button(tree, "Decline beta").props.onClick as () => void)()
    expect(sent).toEqual([{ act: "accept", home: "beta" }, { act: "decline", home: "beta" }])
  })
  it("creates a home with or without Mattermost and a purpose, only for a valid name and purpose", () => {
    const sent: HomeAct[] = []
    const submit = (name: string, mattermost: boolean, purpose = "") => {
      const tree = <CreateForm name={name} purpose={purpose} mattermost={mattermost} onName={noop} onMattermost={noop}
        onAct={(b) => sent.push(b)} />
      const form = hostElements(tree).find((e) => e.type === "form")!
      ;(form.props.onSubmit as (e: { preventDefault: () => void }) => void)({ preventDefault: noop })
    }
    submit("alpha", false); submit("alpha", true); submit("Bad Name", false)
    submit("alpha", true, "  the lab's notes "); submit("alpha", false, "   "); submit("alpha", false, "two\nlines")
    submit("alpha", false, "x".repeat(201))
    expect(sent).toEqual([
      { act: "create", name: "alpha" },
      { act: "create", name: "alpha", bridges: ["mattermost"] },
      { act: "create", name: "alpha", purpose: "the lab's notes", bridges: ["mattermost"] },
      { act: "create", name: "alpha" },
    ])
  })
  it("sets and clears what a home is for, behind Edit", () => {
    const run = (h: HomeRecord, purpose?: string) => {
      const sent: HomeAct[] = []
      const tree = <PurposeSetting home={h} draft={{ members: "", why: "", to: "", purpose }} setDraft={noop}
        onAct={(b) => sent.push(b)} />
      const save = button(tree, "Save what alpha is for")
      return { sent, save, click: () => { (save.props.onClick as () => void)() } }
    }
    const typed = run(home(), "  checkout  ")
    typed.click()
    expect(typed.sent).toEqual([{ act: "purpose", home: "alpha", purpose: "checkout" }])
    const cleared = run(home({ purpose: "old" }), "")
    cleared.click()
    expect(cleared.sent).toEqual([{ act: "purpose", home: "alpha", purpose: "" }])
    expect(run(home({ purpose: "same" })).save.props.disabled).toBe(true)
    expect(run(home(), "a\tb").save.props.disabled).toBe(true)
    // the same rule as the login service and the console server: code points, Cc only
    expect(run(home(), "a\u00a0b\u200dc").save.props.disabled).toBe(false)
    expect(run(home(), "😀".repeat(200)).save.props.disabled).toBe(false)
    expect(run(home(), "😀".repeat(201)).save.props.disabled).toBe(true)
  })
})

describe("the Agents section", () => {
  const NOW = Date.parse("2026-12-08T09:30:00Z")
  const set: HomeRecord["agents"] = {
    ask_mode: "coordinator",
    ask_mode_by: { by: "andreas.dembach", at: "2026-12-08T09:00:00Z" },
    mandate: { home: "ops", until: "2026-12-20", note: "ship it", by: "dion", at: "2026-12-08T09:05:00Z" },
    debug: { categories: ["wake", "asks"], until: "2026-12-08T10:00:00Z", by: "dion", at: "2026-12-08T09:00:00Z" },
  }
  const run = (h: HomeRecord, draft = {}) => {
    const sent: HomeAct[] = []
    const tree = <AgentsSection home={h} names={names} draft={draft} onAct={(b) => sent.push(b)} now={NOW} />
    return { sent, tree, click: (label: string) => { (button(tree, label).props.onClick as () => void)() } }
  }

  it("shows the current settings, who set them and when", () => {
    const html = renderToStaticMarkup(<AgentsSection home={home({ agents: set })} names={names} onAct={noop} now={NOW} />)
    expect(html).toContain("Ask mode: coordinator (set by andreas.dembach 2026-12-08T09:00:00Z)")
    expect(html).toContain("Mandate: ops until 2026-12-20, ship it (set by dion 2026-12-08T09:05:00Z)")
    expect(html).toContain("Debug: wake, asks until 2026-12-08T10:00:00Z (set by dion")
    expect(html).toContain(AGENTS_BIND_TEXT.replace(/'/g, "&#x27;"))
    expect(html).toContain("7 days by default, at most 30")
  })
  it("shows no debug once it has run out, and nothing set for a bare home", () => {
    const late = renderToStaticMarkup(<AgentsSection home={home({ agents: set })} names={names} onAct={noop}
      now={Date.parse("2026-12-08T11:00:00Z")} />)
    expect(late).toContain("Debug: none")
    const bare = renderToStaticMarkup(<AgentsSection home={home()} names={names} onAct={noop} now={NOW} />)
    expect(bare).toContain("Ask mode: not set")
    expect(bare).toContain("Mandate: none")
  })
  it("posts each save", () => {
    const r = run(home({ agents: set }), { mode: "direct", mHome: " web ", until: "2027-01-01", note: " n ", cats: ["crown"], forSec: 14400 })
    r.click("Save the ask mode of alpha"); r.click("Save the mandate of alpha"); r.click("Save the debug setting of alpha")
    expect(r.sent).toEqual([
      { act: "agents", home: "alpha", ask_mode: "direct" },
      { act: "agents", home: "alpha", mandate: { home: "web", until: "2027-01-01", note: "n" } },
      { act: "agents", home: "alpha", debug: { categories: ["crown"], for_sec: 14400 } },
    ])
  })
  it("sends the current values when nothing was typed, and a bare mandate", () => {
    const r = run(home({ agents: set }))
    r.click("Save the ask mode of alpha"); r.click("Save the debug setting of alpha")
    expect(r.sent).toEqual([
      { act: "agents", home: "alpha", ask_mode: "coordinator" },
      { act: "agents", home: "alpha", debug: { categories: ["wake", "asks"], for_sec: 3600 } },
    ])
    const m = run(home(), { mHome: "ops" })
    m.click("Save the mandate of alpha")
    expect(m.sent).toEqual([{ act: "agents", home: "alpha", mandate: { home: "ops" } }])
  })
  it("ends the mandate and switches debug off with null", () => {
    const r = run(home({ agents: set }))
    r.click("End the mandate of alpha"); r.click("Switch debug off in alpha")
    expect(r.sent).toEqual([
      { act: "agents", home: "alpha", mandate: null },
      { act: "agents", home: "alpha", debug: null },
    ])
  })
  it("holds the mandate and debug saves back until they are valid", () => {
    const bad = run(home(), { mHome: "Bad Name" })
    expect(button(bad.tree, "Save the mandate of alpha").props.disabled).toBe(true)
    expect(button(bad.tree, "Save the debug setting of alpha").props.disabled).toBe(true)
  })
  it("shows no section for a retired home or an offered one", () => {
    const retired = renderToStaticMarkup(
      <HomeRow home={home({ agents: set, retired: { by: "u-dion-0001", admin: false, at: 1 } })} names={names} open
        onEdit={noop} onAct={noop} confirm={() => true}>
        <AgentsSection home={home({ agents: set })} names={names} onAct={noop} now={NOW} />
      </HomeRow>)
    expect(retired).not.toContain("Agents of alpha")
    const offered = renderToStaticMarkup(
      <Inbox offered={[home({ name: "beta", agents: set, offer: { to: "u-ann-0002", by: "u-dion-0001", at: 1 } })]}
        names={names} onAct={noop} />)
    expect(offered).not.toContain("Agents of beta")
    expect(offered).not.toContain("Ask mode")
  })
})
