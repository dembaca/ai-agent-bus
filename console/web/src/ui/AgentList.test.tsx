import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"
import type { AgentCard, AgentStatsRow, Ask, GroupBy, GroupsAnswer, Scope } from "../api/types"
import { mockApi, mockGroups } from "../api/mock"
import { DEFAULT_PREFS, type Prefs } from "../prefs"
import { AgentList, EMPTY, STATE_ORDER, StateBar, foldPatch, HOLD_IDLE_MS, holdOrder, matches, orderHold, quietLabel, rankOf, type Shown } from "./AgentList"
import { NO_AGENT_ROW, NO_LAST_POST, NO_STATS_ROW, STATS_ROWS_NOTE, statsByAgent } from "./agents"
import { Detail } from "./Detail"
import { sourceText } from "../sourceText"

// The pages render from the API's own shapes: the mock's first snapshot, its
// asks and its groups, nothing else.
async function fleet(): Promise<{ cards: AgentCard[]; asks: Ask[] }> {
  const api = mockApi()
  let cards: AgentCard[] = []
  const stop = api.watchFleet((e) => { if (e.type === "snapshot") cards = e.cards })
  await new Promise((r) => setTimeout(r, 0))
  stop()
  return { cards, asks: await api.asks() }
}

const noop = () => {}

async function list(opts: {
  cards?: AgentCard[]; asks?: Ask[]; by?: GroupBy; scope?: Scope; prefs?: Partial<Prefs>
  stats?: boolean; query?: string; panelFolded?: boolean; selected?: string
  patch?: (answer: GroupsAnswer) => GroupsAnswer
  rows?: (rows: AgentStatsRow[]) => AgentStatsRow[]
} = {}): Promise<string> {
  const base = await fleet()
  const cards = opts.cards ?? base.cards
  const asks = opts.asks ?? base.asks
  const by = opts.by ?? "home"
  const scope = opts.scope ?? "everyone"
  const rows = (opts.rows ?? ((r) => r))(await mockApi().agentStats())
  const answer = (opts.patch ?? ((a) => a))(mockGroups(cards, asks, rows, by, scope))
  return renderToStaticMarkup(
    <AgentList answer={answer} cards={cards} asks={asks}
      stats={opts.stats === false ? null : statsByAgent(rows)}
      prefs={{ ...DEFAULT_PREFS, by, scope, ...opts.prefs }} query={opts.query ?? ""}
      onQuery={noop} panelFolded={opts.panelFolded} selected={opts.selected}
      onOpenAgent={noop} />)
}

describe("the agents list (#283)", () => {
  it("shows the stated name, a shared one with its mark, the bus id in the title (#199)", async () => {
    const { cards } = await fleet()
    const shared: AgentCard = { ...cards[0], name: "lt4o2y33mef6cbqsc5gf6qgcc",
      displayName: "lt4o2y33mef6cbqsc5gf6qgcc", statedName: "agent-same", nameShared: true }
    const html = await list({ cards: [shared], asks: [], prefs: { folded: { [`home:${shared.home}`]: false } } })
    expect(html).toContain(">agent-same</button>")
    expect(html).toContain("shared name")
    expect(html).toContain('title="lt4o2y33mef6cbqsc5gf6qgcc · another agent states this name too: not confirmed"')
  })

  it("shows the readable name with the server's name beside it, none without one (#522, RT-6.43 step 11)", async () => {
    const { cards } = await fleet()
    const named = cards.find((c) => c.alias)!
    const plain = cards.find((c) => !c.alias)!
    const prefs = { folded: { [`home:${named.home}`]: false, [`home:${plain.home}`]: false } }
    const html = await list({ cards: [named, plain], asks: [], prefs })
    expect(html).toContain(`>${named.alias}</button><span class="mono muted small" title="${named.name}">${named.displayName}</span>`)
    expect(html).toContain(`>${plain.statedName}</button>`)
    expect(html).not.toContain(`>${plain.statedName}</button><span class="mono muted small"`)
    expect(matches(named, named.alias!)).toBe(true)
    // a malformed one never shows, as markup or as text
    const bad = await list({ cards: [{ ...named, alias: "<b>x-y</b>" }], asks: [], prefs })
    expect(bad).not.toContain("x-y")
    expect(bad).toContain(`>${named.statedName}</button>`)
    // the ask detail names the agent the same way
    const asks = (await fleet()).asks
    const ask = asks.find((a) => a.alias)!
    const detail = renderToStaticMarkup(
      <Detail api={mockApi()} card={null} ask={ask} asks={asks} onClose={noop} onFail={noop} />)
    expect(detail).toContain(`>${ask.alias}</h1><span class="mono muted small" title="${ask.by}">${ask.displayName}</span>`)
  })

  it("searches the home, the agent and the person", async () => {
    const { cards } = await fleet()
    const home = cards.find((c) => c.guests.length > 0)!
    expect(matches(home, home.home.toLowerCase())).toBe(true)
    expect(matches(home, home.displayName)).toBe(true)
    expect(matches(home, home.for.toUpperCase())).toBe(true)   // the person, any case
    expect(matches(home, `${home.for} nothing-like-this`)).toBe(false)  // every word must hit
    const html = await list({ query: "carol" })
    expect(html).toContain("agent-mac-ai-agent-831e38")   // carol's agent stays
    expect(html.match(/class="agents__row/g)?.length).toBe(cards.filter((c) => matches(c, "carol")).length)
  })

  it("draws one row per agent in three columns, a group per home with the server's numbers", async () => {
    const { cards, asks } = await fleet()
    const html = await list({ scope: "everyone", prefs: { folded: Object.fromEntries(
      [...new Set(cards.map((c) => `home:${c.home}`))].map((k) => [k, false])) } })
    expect(html.match(/class="agents__row/g)?.length).toBe(cards.length)
    expect(html.match(/class="group__head"/g)?.length).toBe(new Set(cards.map((c) => c.home)).size)
    const dev = cards.filter((c) => c.home === "~web-app")
    expect(html).toContain(`${dev.filter((c) => c.state !== "offline").length} of ${dev.length} reachable`)
    expect(html).toContain("for you")  // the group with the operator's ask
    // the row's three columns
    expect((html.match(/class="agents__who"/g) ?? []).length).toBe(cards.length)
    expect((html.match(/class="agents__status"/g) ?? []).length).toBe(cards.length)
    expect((html.match(/class="agents__work"/g) ?? []).length).toBe(cards.length)
    expect(html).not.toContain("agents__today")  // no fourth column with the panel open
    expect(asks.length).toBeGreaterThan(0)
  })

  it("orders the groups with an ask for the operator first", async () => {
    const { cards, asks } = await fleet()
    const moved = cards.map((c, i) => (i === 0 ? c : { ...c, home: "~aaa-other" }))
    const asked = asks.map((a) => ({ ...a, by: moved[0].name }))
    const html = await list({ cards: moved, asks: asked, scope: "everyone",
      prefs: { folded: { "home:~aaa-other": false, [`home:${moved[0].home}`]: false } } })
    expect(html.indexOf(moved[0].home)).toBeLessThan(html.indexOf("~aaa-other"))
  })

  it("does not repeat what the list is grouped by in the row", async () => {
    const { cards } = await fleet()
    const open = (by: GroupBy) => Object.fromEntries(
      cards.flatMap((c) => [[`${by}:${c.home}`, false], [`${by}:${c.project}`, false],
        [`${by}:${c.for}`, false], [`${by}:working`, false], [`${by}:listening`, false],
        [`${by}:idle`, false], [`${by}:offline`, false]]))
    const byStatus = await list({ by: "status", prefs: { folded: open("status") } })
    expect(byStatus).not.toContain('class="pill pill--working"')
    const byHome = await list({ by: "home", prefs: { folded: open("home") } })
    expect(byHome).toContain('class="pill pill--working"')
    const byRepo = await list({ by: "repo", prefs: { folded: open("repo") } })
    const rowsOfRepo = byRepo.slice(byRepo.indexOf('class="rows"'))
    expect(rowsOfRepo).not.toContain("dion/shop-api</span>")
    expect(byHome).toContain("dion/shop-api</span>")
  })

  it("says that a repo group is the exact string an agent states", async () => {
    const byRepo = await list({ by: "repo" })
    expect(byRepo).toContain("A repo group is the exact string an agent states")
    expect(byRepo).toContain("a group proves no common repository")
    const byHome = await list({ by: "home" })
    expect(byHome).not.toContain("A repo group is the exact string")
  })

  it("starts the groups folded in Everyone, except those that need the operator", async () => {
    const html = await list({ scope: "everyone" })
    expect(html).toContain('aria-expanded="true"')            // the operator's ask is in one group
    expect(html).toContain('aria-expanded="false"')           // the others stay folded
    const mine = await list({ scope: "mine" })
    expect(mine).not.toContain('aria-expanded="false"')       // Mine starts open
    // what the operator picked wins over the default
    const picked = await list({ scope: "everyone", prefs: { folded: { "home:~web-app": true } } })
    expect(picked).not.toContain('aria-expanded="true"')
  })

  it("folds groups with nobody reachable and no open ask into one row in Everyone", async () => {
    const { cards } = await fleet()
    const gone = cards.map((c, i) => (i < 2 ? c : { ...c, state: "offline" as const, home: `~quiet-${i}` }))
    const html = await list({ cards: gone, asks: [], scope: "everyone" })
    expect(html).toMatch(/\d+ quiet homes/)
    expect(html).not.toContain("~quiet-2")
    expect(html).toContain('class="agents__quiet" aria-expanded="false"')
  })

  it("names the quiet row by the grouping, only in Everyone and only by home, repo or owner", async () => {
    const { cards } = await fleet()
    const gone = cards.map((c, i) => (i < 2 ? c : { ...c, state: "offline" as const,
      home: `~quiet-${i}`, project: `quiet/repo-${i}`, for: `quiet-owner-${i}` }))
    for (const [by, noun] of [["home", "homes"], ["repo", "repos"], ["owner", "owners"]] as const) {
      const html = await list({ cards: gone, asks: [], by, scope: "everyone" })
      expect(html).toMatch(new RegExp(`\\d+ quiet ${noun}`))
    }
    for (const scope of ["mine", "trusting"] as const) {
      expect(await list({ cards: gone, asks: [], by: "home", scope })).not.toContain("quiet homes")
    }
    for (const by of ["status", "none"] as const) {
      expect(await list({ cards: gone, asks: [], by, scope: "everyone" })).not.toMatch(/\d+ quiet /)
    }
    // a group the person unfolded or folded herself is no quiet one
    const picked = await list({ cards: gone, asks: [], by: "home", scope: "everyone",
      prefs: { folded: { "home:~quiet-2": false } } })
    expect(picked).toContain("~quiet-2")
  })

  it("shows the group's tokens, and 'n of m agents' only when the sum leaves agents out", async () => {
    const whole = await list({ scope: "everyone", by: "home", patch: (a) => ({ ...a,
      groups: a.groups.map((g) => ({ ...g, tokens: 92_100, tokensAgents: g.total, tokensEq: null, tokensEqAgents: 0, tokensEqRaw: null })) }) })
    expect(whole).toContain("92.1k raw tokens today")  // no equivalents stated: the raw sum, marked raw
    expect(whole).toContain("equivalents are n/a")
    expect(whole).not.toContain("group__covers")
    const partial = await list({ scope: "everyone", by: "home", patch: (a) => ({ ...a,
      groups: a.groups.map((g) => ({ ...g, tokens: 92_100, tokensAgents: g.total - 1, tokensEq: null, tokensEqAgents: 0, tokensEqRaw: null })) }) })
    expect(partial).toContain("92.1k raw tokens today")
    expect(partial).toMatch(/ · \d+ of \d+ agents/)
    expect(partial).toContain("summed over the agents you may see numbers of (own or trusted)")
    const eq = await list({ scope: "everyone", by: "home", patch: (a) => ({ ...a,
      groups: a.groups.map((g) => ({ ...g, tokens: 92_100, tokensAgents: g.total,
        tokensEq: 14_700, tokensEqAgents: 2, tokensEqRaw: 80_000, tokensSeen: 3 })) }) })
    expect(eq).toContain("14.7k tokens today")
    expect(eq).not.toContain("92.1k raw tokens today")
    expect(eq).toContain("in the last 24 hours (raw: 80k tokens), of the agents you may see")
    expect(eq).toContain(": 2 of the 3 agents you may see numbers of state the split")
    expect(eq).toMatch(/ · \d+ of \d+ agents/)  // covers the agents that state equivalents
    const none = await list({ scope: "everyone", by: "home", patch: (a) => ({ ...a,
      groups: a.groups.map((g) => ({ ...g, tokens: null, tokensAgents: 0, tokensEq: null, tokensEqAgents: 0, tokensEqRaw: null })) }) })
    expect(none).not.toMatch(/\d\S* (raw )?tokens today</)
    expect(none).toContain("No agent you may see numbers of (own or trusted) states tokens today")
    expect(none).not.toContain("raw tokens")
  })

  it("shows a search's hits unfolded and writes nothing to the remembered folds", async () => {
    const { cards } = await fleet()
    const target = cards.find((c) => c.for === "carol")!
    // Everyone folds every group without an ask for the operator
    const quietly = await list({ scope: "everyone", prefs: { folded: { [`home:${target.home}`]: true } } })
    expect(quietly).not.toContain(target.name)
    const searched = await list({ scope: "everyone", query: "carol",
      prefs: { folded: { [`home:${target.home}`]: true } } })
    expect(searched).toContain(target.name)
    expect(searched).not.toContain('aria-expanded="false"')
    // a click on a header while searching changes nothing; without a search it folds
    const prefs = { ...DEFAULT_PREFS, scope: "everyone" as const, folded: { "home:~a": true } }
    expect(foldPatch(prefs, "~a", false, true)).toBeNull()
    expect(foldPatch(prefs, "~a", false, false)).toEqual({ folded: { "home:~a": false } })
  })

  it("gives each row a fourth column with the panel folded (posts, tool calls, owner)", async () => {
    const html = await list({ scope: "mine", panelFolded: true })
    expect(html).toContain("agents__row--wide")
    expect(html).toContain("12 posts · 61 tool calls")
    expect(html).toContain('title="the responsible human">dion<')
  })

  it("marks the open agent and shows 'waits on you' from the asks", async () => {
    const { cards, asks } = await fleet()
    const asker = asks.find((a) => a.forMe)!.by
    const html = await list({ scope: "everyone", selected: asker })
    expect(html.match(/agents__row--selected/g)?.length).toBe(1)
    expect(html).toContain('aria-current="true"')
    expect(html).toContain(">waits on you</span>")
    expect(cards.some((c) => c.name === asker)).toBe(true)
  })

  it("leaves out what the API does not carry: no context, repo, branch or PR, no invented value", async () => {
    const { cards } = await fleet()
    const bare: AgentCard = { ...cards[0], ctx: null, project: "", branch: null, pr: null,
      lastPostAt: null, task: "a long task that the row cuts to one line" }
    const html = await list({ cards: [bare], asks: [], stats: false, scope: "everyone",
      prefs: { folded: { [`home:${bare.home}`]: false } } })
    expect(html).not.toContain("ctx__track")
    expect(html).not.toContain("agents__where")
    expect(html).not.toContain("chip--pr")
    expect(html).not.toContain("n/a")
    expect(html).toContain('title="a long task that the row cuts to one line"')
    expect(html).toContain(`<span title="${NO_LAST_POST}">last post ${EMPTY}</span>`)
  })

  it("shows the context bar, the tokens of today and the PR when present", async () => {
    const html = await list({ scope: "mine" })
    expect(html).toContain("ctx__track")
    expect(html).toContain("14.7k today")
    expect(html).toContain('title="14.7k input-token equivalents in the last 24 hours (raw: 92.1k tokens)"')
    expect(html).toContain('<span class="chip chip--pr">#84</span>')
  })

  it("says plainly where the per-agent numbers come from, never as silence (#201)", async () => {
    const html = await list({})
    expect(html).toContain(NO_STATS_ROW)
    expect(html).toContain(STATS_ROWS_NOTE)
    expect(html).toContain(NO_LAST_POST)
  })
})

describe("the detail", () => {
  it("renders an agent's detail with its close button from the same data", async () => {
    const { cards, asks } = await fleet()
    const card = cards[0]
    const detail = renderToStaticMarkup(
      <Detail api={mockApi()} card={card} ask={null} asks={asks} onClose={noop} onFail={noop} />)
    expect(detail).toContain(card.name)
    expect(detail).toContain("Current task")
    expect(detail).toContain('aria-label="Close the detail"')
  })

  it("marks an agent's raw tokens as raw when its version states no split, in the row and the drawer", async () => {
    const noSplit = (rows: AgentStatsRow[]) => rows.map((r) => r.tok24hEq === null ? r : { ...r, tok24hEq: null })
    const html = await list({ scope: "mine", rows: noSplit })
    expect(html).toContain("92.1k raw today")
    expect(html).toContain("the version states no token split, so input-token equivalents are n/a")
    const { cards, asks } = await fleet()
    const stats = statsByAgent(noSplit(await mockApi().agentStats()))
    const drawer = renderToStaticMarkup(
      <Detail api={mockApi()} card={cards.find((c) => c.name === "agent-mac-ai-agent-bb8f09")!} ask={null}
        asks={asks} stats={stats} onClose={noop} onFail={noop} />)
    expect(drawer).toContain("<dt>tokens (input-token equivalents)</dt>")
    expect(drawer).toMatch(/<dt>tokens \(input-token equivalents\)<\/dt><dd[^>]*>n\/a<\/dd>/)
    expect(drawer).toContain("<dt>tokens (raw)</dt><dd>92.1k</dd>")
  })

  it("shows the detail's Today block, or says plainly why there is none (#201)", async () => {
    const { cards, asks } = await fleet()
    const stats = statsByAgent(await mockApi().agentStats())
    const detail = (card: AgentCard, s: typeof stats) => renderToStaticMarkup(
      <Detail api={mockApi()} card={card} ask={null} asks={asks} stats={s} onClose={noop} onFail={noop} />)
    const own = cards.find((c) => c.name === "agent-mac-ai-agent-bb8f09")!
    const today = detail(own, stats)
    for (const fact of ["<dt>tokens (raw)</dt><dd>92.1k</dd>",
      '<dt>tokens (input-token equivalents)</dt><dd title="14.7k input-token equivalents in the last 24 hours (raw: 92.1k tokens)">14.7k</dd>', "<dt>cache read</dt><dd>90k</dd>",
      "<dt>cache write 5 m</dt><dd>n/a</dd>", "<dt>posts</dt><dd>12</dd>",
      "<dt>wakes</dt><dd>9</dd>", "<dt>tool calls</dt><dd>61</dd>"]) {
      expect(today).toContain(fact)
    }
    const quiet = detail(cards.find((c) => c.name === "agent-mac-ai-agent-164534")!, stats)
    expect(quiet).toContain("<dt>tokens (raw)</dt><dd>n/a</dd>")
    expect(quiet).toContain("<dt>tokens (input-token equivalents)</dt><dd>n/a</dd>")
    expect(quiet).toContain("<dt>posts</dt><dd>21</dd>")
    const other = cards.find((c) => !stats!.has(c.name))!
    // #367: the drawer never says "other owners" of an own agent that has no row yet
    expect(detail(other, stats)).toContain(NO_AGENT_ROW)
    expect(detail(other, stats)).not.toContain(NO_STATS_ROW)
    expect(detail(other, null)).toContain("Not read yet.")
  })

  it("says plainly why a card shows no last post, never as silence (#201)", async () => {
    const { cards, asks } = await fleet()
    const carols = cards.find((c) => c.for === "carol")!  // the mock's agent of another owner
    expect(carols.lastPostAt).toBeNull()
    const detail = renderToStaticMarkup(
      <Detail api={mockApi()} card={carols} ask={null} asks={asks} onClose={noop} onFail={noop} />)
    expect(detail).toContain(`<dt>last post</dt><dd><span class="muted small">${NO_LAST_POST}</span></dd>`)
    expect(detail).not.toContain("silent")
  })
})

describe("the state bar and the waiting pill (ADR-015 point 5)", () => {
  it("draws waiting first, in the server's order of the status groups", () => {
    expect(STATE_ORDER).toEqual(["waiting", "working", "listening", "idle", "offline", "other"])
    const html = renderToStaticMarkup(
      <StateBar states={{ offline: 1, working: 2, waiting: 1, idle: 1 }} total={5} />)
    const at = (k: string) => html.indexOf(`statebar__seg--${k}`)
    expect(at("waiting")).toBeGreaterThan(-1)
    expect(at("waiting")).toBeLessThan(at("working"))
    expect(at("working")).toBeLessThan(at("idle"))
    expect(at("idle")).toBeLessThan(at("offline"))
    expect(html).toContain('title="1 waiting, 2 working, 1 idle, 1 offline"')
  })

  it("shows a waiting agent's row with the waiting pill", async () => {
    const { cards } = await fleet()
    const waiting = cards.find((c) => c.state === "waiting")!
    expect(waiting).toBeDefined()
    const html = await list({ by: "home", scope: "everyone",
      prefs: { folded: { [`home:${waiting.home}`]: false } } })
    expect(html).toContain('class="pill pill--waiting"')
  })
})

describe("the list under the pointer (#367)", () => {
  const group = (key: string) => ({ key }) as Shown["group"]
  const card = (name: string) => ({ name }) as AgentCard
  const items = (order: [string, string[]][]): Shown[] =>
    order.map(([key, names]) => ({ group: group(key), cards: names.map(card), folded: false }))
  const names = (shown: Shown[]) => shown.map((s) => `${s.group.key}:${s.cards.map((c) => c.name).join(",")}`)

  it("keeps the order it had when the pointer came, new rows last, gone rows gone", () => {
    const held = rankOf(items([["h1", ["a", "b"]], ["h2", ["c"]]]))
    // an ask opened: the server now puts h2 first and b before a; d is new, c left
    const now = items([["h2", ["d"]], ["h1", ["b", "a"]], ["h3", ["e"]]])
    expect(names(holdOrder(now, held))).toEqual(["h1:a,b", "h2:d", "h3:e"])
  })

  it("says one quiet home, two quiet homes", () => {
    expect(quietLabel(1, "home")).toBe("1 quiet home")
    expect(quietLabel(2, "owner")).toBe("2 quiet owners")
    expect(quietLabel(1, "repo")).toBe("1 quiet repo")
    expect(quietLabel(3, "status")).toBe("3 quiet groups")
  })

  it("holds while the pointer moves over the list, and lets go when it leaves or rests", () => {
    vi.useFakeTimers()
    try {
      const seen: Array<ReadonlyMap<string, number> | null> = []
      const rank = new Map([["g:h1", 0]])
      const h = orderHold((held) => seen.push(held), () => rank)
      h.onPointerEnter()
      expect(seen).toEqual([rank])
      vi.advanceTimersByTime(HOLD_IDLE_MS - 1)
      h.onPointerMove()  // a move renews the hold, sets nothing new
      vi.advanceTimersByTime(HOLD_IDLE_MS - 1)
      expect(seen).toEqual([rank])
      vi.advanceTimersByTime(1)  // resting: the server's order again
      expect(seen).toEqual([rank, null])
      h.onPointerMove()  // moving again holds the order it has now
      h.onPointerLeave()
      expect(seen).toEqual([rank, null, rank, null])
      h.onPointerLeave()  // nothing held: no change
      expect(seen).toHaveLength(4)
    } finally {
      vi.useRealTimers()
    }
  })

  it("is wired to the list's pointer events", () => {
    const src = sourceText("ui/AgentList.tsx")
    expect(src).toContain("onPointerEnter={hold.onPointerEnter} onPointerMove={hold.onPointerMove} onPointerLeave={hold.onPointerLeave}")
    expect(src).toContain("useEffect(() => hold.stop, [hold])")
  })
})
