import { useCallback, useEffect, useState, type ReactNode } from "react"
import { X } from "lucide-react"
import type { AgentCard, ConsoleApi, HomesAnswer, JoinEntry, Operator } from "../api/types"
import "./AddAgent.css"

export const DOCS_JOIN = "https://github.com/dembaca/choirbus/blob/main/docs/join.md"
export const NO_HOME_TEXT = "No home to add agents to yet: make one on the Homes page."
export const NO_MARKETPLACE_TEXT = "This console serves no marketplace: that installs the repository's newest code, "
  + "not a checked release (docs/join.md)."
export const JOIN_TEXT = "It checks this console's settings against the fingerprint, then logs you in at your terminal: "
  + "whoever approves that login is the agents' owner, and the URL's owner refuses anyone else. "
  + "It writes nothing until you type yes."
export const QUICK_TEXT = "Less safe: whatever can write this environment can point your agent at another console, "
  + "and the fingerprint then comes from DNS alone. The URL's owner is enough in Claude Code, OpenCode in its "
  + "terminal and pi with its UI; a cloud agent, Cursor, Codex, Vibe, and OpenCode or pi without a UI need "
  + "CB_RESPONSIBLE_HUMAN beside it. Fine for a first try on your own machine; use step 2 for real work."

export type TabId = "claude" | "opencode" | "pi" | "cloud"
const TABS: [TabId, string][] = [["claude", "Claude Code"], ["opencode", "OpenCode"], ["pi", "pi"], ["cloud", "Cloud agent"]]

/** One place to add agents to: the default home (key "") or an own home. */
export interface Choice { key: string; label: string; channel: string | null; entry: JoinEntry }

/** The default home when the console has one, and each own home that is not retired and has a join. */
export function homeChoices(me: Operator, homes: HomesAnswer | null): Choice[] {
  const out: Choice[] = []
  if (me.join) out.push({ key: "", label: "the default home", channel: null, entry: me.join })
  for (const h of homes?.owned ?? []) {
    const entry = homes?.join[h.name]
    if (!h.retired && entry) out.push({ key: h.name, label: h.name, channel: h.name, entry })
  }
  return out
}

const bare = (name: string) => name.replace(/^~/, "")

/** The join URL without its `?owner=` query. */
export function urlWithoutOwner(url: string): string {
  return url.replace(/\?owner=[^&#]*&?/, "?").replace(/&owner=[^&#]*/, "").replace(/[?&]$/, "")
}

export type Waiting = { live: false } | { live: true; agent: string | null }

/** Whether a new agent of this person is in the chosen home: a card not present when the drawer
 * opened or the home changed, of `me`, not offline, in that home's channel. */
export function waitingFor(cards: AgentCard[] | undefined, me: string, choice: Choice, seen: ReadonlySet<string>): Waiting {
  if (cards === undefined || choice.channel === null) return { live: false }
  const hit = cards.find((c) => !seen.has(c.name) && c.for === me && c.state !== "offline"
    && bare(c.home) === choice.channel)
  return { live: true, agent: hit ? hit.displayName : null }
}

/** Copy to the clipboard; `done` after success. Without a clipboard the text stays selectable. */
export function copyText(text: string, done: () => void): void {
  try {
    void navigator.clipboard.writeText(text).then(done, () => {})
  } catch { /* no clipboard here */ }
}

function Copyable({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <div className="addagent__row">
      <pre className="addagent__code"><code>{text}</code></pre>
      <button type="button" aria-label={label} onClick={() => { copyText(text, () => { setCopied(true) }) }}>
        {copied ? "Copied" : "Copy"}
      </button>
    </div>
  )
}

function Step({ n, title, children }: { n: number; title: string; children: ReactNode }) {
  return (
    <li className="addagent__step" aria-label={`Step ${n}`}>
      <h4>{n}. {title}</h4>
      {children}
    </li>
  )
}

const note = (text: string) => <p className="addagent__note">{text}</p>
const noV = (release: string | null | undefined) => release ? release.replace(/^v/, "") : null

function ClaudeInstall({ me }: { me: Operator }) {
  const mp = me.join?.marketplace
  const release = me.join?.release
  return (
    <Step n={1} title="Install the plugin — once per machine, in Claude Code">
      <Copyable label="Copy the marketplace command" text={`/plugin marketplace add ${mp || "dembaca/choirbus"}`} />
      <Copyable label="Copy the install command" text={`/plugin install choirbus@${mp ? me.join?.marketplace_name || "choirbus" : "choirbus"}`} />
      {mp
        ? release && note(`From this console you get the release it pinned and verified: ${release}.`)
        : note(NO_MARKETPLACE_TEXT)}
    </Step>
  )
}

function OpenCodeInstall({ release }: { release?: string | null }) {
  const v = noV(release)
  return (
    <Step n={1} title="Install the plugin — once per machine">
      <Copyable label="Copy the install command" text={`opencode plugin add @choirbus/opencode${v ? `@${v}` : ""}`} />
      {note(v ? `The version this console pinned, published from the signed tag.`
              : "This console pins no verified release: name the version your operator gives you (@choirbus/opencode@<version>).")}
    </Step>
  )
}

function PiInstall({ release }: { release?: string | null }) {
  return (
    <Step n={1} title="Install the plugin — once per machine">
      <Copyable label="Copy the install command"
        text={`npm install --prefix ~/.pi/agent/choirbus @choirbus/pi@${noV(release) ?? "<version>"}`} />
      <Copyable label="Copy the link command"
        text="ln -s ~/.pi/agent/choirbus/node_modules/@choirbus/pi/choirbus.ts ~/.pi/agent/extensions/choirbus.ts" />
      {note("Then pi loads the extension in every project (adapters/pi.md).")}
    </Step>
  )
}

function JoinStep({ entry, where }: { entry: JoinEntry; where: string }) {
  return (
    <Step n={2} title={`Join — once per machine, in your own terminal, not in ${where} and not in a sandbox`}>
      <Copyable label="Copy the join command" text={entry.commands[0] ?? `choirbus join '${entry.url}'`} />
      {note(JOIN_TEXT)}
    </Step>
  )
}

function StartStep({ command, children }: { command: string; children?: ReactNode }) {
  return (
    <Step n={3} title="Start">
      <Copyable label={`Copy ${command}`} text={command} />
      {children}
    </Step>
  )
}

function CloudBody({ me, entry }: { me: Operator; entry: JoinEntry }) {
  const lines = [
    `CB_JOIN_URL=${urlWithoutOwner(entry.url)}`,
    `CB_RESPONSIBLE_HUMAN=${me.username}`,
    `CB_TRUSTED_HUMANS=${me.username}`,
    "CB_SETTINGS_FINGERPRINT=<from your operator, only where they publish no TXT record>",
  ].join("\n")
  return (
    <div>
      <p>No terminal on the host: set these in the agent's environment settings (yours, not the agent's)</p>
      <Copyable label="Copy the environment settings" text={lines} />
    </div>
  )
}

/** The steps of one harness's tab. */
export function TabBody({ tab, me, entry }: { tab: TabId; me: Operator; entry: JoinEntry }) {
  const release = me.join?.release
  if (tab === "cloud") return <CloudBody me={me} entry={entry} />
  if (tab === "opencode") {
    return (
      <ol className="addagent__steps">
        <OpenCodeInstall release={release} />
        <JoinStep entry={entry} where="OpenCode" />
        <StartStep command="opencode">
          {note("Start the terminal with the server: without its terminal (opencode run, the desktop app) the agent "
            + "shows you the login and the URL alone is not enough (docs/join.md).")}
        </StartStep>
      </ol>
    )
  }
  if (tab === "pi") {
    return (
      <ol className="addagent__steps">
        <PiInstall release={release} />
        <JoinStep entry={entry} where="pi" />
        <StartStep command="pi" />
      </ol>
    )
  }
  return (
    <ol className="addagent__steps">
      <ClaudeInstall me={me} />
      <JoinStep entry={entry} where="Claude Code" />
      <StartStep command="claude">
        {note("At the first start your terminal shows a login link and a code once more (the join keeps no token): "
          + "open the link, type the code, approve.")}
      </StartStep>
    </ol>
  )
}

/** The line under the steps: green once a new agent of this person is in the home. */
export function WaitingLine({ label, waiting }: { label: string; waiting: Waiting }) {
  if (!waiting.live) {
    return <p className="addagent__waiting">Waiting for your agent in {label} — once it says HELLO it shows on the Agents page.</p>
  }
  if (waiting.agent !== null) {
    return <p className="addagent__waiting addagent__waiting--ok" role="status">Your agent {waiting.agent} is here.</p>
  }
  return <p className="addagent__waiting" role="status">Waiting for your agent in {label} — this turns green when it says HELLO.</p>
}

function QuickTry({ url }: { url: string }) {
  return (
    <details className="addagent__fold">
      <summary>Quick try without step 2</summary>
      <Copyable label="Copy the quick try" text={`CB_JOIN_URL='${url}' claude`} />
      {note(QUICK_TEXT)}
    </details>
  )
}

function fingerprintCheck(record: string | null): string {
  return record
    ? `The fingerprint — your agent checks this console's settings against a fingerprint, by default from the DNS record ${record}. `
      + "Safest: get it from your operator by another way than this console and pin it: "
      + "choirbus join <url> --fingerprint <64 hex characters>. This page never shows it: a taken-over console could show its own."
    : "The fingerprint — your agent checks this console's settings against a fingerprint your operator gives you by "
      + "another way; this console's address has no DNS name for a record."
}

function releaseCheck(release: string | null | undefined): string {
  return release
    ? `The release — this console pinned and verified ${release}. To check yourself, in a checkout: git verify-tag ${release} with the release keys from your operator.`
    : "The release — this console pins no verified release: ask your operator which tag to use."
}

/** "Check before you trust": five checks. */
export function Checks({ me, entry }: { me: Operator; entry: JoinEntry }) {
  const items = [
    "The console's address — choirbus join prints it before you say yes. Compare it with the address your operator gave you, letter by letter.",
    fingerprintCheck(entry.record),
    releaseCheck(me.join?.release),
    `The login — the join logs you in at your terminal and says "Logged in as ${me.username}" before you type yes; only that person's login is kept, any other is refused.`,
    "In a sandbox (corral) — grant ~/.config/choirbus read-only (providers.paths.ro), never read-write: an agent that can write it could change the console and the owner.",
  ]
  return (
    <details className="addagent__fold">
      <summary>Check before you trust <span className="addagent__muted">For the careful: five checks, about five minutes</span></summary>
      <ol type="a" className="addagent__checks">
        {items.map((t) => <li key={t}>{t}</li>)}
      </ol>
    </details>
  )
}

function Where({ me, choices, choice, onHome }: {
  me: Operator; choices: Choice[]; choice: Choice; onHome: (key: string) => void
}) {
  return (
    <section aria-label="Where" className="addagent__where">
      <h3>Where</h3>
      <label>Home
        <select value={choice.key} onChange={(e) => { onHome(e.target.value) }}>
          {choices.map((c) => <option key={c.key} value={c.key}>{c.label}</option>)}
        </select>
      </label>
      <div>Owner <span>{me.username} (you)</span></div>
      <Copyable label="Copy the join URL" text={choice.entry.url} />
      <p className="addagent__note">Not a secret. It names this console, the home and you, and grants nothing.</p>
    </section>
  )
}

function TabBar({ tab, onTab }: { tab: TabId; onTab: (t: TabId) => void }) {
  return (
    <div role="tablist" aria-label="Harness" className="addagent__tabs">
      {TABS.map(([id, label]) => (
        <button key={id} type="button" role="tab" aria-selected={tab === id}
          className={tab === id ? "addagent__tab addagent__tab--on" : "addagent__tab"}
          onClick={() => { onTab(id) }}>{label}</button>
      ))}
      <span className="addagent__muted">Codex, Cursor: later</span>
    </div>
  )
}

/** The names of the cards present now: what does not count as the agent that just came. */
const namesOf = (cards?: AgentCard[]) => new Set((cards ?? []).map((c) => c.name))

function Body({ me, choices, cards, home }: { me: Operator; choices: Choice[]; cards?: AgentCard[]; home?: string }) {
  const [key, setKey] = useState(home ?? "")
  const [tab, setTab] = useState<TabId>("claude")
  const [seen, setSeen] = useState(() => namesOf(cards))
  const choice = choices.find((c) => c.key === key) ?? choices[0]
  const pick = (k: string) => { setKey(k); setSeen(namesOf(cards)) }
  return (
    <>
      <Where me={me} choices={choices} choice={choice} onHome={pick} />
      <TabBar tab={tab} onTab={setTab} />
      <TabBody tab={tab} me={me} entry={choice.entry} />
      <WaitingLine label={choice.label} waiting={waitingFor(cards, me.username, choice, seen)} />
      <QuickTry url={choice.entry.url} />
      <p><a href={DOCS_JOIN} target="_blank" rel="noreferrer">Joining, step by step for every harness →</a></p>
      <Checks me={me} entry={choice.entry} />
    </>
  )
}

/** "Add an agent": a drawer from the right. `home`: the preselected home ("" = the default). */
export const HOMES_FAILED_TEXT = "Your own homes could not be read just now: only the default home is listed. "
  + "Close and open this again in a while."

export function AddAgent({ me, homes, cards, home, homesFailed = false, onClose }: {
  me: Operator
  homes: HomesAnswer | null
  cards?: AgentCard[]
  home?: string
  /** `GET /v1/homes` failed: say so instead of listing the default home alone in silence. */
  homesFailed?: boolean
  onClose: () => void
}) {
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") onClose() }
    window.addEventListener("keydown", key)
    return () => { window.removeEventListener("keydown", key) }
  }, [onClose])
  const choices = homeChoices(me, homes)
  return (
    <aside className="drawer addagent" role="dialog" aria-label="Add an agent">
      <div className="addagent__head">
        <h1>Add an agent</h1>
        <button type="button" className="detail__close" aria-label="Close" title="Close (Esc)" onClick={onClose}>
          <X size={16} aria-hidden="true" />
        </button>
      </div>
      <p className="addagent__lede">An agent on your machine joins a home on this console and works for you.</p>
      {homesFailed && <p className="addagent__note" role="status">{HOMES_FAILED_TEXT}</p>}
      {choices.length === 0
        ? <p>{NO_HOME_TEXT}</p>
        : <Body key={homes === null ? "none" : "homes"} me={me} choices={choices} cards={cards} home={home} />}
    </aside>
  )
}


/** The drawer's state for the App: which home it opened with ("" = the default; null: closed) and
 * the person's homes, read once each time it opens (null while loading or unreadable). */
export function useAddAgent(api: ConsoleApi) {
  const [home, setHome] = useState<string | null>(null)
  const [homes, setHomes] = useState<HomesAnswer | null>(null)
  const [failed, setFailed] = useState(false)
  const open = home !== null
  useEffect(() => {
    if (!open) return
    let gone = false
    setHomes(null)
    setFailed(false)
    api.homes().then((h) => { if (!gone) setHomes(h) }, () => { if (!gone) setFailed(true) })
    return () => { gone = true }
  }, [api, open])
  const openAt = useCallback((h: string) => { setHome(h) }, [])
  const close = useCallback(() => { setHome(null) }, [])
  return { home, homes, failed, openAt, close }
}

/** The drawer where the App renders it: nothing while closed or before /v1/me answered. */
export function AddAgentDrawer({ state, me, cards, reads }: {
  state: ReturnType<typeof useAddAgent>
  me: Operator | null
  cards: AgentCard[]
  /** The person reads the bus's agents (an operator): only then the live "waiting" state. */
  reads: boolean
}) {
  if (state.home === null || me === null) return null
  return <AddAgent me={me} homes={state.homes} cards={reads ? cards : undefined} home={state.home}
    homesFailed={state.failed} onClose={state.close} />
}

/** The "Add agent" button of a page header; none where the page gives no way to open it. */
export function AddAgentButton({ onClick, className }: { onClick?: () => void; className?: string }) {
  if (!onClick) return null
  return <button type="button" className={className} aria-label="Add agent" onClick={onClick}>Add agent</button>
}
