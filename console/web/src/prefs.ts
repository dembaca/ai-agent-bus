import type { GoalBy, GroupBy, RangeKey, Scope } from "./api/types"

// What the console remembers per person (#283): whether the "At a glance"
// panel is open or folded, the grouping, the folded groups, the scope, the Stats page's
// time range (#284), whether the graph strip beside the list is unfolded (#353), and the
// Progress page's grouping, its folded goals, and its folded groups and state sections (#326,
// #785; the scope is the agents list's, one switch for both pages).
// Kept in this browser's localStorage under the operator's name (the login's
// own, so two people on one browser keep their own); storage can be missing
// or throw (a private window, blocked site data): then nothing is remembered
// and the console still works. A stored value that is no longer one of the
// known words is dropped, never trusted.

export interface Prefs {
  /** null: never picked, the window's width decides (folded when narrow). */
  panel: "open" | "folded" | null
  by: GroupBy
  scope: Scope
  /** `<by>:<group key>` to true (folded) or false (open): what the operator
   * picked; a group without an entry follows the scope's default. */
  folded: Record<string, boolean>
  /** The Stats page's time range (#284). */
  range: RangeKey
  /** The graph strip at the right edge of the Agents page (#353): folded at start. */
  graph: "open" | "folded"
  /** The Progress page's grouping (#326). */
  goalsBy: GoalBy
  /** Goal key (`<home>/<id>`) to true (folded) or false (open), as the operator picked. */
  goalsFolded: Record<string, boolean>
  /** The Progress page's groups and their state sections (#785): Progress.tsx's `foldKey` (the
   * grouping, the group's key and the section, joined by U+001F) to true (folded) or false (open),
   * as the operator picked, at most MAX_FOLDED read back; without an entry a group is open, its
   * Active section open and the others folded. */
  goalSections: Record<string, boolean>
  /** The Asks page's grouping (#800), as the Progress page's. */
  asksBy: GoalBy
  /** The Asks page's folded groups (#800): `<asksBy>` U+001F `<group key>` to true (folded) or
   * false (open); without an entry a group is open. */
  asksFolded: Record<string, boolean>
}

export const DEFAULT_PREFS: Prefs = {
  panel: null, by: "home", scope: "mine", folded: {}, range: "7d", graph: "folded",
  goalsBy: "home", goalsFolded: {}, goalSections: {}, asksBy: "home", asksFolded: {},
}

const BYS: readonly string[] = ["home", "repo", "owner", "status", "none"]
const SCOPES: readonly string[] = ["mine", "trusting", "everyone"]
const GOAL_BYS: readonly string[] = ["home", "repo", "owner", "none"]
const RANGE_KEYS: readonly string[] = ["24h", "7d", "30d", "90d", "12m"]
const MAX_FOLDED = 500

const keyOf = (person: string): string => `choirbus.console.${person}`

/** A stored grouping of goals or asks, else home: an unknown word is dropped (#800). */
const goalBy = (v: unknown): GoalBy => (typeof v === "string" && GOAL_BYS.includes(v) ? v as GoalBy : "home")

/** The remembered choices of `person`, or the defaults. */
export function loadPrefs(person: string | null): Prefs {
  if (!person) return DEFAULT_PREFS
  try {
    const raw: unknown = JSON.parse(window.localStorage.getItem(keyOf(person)) ?? "null")
    if (typeof raw !== "object" || raw === null) return DEFAULT_PREFS
    const r = raw as Record<string, unknown>
    const flags = (value: unknown): Record<string, boolean> => {
      const out: Record<string, boolean> = {}
      if (typeof value === "object" && value !== null) {
        for (const [k, v] of Object.entries(value).slice(0, MAX_FOLDED)) {
          if (typeof v === "boolean") out[k] = v
        }
      }
      return out
    }
    const folded = flags(r.folded)
    return {
      panel: r.panel === "open" || r.panel === "folded" ? r.panel : null,
      by: typeof r.by === "string" && BYS.includes(r.by) ? r.by as GroupBy : DEFAULT_PREFS.by,
      scope: typeof r.scope === "string" && SCOPES.includes(r.scope) ? r.scope as Scope : DEFAULT_PREFS.scope,
      folded,
      range: typeof r.range === "string" && RANGE_KEYS.includes(r.range) ? r.range as RangeKey : DEFAULT_PREFS.range,
      graph: r.graph === "open" ? "open" : "folded",
      goalsBy: goalBy(r.goalsBy),
      goalsFolded: flags(r.goalsFolded),
      goalSections: flags(r.goalSections),
      asksBy: goalBy(r.asksBy),
      asksFolded: flags(r.asksFolded),
    }
  } catch {
    return DEFAULT_PREFS
  }
}

export function savePrefs(person: string | null, prefs: Prefs): void {
  if (!person) return
  try {
    window.localStorage.setItem(keyOf(person), JSON.stringify(prefs))
  } catch {
    // a storage that refuses is no error: the choice lasts until the reload
  }
}

/** A channel header's deep link as the prefs read it (nav.ts DeepLink). */
export type Linked = { group: GroupBy; open?: string }

/** The prefs shown with a deep link's choice (RT-6.6 step 7, #541): its grouping, and
 * its group unfolded under it, for this page load only: never stored, since anyone who
 * may edit a channel header can write such a link. `prefs` itself without a link. */
export function linkedPrefs(prefs: Prefs, link: Linked | null): Prefs {
  if (!link) return prefs
  const next: Prefs = { ...prefs, by: link.group }
  if (link.open !== undefined) next.folded = { ...prefs.folded, [`${link.group}:${link.open}`]: false }
  return next
}

/** An operator's pick while a deep link shows (`patch` made from the shown prefs):
 * what is stored, the stored prefs with the pick but never the link's own choice, and
 * what is left of the link. A new grouping ends the link; folding its group is the
 * operator's pick and ends its unfold; its unfold left as it was is not stored. */
export function picked(stored: Prefs, link: Linked | null, patch: Partial<Prefs>):
  { stored: Prefs; link: Linked | null } {
  const next: Prefs = { ...stored, ...patch }
  if (!link) return { stored: next, link }
  if (patch.by !== undefined) return { stored: next, link: null }
  if (patch.folded === undefined || link.open === undefined) return { stored: next, link }
  const key = `${link.group}:${link.open}`
  if (patch.folded[key] !== false) return { stored: next, link: { group: link.group } }
  const folded = { ...patch.folded }
  if (key in stored.folded) folded[key] = stored.folded[key]
  else delete folded[key]
  return { stored: { ...next, folded }, link }
}

/** The group's folded state: the operator's pick, else the scope's default —
 * in "Everyone" the groups start folded, except those that need the operator. */
export function isFolded(prefs: Prefs, key: string, needsYou: boolean): boolean {
  const own = prefs.folded[`${prefs.by}:${key}`]
  return own ?? (prefs.scope === "everyone" && !needsYou)
}
