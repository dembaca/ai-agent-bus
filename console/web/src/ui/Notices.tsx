import { useState } from "react"
import type { TheftNotice } from "../api/types"
import { since } from "../clock"

// The theft notice in the console (RT-6.34, the ADR-015 addition "the theft notice in the
// console"): the login service's record that the operator's own login key was used from two
// networks, shown on the Asks page while it lives (24 h) and after that as "expired,
// unconfirmed". Read-only: "dismiss" hides it in this browser only (localStorage, keyed by the
// notice's id); it confirms nothing to the bus. Storage can be missing or throw (a private
// window, blocked site data): then a dismiss lasts until the page is reloaded.

const keyOf = (id: string): string => `choirbus.console.notice.${id}`

export function dismissed(id: string): boolean {
  try {
    return window.localStorage.getItem(keyOf(id)) === "1"
  } catch {
    return false
  }
}

export function dismiss(id: string): void {
  try {
    window.localStorage.setItem(keyOf(id), "1")
  } catch { /* not kept: hidden until the page is reloaded */ }
}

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

export function Notices({ notices, nowMs = Date.now() }: { notices: readonly TheftNotice[]; nowMs?: number }) {
  const [hidden, setHidden] = useState<ReadonlySet<string>>(() => new Set(notices.filter((n) => dismissed(n.id)).map((n) => n.id)))
  const rows = notices.filter((n) => !hidden.has(n.id) && !dismissed(n.id))
  if (rows.length === 0) return null
  return (
    <section className="panel notices" aria-label="Login warnings">
      <ul className="asks__list">
        {rows.map((n) => {
          const expired = n.end === "expired" || n.exp <= nowMs
          return (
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
                <span className="asks__state">
                  {expired
                    ? <span className="chip chip--expired" title="the record's 24 h are over; nobody confirmed it">expired, unconfirmed</span>
                    : <span className="chip chip--open" title="the login service's record lives 24 h">until {new Date(n.exp).toLocaleTimeString()}</span>}
                </span>
                <button type="button" className="asks__thread" title="Hide it in this browser; nothing is sent"
                  onClick={() => {
                    dismiss(n.id)
                    setHidden((was) => new Set([...was, n.id]))
                  }}>dismiss</button>
              </div>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
