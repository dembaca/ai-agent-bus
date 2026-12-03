import { Fragment, type ReactNode } from "react"
import "./markdown.css"

/* An ask's Markdown, rendered inert (#519, ADR-015's addition of 2026-12-03).
 *
 * An ask is written by an agent, so its text is untrusted. This renderer turns it
 * straight into React nodes and never parses HTML: `<script>`, `<img onerror=…>` and
 * every other tag stay escaped text, and nothing here uses dangerouslySetInnerHTML.
 * It knows paragraphs (the ask's line breaks kept), fenced code blocks (kept whole,
 * verbatim), ordered and unordered lists with nesting, `**bold**`, `` `code` `` and
 * links. A link becomes an anchor only for a plain `https://` target (safeHref);
 * every other one shows its label as text. An image never loads: its alt text
 * stands in its place. The parser is linear: no regular expression that can
 * backtrack, every search either consumes the text it read or is cached. */

type Block =
  | { t: "p"; lines: string[] }
  | { t: "code"; text: string }
  | { t: "list"; ordered: boolean; start: number; items: Block[][] }

/** Lists nested deeper than this are shown as their text. */
const MAX_DEPTH = 8
/** A link's label and target longer than these are no link: plain text. */
const MAX_LABEL = 500
const MAX_TARGET = 2048

/** The ask's text as blocks: paragraphs, code blocks and lists. */
export function Markdown({ text, className }: { text: string; className?: string }) {
  const blocks = parseBlocks(splitLines(text), 0)
  return <div className={className ? `md ${className}` : "md"}>{renderBlocks(blocks)}</div>
}

/** One line of the ask, such as its need: bold, code and links, no blocks. */
export function MarkdownInline({ text }: { text: string }) {
  return <>{inline(text, false)}</>
}

/** The target as an anchor's href, or null when it may not be one: only
 * `https://` with a host, no userinfo (`@`) before the host's end, and no white
 * space, control, invisible or direction character, nor a backslash, anywhere. */
export function safeHref(target: string): string | null {
  if (!target.startsWith("https://")) return null
  for (let i = 0; i < target.length; i++) {
    if (unsafeChar(target.charCodeAt(i))) return null
  }
  const rest = target.slice("https://".length)
  const end = authorityEnd(rest)
  const authority = rest.slice(0, end)
  if (authority === "" || authority.includes("@")) return null
  return target
}

function unsafeChar(c: number): boolean {
  if (c <= 0x20 || c === 0x7f || c === 0x5c) return true  // control, space, DEL, backslash
  if (c >= 0x80 && c <= 0xa0) return true                  // C1 controls, no-break space
  if (c >= 0x200b && c <= 0x200f) return true              // zero-width, direction marks
  if (c >= 0x2028 && c <= 0x202e) return true              // line breaks, embeddings
  return (c >= 0x2066 && c <= 0x2069) || c === 0xfeff      // isolates, BOM
}

function authorityEnd(rest: string): number {
  for (let i = 0; i < rest.length; i++) {
    const ch = rest[i]
    if (ch === "/" || ch === "?" || ch === "#") return i
  }
  return rest.length
}

/* ---- blocks ---- */

function splitLines(text: string): string[] {
  return text.replace(/\r\n?/g, "\n").split("\n").map(expandIndent)
}

/** Leading tabs count as four spaces, so indentation compares by spaces. */
function expandIndent(line: string): string {
  let i = 0
  while (i < line.length && (line[i] === " " || line[i] === "\t")) i++
  return i === 0 ? line : line.slice(0, i).replace(/\t/g, "    ") + line.slice(i)
}

function indentOf(line: string): number {
  let i = 0
  while (i < line.length && line[i] === " ") i++
  return i
}

function isBlank(line: string): boolean {
  return line.trim() === ""
}

function parseBlocks(lines: string[], depth: number): Block[] {
  const out: Block[] = []
  let i = 0
  while (i < lines.length) i = parseOne(lines, i, depth, out)
  return out
}

function parseOne(lines: string[], i: number, depth: number, out: Block[]): number {
  const line = lines[i]
  if (isBlank(line)) return i + 1
  const fence = fenceOf(line)
  if (fence) return parseFence(lines, i, fence, out)
  if (depth < MAX_DEPTH && markerOf(line)) return parseList(lines, i, depth, out)
  return parsePara(lines, i, depth, out)
}

/** The opening fence (three or more backticks or tildes, at most three spaces in). */
function fenceOf(line: string): string | null {
  const ind = indentOf(line)
  if (ind > 3) return null
  const ch = line[ind]
  if (ch !== "`" && ch !== "~") return null
  let n = ind
  while (n < line.length && line[n] === ch) n++
  return n - ind >= 3 ? line.slice(ind, n) : null
}

function closesFence(line: string, fence: string): boolean {
  const own = fenceOf(line)
  return own !== null && own[0] === fence[0] && own.length >= fence.length &&
    line.slice(indentOf(line) + own.length).trim() === ""
}

/** A fenced code block, kept whole and verbatim up to its closing fence or the end. */
function parseFence(lines: string[], i: number, fence: string, out: Block[]): number {
  let j = i + 1
  while (j < lines.length && !closesFence(lines[j], fence)) j++
  out.push({ t: "code", text: lines.slice(i + 1, j).join("\n") })
  return j + 1
}

function parsePara(lines: string[], i: number, depth: number, out: Block[]): number {
  const para = [lines[i].trim()]
  let j = i + 1
  while (j < lines.length && !endsPara(lines[j], depth)) para.push(lines[j++].trim())
  out.push({ t: "p", lines: para })
  return j
}

function endsPara(line: string, depth: number): boolean {
  return isBlank(line) || fenceOf(line) !== null || (depth < MAX_DEPTH && markerOf(line) !== null)
}

type Marker = { indent: number; ordered: boolean; start: number; col: number; text: string }

/** A list item's marker: `-`, `*` or `+`, or one to nine digits with `.` or `)`,
 * followed by a space or the line's end. */
function markerOf(line: string): Marker | null {
  const indent = indentOf(line)
  let end = indent
  while (end < line.length && end - indent < 9 && line[end] >= "0" && line[end] <= "9") end++
  const ordered = end > indent
  const mark = line[end]
  if (ordered ? mark !== "." && mark !== ")" : mark !== "-" && mark !== "*" && mark !== "+") return null
  end++
  if (end < line.length && line[end] !== " ") return null
  const spaces = indentOf(line.slice(end))
  const col = end + (spaces >= 1 && spaces <= 4 ? spaces : 1)
  const start = ordered ? Number(line.slice(indent, end - 1)) : 1
  return { indent, ordered, start, col, text: line.slice(Math.min(col, line.length)) }
}

/** A list: its items, each item's lines (dedented) parsed again as blocks one
 * level deeper. A line indented at least two past the marker (or at the item's
 * text) belongs to the item, so a nested list or a second paragraph goes in it. */
function parseList(lines: string[], i: number, depth: number, out: Block[]): number {
  const head = markerOf(lines[i])!
  const items: string[][] = []
  let col = head.col
  let j = i
  while (j < lines.length) {
    const m = markerOf(lines[j])
    if (m && isSibling(m, head)) {
      items.push([m.text])
      col = m.col
      j++
      continue
    }
    const next = continueItem(lines, j, head, col, items[items.length - 1])
    if (next === j) break
    j = next
  }
  out.push({ t: "list", ordered: head.ordered, start: head.start, items: items.map((it) => parseBlocks(it, depth + 1)) })
  return j
}

function innerOf(head: Marker, col: number): number {
  return Math.min(col, head.indent + 2)
}

function isSibling(m: Marker, head: Marker): boolean {
  return m.ordered === head.ordered && m.indent >= head.indent && m.indent < head.indent + 2
}

/** Adds line j (and blank lines before an item's further content) to the item;
 * returns the next line, or j when the list ends there. */
function continueItem(lines: string[], j: number, head: Marker, col: number, item: string[]): number {
  const line = lines[j]
  const inner = innerOf(head, col)
  if (isBlank(line)) {
    let k = j
    while (k < lines.length && isBlank(lines[k])) k++
    if (k === lines.length || !staysInList(lines[k], head, inner)) return j
    for (; j < k; j++) item.push("")
    return k
  }
  const ind = indentOf(line)
  if (ind >= inner) {
    item.push(line.slice(Math.min(ind, col)))
    return j + 1
  }
  const lazy = !isBlank(item[item.length - 1]) && markerOf(line) === null && fenceOf(line) === null
  if (!lazy) return j
  item.push(line.trim())
  return j + 1
}

function staysInList(line: string, head: Marker, inner: number): boolean {
  if (indentOf(line) >= inner) return true
  const m = markerOf(line)
  return m !== null && isSibling(m, head)
}

function renderBlocks(blocks: Block[]): ReactNode[] {
  return blocks.map(renderBlock)
}

function renderBlock(b: Block, key: number): ReactNode {
  if (b.t === "code") return <pre key={key}><code>{b.text}</code></pre>
  if (b.t === "p") return <p key={key}>{withBreaks(b.lines)}</p>
  const items = b.items.map((it, i) => <li key={i}>{renderBlocks(it)}</li>)
  return b.ordered
    ? <ol key={key} start={b.start === 1 ? undefined : b.start}>{items}</ol>
    : <ul key={key}>{items}</ul>
}

/** The paragraph's lines, the ask's own line breaks kept as `<br>`. */
function withBreaks(lines: string[]): ReactNode[] {
  return lines.map((line, i) => (
    <Fragment key={i}>{i > 0 && <br />}{inline(line, false)}</Fragment>
  ))
}

/* ---- inline ---- */

type Found = { from: number; at: number }

type Scan = {
  s: string
  i: number
  text: string
  out: ReactNode[]
  inBold: boolean
  noRun: Set<number>        // backtick run lengths that have no closing run left
  noBold: boolean           // no closing `**` left
  found: Map<string, Found> // the nearest `]` last found, and from where
  target: Found             // the last `](`'s position (from) and its target's closing `)` (at)
}

/** One line's inline Markdown: escapes, code spans, bold, links and images. */
function inline(s: string, inBold: boolean): ReactNode[] {
  const sc: Scan = { s, i: 0, text: "", out: [], inBold, noRun: new Set(), noBold: false, found: new Map(), target: { from: -1, at: -1 } }
  while (sc.i < s.length) {
    if (!step(sc)) sc.text += s[sc.i++]
  }
  flush(sc)
  return sc.out
}

function step(sc: Scan): boolean {
  const c = sc.s[sc.i]
  const next = sc.s[sc.i + 1]
  if (c === "\\") return escaped(sc)
  if (c === "`") return codeSpan(sc)
  if (c === "*" && next === "*" && !sc.inBold) return bold(sc)
  if (c === "[") return link(sc, sc.i)
  if (c === "!" && next === "[") return link(sc, sc.i + 1)
  return false
}

function flush(sc: Scan) {
  if (sc.text) sc.out.push(sc.text)
  sc.text = ""
}

function emit(sc: Scan, node: ReactNode) {
  flush(sc)
  sc.out.push(node)
}

/** A backslash before ASCII punctuation makes that character plain. */
function escaped(sc: Scan): boolean {
  const ch = sc.s[sc.i + 1]
  if (ch === undefined || !/[!-/:-@[-`{-~]/.test(ch)) return false
  sc.text += ch
  sc.i += 2
  return true
}

function runLength(s: string, at: number): number {
  let n = at
  while (n < s.length && s[n] === "`") n++
  return n - at
}

/** The next run of exactly k backticks at or after `from`, or -1. */
function findRun(s: string, from: number, k: number): number {
  let j = s.indexOf("`", from)
  while (j >= 0) {
    const n = runLength(s, j)
    if (n === k) return j
    j = s.indexOf("`", j + n)
  }
  return -1
}

/** `code`: its content verbatim, nothing inside it is markup. */
function codeSpan(sc: Scan): boolean {
  const k = runLength(sc.s, sc.i)
  const close = sc.noRun.has(k) ? -1 : findRun(sc.s, sc.i + k, k)
  if (close < 0) {
    sc.noRun.add(k)
    sc.text += sc.s.slice(sc.i, sc.i + k)
    sc.i += k
    return true
  }
  let body = sc.s.slice(sc.i + k, close)
  if (body.length > 2 && body.startsWith(" ") && body.endsWith(" ") && body.trim() !== "") body = body.slice(1, -1)
  emit(sc, <code key={sc.out.length}>{body}</code>)
  sc.i = close + k
  return true
}

/** **bold**: its content parsed again for code and links, not for bold. */
function bold(sc: Scan): boolean {
  const close = sc.noBold ? -1 : sc.s.indexOf("**", sc.i + 2)
  if (close < 0) sc.noBold = true
  if (close <= sc.i + 2) return false
  emit(sc, <strong key={sc.out.length}>{inline(sc.s.slice(sc.i + 2, close), true)}</strong>)
  sc.i = close + 2
  return true
}

/** The nearest `ch` at or after `from`, cached so repeated searches stay linear. */
function nearest(sc: Scan, ch: string, from: number): number {
  const f = sc.found.get(ch)
  if (f && f.from <= from && (f.at < 0 || f.at >= from)) return f.at
  const at = sc.s.indexOf(ch, from)
  sc.found.set(ch, { from, at })
  return at
}

/** The `)` that closes the target after `](` at `close`, parentheses inside it
 * balanced, at most MAX_TARGET characters on; -1 for none. Kept for the last
 * `close`, since many `[` before one `](` all reach the same one. */
function targetEnd(sc: Scan, close: number): number {
  if (sc.target.from === close) return sc.target.at
  const end = Math.min(sc.s.length, close + 2 + MAX_TARGET)
  let depth = 0
  let at = -1
  for (let j = close + 2; j < end && at < 0; j++) {
    const ch = sc.s[j]
    if (ch === "(") depth++
    else if (ch === ")" && depth-- === 0) at = j
  }
  sc.target = { from: close, at }
  return at
}

/** [label](target) and ![alt](target), with `open` at the `[`. A link becomes an
 * anchor only for a safe target (safeHref); otherwise, and for every image, only
 * the label or alt text shows, as plain text. */
function link(sc: Scan, open: number): boolean {
  const close = nearest(sc, "]", open + 1)
  if (close < 0 || close - open > MAX_LABEL || sc.s[close + 1] !== "(") return false
  const paren = targetEnd(sc, close)
  if (paren < 0) return false
  const label = sc.s.slice(open + 1, close)
  const href = open === sc.i ? safeHref(sc.s.slice(close + 2, paren).trim()) : null
  if (href) {
    emit(sc, <a key={sc.out.length} href={href} rel="noopener noreferrer" target="_blank">{label || href}</a>)
  } else {
    sc.text += label
  }
  sc.i = paren + 1
  return true
}
