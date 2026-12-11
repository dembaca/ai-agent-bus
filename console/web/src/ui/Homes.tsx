import { useCallback, useEffect, useState, type ReactNode } from "react"
import type { AgentCard, AgentsBy, ConsoleApi, HomeAct, HomeAgents, HomeRecord, HomesAnswer, JoinEntry, Operator } from "../api/types"
import { SignedOutError } from "../api/http"
import "./Homes.css"

/** A home's name: `[a-z0-9][a-z0-9_-]{0,63}` (the login service's rule). */
export const HOME_NAME = /^[a-z0-9][a-z0-9_-]{0,63}$/

export const OFF_TEXT = "The Homes page is off on this console: its operator has not set the login service's address."
export const RUN_TEXT = "Run it in your own shell on the host, not inside a sandbox and not through an agent."
export const NO_RECORD_TEXT =
  "This console has no DNS name: ask your operator for the fingerprint by another way than this console."
export const RETIRE_TEXT = "Retire this home? This cannot be undone."

/** A person by name; a missing name falls back to the sub's first 8 characters and "…". */
export function personName(names: Record<string, string>, sub: string): string {
  return names[sub] ?? (sub.length > 8 ? sub.slice(0, 8) + "…" : sub)
}

/** Usernames from a field: comma or space separated, empty parts dropped. */
export function namesOf(text: string): string[] {
  return text.split(/[\s,]+/).filter((n) => n !== "")
}

/** A home's state word: active, halted or retired. */
export function stateOf(home: HomeRecord): "active" | "halted" | "retired" {
  return home.retired ? "retired" : home.halt ? "halted" : "active"
}

/** What the owner typed behind a home's Edit; `purpose` left out shows the current one. */
export interface Draft { members: string; why: string; to: string; purpose?: string }
const EMPTY: Draft = { members: "", why: "", to: "" }

type Act = (body: HomeAct) => void

export const DEBUG_CATEGORIES = ["wake", "identity", "sig", "asks", "calls", "props", "crown"] as const
export const DEBUG_DURATIONS: readonly { sec: number; label: string }[] = [
  { sec: 900, label: "15 min" }, { sec: 3600, label: "1 h" }, { sec: 14400, label: "4 h" }, { sec: 86400, label: "24 h" },
]
export const AGENTS_BIND_TEXT =
  "These settings bind only the agents that trust this home's owner, and only their sessions over NATS on 0.115.0 or later read them."
export const MANDATE_TEXT =
  "A halt or a retirement of this home ends a mandate. It holds 7 days by default, at most 30."

/** What the owner has typed in the Agents section; a field left out shows the current setting. */
export interface AgentsDraft {
  mode?: "direct" | "coordinator"
  mHome?: string
  until?: string
  note?: string
  cats?: string[]
  forSec?: number
}
const AGENTS_EMPTY: AgentsDraft = {}

/** "set by <name> <time>" for a setting's record, or "not set". */
export function setBy(who: AgentsBy | undefined): string {
  // `by` is the setter's username as the login service wrote it, no sub to look up
  return who ? `set by ${who.by} ${who.at}` : "not set"
}

/** The categories of a debug setting that has not run out at `now` (ms). */
export function debugNow(agents: HomeAgents | undefined, now: number): string[] {
  const d = agents?.debug
  return d && Date.parse(d.until) > now ? d.categories : []
}

interface SettingProps {
  h: string
  a: HomeAgents | undefined
  d: AgentsDraft
  set: (patch: Partial<AgentsDraft>) => void
  onAct: Act
}

/** "home until day, note" of a mandate. */
function mandateText(m: NonNullable<HomeAgents["mandate"]>): string {
  return `${m.home}${m.until ? ` until ${m.until}` : ""}${m.note ? `, ${m.note}` : ""}`
}

function AskModeSetting({ h, a, d, set, onAct }: SettingProps) {
  const mode = d.mode ?? a?.ask_mode ?? "direct"
  return (
    <div className="homes-setting">
      <span className="homes-setting__now">Ask mode: {a?.ask_mode ?? "not set"} ({setBy(a?.ask_mode_by)})</span>
      <div className="homes-field">
        <select aria-label={`Ask mode of ${h}`} value={mode}
          onChange={(e) => { set({ mode: e.target.value === "coordinator" ? "coordinator" : "direct" }) }}>
          <option value="direct">direct</option>
          <option value="coordinator">coordinator</option>
        </select>
        <button type="button" aria-label={`Save the ask mode of ${h}`}
          onClick={() => { onAct({ act: "agents", home: h, ask_mode: mode }) }}>Save</button>
      </div>
    </div>
  )
}

function MandateSetting({ h, a, d, set, onAct }: SettingProps) {
  const typed = d.mHome ?? a?.mandate?.home ?? ""
  const mHome = typed.trim()
  const until = d.until ?? a?.mandate?.until ?? ""
  const note = d.note ?? a?.mandate?.note ?? ""
  const ok = HOME_NAME.test(mHome) && note.length <= 200
  const save = () => {
    const m: { home: string; until?: string; note?: string } = { home: mHome }
    if (until) m.until = until
    if (note.trim()) m.note = note.trim()
    onAct({ act: "agents", home: h, mandate: m })
  }
  return (
    <div className="homes-setting">
      <span className="homes-setting__now">
        Mandate: {a?.mandate ? `${mandateText(a.mandate)} (${setBy(a.mandate)})` : "none"}
      </span>
      <div className="homes-field">
        <input type="text" aria-label={`Home whose crown gives tasks in ${h}`} placeholder="home" value={typed}
          aria-invalid={mHome !== "" && !HOME_NAME.test(mHome)} onChange={(e) => { set({ mHome: e.target.value }) }} />
        <input type="date" aria-label={`Mandate of ${h} until (optional)`} value={until}
          onChange={(e) => { set({ until: e.target.value }) }} />
        <input type="text" maxLength={200} aria-label={`Note of the mandate of ${h} (optional)`} placeholder="note (optional)"
          value={note} onChange={(e) => { set({ note: e.target.value }) }} />
        <button type="button" disabled={!ok} aria-label={`Save the mandate of ${h}`} onClick={save}>Save</button>
        <button type="button" aria-label={`End the mandate of ${h}`}
          onClick={() => { onAct({ act: "agents", home: h, mandate: null }) }}>End mandate</button>
      </div>
      <p className="homes-note">{MANDATE_TEXT}</p>
    </div>
  )
}

function DebugSetting({ h, a, d, set, onAct, now }: SettingProps & { now: number }) {
  const live = debugNow(a, now)
  const cats = d.cats ?? live
  const forSec = d.forSec ?? 3600
  const shown = live.length > 0 && a?.debug ? `${live.join(", ")} until ${a.debug.until} (${setBy(a.debug)})` : "none"
  return (
    <div className="homes-setting">
      <span className="homes-setting__now">Debug: {shown}</span>
      <div className="homes-field">
        {DEBUG_CATEGORIES.map((c) => (
          <label key={c}><input type="checkbox" aria-label={`Debug ${c} in ${h}`} checked={cats.includes(c)}
            onChange={(e) => { set({ cats: e.target.checked ? [...cats, c] : cats.filter((x) => x !== c) }) }} /> {c}</label>
        ))}
        <select aria-label={`Debug duration for ${h}`} value={forSec}
          onChange={(e) => { set({ forSec: Number(e.target.value) }) }}>
          {DEBUG_DURATIONS.map((o) => <option key={o.sec} value={o.sec}>{o.label}</option>)}
        </select>
        <button type="button" disabled={cats.length === 0} aria-label={`Save the debug setting of ${h}`}
          onClick={() => { onAct({ act: "agents", home: h, debug: { categories: cats, for_sec: forSec } }) }}>Save</button>
        <button type="button" aria-label={`Switch debug off in ${h}`}
          onClick={() => { onAct({ act: "agents", home: h, debug: null }) }}>Debug off</button>
      </div>
    </div>
  )
}

/** One home's agent settings: ask mode, mandate and debug. No hooks: the drafts live in the page. */
export function AgentsSection({ home, draft, setDraft, onAct, now = Date.now() }: {
  home: HomeRecord
  names?: Record<string, string>
  draft?: AgentsDraft
  setDraft?: (patch: Partial<AgentsDraft>) => void
  onAct: Act
  now?: number
}) {
  const p: SettingProps = { h: home.name, a: home.agents, d: draft ?? AGENTS_EMPTY, set: setDraft ?? (() => {}), onAct }
  return (
    <section className="homes-agents" aria-label={`Agents of ${home.name}`}>
      <h3 className="homes-add__title">Agents</h3>
      <p className="homes-note">{AGENTS_BIND_TEXT}</p>
      <AskModeSetting {...p} />
      <MandateSetting {...p} />
      <DebugSetting {...p} now={now} />
    </section>
  )
}

/** Add agents for one home: the join URL with a Copy button, the commands, and what the
 * host checks. Never a fingerprint: the host gets that from DNS or from the operator. */
export function AddAgents({ title, join }: { title: string; join: JoinEntry }) {
  const [copied, setCopied] = useState(false)
  const copy = () => {
    try {
      void navigator.clipboard.writeText(join.url).then(() => { setCopied(true) }, () => {})
    } catch { /* no clipboard here: the URL stays selectable */ }
  }
  return (
    <section className="homes-add" aria-label={title}>
      <h3 className="homes-add__title">{title}</h3>
      <div className="homes-add__row">
        <pre className="homes-code"><code>{join.url}</code></pre>
        <button type="button" onClick={copy} aria-label="Copy the join URL">{copied ? "Copied" : "Copy"}</button>
      </div>
      {join.commands.map((c) => <pre key={c} className="homes-code"><code>{c}</code></pre>)}
      <p className="homes-note">{RUN_TEXT}</p>
      <p className="homes-note">
        {join.record
          ? `The host checks this console's settings against the fingerprint your operator publishes in DNS at ${join.record}.`
          : NO_RECORD_TEXT}
      </p>
    </section>
  )
}

/** A purpose's form, the login service's rule (`directory.ValidPurpose`) and the console
 * server's: at most 200 characters (code points), no control character (Cc). */
export function purposeOk(text: string): boolean {
  return [...text].length <= 200 && !/\p{Cc}/u.test(text)
}

/** The home's purpose behind its Edit: one line, Save sets it, an empty one clears it. No hooks. */
export function PurposeSetting({ home, draft, setDraft, onAct }: {
  home: HomeRecord
  draft: Draft
  setDraft: (patch: Partial<Draft>) => void
  onAct: Act
}) {
  const h = home.name
  const text = draft.purpose ?? home.purpose ?? ""
  return (
    <div className="homes-field">
      <input type="text" className="homes-wide" maxLength={200} aria-label={`What ${h} is for`}
        placeholder="what it is for: one line people read" value={text}
        onChange={(e) => { setDraft({ purpose: e.target.value }) }} />
      <button type="button" disabled={!purposeOk(text.trim()) || text.trim() === (home.purpose ?? "")}
        aria-label={`Save what ${h} is for`}
        onClick={() => { onAct({ act: "purpose", home: h, purpose: text.trim() }) }}>Save</button>
    </div>
  )
}

/** The buttons and fields of one own home that is not retired, behind its Edit. Retiring is the
 * row's Remove. No hooks: the drafts live in the page. */
export function HomeActions({ home, draft, setDraft, onAct }: {
  home: HomeRecord
  draft: Draft
  setDraft: (patch: Partial<Draft>) => void
  onAct: Act
}) {
  const h = home.name
  const people = namesOf(draft.members)
  return (
    <div className="homes-actions">
      <div className="homes-field">
        <input type="text" aria-label={`Usernames to add or remove in ${h}`} placeholder="usernames"
          value={draft.members} onChange={(e) => { setDraft({ members: e.target.value }) }} />
        <button type="button" disabled={people.length === 0} aria-label={`Add members to ${h}`}
          onClick={() => { onAct({ act: "members", home: h, add_names: people }) }}>Add</button>
        <button type="button" disabled={people.length === 0} aria-label={`Remove members from ${h}`}
          onClick={() => { onAct({ act: "members", home: h, remove_names: people }) }}>Remove</button>
      </div>
      {home.halt ? (!home.halt.admin && (
        <div className="homes-field">
          <button type="button" aria-label={`Lift the halt of ${h}`}
            onClick={() => { onAct({ act: "lift", home: h }) }}>Lift</button>
        </div>
      )) : (
        <div className="homes-field">
          <input type="text" maxLength={200} aria-label={`Reason to halt ${h} (optional)`} placeholder="reason (optional)"
            value={draft.why} onChange={(e) => { setDraft({ why: e.target.value }) }} />
          <button type="button" aria-label={`Halt ${h}`}
            onClick={() => {
              const why = draft.why.trim()
              onAct(why ? { act: "halt", home: h, why } : { act: "halt", home: h })
            }}>Halt</button>
        </div>
      )}
      {home.offer ? (
        <div className="homes-field">
          <button type="button" aria-label={`Withdraw the offer of ${h}`}
            onClick={() => { onAct({ act: "withdraw", home: h }) }}>Withdraw</button>
        </div>
      ) : (
        <div className="homes-field">
          <input type="text" aria-label={`Username to hand ${h} over to`} placeholder="username"
            value={draft.to} onChange={(e) => { setDraft({ to: e.target.value }) }} />
          <button type="button" disabled={draft.to.trim() === ""} aria-label={`Hand ${h} over`}
            onClick={() => { onAct({ act: "handover", home: h, to: draft.to.trim() }) }}>Hand over</button>
        </div>
      )}
    </div>
  )
}

type ChipKind = "ok" | "wait" | "idle"

/** A state word as a chip (the canvas's chips: green, orange, grey). */
export function Chip({ kind, children }: { kind: ChipKind; children: ReactNode }) {
  return <span className={`homes-chip homes-chip--${kind}`}>{children}</span>
}

/** A home's state as a chip: active, halted (with its reason, and whether an administrator
 * halted it) or retired. */
export function StateChip({ home }: { home: HomeRecord }) {
  const state = stateOf(home)
  const kind: ChipKind = state === "active" ? "ok" : state === "halted" ? "wait" : "idle"
  return (
    <Chip kind={kind}>
      {state}
      {state === "halted" && home.halt?.why ? `: ${home.halt.why}` : ""}
      {state === "halted" && home.halt?.admin ? " (by an administrator)" : ""}
    </Chip>
  )
}

/** "no agent yet", "1 agent", "n agents"; null where the console does not know (a person
 * outside the operators group reads no agents). */
export function agentsText(count: number | undefined): string | null {
  if (count === undefined) return null
  return count === 0 ? "no agent yet" : count === 1 ? "1 agent" : `${count} agents`
}

/** The chat mirror's summary: the bound chat, or none. Its live state is a later step. */
export function mirrorText(home: HomeRecord): string {
  const bound = Object.keys(home.bindings ?? {})
  return bound.length === 0 ? "no chat channel" : bound.map((b) => b === "mattermost" ? "Mattermost" : b).join(", ")
}

/** One own home as the canvas's compact row: name, state and agents, the three summary cells
 * (chat mirror, ask mode, mandate), Edit and Remove; its forms open below on Edit. No hooks. */
export function HomeRow({ home, names, agents, open, onEdit, onAct, confirm, onAddAgent, children }: {
  home: HomeRecord
  names: Record<string, string>
  agents?: number
  open: boolean
  onEdit: () => void
  onAct: Act
  confirm: (text: string) => boolean
  /** Opens the "Add an agent" drawer with this home. */
  onAddAgent?: (home: string) => void
  children?: ReactNode
}) {
  const h = home.name
  const retired = stateOf(home) === "retired"
  const members = (home.members ?? []).map((m) => personName(names, m))
  const count = agentsText(agents)
  const a = home.agents
  return (
    <li className={`home-row${open ? " home-row--open" : ""}`} aria-label={`Home ${h}`}>
      <div className="home-row__main">
        <div className="home-row__id">
          <span className="home__name">{h}</span>
          {home.purpose && <span className="home-row__purpose">{home.purpose}</span>}
          <span className="home-row__sub">
            <StateChip home={home} />
            {count && <span>{count}</span>}
            <span>members: {members.length > 0 ? members.join(", ") : "none"}</span>
            {home.offer && <span>offered to {personName(names, home.offer.to)}</span>}
          </span>
        </div>
        <div className="home-row__cell">
          <span className="home-row__label">Chat mirror</span>
          <span className="home-row__value">
            <span className={`homes-dot${Object.keys(home.bindings ?? {}).length > 0 ? " homes-dot--on" : ""}`} aria-hidden="true" />
            {mirrorText(home)}
          </span>
        </div>
        <div className="home-row__cell">
          <span className="home-row__label">Ask mode</span>
          <span className="home-row__value">{a?.ask_mode ?? "not set"}</span>
        </div>
        <div className="home-row__cell">
          <span className="home-row__label">Mandate</span>
          <span className="home-row__value">{a?.mandate ? mandateText(a.mandate) : "off"}</span>
        </div>
        {!retired && (
          <div className="home-row__acts">
            {onAddAgent && <button type="button" aria-label={`Add agent to ${h}`} onClick={() => { onAddAgent(h) }}>Add agent</button>}
            <button type="button" aria-expanded={open} aria-label={`Edit ${h}`} onClick={onEdit}>Edit</button>
            <button type="button" className="homes-danger" aria-label={`Remove ${h}`}
              onClick={() => { if (confirm(RETIRE_TEXT)) onAct({ act: "retire", home: h }) }}>Remove</button>
          </div>
        )}
      </div>
      {open && !retired && <div className="home-row__edit">{children}</div>}
    </li>
  )
}

/** "Offered to you": each offered home, who offers it and its owner, with Accept and Decline.
 * The page shows it above Your homes only while something is offered. */
export function Inbox({ offered, names, onAct }: { offered: HomeRecord[]; names: Record<string, string>; onAct: Act }) {
  return (
    <section className="homes-card" aria-label="Offered to you">
      <div className="homes-card__head">
        <h2>Offered to you</h2>
        <span className="homes-card__sub">a home becomes yours once you accept it</span>
      </div>
      {offered.length === 0 ? <p className="homes-note homes-card__body">Nothing is offered to you.</p> : (
        <ul className="homes-list">
          {offered.map((home) => (
            <li key={home.name} className="home-row" aria-label={`Offered home ${home.name}`}>
              <div className="home-row__main">
                <div className="home-row__id">
                  <span className="home__name">{home.name}</span>
                  <span className="home-row__sub">
                    <span>owner {personName(names, home.owner)}</span>
                    <span>offered by {home.offer ? personName(names, home.offer.by) : "someone"}</span>
                  </span>
                </div>
                <div className="home-row__acts">
                  <button type="button" className="homes-primary" aria-label={`Accept ${home.name}`}
                    onClick={() => { onAct({ act: "accept", home: home.name }) }}>Accept</button>
                  <button type="button" aria-label={`Decline ${home.name}`}
                    onClick={() => { onAct({ act: "decline", home: home.name }) }}>Decline</button>
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

/** The create body: the name, a purpose only when one is typed, the Mattermost bridge only when
 * asked for. */
export function createAct(name: string, purpose: string, mattermost: boolean): HomeAct {
  const p = purpose.trim()
  return { act: "create", name, ...(p ? { purpose: p } : {}), ...(mattermost ? { bridges: ["mattermost"] } : {}) }
}

/** The create form behind "New home": a name, what it is for (optional), and, optionally, the
 * Mattermost bridge. */
export function CreateForm({ name, purpose = "", mattermost, onName, onPurpose = () => {}, onMattermost, onAct }: {
  name: string
  purpose?: string
  mattermost: boolean
  onName: (name: string) => void
  onPurpose?: (purpose: string) => void
  onMattermost: (on: boolean) => void
  onAct: Act
}) {
  const valid = HOME_NAME.test(name) && purposeOk(purpose.trim())
  return (
    <form className="homes-create" aria-label="Create a home" onSubmit={(e) => {
      e.preventDefault()
      if (valid) onAct(createAct(name, purpose, mattermost))
    }}>
      <label className="homes-create__field">
        <span>Name</span>
        <input type="text" aria-label="Name of the new home" placeholder="home name" value={name}
          aria-invalid={name !== "" && !HOME_NAME.test(name)} onChange={(e) => { onName(e.target.value) }} />
      </label>
      <label className="homes-create__field homes-create__field--wide">
        <span>What it is for</span>
        <input type="text" maxLength={200} aria-label="What the new home is for (optional)"
          placeholder="one line people read" value={purpose} onChange={(e) => { onPurpose(e.target.value) }} />
      </label>
      <label className="homes-create__check"><input type="checkbox" checked={mattermost}
        onChange={(e) => { onMattermost(e.target.checked) }} /> Mirror into Mattermost: the bridge sets up the channel</label>
      <button type="submit" className="homes-primary" disabled={!valid}>Create</button>
      {name !== "" && !HOME_NAME.test(name) && (
        <span className="homes-note">Lowercase letters, digits, "_" and "-"; at most 64 characters, starting with a letter or digit.</span>
      )}
    </form>
  )
}

export const ROOM_TEXT = "A home is a room: making, halting or handing one over never changes whom an agent trusts."
export const ADMIN_TEXT =
  "An administrator's acts stay on the command line (authd dir) until the log and a second administrator's consent exist: " +
  "offering a home without an owner, locking a person out, cutting or reconnecting a chat mirror, and the log."

/** "3 of 5 · you are the owner"; at the limit, that a retired home counts until its term ends;
 * that creating is off at limit 0; only the owner where the login service does not say its limit
 * (one before 0.116.0). */
export function countText(held: number | undefined, limit: number | undefined): string {
  if (limit === undefined || held === undefined) return "you are the owner"
  if (limit === 0) return "creating homes is off on this bus · you are the owner"
  if (held >= limit) return `${held} of ${limit}: the limit, a retired home counts until its term ends · you are the owner`
  return `${held} of ${limit} · you are the owner`
}

/** The Administration tab: nothing to do here yet, and why. */
export function AdminLater() {
  return (
    <section className="homes-card" aria-label="Administration">
      <div className="homes-banner">
        <Chip kind="idle">later</Chip>
        <span>{ADMIN_TEXT}</span>
      </div>
    </section>
  )
}

export type Tab = "yours" | "administration"

/** The Yours / Administration toggle, top right as in the canvas. */
export function Tabs({ tab, onTab }: { tab: Tab; onTab: (tab: Tab) => void }) {
  const tabs: [Tab, string][] = [["yours", "Yours"], ["administration", "Administration"]]
  return (
    <div role="tablist" aria-label="View" className="homes-tabs">
      {tabs.map(([id, label]) => (
        <button key={id} type="button" role="tab" aria-selected={tab === id}
          className={tab === id ? "homes-tab homes-tab--on" : "homes-tab"} onClick={() => { onTab(id) }}>{label}</button>
      ))}
    </div>
  )
}

/** A channel's name without a leading "~": the cards carry the bare name (`fleet.home_of`), the
 * mock and a host's settings may write it with one. */
const bare = (name: string) => name.replace(/^~/, "")

/** Live agents per home from the console's cards, offline ones left out; undefined without cards
 * (a person outside the operators group reads none). */
export function agentCounts(cards: AgentCard[] | undefined): ((home: string) => number) | undefined {
  if (cards === undefined) return undefined
  const by = new Map<string, number>()
  for (const c of cards) if (c.state !== "offline") by.set(bare(c.home), (by.get(bare(c.home)) ?? 0) + 1)
  return (home) => by.get(bare(home)) ?? 0
}

/** The "Your homes" card: the count line, "New home" (gone while creating is off, held back at
 * the limit), the create form behind it, and the rows. No hooks. */
export function YourHomes({ data, newOpen, onNew, form, children }: {
  data: HomesAnswer | null
  newOpen: boolean
  onNew: () => void
  form: ReactNode
  children?: ReactNode
}) {
  const limit = data?.limit
  const off = limit === 0
  const full = !off && limit !== undefined && (data?.held ?? 0) >= limit
  return (
    <section className="homes-card" aria-label="Your homes">
      <div className="homes-card__head">
        <div className="homes-card__title">
          <h2>Your homes</h2>
          <span className="homes-card__sub">{countText(data?.held, limit)}</span>
        </div>
        {!off && (
          <button type="button" className="homes-primary" aria-expanded={newOpen && !full} disabled={full}
            onClick={onNew}>New home</button>
        )}
      </div>
      {newOpen && !off && !full && <div className="homes-card__panel">{form}</div>}
      {data === null ? <p className="homes-note homes-card__body">Loading…</p> : data.owned.length === 0
        ? <p className="homes-note homes-card__body">You own no home yet.</p>
        : <ul className="homes-list">{children}</ul>}
    </section>
  )
}

/** The Homes page once `/v1/me` answered; nothing before. `cards`: the operator's live agents,
 * for the agent count per home. */
export function Homes({ api, me, cards, onAddAgent }: {
  api: ConsoleApi; me: Operator | null; cards?: AgentCard[]; onAddAgent?: (home: string) => void
}) {
  return me === null ? null : <HomesPage api={api} me={me} cards={cards} onAddAgent={onAddAgent} />
}

function HomesPage({ api, me, cards, onAddAgent }: {
  api: ConsoleApi; me: Operator; cards?: AgentCard[]; onAddAgent?: (home: string) => void
}) {
  const on = me.homes !== false
  const [data, setData] = useState<HomesAnswer | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [drafts, setDrafts] = useState<Record<string, Draft>>({})
  const [agentsDrafts, setAgentsDrafts] = useState<Record<string, AgentsDraft>>({})
  const [name, setName] = useState("")
  const [mattermost, setMattermost] = useState(false)
  const [purpose, setPurpose] = useState("")
  const [tab, setTab] = useState<Tab>("yours")
  const [newOpen, setNewOpen] = useState(false)
  const [editing, setEditing] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      setData(await api.homes())
    } catch (e: unknown) {
      if (!(e instanceof SignedOutError)) setError(e instanceof Error ? e.message : String(e))
    }
  }, [api])
  useEffect(() => { if (on) void load() }, [on, load])

  const act = useCallback((body: HomeAct) => {
    setError(null)
    void (async () => {
      try {
        await api.homesAct(body)
        if (body.act === "create") { setName(""); setPurpose(""); setMattermost(false); setNewOpen(false) }
        setDrafts((was) => "home" in body ? { ...was, [body.home]: EMPTY } : was)
        if (body.act === "agents") setAgentsDrafts((was) => ({ ...was, [body.home]: AGENTS_EMPTY }))
      } catch (e: unknown) {
        if (!(e instanceof SignedOutError)) setError(e instanceof Error ? e.message : String(e))
      }
      await load()
    })()
  }, [api, load])
  const confirm = useCallback((text: string) => {
    try { return window.confirm(text) } catch { return false }
  }, [])

  const count = agentCounts(cards)
  return (
    <>
      <div className="page-head">
        <div className="page-head__title">
          <h1>Homes</h1>
          <span className="page-head__sub">
            {tab === "yours" ? "your homes, the offers to you, and how to add agents" : "what an administrator may do, and nothing more"}
          </span>
        </div>
        {on && <Tabs tab={tab} onTab={setTab} />}
        {on && onAddAgent && (
          <button type="button" className="homes-primary" aria-label="Add agent" onClick={() => { onAddAgent("") }}>Add agent</button>
        )}
      </div>
      {!on ? <p className="homes-note">{OFF_TEXT}</p> : tab === "administration" ? <div className="homes"><AdminLater /></div> : (
        <div className="homes">
          {error && <div className="notice" role="alert"><span>{error}</span></div>}
          {data && data.offered.length > 0 && <Inbox offered={data.offered} names={data.names} onAct={act} />}
          <YourHomes data={data} newOpen={newOpen} onNew={() => { setNewOpen(!newOpen) }}
            form={<CreateForm name={name} purpose={purpose} mattermost={mattermost} onName={setName} onPurpose={setPurpose}
              onMattermost={setMattermost} onAct={act} />}>
            {data?.owned.map((home) => (
              <HomeRow key={home.name} home={home} names={data.names} agents={count?.(home.name)}
                open={editing === home.name} onEdit={() => { setEditing(editing === home.name ? null : home.name) }}
                onAct={act} confirm={confirm} onAddAgent={onAddAgent}>
                <PurposeSetting home={home} draft={drafts[home.name] ?? EMPTY} onAct={act}
                  setDraft={(patch) => { setDrafts((was) => ({ ...was, [home.name]: { ...(was[home.name] ?? EMPTY), ...patch } })) }} />
                <HomeActions home={home} draft={drafts[home.name] ?? EMPTY} onAct={act}
                  setDraft={(patch) => { setDrafts((was) => ({ ...was, [home.name]: { ...(was[home.name] ?? EMPTY), ...patch } })) }} />
                <AgentsSection home={home} names={data.names} draft={agentsDrafts[home.name]} onAct={act}
                  setDraft={(patch) => { setAgentsDrafts((was) => ({ ...was, [home.name]: { ...(was[home.name] ?? AGENTS_EMPTY), ...patch } })) }} />
              </HomeRow>
            ))}
          </YourHomes>
          <p className="homes-note">{ROOM_TEXT}</p>
        </div>
      )}
    </>
  )
}
