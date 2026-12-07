import type { MouseEvent, ReactNode } from "react"
import type { Ask } from "../api/types"
import { askPlace, searchOf } from "../nav"

/** A link to one ask on the Asks page (#669): its address is the ask's place
 * (`?view=asks&agent=<asker>&ask=<id>`), so a middle click or "open in new tab"
 * opens it there too. A plain click moves within the page (`onShow`) without a
 * reload; without `onShow` the browser follows the address, which the page reads
 * when it loads. */
export function AskLink({ ask, onShow, className, title, children }: {
  ask: Pick<Ask, "id" | "by">
  onShow?: (ask: Pick<Ask, "id" | "by">) => void
  className?: string
  title?: string
  children: ReactNode
}) {
  const click = (e: MouseEvent<HTMLAnchorElement>) => {
    e.stopPropagation()
    if (!onShow || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
    e.preventDefault()
    onShow(ask)
  }
  return (
    <a className={className} href={searchOf(askPlace(ask))} title={title ?? "Open this ask on the Asks page"}
      onClick={click}>
      {children}
    </a>
  )
}
