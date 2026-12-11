import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react"
import type {
  AgentCard, AgentStatsRow, Ask, ConnState, ConsoleApi, FleetEvent, GroupsAnswer, Operator, TheftNotice,
} from "./api/types"
import { AGENT_STATES } from "./api/types"
import { SignedOutError, Unavailable, signedOutState, startLogin, watchSignedOut } from "./api/http"
import { TopBar, type View } from "./ui/TopBar"
import { Footer } from "./ui/Footer"
import { AgentList } from "./ui/AgentList"
import { Asks } from "./ui/Asks"
import { NoticeBanner, Notices, openNotices } from "./ui/Notices"
import { Detail } from "./ui/Detail"
import { ThreadDrawer } from "./ui/ThreadDrawer"
import { loadReads, saveReads, type Reads } from "./reads"
import { Glance } from "./ui/Glance"
import { GraphStrip, graphPatch, listedMark } from "./ui/GraphStrip"
import { Stats } from "./ui/Stats"
import { Progress } from "./ui/Progress"
import { Homes } from "./ui/Homes"
import { AddAgentDrawer, useAddAgent } from "./ui/AddAgent"
import { isOpen, statsByAgent } from "./ui/agents"
import { agentOf, askPlace, asPlace, focusOf, loadedDeepLink, loadedPlace, neighbour, pushPlace, replacePlace,
  type Place } from "./nav"
import { DEFAULT_PREFS, linkedPrefs, loadPrefs, picked, savePrefs, type Linked, type Prefs } from "./prefs"
import { useTheme } from "./theme"

/** The whole console (the agreed design, 2026-11-25; #283): a top bar with the
 * four views Agents (the start page, with the graph strip at its right edge,
 * #353), Asks, Progress (#326) and Stats, one live flock, the asks,
 * the chosen view, an agent's or an ask's detail as a drawer from the right
 * (not modal, the open agent in the address), and the footer
 * with the console's build (#182). It reads (ADR-015 stage 1) and writes one
 * thing, the owner's "Seen" on a warning about their own login key (RT-6.34),
 * which every page shows: the Asks page under its heading, every other page as
 * a banner above its content, and the Asks number counts it. Nothing here
 * posts: the answer buttons and the thread's reply field are visibly disabled
 * and answers stay in the humans' chat until answering gets its own build (#285).
 *
 * One connection state for the whole app (Fable's point 6): the flock
 * stream's own state shows in the top bar, every view's failed load in the
 * notice under it.
 *
 * A 503 is no error at first: after a restart the server is not ready until
 * it has read the fleet's replay, and the proxy in front answers 503 for it.
 * The top bar says "syncing…" and the app tries again every few seconds;
 * only a 503 that lasts longer than SYNC_GIVE_UP_MS is shown as an error. */
/** A call refused because the session ended (#526: http.ts already started
 * the login, or waits for the tab to be shown) or a 503 while syncing: no notice. */
function quiet(error: unknown, syncing: (error: unknown) => boolean): boolean {
  return error instanceof SignedOutError || syncing(error)
}

/** RT-6.43 step 1 (#526): a hidden tab whose session ended does not go to the
 * login by itself; it says so, and the login starts when it is shown or here. */
function SignedOutNotice() {
  const signedOut = useSyncExternalStore(watchSignedOut, signedOutState, signedOutState)
  if (signedOut !== "waiting") return null
  return (
    <div className="notice" role="alert">
      <span>Signed out: the console session ended.</span>
      <button type="button" onClick={startLogin}>Sign in again</button>
    </div>
  )
}

const SYNC_RETRY_MS = 3_000
const SYNC_GIVE_UP_MS = 120_000

/** Only the operators group may use today's four views and their reads; a `/v1/me`
 * without `operator` (an older server) is an operator. */
export function isOperator(me: Operator): boolean { return me.operator !== false }

/** Who the console is for once `/v1/me` answered (RT-6.43 step 1): an operator reads the
 * bus (`readsOn`); a person outside the group gets the Homes page alone (`homesOnly`). The
 * view shown: Homes for such a person whatever the address says, the Agents page until
 * `/v1/me` answered. */
export function roleOf(me: Operator | null, asked: View): { readsOn: boolean; homesOnly: boolean; view: View } {
  if (me === null) return { readsOn: false, homesOnly: false, view: "agents" }
  const readsOn = isOperator(me)
  return { readsOn, homesOnly: !readsOn, view: readsOn ? asked : "homes" }
}

/** `effect` only while `on`: the operators' reads start once `/v1/me` says so. */
function useWhile(on: boolean, effect: () => void | (() => void), deps: readonly unknown[]): void {
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => (on ? effect() : undefined), [on, ...deps])
}

/** `load` now and every `ms` while `on`. */
function usePolled(on: boolean, load: () => unknown, ms: number): void {
  useWhile(on, () => {
    void load()
    const timer = setInterval(load, ms)
    return () => { clearInterval(timer) }
  }, [load, ms])
}

/** `initialMe`: null in the app; for tests, the person as if `/v1/me` had answered. */
export function App({ api, initialMe }: { api: ConsoleApi; initialMe: Operator | null }) {
  const [cards, setCards] = useState<AgentCard[]>([])
  const [asks, setAsks] = useState<Ask[]>([])
  // The theft notices about the operator's own login key (RT-6.34), read with the asks.
  const [notices, setNotices] = useState<TheftNotice[]>([])
  /** The fleet stream's first snapshot came: the cards are the whole fleet. */
  const [fleetSeen, setFleetSeen] = useState(false)
  const [me, setMe] = useState<Operator | null>(initialMe)
  // where the console stands: the view and the open drawer's agent or ask,
  // also the address (nav.ts); the cards and asks are looked up live
  const [place, setPlace] = useState<Place>(loadedPlace)
  // The operator reads (fleet, asks, notices, stats, groups) start only once `me` says so;
  // a person outside the operators group is on Homes whatever the address says.
  const { readsOn, homesOnly, view } = roleOf(me, place.view)
  const [conn, setConn] = useState<ConnState>("connecting")
  const [notice, setNotice] = useState<string | null>(null)
  // bumped to reopen the stream and ask for the operator again after a 503
  const [attempt, setAttempt] = useState(0)
  const syncingSince = useRef<number | null>(null)
  const retryTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => () => { if (retryTimer.current) clearTimeout(retryTimer.current) }, [])

  /** True when the error was the server's "not ready yet" (a 503): the
   * top bar shows "syncing…" and one retry is scheduled — until the 503
   * has lasted SYNC_GIVE_UP_MS, then it is an error like any other. */
  const syncing = useCallback((error: unknown): boolean => {
    if (!(error instanceof Unavailable)) return false
    const now = Date.now()
    syncingSince.current ??= now
    if (now - syncingSince.current > SYNC_GIVE_UP_MS) return false
    setConn("syncing")
    if (!retryTimer.current) {
      retryTimer.current = setTimeout(() => {
        retryTimer.current = null
        setAttempt((n) => n + 1)
      }, SYNC_RETRY_MS)
    }
    return true
  }, [])

  const onEvent = useCallback((event: FleetEvent) => {
    if (event.type === "snapshot") {
      setCards(inColumnOrder(event.cards))
      setFleetSeen(true)
    } else if (event.type === "card") {
      setCards((all) => inColumnOrder(all.filter((c) => c.name !== event.card.name).concat(event.card)))
    } else if (event.type === "drop") {
      setCards((all) => all.filter((c) => c.name !== event.name))
    }
  }, [])
  const onState = useCallback((state: ConnState) => {
    if (state !== "error") {
      setConn(state)
      return
    }
    // An EventSource hides its status code; the probe finds a real 401
    // (http.ts sends the operator to the server's /login for it) or a 503
    // (syncing: the stream is opened again).
    api.me().then(() => { setConn("error") }, (error: unknown) => {
      if (!syncing(error)) setConn("error")
    })
  }, [api, syncing])
  useWhile(readsOn, () => api.watchFleet(onEvent, onState), [api, onEvent, onState, attempt])

  // The operator (GET /v1/me); the login itself is the server's — a failed
  // identity call is the one error a read-only console cannot wave away.
  useEffect(() => {
    let gone = false
    api.me()
      .then((who) => {
        syncingSince.current = null  // a load that answered: no longer syncing
        if (!gone) setMe(who)
      })
      .catch((error: unknown) => {
        if (!gone && !quiet(error, syncing)) {
          setConn("error")
          setNotice(`operator: ${error instanceof Error ? error.message : String(error)}`)
        }
      })
    return () => { gone = true }
  }, [api, syncing, attempt])

  // Asks change at turn ends; asking every 30 s is faster than that.
  const fail = useCallback((what: string, error: unknown) => {
    if (quiet(error, syncing)) return
    setNotice(`${what}: ${error instanceof Error ? error.message : String(error)}`)
  }, [syncing])
  // Each read is numbered: an older answer that comes late never overwrites
  // a newer one.
  const asksRead = useRef(0)
  // the asks were read once: a link's ask that matches none is then "not in view" (#669)
  const [asksLoaded, setAsksLoaded] = useState(false)
  const loadAsks = useCallback(async () => {
    const mine = ++asksRead.current
    try {
      const rows = await api.asks()
      if (mine !== asksRead.current) return
      setAsks(rows)
      setAsksLoaded(true)
      syncingSince.current = null  // a load that answered: no longer syncing
    } catch (error: unknown) {
      if (mine === asksRead.current) fail("asks", error)
    }
  }, [api, fail])
  usePolled(readsOn, loadAsks, 30_000)
  const loadNotices = useCallback(async () => {
    try {
      setNotices(await api.notices())
    } catch { /* none shown until the next read; an older server has no /v1/notices */ }
  }, [api])
  usePolled(readsOn, loadNotices, 30_000)
  // The owner's "Seen" (RT-6.34): taken off the list at once, then read again; a refusal is
  // said and the next read shows the notice again.
  const seeNotice = useCallback(async (id: string) => {
    try {
      await api.confirmNotice(id)
      setNotices((was) => was.filter((n) => n.id !== id))
    } catch (error: unknown) {
      fail("Seen", error)
      throw error
    } finally {
      void loadNotices()
    }
  }, [api, fail, loadNotices])
  // The per-agent numbers (#201, `GET /v1/agent-stats`): rows of own or
  // trusted agents only, read every 30 s like the asks; null until the first
  // answer, so a cell says "not read yet" rather than "another owner's".
  const [agentStats, setAgentStats] = useState<ReadonlyMap<string, AgentStatsRow> | null>(null)
  const statsRead = useRef(0)
  const loadAgentStats = useCallback(async () => {
    const mine = ++statsRead.current
    try {
      const rows = await api.agentStats()
      if (mine !== statsRead.current) return
      setAgentStats(statsByAgent(rows))
    } catch (error: unknown) {
      if (mine === statsRead.current) fail("agent stats", error)
    }
  }, [api, fail])
  usePolled(readsOn, loadAgentStats, 30_000)
  // An ask opens or closes between those reads: when an agent comes, goes or
  // states a different number of open asks, the asks are read again, 250 ms
  // later, so a burst of card changes costs one read.
  // The timer lives in a ref: a card event that changes nothing must not
  // cancel a read already scheduled.
  const askMark = useRef<string | null>(null)
  const askTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => {
    const mark = cards.map((c) => `${c.name}:${c.openAsks ?? "?"}`).sort().join(",")
    const changed = askMark.current !== null && askMark.current !== mark
    askMark.current = mark
    if (!changed) return
    if (askTimer.current !== null) clearTimeout(askTimer.current)
    askTimer.current = setTimeout(() => {
      askTimer.current = null
      void loadAsks()
    }, 250)
  }, [cards, loadAsks])
  useEffect(() => () => {
    if (askTimer.current !== null) clearTimeout(askTimer.current)
  }, [])

  // The places in the browser's history and address (nav.ts): every move pushes
  // one, the browser's Back and Forward come back through popstate. The live
  // flock and asks are looked up by name and id, so a drawer follows its agent.
  const placeNow = useRef(place)
  placeNow.current = place
  const go = useCallback((next: Place, push = true) => {
    setPlace(next)
    if (push) pushPlace(next); else replacePlace(next)
  }, [])
  useEffect(() => {
    replacePlace(placeNow.current)
    const back = (event: PopStateEvent) => { setPlace(asPlace(event.state) ?? loadedPlace()) }
    window.addEventListener("popstate", back)
    return () => { window.removeEventListener("popstate", back) }
  }, [])
  const { focus, askRow, agent } = placeShows(place, asks, cards)
  const [asksSeen, setAsksSeen] = useState(false)
  useEffect(() => { if (asks.length > 0) setAsksSeen(true) }, [asks])
  // a drawer for an agent that is not in the flock (a stale link, an agent
  // that left) closes; an ask whose agent is gone stays, alone
  useEffect(() => {
    if (!fleetSeen || agent !== null || focus !== null) return
    if (place.ask ? askRow === null && asksSeen : place.agent !== undefined) {
      go({ view: place.view }, false)
    }
  }, [fleetSeen, agent, askRow, asksSeen, place, focus, go])

  const openAgent = useCallback((card: AgentCard) => {
    const now = placeNow.current
    // a second click on the same agent closes the drawer
    setThreadAsk(null)
    go(now.agent === card.name && !now.ask ? { view: now.view } : { view: now.view, agent: card.name })
  }, [go])
  // a click on an ask (the panel's "Needs you", the drawer): the Asks page with
  // that ask unfolded and scrolled to (#669); the drawer closes with the view
  const showAsk = useCallback((row: Pick<Ask, "id" | "by">) => {
    setThreadAsk(null)
    go(askPlace(row))
  }, [go])
  // The thread drawer of an ask (#285, read only): the ask's id, not in the
  // address; it takes the drawer's place and closes with it.
  const [threadAsk, setThreadAsk] = useState<string | null>(null)
  const closeDetail = useCallback(() => {
    setThreadAsk(null)
    go({ view: placeNow.current.view })
  }, [go])
  // a view picked in the top bar closes the drawer
  const setView = useCallback((next: View) => { setThreadAsk(null); go({ view: next }) }, [go])
  const [listQuery, setListQuery] = useState("")
  // The "Add an agent" drawer (#799): its home and the person's homes (useAddAgent)
  const addAgent = useAddAgent(api)
  const openAddAgent = addAgent.openAt
  const { theme, toggle } = useTheme()

  // What the console remembers per person: the panel, the grouping, the folded
  // groups and the scope (prefs.ts), read once the operator is known.
  const person = me?.username ?? null
  const personNow = useRef(person)
  personNow.current = person
  // A channel header's deep link (`?group=home&open=<home>`, RT-6.6 step 7) shows the
  // list grouped by home with that home unfolded, for this page load only: the stored
  // prefs stay the operator's own picks (prefs.picked), never the link's.
  const [held, setHeld] = useState<{ stored: Prefs; link: Linked | null }>(
    () => ({ stored: DEFAULT_PREFS, link: loadedDeepLink() }))
  useEffect(() => { setHeld((was) => ({ stored: loadPrefs(person), link: was.link })) }, [person])
  const prefs = useMemo(() => linkedPrefs(held.stored, held.link), [held])
  const setPrefs = useCallback((patch: Partial<Prefs>) => {
    setHeld((was) => {
      const next = picked(was.stored, was.link, patch)
      savePrefs(personNow.current, next.stored)
      return next
    })
  }, [])
  // a narrow window starts with the panel folded until a pick is remembered
  const [narrow] = useState(() => {
    try { return window.matchMedia("(max-width: 899px)").matches } catch { return false }
  })
  // up to where each ask's thread was read, per person (reads.ts): the red count
  const [reads, setReadsState] = useState<Reads>({})
  useEffect(() => { setReadsState(loadReads(person)) }, [person])
  const onRead = useCallback((ask: string, posts: number) => { // replies by others seen
    setReadsState((was) => {
      if (was[ask] === posts) return was
      const { [ask]: _old, ...rest } = was
      const next = { ...rest, [ask]: posts }
      saveReads(personNow.current, next)
      return next
    })
  }, [])
  const panelFolded = prefs.panel === null ? narrow : prefs.panel === "folded"

  // The groups and the panel's numbers (`GET /v1/groups`), counted by the
  // server: read again when the grouping or scope changes, when a card's state
  // or home changes (250 ms later, so a burst costs one read), when the asks
  // change, and every 30 s.
  const [answer, setAnswer] = useState<GroupsAnswer | null>(null)
  const groupsRead = useRef(0)
  const loadGroups = useCallback(async () => {
    const mine = ++groupsRead.current
    try {
      const got = await api.groups(prefs.by, prefs.scope)
      if (mine === groupsRead.current) setAnswer(got)
    } catch (error: unknown) {
      if (mine === groupsRead.current) fail("groups", error)
    }
  }, [api, fail, prefs.by, prefs.scope])
  useWhile(readsOn, () => {
    const timer = setInterval(loadGroups, 30_000)
    return () => { clearInterval(timer) }
  }, [loadGroups])
  const cardsMark = cards.map((c) => `${c.name}:${c.state}:${c.home}`).join(",")
  useWhile(readsOn, () => {
    const timer = setTimeout(() => { void loadGroups() }, 250)
    return () => { clearTimeout(timer) }
  }, [loadGroups, cardsMark, asks, me])

  // The agents of the list in the order shown (AgentList), for the arrow keys.
  const order = useRef<string[]>([])
  const onVisible = useCallback((names: string[]) => { order.current = names }, [])
  const threadRow = threadAsk ? asks.find((a) => a.id === threadAsk) ?? null : null
  const detail = agent !== null || askRow !== null || threadRow !== null
  // Esc closes the drawer; arrow up and down move to the next agent of the list
  // — never while the keys belong to a field.
  useEffect(() => {
    if (!detail) return
    const key = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        closeDetail()
      } else if ((event.key === "ArrowDown" || event.key === "ArrowUp")
                 && !event.metaKey && !event.ctrlKey && !event.altKey && view === "agents") {
        const el = event.target instanceof Element ? event.target : null
        if (el?.closest("input, textarea, select, [contenteditable]")) return
        const next = neighbour(order.current, agent?.name ?? null, event.key === "ArrowDown" ? 1 : -1)
        if (next) {
          event.preventDefault()
          go({ view, agent: next })
        }
      }
    }
    window.addEventListener("keydown", key)
    return () => { window.removeEventListener("keydown", key) }
  }, [detail, agent, view, closeDetail, go])

  const open = asks.filter(isOpen).length
  const forMe = asks.filter((a) => a.forMe && isOpen(a)).length
  const warnings = openNotices(notices).length

  return (
    <div className="app">
      <TopBar
        view={view} setView={setView}
        openAsks={open} forMe={forMe} warnings={warnings}
        conn={conn} operator={me?.username ?? "…"} homesOnly={homesOnly}
        theme={theme} onToggleTheme={toggle}
      />
      <main className="stage">
        <SignedOutNotice />
        {notice && (
          <div className="notice" role="alert">
            <span>{notice}</span>
            <button type="button" aria-label="dismiss" onClick={() => setNotice(null)}>×</button>
          </div>
        )}
        {/* RT-6.34: a warning about the operator's own login key on every page;
            the Asks page lists it under its heading, with "Seen" */}
        {view !== "asks" && <NoticeBanner notices={notices} onShow={() => setView("asks")} />}
        <div className="solo">
          <div className="view">
            {view === "agents" && (
              <div className={"agents-page" + (panelFolded ? " agents-page--rail" : "")}>
                <Glance answer={answer} asks={asks} cards={cards} folded={panelFolded}
                  onFold={(folded) => setPrefs({ panel: folded ? "folded" : "open" })}
                  onShowAsk={showAsk} />
                <div className="agents-page__list">
                  <AgentList answer={answer} cards={cards} asks={asks} stats={agentStats}
                    prefs={prefs} onPrefs={setPrefs} query={listQuery} onQuery={setListQuery}
                    selected={agent?.name ?? null} panelFolded={panelFolded}
                    onOpenAgent={openAgent} onVisible={onVisible} onAddAgent={() => { openAddAgent("") }} />
                </div>
                {/* #353: the graph of the list's scope and search, folded at
                    start; its libraries load when it unfolds */}
                <GraphStrip open={prefs.graph === "open"} onToggle={(o) => setPrefs(graphPatch(o))}
                  api={api} scope={prefs.scope} query={listQuery} listed={listedMark(answer)}
                  cards={cards} fleetSeen={fleetSeen}
                  selected={agent?.name ?? null} theme={theme} onOpenAgent={openAgent} onFail={fail} />
              </div>
            )}
            {view === "asks" && <Asks api={api} asks={asks} cards={cards} reads={reads} operator={me}
              notices={<Notices notices={notices} onSeen={seeNotice} />}
              onThread={(row) => setThreadAsk(row.id)} onAnswered={() => { void loadAsks() }}
              focus={focus} loaded={asksLoaded} onClearFocus={() => { go({ view: "asks" }) }}
              prefs={prefs} onPrefs={setPrefs} />}
            <ProgressOrStats view={view} api={api} me={me} cards={cards} reads={readsOn} prefs={prefs} onPrefs={setPrefs} onFail={fail}
              onAddAgent={openAddAgent} />
          </div>
        </div>
      </main>
      {/* #283: the detail is a drawer from the right, not modal: the page
          behind stays usable, a click on another agent swaps its content */}
      {detail && (
        <aside className="drawer" aria-label="Detail">
          {threadRow
            ? <ThreadDrawer api={api} ask={threadRow} operator={me} onClose={closeDetail} onRead={onRead} onFail={fail} />
            : <Detail api={api} card={agent} ask={askRow} asks={asks} stats={agentStats}
                onClose={closeDetail} onFail={fail} onShowAsk={showAsk} />}
        </aside>
      )}
      <AddAgentDrawer state={addAgent} me={me} cards={cards} reads={readsOn} />
      <Footer build={me?.build ?? null} />
    </div>
  )
}

/** What a place shows: on the Asks page the ask to unfold (#669), never a drawer;
 * elsewhere the drawer's ask and its agent, looked up live. */
function placeShows(place: Place, asks: readonly Ask[], cards: readonly AgentCard[]):
  { focus: ReturnType<typeof focusOf>; askRow: Ask | null; agent: AgentCard | null } {
  const focus = focusOf(place)
  if (focus) return { focus, askRow: null, agent: null }
  const askRow = asks.find((a) => a.id === place.ask) ?? null
  return { focus, askRow, agent: agentOf(place, cards, askRow?.by) }
}

/** The list's order = the state words in AGENT_STATES' order (the server's
 * precedence, offline last); unknown states sort after. */
function inColumnOrder(all: AgentCard[]): AgentCard[] {
  const rank = new Map(AGENT_STATES.map((s, i) => [s, i]))
  return [...all].sort((a, b) =>
    (rank.get(a.state) ?? 99) - (rank.get(b.state) ?? 99) || a.name.localeCompare(b.name))
}

/** The Progress (#326) or the Stats view, whichever is the place's; neither for another view. */
function ProgressOrStats({ view, api, me, cards, reads, prefs, onPrefs, onFail, onAddAgent }: {
  view: View
  api: ConsoleApi
  me: Operator | null
  cards: AgentCard[]
  /** Whether the console reads the bus for this person: only then do the cards count agents. */
  reads: boolean
  prefs: Prefs
  onPrefs: (patch: Partial<Prefs>) => void
  onFail: (what: string, error: unknown) => void
  onAddAgent: (home: string) => void
}) {
  if (view === "progress") return <Progress api={api} prefs={prefs} onPrefs={onPrefs} onFail={onFail} />
  if (view === "stats") return <Stats api={api} onFail={onFail} range={prefs.range} onRange={(range) => onPrefs({ range })} />
  if (view === "homes") return <Homes api={api} me={me} cards={reads ? cards : undefined} onAddAgent={onAddAgent} />
  return null
}
