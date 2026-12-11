import { useEffect, useState } from "react"
import type { ConsoleApi, Goal, GoalBy, GoalGroup, GoalPoint, GoalsAnswer, GoalState, GoalStep, Scope, StepState } from "../api/types"
import { NATS_POST_ID, STEP_STATES } from "../api/types"
import { since } from "../clock"
import type { Prefs } from "../prefs"
import { SCOPE_LABEL } from "./AgentList"
import { AskLink } from "./AskLink"
import { aliasText } from "./agents"
import "./Progress.css"

// The Progress page (#326, RT-6.43 step 13): one card per goal of the homes the operator may
// see, as the coordinators estimate them. Read-only. Every figure is the record's own:
// percent and end are the coordinator's estimate, each card names who estimated it and when,
// and a goal without an estimate says n/a — the page never computes a percent (the weighting
// of started steps is the coordinator's, open in #326).

export const GOAL_BY_LABEL: Record<GoalBy, string> = {
  home: "Home", repo: "Repo", owner: "Owner", none: "None",
}

export const STEP_LABEL: Record<StepState, string> = {
  done: "done", "in-check": "in check", "in-progress": "in progress",
  "waits-human": "waits on a human", open: "open",
}

/** The owner part of the place line: "written by an agent of <owner>" for a record of a foreign
 *  agent (RT-6.43 step 13), "owner <owner>" for the operator's own. */
function ownerText(goal: Goal, by: GoalBy): string {
  if (goal.foreign) return `written by an agent of ${goal.owner ?? "an unknown owner"}`
  if (by === "owner") return ""
  return goal.owner ? `owner ${goal.owner}` : "no owner"
}

/** The card's place line, without what the page is grouped by. */
export function whereOf(goal: Goal, by: GoalBy): string {
  return [by === "home" ? "" : goal.home,
    by === "repo" ? "" : goal.repo ?? "no repo",
    ownerText(goal, by)].filter(Boolean).join(" · ")
}

/** "estimated end: 2 Dec", or n/a when the record names none. */
export function endText(goal: Goal): string {
  return `estimated end: ${goal.estimate?.end ? day(goal.estimate.end) : "n/a"}`
}

/** "1 step waits on you", "2 steps wait on you"; "" for none (or n/a). */
export function waitsText(n: number | null): string {
  if (!n) return ""
  return n === 1 ? "1 step waits on you" : `${n} steps wait on you`
}

/** Who estimated and when: the honesty line of every card. The readable name first, the
 *  server's name in brackets (#522, RT-6.43 step 13); without one the name as before. */
export function byText(goal: Goal, now: number): string {
  if (!goal.estimate) {
    const writer = aliasText(goal.writtenByAlias, goal.writtenByName)
    return `no estimate yet: n/a · record by ${writer}, ${since(goal.writtenAt, now)} ago`
  }
  const by = aliasText(goal.estimate.byAlias, goal.estimate.byName)
  return `estimated by the coordinator ${by}, ${since(goal.estimate.at, now)} ago`
}

export function startText(goal: Goal, now: number): string {
  if (!goal.start) return "no start given"
  const at = Date.parse(`${goal.start}T00:00:00Z`)
  if (at > now) return `starts ${day(goal.start)}`
  return `started ${day(goal.start)} · ${since(at, now)} so far`
}

export function paceText(goal: Goal): string {
  if (!goal.pace) return "pace: n/a"
  const n = goal.pace.steps
  return `pace: ${n} ${n === 1 ? "step" : "steps"} done since ${stamp(goal.pace.since)}`
}

/** One line on how the estimated end moved over the updates. */
export function endNote(trend: readonly GoalPoint[]): string {
  const ends: { end: string; at: number }[] = []
  for (const p of trend) {
    if (p.end && p.end !== ends[ends.length - 1]?.end) ends.push({ end: p.end, at: p.at })
  }
  if (ends.length === 0) return "No estimated end in the updates yet."
  if (ends.length === 1) return `Estimated end: first ${day(ends[0].end)} (${stamp(ends[0].at)}), unchanged since.`
  const moves = ends.length - 1
  const path = ends.slice(-4).map((e) => day(e.end))
  return `Estimated end moved ${moves === 1 ? "once" : `${moves} times`}: ${path.slice(0, -1).join(", then ")}, now ${path[path.length - 1].replace(/\.$/, "")}.`
}

/** The step shown below the boxes at first: the first not done, else the last. */
export function currentStep(steps: readonly GoalStep[]): number {
  const i = steps.findIndex((s) => s.state !== "done")
  return i >= 0 ? i : Math.max(0, steps.length - 1)
}

/** The ask a step names (#694): the first `n1:<home>:<seq>` in its name that is a real NATS post id
 * (types.ts NATS_POST_ID), where the 👑 names the ask a `waits-human` step waits on
 * (coordinator.md); null when the name holds none. The goal record carries no field for it, so
 * every bridge and console reads the record as before. */
export function stepAsk(name: string): string | null {
  for (const m of name.matchAll(/(?<![\w:.-])n1:[^\s:]+:\d+(?![\w:])/g)) {
    if (NATS_POST_ID.test(m[0])) return m[0]
  }
  return null
}

/** A link's text: "PR #301", "Issue #285" for GitHub, else the host and path. */
export function linkText(url: string): string {
  try {
    const u = new URL(url)
    const m = u.hostname === "github.com" ? /^\/[^/]+\/[^/]+\/(pull|issues)\/(\d+)/.exec(u.pathname) : null
    if (m) return `${m[1] === "pull" ? "PR" : "Issue"} #${m[2]}`
    return u.hostname + (u.pathname === "/" ? "" : u.pathname)
  } catch {
    return url
  }
}

/** Folded unless the operator unfolded it; at first the page's first goal and those that
 * wait on the operator are open. */
export function goalFolded(prefs: Prefs, goal: Goal, first: boolean): boolean {
  return prefs.goalsFolded[goal.key] ?? !(first || (goal.waitsOnYou ?? 0) > 0)
}

/** The state sections inside a group (#785), in this order; Active holds the proposed goals too. */
export type Section = "active" | "paused" | "done" | "dropped"
export const SECTIONS: readonly Section[] = ["active", "paused", "done", "dropped"]
export const SECTION_LABEL: Record<Section, string> = {
  active: "Active", paused: "Paused", done: "Done", dropped: "Dropped",
}

export function sectionOf(state: GoalState): Section {
  return state === "proposed" ? "active" : state
}

/** A group's goals by section, the empty ones left out, in SECTIONS' order. */
export function sectionsOf(group: GoalGroup): { section: Section; goals: Goal[] }[] {
  return SECTIONS.map((section) => ({ section, goals: group.goals.filter((g) => sectionOf(g.state) === section) }))
    .filter((s) => s.goals.length > 0)
}

/** The key of a group's or a section's fold (#785): the grouping, the group's key and the section,
 * joined by U+001F, which no home, repo or owner holds (a home name may hold ":"). The stored
 * folds are bounded where they are read (prefs.ts, MAX_FOLDED). */
export function foldKey(by: GoalBy, group: string, section?: Section): string {
  return section === undefined ? `${by}\u001f${group}` : `${by}\u001f${group}\u001f${section}`
}

/** A group's fold (#785): open unless the operator folded it. */
export function groupFolded(prefs: Prefs, group: string): boolean {
  return prefs.goalSections[foldKey(prefs.goalsBy, group)] ?? false
}

/** A section's fold (#785): Active open, the others folded, unless the operator picked; a
 * section with a goal that waits on the operator opens. */
export function sectionFolded(prefs: Prefs, group: string, section: Section, goals: readonly Goal[]): boolean {
  return prefs.goalSections[foldKey(prefs.goalsBy, group, section)]
    ?? !(section === "active" || goals.some((g) => (g.waitsOnYou ?? 0) > 0))
}

/** The chip of a goal that is not simply active: its state, a paused goal's with its reason. */
export function stateChip(goal: Goal): string | null {
  if (goal.state === "active") return null
  return goal.state === "paused" && goal.why ? `paused: ${goal.why}` : goal.state
}

function day(date: string): string {
  const at = Date.parse(`${date}T12:00:00Z`)
  return Number.isNaN(at) ? date : new Date(at).toLocaleDateString([], { day: "numeric", month: "short" })
}

function stamp(at: number): string {
  return new Date(at).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })
}

/** The goals answer, read again every 30 s, and the time of its reading. */
function useGoals(api: ConsoleApi, prefs: Prefs, onFail: (what: string, error: unknown) => void,
  initial: GoalsAnswer | null): { answer: GoalsAnswer | null; now: number } {
  const [answer, setAnswer] = useState<GoalsAnswer | null>(initial)
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    let gone = false
    const load = async () => {
      try {
        const got = await api.goals(prefs.goalsBy, prefs.scope)
        if (!gone) { setAnswer(got); setNow(Date.now()) }
      } catch (error: unknown) {
        if (!gone) onFail("goals", error)
      }
    }
    void load()
    // a record comes with the hourly check or when a step changes: every 30 s is enough
    const timer = setInterval(load, 30_000)
    return () => { gone = true; clearInterval(timer) }
  }, [api, onFail, prefs.goalsBy, prefs.scope])
  return { answer, now }
}

export function Progress({ api, prefs, onPrefs, onFail, initial = null }: {
  api: ConsoleApi
  prefs: Prefs
  onPrefs: (patch: Partial<Prefs>) => void
  onFail: (what: string, error: unknown) => void
  /** The first answer, for a test's static render. */
  initial?: GoalsAnswer | null
}) {
  const { answer, now } = useGoals(api, prefs, onFail, initial)
  const fold = (key: string, folded: boolean) => onPrefs({ goalsFolded: { ...prefs.goalsFolded, [key]: folded } })
  const foldSection = (key: string, folded: boolean) =>
    onPrefs({ goalSections: { ...prefs.goalSections, [key]: folded } })
  const shown = answer ? answer.groups.reduce((n, g) => n + g.goals.length, 0) : 0
  return (
    <>
      <div className="page-head">
        <div className="page-head__title">
          <h1>Progress</h1>
          <span className="page-head__sub">
            What the flock is working towards, as its coordinators estimate it
            {answer ? ` · ${shown} ${shown === 1 ? "goal" : "goals"}` : ""}
          </span>
        </div>
        <ProgressControls prefs={prefs} onPrefs={onPrefs} answer={answer} />
      </div>

      <div className="goal-legend" aria-label="Step states">
        {STEP_STATES.map((s) => (
          <span key={s}><i className={`goal-dot goal-dot--${s}`} aria-hidden="true" />{STEP_LABEL[s]}</span>
        ))}
      </div>

      <Emptiness answer={answer} shown={shown} scope={prefs.scope} />
      {answer && <GoalGroups answer={answer} prefs={prefs} now={now} fold={fold} foldSection={foldSection} />}

      <p className="goal-note">
        Every figure here is an estimate by a coordinator, not a measurement; each card says who
        estimated it and when, and a goal without an estimate says n/a. A coordinator publishes a
        goal as data: its steps, their state and weight, and its estimate. An estimate older than
        two hours is marked stale.
      </p>
    </>
  )
}

/** Group by, and whose goals (the agents list's scope), each with the count of its goals. */
function ProgressControls({ prefs, onPrefs, answer }: {
  prefs: Prefs
  onPrefs: (patch: Partial<Prefs>) => void
  answer: GoalsAnswer | null
}) {
  return (
    <div className="progress-controls">
      <div className="seg" role="group" aria-label="Group the goals by">
        <span className="seg__label">Group by</span>
        {(Object.keys(GOAL_BY_LABEL) as GoalBy[]).map((id) => (
          <button key={id} type="button" aria-pressed={prefs.goalsBy === id}
            className={"seg__btn" + (prefs.goalsBy === id ? " seg__btn--on" : "")}
            onClick={() => onPrefs({ goalsBy: id })}>{GOAL_BY_LABEL[id]}</button>
        ))}
      </div>
      <div className="seg" role="group" aria-label="Whose goals">
        {(Object.keys(SCOPE_LABEL) as Scope[]).map((id) => (
          <button key={id} type="button" aria-pressed={prefs.scope === id}
            className={"seg__btn" + (prefs.scope === id ? " seg__btn--on" : "")}
            onClick={() => onPrefs({ scope: id })}>
            {SCOPE_LABEL[id]}{answer && <span className="seg__count"> {answer.counts[id]}</span>}
          </button>
        ))}
      </div>
    </div>
  )
}

/** "Reading the goals…" before the first answer, why the page is empty after it. */
function Emptiness({ answer, shown, scope }: { answer: GoalsAnswer | null; shown: number; scope: Scope }) {
  if (answer === null) return <p className="goal-empty">Reading the goals…</p>
  if (shown > 0) return null
  return (
    <p className="goal-empty" role="status">
      {answer.reading.reason ?? (scope === "everyone"
        ? "No goal in the homes you may see."
        : `No goal in "${SCOPE_LABEL[scope]}": pick Everyone to see every home you may see.`)}
    </p>
  )
}

type Fold = (key: string, folded: boolean) => void

/** The groups (#785: Group by is the top level), each folding; inside each the goals by state
 * in sections, Active open at first and the others folded with a count. The page's first
 * active goal and those that wait on the operator are open. */
function GoalGroups({ answer, prefs, now, fold, foldSection }: {
  answer: GoalsAnswer
  prefs: Prefs
  now: number
  fold: Fold
  foldSection: Fold
}) {
  const first = answer.groups.flatMap((g) => g.goals).find((g) => sectionOf(g.state) === "active")?.key
  return (
    <>
      {answer.groups.map((group) => {
        const folded = answer.by !== "none" && groupFolded(prefs, group.key)
        return (
          <section key={group.key} className="goal-group" aria-label={group.label}>
            {answer.by !== "none" && (
              <button type="button" className="goal-group__head" aria-expanded={!folded}
                onClick={() => foldSection(foldKey(answer.by, group.key), !folded)}>
                <span className={"goal-chev" + (folded ? "" : " goal-chev--open")} aria-hidden="true">›</span>
                <span className="goal-group__name">{group.label}</span>
                <span className="goal-group__count">{countText(group.goals)}</span>
              </button>
            )}
            {!folded && sectionsOf(group).map(({ section, goals }) => {
              const shut = sectionFolded(prefs, group.key, section, goals)
              return (
                <div key={section} className={`goal-section goal-section--${section}`}>
                  <button type="button" className="goal-section__head" aria-expanded={!shut}
                    aria-label={`${SECTION_LABEL[section]} in ${group.label}`}
                    onClick={() => foldSection(foldKey(answer.by, group.key, section), !shut)}>
                    <span className={"goal-chev" + (shut ? "" : " goal-chev--open")} aria-hidden="true">›</span>
                    {SECTION_LABEL[section]} <span className="goal-group__count">{goals.length}</span>
                  </button>
                  {!shut && goals.map((goal) => (
                    <GoalCard key={goal.key} goal={goal} by={answer.by} now={now}
                      folded={goalFolded(prefs, goal, goal.key === first)}
                      onFold={(f) => fold(goal.key, f)} />
                  ))}
                </div>
              )
            })}
          </section>
        )
      })}
    </>
  )
}

/** "3 goals · 1 paused": a group's count, the unfinished ones and how many of them are paused. */
export function countText(goals: readonly Goal[]): string {
  const open = goals.filter((g) => g.state !== "done" && g.state !== "dropped")
  const paused = open.filter((g) => g.state === "paused").length
  const n = open.length
  const head = n === 0 ? "nothing open" : `${n} ${n === 1 ? "goal" : "goals"}`
  return paused ? `${head} · ${paused} paused` : head
}

export function GoalCard({ goal, by, now, folded, onFold, initialStep }: {
  goal: Goal
  by: GoalBy
  now: number
  folded: boolean
  onFold: (folded: boolean) => void
  initialStep?: number
}) {
  const [picked, setPicked] = useState<number | null>(initialStep ?? null)
  const sel = Math.min(picked ?? currentStep(goal.steps), Math.max(0, goal.steps.length - 1))
  return (
    <section className={`goal goal--${goal.state}`} aria-label={goal.title}>
      <GoalHead goal={goal} by={by} now={now} folded={folded} onFold={onFold} />
      {!folded && (
        <>
          <div className="goal__meta">
            <span>{byText(goal, now)}</span>
            <span>{startText(goal, now)}</span>
            <span>{paceText(goal)}</span>
          </div>
          <StepBoxes steps={goal.steps} sel={sel} onPick={setPicked} />
          <div className="goal__below">
            <StepDetail step={goal.steps[sel]} sel={sel} />
            <TrendPane trend={goal.trend} />
          </div>
        </>
      )}
    </section>
  )
}

/** The card's head: title, place, chips, estimated end and the percent bar; a click folds it. */
function GoalHead({ goal, by, now, folded, onFold }: {
  goal: Goal
  by: GoalBy
  now: number
  folded: boolean
  onFold: (folded: boolean) => void
}) {
  const pct = goal.estimate?.percent ?? null
  const where = whereOf(goal, by)
  const waits = waitsText(goal.waitsOnYou)
  return (
    <button type="button" className="goal__head" aria-expanded={!folded}
      title={folded ? "Unfold this goal" : "Fold this goal"} onClick={() => onFold(!folded)}>
      <span className="goal__line">
        <span className="goal__name">
          <span className={"goal-chev" + (folded ? "" : " goal-chev--open")} aria-hidden="true">›</span>
          <span className="goal__title">{goal.title}</span>
        </span>
        {where && <span className="goal__where">{where}</span>}
        {stateChip(goal) && <span className={`goal-chip goal-chip--${goal.state}`}>{stateChip(goal)}</span>}
        {waits && <span className="goal-chip goal-chip--you">{waits}</span>}
        {goal.stale && (
          <span className="goal-chip goal-chip--stale">
            stale: no update for {since(goal.estimate?.at ?? goal.writtenAt, now)}
          </span>
        )}
        <span className="goal__end">{endText(goal)}</span>
      </span>
      <span className="goal__bar-row">
        <span className="goal__bar" role="img"
          aria-label={pct === null ? "no estimate: n/a" : `${pct} % as estimated`}>
          {pct !== null && <span className="goal__bar-fill" style={{ width: `${pct}%` }} />}
        </span>
        <span className={"goal__pct" + (pct === null ? " goal__pct--na" : "")}>{pct === null ? "n/a" : `${pct} %`}</span>
      </span>
    </button>
  )
}

/** The steps as boxes in their state's colour, as wide as their weight. A name is cut at two
 * lines (#684); the whole step shows in an overlay on hover and on keyboard focus, and a tap
 * picks it, so its detail below says it in full. */
function StepBoxes({ steps, sel, onPick }: { steps: GoalStep[]; sel: number; onPick: (i: number) => void }) {
  // Esc hides the overlay until the pointer or the focus leaves that step (WCAG 1.4.13)
  const [tipOff, setTipOff] = useState<number | null>(null)
  if (steps.length === 0) return null
  return (
    <div className="goal__steps">
      {steps.map((s, i) => (
        <button key={i} type="button" style={{ flexGrow: s.weight }}
          className={"goal-step" + (tipOff === i ? " goal-step--tipless" : "")
            + (i === 0 ? " goal-step--first" : "") + (i === steps.length - 1 ? " goal-step--last" : "")}
          aria-label={`Step ${i + 1}: ${s.name}, ${STEP_LABEL[s.state]}`} aria-pressed={i === sel}
          onKeyDown={(e) => { if (e.key === "Escape") setTipOff(i) }}
          onMouseLeave={() => setTipOff(null)} onBlur={() => setTipOff(null)}
          onClick={() => onPick(i)}>
          <span className={`goal-step__box goal-step__box--${s.state}` + (i === sel ? " goal-step__box--on" : "")}>
            {i + 1}
          </span>
          <span className="goal-step__name">{s.name}</span>
          <span className="goal-step__tip" role="tooltip">
            <span className="goal-step__tip-name">{s.name}</span>
            <span className="goal-step__tip-meta">
              {STEP_LABEL[s.state]}{s.who ? ` · ${s.who}` : ""}{s.links.length ? ` · ${s.links.length} ${s.links.length === 1 ? "link" : "links"}` : ""}
            </span>
          </span>
        </button>
      ))}
    </div>
  )
}

/** The picked step: state, weight, name, who and links. */
function StepDetail({ step, sel }: { step: GoalStep | undefined; sel: number }) {
  if (!step) return <div className="goal__detail"><div className="goal__who">No steps in the record.</div></div>
  return (
    <div className="goal__detail">
      <div className="goal__kicker">Step {sel + 1} · {STEP_LABEL[step.state]}{step.weight > 1 ? ` · weight ${step.weight}` : ""}</div>
      <div className="goal__long">{step.name}</div>
      <div className="goal__who">
        {step.who ?? (step.state === "open" ? "nobody yet" : step.state === "done" ? "finished" : "nobody named")}
      </div>
      {step.state === "waits-human" && <StepWait name={step.name} />}
      {step.links.length > 0 && (
        <div className="goal__links">
          {step.links.map((l) => l.startsWith("https://")
            ? <a key={l} href={l} target="_blank" rel="noopener noreferrer">{linkText(l)}</a>
            : <span key={l}>{l}</span>)}
        </div>
      )}
    </div>
  )
}

/** Where a waiting step is answered (#694): its ask on the Asks page when the step's name
 * names one, else that there is none yet. Nothing here approves or drops. */
function StepWait({ name }: { name: string }) {
  const ask = stepAsk(name)
  return (
    <div className="goal__note">
      {ask
        ? <AskLink ask={{ id: ask, by: "" }}>Answer its ask on the Asks page ({ask})</AskLink>
        : "No ask yet: the 👑 will ask."}
    </div>
  )
}

/** One bar per update of the estimate, and a line on how the end moved. */
function TrendPane({ trend }: { trend: Goal["trend"] }) {
  return (
    <div className="goal__trend">
      <div className="goal__kicker">How the estimate moved</div>
      <div className="goal-trend" aria-label="percent over the updates">
        {trend.map((p, i) => (
          <span key={i}
            className={"goal-trend__bar" + (p.percent === null ? " goal-trend__bar--na"
              : i === trend.length - 1 ? " goal-trend__bar--last" : "")}
            title={`${stamp(p.at)}: ${p.percent === null ? "n/a" : `${p.percent} %`}`}
            style={{ height: `${p.percent === null ? 100 : Math.max(4, p.percent)}%` }} />
        ))}
      </div>
      <div className="goal__note">{endNote(trend)}</div>
    </div>
  )
}
