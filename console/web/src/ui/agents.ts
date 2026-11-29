import { AGENT_STATES, HARNESS_LABEL, type AgentCard, type AgentStatsRow, type Ask } from "../api/types"

// The shared words of the agents list and the detail (the groups themselves are
// the server's, #283: `GET /v1/groups`).

/** The pill's class: the known state words, else "other". */
export function stateClass(state: string): string {
  return (AGENT_STATES as readonly string[]).includes(state) ? state : "other"
}

/** The name an agent shows (#199): the username its presence states —
 * marked `shared` when another card states it too, so it is shown but never
 * as a confirmed name — else the server's name for it (the short bus id).
 * `id` is the technical name on the bus, for a title or secondary text. */
export function agentName(card: Pick<AgentCard, "name" | "displayName" | "statedName" | "nameShared">):
    { text: string; shared: boolean; id: string } {
  const stated = card.statedName ?? ""
  return stated
    ? { text: stated, shared: card.nameShared === true, id: card.name }
    : { text: card.displayName || card.name, shared: false, id: card.name }
}

/** The name an ask's agent shows: its card's when the console holds it,
 * else the ask row's own. */
export function askerName(ask: Pick<Ask, "by" | "displayName">, cards: readonly AgentCard[]):
    { text: string; shared: boolean; id: string } {
  const card = cards.find((c) => c.name === ask.by)
  return card ? agentName(card) : { text: ask.displayName || ask.by, shared: false, id: ask.by }
}

/** The harness's label; "harness n/a" when the wire does not carry it. */
export function harnessLabel(harness: AgentCard["harness"]): string {
  return harness === null ? "harness n/a" : HARNESS_LABEL[harness]
}

// What may stand between a harness's name and the model an agent writes after it.
const SEPARATOR = /^[\s·:/,|—–-]+/

/** "Claude Code · Opus 5.5": the harness and the model the HELLO states. An
 * agent often writes its harness into the model too ("Claude Code · Opus 5.5"),
 * so a model that starts with the harness's label is shown without it: the
 * label once, never "Claude Code · Claude Code · …" (#367). */
export function harnessAndModel(card: Pick<AgentCard, "harness" | "model">): string {
  const label = harnessLabel(card.harness)
  let model = card.model.trim()
  if (card.harness !== null && model.toLowerCase().startsWith(label.toLowerCase())) {
    const rest = model.slice(label.length)
    // the label alone, or followed by a separator: never a longer word
    if (rest === "" || SEPARATOR.test(rest)) model = rest.replace(SEPARATOR, "")
  }
  return `${label} · ${model || "model n/a"}`
}

/** The open asks the top bar counts (#367): the listed ones (`GET /v1/asks`,
 * open or past 24 h) and, per agent, the open asks its card states beyond them.
 * An ask over NATS has no Mattermost id, so the agent's ask record counts it only
 * in `more` and the list cannot show it (RT-6.43 step 5), and a record not read
 * yet shows none; its card still counts it, so the badge never says 0 while an
 * agent waits. `unlisted` says how many of `open` the list does not show. The
 * groups and the panel (`GET /v1/groups`) count the same way. */
export function openAskCount(asks: readonly Ask[], cards: readonly AgentCard[]):
    { open: number; forMe: number; unlisted: number } {
  const listed = asks.filter(isOpen)
  const unlisted = unlistedAsks(listed, cards)
  return { open: listed.length + unlisted, forMe: listed.filter((a) => a.forMe === true).length,
           unlisted }
}

/** Per agent, the open asks its card states beyond its listed `open` ones: the
 * server's `groups.unlisted`, so the badge, the groups and the panel count alike. */
export function unlistedAsks(open: readonly Ask[], cards: readonly AgentCard[]): number {
  const by = new Map<string, number>()
  for (const a of open) by.set(a.by, (by.get(a.by) ?? 0) + 1)
  return cards.reduce((n, c) => n + Math.max(0, (c.openAsks ?? 0) - (by.get(c.name) ?? 0)), 0)
}

/** The order a list shows while it is held (#367): `was`, the order last drawn,
 * without the keys gone, and the new keys after it in their live order. A list
 * holds its order while a mouse or pen is over it or the keys moved the focus
 * into it (`hold`), so a row never moves under the cursor; the live order comes
 * back when it leaves. */
export function heldOrder(live: readonly string[], was: readonly string[]): string[] {
  const now = new Set(live)
  const kept = was.filter((k) => now.has(k))
  const held = new Set(kept)
  return [...kept, ...live.filter((k) => !held.has(k))]
}

/** An ask still waiting: open, or past 24 h (a hint, the asking server decides). */
export function isOpen(ask: Ask): boolean {
  return ask.end === "open" || ask.end === "expired"
}

/** Why an agent has no per-agent numbers (#201, decided 2026-11-27): `GET
 * /v1/agent-stats` has rows only for agents whose fresh attestation names the
 * operator as owner or trusted — each of them, with its parts or none (#367):
 * an own running agent's row has `parts` 0 until its first part arrives
 * (NO_PART_YET), so no row is another owner's agent. Said plainly, never as
 * "n/a" (that is a number no part states). The README and ADR-015 quote these
 * sentences word for word. */
export const NO_STATS_ROW = "No per-agent numbers for agents of other owners."
export const STATS_ROWS_NOTE =
  "Rows are of own or trusted agents running now: one has its numbers from its first STATS part on, and loses its row when it goes offline."
export const NO_PART_YET =
  "No STATS part from it yet: a session sends its first after a day of session time, or at its end."

/** Why a card shows no last post (#201, decided 2026-11-27): the console puts
 * it only on the cards of own or trusted agents, and only once the agent's
 * presence states one. Said plainly, so that no agent looks silent for it. */
export const NO_LAST_POST =
  "The last post shows only for own or trusted agents, from their first post in their home on."

/** A token count for a dense cell: 950, 92.1k, 1.2M; null is n/a, never 0.
 * The unit is picked after rounding, so 999,999 is 1M, never 1000k. */
export function tokenCount(n: number | null): string {
  if (n === null) return "n/a"
  if (n < 1000) return String(n)
  const k = rounded(n / 1000)
  return k < 1000 ? `${k}k` : `${rounded(n / 1_000_000)}M`
}

/** One decimal below 100, none from 100 on. */
function rounded(x: number): number {
  return x < 100 ? Math.round(x * 10) / 10 : Math.round(x)
}

/** The per-agent rows by agent name; null while none was read. */
export function statsByAgent(rows: readonly AgentStatsRow[] | null): ReadonlyMap<string, AgentStatsRow> | null {
  return rows === null ? null : new Map(rows.map((r) => [r.agent, r]))
}

/** The open asks, the operator's first, then the oldest. */
export function openAsksFirst(asks: readonly Ask[]): Ask[] {
  return asks.filter(isOpen).sort((a, b) =>
    Number(b.forMe === true) - Number(a.forMe === true) ||
    Number(b.mayAnswer === true) - Number(a.mayAnswer === true) ||
    a.at - b.at)
}

/** What holds the agents list's order (#367): a mouse or pen over it (a finger
 * hovers nothing: touch never holds), and a focus the keys moved into it. A
 * focus a click left on a row holds nothing, so the order comes back as soon as
 * the pointer leaves, though nothing moves the focus off the row. */
export interface Hold { pointer: boolean; keys: boolean }
export type HoldEvent =
  | { type: "enter" } | { type: "leave" }
  | { type: "focus"; keys: boolean } | { type: "blur" }

export const NOT_HELD: Hold = { pointer: false, keys: false }

export function hold(state: Hold, event: HoldEvent): Hold {
  switch (event.type) {
    case "enter": return state.pointer ? state : { ...state, pointer: true }
    case "leave": return state.pointer ? { ...state, pointer: false } : state
    case "focus": return state.keys === event.keys ? state : { ...state, keys: event.keys }
    case "blur": return state.keys ? { ...state, keys: false } : state
  }
}

export const isHeld = (state: Hold): boolean => state.pointer || state.keys

/** Whether a focus came from the keys: never right after a pointer press in the
 * list; else `:focus-visible`, which the browser sets for keyboard focus (a
 * browser that does not know it: the keys, as nothing was pressed). */
export function keyboardFocus(el: Pick<Element, "matches"> | null, pressed: boolean): boolean {
  if (pressed || el === null) return false
  try {
    return el.matches(":focus-visible")
  } catch {
    return true
  }
}
