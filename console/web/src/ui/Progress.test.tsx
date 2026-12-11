// The Progress page (#326, RT-6.43 step 13): the coordinator's estimate as the record states
// it, who estimated and when, n/a without an estimate (never 0), the chips, the steps by
// state and weight, the trend's line, and the fold remembered per person.
import { describe, expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { inServerOrder, mockGoals } from "../api/mockGoals"
import { mockApi } from "../api/mock"
import type { Goal } from "../api/types"
import { DEFAULT_PREFS } from "../prefs"
import {
  GoalCard, Progress, byText, countText, currentStep, endNote, endText, foldKey, goalFolded, groupFolded, linkText, sectionFolded,
  sectionOf, sectionsOf, startText, stateChip, stepAsk, waitsText, whereOf,
} from "./Progress"

const AT = Date.parse("2026-11-29T12:00:00Z")
const answer = mockGoals("home", "everyone", AT)
const all: Goal[] = answer.groups.flatMap((g) => g.goals)
const byId = (id: string): Goal => all.find((g) => g.id === id) as Goal

describe("Progress (#326)", () => {
  it("draws one card per goal in its group, the legend, and the paused and done sections folded (#785)", () => {
    const html = renderToStaticMarkup(<Progress api={mockApi()} prefs={{ ...DEFAULT_PREFS, scope: "everyone" }}
      onPrefs={() => {}} onFail={() => {}} initial={answer} />)
    expect(html).toContain("<h1>Progress</h1>")
    for (const label of ["done", "in check", "in progress", "waits on a human", "open"]) {
      expect(html).toContain(`</i>${label}</span>`)
    }
    expect(html).toContain("Plan B: agents without a Mattermost bot")
    expect(html).toContain("Security assessment of the login service")
    // the paused and the done goal are in their folded sections of dev, not shown as cards
    expect(html).toMatch(/aria-label="Paused in dev">.*Paused <span class="goal-group__count">1</)
    expect(html).toMatch(/aria-label="Done in dev">.*Done <span class="goal-group__count">1</)
    expect(html).not.toContain("Release 0.105.0")
    expect(html).not.toContain("Organisation patterns per home")
    expect(html).toContain('aria-label="Active in dev"')
    expect(html).toContain('seg__btn--on">Everyone<span class="seg__count"> 4</span>')
    expect(html).toContain("not a measurement")
  })

  it("shows the record's percent and end, and n/a without an estimate, never 0", () => {
    const proposed = byId("login-assessment")
    expect(proposed.estimate).toBeNull()
    const html = renderToStaticMarkup(<GoalCard goal={proposed} by="home" now={AT} folded={false} onFold={() => {}} />)
    expect(html).toContain(">n/a</span>")
    expect(html).not.toMatch(/>0 %</)
    expect(endText(proposed)).toBe("estimated end: n/a")
    expect(byText(proposed, AT)).toMatch(/^no estimate yet: n\/a/)
    expect(html).toContain(">proposed<")
    const plan = byId("plan-b")
    const card = renderToStaticMarkup(<GoalCard goal={plan} by="home" now={AT} folded={true} onFold={() => {}} />)
    expect(card).toContain(">86 %<")
    expect(card).toContain('style="width:86%"')
    expect(byText(plan, AT)).toBe("estimated by the coordinator agent-mac-ai-agent-bb8f09, 12 min ago")
  })

  it("names who estimated by the readable name, the server's name in brackets (#522, RT-6.43 step 13)", () => {
    const redesign = byId("console-redesign")
    expect(byText(redesign, AT)).toMatch(/^estimated by the coordinator dion-agent-bus-q1w2 \(agent-mac-ai-agent-bb8f09\), /)
    // no readable name, or one not in the service's form: the name alone, as before
    const plain = { ...redesign, estimate: { ...redesign.estimate!, byAlias: "<b>x-y</b>" } }
    expect(byText(plain, AT)).toMatch(/^estimated by the coordinator agent-mac-ai-agent-bb8f09, /)
    const unestimated = { ...redesign, estimate: null }
    expect(byText(unestimated, AT)).toContain("record by dion-agent-bus-q1w2 (agent-mac-ai-agent-bb8f09)")
  })

  it("marks a stale estimate and the steps that wait on the operator", () => {
    const redesign = byId("console-redesign")
    const html = renderToStaticMarkup(<GoalCard goal={redesign} by="home" now={AT} folded={true} onFold={() => {}} />)
    expect(html).toContain("1 step waits on you")
    expect(html).toContain("stale: no update for 3 h")
    expect(waitsText(2)).toBe("2 steps wait on you")
    expect(waitsText(null)).toBe("")
    // folded: only the title line and the bar
    expect(html).not.toContain("goal__steps")
    expect(html).toContain('aria-expanded="false"')
  })

  it("links a waiting step to the ask its name names, else says none is asked yet (#694)", () => {
    expect(stepAsk("approve the drop, ask n1:ai-agent-bus-dev:11759")).toBe("n1:ai-agent-bus-dev:11759")
    expect(stepAsk("two: n1:home:7 then n1:home:9")).toBe("n1:home:7") // the first wins
    expect(stepAsk("no ask here, only #694 and 11759")).toBeNull()
    expect(stepAsk("xn1:home:7 or n1:home:7:8")).toBeNull() // only a whole id
    expect(stepAsk("n1:a.b:7, n1:home:0 and n1:home:7")).toBe("n1:home:7") // only a real id (NATS_POST_ID)
    const redesign = byId("console-redesign")
    const waiting = (name: string): Goal => ({
      ...redesign, steps: [{ name, state: "waits-human", weight: 1, who: "dembaca", links: [] }],
    })
    const linked = renderToStaticMarkup(
      <GoalCard goal={waiting("dembaca's go, ask n1:ai-agent-bus-dev:11759")} by="home" now={AT}
        folded={false} onFold={() => {}} />)
    expect(linked).toContain('href="?view=asks&amp;ask=n1%3Aai-agent-bus-dev%3A11759"')
    expect(linked).toContain("Answer its ask on the Asks page")
    const none = renderToStaticMarkup(
      <GoalCard goal={waiting("dembaca's go")} by="home" now={AT} folded={false} onFold={() => {}} />)
    expect(none).toContain("No ask yet: the 👑 will ask.")
    expect(none).not.toContain("view=asks")
  })

  it("draws the steps numbered, as wide as their weight, the current one's details below", () => {
    const plan = byId("plan-b")
    const html = renderToStaticMarkup(<GoalCard goal={plan} by="home" now={AT} folded={false} onFold={() => {}} />)
    expect(html.match(/goal-step__box--done/g)).toHaveLength(13)
    expect(html).toContain("goal-step__box--in-check goal-step__box--on")
    expect(html).toContain('style="flex-grow:2"')
    expect(currentStep(plan.steps)).toBe(13)
    expect(html).toContain("Step 14 · in check · weight 2")
    expect(html).toContain('href="https://github.com/acme/agent-bus/pull/301"')
    expect(html).toContain('rel="noopener noreferrer"')
    expect(html).toContain(">PR #301<")
    expect(html).toContain("How the estimate moved")
    expect(html.match(/goal-trend__bar/g)?.length).toBeGreaterThanOrEqual(plan.trend.length)
  })

  it("leaves out of the card what the page is grouped by", () => {
    const plan = byId("plan-b")
    expect(whereOf(plan, "home")).toBe("acme/agent-bus · owner dion")
    expect(whereOf(plan, "repo")).toBe("dev · owner dion")
    expect(whereOf(byId("login-assessment"), "owner")).toBe("ops · no repo · written by an agent of carol")
  })

  it("marks a foreign agent's record in every grouping, an unknown owner too", () => {
    const foreign = byId("login-assessment")
    expect(foreign.foreign).toBe(true)
    for (const by of ["home", "repo", "owner", "none"] as const) {
      expect(whereOf(foreign, by)).toContain("written by an agent of carol")
    }
    expect(whereOf({ ...foreign, owner: null, ownerKey: null }, "owner"))
      .toBe("ops · no repo · written by an agent of an unknown owner")
    // the operator's own agent: no mark, the owner as the place line had it
    expect(whereOf(byId("plan-b"), "none")).toBe("dev · acme/agent-bus · owner dion")
  })

  it("says in one line how the estimated end moved", () => {
    expect(endNote([])).toBe("No estimated end in the updates yet.")
    const one = endNote([{ at: AT, percent: 5, end: "2026-12-02" }, { at: AT + 1, percent: 9, end: "2026-12-02" }])
    expect(one).toMatch(/^Estimated end: first .* unchanged since\.$/)
    const moved = endNote([{ at: AT, percent: 5, end: "2026-12-01" }, { at: AT + 1, percent: null, end: null },
      { at: AT + 2, percent: 9, end: "2026-12-03" }])
    expect(moved).toMatch(/^Estimated end moved once: /)
  })

  it("draws n/a in the trend unlike 0 %, says no 'so far' before the start, links https only", () => {
    const plan = byId("plan-b")
    const odd: Goal = { ...plan, start: "2027-01-10",
      trend: [{ at: AT - 2, percent: null, end: null }, { at: AT - 1, percent: 0, end: null }, { at: AT, percent: 5, end: null }],
      steps: [{ name: "s", state: "open", weight: 1, who: null, links: ["javascript:alert(1)", "https://example.org/x"] }] }
    const html = renderToStaticMarkup(<GoalCard goal={odd} by="home" now={AT} folded={false} onFold={() => {}} />)
    expect(html).toContain('goal-trend__bar goal-trend__bar--na" title="')
    expect(html).toMatch(/--na"[^>]*style="height:100%"/)
    expect(html).toMatch(/: 0 %" style="height:4%"/)
    expect(startText(odd, AT)).toMatch(/^starts /)
    expect(startText(plan, AT)).toMatch(/so far$/)
    expect(html).not.toContain('href="javascript')
    expect(html).toContain("<span>javascript:alert(1)</span>")
    expect(html).toContain('href="https://example.org/x"')
  })

  it("names GitHub links by kind and number, others by host and path", () => {
    expect(linkText("https://github.com/acme/agent-bus/issues/285")).toBe("Issue #285")
    expect(linkText("https://docs.example.org/plan")).toBe("docs.example.org/plan")
  })

  it("folds per person: the first goal and those that wait on the operator open at first", () => {
    const plan = byId("plan-b")
    const redesign = byId("console-redesign")
    expect(goalFolded(DEFAULT_PREFS, plan, false)).toBe(true)
    expect(goalFolded(DEFAULT_PREFS, plan, true)).toBe(false)
    expect(goalFolded(DEFAULT_PREFS, redesign, false)).toBe(false)
    expect(goalFolded({ ...DEFAULT_PREFS, goalsFolded: { [redesign.key]: true } }, redesign, false)).toBe(true)
  })

  it("keeps the server's order: active before proposed, then title; groups that wait on you first", () => {
    const g = (title: string, state: Goal["state"], waitsOnYou = 0): Goal => ({ ...byId("plan-b"), title, state, waitsOnYou })
    const ordered = inServerOrder([
      { key: "b", label: "beta", goals: [g("Zed", "proposed"), g("alpha", "active"), g("Beta", "active")] },
      { key: "a", label: "Alpha", goals: [g("x", "active")] },
      { key: "c", label: "gamma", goals: [g("y", "proposed", 1)] },
    ])
    expect(ordered.map((x) => x.key)).toEqual(["c", "a", "b"])
    expect(ordered[2].goals.map((x) => x.title)).toEqual(["alpha", "Beta", "Zed"])
  })

  it("groups like the agents list: the group's name is not repeated on the card", () => {
    const byRepo = mockGoals("repo", "everyone", AT)
    expect(byRepo.groups.map((g) => g.label).sort()).toEqual(["acme/agent-bus", "no repo"])
    expect(mockGoals("none", "mine", AT).groups.map((g) => g.label)).toEqual(["All goals"])
    expect(mockGoals("home", "mine", AT).counts).toEqual({ mine: 3, trusting: 3, everyone: 4 })
  })

  it("sorts a group's goals into Active, Paused, Done and Dropped, proposed with the active (#785)", () => {
    const dev = answer.groups.find((g) => g.key === "dev")!
    expect(sectionsOf(dev).map((x) => [x.section, x.goals.map((g) => g.id)])).toEqual([
      ["active", ["console-redesign", "plan-b"]],  // by title, as the server sorts
      ["paused", ["org-patterns"]],
      ["done", ["release-0-105"]],
    ])
    expect(sectionOf("proposed")).toBe("active")
    expect(countText(dev.goals)).toMatch(/goals · 1 paused$/)
    expect(countText([byId("release-0-105")])).toBe("nothing open")
  })

  it("folds groups and sections per person: groups open, Active open, the rest folded (#785)", () => {
    const paused = [byId("org-patterns")]
    expect(groupFolded(DEFAULT_PREFS, "dev")).toBe(false)
    expect(sectionFolded(DEFAULT_PREFS, "dev", "active", [byId("plan-b")])).toBe(false)
    expect(sectionFolded(DEFAULT_PREFS, "dev", "paused", paused)).toBe(true)
    expect(sectionFolded(DEFAULT_PREFS, "dev", "done", [byId("release-0-105")])).toBe(true)
    // a section with a step that waits on the operator opens
    expect(sectionFolded(DEFAULT_PREFS, "dev", "paused", [{ ...paused[0], waitsOnYou: 1 }])).toBe(false)
    const picked = { ...DEFAULT_PREFS, goalSections: {
      [foldKey("home", "dev")]: true, [foldKey("home", "dev", "paused")]: false, [foldKey("repo", "dev")]: false } }
    expect(groupFolded(picked, "dev")).toBe(true)
    expect(sectionFolded(picked, "dev", "paused", paused)).toBe(false)
    expect(groupFolded({ ...picked, goalsBy: "repo" }, "dev")).toBe(false)  // per grouping
    // a home name may hold ":": its keys never meet another group's
    expect(foldKey("home", "a:b")).not.toBe(foldKey("home", "a", "b" as never))
    const html = renderToStaticMarkup(<Progress api={mockApi()} prefs={{ ...picked, scope: "everyone",
      goalSections: { [foldKey("home", "dev", "paused")]: false } }}
      onPrefs={() => {}} onFail={() => {}} initial={answer} />)
    expect(html).toContain("Organisation patterns per home")
  })

  it("shows a paused goal's reason in its chip (#785)", () => {
    const paused = byId("org-patterns")
    expect(stateChip(paused)).toBe("paused: waits for the release of 0.116.0 and the ADR on homes with many owners")
    expect(stateChip(byId("plan-b"))).toBeNull()
    expect(stateChip(byId("login-assessment"))).toBe("proposed")
    const html = renderToStaticMarkup(<GoalCard goal={paused} by="home" now={AT} folded={true} onFold={() => {}} />)
    expect(html).toContain('goal-chip goal-chip--paused">paused: waits for the release of 0.116.0')
  })

  it("cuts a step's name and shows the whole step in an overlay on hover or focus (#684)", () => {
    const plan = byId("plan-b")
    const long: Goal = { ...plan, steps: [{ name: "A very long step name ".repeat(6).trim(), state: "in-progress",
      weight: 1, who: "dion", links: ["https://github.com/acme/agent-bus/pull/1"] }] }
    const html = renderToStaticMarkup(<GoalCard goal={long} by="home" now={AT} folded={false} onFold={() => {}} />)
    expect(html).toContain('class="goal-step__tip" role="tooltip"')
    expect(html).toContain('<span class="goal-step__tip-meta">in progress · dion · 1 link</span>')
    expect(html).toContain('aria-label="Step 1: A very long step name')
    expect(html).not.toMatch(/class="goal-step[^"]*"[^>]*title=/)  // the overlay, not the browser's title
    expect(html).toContain("goal-step goal-step--first goal-step--last")  // kept inside the card's edges
  })
})
