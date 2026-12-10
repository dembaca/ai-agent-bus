import { useCallback, useEffect, useState } from "react"
import type { AgentsBy, ConsoleApi, HomeAct, HomeAgents, HomeRecord, HomesAnswer, JoinEntry, Operator } from "../api/types"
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

export interface Draft { members: string; why: string; to: string }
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

/** The buttons and fields of one own home that is not retired. No hooks: the drafts live in the page. */
export function HomeActions({ home, draft, setDraft, onAct, confirm }: {
  home: HomeRecord
  draft: Draft
  setDraft: (patch: Partial<Draft>) => void
  onAct: Act
  confirm: (text: string) => boolean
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
      <div className="homes-field">
        <button type="button" className="homes-danger" aria-label={`Retire ${h}`}
          onClick={() => { if (confirm(RETIRE_TEXT)) onAct({ act: "retire", home: h }) }}>Retire</button>
      </div>
    </div>
  )
}

/** One own home: name and owner, state, members, bridges, an offer out, and its actions. */
export function OwnHome({ home, names, draft, setDraft, onAct, confirm, agentsDraft, setAgentsDraft, now }: {
  home: HomeRecord
  names: Record<string, string>
  draft: Draft
  setDraft: (patch: Partial<Draft>) => void
  agentsDraft?: AgentsDraft
  setAgentsDraft?: (patch: Partial<AgentsDraft>) => void
  now?: number
  onAct: Act
  confirm: (text: string) => boolean
}) {
  const state = stateOf(home)
  const members = (home.members ?? []).map((m) => personName(names, m))
  const bridges = Object.keys(home.bindings ?? {})
  return (
    <li className="home" aria-label={`Home ${home.name}`}>
      <div className="home__head">
        <span className="home__name">{home.name}</span>
        <span className="home__owner">owner {personName(names, home.owner)}</span>
        <span className={`home__state home__state--${state}`}>
          {state}
          {state === "halted" && home.halt?.why ? `: ${home.halt.why}` : ""}
          {state === "halted" && home.halt?.admin ? " (by an administrator)" : ""}
        </span>
      </div>
      <div className="home__meta">
        <span>Members: {members.length > 0 ? members.join(", ") : "none"}</span>
        <span>Bridges: {bridges.length > 0 ? bridges.join(", ") : "none"}</span>
        {home.offer && <span>offered to {personName(names, home.offer.to)}</span>}
      </div>
      {state !== "retired" && <HomeActions home={home} draft={draft} setDraft={setDraft} onAct={onAct} confirm={confirm} />}
      {state !== "retired" && (
        <AgentsSection home={home} names={names} draft={agentsDraft} setDraft={setAgentsDraft} onAct={onAct} now={now} />
      )}
    </li>
  )
}

/** "Offered to you": each offered home, who offers it and its owner, with Accept and Decline. */
export function Inbox({ offered, names, onAct }: { offered: HomeRecord[]; names: Record<string, string>; onAct: Act }) {
  return (
    <section className="homes-section" aria-label="Offered to you">
      <h2>Offered to you</h2>
      {offered.length === 0 ? <p className="homes-note">Nothing is offered to you.</p> : (
        <ul className="homes-list">
          {offered.map((home) => (
            <li key={home.name} className="home" aria-label={`Offered home ${home.name}`}>
              <div className="home__head">
                <span className="home__name">{home.name}</span>
                <span className="home__owner">owner {personName(names, home.owner)}</span>
              </div>
              <div className="home__meta">
                <span>offered by {home.offer ? personName(names, home.offer.by) : "someone"}</span>
              </div>
              <div className="homes-field">
                <button type="button" aria-label={`Accept ${home.name}`}
                  onClick={() => { onAct({ act: "accept", home: home.name }) }}>Accept</button>
                <button type="button" aria-label={`Decline ${home.name}`}
                  onClick={() => { onAct({ act: "decline", home: home.name }) }}>Decline</button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

/** The create form: a name and, optionally, the Mattermost bridge. */
export function CreateForm({ name, mattermost, onName, onMattermost, onAct }: {
  name: string
  mattermost: boolean
  onName: (name: string) => void
  onMattermost: (on: boolean) => void
  onAct: Act
}) {
  const valid = HOME_NAME.test(name)
  return (
    <form className="homes-create" aria-label="Create a home" onSubmit={(e) => {
      e.preventDefault()
      if (valid) onAct(mattermost ? { act: "create", name, bridges: ["mattermost"] } : { act: "create", name })
    }}>
      <input type="text" aria-label="Name of the new home" placeholder="home name" value={name}
        aria-invalid={name !== "" && !valid} onChange={(e) => { onName(e.target.value) }} />
      <label><input type="checkbox" checked={mattermost}
        onChange={(e) => { onMattermost(e.target.checked) }} /> Mattermost</label>
      <button type="submit" disabled={!valid}>Create</button>
      {name !== "" && !valid && (
        <span className="homes-note">Lowercase letters, digits, "_" and "-"; at most 64 characters, starting with a letter or digit.</span>
      )}
    </form>
  )
}

/** The Homes page. */
/** The Homes page once `/v1/me` answered; nothing before. */
export function Homes({ api, me }: { api: ConsoleApi; me: Operator | null }) {
  return me === null ? null : <HomesPage api={api} me={me} />
}

function HomesPage({ api, me }: { api: ConsoleApi; me: Operator }) {
  const on = me.homes !== false
  const [data, setData] = useState<HomesAnswer | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [drafts, setDrafts] = useState<Record<string, Draft>>({})
  const [agentsDrafts, setAgentsDrafts] = useState<Record<string, AgentsDraft>>({})
  const [name, setName] = useState("")
  const [mattermost, setMattermost] = useState(false)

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
        if (body.act === "create") { setName(""); setMattermost(false) }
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

  return (
    <>
      <div className="page-head">
        <div className="page-head__title">
          <h1>Homes</h1>
          <span className="page-head__sub">the homes you own, the offers to you, and how to add agents</span>
        </div>
      </div>
      {!on ? <p className="homes-note">{OFF_TEXT}</p> : (
        <div className="homes">
          {error && <div className="notice" role="alert"><span>{error}</span></div>}
          {me.join && <AddAgents title="Add agents to the default home" join={me.join} />}
          <section className="homes-section" aria-label="Your homes">
            <h2>Your homes</h2>
            {data === null ? <p className="homes-note">Loading…</p> : data.owned.length === 0
              ? <p className="homes-note">You own no home yet.</p> : (
              <ul className="homes-list">
                {data.owned.map((home) => (
                  <OwnHome key={home.name} home={home} names={data.names}
                    draft={drafts[home.name] ?? EMPTY} onAct={act} confirm={confirm}
                    agentsDraft={agentsDrafts[home.name]}
                    setAgentsDraft={(patch) => { setAgentsDrafts((was) => ({ ...was, [home.name]: { ...(was[home.name] ?? AGENTS_EMPTY), ...patch } })) }}
                    setDraft={(patch) => { setDrafts((was) => ({ ...was, [home.name]: { ...(was[home.name] ?? EMPTY), ...patch } })) }} />
                ))}
              </ul>
            )}
          </section>
          <section className="homes-section" aria-label="Create a home">
            <h2>Create a home</h2>
            <CreateForm name={name} mattermost={mattermost} onName={setName} onMattermost={setMattermost} onAct={act} />
          </section>
          <Inbox offered={data?.offered ?? []} names={data?.names ?? {}} onAct={act} />
          {data && data.owned.filter((h) => !h.retired && data.join[h.name]).map((h) => (
            <AddAgents key={h.name} title={`Add agents to ${h.name}`} join={data.join[h.name]} />
          ))}
        </div>
      )}
    </>
  )
}
