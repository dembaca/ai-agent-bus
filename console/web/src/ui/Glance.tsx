import { ChevronLeft, ChevronRight } from "lucide-react"
import type { AgentCard, Ask, GroupsAnswer } from "../api/types"
import { since } from "../clock"
import { askerName, openAsksFirst } from "./agents"
import { AgentLabel, StateBar } from "./AgentList"
import "./Glance.css"

const STATUS_NAMES: ReadonlyArray<[string, string]> = [
  ["waiting", "Waiting"], ["working", "Working"], ["listening", "Listening"], ["idle", "Idle"],
  ["offline", "Offline"], ["other", "Other"],
]

/** The panel "At a glance" on the left of the agents list (#283): four tiles
 * with one number large and the flock's small, "Needs you" and
 * "Flock by status". Every number is the server's (`GET /v1/groups`); the
 * browser counts nothing over the cards. As the design draws it, the panel is
 * no card of its own: its label stands on the page's ground in line with the
 * "Agents" heading, the tiles and the two blocks are the cards. Folded it is a
 * narrow rail with three numbers: the asks for you, the agents reachable and
 * those working, each named in its title (and for a screen reader). */
export function Glance({ answer, asks, cards, folded, onFold, onOpenAgent, onOpenAsk }: {
  answer: GroupsAnswer | null
  asks: Ask[]
  cards: AgentCard[]
  folded: boolean
  onFold: (folded: boolean) => void
  onOpenAgent: (card: AgentCard) => void
  onOpenAsk: (ask: Ask) => void
}) {
  const mine = answer?.glance.mine
  const flock = answer?.glance.flock
  const asksNow = answer?.glance.asks
  if (folded) {
    return (
      <aside className="glance glance--rail" aria-label="At a glance, folded">
        <button type="button" className="glance__fold" aria-label="Unfold the panel At a glance"
          title="Unfold the panel" onClick={() => onFold(false)}>
          <ChevronRight size={14} aria-hidden="true" />
        </button>
        <Rail value={asksNow?.forYou} label="for you" hot />
        <Rail value={mine?.reachable} label="reachable" />
        <Rail value={mine?.working} label="working" working />
      </aside>
    )
  }
  const needs = openAsksFirst(asks).filter((a) => a.forMe === true || a.mayAnswer === true)
  return (
    <aside className="glance" aria-label="At a glance">
      <div className="glance__head">
        <h2>At a glance</h2>
        <button type="button" className="glance__fold" aria-label="Fold the panel At a glance"
          title="Fold the panel" onClick={() => onFold(true)}>
          <ChevronLeft size={14} aria-hidden="true" />
        </button>
      </div>
      <div className="glance__tiles">
        <Tile label="Reachable" mine={mine?.reachable} flock={flock?.reachable} />
        <Tile label="Working now" mine={mine?.working} flock={flock?.working} working />
        <Tile label="For you" mine={asksNow?.forYou} flock={asksNow?.open} hot
          title="open asks that ask you, whoever owns the asking agent; small: all open asks in view" />
        <Tile label="You may answer" mine={asksNow?.mayAnswer} flock={asksNow?.open}
          title="open asks to another human by agents that trust you; small: all open asks in view" />
      </div>

      <section className="glance__block glance__block--needs" aria-label="Needs you">
        <h3>Needs you</h3>
        {needs.length === 0
          ? <p className="muted small">Nothing waits on you.</p>
          : (
            <ul className="glance__needs">
              {needs.map((ask) => {
                const card = cards.find((c) => c.name === ask.by)
                return (
                  <li key={ask.id}>
                    <button type="button" className="glance__need"
                      onClick={() => (card ? onOpenAgent(card) : onOpenAsk(ask))}>
                      <span className="glance__need-top">
                        <span className="glance__need-text">{ask.need}</span>
                        <span className="glance__need-age small">{since(ask.at)} ago</span>
                      </span>
                      <span className="glance__need-by muted small">
                        <AgentLabel name={askerName(ask, cards)} />
                        {" "}{ask.forMe ? <span className="chip chip--for-me">for you</span>
                          : <span className="chip chip--may-answer">may answer</span>}
                      </span>
                    </button>
                  </li>
                )
              })}
            </ul>
          )}
      </section>

      <section className="glance__block glance__block--status" aria-label="Flock by status">
        <h3>Flock by status</h3>
        {flock
          ? (
            <>
              <StateBar states={flock.states} total={flock.total} />
              <ul className="glance__legend">
                {STATUS_NAMES.filter(([k]) => k !== "other" || (flock.states.other ?? 0) > 0).map(([k, name]) => (
                  <li key={k}><i className={`statebar__seg statebar__seg--${k}`} aria-hidden="true" />
                    {name} <span>{flock.states[k] ?? 0}</span></li>
                ))}
              </ul>
            </>
          )
          : <p className="muted small">reading the flock…</p>}
      </section>
    </aside>
  )
}

/** The big number is the operator's own agents' ("Reachable", "Working now") or
 * the asks that concern the operator ("For you", "You may answer"); the small one
 * is the flock's, for the asks all open asks in view. "For you" is lit only
 * above zero. A number not read yet is a dash, never 0. */
function Tile({ label, mine, flock, hot = false, working = false, title }: {
  label: string
  mine: number | undefined
  flock: number | undefined
  hot?: boolean
  /** the number in the working state's colour, as the design draws it */
  working?: boolean
  title?: string
}) {
  const lit = hot && (mine ?? 0) > 0
  return (
    <div className={"tile" + (lit ? " tile--hot" : "") + (working ? " tile--working" : "")} title={title}>
      <span className="tile__label">{label}</span>
      <span className="tile__mine" title="yours">{mine ?? "–"}</span>
      <span className="tile__flock muted small" title="the whole flock">flock {flock ?? "–"}</span>
    </div>
  )
}

function Rail({ value, label, hot = false, working = false }: {
  value: number | undefined
  label: string
  hot?: boolean
  working?: boolean
}) {
  const tone = hot && (value ?? 0) > 0 ? " rail--hot" : working ? " rail--working" : ""
  return (
    <div className={"rail" + tone} title={`${value ?? "–"} ${label}`}>
      <span className="rail__n">{value ?? "–"}</span>
      <span className="rail__label sr-only">{label}</span>
    </div>
  )
}
