// The real console server behind the same ConsoleApi as the mock. The
// server does the Keycloak authorization-code flow with PKCE; the browser
// holds a same-origin HttpOnly session cookie, which fetch (same-origin)
// and EventSource carry with every call. `VITE_CB_CONSOLE_API` names the
// server; without it the app runs the mock (see main.tsx).
//
// --- The wire contract, in one place -------------------------------------
// The console server (#94) sends the app's own camelCase shapes for the
// fleet (its events and the cards in them), the thread pages (`posts`
// with `rootId`, `at`, …, and `next`, a cursor) and the groups and report
// documents — so those pass through unchanged, and the TypeScript types
// `are` the contract. The ask rows and `/v1/me` use the ADR-015 spellings
// (`for_me`, `may_answer`, `display_name`, `username`), mapped here so no
// cast goes unchecked. A 401 anywhere means the session is gone: the app
// goes to the server's `/login` route (the mock never 401s), once per page
// load, and no further request leaves (RT-6.43 step 1, #526).
import type {
  AgentCard, AgentStatsRow, Ask, ConsoleApi, TheftNotice, ConnState, FleetEvent, GoalBy, GoalsAnswer, GraphData, GroupBy,
  GroupsAnswer, HomeAct, HomesAnswer, JoinInfo, NoticeSeen, Post, RangeKey, Report, Scope, ThreadPage,
  AnswerChoice, AnswerSent,
} from "./types"
import { AnswerRefused } from "./types"

/** The wire contract: snake_case where the ADR spells it that way. Only
 * the fields the app maps itself are declared; everything else passes
 * through with the shape the app types already expect (`asked human` is
 * `human`, the ADR's columns are ADR-015's own words). */
export interface WireAsk {
  id: string
  by: string
  display_name: string
  /** The asking agent's readable name (#522): "" for none, absent from an older server. */
  alias?: string
  home: string
  /** The asking agent's repository and attested owner (#800); null for none, absent from a
   * server before 0.117.0. */
  repo?: string | null
  owner?: string | null
  kind: "approval" | "question"
  human: string | null
  need: string
  at: number
  end: "open" | "answered" | "expired"
  for_me: boolean | null
  may_answer: boolean | null
  agent_gone: boolean
  thread_id: string
  /** Only for the asked human and those the asking agent trusts; absent for
   * everyone else (and from a server before the card). */
  card?: WireAskCard
}

/** The ask's card as `/v1/asks` hands it: "" for a part the ask has none of. */
export interface WireAskCard {
  context: string
  recommendation: string
  where: string
  decision: string
  answers: string[]
  chosen: string | null
  /** The SHA-256 of the ask's card (docs/protocol.md), which an answer from the console
   * carries; absent from a server before console answers (RT-6.43 step 14). */
  sha256?: string
  /** The record does not carry the ask's whole wording: answer it in the chat. */
  cut?: boolean
  /** The card holds the ask's whole wording, read from its full card (#667 part 2): the
   * texts are the whole ones and `sha256` is the v2 hash; a cut ask is answerable then. */
  full?: boolean
  /** The console may answer it: an ask over NATS, whole, open, of a reachable agent whose
   * release reads console answers. A hint; the server checks again. */
  console_answer?: boolean
}

/** `GET /v1/me`: the operator in the ADR's spelling, and the console's
 * build (#182) — absent from an older server. */
export interface WireMe {
  username: string
  display_name: string
  groups: string[]
  build?: { version: string | null; revision: string | null }
  /** Seconds this login may still answer an ask (RT-6.43 step 14); absent from an older server. */
  login_fresh_sec?: number
  /** The path of a fresh login; absent from an older server. */
  fresh_login?: string
  /** In the operators group; absent from an older server (then true). */
  operator?: boolean
  homes?: boolean
  join?: JoinInfo | null
}

interface WireThread {
  posts: Post[]
  /** The next page's cursor; null or absent on the last page. */
  next?: string | null
}

/** A 503: the console is not ready yet — after a restart its readiness
 * probe (`/healthz`) answers 503 until the fleet's replay is read, and the
 * proxy in front answers 503 for it meanwhile. The app shows "syncing…"
 * for it, not an error, and tries again. */
export class Unavailable extends Error {
  constructor(path: string) {
    super(`${path}: 503, the console is syncing`)
    this.name = "Unavailable"
  }
}

/** Where the page stands after a 401 (RT-6.43 step 1, #526): `"in"` until
 * one; `"redirecting"` once it went to the server's `/login`; `"waiting"` in a
 * tab nobody looks at, which starts the login only when it is shown again or
 * the person clicks "sign in again" — an idle tab's poll walking to Keycloak
 * is what let a login's state expire before anyone typed a password. */
export type SignedOut = "in" | "waiting" | "redirecting"

let signedOut: SignedOut = "in"
const watchers = new Set<() => void>()

/** The page's sign-in state, for the App's notice (useSyncExternalStore). */
export function signedOutState(): SignedOut { return signedOut }

export function watchSignedOut(onChange: () => void): () => void {
  watchers.add(onChange)
  return () => { watchers.delete(onChange) }
}

function setSignedOut(next: SignedOut): void {
  signedOut = next
  for (const onChange of watchers) onChange()
}

/** The session is gone: every call of this page load after it fails at once,
 * without a request, so the polls stop and the console's 16 logins a minute
 * (RISK-24) are not spent by one tab. */
export class SignedOutError extends Error {
  constructor() {
    super("operator login required")
    this.name = "SignedOutError"
  }
}

// A page the browser restores from its back/forward cache (the person came
// back from Keycloak with "Back") is a page shown anew: it may go to the login
// once more, else it would wait for a redirect that left with the old showing.
if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  window.addEventListener("pageshow", (event: PageTransitionEvent) => {
    if (event.persisted && signedOut === "redirecting") setSignedOut("in")
  })
}

/** A login path that returns to this page and its ask afterwards (#793): `back` is the web app's
 * address, "/" and its query; the server keeps it with the login's state, checks it again and
 * never takes one from the callback. Without a place to return to, the plain path. */
export function loginHref(base = "/login"): string {
  if (typeof window === "undefined") return base
  const { pathname, search } = window.location ?? {}
  if (pathname !== "/" || !search) return base
  return `${base}${base.includes("?") ? "&" : "?"}back=${encodeURIComponent(pathname + search)}`
}

/** Go to the server's `/login`, at most once per page load, to return here afterwards. */
export function startLogin(): void {
  if (signedOut === "redirecting" || typeof window === "undefined") return
  setSignedOut("redirecting")
  window.location.assign(loginHref())
}

/** A 401: in a visible tab the login starts at once; in a hidden one it
 * waits until the tab is shown (or the person clicks). */
function sessionGone(): SignedOutError {
  if (signedOut !== "in") return new SignedOutError()
  if (typeof document !== "undefined" && document.visibilityState !== "visible") {
    setSignedOut("waiting")
    const onShown = () => {
      if (document.visibilityState !== "visible") return
      document.removeEventListener("visibilitychange", onShown)
      startLogin()
    }
    document.addEventListener("visibilitychange", onShown)
  } else {
    startLogin()
  }
  return new SignedOutError()
}

const call = async (url: string, init: RequestInit): Promise<Response> => {
  if (signedOut !== "in") throw new SignedOutError()
  const res = await fetch(url, init)
  if (res.status === 401) throw sessionGone()
  return res
}

const json = async <T>(base: string, path: string): Promise<T> => {
  const res = await call(`${base}${path}`, { credentials: "same-origin" })
  if (res.status === 503) throw new Unavailable(path)
  if (!res.ok) throw new Error(`${path}: ${res.status} ${res.statusText}`)
  return await res.json() as Promise<T>
}

/** Wire → app: the ask rows and pages keep the shapes the server sends;
 * the marked fields get their app names here, so no cast goes unchecked. */
function askOf(row: WireAsk): Ask {
  return {
    id: row.id,
    by: row.by,
    displayName: row.display_name,
    alias: row.alias ?? "",
    home: row.home,
    repo: row.repo ?? null,
    owner: row.owner ?? null,
    kind: row.kind,
    human: row.human,
    need: row.need,
    at: row.at,
    end: row.end,
    forMe: row.for_me,
    mayAnswer: row.may_answer,
    agentGone: row.agent_gone,
    threadId: row.thread_id,
    ...(row.card === undefined ? {} : {
      context: row.card.context,
      recommendation: row.card.recommendation,
      where: row.card.where,
      decision: row.card.decision,
      answers: row.card.answers,
      chosen: row.card.chosen,
      ...(row.card.sha256 === undefined ? {} : { cardSha256: row.card.sha256 }),
      ...(row.card.cut === undefined ? {} : { cut: row.card.cut }),
      ...(row.card.full === undefined ? {} : { full: row.card.full }),
      ...(row.card.console_answer === undefined ? {} : { consoleAnswer: row.card.console_answer }),
    }),
  }
}

/** The server's `{"error": "..."}` text of a refused call, else the status line. */
async function errorText(res: Response, path: string): Promise<string> {
  const body = await res.json().catch(() => null) as { error?: unknown } | null
  return typeof body?.error === "string" && body.error !== ""
    ? body.error : `${path}: ${res.status} ${res.statusText}`
}

export function httpApi(base: string): ConsoleApi {
  const strip = base.endsWith("/") ? base.slice(0, -1) : base
  return {
    async me() {
      const me = await json<WireMe>(strip, "/v1/me")
      return {
        username: me.username, displayName: me.display_name, groups: me.groups,
        // an older server sends no build: the footer says n/a
        build: { version: me.build?.version ?? null, revision: me.build?.revision ?? null },
        // an older server says nothing of the login's age: the page learns it from a refusal
        ...(typeof me.login_fresh_sec === "number" && Number.isFinite(me.login_fresh_sec)
          ? { loginFreshUntil: Date.now() + Math.max(0, me.login_fresh_sec) * 1000 } : {}),
        // a path on this origin only: no `//host` or `/\host`, which a browser reads as another
        ...(typeof me.fresh_login === "string" && /^\/(?![/\\])/.test(me.fresh_login)
          ? { freshLogin: me.fresh_login } : {}),
        ...(typeof me.operator === "boolean" ? { operator: me.operator } : {}),
        ...(typeof me.homes === "boolean" ? { homes: me.homes } : {}),
        ...(me.join === undefined ? {} : { join: me.join }),
      }
    },
    watchFleet(onEvent: (event: FleetEvent) => void,
               onState?: (state: ConnState) => void): () => void {
      let opened = false
      // After a 401 no request leaves (#526): no stream is opened, and an open
      // one closes, so the browser does not reconnect it either.
      if (signedOut !== "in") return () => {}
      // Same-origin: EventSource carries the session cookie by default.
      const source = new EventSource(`${strip}/v1/fleet`)
      const unwatch = watchSignedOut(() => { if (signedOut !== "in") source.close() })
      source.onopen = () => { opened = true; onState?.("live") }
      source.onerror = () => {
        // CLOSED without a session or a server: error; in between, the
        // browser reconnects the stream itself.
        if (!opened || source.readyState === EventSource.CLOSED) {
          onState?.("error")
        } else {
          onState?.("reconnecting")
        }
      }
      source.onmessage = (ev) => {
        try {
          onEvent(JSON.parse(ev.data) as FleetEvent)
        } catch { /* one unreadable line does not end the stream */ }
      }
      return () => { unwatch(); source.close() }
    },
    async asks(): Promise<Ask[]> {
      const rows = await json<WireAsk[]>(strip, "/v1/asks")
      return rows.map(askOf)
    },
    async notices(): Promise<TheftNotice[]> {
      return await json<TheftNotice[]>(strip, "/v1/notices")
    },
    async confirmNotice(id: string): Promise<NoticeSeen> {
      // The console's one write (RT-6.34): a same-origin POST, so the server sees the
      // page's own Origin; the key alone, the server takes the anchor from the login.
      const path = `/v1/notices/confirm?id=${encodeURIComponent(id)}`
      const res = await call(`${strip}${path}`, { method: "POST", credentials: "same-origin" })
      if (res.status === 503) throw new Unavailable(path)
      if (res.status === 404) throw new Error("this notice is no longer open")
      if (!res.ok) throw new Error(`${path}: ${res.status} ${res.statusText}`)
      const body = await res.json() as { state?: unknown }
      return body.state === "confirmed" ? "confirmed" : "sent"
    },
    async answerAsk(ask: Ask, choice: AnswerChoice): Promise<AnswerSent> {
      // The console's answer (RT-6.43 step 14): a same-origin POST of JSON, so the server
      // sees the page's own Origin; the ask, the choice and the card hash this page showed,
      // nothing about who answers: the server takes the person from the login.
      const path = "/v1/asks/answer"
      const res = await call(`${strip}${path}`, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ask: ask.id, choice, card: ask.cardSha256 ?? "" }),
      })
      const body = await res.json().catch(() => ({})) as { state?: unknown; login?: unknown }
      if (res.status === 200 || res.status === 202) {
        return body.state === "confirmed" ? "confirmed" : "sent"
      }
      const login = typeof body.login === "string" && body.login.startsWith("/login") ? body.login : null
      throw new AnswerRefused(typeof body.state === "string" ? body.state : String(res.status),
                              res.status, login)
    },
    async groups(by: GroupBy, scope: Scope): Promise<GroupsAnswer> {
      return await json(strip, `/v1/groups?by=${by}&scope=${scope}`)
    },
    async graph(scope: Scope): Promise<GraphData> {
      return await json(strip, `/v1/graph?scope=${scope}`)
    },
    async goals(by: GoalBy, scope: Scope): Promise<GoalsAnswer> {
      return await json(strip, `/v1/goals?by=${by}&scope=${scope}`)
    },
    async stats(range: RangeKey): Promise<Report[]> {
      return await json(strip, `/v1/stats?range=${range}`)
    },
    async agentStats(): Promise<AgentStatsRow[]> {
      return await json(strip, "/v1/agent-stats")
    },
    async thread(rootId: string, next?: string | null): Promise<ThreadPage> {
      const query = next ? `?next=${encodeURIComponent(next)}` : ""
      const page = await json<WireThread>(strip, `/v1/threads/${encodeURIComponent(rootId)}${query}`)
      return { rootId, posts: page.posts, next: page.next ?? null }
    },
    async homes(): Promise<HomesAnswer> {
      const path = "/v1/homes"
      const res = await call(`${strip}${path}`, { credentials: "same-origin" })
      if (res.status === 503) throw new Unavailable(path)
      if (!res.ok) throw new Error(await errorText(res, path))
      const body = await res.json() as Partial<HomesAnswer>
      return { owned: body.owned ?? [], offered: body.offered ?? [], names: body.names ?? {}, join: body.join ?? {} }
    },
    async homesAct(body: HomeAct): Promise<void> {
      const path = "/v1/homes/act"
      const res = await call(`${strip}${path}`, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      })
      if (res.status === 503) throw new Unavailable(path)
      if (!res.ok) throw new Error(await errorText(res, path))
    },
  }
}

/** Cards arrive as events or as one snapshot payload; HTTP servers may also
 * answer GET /v1/fleet with the plain array once. Exported for the server
 * contract, kept beside the api it belongs to. */
export type FleetSnapshot = AgentCard[]
