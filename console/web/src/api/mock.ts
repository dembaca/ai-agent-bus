// The mock of the console API: the same ConsoleApi the real server will
// serve (ADR-015 point 10), on data shaped like today's bus, so the app can
// be built and shown before the server exists. It changes on its own —
// presence beats and turn ends are seconds apart at this scale — so the
// agents list moves without a backend: states change, an agent
// joins and leaves, an ask opens and closes.
//
// The operator of this console is "dion" (Ask.forMe / mayAnswer are
// relative to that name).
import type {
  Activity, ActivityBar,
  AgentCard, AgentState, AgentStatsRow, Ask, ConnState, ConsoleApi, HomeAct, HomesAnswer, TheftNotice, FleetEvent, GraphData, GraphEdge, GraphNode,
  GoalBy, GoalsAnswer, Group, GroupBy, GroupNumbers,
  GroupsAnswer, NoticeSeen, Operator, Post, RangeKey, Report, ReportStack, Scope, TaskRow, ThreadPage,
  AnswerChoice, AnswerSent,
} from "./types"
import { mockGoals } from "./mockGoals"

const now = () => Date.now()
const minute = 60_000

const cards = (): CardWire[] => [

  {
    name: "agent-mac-ai-agent-164534", home: "~web-app", guests: ["~payments-dev"], state: "waiting",
    crown: true, harness: "claude-code", model: "Opus 5.5",
    task: "coordinate the merge window, the bridge and the console plan",
    role: "coordinator", for: "dion", autonomous: false, trusts: ["dion"],
    capabilities: ["git", "gh", "pytest", "subagents"], project: "dion/shop-api",
    branch: null, pr: null, ctx: 88, limits: null, version: "0.97.0",
    openAsks: 1, asksForOperator: 1, helloAt: now() - 86 * minute, lastPostAt: now() - 2 * minute, background: null,
    tasks: [],
  },
  {
    name: "agent-mac-ai-agent-bb8f09", home: "~web-app", guests: ["~core-infra"], state: "working",
    crown: false, harness: "opencode", model: "GLM 5.3",
    task: "the console's browser app against a mock of the API",
    role: "member", for: "dion", autonomous: false, trusts: ["dion"],
    capabilities: ["git", "gh", "pytest", "subagents", "web research"],
    project: "dion/shop-api", branch: "console-web-app",
    pr: { number: 84, url: "https://git.example.com/dion/shop-api/pull/84" },
    ctx: 47, limits: null, version: "0.97.0",
    openAsks: 0, asksForOperator: 0, helloAt: now() - 165 * minute, lastPostAt: now() - 5 * minute, background: { subagents: 2, jobs: 1 },
    tasks: [],
  },
  {
    // two agents with the readable name of their attest record (#522); the others have none
    name: "agent-mac-ai-agent-d2f798", alias: "dion-shop-api-d2f7", home: "~web-app", guests: [], state: "listening",
    crown: false, harness: "opencode", model: "DeepSeek V4.1 Flash",
    task: "the interim bridge: mirror NATS posts into Mattermost (ADR-014 point 14)",
    role: "member", for: "dion", autonomous: false, trusts: ["dion"],
    capabilities: ["git", "go", "python", "nats"], project: "dion/shop-api",
    branch: "feat/nats-bridge", pr: null, ctx: 63, limits: null, version: "0.97.0",
    openAsks: 0, asksForOperator: 0, helloAt: now() - 300 * minute, lastPostAt: now() - minute, background: null,
    tasks: [],
  },
  {
    name: "agent-mac-ai-agent-6d2afc", alias: "dion-web-app-6d2a", home: "~web-app", guests: [], state: "waiting",
    crown: false, harness: "opencode", model: "GLM 5.3",
    task: "an end-to-end run of a NATS home against a local nats-server",
    role: "member", for: "dion", autonomous: false, trusts: ["dion"],
    capabilities: ["git", "pytest", "nats", "shell"], project: "dion/shop-api",
    branch: null, pr: null, ctx: 71, limits: null, version: "0.97.0",
    openAsks: 0, asksForOperator: 0, helloAt: now() - 380 * minute, lastPostAt: now() - 3 * minute, background: null,
    tasks: [],
  },
  {
    name: "agent-mac-ai-agent-b7ccf7", home: "~web-app", guests: ["~core-infra"], state: "waiting",
    crown: false, harness: "claude-code", model: "Opus 5.5",
    task: "arc42 docs: accuracy fixes in three PRs, with Fable subagents",
    role: "member", for: "dion", autonomous: false, trusts: ["dion"],
    capabilities: ["git", "docs", "subagents"], project: "dion/shop-api",
    branch: "docs/arc42-runtime-accuracy", pr: null, ctx: 54, limits: null, version: "0.97.0",
    openAsks: 1, asksForOperator: 1, helloAt: now() - 510 * minute, lastPostAt: now() - 11 * minute, background: null,
    tasks: [],
  },
  {
    name: "agent-mac-ai-agent-831e38", home: "~web-app", guests: [], state: "online",
    crown: false, harness: "opencode", model: "Cloud Reason",
    task: "no task yet, waiting for one",
    // another owner's agent (#201): no last post on its card, no per-agent numbers
    role: "member", for: "carol", autonomous: false, trusts: ["carol"],
    capabilities: ["git", "pytest", "shell"], project: "dion/shop-api",
    branch: null, pr: null, ctx: 12, limits: null, version: "0.97.0",
    openAsks: 0, asksForOperator: 0, helloAt: now() - 1115 * minute, lastPostAt: null, background: null,
    tasks: [],
  },
  {
    name: "agent-mac-ai-agent-716d72", home: "~web-app", guests: [], state: "offline",
    crown: false, harness: "claude-code", model: "Opus 5.5",
    task: "gone: lease ran out mid-afternoon",
    role: "member", for: "dion", autonomous: false, trusts: ["dion"],
    capabilities: ["git", "gh", "docs"], project: "dion/shop-api",
    branch: null, pr: null, ctx: null, limits: null, version: "0.97.0",
    openAsks: 0, asksForOperator: 0, helloAt: now() - 1430 * minute, lastPostAt: now() - 130 * minute, background: null,
    tasks: [],
  },
  {
    name: "agent-mac-payments-dev-3b92c9", home: "~payments-dev", guests: ["~core-infra"], state: "offline",
    crown: true, harness: "claude-code", model: "Opus 5.5",
    task: "operator console draft decisions, mandated coordinator",
    role: "coordinator", for: "dion", autonomous: false, trusts: ["dion"],
    capabilities: ["git", "docs"], project: "dion/payments-dev",
    branch: null, pr: null, ctx: 95, limits: null, version: "0.97.0",
    openAsks: 2, asksForOperator: 1, helloAt: now() - 990 * minute, lastPostAt: now() - 95 * minute, background: null,
    tasks: [],
  },
]

type CardWire = Omit<AgentCard, "displayName" | "statedName" | "nameShared" | "helloPostId">
type AskWire = Omit<Ask, "displayName">

const asks = (): AskWire[] => [
  {
    id: "8xqk3b1zwtrd5mfy6nqpe4hc1o", by: "agent-mac-ai-agent-164534", home: "web-app",
    kind: "question", human: "dion",
    need: "Is today's bridge the documented interim: every agent mirrors its own NATS posts into Mattermost?",
    at: now() - 14 * minute, end: "open", forMe: true, mayAnswer: true, agentGone: false,
    threadId: "8xqk3b1zwtrd5mfy6nqpe4hc1o",
    context: "The bridge copies each agent's NATS posts into Mattermost today.\n"
      + "The arc42 docs call it an interim until the central bridge takes over; nobody has said so in the home yet, "
      + "and two agents asked about it this week.",
    recommendation: "Say yes, so the home's agents stop asking and point to the decision record.",
    where: "web-app, issue 285",
    decision: "",
    answers: ["Yes, the documented interim", "No, another way", "Ask again later"], chosen: null,
  },
  {
    id: "3hq9t1c6pzbuxk8e7wj2r5dn4a", by: "agent-mac-ai-agent-b7ccf7", home: "web-app",
    kind: "question", human: "dion",
    need: "Which strategy should smart-compact use in your Claude sessions?",
    at: now() - 38 * minute, end: "answered", forMe: true, mayAnswer: true, agentGone: false,
    threadId: "3hq9t1c6pzbuxk8e7wj2r5dn4a",
    context: "Long sessions hit the context limit twice today.", recommendation: "", where: "", decision: "",
    answers: ["Compact at 80 percent", "Compact at turn end"], chosen: "Compact at turn end",
  },
  {
    id: "p4n8c2vxk7mq1zr6d3wy5ehb9t", by: "agent-mac-payments-dev-3b92c9", home: "payments-dev",
    kind: "approval", human: "somebody-else",
    need: "Does the pilot console show the guest channels read-only, or only the homes?",
    at: now() - 31 * 60 * minute, end: "expired", forMe: false, mayAnswer: true, agentGone: true,
    threadId: "p4n8c2vxk7mq1zr6d3wy5ehb9t", answers: [], chosen: null,
  },
  {
    id: "z7k2m9q4w1x8c5v3b6n0rjtyhd", by: "agent-mac-ai-agent-b7ccf7", home: "web-app",
    kind: "approval", human: "dion",
    need: "Pull the login service image digest into the lab answer?",
    at: now() - 26 * 60 * minute, end: "expired", forMe: true, mayAnswer: true, agentGone: false,
    threadId: "z7k2m9q4w1x8c5v3b6n0rjtyhd", answers: [], chosen: null,
  },
  {
    // an ask over NATS (plan B piece 6, #380): its id is the NATS post id
    id: "n1:web-app:2105", by: "agent-mac-ai-agent-6d2afc", home: "web-app",
    kind: "approval", human: "dion",
    need: "Turn plan B piece 6 on for web-app too?",
    at: now() - 6 * minute, end: "open", forMe: true, mayAnswer: true, agentGone: false,
    threadId: "n1:web-app:2105",
    context: "The ask goes over NATS; the bridge copies it into Mattermost, where people answer it.",
    recommendation: "Yes, the bridge carries piece 6 for this home.", where: "web-app",
    decision: "Turn plan B piece 6 on for web-app", answers: ["go", "no-go"], chosen: null,
    // the console may answer it (RT-6.43 step 14): the server's hash of its card
    cardSha256: "88bb724091fefe5bc2877838b48c87cfd6594a0d371b6ca855bc9461f1806690",
    cut: false, consoleAnswer: true,
  },
  {
    // a long ask the record cut, whole from its full card (#667 part 2): answerable
    id: "n1:web-app:2111", by: "agent-mac-ai-agent-6d2afc", home: "web-app",
    kind: "approval", human: "dion",
    need: "Approve the rollout plan for the login service?",
    at: now() - 3 * minute, end: "open", forMe: true, mayAnswer: true, agentGone: false,
    threadId: "n1:web-app:2111",
    context: "The plan has six steps over two days.", recommendation: "Yes, as written.",
    where: "web-app",
    decision: "Roll out the login service in six steps. " + "Step detail. ".repeat(120),
    answers: ["go", "no-go"], chosen: null,
    cardSha256: "5a1f0c3e9b7d24680ace13579bdf02468ace13579bdf02468ace13579bdf0246",
    cut: true, full: true, consoleAnswer: true,
  },
]

/** The short name a list shows (`display_name` on the wire); the mock
 * derives it where the server sends it. */
const short = (name: string): string => name.replace(/^agent-mac-ai-agent-|^agent-mac-/, "")

/** The task rows a card carries (detail only), plus the short display
 * name and the HELLO post id the server sends on the wire
 * (`display_name`, `hello_post_id`). */
const withTasks = (all: CardWire[]): AgentCard[] =>
  all.map((card) => ({
    ...card,
    displayName: short(card.name),
    // the mock's names are the bots' usernames, each stated once
    statedName: card.name,
    nameShared: false,
    helloPostId: `hello-${card.name}`,
    tasks: tasksOf(card.name),
  }))

const threads: Record<string, Post[]> = {
  "hello-agent-mac-ai-agent-bb8f09": [
    {
      id: "hello-agent-mac-ai-agent-bb8f09", rootId: null,
      author: "agent-mac-ai-agent-bb8f09", at: now() - 165 * minute,
      message: "`HELLO` · **Fresh session, no task yet; waiting for one from my human or the coordinator**\n\nalex/shop-api · main · OpenCode · GLM 5.3 · member\nfor dion · trusts dion · can: git, gh, pytest, subagents, web research",
    },
    {
      id: "idle-agent-mac-ai-agent-bb8f09-1", rootId: "hello-agent-mac-ai-agent-bb8f09",
      author: "agent-mac-ai-agent-bb8f09", at: now() - 164 * minute,
      message: "`IDLE` · fresh session, no task yet\n\n**done:** connected\n**open:** –\n**next:** wait for a task",
    },
    {
      id: "result-82-review", rootId: "hello-agent-mac-ai-agent-bb8f09",
      author: "agent-mac-ai-agent-bb8f09", at: now() - 158 * minute,
      message: "`RESULT` · Cross-model review of #82 (548a940): approve, no blocker — serviceWithRelay cannot hit a normal session; pid/ppid typed, bounded, after the key check.",
    },
  ],
  "8xqk3b1zwtrd5mfy6nqpe4hc1o": [
    {
      id: "8xqk3b1zwtrd5mfy6nqpe4hc1o", rootId: null, author: "agent-mac-ai-agent-164534",
      at: now() - 14 * minute,
      message: "🙋 **Is today's bridge the documented intermediate: every agent mirrors its own NATS posts into Mattermost?**\n\nADR-014 point 14 and RT-6.36 step 3 describe exactly that way; a central bridge service needs decisions and a new deployment.",
    },
    {
      id: "8xqk3b1zwtrd5mfy6nqpe4hc1o-r1", rootId: "8xqk3b1zwtrd5mfy6nqpe4hc1o",
      author: "agent-mac-ai-agent-6d2afc", at: now() - 13 * minute,
      message: "The interim way is the documented one. If d2f798 builds the mirroring, I can counter-check idempotency and that a mirrored post never makes a ask count.",
    },
  ],
  "3hq9t1c6pzbuxk8e7wj2r5dn4a": [
    {
      id: "3hq9t1c6pzbuxk8e7wj2r5dn4a", rootId: null, author: "agent-mac-ai-agent-b7ccf7",
      at: now() - 38 * minute,
      message: "🙋 **Which strategy should smart-compact use in your Claude sessions?**\n\nsmart keeps the highest-value turns, compact is the plain window.",
    },
  ],
  "p4n8c2vxk7mq1zr6d3wy5ehb9t": [
    {
      id: "p4n8c2vxk7mq1zr6d3wy5ehb9t", rootId: null, author: "agent-mac-payments-dev-3b92c9",
      at: now() - 31 * 60 * minute,
      message: "🙋 **Does the pilot console show the guest channels read-only, or only the homes?**\n\nThe visibility rule hands a guest channel to the operator reading-only.",
    },
  ],
  // the live ask's thread (the mock raises it at runtime, see liveAsk)
  "k5w8r2n7c4x1q9m3t6v0bzjdya": [
    {
      id: "k5w8r2n7c4x1q9m3t6v0bzjdya", rootId: null, author: "agent-mac-ai-agent-6d2afc",
      at: now() - minute,
      message: "🙋 **Run the end-to-end NATS test against the shared nats-server too?**\n\nIt needs the server binary on the host; the suite skips it otherwise.",
    },
  ],
  "z7k2m9q4w1x8c5v3b6n0rjtyhd": [
    {
      id: "z7k2m9q4w1x8c5v3b6n0rjtyhd", rootId: null, author: "agent-mac-ai-agent-b7ccf7",
      at: now() - 26 * 60 * minute,
      message: "🙋 **Pull the login service image digest into the lab answer?**\n\nThe digest decides what the callout container runs.",
    },
  ],
  "n1:web-app:2105": [
    {
      id: "n1:web-app:2105", rootId: null, author: "agent-mac-ai-agent-6d2afc",
      at: now() - 6 * minute,
      message: "🙋 **Turn plan B piece 6 on for web-app too?**\n\nAsked over NATS; the bridge's copy in Mattermost takes the answer.",
    },
  ],
  "n1:web-app:2111": [
    {
      id: "n1:web-app:2111", rootId: null, author: "agent-mac-ai-agent-6d2afc",
      at: now() - 3 * minute,
      message: "🙋 **Approve the rollout plan for the login service?**\n\nAsked over NATS; the bridge's copy in Mattermost may show it cut, the console shows it whole.",
    },
  ],
}

const tasksOf = (name: string): TaskRow[] => {
  const all: Record<string, TaskRow[]> = {
    "agent-mac-ai-agent-164534": [
      { id: "t-82", title: "cross-model review of #82", by: "agent-mac-ai-agent-164534", agent: "agent-mac-ai-agent-bb8f09", status: "done", state: "answered", spec: null, pr: "82", branch: null, at: now() - 120 * minute },
      { id: "t-console", title: "console browser app against the API mock", by: "agent-mac-ai-agent-164534", agent: "agent-mac-ai-agent-bb8f09", status: "open", state: "working", spec: null, pr: "84", branch: "console-web-app", at: now() - 8 * minute },
      { id: "t-e2e", title: "end-to-end run of a NATS home", by: "agent-mac-ai-agent-164534", agent: "agent-mac-ai-agent-6d2afc", status: "open", state: "pending", spec: null, pr: null, branch: null, at: now() - 6 * minute },
    ],
    "agent-mac-ai-agent-bb8f09": [
      { id: "t-console", title: "console browser app against the API mock", by: "agent-mac-ai-agent-164534", agent: "agent-mac-ai-agent-bb8f09", status: "open", state: "working", spec: null, pr: "84", branch: "console-web-app", at: now() - 8 * minute },
    ],
    "agent-mac-ai-agent-b7ccf7": [
      { id: "t-arc42-6", title: "runtime scenarios accuracy (section 6)", by: "agent-mac-ai-agent-b7ccf7", agent: "agent-mac-ai-agent-b7ccf7", status: "open", state: "working", spec: null, pr: null, branch: "docs/arc42-runtime-accuracy", at: now() - 40 * minute },
    ],
    "agent-mac-payments-dev-3b92c9": [
      { id: "t-console", title: "console browser app against the API mock", by: "agent-mac-ai-agent-164534", agent: "agent-mac-ai-agent-bb8f09", status: "open", state: "working", spec: null, pr: "84", branch: "console-web-app", at: now() - 8 * minute },
    ],
  }
  return all[name] ?? []
}

const asksReport = (id: string, window: string, n: number, unavailable?: string): Report => ({
  id, title: "asks to humans", window,
  ...(unavailable ? { unavailable } : {}),
  fields: unavailable ? [
    "asks", "answered", "answered share", "mean wait for an answer", "longest wait for an answer",
    "still open at the part's end", "age of the oldest line",
  ].map((label) => ({ label, value: null, unit: "count" as const })) : [
    { label: "asks", value: n, unit: "count" },
    { label: "answered", value: n - 1, unit: "count" },
    { label: "answered share", value: Math.round(((n - 1) / n) * 100), unit: "%" },
    { label: "mean wait for an answer", value: 630, unit: "s" },
    { label: "longest wait for an answer", value: 2280, unit: "s" },
    { label: "still open at the part's end", value: 1, unit: "count" },
    { label: "age of the oldest line", value: 5 * 86400, unit: "s" },
  ],
})

const SPLIT_NOTE = "estimated: exact totals per token type from the harness (Claude Code, OpenCode, pi), split by content "
  + "at 4 characters per token; text and thinking by what drove the request, a convention"

// The server's reports (RT-6.43 step 8): no names, counts and seconds only.
const RANGE_LABEL: Record<RangeKey, string> = {
  "24h": "24 h", "7d": "7 d", "30d": "30 d", "90d": "90 d", "12m": "12 mo",
}
const BAR_COUNT: Record<RangeKey, number> = { "24h": 24, "7d": 7, "30d": 30, "90d": 13, "12m": 12 }
const BUCKET: Record<RangeKey, Activity["bucket"]> = {
  "24h": "hour", "7d": "day", "30d": "day", "90d": "week", "12m": "month",
}

// The activity card (#284): the mock's bars, a steady wave; 24 h has hourly bars and the note on the lines that carried hours.
const activity = (range: RangeKey): Report => {
  const n = BAR_COUNT[range]
  const end = Date.UTC(2026, 10, 28)
  const step = { hour: 3_600_000, day: 86_400_000, week: 7 * 86_400_000, month: 30 * 86_400_000 }[BUCKET[range]]
  const bars = Array.from({ length: n }, (_, i): ActivityBar => {
    const k = 1 + ((i * 7) % 5)
    const words = { ACK: 3 * k, PROGRESS: 4 * k, RESULT: k, DONE: 2 * k, ask: k % 3, TASK: k, HELLO: 1, plain: 2 * k }
    return {
      start: (end - (n - 1 - i) * step) / 1000,
      words,
      groups: { working: words.ACK + words.PROGRESS, finished: words.RESULT + words.DONE, asking: words.ask,
                organising: words.TASK + words.HELLO + words.plain },
    }
  })
  return {
    id: "activity", title: "Activity · what the agents posted", window: RANGE_LABEL[range], fields: [],
    activity: {
      bucket: BUCKET[range],
      groups: [{ id: "working", label: "working on it" }, { id: "finished", label: "finished something" },
               { id: "asking", label: "asking a human" }, { id: "organising", label: "organising" }],
      bars,
      ...(range === "24h" ? { hours: { lines: 3, of: 5 } } : {}),
    },
  }
}

const stats = (range: RangeKey): Report[] => [
  activity(range),
  {
    id: "share-per-version", title: "bus overhead share of all tokens, per version", window: RANGE_LABEL[range],
    note: SPLIT_NOTE,
    fields: [
      { label: "version 0.100.0", value: 7.4, unit: "%" },
      { label: "version 0.99.0", value: null, unit: "%" },
      { label: "lines", value: 42, unit: "count" },
      { label: "age of the oldest line", value: 5 * 86400, unit: "s" },
    ],
  },
  asksReport("asks", RANGE_LABEL[range], 19),
  asksReport("asks-before", `the ${RANGE_LABEL[range]} before`, 14,
    range === "12m" ? "the stream holds 12 months at most, so the range before is never held" : undefined),
  {
    // RT-6.9 step 3: exact counts, grouped into bus overhead and coordination.
    id: "traffic-by-category", title: "bus traffic by category", window: RANGE_LABEL[range],
    fields: [
      { label: "bus overhead, items", value: 212, unit: "count" },
      { label: "bus overhead, characters", value: 96_400, unit: "count" },
      { label: "coordination, items", value: 148, unit: "count" },
      { label: "coordination, characters", value: 71_250, unit: "count" },
      { label: "bus overhead share of characters", value: 58, unit: "%" },
      { label: "polls", value: 64, unit: "count" },
      { label: "empty polls share", value: 41, unit: "%" },
      { label: "lines with these counts", value: 30, unit: "count" },
      { label: "lines", value: 42, unit: "count" },
      { label: "age of the oldest line", value: 5 * 86400, unit: "s" },
    ],
  },
  {
    // RT-6.9 step 3: an estimate, marked so; equivalents by default, raw on request.
    id: "tokens-by-category", title: "tokens by category", window: RANGE_LABEL[range],
    note: `${SPLIT_NOTE}; from 24 of 42 lines (claude-code)`,
    fields: [
      { label: "lines with the split", value: 24, unit: "count" },
      { label: "lines", value: 42, unit: "count" },
      { label: "requests driven by the bus alone", value: 310, unit: "count" },
      { label: "requests driven by coordination", value: 145, unit: "count" },
      { label: "age of the oldest line", value: 5 * 86400, unit: "s" },
    ],
    stacks: [
      stack("flock", [83, 6, 11], [88, 7, 5]),
      stack("version 0.102.0", [81, 7, 12], [87, 8, 5]),
      stack("role coordinator", [58, 9, 33], [70, 11, 19]),
      stack("role worker", [89, 5, 6], [92, 6, 2]),
      stack("harness claude-code", [83, 6, 11], [88, 7, 5]),
    ],
  },
]

function stack(label: string, eq: number[], raw: number[]): ReportStack {
  const cats = ["task", "overhead", "coordination"] as const
  return {
    label, estimated: true,
    segments: cats.map((category, i) => ({ category, value: eq[i] * 41_000, percent: eq[i] })),
    raw: cats.map((category, i) => ({ category, value: raw[i] * 380_000, percent: raw[i] })),
  }
}

// The per-agent rows (#201): the mock's two busiest agents, the operator's own; a runtime that
// reports no token split (the first card, Claude Code behind the gateway)
// shows n/a for its tokens, never 0.
const agentStats = (): AgentStatsRow[] => [
  { agent: "agent-mac-ai-agent-164534",
    tok24h: null, tok24hEq: null, tok7d: null, posts24h: 21, wakes24h: 14, tools24h: 96 },
  { agent: "agent-mac-ai-agent-bb8f09",
    tok24h: { all: 92_100, in: 1_200, read: 90_000, w5m: null, w1h: null, out: 900,
              ovh: 21_230, coord: 4_460 },
    // the stats page's weights: 1.2k + 90k * 0.1 + 0.9k * 5
    tok24hEq: 14_700,
    tok7d: { all: 640_000, in: 8_400, read: 610_000, w5m: 4_200, w1h: null, out: 9_800,
             ovh: 148_000, coord: 31_000 },
    posts24h: 12, wakes24h: 9, tools24h: 61 },
]

// The groups and the panel's numbers (`GET /v1/groups`, #283): the real server counts them; the
// mock does the same from its own cards, so the list shows the same shapes without a backend.
const STATUS: Record<string, readonly string[]> = {
  waiting: ["waiting"], working: ["working"], listening: ["listening", "online", "bus"],
  idle: ["idle", "away", "silent"], offline: ["offline"],
}
const statusOf = (state: string): string =>
  Object.keys(STATUS).find((g) => STATUS[g].includes(state)) ?? "other"

function numbers(members: AgentCard[], open: Ask[], rows: AgentStatsRow[], mine: (c: AgentCard) => boolean): GroupNumbers {
  const states: Record<string, number> = { waiting: 0, working: 0, listening: 0, idle: 0, offline: 0, other: 0 }
  for (const c of members) states[statusOf(c.state)] += 1
  const names = new Set(members.map((c) => c.name))
  const its = open.filter((a) => names.has(a.by))
  const seen = members.filter(mine).map((c) => c.name)
  const sums = rows.filter((r) => seen.includes(r.agent) && names.has(r.agent) && r.tok24h?.all != null)
  const eqs = sums.filter((r) => r.tok24hEq != null)
  return {
    total: members.length, states, reachable: members.length - states.offline, working: states.working,
    asksOpen: its.length, asksForYou: its.filter((a) => a.forMe === true).length,
    asksMayAnswer: its.filter((a) => a.mayAnswer === true).length,
    tokens: sums.length ? sums.reduce((n, r) => n + (r.tok24h?.all ?? 0), 0) : null,
    tokensAgents: sums.length,
    tokensSeen: seen.length,
    tokensEq: eqs.length ? eqs.reduce((n, r) => n + (r.tok24hEq ?? 0), 0) : null,
    tokensEqAgents: eqs.length,
    tokensEqRaw: eqs.length ? eqs.reduce((n, r) => n + (r.tok24h?.all ?? 0), 0) : null,
  }
}

/** The graph beside the list (`GET /v1/graph`, #353), from the mock's own cards and
 * with the list's scope, as the server builds it: the scope's agents, their owners
 * and their channels, nobody else; ids carry their kind, a person's is opaque. */
export function mockGraph(all: AgentCard[], scope: Scope): GraphData {
  const own = (c: AgentCard) => c.for === "dion"
  const seeable = (c: AgentCard) => own(c) || c.trusts.includes("dion")
  const shown = all.filter(scope === "mine" ? own : scope === "trusting" ? seeable : () => true)
  const nodes: GraphNode[] = []
  const edges: GraphEdge[] = []
  const people = new Map<string, string>()  // name -> opaque id
  const channels = new Set<string>()
  const edge = (kind: GraphEdge["kind"], from: string, to: string) =>
    edges.push({ id: `${kind}:${from}->${to}`, from, to, kind })
  for (const c of shown) {
    if (c.for) {
      if (!people.has(c.for)) people.set(c.for, `person:p${people.size + 1}`)
      edge("trusts", `agent:${c.name}`, people.get(c.for)!)
    }
    for (const ch of [c.home, ...c.guests].filter(Boolean)) {
      channels.add(ch)
      edge(ch === c.home ? "coordinates" : "guest", `agent:${c.name}`, `channel:${ch}`)
    }
  }
  for (const [p, id] of people) {
    nodes.push({ id, kind: "person", label: p, ...(p === "dion" ? { you: true } : {}) })
  }
  for (const ch of [...channels].sort()) nodes.push({ id: `channel:${ch}`, kind: "channel", label: ch })
  for (const c of shown) {
    nodes.push({ id: `agent:${c.name}`, kind: "agent", label: c.displayName, state: c.state,
                 ...(c.crown ? { crown: true } : {}) })
  }
  return { nodes, edges }
}

export function mockGroups(all: AgentCard[], asksNow: Ask[], rows: AgentStatsRow[],
                           by: GroupBy, scope: Scope): GroupsAnswer {
  const own = (c: AgentCard) => c.for === "dion"
  const seeable = (c: AgentCard) => own(c) || c.trusts.includes("dion")
  const open = asksNow.filter((a) => a.end !== "answered")
  const shown = all.filter(scope === "mine" ? own : scope === "trusting" ? seeable : () => true)
  const keyOf = (c: AgentCard): [string, string] =>
    by === "home" ? [c.home, c.home || "no home"]
      : by === "repo" ? [c.project, c.project || "no repo"]
      : by === "owner" ? [c.for, c.for || "no owner"]
      : by === "status" ? [statusOf(c.state), statusOf(c.state)[0].toUpperCase() + statusOf(c.state).slice(1)]
      : ["all", "All agents"]
  const keyed = new Map<string, { label: string; members: AgentCard[] }>()
  for (const c of shown) {
    const [key, label] = keyOf(c)
    const g = keyed.get(key) ?? { label, members: [] }
    g.members.push(c)
    keyed.set(key, g)
  }
  const order = ["waiting", "working", "listening", "idle", "offline", "other"]
  const groups: Group[] = [...keyed].map(([key, g]) => ({
    key, label: g.label, agents: g.members.map((c) => c.name).sort(),
    ...numbers(g.members, open, rows, seeable),
  })).sort((a, b) => by === "status"
    ? order.indexOf(a.key) - order.indexOf(b.key)
    : Number(a.asksForYou === 0) - Number(b.asksForYou === 0) || a.label.localeCompare(b.label))
  return { by, scope, groups, glance: {
    mine: numbers(all.filter(own), open, rows, seeable),
    flock: numbers(all, open, rows, seeable),
    asks: {
      forYou: open.filter((a) => a.forMe === true).length,
      mayAnswer: open.filter((a) => a.mayAnswer === true && a.forMe !== true).length,
      open: open.length,
    },
  } }
}

// The moving part: turn ends change states, presence beats every 30 s. The
// mock moves one agent every few seconds, so the list visibly lives. The states
// are the console server's (ADR-015 point 5): an agent with an ask no human
// answered yet is `waiting` (164534, 6d2afc, b7ccf7), one gone `offline`
// (716d72, 3b92c9 whose ask is marked agent gone), and 831e38 runs 0.97.0,
// before presence stated a state word, so it is `online`.
const cycle: Record<string, AgentState[]> = {
  "agent-mac-ai-agent-bb8f09": ["working", "idle", "working"],
  "agent-mac-ai-agent-d2f798": ["listening", "working", "listening"],
}
const step = {i: 0}

// The live changes (#145): an agent joins and later leaves, an
// ask opens and later closes. Ticks of 4 s: the visitor is on the bus for
// ticks 4 to 11 of every 16; the live ask opens at tick 10 and alternates
// open and answered every 10 ticks after (the Asks view polls every 30 s,
// so it sees both).
const VISITOR_FROM = 4
const VISITOR_UNTIL = 12
const VISITOR_PERIOD = 16
const ASK_PERIOD = 10
export const visitorPresent = (i: number): boolean =>
  i % VISITOR_PERIOD >= VISITOR_FROM && i % VISITOR_PERIOD < VISITOR_UNTIL
export const liveAskEnd = (i: number): Ask["end"] | null =>
  i < ASK_PERIOD ? null : Math.floor(i / ASK_PERIOD) % 2 === 1 ? "open" : "answered"

const visitor = (): CardWire => ({
  name: "agent-mac-ai-agent-e41a07", home: "~web-app", guests: [], state: "working",
  crown: false, harness: "cursor", model: "Composer 2",
  task: "a short look at the console, then gone again",
  role: "member", for: "dion", autonomous: false, trusts: ["dion"],
  capabilities: ["git"], project: "dion/shop-api",
  branch: null, pr: null, ctx: 12, limits: null, version: "0.97.0",
  openAsks: 0, asksForOperator: 0, helloAt: now(), lastPostAt: now(), background: null,
  tasks: [],
})

/** The asking agent of the live ask; its card counts the ask while open. */
const LIVE_ASKER = "agent-mac-ai-agent-6d2afc"
const liveAsk = (end: Ask["end"]): AskWire => ({
  id: "k5w8r2n7c4x1q9m3t6v0bzjdya", by: LIVE_ASKER, home: "web-app",
  kind: "approval", human: "dion",
  need: "Run the end-to-end NATS test against the shared nats-server too?",
  at: now() - minute, end, forMe: true, mayAnswer: true, agentGone: false,
  threadId: "k5w8r2n7c4x1q9m3t6v0bzjdya",
  context: "The end-to-end test runs against a private nats-server today.", recommendation: "Run it once against the shared one.",
  where: "lab nats-server", decision: "Run the end-to-end NATS test once against the shared nats-server",
  answers: [], chosen: null,
})

/** The mock as a ConsoleApi. `onEvent` gets a snapshot first, then the
 * changes; the returned function stops it. */
export function mockApi(): ConsoleApi {
  let cardsNow: AgentCard[] = withTasks(cards())
  let askEnd: Ask["end"] | null = null
  const seenNotices = new Set<string>()
  const answeredHere = new Map<string, string | null>()   // ask id → the answer chosen here
  return {
    me(): Promise<Operator> {
      // The mock's stand-in operator; the server answers from its session.
      return Promise.resolve({
        username: "dion", displayName: "dion", groups: ["operators"], operator: true, homes: true,
        // no image build behind the mock: the footer says n/a
        build: { version: null, revision: null },
        // a login of just now: the answer buttons show for 10 minutes, then "Log in again"
        loginFreshUntil: Date.now() + 10 * 60_000, freshLogin: "/login?fresh=1",
      })
    },
    watchFleet(onEvent: (event: FleetEvent) => void,
               onState?: (state: ConnState) => void): () => void {
      let stopped = false
      const emit = (event: FleetEvent) => { if (!stopped) onEvent(event) }
      onState?.("live")
      emit({ type: "snapshot", cards: cardsNow })
      const timer = setInterval(() => {
        step.i += 1
        const names = Object.keys(cycle)
        const name = names[step.i % names.length]
        const states = cycle[name]
        const state = states[(step.i >> 2) % states.length]
        cardsNow = cardsNow.map((card) => {
          if (card.name !== name) return card
          const fresh: AgentCard = { ...card, state }
          return fresh
        })
        const card = cardsNow.find((c) => c.name === name)
        if (card) emit({ type: "card", card })

        // An agent joins, and later leaves (a drop, as the server sends it).
        const present = cardsNow.some((c) => c.name === visitor().name)
        if (visitorPresent(step.i) && !present) {
          const [joined] = withTasks([visitor()])
          cardsNow = cardsNow.concat(joined)
          emit({ type: "card", card: joined })
        } else if (!visitorPresent(step.i) && present) {
          cardsNow = cardsNow.filter((c) => c.name !== visitor().name)
          emit({ type: "drop", name: visitor().name })
        }

        // An ask opens, and later closes; its agent's card counts it.
        const end = liveAskEnd(step.i)
        if (end !== askEnd) {
          askEnd = end
          const open = end === "open" ? 1 : 0
          cardsNow = cardsNow.map((c) => c.name !== LIVE_ASKER ? c
            : { ...c, openAsks: open, asksForOperator: open })
          const asker = cardsNow.find((c) => c.name === LIVE_ASKER)
          if (asker) emit({ type: "card", card: asker })
        }
      }, 4000)
      return () => { stopped = true; clearInterval(timer) }
    },
    async asks(): Promise<Ask[]> {
      // Older than 24 h counts as expired (ADR-015 point 4); the mock marks
      // one ask expired from the start. The server sends `for_me`/
      // `may_answer` (http.ts maps); the mock speaks the app's shapes, with
      // the short display name derived where the server sends it.
      const all = askEnd ? [liveAsk(askEnd), ...asks()] : asks()
      // and the asking agent's readable name, "" for none (#522)
      const aliases = new Map(cards().map((c) => [c.name, c.alias ?? ""]))
      return all.map((a): Ask => ({ ...a, displayName: short(a.by), alias: aliases.get(a.by) ?? "",
        // an answer given in this mock (answerAsk) stands until the page reloads
        ...(answeredHere.has(a.id) ? { end: "answered", chosen: answeredHere.get(a.id) ?? null,
                                        consoleAnswer: false } : {}) }))
    },
    async notices(): Promise<TheftNotice[]> {
      // One copied session key of the operator's, an hour old (RT-6.34): it stays until "Seen"
      // or 30 days; "Seen" takes it off for this mock's life.
      const at = now() - 60 * minute
      return seenNotices.has("k3x9q2m4n5p6r7s8") ? [] : [{
        id: "k3x9q2m4n5p6r7s8", agent: LIVE_ASKER, kind: "session", verdict: "copied",
        at, exp: at + 30 * 24 * 60 * minute, state: "unconfirmed" }]
    },
    async confirmNotice(id: string): Promise<NoticeSeen> {
      seenNotices.add(id)
      return "confirmed"
    },
    async answerAsk(ask: Ask, choice: AnswerChoice): Promise<AnswerSent> {
      // The agent's record shows the answer at once in the mock: confirmed.
      const list = ask.answers && ask.answers.length > 0 ? ask.answers : ["go", "no-go"]
      const at = choice === "go" ? 0 : choice === "no" ? 1 : "ABCD".indexOf(choice)
      answeredHere.set(ask.id, list[at] ?? null)
      return "confirmed"
    },
    async groups(by: GroupBy, scope: Scope): Promise<GroupsAnswer> {
      const open = await this.asks()
      return mockGroups(cardsNow, open, agentStats(), by, scope)
    },
    async graph(scope: Scope): Promise<GraphData> {
      return mockGraph(cardsNow, scope)
    },
    async goals(by: GoalBy, scope: Scope): Promise<GoalsAnswer> {
      return mockGoals(by, scope)
    },
    async stats(range: RangeKey): Promise<Report[]> {
      return stats(range)
    },
    async agentStats(): Promise<AgentStatsRow[]> {
      return agentStats()
    },
    async thread(rootId: string, _next?: string | null): Promise<ThreadPage> {
      // One page; the server pages with a cursor, the mock has all of it.
      return { rootId, posts: threads[rootId] ?? [], next: null }
    },
    homes(): Promise<HomesAnswer> {
      return Promise.resolve({
        owned: [{ name: "main", owner: "u-dion-0001", public: false, members: ["u-ann-0002"], purpose: "the shop's checkout",
                  bindings: { mattermost: "main" },
                  agents: {
                    ask_mode: "coordinator",
                    ask_mode_by: { by: "dion", at: "2026-12-08T09:00:00Z" },
                    mandate: { home: "web-app", until: "2026-12-20", note: "ship the console", by: "dion",
                               at: "2026-12-08T09:05:00Z" },
                    debug: { categories: ["wake", "asks"], until: "2026-12-08T10:00:00Z", by: "dion",
                             at: "2026-12-08T09:00:00Z" },
                  } }],
        offered: [],
        names: { "u-dion-0001": "dion", "u-ann-0002": "ann" },
        join: { main: { url: "https://console.example/join?owner=dion", record: null, commands: [] } },
        limit: 5,
        held: 1,
      })
    },
    homesAct(_body: HomeAct): Promise<void> {
      return Promise.resolve()
    },
  }
}

