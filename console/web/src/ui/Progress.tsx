import { useEffect, useState } from "react"
import type { ConsoleApi, Goal, GoalBy, GoalPoint, GoalsAnswer, GoalStep, Scope, StepState } from "../api/types"
import { STEP_STATES } from "../api/types"
import { since } from "../clock"
import type { Prefs } from "../prefs"
import { SCOPE_LABEL } from "./AgentList"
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
  if (by === "owner") return ""
  if (!goal.owner) return "no owner"
  return goal.foreign ? `written by an agent of ${goal.owner}` : `owner ${goal.owner}`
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

/** Who estimated and when: the honesty line of every card. */
export function byText(goal: Goal, now: number): string {
  if (!goal.estimate) return `no estimate yet: n/a · record by ${goal.writtenByName}, ${since(goal.writtenAt, now)} ago`
  return `estimated by the coordinator ${goal.estimate.byName}, ${since(goal.estimate.at, now)} ago`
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

function day(date: string): string {
  const at = Date.parse(`${date}T12:00:00Z`)
  return Number.isNaN(at) ? date : new Date(at).toLocaleDateString([], { day: "numeric", month: "short" })
}

function stamp(at: number): string {
  return new Date(at).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })
}

export function Progress({ api, prefs, onPrefs, onFail, initial = null }: {
  api: ConsoleApi
  prefs: Prefs
  onPrefs: (patch: Partial<Prefs>) => void
  onFail: (what: string, error: unknown) => void
  /** The first answer, for a test's static render. */
  initial?: GoalsAnswer | null
}) {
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

  const fold = (key: string, folded: boolean) => onPrefs({ goalsFolded: { ...prefs.goalsFolded, [key]: folded } })
  const shown = answer ? answer.groups.reduce((n, g) => n + g.goals.length, 0) : 0
  const first = answer?.groups[0]?.goals[0]?.key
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
      </div>

      <div className="goal-legend" aria-label="Step states">
        {STEP_STATES.map((s) => (
          <span key={s}><i className={`goal-dot goal-dot--${s}`} aria-hidden="true" />{STEP_LABEL[s]}</span>
        ))}
      </div>

      {answer === null && <p className="goal-empty">Reading the goals…</p>}
      {answer !== null && shown === 0 && (
        <p className="goal-empty" role="status">
          {answer.reading.reason ?? (prefs.scope === "everyone"
            ? "No goal in the homes you may see."
            : `No goal in "${SCOPE_LABEL[prefs.scope]}": pick Everyone to see every home you may see.`)}
        </p>
      )}

      {answer?.groups.map((group) => (
        <section key={group.key} className="goal-group" aria-label={group.label}>
          {answer.by !== "none" && (
            <div className="goal-group__head">
              <span className="goal-group__name">{group.label}</span>
              <span className="goal-group__count">{group.goals.length} {group.goals.length === 1 ? "goal" : "goals"}</span>
            </div>
          )}
          {group.goals.map((goal) => (
            <GoalCard key={goal.key} goal={goal} by={answer.by} now={now}
              folded={goalFolded(prefs, goal, goal.key === first)} onFold={(f) => fold(goal.key, f)} />
          ))}
        </section>
      ))}

      {answer !== null && answer.finished.length > 0 && (
        <section className="goal-finished" aria-label="Done and dropped">
          <button type="button" className="goal-finished__head" aria-expanded={prefs.finished === "open"}
            onClick={() => onPrefs({ finished: prefs.finished === "open" ? "folded" : "open" })}>
            <span className={"goal-chev" + (prefs.finished === "open" ? " goal-chev--open" : "")} aria-hidden="true">›</span>
            Done and dropped <span className="goal-group__count">{answer.finished.length}</span>
          </button>
          {prefs.finished === "open" && answer.finished.map((goal) => (
            <GoalCard key={goal.key} goal={goal} by={answer.by} now={now}
              folded={prefs.goalsFolded[goal.key] ?? true} onFold={(f) => fold(goal.key, f)} />
          ))}
        </section>
      )}

      <p className="goal-note">
        Every figure here is the coordinator's estimate, not a measurement; each card says who
        estimated it and when, and a goal without an estimate says n/a. A coordinator publishes a
        goal as data: its steps, their state and weight, and its estimate. An estimate older than
        two hours is marked stale.
      </p>
    </>
  )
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
  const cur: GoalStep | undefined = goal.steps[sel]
  const pct = goal.estimate?.percent ?? null
  const where = whereOf(goal, by)
  const waits = waitsText(goal.waitsOnYou)
  return (
    <section className={`goal goal--${goal.state}`} aria-label={goal.title}>
      <button type="button" className="goal__head" aria-expanded={!folded}
        title={folded ? "Unfold this goal" : "Fold this goal"} onClick={() => onFold(!folded)}>
        <span className="goal__line">
          <span className="goal__name">
            <span className={"goal-chev" + (folded ? "" : " goal-chev--open")} aria-hidden="true">›</span>
            <span className="goal__title">{goal.title}</span>
          </span>
          {where && <span className="goal__where">{where}</span>}
          {goal.state !== "active" && <span className={`goal-chip goal-chip--${goal.state}`}>{goal.state}</span>}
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
      {!folded && (
        <>
          <div className="goal__meta">
            <span>{byText(goal, now)}</span>
            <span>{startText(goal, now)}</span>
            <span>{paceText(goal)}</span>
          </div>
          {goal.steps.length > 0 && (
            <div className="goal__steps">
              {goal.steps.map((s, i) => (
                <button key={i} type="button" className="goal-step" style={{ flexGrow: s.weight }}
                  title={`${s.name}: ${STEP_LABEL[s.state]}`} aria-pressed={i === sel}
                  onClick={() => setPicked(i)}>
                  <span className={`goal-step__box goal-step__box--${s.state}` + (i === sel ? " goal-step__box--on" : "")}>
                    {i + 1}
                  </span>
                  <span className="goal-step__name">{s.name}</span>
                </button>
              ))}
            </div>
          )}
          <div className="goal__below">
            <div className="goal__detail">
              {cur ? (
                <>
                  <div className="goal__kicker">Step {sel + 1} · {STEP_LABEL[cur.state]}{cur.weight > 1 ? ` · weight ${cur.weight}` : ""}</div>
                  <div className="goal__long">{cur.name}</div>
                  <div className="goal__who">
                    {cur.who ?? (cur.state === "open" ? "nobody yet" : cur.state === "done" ? "finished" : "nobody named")}
                  </div>
                  {cur.links.length > 0 && (
                    <div className="goal__links">
                      {cur.links.map((l) => l.startsWith("https://")
                        ? <a key={l} href={l} target="_blank" rel="noopener noreferrer">{linkText(l)}</a>
                        : <span key={l}>{l}</span>)}
                    </div>
                  )}
                </>
              ) : <div className="goal__who">No steps in the record.</div>}
            </div>
            <div className="goal__trend">
              <div className="goal__kicker">How the estimate moved</div>
              <div className="goal-trend" aria-label="percent over the updates">
                {goal.trend.map((p, i) => (
                  <span key={i}
                    className={"goal-trend__bar" + (p.percent === null ? " goal-trend__bar--na"
                      : i === goal.trend.length - 1 ? " goal-trend__bar--last" : "")}
                    title={`${stamp(p.at)}: ${p.percent === null ? "n/a" : `${p.percent} %`}`}
                    style={{ height: `${p.percent === null ? 100 : Math.max(4, p.percent)}%` }} />
                ))}
              </div>
              <div className="goal__note">{endNote(goal.trend)}</div>
            </div>
          </div>
        </>
      )}
    </section>
  )
}
