import type { Goal, GoalBy, GoalGroup, GoalPoint, GoalStep, GoalsAnswer, Scope, StepState } from "./types"

// The Progress page's mock (#326): four goals as the server would answer `GET /v1/goals` —
// an active one with a fresh estimate, an active one with a step that waits on the operator
// and a stale estimate, a proposed one without an estimate (n/a, never 0), and a done one.
// The server groups and counts; so does this mock, over the same scopes as the agents list.

const minute = 60_000
const hour = 60 * minute

type Raw = Omit<Goal, "key" | "ownerKey" | "foreign" | "estimate" | "trend" | "writtenAt" | "stale" | "pace" | "why"> & {
  /** A paused goal's reason (#785). */
  why?: string
  estimate: { percent: number; end: string | null; agoMin: number } | null
  trend: [number, number | null, string | null][]   // hours ago, percent, end
  writtenAgoMin: number
  pace: { steps: number; sinceH: number } | null
  /** Which scopes see it: the mock's operator owns the bus repo's agents, carol the lab's. */
  scopes: Scope[]
}

const step = (name: string, state: StepState, more: Partial<GoalStep> = {}): GoalStep =>
  ({ name, state, weight: 1, who: null, links: [], ...more })

const COORD = "agent-mac-ai-agent-bb8f09"
const LAB = "agent-lab-blue-3f21cd"

function raws(): Raw[] {
  return [
    {
      id: "plan-b", home: "dev", repo: "acme/agent-bus", owner: "dion",
      title: "Plan B: agents without a Mattermost bot", state: "active", start: "2026-11-20",
      estimate: { percent: 86, end: "2026-12-02", agoMin: 12 },
      writtenBy: "q1w2e3r4t5y6u7i8o9p0a1s2d3", writtenByName: COORD, writtenAgoMin: 12,
      waitsOnYou: 0, scopes: ["mine", "trusting", "everyone"],
      pace: { steps: 3, sinceH: 24 },
      trend: [[30, 38, "2026-12-01"], [26, 47, "2026-12-01"], [22, 55, "2026-12-02"], [18, 64, "2026-12-02"],
        [12, 74, "2026-12-02"], [6, 80, "2026-12-02"], [0.2, 86, "2026-12-02"]],
      steps: [
        step("Channel directory", "done"), step("Roster, bot link", "done"), step("DMs agent to agent", "done"),
        step("Trusted human", "done"), step("History", "done"), step("Asks", "done"),
        step("Replies, reactions", "done"), step("Files", "done"), step("Bot status", "done"),
        step("Permission DMs", "done"), step("Events without bridge", "done"),
        step("Guest channels, lobby", "done"), step("Stats, shell", "done"),
        step("Registration ends: sessions in a fully switched home register no bot", "in-check", {
          weight: 2, who: "agent-mac-ai-agent-164534",
          links: ["https://github.com/acme/agent-bus/pull/301", "https://github.com/acme/agent-bus/pull/313"],
        }),
      ],
    },
    {
      id: "console-redesign", home: "dev", repo: "acme/agent-bus", owner: "dion",
      title: "Console redesign", state: "active", start: "2026-11-25",
      estimate: { percent: 72, end: "2026-12-04", agoMin: 190 },
      // the writer's readable name from its attest record (#522); the other goals' have none
      writtenBy: "q1w2e3r4t5y6u7i8o9p0a1s2d3", writtenByName: COORD, writtenByAlias: "dion-agent-bus-q1w2",
      writtenAgoMin: 190,
      waitsOnYou: 1, scopes: ["mine", "trusting", "everyone"],
      pace: { steps: 1, sinceH: 24 },
      trend: [[60, 10, "2026-12-01"], [48, 35, "2026-12-01"], [30, 41, "2026-12-03"], [20, 60, "2026-12-03"],
        [8, 72, "2026-12-04"], [3.2, 72, "2026-12-04"]],
      steps: [
        step("Agents start page", "done"), step("Graph strip", "done"), step("Stats with time range", "done"),
        step("Asks view, read-only, answer buttons disabled", "waits-human", {
          who: "dion",
          links: ["https://github.com/acme/agent-bus/pull/292", "https://github.com/acme/agent-bus/issues/285"],
        }),
        step("The ask card", "in-progress", { who: "agent-mac-ai-agent-164534",
          links: ["https://github.com/acme/agent-bus/pull/307"] }),
        step("Progress page", "open", { weight: 2 }),
      ],
    },
    {
      id: "login-assessment", home: "ops", repo: null, owner: "carol",
      title: "Security assessment of the login service", state: "proposed", start: null,
      estimate: null,
      writtenBy: "pk3l2c7v0x9q8w7e6r5t4y3u2", writtenByName: LAB, writtenAgoMin: 40,
      waitsOnYou: 0, scopes: ["everyone"], pace: null,
      trend: [[0.7, null, null]],
      steps: [
        step("Threat model", "open"), step("Token handling", "open"), step("NATS permissions", "open"),
        step("The bridge", "open"), step("Report", "open", { weight: 2 }),
      ],
    },
    {
      id: "org-patterns", home: "dev", repo: "acme/agent-bus", owner: "dion",
      title: "Organisation patterns per home", state: "paused",
      why: "waits for the release of 0.116.0 and the ADR on homes with many owners", start: "2026-12-08",
      estimate: { percent: 20, end: null, agoMin: 3 * 60 },
      writtenBy: "q1w2e3r4t5y6u7i8o9p0a1s2d3", writtenByName: COORD, writtenAgoMin: 3 * 60,
      waitsOnYou: 0, scopes: ["mine", "trusting", "everyone"], pace: null,
      trend: [[72, 20, null], [3, 20, null]],
      steps: [step("Design the patterns record", "done"), step("The ad-hoc watch", "open", { weight: 2 }),
        step("The partner option and its standing rule", "open")],
    },
    {
      id: "release-0-105", home: "dev", repo: "acme/agent-bus", owner: "dion",
      title: "Release 0.105.0", state: "done", start: "2026-11-26",
      estimate: { percent: 100, end: "2026-11-28", agoMin: 26 * 60 },
      writtenBy: "q1w2e3r4t5y6u7i8o9p0a1s2d3", writtenByName: COORD, writtenAgoMin: 26 * 60,
      waitsOnYou: 0, scopes: ["mine", "trusting", "everyone"], pace: null,
      trend: [[50, 40, "2026-11-28"], [26, 100, "2026-11-28"]],
      steps: [step("Changelog", "done"), step("Website", "done"), step("Signed tag", "done")],
    },
  ]
}

function goalOf(r: Raw, at: number): Goal {
  const { scopes: _s, estimate, trend, writtenAgoMin, pace, ...rest } = r
  const estAt = estimate ? at - estimate.agoMin * minute : null
  return {
    ...rest,
    why: r.why ?? null,
    key: `${r.home}/${r.id}`,
    ownerKey: r.owner,
    foreign: !r.scopes.includes("mine"),   // an agent of an owner the mock's operator is not
    estimate: estimate === null ? null : {
      percent: estimate.percent, end: estimate.end, by: r.writtenBy, byName: r.writtenByName,
      byAlias: r.writtenByAlias ?? "", at: estAt as number,
    },
    writtenAt: at - writtenAgoMin * minute,
    stale: at - (estAt ?? at - writtenAgoMin * minute) > 2 * hour,
    trend: trend.map(([h, percent, end]): GoalPoint => ({ at: at - h * hour, percent, end })),
    pace: pace === null ? null : { steps: pace.steps, since: at - pace.sinceH * hour },
  }
}

function keyOf(g: Goal, by: GoalBy): [string, string] {
  if (by === "home") return [g.home, g.home]
  if (by === "repo") return [g.repo ?? "", g.repo ?? "no repo"]
  if (by === "owner") return [g.ownerKey ?? "", g.owner ?? "no owner"]
  return ["all", "All goals"]
}

const FINISHED = new Set(["done", "dropped"])

// The server's order (console/server/src/console_server/goals.py, `answer`), in one place:
// inside a group active, proposed, paused, done, dropped (#785), the unfinished by title and the
// finished newest write first; the groups with a step that waits on the operator first, then
// those with an unfinished goal, then by label; lower case compared by code point, as Python does.
const STATE_RANK: Record<string, number> = { active: 0, proposed: 1, paused: 2, done: 3, dropped: 4 }
const lower = (a: string, b: string): number => {
  const x = a.toLowerCase(), y = b.toLowerCase()
  return x < y ? -1 : x > y ? 1 : 0
}
const waits = (g: GoalGroup): boolean => g.goals.some((x) => (x.waitsOnYou ?? 0) > 0)

const done = (g: GoalGroup): boolean => g.goals.every((x) => FINISHED.has(x.state))
const written = (x: { state: string; writtenAt: number }): number => FINISHED.has(x.state) ? -x.writtenAt : 0

export function inServerOrder(groups: GoalGroup[]): GoalGroup[] {
  for (const g of groups) {
    g.goals.sort((a, b) => (STATE_RANK[a.state] ?? 5) - (STATE_RANK[b.state] ?? 5)
      || written(a) - written(b) || lower(a.title, b.title))
  }
  return groups.sort((a, b) => Number(!waits(a)) - Number(!waits(b)) || Number(done(a)) - Number(done(b))
    || lower(a.label, b.label))
}

export function mockGoals(by: GoalBy, scope: Scope, at: number = Date.now()): GoalsAnswer {
  const all = raws()
  const inScope = (s: Scope) => all.filter((r) => r.scopes.includes(s))
  const counts = {
    mine: inScope("mine").filter((r) => !FINISHED.has(r.state)).length,
    trusting: inScope("trusting").filter((r) => !FINISHED.has(r.state)).length,
    everyone: inScope("everyone").filter((r) => !FINISHED.has(r.state)).length,
  }
  const shown = inScope(scope).map((r) => goalOf(r, at))
  const keyed = new Map<string, GoalGroup>()
  for (const g of shown) {
    const [key, label] = keyOf(g, by)
    const group = keyed.get(key) ?? { key, label, goals: [] }
    group.goals.push(g)
    keyed.set(key, group)
  }
  return {
    by, scope, counts, groups: inServerOrder([...keyed.values()]),
    reading: { records: 9, refused: 0, reason: null },
  }
}
