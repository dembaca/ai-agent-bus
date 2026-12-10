import { isValidElement, type ReactElement, type ReactNode } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import type { HomeAct, HomeRecord } from "../api/types"
import { VIEW_LABEL, TopBar } from "./TopBar"
import { asPlace, placeOfSearch } from "../nav"
import { AddAgents, CreateForm, Homes, HomeActions, Inbox, NO_RECORD_TEXT, OFF_TEXT, OwnHome, RUN_TEXT,
  personName } from "./Homes"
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

  it("lists an own home with its owner, state, members and bridges", () => {
    const html = renderToStaticMarkup(
      <OwnHome home={home({ halt: { by: "u-ann-0002", admin: true, at: 1, why: "audit" } })} names={names}
        draft={{ members: "", why: "", to: "" }} setDraft={noop} onAct={noop} confirm={() => true} />)
    expect(html).toContain("owner dion")
    expect(html).toContain("halted: audit (by an administrator)")
    expect(html).toContain("Members: ann")
    expect(html).toContain("Bridges: mattermost")
    expect(html).not.toContain(">Lift<")
    expect(personName({}, "0123456789abcdef")).toBe("01234567…")
  })

  it("shows no actions for a retired home, and the offer out", () => {
    const retired = renderToStaticMarkup(
      <OwnHome home={home({ retired: { by: "u-dion-0001", admin: false, at: 1 } })} names={names}
        draft={{ members: "", why: "", to: "" }} setDraft={noop} onAct={noop} confirm={() => true} />)
    expect(retired).toContain("retired")
    expect(retired).not.toContain("<button")
    const offered = renderToStaticMarkup(
      <OwnHome home={home({ offer: { to: "u-ann-0002", by: "u-dion-0001", at: 1 } })} names={names}
        draft={{ members: "", why: "", to: "" }} setDraft={noop} onAct={noop} confirm={() => true} />)
    expect(offered).toContain("offered to ann")
    expect(offered).toContain(">Withdraw<")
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

describe("what the buttons post", () => {
  const run = (h: HomeRecord, draft = { members: "ann, bob  cy", why: " too loud ", to: " bob " }, ok = true) => {
    const sent: HomeAct[] = []
    const tree = <HomeActions home={h} draft={draft} setDraft={noop} onAct={(b) => sent.push(b)} confirm={() => ok} />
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
  it("halts with the reason, hands over, retires only when confirmed", () => {
    const r = run(home())
    r.click("Halt alpha"); r.click("Hand alpha over"); r.click("Retire alpha")
    expect(r.sent).toEqual([
      { act: "halt", home: "alpha", why: "too loud" },
      { act: "handover", home: "alpha", to: "bob" },
      { act: "retire", home: "alpha" },
    ])
    const no = run(home(), undefined, false)
    no.click("Retire alpha")
    expect(no.sent).toEqual([])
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
  it("creates a home with or without Mattermost, only for a valid name", () => {
    const sent: HomeAct[] = []
    const submit = (name: string, mattermost: boolean) => {
      const tree = <CreateForm name={name} mattermost={mattermost} onName={noop} onMattermost={noop}
        onAct={(b) => sent.push(b)} />
      const form = hostElements(tree).find((e) => e.type === "form")!
      ;(form.props.onSubmit as (e: { preventDefault: () => void }) => void)({ preventDefault: noop })
    }
    submit("alpha", false); submit("alpha", true); submit("Bad Name", false)
    expect(sent).toEqual([{ act: "create", name: "alpha" }, { act: "create", name: "alpha", bridges: ["mattermost"] }])
  })
})
