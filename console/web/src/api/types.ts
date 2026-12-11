// The console API as ADR-15 point 10 defines it (docs/arc42, section 9):
// the same shapes the agents' tools return, so a number means the same in
// both. The console server (Python, ADR-015's decided point) will serve
// them; this app is built against a mock (mock.ts) or a real server
// (http.ts) behind the same ConsoleApi interface.
//
// The wire contract (what the server sends) is snake_case where the ADR
// spells it that way (`for_me`, `may_answer`, `hello_post_id`,
// `display_name`); `http.ts` maps the wire to the app's camelCase types —
// the mock speaks the app's shapes directly.

/** An agent's state as the console server reads it (ADR-015 point 5,
 * `Fleet.state_of`), the first that holds: `offline` at a bye or no fresh
 * presence; `waiting` while one of its asks waits on a human; the state word
 * its presence states, `working`, `listening`, `idle` or `bus` (shown as "on the
 * bus": reachable and in no turn, also a server that never ran one, such as those
 * an OpenCode background service keeps alive); else `online` (or `away`) from an
 * MCP server before 0.105.0, which states no word. The agent's own claim, display
 * only. `silent` is an older word of the Mattermost status text; a state the
 * console does not know shows as
 * "other". WAITING, BLOCKED and BYE are also words of posts; `waiting` here is
 * an open ask, not a post. */
export type AgentState =
  | "waiting" | "working" | "listening" | "idle" | "online" | "offline"
  | "bus" | "away" | "silent"

/** The list's order, the server's precedence with offline last; the older
 * words beside the word they stand for. Anything else sorts after. */
export const AGENT_STATES: readonly AgentState[] = [
  "waiting", "working", "listening", "bus", "idle", "away", "silent", "online", "offline",
]

/** The card's harness decides the logo: these, else "other" (ADR-015 point 6). */
// Held equal to natsbus.HARNESSES and stats.RUNTIMES by mcp/tests/test_console_records.py.
export type Harness =
  | "claude-code" | "opencode" | "cursor" | "codex" | "pi" | "other"

export const HARNESS_LABEL: Record<Harness, string> = {
  "claude-code": "Claude Code",
  opencode: "OpenCode",
  cursor: "Cursor",
  codex: "Codex",
  pi: "pi",
  other: "other",
}

/** How the fleet stream stands — one state for the whole console, shown in
 * the top bar; every view's failed load shows in the notice under it. */
export type ConnState = "connecting" | "live" | "reconnecting" | "syncing" | "error"

/** The operator the console is logged in as (`GET /v1/me`; the server runs
 * the Keycloak authorization-code flow with PKCE, the browser holds a
 * same-origin session cookie). */
export interface Operator {
  username: string
  displayName: string
  groups: string[]
  /** The console's own build, for the footer (#182). */
  build: BuildInfo
  /** When this login stops being fresh enough to answer an ask (RT-6.43 step 14: a
   * Keycloak login of at most 10 minutes), in the browser's milliseconds: the server's
   * seconds left, counted from when `/v1/me` came. Absent from a server that does not
   * say (before this release): then the page learns it from a refusal. A hint only. */
  loginFreshUntil?: number
  /** The path of a fresh login (`/login?fresh=1`), where Keycloak asks for the password. */
  freshLogin?: string
  /** In the operators group: only they may use the four operator views. Absent (an
   * older server, an old test's shape) is true: today's behaviour. */
  operator?: boolean
  /** Whether the Homes page is on (`GET /v1/homes` answers 501 when not). */
  homes?: boolean
  /** "Add agents" for the console's default home, or null/absent. */
  join?: JoinInfo | null
}

/** What the person needs to add agents to a home: the join URL, the DNS TXT record's
 * name (`_choirbus.<host>`, null for none) and shell commands to show verbatim. */
export interface JoinEntry {
  url: string
  record: string | null
  commands: string[]
}

/** The console's default home's join: `GET /v1/me`'s `join`. */
export interface JoinInfo extends JoinEntry {
  base: string
  owner: string
  /** The console's pinned, verified release tag ("v0.116.0"); null where it pins none. */
  release?: string | null
  /** The marketplace's address on this console; null where it serves none. */
  marketplace?: string | null
  /** The marketplace's name (CB_CONSOLE_MARKETPLACE_NAME), for `/plugin install choirbus@<name>`. */
  marketplace_name?: string
}

/** Who set a home's agent setting, and when (`at`: RFC3339). */
export interface AgentsBy { by: string; by_anchor?: string; at: string }

/** A home's agent settings as `GET /v1/homes` lists them; each field is absent when unset. */
export interface HomeAgents {
  ask_mode?: "direct" | "coordinator"
  ask_mode_by?: AgentsBy
  mandate?: { home: string; until?: string; note?: string } & AgentsBy
  debug?: { categories: string[]; until: string } & AgentsBy
}

/** A home record as `GET /v1/homes` lists it; people are subs (see `HomesAnswer.names`). */
export interface HomeRecord {
  name: string
  owner: string
  public: boolean
  members?: string[]
  bindings?: Record<string, string>
  planb?: unknown
  chat_ids?: unknown
  halt?: { by: string; admin: boolean; at: number | string; why?: string }
  retired?: { by: string; admin: boolean; at: number | string }
  offer?: { to: string; by: string; at: number | string }
  agents?: HomeAgents
  /** What the home is for, one line its owner wrote (#771); absent for none. */
  purpose?: string
}

/** `GET /v1/homes`. */
export interface HomesAnswer {
  owned: HomeRecord[]
  offered: HomeRecord[]
  names: Record<string, string>
  join: Record<string, JoinEntry>
  /** How many homes the person may hold, 0 when creating is off; absent from a login service
   * before 0.116.0. */
  limit?: number
  /** The homes that count against it: owned and not retired, or retired within the term. */
  held?: number
}

/** The body of `POST /v1/homes/act`. */
export type HomeAct =
  | { act: "create"; name: string; bridges?: string[]; purpose?: string }
  | { act: "purpose"; home: string; purpose: string }
  | { act: "bridges"; home: string; bridges: string[] }
  | { act: "halt"; home: string; why?: string }
  | { act: "lift" | "retire" | "withdraw" | "accept" | "decline"; home: string }
  | { act: "handover"; home: string; to: string }
  | { act: "agents"; home: string; ask_mode?: "direct" | "coordinator" | ""
      mandate?: { home: string; until?: string; note?: string } | null
      debug?: { categories: string[]; for_sec?: number } | null }
  | { act: "members"; home: string; add_names?: string[]; remove_names?: string[] }

/** The console's release version and source commit, written at image build
 * (#182); null when the server has none (a development run). */
export interface BuildInfo {
  version: string | null
  revision: string | null
}

/** An agent's card (ADR-015 point 6): what the agents list and the detail
 * page show of it. */
export interface AgentCard {
  /** The agent's name on the bus: the stable key (on NATS a 25-character
   * hash without a prefix, the subject's last token, #274). */
  name: string
  /** What the card shows: the bot's username the agent states (the name
   * coordinator("who") shows), else the short bus name. */
  displayName: string
  /** The username the agent's presence states, even when another card
   * states it too (#199); "" when it states none. */
  statedName: string
  /** The readable name the login service issued, from the agent's attest record
   * (#522, ADR-018): shown beside the name above, never as the key; "" or
   * absent (an older server) for none. */
  alias?: string
  /** Another card states the same username: the name is not confirmed and
   * shows with a mark. */
  nameShared: boolean
  home: string
  /** The channels it visits beside its home (RT-6.16): the graph draws them
   * apart from the home edge. Empty when it has none. */
  guests: string[]
  state: AgentState
  /** The crown is a mark on the card, not a column (ADR-015 point 6). */
  crown: boolean
  /** null: not on the wire (an older MCP server states no card's data in its
   * presence). Harness, model, task, branch and open asks are self-stated
   * (RT-6.37): shown as text, never trusted. */
  harness: Harness | null
  model: string
  /** One line; customers as placeholders in production. */
  task: string
  role: "coordinator" | "member"
  /** The responsible human, with `autonomous` for a session without one. */
  for: string
  autonomous: boolean
  trusts: string[]
  capabilities: string[]
  project: string
  /** null: not stated (n/a); "": the agent stated no branch. */
  branch: string | null
  pr: { number: number; url: string } | null
  /** Percent, or null when the bus does not carry it yet: unknown, never 0. */
  ctx: number | null
  /** The limits or the cost, when the card carries it. */
  limits: string | null
  version: string
  /** Its open asks (its own asks to a human still waiting, as its presence
   * states them), `asksForOperator` of those the operator's; `null` when not
   * stated (unknown is never guessed as 0). */
  openAsks: number | null
  asksForOperator: number | null
  /** Since the agent's bus started (the MCP server's bus start, not its HELLO post, #367), and its last post
   * in its home, ms: its presence states each (its clock, never later than
   * that presence); `null` when not stated (an older MCP server, no post yet),
   * never the presence's own time. */
  helloAt: number | null
  lastPostAt: number | null
  /** Background work that outlives a turn, as its presence states it (#664): counts only,
   * `null` when none runs or an older MCP server states none. */
  background: { subagents: number; jobs: number } | null
  /** The post id of its HELLO: opens the HELLO thread in the detail. */
  helloPostId: string
  /** The task rows it holds, shown in the detail only (point 6): the card
   * carries them; the API has no endpoint of its own. */
  tasks: TaskRow[]
}

/** The task rows the agent holds, in the detail only (coordinator("tasks")). */
export interface TaskRow {
  id: string
  title: string
  by: string
  /** The holder's short name, where the server sends one. */
  displayName?: string
  /** The agent that holds it, when one does. */
  agent: string | null
  status: string
  state: string
  spec: string | null
  pr: string | null
  branch: string | null
  at: number
}

/** What `GET /v1/fleet` streams after the cards: the changes. */
export type FleetEvent =
  | { type: "snapshot"; cards: AgentCard[] }
  | { type: "card"; card: AgentCard }
  | { type: "drop"; name: string }

/** An open ask, from the record the asking agent publishes on NATS
 * (RT-6.43 step 6): its title, and its card only for the asked human and the
 * people the asking agent trusts (the console server leaves it out for everyone
 * else, ADR-015, the owner's decision of 2026-11-28). The wire sends `for_me`/
 * `may_answer`/`agent_gone` and the card as one `card` object; the app speaks
 * `forMe`/`mayAnswer`/`agentGone` and keeps the card's parts on the ask. */
/** The login service's theft notice about the operator's own login key (RT-6.34, the ADR-015
 * addition of 2026-11-29 "a theft notice stays until its owner confirms it"): `GET /v1/notices`,
 * the open records of the operator's own anchor. `id` is the notice's key, what "Seen" sends;
 * the agent the record names (null for none), what was used from two networks
 * (`session`: the Keycloak session, `host_key`: the machine's key) and how (`copied`: in turn,
 * `moved`: once), its times in ms. A copied one stays until its owner says "Seen" in any
 * browser, or `exp` (30 days); a moved one is a report and goes at `exp` (a day). `state` is
 * `unconfirmed`: a confirmed one is not listed. Never the session id or the network. */
export interface TheftNotice {
  id: string
  agent: string | null
  kind: "session" | "host_key"
  verdict: "copied" | "moved"
  at: number
  exp: number
  state: "unconfirmed"
}

/** `POST /v1/notices/confirm?id=`: `confirmed` once the record came back confirmed, `sent`
 * when the login service has not written it yet; both take the notice off the list. */
export type NoticeSeen = "confirmed" | "sent"

export interface Ask {
  /** The ask's post id: its Mattermost id, or for an ask over NATS (plan B
   * piece 6, #380) its NATS post id `n1:<home>:<n>`. An opaque key either way. */
  id: string
  /** The agent that asked, long and short, and its readable name (#522; "" or absent for none). */
  by: string
  displayName: string
  alias?: string
  /** The asking agent's home channel. */
  home: string
  /** The asking agent's repository as its presence states it, and its attested owner (#800):
   * what the Asks page groups by; null for none. */
  repo?: string | null
  owner?: string | null
  kind: "approval" | "question"
  /** The asked human by name, null when it waits on no listed human. */
  human: string | null
  /** The ask's title line, plain text (at most 200 characters). */
  need: string
  at: number
  /** `expired` after 24 h is a hint: the asking server decides. */
  end: "open" | "answered" | "expired"
  /** The strongest mark: its asked human is the operator's anchor (ADR-015
   * point 4); null (n/a) until the login's own record, which gives the anchor,
   * has arrived. */
  forMe: boolean | null
  /** Weaker: an ask to someone else by an agent whose owner or trusts name
   * the operator. */
  mayAnswer: boolean | null
  /** The asking agent's presence is not fresh. */
  agentGone: boolean
  /** The thread the ask sits in, for the detail (GET /v1/threads/<id>). */
  threadId: string
  /** The ask's card, plain text; absent or "" when the ask has none of it or
   * the reader may not see it. Context, recommendation and decision keep their
   * line breaks; `where` is one line. */
  context?: string
  recommendation?: string
  where?: string
  /** The decision's wording: what a yes approves. */
  decision?: string
  /** The ask's own answers, in the order and words it was posted with; absent
   * or empty, an approval reads go / no-go and a question has none. */
  answers?: string[]
  /** The answer a reaction picked; null for none or a reply. */
  chosen?: string | null
  /** The SHA-256 of the ask's card as the server holds it (docs/protocol.md), which an
   * answer from the console carries; absent from a server before console answers. */
  cardSha256?: string
  /** The record does not carry the ask's whole wording: answer it in the chat. */
  cut?: boolean
  /** The texts are the ask's whole wording, from its full card (#667 part 2): a `cut` record
   * does not stop the answer then. */
  full?: boolean
  /** The console may answer it (RT-6.43 step 14): an ask over NATS, whole, open, of a
   * reachable agent whose release reads console answers. A hint; the server checks again. */
  consoleAnswer?: boolean
}

/** What an answer from the console sends (docs/protocol.md): go or no for an ask with
 * no answers or two (the first or the second), A to D by position for three or four. */
export type AnswerChoice = "go" | "no" | "A" | "B" | "C" | "D"

/** `POST /v1/asks/answer` went out: `confirmed` once the agent's record showed it,
 * `sent` when the agent did not show it within 5 s (its server decides whether it counts). */
export type AnswerSent = "confirmed" | "sent"

/** Why the server sent no answer (RT-6.43 step 14), its `state` word. `login` names the
 * path of a fresh login when the operator's login is older than 10 minutes. */
export class AnswerRefused extends Error {
  constructor(readonly state: string, readonly status: number, readonly login: string | null = null) {
    super(`the answer was not sent: ${state}`)
    this.name = "AnswerRefused"
  }
}

/** A thread from the server's memory, paged, when the detail opens
 * (GET /v1/threads/<id>): `next` is the next cursor, null on the last page. */
export interface Post {
  id: string
  /** The thread's root id when this is a reply. */
  rootId: string | null
  author: string
  at: number
  /** The bus word first when the post carries one. */
  message: string
}

export interface ThreadPage {
  rootId: string
  posts: Post[]
  /** The next page's cursor, null on the last page. */
  next: string | null
}

/** How the agents list groups its rows (#283): the server groups and counts. */
export type GroupBy = "home" | "repo" | "owner" | "status" | "none"

/** Whose agents the list shows: the operator's own, those that name the
 * operator as owner or trusted ("trusting me"), or everyone's. */
export type Scope = "mine" | "trusting" | "everyone"

/** The numbers the server counts of a set of agents (`GET /v1/groups`, #283);
 * the browser never counts over the presence cards. A token sum is null when
 * no agent counted states one (n/a, never 0); `tokensAgents` of `total`
 * agents are the ones the operator may see per-agent numbers of (own or
 * trusted, ADR-015 point 15) and that state a count: the sum covers those,
 * and the list says "6 of 7 agents" only when it leaves agents out. */
export interface GroupNumbers {
  total: number
  /** Agents by status group: working, listening, idle, offline, other. */
  states: Record<string, number>
  reachable: number
  working: number
  asksOpen: number
  asksForYou: number
  asksMayAnswer: number
  tokens: number | null
  tokensAgents: number
  /** How many of the group's agents the operator may see numbers of (own or trusted):
   * what `tokensAgents` and `tokensEqAgents` are "n of". */
  tokensSeen: number
  /** The same sum in input-token equivalents, as the stats page counts them, over the
   * agents that state them (`tokensEqAgents` of them); null when none does. */
  tokensEq: number | null
  tokensEqAgents: number
  /** The raw sum of exactly the agents counted in `tokensEq`; null when `tokensEq` is. */
  tokensEqRaw: number | null
}

/** One group of the list: its key and label, the names of its agents (the
 * rows come from the fleet stream's cards) and its numbers. */
export interface Group extends GroupNumbers {
  key: string
  label: string
  agents: string[]
}

/** The panel's ask tiles, whoever owns the asking agent: the open asks that
 * ask the operator, the open asks to another human by agents that trust the
 * operator, and all open asks in view. */
export interface GlanceAsks { forYou: number; mayAnswer: number; open: number }

/** `GET /v1/groups`: the groups, and the panel's numbers: the operator's own
 * agents, the whole flock and the asks. */
export interface GroupsAnswer {
  by: GroupBy
  scope: Scope
  groups: Group[]
  glance: { mine: GroupNumbers; flock: GroupNumbers; asks: GlanceAsks }
}

/** The graph beside the agents list (#353, `GET /v1/graph?scope=…`): the agents of
 * the list's scope, their owners and their channels; the server leaves out every
 * person and channel without an agent of the scope. */
export type GraphNode = {
  /** `agent:<name>`, `channel:<name>` or `person:<opaque>`: a person's id is a
   * keyed hash, never the owner's anchor; an edge's id is `<kind>:<from>-><to>`. */
  id: string
  kind: "person" | "channel" | "agent"
  label: string
  /** For an agent: it holds a crown. */
  crown?: boolean
  state?: AgentState
  /** For a person: the logged-in operator's own node (ADR-015 point 7),
   * marked from the login's own record's anchor — never from the browser. */
  you?: boolean
}

export interface GraphEdge {
  id: string
  from: string
  to: string
  /** `trusts`: the agent's owner, as attested; `coordinates`: its home
   * channel; `guest`: a channel it only visits (RT-6.16). */
  kind: "trusts" | "coordinates" | "guest"
}

export interface GraphData {
  nodes: GraphNode[]
  edges: GraphEdge[]
}

/** A report field: counts and seconds only, no names, no text
 * (ADR-015 point 8). A field a line does not have shows as "n/a",
 * never as 0 — so a missing value is null. */
export interface ReportField {
  label: string
  value: number | null
  unit: "count" | "s" | "%"
}

export interface ReportBar {
  label: string
  value: number
}

/** The three categories of the token split (RT-6.9 step 3). */
export type TokenCategory = "task" | "overhead" | "coordination"

/** One segment of a stacked bar: its value and its share of the bar,
 * within 0 to 100 (null when the bar has no tokens at all). */
export interface ReportSegment {
  category: TokenCategory
  value: number
  percent: number | null
}

/** One stacked bar (the tokens by category): the three categories in
 * input-token equivalents (`segments`) and in raw tokens (`raw`).
 * `estimated`: the split is an estimate, the bar says so. */
export interface ReportStack {
  label: string
  estimated: boolean
  segments: ReportSegment[]
  raw: ReportSegment[]
}

/** The time range of the Stats page (#284): `GET /v1/stats?range=`. */
export type RangeKey = "24h" | "7d" | "30d" | "90d" | "12m"

/** One bar of the activity chart: the agents' own posts of one bucket, in the four
 * groups and by every bus word (for the hover). `start` is the bucket's first second
 * (UTC, epoch seconds). */
export interface ActivityBar {
  start: number
  groups: Record<string, number>
  words: Record<string, number>
}

/** The first card (#284): one bar per hour, day, week or month. `unavailable` says
 * why there are no bars (24 h and no line carries hours). */
export interface Activity {
  bucket: "hour" | "day" | "week" | "month"
  groups: { id: string; label: string }[]
  bars: ActivityBar[]
  unavailable?: string
  /** "24 h": how many of the lines held carried hours (`lines` of `of`); running sessions' hours come with their next daily part. */
  hours?: { lines: number; of: number }
  /** The short reason behind `unavailable` ("hourly figures need agents that publish hourly"). */
  reason?: string
}

export interface Report {
  id: string
  title: string
  /** The range's label ("24 h", "7 d", "30 d", "90 d", "12 mo"), or "the 7 d before". */
  window: string
  /** Which export: when a value should draw attention. */
  warn?: string
  /** One line on how the numbers come about (an estimate's method). */
  note?: string
  /** Set when the whole card is n/a, and why (a range the stream does not hold); its
   * fields are then all n/a, never 0. */
  unavailable?: string
  fields: ReportField[]
  bars?: ReportBar[]
  stacks?: ReportStack[]
  activity?: Activity
}

/** One agent's token sums of a window (#201): `all` and the split by type
 * (the detail's "tokens/cache split"), the input's bus overhead and
 * coordination, summed over the same parts as `all`. A type no part states,
 * or an object stated empty, is null — n/a, never 0, the reports' rule; a
 * stated 0 stays 0; a window without any token counts at all is null as a
 * whole. */
export interface TokenSums {
  all: number | null
  in: number | null
  read: number | null
  w5m: number | null
  w1h: number | null
  out: number | null
  ovh: number | null
  coord: number | null
}

/** One row of `GET /v1/agent-stats` (#201): the canvas's per-agent numbers
 * from the STATS parts this session's own consumers deliver (RT-6.43 step 8)
 * — token sums of the last 24 hours and of the 7-day window, the posts,
 * wakes and tool calls of the last 24 hours. Only own or trusted agents have
 * a row: those whose attestation names the logged-in operator as owner or
 * trusted (ADR-015 point 15). "24 hours" are the parts the server received
 * in 24 hours; a long session's part may cover time before. A field no part
 * of the window carries is null, never 0. */
export interface AgentStatsRow {
  agent: string
  tok24h: TokenSums | null
  /** The last 24 hours in input-token equivalents, as the stats page counts them
   * (the server's `stats.split_summary`); null without the split (n/a, never 0). */
  tok24hEq: number | null
  tok7d: TokenSums | null
  posts24h: number | null
  wakes24h: number | null
  tools24h: number | null
}

/** How the Progress page groups its goals (#326): as the agents list, without status. */
export type GoalBy = "home" | "repo" | "owner" | "none"

/** A goal's state, as its record states it (the goal record of #364; paused since 0.117.0, #785). */
export type GoalState = "proposed" | "active" | "paused" | "done" | "dropped"
export const GOAL_STATES: readonly GoalState[] = ["proposed", "active", "paused", "done", "dropped"]

/** A step's five states, named neutrally (#326). */
export type StepState = "open" | "in-progress" | "in-check" | "waits-human" | "done"
export const STEP_STATES: readonly StepState[] = ["done", "in-check", "in-progress", "waits-human", "open"]

/** One step of a goal: its name, state, weight (1 to 10, how wide it is drawn), who works on
 * it (null when the record names nobody) and its links (https only). A step is no ticket. */
export interface GoalStep {
  name: string
  state: StepState
  weight: number
  who: string | null
  links: string[]
}

/** The coordinator's estimate, never a measurement: who estimated it and when (ms). */
export interface GoalEstimate {
  percent: number
  /** The estimated end, `YYYY-MM-DD`; null when the record names none. */
  end: string | null
  by: string
  byName: string
  /** Its readable name (#522): "" or absent for none. */
  byAlias?: string
  at: number
}

/** One update of a goal, from the record's history: null where that update had no estimate. */
export interface GoalPoint { at: number; percent: number | null; end: string | null }

/** One goal of a home (`GET /v1/goals`, #326, RT-6.43 step 13), as its newest record states it. */
export interface Goal {
  /** `<home>/<id>`: unique over the homes. */
  key: string
  id: string
  home: string
  repo: string | null
  /** The attested owner of the agent that wrote the newest record: its name, null when unknown. */
  owner: string | null
  /** That owner's anchor (subject form): what the Owner grouping keys by. */
  ownerKey: string | null
  title: string
  state: GoalState
  /** A paused goal's reason (#785); null for every other state. */
  why: string | null
  start: string | null
  /** null: no estimate, shown as n/a — never 0. */
  estimate: GoalEstimate | null
  writtenBy: string
  writtenByName: string
  /** The writer's readable name (#522): "" or absent for none. */
  writtenByAlias?: string
  writtenAt: number
  /** The estimate (else the record) is older than two hours. */
  stale: boolean
  /** the writer's owner is not the operator: shown "written by an agent of <owner>"; null without an anchor */
  foreign: boolean | null
  /** Steps waiting on a human named as the operator (0 for a foreign record); null without the anchor. */
  waitsOnYou: number | null
  steps: GoalStep[]
  trend: GoalPoint[]
  /** Steps the records state as done since `since` (a day back, else the oldest record). */
  pace: { steps: number; since: number } | null
}

export interface GoalGroup { key: string; label: string; goals: Goal[] }

/** `GET /v1/goals?by=&scope=`: the goals of the homes in view, grouped by the server, every
 * state in its group (#785: active, proposed, paused, done, dropped). `reading.reason` says why
 * there is nothing (none arrived, none read). */
export interface GoalsAnswer {
  by: GoalBy
  scope: Scope
  counts: Record<Scope, number>
  groups: GoalGroup[]
  reading: { records: number; refused: number; reason: string | null }
}

/** The whole API the app needs (ADR-015 point 10). */
export interface ConsoleApi {
  /** `GET /v1/me`: the logged-in operator. */
  me(): Promise<Operator>
  /** The cards once, then changes over SSE — one direction of push is
   * enough (ADR-015 point 10). watchFleet delivers snapshot and changes;
   * `onState` reports the stream itself when it changes; it returns the
   * stop function. */
  watchFleet(onEvent: (event: FleetEvent) => void,
             onState?: (state: ConnState) => void): () => void
  asks(): Promise<Ask[]>
  /** `GET /v1/notices`: the theft notices about the operator's own login key (RT-6.34). */
  notices(): Promise<TheftNotice[]>
  /** `POST /v1/notices/confirm?id=`: the owner's "Seen" on one of them (RT-6.34), the
   * console's one write; it is gone in every browser of that owner. */
  confirmNotice(id: string): Promise<NoticeSeen>
  /** `POST /v1/asks/answer`: the operator's answer to an ask over NATS, published under
   * their own name (RT-6.43 step 14); throws AnswerRefused when nothing was sent. */
  answerAsk(ask: Ask, choice: AnswerChoice): Promise<AnswerSent>
  /** `GET /v1/groups`: the groups of the list and the panel's numbers (#283). */
  groups(by: GroupBy, scope: Scope): Promise<GroupsAnswer>
  /** `GET /v1/graph`: the graph beside the list, over the same scope (#353). */
  graph(scope: Scope): Promise<GraphData>
  /** `GET /v1/goals`: the Progress page's goals, as the coordinators estimate them (#326). */
  goals(by: GoalBy, scope: Scope): Promise<GoalsAnswer>
  stats(range: RangeKey): Promise<Report[]>
  agentStats(): Promise<AgentStatsRow[]>
  thread(rootId: string, next?: string | null): Promise<ThreadPage>
  /** `GET /v1/homes`: the person's homes, the offers to them and the join texts. */
  homes(): Promise<HomesAnswer>
  /** `POST /v1/homes/act`; throws an Error with the server's `error` text when refused. */
  homesAct(body: HomeAct): Promise<void>
}

/** A NATS post id, `n1:<channel>:<n>` (the shape of `ids.NATS_POST` in the MCP
 * server, never a direct message's `n1:@dm:<n>`): an ask over NATS (plan B
 * piece 6, #380) is keyed by it. Held here once for the wire guard and the UI. */
export const NATS_POST_ID = /^n1:[a-z0-9][a-z0-9_-]{0,63}:[1-9][0-9]{0,17}$/

export function isNatsPostId(id: string): boolean {
  return NATS_POST_ID.test(id)
}
