import { useEffect, useReducer, useRef, useState, type MutableRefObject, type ReactNode } from "react"
import { AnswerRefused, isNatsPostId, type AgentCard, type AnswerChoice, type Ask, type ConsoleApi, type GoalBy,
  type Operator } from "../api/types"
import { loginHref, SignedOutError } from "../api/http"
import { askerName } from "./agents"
import { AgentLabel } from "./AgentList"
import { loadThread } from "./threadPosts"
import { answerDisabled, overNats } from "./ThreadDrawer"
import { since } from "../clock"
import { repliesByOthers, unread, type Reads } from "../reads"
import { SpeechBubbleIcon } from "./icons"
import { Markdown } from "./markdown"
import { DEFAULT_PREFS, type Prefs } from "../prefs"
import { GOAL_BY_LABEL } from "./Progress"
import "./Asks.css"

/** An ask's group (#800), as the Progress page's (Home / Repo / Owner / None): (key, label). */
export function askGroup(ask: Pick<Ask, "home" | "repo" | "owner">, by: GoalBy): [string, string] {
  if (by === "home") return [ask.home, ask.home || "no home"]
  if (by === "repo") return [ask.repo ?? "", ask.repo ?? "no repo"]
  if (by === "owner") return [ask.owner ?? "", ask.owner ?? "no owner"]
  return ["all", "All asks"]
}

/** An ask's new posts by others since the operator last read its thread; 0 before its count. */
const freshOf = (count: Counts | undefined, reads: Reads, id: string): number =>
  count === undefined ? 0 : unread(count.others, reads, id)

/** Whether an ask waits on the operator now: open and asked of them. */
const waitsOnYou = (a: Ask): boolean => a.forMe === true && a.end === "open"

export interface AskGroup { key: string; label: string; asks: Ask[] }

/** The rows in groups of `by`, each keeping the rows' order; the groups with an ask that waits
 * on the operator first, then by label (#800). */
export function groupAsks(rows: readonly Ask[], by: GoalBy): AskGroup[] {
  const keyed = new Map<string, AskGroup>()
  for (const ask of rows) {
    const [key, label] = askGroup(ask, by)
    const group = keyed.get(key) ?? { key, label, asks: [] }
    group.asks.push(ask)
    keyed.set(key, group)
  }
  const label = (g: AskGroup) => g.label.toLowerCase()
  return [...keyed.values()].sort((a, b) => Number(!a.asks.some(waitsOnYou)) - Number(!b.asks.some(waitsOnYou))
    || (label(a) < label(b) ? -1 : label(a) > label(b) ? 1 : 0))
}

/** The key of a group's fold, by grouping (U+001F: no home, repo or owner holds it). */
export const askFoldKey = (by: GoalBy, key: string): string => `${by}\u001f${key}`

/** Whether a group is held open (#800): an ask in it waits on the operator, or a link points at one. */
export function askGroupHeld(group: AskGroup, focusKey: string | null): boolean {
  return group.asks.some(waitsOnYou) || (focusKey !== null && group.asks.some((a) => askKey(a) === focusKey))
}

/** A group's fold: open unless the operator folded it; a held group always open (#800). */
export function askGroupFolded(prefs: Prefs, group: AskGroup, focusKey: string | null): boolean {
  if (askGroupHeld(group, focusKey)) return false
  return prefs.asksFolded[askFoldKey(prefs.asksBy, group.key)] ?? false
}

const MAX_COUNTED = 50

/** A row's key and the key of its state (counts, unfolded): the asking agent and the
 * ask's id, since two agents' records may list the same id. Agent names hold no `/`. */
export function askKey(ask: Pick<Ask, "by" | "id">): string {
  return `${ask.by}/${ask.id}`
}

/** The unfolded rows after a click on the row with `key`: only that row flips. */
export function toggled(was: ReadonlySet<string>, key: string): ReadonlySet<string> {
  const next = new Set(was)
  if (!next.delete(key)) next.add(key)
  return next
}

/** What the console counts of an ask's thread: all its posts (the small button's
 * number) and the replies by others (the red number's base). */
interface Counts { total: number; others: number }

/** The posts of each ask's thread, read from the API (GET /v1/threads/<id>), again
 * whenever the asks are read again. An ask whose thread cannot be read has no entry:
 * no count, never a guessed 0. */
function useCounts(api: ConsoleApi, asks: Ask[], operator: Operator | null): Record<string, Counts> {
  const [counts, setCounts] = useState<Record<string, Counts>>({})
  useEffect(() => {
    let gone = false
    for (const ask of asks.slice(0, MAX_COUNTED)) {
      loadThread(api, ask.threadId).then((posts) => {
        if (gone) return
        const row = { total: posts.length, others: repliesByOthers(posts, ask.threadId, operator) }
        setCounts((was) => ({ ...was, [askKey(ask)]: row }))
      }).catch(() => { /* no count for this ask until the next read */ })
    }
    return () => { gone = true }
  }, [api, asks, operator])
  return counts
}

/** Whether the operator's login is too old to answer an ask from here (RT-6.43 step 14:
 * a Keycloak login of at most 10 minutes), and the way to a fresh one. */
export interface LoginGate { stale: boolean; href: string }

/** The server's path of a fresh login, where the realm asks for the password again. */
const FRESH_LOGIN = "/login?fresh=1"
const FRESH_GATE: LoginGate = { stale: false, href: FRESH_LOGIN }

/** The gate for this page: stale once the login's fresh window (`/v1/me`'s hint) has
 * passed, checked again by a timer at its end, or once the server refused an answer as
 * `login_stale` (then the refusal's own path). A server that names no window leaves it
 * open until such a refusal. A fresh login loads the page again, which reads `/v1/me`. */
function useLoginGate(operator: Operator | null): [LoginGate, (href: string | null) => void] {
  const until = operator?.loginFreshUntil
  const [now, setNow] = useState(() => Date.now())
  const [refused, setRefused] = useState<string | null>(null)
  useEffect(() => {
    if (until === undefined) return
    const left = until - Date.now()
    if (left <= 0) { setNow(Date.now()); return }
    const timer = setTimeout(() => setNow(Date.now()), Math.min(left + 50, 2 ** 31 - 1))
    return () => clearTimeout(timer)
  }, [until])
  const href = operator?.freshLogin ?? FRESH_LOGIN
  const gate = { stale: refused !== null || (until !== undefined && now >= until), href: refused ?? href }
  return [gate, (login) => setRefused(login ?? href)]
}

/** The red circle with a white number: the posts new since the operator last
 * opened the thread; nothing for none. */
export function NewBadge({ n }: { n: number }) {
  return n > 0 ? <span className="asks__new" aria-label={`${n} new`}>{n}</span> : null
}

/** An approval that was posted with no answers of its own reads go / no-go
 * (RT-6.11); a question with none has no fixed answer, so none is drawn. The
 * console never makes up answers. */
const APPROVAL_ANSWERS = ["go", "no-go"]
const KEYS = ["A", "B", "C", "D"]

export function answersOf(ask: Ask): string[] {
  if (ask.answers && ask.answers.length > 0) return ask.answers
  return ask.kind === "approval" ? APPROVAL_ANSWERS : []
}

/** The state column after an answer: "answered: go" for two answers (the word),
 * "answered: A" for more (the key cap), "answered" when the answer was a reply or
 * the bus did not say which one. */
export function answeredText(ask: Ask): string {
  const list = answersOf(ask)
  const at = ask.chosen == null ? -1 : list.indexOf(ask.chosen)
  if (at < 0) return "answered"
  return list.length > 2 ? `answered: ${KEYS[at]}` : `answered: ${list[at]}`
}

/** The asks (#285): one row each with "for you" (the strongest mark, in every
 * view) or "may answer" (weaker), the need with agent, home, asked human and kind
 * below it, the age, the state ("answered: go" replaces it once answered), and the
 * thread button with its post count and the red count of replies by others since
 * the operator last opened the thread. A click on the
 * row unfolds it: the need's decision, the answer box and "Chat with agent". Asks
 * older than 24 h are expired; those of an agent without fresh presence "agent
 * gone" (RT-6.43 step 6). The answer buttons send (RT-6.43 step 14) only where the server
 * says the console may answer (`consoleAnswer`: an ask over NATS, whole, open, of a
 * reachable agent on 0.111.0 or later); elsewhere they are disabled and say where to
 * answer (whyNotHere). The need is plain text, never markup. */
export function Asks({ api, asks, cards = [], reads = {}, operator = null, onThread, notices = null,
  onAnswered = () => {}, focus = null, loaded = true, onClearFocus = () => {}, prefs = DEFAULT_PREFS,
  onPrefs = () => {} }: {
  api: ConsoleApi
  /** The grouping and the folded groups, remembered per person (#800). */
  prefs?: Prefs
  onPrefs?: (patch: Partial<Prefs>) => void
  asks: Ask[]
  /** The ask a link pointed at (#669, nav.focusOf): unfolded, marked and scrolled to
   * once; the operator may fold it again. */
  focus?: { id: string; by?: string } | null
  /** The asks were read at least once: only then is a focus that matches none "not in
   * your view" rather than "not read yet". */
  loaded?: boolean
  /** "Show all asks" under the note for a focus that matches none. */
  onClearFocus?: () => void
  /** An answer went out from here: the asks are read again (RT-6.43 step 14). */
  onAnswered?: () => void
  /** The warnings about the operator's own login key (Notices, RT-6.34): under the heading,
   * above the asks. */
  notices?: ReactNode
  /** The flock: an ask shows its agent's name as the list does (#199). */
  cards?: readonly AgentCard[]
  /** Per ask, the posts the operator had seen when the thread was last open. */
  reads?: Reads
  /** Who is looking: their own posts in a thread never count as new. */
  operator?: Operator | null
  onThread: (ask: Ask) => void
}) {
  const rows = [...asks].sort((a, b) =>
    Number(b.forMe) - Number(a.forMe) || a.at - b.at)
  const counts = useCounts(api, asks, operator)
  const [login, loginStale] = useLoginGate(operator)
  const focused = focusedAsk(rows, focus)
  const focusKey = focused ? askKey(focused) : null
  const [unfolded, setUnfolded] = useState<ReadonlySet<string>>(
    () => (focusKey ? new Set([focusKey]) : new Set()))
  const toggle = (key: string) => setUnfolded((was) => toggled(was, key))
  // a link's ask unfolds and comes into view once, when it is first found: a later
  // read of the asks leaves the operator's folding alone
  const focusRow = useRef<HTMLLIElement | null>(null)
  const shown = useRef<string | null>(null)
  useEffect(() => {
    if (focusKey === null || shown.current === focusKey) return
    shown.current = focusKey
    setUnfolded((was) => (was.has(focusKey) ? was : new Set([...was, focusKey])))
    const row = focusRow.current
    const frame = window.requestAnimationFrame(() => { row?.scrollIntoView?.({ block: "start", behavior: "smooth" }) })
    // a cancelled scroll is not shown yet: the next run (React runs an effect twice in
    // development) scrolls again
    return () => { window.cancelAnimationFrame(frame); shown.current = null }
  }, [focusKey])
  const missing = focus !== null && loaded && focused === null
  return (
    <>
      <AsksHead rows={rows} prefs={prefs} onPrefs={onPrefs} />
      {notices}
      {missing && (
        <div className="asks__missing" role="status">
          <span>The ask you followed is not in your view: it was answered and ended, it is outside
            your scope, or it is not yours to see.</span>
          <button type="button" className="linkish asks__missing-all" onClick={onClearFocus}>Show all asks</button>
        </div>
      )}
      <AskGroups groups={groupAsks(rows, prefs.asksBy)} prefs={prefs} onPrefs={onPrefs} focusKey={focusKey}
        empty={rows.length === 0}
        row={(ask) => {
          const key = askKey(ask)
          const count = counts[key]
          const fresh = freshOf(count, reads, ask.id)
          return (
            <AskRow key={key} ask={ask} cards={cards} open={unfolded.has(key)} onToggle={() => toggle(key)} onThread={onThread}
              total={count?.total} fresh={fresh} item={itemProps(key === focusKey, focusRow)}>
              <Unfolded api={api} ask={ask} fresh={fresh}
                onThread={onThread} onAnswered={onAnswered} who={operator?.username ?? null}
                login={login} onLoginStale={loginStale} />
            </AskRow>
          )
        }} />
    </>
  )
}

/** The page's head: how many asks are open, where an answer goes, and Group by (#800). */
function AsksHead({ rows, prefs, onPrefs }: {
  rows: readonly Ask[]
  prefs: Prefs
  onPrefs: (patch: Partial<Prefs>) => void
}) {
  // No operator anchor yet (RT-6.43 step 6): "for you" is n/a, never guessed from a name.
  const unmarked = rows.some((a) => a.forMe === null)
  const open = rows.filter((a) => a.end === "open" || a.end === "expired").length
  return (
    <div className="page-head">
      <div className="page-head__title">
        <h1>Asks</h1>
        <span className="page-head__sub">
          {open} open · answer here where an ask shows its buttons (an ask over NATS of an agent
          on release 0.111.0 or later), else in the chat; an answer here goes out under your own
          name and counts like your reaction in the chat. The console shows an ask until the agent
          ends it.
          {unmarked && <> "For you" is n/a until your own credential on the bus gives your anchor.</>}
        </span>
      </div>
      <AskGroupBy prefs={prefs} onPrefs={onPrefs} />
    </div>
  )
}

/** Group by (#800): the Progress page's control, here for the asks. */
function AskGroupBy({ prefs, onPrefs }: { prefs: Prefs; onPrefs: (patch: Partial<Prefs>) => void }) {
  return (
    <div className="seg" role="group" aria-label="Group the asks by">
      <span className="seg__label">Group by</span>
      {(Object.keys(GOAL_BY_LABEL) as GoalBy[]).map((id) => (
        <button key={id} type="button" aria-pressed={prefs.asksBy === id}
          className={"seg__btn" + (prefs.asksBy === id ? " seg__btn--on" : "")}
          onClick={() => onPrefs({ asksBy: id })}>{GOAL_BY_LABEL[id]}</button>
      ))}
    </div>
  )
}

/** The asks in their groups (#800), each folding, with its count and how many wait on the
 * operator; a group with one that waits on them stays open. */
function AskGroups({ groups, prefs, onPrefs, focusKey, empty, row }: {
  groups: AskGroup[]
  prefs: Prefs
  onPrefs: (patch: Partial<Prefs>) => void
  focusKey: string | null
  empty: boolean
  row: (ask: Ask) => ReactNode
}) {
  return (
    <section className="panel asks" aria-label="Asks">
      {groups.map((group) => {
        const held = (g: AskGroup) => askGroupHeld(g, focusKey)
        const folded = askGroupFolded(prefs, group, focusKey)
        const yours = group.asks.filter(waitsOnYou).length
        const fold = askFoldKey(prefs.asksBy, group.key)
        return (
          <div key={group.key} className="asks__group" role="group" aria-label={group.label}>
            {prefs.asksBy !== "none" && (
              <button type="button" className="asks__group-head" aria-expanded={!folded}
                disabled={held(group)}
                title={held(group) ? "Stays open: an ask in it waits on you, or a link points at it"
                  : prefs.asksBy === "repo" ? "The repository each agent states itself" : undefined}
                onClick={() => onPrefs({ asksFolded: { ...prefs.asksFolded, [fold]: !folded } })}>
                <span className={"asks__chev" + (folded ? "" : " asks__chev--open")} aria-hidden="true">›</span>
                <span className="asks__group-name">{group.label}</span>
                <span className="muted small">{group.asks.length} {group.asks.length === 1 ? "ask" : "asks"}
                  {yours > 0 && <> · <span className="chip chip--for-me">{yours} for you</span></>}</span>
              </button>
            )}
            {!folded && <ul className="asks__list">{group.asks.map(row)}</ul>}
          </div>
        )
      })}
      {empty && <p className="asks__empty">No ask is open.</p>}
    </section>
  )
}

/** One ask's row and, unfolded, its detail (the children). */
function AskRow({ ask, cards, open, onToggle, onThread, total, fresh, item, children }: {
  ask: Ask
  onThread: (ask: Ask) => void
  cards: readonly AgentCard[]
  open: boolean
  onToggle: () => void
  total: number | undefined
  fresh: number
  item: ReturnType<typeof itemProps>
  children: ReactNode
}) {
  return (
    <li {...item}>
      <div className="asks__row" role="button" tabIndex={0} aria-expanded={open}
        onClick={onToggle}
        onKeyDown={(e) => {
          if (e.target === e.currentTarget && (e.key === "Enter" || e.key === " ")) {
            e.preventDefault()
            onToggle()
          }
        }}>
        <span className="asks__chip">
          {ask.forMe === null && <span className="muted" title="no operator anchor until the login's own record has arrived">n/a</span>}
          {ask.forMe && <span className="chip chip--for-me" title="asked human: you">for you</span>}
          {!ask.forMe && ask.mayAnswer &&
            <span className="chip chip--may-answer" title="an agent whose owner or trusts name you">may answer</span>}
        </span>
        <span className="asks__main">
          <span className="asks__need">{ask.need}</span>
          <span className="asks__meta small muted">
            <AgentLabel name={askerName(ask, cards)} /> · {ask.home} · asked{" "}
            {ask.human ?? "no listed human"} · {ask.kind}
            {overNats(ask) && <> · <span title="asked over NATS; answer it here where its buttons show, else on its copy in Mattermost">over NATS</span></>}
          </span>
        </span>
        <span className="asks__age num muted">{since(ask.at)}</span>
        <span className="asks__state">
          {ask.end === "expired"
            ? <span className="chip chip--expired" title="older than 24 h, a yes approves nothing">expired</span>
            : ask.end === "open" ? <span className="chip chip--open">open</span>
            : answeredText(ask)}
          {ask.agentGone && <span className="chip chip--expired" title="no fresh presence of the asking agent">agent gone</span>}
        </span>
        <button type="button" className="asks__thread" title="Open the thread"
          aria-label={`Thread, ${total ?? "n/a"} posts, ${fresh} new`}
          onClick={(e) => { e.stopPropagation(); onThread(ask) }}>
          <SpeechBubbleIcon />
          <span className="num">{total ?? "–"}</span>
          <NewBadge n={fresh} />
        </button>
      </div>
      {open && children}
    </li>
  )
}

/** A row's item: the ask a link pointed at (#669) is marked, current, and held for
 * the scroll. */
function itemProps(focused: boolean, ref: MutableRefObject<HTMLLIElement | null>) {
  return focused
    ? { className: "asks__item asks__item--focus", ref, "aria-current": "true" as const }
    : { className: "asks__item" }
}

/** The ask a link points at among the rows (#669): the one with that id and asker,
 * or with the id alone when the link names no asker; null when none is in view. */
export function focusedAsk(rows: readonly Ask[], focus: { id: string; by?: string } | null): Ask | null {
  if (focus === null) return null
  return rows.find((a) => a.id === focus.id && (focus.by === undefined || a.by === focus.by)) ?? null
}

/** The card's texts in the design's order, each with its caption above it. */
const CARD_PARTS = [["Context", "context"], ["Recommendation", "recommendation"], ["Where", "where"]] as const

/** What the unfolded row shows of an ask: its card (Context, Recommendation, Where,
 * each with its caption above the text; an empty one is left out with its caption),
 * the answer box with the decision's wording and the ask's own answers. The API
 * hands the card only to the asked human and to those the asking agent trusts
 * ("may answer"), who also get the answer box; everybody else reads the title and
 * the answers an approval always has (go / no-go) as plain text. Context,
 * recommendation and where are the ask's Markdown, rendered inert (#519,
 * markdown.tsx); the decision's wording, which an approval counts for, is plain
 * text exactly as written, white space and line breaks kept. Long texts wrap,
 * never cut. The box's buttons send where the console may answer (AnswerHere); while
 * the login is too old for an answer, "Log in again" stands in their place (LoginAgain).
 * "Chat with agent" comes last, below the card, at its left edge. */
export function Unfolded({ api, ask, fresh, onThread, onAnswered = () => {}, who = null,
  login = FRESH_GATE, onLoginStale = () => {} }: {
  api: ConsoleApi
  ask: Ask
  fresh: number
  onThread: (ask: Ask) => void
  onAnswered?: () => void
  /** The operator's username, which an answer goes out as (the server takes it from the login). */
  who?: string | null
  /** Whether the login is too old to answer here, and the way to a fresh one. */
  login?: LoginGate
  /** The server refused an answer as `login_stale`, with the path of a fresh login. */
  onLoginStale?: (href: string | null) => void
}) {
  const mine = ask.forMe === true || ask.mayAnswer === true
  const answered = ask.end === "answered"
  const list = answersOf(ask)
  return (
    <div className="asks__unfolded">
      <div className="asks__unfolded-main">
        {CARD_PARTS.map(([caption, key]) => {
          const text = ask[key]?.trim()
          return text ? (
            <div key={key} className="asks__part">
              <p className="small muted asks__caption">{caption}</p>
              <Markdown className="asks__text" text={text} />
            </div>
          ) : null
        })}
        {mine && !answered && <AnswerBox api={api} ask={ask} answers={list} onAnswered={onAnswered} who={who}
          login={login} onLoginStale={onLoginStale} />}
        {(!mine || answered) && list.length > 0 && <AnswersText ask={ask} answers={list} />}
        {answered && <p className="muted">{answeredText(ask)}; the answer stands in the thread.</p>}
        {!mine && <p className="muted">This ask is not meant for you; you read it.</p>}
      </div>
      <button type="button" className="asks__chat" onClick={() => onThread(ask)}>
        Chat with agent <NewBadge n={fresh} />
      </button>
    </div>
  )
}

/** The answer box of an ask the operator may answer: the decision's wording an approval
 * counts for, plain text exactly as written; for whom it is meant; the answers as buttons
 * that send (AnswerHere) where the console may answer, else disabled with the reason. Where
 * they would send but the login is too old, "Log in again" stands in their place. */
function AnswerBox({ api, ask, answers, onAnswered, who, login, onLoginStale }: {
  api: ConsoleApi
  ask: Ask
  answers: string[]
  onAnswered: () => void
  who: string | null
  login: LoginGate
  onLoginStale: (href: string | null) => void
}) {
  const expired = ask.end === "expired"
  const decision = ask.decision?.trim() ?? ""
  const here = canAnswer(ask)
  return (
    <div className="asks__box" aria-label="Answer">
      {ask.kind === "approval" && (decision
        ? <div className="asks__counts">
            <p>This counts as your approval of:</p>
            <p className="asks__text asks__decision">{ask.decision}</p>
          </div>
        : <p className="asks__counts muted">The ask states no decision of its own; read its thread before you answer.</p>
      )}
      {!ask.forMe && ask.human &&
        <p className="muted small">Meant for {ask.human}; you may answer because the asking agent trusts you.</p>}
      {!expired && answers.length > 0 && (!here
        ? <AnswerButtons answers={answers} why={whyNotHere(ask)} />
        : login.stale ? <LoginAgain href={login.href} />
        : <AnswerHere api={api} ask={ask} answers={answers} onAnswered={onAnswered} who={who}
            onLoginStale={onLoginStale} />)}
      {(expired || !here) && <p className="muted small asks__why">
        {expired ? "Expired: older than 24 hours, an answer approves nothing."
          : `Disabled: ${whyNotHere(ask)}.`}
      </p>}
    </div>
  )
}

/** Whether the console may answer this ask here (RT-6.43 step 14): the server said so for
 * it (an ask over NATS, whole, open, of a reachable agent on a release that reads console
 * answers) and gave its card hash. A hint: the server checks every point again. */
export function canAnswer(ask: Ask): boolean {
  return ask.consoleAnswer === true && (ask.cut !== true || ask.full === true) && typeof ask.cardSha256 === "string"
    && ask.cardSha256.length === 64 && ask.end === "open"
    && (ask.forMe === true || ask.mayAnswer === true)
}

/** Why an ask's buttons are disabled, and where to answer instead. */
export function whyNotHere(ask: Ask): string {
  if (!isNatsPostId(ask.id)) return "an ask in Mattermost is answered in the chat"
  if (ask.consoleAnswer === undefined) return answerDisabled(ask)   // a server before console answers
  if (ask.cut && ask.full !== true) return "the console does not hold this ask's whole wording: answer it in Mattermost"
  if (ask.agentGone) return "the asking agent is gone, so an answer would be lost: answer in Mattermost"
  return "the asking agent's release does not take answers from the console: answer in Mattermost"
}

/** The choice an answer at position `at` sends (docs/protocol.md): go or no for two
 * answers (the first or the second), A to D by position for three or four. */
export function choiceOf(answers: readonly string[], at: number): AnswerChoice {
  if (answers.length === 2) return at === 0 ? "go" : "no"
  return (["A", "B", "C", "D"] as const)[at]
}

/** What a refusal of the server (its `state`) means for the person. */
export const REFUSED: Record<string, string> = {
  card: "The ask changed since this page showed it. It is read again: check it and answer again.",
  choice: "That answer is not one this ask offers.",
  ambiguous: "Another agent lists the same ask: answer it in the chat.",
  cut: "The console does not hold this ask's whole wording: answer it in Mattermost.",
  agent_gone: "The asking agent is gone, so an answer now would be lost.",
  agent_release: "The asking agent's release does not take answers from the console: answer in Mattermost.",
  expired: "Older than 24 hours: an answer approves nothing.",
  unknown: "This ask is no longer open for you.",
  rate: "Too many answers in a short time: wait a few seconds and try again.",
  unavailable: "The console has no connection to the bus right now: nothing was sent.",
  cross_site: "Refused as a request from another site: nothing was sent.",
  body: "The console refused the request's form: reload the page and answer again.",
  media_type: "The console refused the request's form: reload the page and answer again.",
}

export type Outcome =
  | { kind: "sent" | "confirmed" }
  | { kind: "refused"; text: string; login: string | null }
  | { kind: "unsure"; text: string }

/** What the answer buttons hold: the picked answer's position and the card hash it was
 * picked on, a send under way, and what the last send came to. */
export interface AnswerState { picked: number | null; card: string | null; busy: boolean; outcome: Outcome | null }
export type AnswerAction =
  | { type: "pick"; at: number; card?: string } | { type: "cancel" } | { type: "sending" }
  | { type: "card"; card: string } | { type: "done"; outcome: Outcome }
export const ANSWER_START: AnswerState = { picked: null, card: null, busy: false, outcome: null }

const sentAlready = (s: AnswerState): boolean =>
  s.outcome?.kind === "sent" || s.outcome?.kind === "confirmed"

/** The buttons' steps, pure: a pick only marks an answer and the card it was made on
 * (nothing is sent), Cancel clears it, Send marks the send under way, its end records the
 * outcome and clears the pick. A pick or a Cancel while a send runs, or a pick after one
 * went out, changes nothing. A new card (the ask's wording read again and changed) clears
 * a pick made on the old one: the person decides again on what is shown now. */
export function answerStep(s: AnswerState, a: AnswerAction): AnswerState {
  switch (a.type) {
    case "pick": return s.busy || sentAlready(s) ? s : { ...s, picked: a.at, card: a.card ?? null, outcome: null }
    case "cancel": return s.busy ? s : { ...s, picked: null, card: null }
    case "card": return s.picked === null || s.busy || s.card === a.card ? s : { ...s, picked: null, card: null }
    case "sending": return s.picked === null || s.busy ? s : { ...s, busy: true }
    case "done": return { picked: null, card: null, busy: false, outcome: a.outcome }
  }
}

/** A held Enter must not pass both steps: focus moves to Send on the pick, and the key's
 * repeat would click it. A repeated key press on Send does nothing. */
export function holdKeyRepeat(e: { repeat: boolean; preventDefault: () => void }): void {
  if (e.repeat) e.preventDefault()
}

/** Send the answer at position `at` (the choice by position, and the card hash the pick was
 * made on, else the one the server gave), and say what came of it. A refusal names its reason; a stale login carries the
 * link to log in again; a 401 means the session ended (the page goes to the login); a
 * failure after the request left may or may not have reached the server, and a second
 * try within a minute is never sent twice. */
export async function sendAnswer(api: ConsoleApi, ask: Ask, answers: readonly string[],
                                 at: number, card: string | null = null): Promise<Outcome> {
  try {
    return { kind: await api.answerAsk(card ? { ...ask, cardSha256: card } : ask, choiceOf(answers, at)) }
  } catch (err) {
    if (err instanceof AnswerRefused) {
      return err.state === "login_stale"
        ? { kind: "refused", login: err.login,
            text: "Your login is older than 10 minutes: log in again to answer." }
        : { kind: "refused", login: null, text: REFUSED[err.state] ?? `Not sent (${err.state}).` }
    }
    if (err instanceof SignedOutError) {
      return { kind: "refused", login: null,
               text: "Your console session ended: the page goes to the login. Nothing was sent." }
    }
    return { kind: "unsure",
             text: "The answer may not have been sent: try again (the same answer within a minute is not sent twice)." }
  }
}

/** The answer buttons that send (RT-6.43 step 14): a click picks an answer, a second
 * step sends it, so a stray click approves nothing. What went out, and what the server
 * refused, is said below the buttons; a login older than 10 minutes gets the link to log
 * in again first. Who answers is never sent: the server takes it from the login. Focus
 * goes to Send once an answer is picked, and back to that answer after Send or Cancel.
 * A `login_stale` refusal turns the page's login gate (onLoginStale): "Log in again"
 * then stands in place of the buttons in every answer box. */
function AnswerHere({ api, ask, answers, onAnswered, who, onLoginStale }: {
  api: ConsoleApi
  ask: Ask
  answers: string[]
  onAnswered: () => void
  who: string | null
  onLoginStale: (href: string | null) => void
}) {
  const [state, dispatch] = useReducer(answerStep, ANSWER_START)
  const buttons = useRef<(HTMLButtonElement | null)[]>([])
  const sendButton = useRef<HTMLButtonElement | null>(null)
  const status = useRef<HTMLDivElement | null>(null)
  const last = useRef<number | null>(null)
  const card = ask.cardSha256 ?? ""
  useEffect(() => { dispatch({ type: "card", card }) }, [card])
  useEffect(() => {
    if (state.picked !== null) sendButton.current?.focus()
    else if (state.busy || last.current === null) return
    else if (sentAlready(state)) status.current?.focus()   // the buttons are disabled now
    else buttons.current[last.current]?.focus()
  }, [state])
  const send = async (at: number, pickedOn: string | null) => {
    dispatch({ type: "sending" })
    const outcome = await sendAnswer(api, ask, answers, at, pickedOn)
    dispatch({ type: "done", outcome })
    if (outcome.kind === "refused" && outcome.login) onLoginStale(outcome.login)
    if (outcome.kind !== "refused" || outcome.text === REFUSED.card) onAnswered()
  }
  return (
    <AnswerView answers={answers} state={state} buttons={buttons} sendButton={sendButton} status={status} who={who}
      onPick={(at) => { last.current = at; dispatch({ type: "pick", at, card }) }}
      onSend={(at) => { void send(at, state.card) }}
      onCancel={() => dispatch({ type: "cancel" })} />
  )
}

/** What the answer buttons show for a state (AnswerHere keeps the state). */
export function AnswerView({ answers, state, buttons, sendButton, status, who = null, onPick, onSend, onCancel }: {
  answers: readonly string[]
  state: AnswerState
  buttons?: { current: (HTMLButtonElement | null)[] }
  sendButton?: { current: HTMLButtonElement | null }
  status?: { current: HTMLDivElement | null }
  /** The operator's username, which the answer goes out as. */
  who?: string | null
  onPick: (at: number) => void
  onSend: (at: number) => void
  onCancel: () => void
}) {
  const { picked, busy, outcome } = state
  const sent = sentAlready(state)
  const as = who ? `as ${who}` : "under your name"
  return (
    <>
      <div className={`asks__answers asks__answers--${answers.length === 2 ? "side" : "stack"}`}>
        {answers.map((a, i) => (
          <button key={i} type="button" disabled={busy || sent} aria-pressed={picked === i}
            ref={(el) => { if (buttons) buttons.current[i] = el }}
            onClick={() => onPick(i)}>
            {answers.length > 2 && <kbd className="asks__key">{KEYS[i]}</kbd>}<span>{a}</span>
          </button>
        ))}
      </div>
      {picked !== null && !sent && (
        <div className="asks__confirm" role="group" aria-label="Send the answer">
          <p className="small">
            Send “{answers[picked]}”? It goes out {as} and counts like your reaction in the
            chat; the agent's server decides whether it approves.
          </p>
          <button type="button" disabled={busy} ref={(el) => { if (sendButton) sendButton.current = el }}
            onKeyDown={holdKeyRepeat} onClick={() => onSend(picked)}>Send</button>
          <button type="button" disabled={busy} onClick={onCancel}>Cancel</button>
        </div>
      )}
      {/* One live region, there from the start, so its new text is announced; focus goes here
          after a send, since the buttons are disabled then. */}
      <div role="status" tabIndex={-1} ref={(el) => { if (status) status.current = el }}>
        {outcome?.kind === "confirmed" && <p className="small asks__why">Answered: the agent took it.</p>}
        {outcome?.kind === "sent" && <p className="small asks__why">
          Sent {as}. The agent has not shown it yet; its server decides whether it counts.</p>}
        {outcome?.kind === "unsure" && <p className="small asks__why">{outcome.text}</p>}
      </div>
      {outcome?.kind === "refused" && <p className="small asks__why" role="alert">
        {outcome.text}{outcome.login && <> <a className="link" href={loginHref(outcome.login)}>Log in again</a></>}</p>}
    </>
  )
}

/** In place of the answer buttons while the login is too old to answer (RT-6.43 step 14):
 * what is missing, why, and the way to a fresh login, as the box's one action. */
export function LoginAgain({ href }: { href: string }) {
  return (
    <div className="asks__login" role="status">
      <p className="asks__login-title">Log in again to answer</p>
      <p className="small">
        An answer from the console needs a Keycloak login of the last 10 minutes, and yours
        is older. Keycloak asks for your password again; then open this ask and answer.
      </p>
      <a className="asks__login-go" href={loginHref(href)}>Log in again</a>
    </div>
  )
}

/** Exactly two answers stand side by side, without letters; more stand below each
 * other with a key cap A to D and the full text. Disabled, with the reason. */
function AnswerButtons({ answers, why }: { answers: string[]; why: string }) {
  if (answers.length === 2) {
    return (
      <div className="asks__answers asks__answers--side">
        {answers.map((a, i) => <button key={i} type="button" disabled title={why}>{a}</button>)}
      </div>
    )
  }
  return (
    <div className="asks__answers asks__answers--stack">
      {answers.map((a, i) => (
        <button key={i} type="button" disabled title={why}>
          <kbd className="asks__key">{KEYS[i]}</kbd><span>{a}</span>
        </button>
      ))}
    </div>
  )
}

/** The answers as plain text, for a reader who may not answer and for an answered
 * ask; the picked one in bold. */
function AnswersText({ ask, answers }: { ask: Ask; answers: string[] }) {
  return (
    <div className="asks__plain">
      <p className="small muted">Answers</p>
      <ul>
        {answers.map((a, i) => (
          <li key={i}>
            {answers.length > 2 && <kbd className="asks__key">{KEYS[i]}</kbd>}
            {a === ask.chosen ? <strong>{a}</strong> : a}
          </li>
        ))}
      </ul>
    </div>
  )
}
