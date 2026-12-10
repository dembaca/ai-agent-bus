import type { GroupBy } from "./api/types"
import type { View } from "./ui/TopBar"

// Where the console stands, as the browser's history and the address keep it:
// the view, and the agent or ask whose detail drawer is open (by name and id,
// never the objects: those change with the live flock). The open agent is
// part of the address (`?agent=<name>`, an ask `&ask=<id>`, a view other than
// the start page `&view=asks`), so a link or a reload opens the same drawer;
// the path stays "/" because the server serves the app there alone. On the
// Asks view the ask is not a drawer but the row to unfold (`askPlace`, #669). Every
// move pushes a place, the browser's Back and Forward come back through
// popstate.

export type Place = { view: View; agent?: string; ask?: string }

const VIEWS: readonly string[] = ["agents", "asks", "progress", "stats", "homes"]

/** A place from history.state, or null for anything else (another app's
 * state, a page loaded fresh). */
export function asPlace(state: unknown): Place | null {
  if (typeof state !== "object" || state === null) return null
  const s = state as Record<string, unknown>
  if (typeof s.view !== "string" || !VIEWS.includes(s.view)) return null
  const place: Place = { view: s.view as View }
  if (typeof s.agent === "string") place.agent = s.agent
  if (typeof s.ask === "string") place.ask = s.ask
  return place
}

/** The place an address names: `?view=`, `?agent=` and `?ask=`; anything
 * else (no query, an unknown view) is the start page. */
export function placeOfSearch(search: string): Place {
  const q = new URLSearchParams(search)
  const view = q.get("view") ?? "agents"
  const place: Place = { view: VIEWS.includes(view) ? view as View : "agents" }
  const agent = q.get("agent")
  const ask = q.get("ask")
  if (agent) place.agent = agent
  if (ask) place.ask = ask
  return place
}

/** The deep link a channel header gives (RT-6.6 step 7, #541):
 * `/?group=home&open=<home>` opens the Agents page grouped by home with that home
 * unfolded. `group` is a grouping of the list, `open` a group's key (at most 64
 * characters); a link without a known grouping is none, and an `open` that names
 * no group just shows the page. Only read when the page loads: the next move
 * drops both from the address (searchOf). */
export type DeepLink = { group: GroupBy; open?: string }

const GROUPINGS: readonly string[] = ["home", "repo", "owner", "status", "none"]

export function deepLinkOf(search: string): DeepLink | null {
  const q = new URLSearchParams(search)
  const group = q.get("group")
  if (group === null || !GROUPINGS.includes(group)) return null
  const link: DeepLink = { group: group as GroupBy }
  const open = q.get("open")
  if (open && open.length <= 64 && !/[\u0000-\u001f\u007f]/.test(open)) link.open = open
  return link
}

/** The query string of a place: empty for the start page alone. */
export function searchOf(place: Place): string {
  const q = new URLSearchParams()
  if (place.view !== "agents") q.set("view", place.view)
  if (place.agent) q.set("agent", place.agent)
  if (place.ask) q.set("ask", place.ask)
  const text = q.toString()
  return text ? `?${text}` : ""
}

/** The place of one ask on the Asks page (#669): the Asks view with that ask
 * unfolded and scrolled to, no drawer. The asker is part of it, since two agents'
 * records may list the same id (Asks.askKey); a link with the id alone (a notice
 * later) finds the first ask of that id. */
export function askPlace(ask: { id: string; by: string }): Place {
  return { view: "asks", ask: ask.id, agent: ask.by }
}

/** The ask an Asks page place points at, or null: on the Asks view `ask` (with
 * `agent` as its asker) is the ask to unfold, never a drawer. */
export function focusOf(place: Place): { id: string; by?: string } | null {
  if (place.view !== "asks" || !place.ask) return null
  return place.agent ? { id: place.ask, by: place.agent } : { id: place.ask }
}

/** The agent of an open drawer: the one the place names, else the asker of
 * the ask it names; null when neither is in the flock now. */
export function agentOf<T extends { name: string }>(place: Place, cards: readonly T[],
                                                    askBy: string | undefined): T | null {
  const name = place.agent ?? askBy
  return name ? cards.find((c) => c.name === name) ?? null : null
}

/** The agent after the open one in the list's order: `step` 1 is down, -1 up;
 * stops at the ends. The first one when none is open. */
export function neighbour(order: readonly string[], open: string | null, step: 1 | -1): string | null {
  if (order.length === 0) return null
  const at = open === null ? -1 : order.indexOf(open)
  if (at < 0) return order[step === 1 ? 0 : order.length - 1]
  return order[Math.max(0, Math.min(order.length - 1, at + step))]
}

function write(how: "pushState" | "replaceState", place: Place): void {
  try {
    window.history[how](place, "", window.location.pathname + searchOf(place))
  } catch {
    // no history (a test, a sandboxed frame): the page still moves
  }
}

export function pushPlace(place: Place): void { write("pushState", place) }
export function replacePlace(place: Place): void { write("replaceState", place) }

/** The deep link the page was loaded with, or null. */
export function loadedDeepLink(): DeepLink | null {
  try {
    return deepLinkOf(window.location.search)
  } catch {
    return null
  }
}

/** The place the page was loaded with. */
export function loadedPlace(): Place {
  try {
    return placeOfSearch(window.location.search)
  } catch {
    return { view: "agents" }
  }
}
