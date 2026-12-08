import { AGENT_STATES, HARNESS_LABEL, type AgentCard, type AgentStatsRow, type Ask } from "../api/types"

// The shared words of the agents list and the detail (the groups themselves are
// the server's, #283: `GET /v1/groups`).

/** The pill's class: the known state words, else "other". */
export function stateClass(state: string): string {
  return (AGENT_STATES as readonly string[]).includes(state) ? state : "other"
}

/** The state's words for people: `bus` is "on the bus" (reachable, in no turn), every
 * other word as the server sends it. */
export function stateText(state: string): string {
  return state === "bus" ? "on the bus" : state
}

/** How a name shows: `text`, marked `shared` when not confirmed (#199); `id` the
 * technical name on the bus, for the title; `sub` the server's name beside a
 * readable name (#522), absent without one. */
export interface ShownName { text: string; shared: boolean; id: string; sub?: string }

// The readable name's form as the login service issues it (ADR-018 point 6, the
// MCP server's and the console server's `_ALIAS_RE`): lower-case, a letter first,
// at most 32 characters, a hyphen in it.
const ALIAS_RE = /^[a-z][a-z0-9._-]{1,31}$/

/** The agent's readable name from its attest record (#522, RT-6.43 step 11), checked
 * again here: data from the bus, so anything else (absent from an older server, too
 * long, a control character, markup) is "" and the hash stays the whole display. */
export function readableName(alias: unknown): string {
  return typeof alias === "string" && ALIAS_RE.test(alias) && alias.includes("-") ? alias : ""
}

/** The readable name first, the server's name beside it; without one, `plain` as it was. */
function withAlias(alias: unknown, plain: ShownName, server: string): ShownName {
  const readable = readableName(alias)
  return readable ? { text: readable, shared: false, id: plain.id, sub: server } : plain
}

/** A name in a sentence (the Progress page): "<readable name> (<name>)", else the name. */
export function aliasText(alias: unknown, name: string): string {
  const readable = readableName(alias)
  return readable ? `${readable} (${name})` : name
}

/** The name an agent shows: its readable name from the login service's record
 * (#522), with the server's name beside it; else (#199) the username its presence
 * states — marked `shared` when another card states it too, so it is shown but
 * never as a confirmed name — else the server's name for it (the short bus id).
 * `id` is the technical name on the bus, for a title. */
export function agentName(card: Pick<AgentCard, "name" | "displayName" | "statedName" | "nameShared" | "alias">):
    ShownName {
  const stated = card.statedName ?? ""
  const plain = stated
    ? { text: stated, shared: card.nameShared === true, id: card.name }
    : { text: card.displayName || card.name, shared: false, id: card.name }
  // beside a readable name the server's name, which is never a contested one
  return withAlias(card.alias, plain, card.displayName || card.name)
}

/** The name an ask's agent shows: its card's when the console holds it,
 * else the ask row's own. */
export function askerName(ask: Pick<Ask, "by" | "displayName" | "alias">, cards: readonly AgentCard[]):
    ShownName {
  const card = cards.find((c) => c.name === ask.by)
  if (card) return agentName(card)
  const server = ask.displayName || ask.by
  return withAlias(ask.alias, { text: server, shared: false, id: ask.by }, server)
}

/** The harness's label; "harness n/a" when the wire does not carry it. */
export function harnessLabel(harness: AgentCard["harness"]): string {
  return harness === null ? "harness n/a" : HARNESS_LABEL[harness]
}

/** The harness and the model, as "Claude Code · Opus 5.5" (#367): the model is the
 * agent's own word (RT-6.37) and often starts with the harness already; that
 * repeat is dropped, never anything else of it. */
export function harnessAndModel(card: Pick<AgentCard, "harness" | "model">): string {
  const label = harnessLabel(card.harness)
  let model = card.model.trim()
  if (card.harness !== null && model.toLowerCase().startsWith(label.toLowerCase())) {
    const rest = model.slice(label.length)
    if (rest === "" || /^[\s·/:,]/.test(rest)) model = rest.replace(/^[\s·/:,]+/, "")
  }
  return `${label} · ${model || "model n/a"}`
}

/** An ask still waiting: open, or past 24 h (a hint, the asking server decides). */
export function isOpen(ask: Ask): boolean {
  return ask.end === "open" || ask.end === "expired"
}

/** Why an agent has no per-agent numbers (#201, decided 2026-11-27): `GET
 * /v1/agent-stats` has rows only for agents whose fresh attestation names the
 * operator as owner or trusted, and whose STATS parts the session holds: an
 * own running agent has none until its first part arrives. Said plainly,
 * never as "n/a" (that is a number no part states). The README, the
 * CHANGELOG and ADR-015 quote both sentences word for word. */
export const NO_STATS_ROW = "No per-agent numbers for agents of other owners."
/** The drawer's word for one agent without a row (#367): the list cannot tell an own
 * agent before its first STATS part from another owner's, so it names both. */
export const NO_AGENT_ROW =
  "No numbers for this agent: it is not yours and does not trust you, or it is offline, or its first STATS part has not arrived yet."
export const STATS_ROWS_NOTE =
  "Rows are of own or trusted agents running now: one has no row until its first STATS part arrives, and loses it when it goes offline."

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

/** The tokens of the last 24 hours as a row, a group and the drawer show them: the
 * input-token equivalents (as the stats page counts), the raw count in the tooltip. Without
 * equivalents (a version without the split) the raw count is shown, `raw: true` so that the
 * caller marks it, and the tooltip says equivalents are n/a; with neither, null (n/a, never 0).
 * `rawOfEq` is the raw count of exactly what the equivalents cover (a group's). */
export function tokensToday(eq: number | null, raw: number | null, rawOfEq: number | null = raw):
    { text: string; raw: boolean; title: string } | null {
  if (eq !== null) {
    const rawNote = rawOfEq === null ? "" : ` (raw: ${tokenCount(rawOfEq)} tokens)`
    return { text: tokenCount(eq), raw: false,
      title: `${tokenCount(eq)} input-token equivalents in the last 24 hours${rawNote}` }
  }
  if (raw === null) return null
  return { text: tokenCount(raw), raw: true,
    title: `${tokenCount(raw)} raw tokens in the last 24 hours: the version states no token split, so input-token equivalents are n/a` }
}

export type TokensToday = NonNullable<ReturnType<typeof tokensToday>>

/** An agent's tokens today from its `GET /v1/agent-stats` row; null without one or a count. */
export function rowTokensToday(row: AgentStatsRow | null | undefined): TokensToday | null {
  return tokensToday(row?.tok24hEq ?? null, row?.tok24h?.all ?? null)
}

/** The count as the list shows it: " raw" after a raw count. */
export function todayText(day: TokensToday): string {
  return day.raw ? `${day.text} raw` : day.text
}

/** A fact of the drawer: label, value and an optional tooltip. */
export type Fact = [string, string, string?]

/** The drawer's fact of the equivalents alone, its tooltip naming the raw count; "n/a" when
 * only the raw count exists. */
export function equivalentsFact(day: TokensToday | null): Fact {
  return ["tokens (input-token equivalents)", day !== null && !day.raw ? day.text : "n/a", day?.title]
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
