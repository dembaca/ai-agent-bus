import { useState } from "react"
import type { TheftNotice } from "../api/types"
import { since } from "../clock"

// The theft notice in the console (RT-6.34, the ADR-015 addition of 2026-11-29 "a theft notice
// stays until its owner confirms it"): the login service's record that the operator's own login
// key was used from two networks, shown on the Asks page. A copied one stays until its owner says
// "Seen" (in any browser: the login service keeps the confirmation, and the notice is gone in
// every browser of that owner) or 30 days pass; a moved one is a report and goes after a day.
// "Seen" is the console's one write; nothing is kept in this browser.

const WHAT = { session: "Keycloak session", host_key: "host key" } as const

/** What the notice tells the operator, and what only they can do. */
export function noticeText(n: TheftNotice): string {
  const agent = n.agent ?? "your agent"
  if (n.verdict === "moved") {
    return `The ${WHAT[n.kind]} of ${agent} was used from another network. Nothing is refused; ` +
      "if that was not you, treat it as a copy."
  }
  return n.kind === "host_key"
    ? `The host key of ${agent} was used from two networks in turn, so a copy may be in use. ` +
      "Rotate the host key on that machine and start the agent again."
    : `The Keycloak session of ${agent} was used from two networks in turn, so the bus refuses it. ` +
      "If that was not you, end the session in Keycloak (account page, Sessions), then start a new login."
}

/** The state chip: a copied notice waits for its owner, a moved one is a report of a day. */
function stateChip(n: TheftNotice) {
  return n.verdict === "copied"
    ? <span className="chip chip--open" title={`kept until you say Seen, at most until ${new Date(n.exp).toLocaleDateString()}`}>unconfirmed</span>
    : <span className="chip chip--open" title="a report: it goes after a day">until {new Date(n.exp).toLocaleTimeString()}</span>
}

export function Notices({ notices, onSeen, nowMs = Date.now() }: {
  notices: readonly TheftNotice[]
  /** The owner's "Seen" (`POST /v1/notices/confirm`); rejects when it was not taken. */
  onSeen: (id: string) => Promise<void>
  nowMs?: number
}) {
  const [sending, setSending] = useState<ReadonlySet<string>>(new Set())
  const rows = notices.filter((n) => n.exp > nowMs)
  if (rows.length === 0) return null
  const seen = (id: string) => {
    setSending((was) => new Set([...was, id]))
    onSeen(id).catch(() => { /* the app says why; the row stays until the next read */ })
      .finally(() => { setSending((was) => new Set([...was].filter((x) => x !== id))) })
  }
  return (
    <section className="panel notices" aria-label="Login warnings">
      <ul className="asks__list">
        {rows.map((n) => (
          <li key={n.id} className="asks__item notices__item">
            <div className="asks__row">
              <span className="asks__chip">
                <span className="chip chip--for-me" title="about your own login key">for you</span>
              </span>
              <span className="asks__main">
                <span className="asks__need">Your login key was {n.verdict}: {n.agent ?? "your agent"}</span>
                <span className="asks__meta small muted">{noticeText(n)}</span>
                <span className="asks__meta small muted">{WHAT[n.kind]} · {n.verdict}</span>
              </span>
              <span className="asks__age num muted">{since(n.at, nowMs)}</span>
              <span className="asks__state">{stateChip(n)}</span>
              <button type="button" className="asks__thread" disabled={sending.has(n.id)}
                title="You have seen it: it goes in every browser of yours"
                onClick={() => { seen(n.id) }}>Seen</button>
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}
