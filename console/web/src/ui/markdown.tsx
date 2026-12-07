import { Fragment, type ReactNode } from "react"
import "./markdown.css"

/* An ask's Markdown, rendered inert (#519, RT-6.43 step 6, ADR-015's addition of
 * 2026-12-03). The console shows an ask's need, context, recommendation and where
 * with it; the decision a human approves is never Markdown, it stays plain text.
 *
 * An ask is written by an agent, so its text is untrusted. This renderer turns it
 * straight into React nodes and never parses HTML: `<script>`, `<img onerror=…>` and
 * every other tag stay escaped text, and nothing here uses dangerouslySetInnerHTML.
 * It knows paragraphs (the ask's line breaks kept), fenced code blocks (kept whole,
 * verbatim, the info string shown above), ordered and unordered lists with nesting
 * (the written numbers kept), ATX headings (`#` to `######` and a space, also right
 * after a line of text, as in CommonMark), `**bold**`, `` `code` `` and links; block
 * quotes, setext headings and italics stay literal text.
 *
 * Nothing written may vanish. A link becomes an anchor only for a plain `https://`
 * target (safeHref), and its full target is printed beside its label; every other
 * link and every image shows its whole source as text, so nothing loads and no
 * target is hidden. What is dropped is markup alone (DROPPED in the ADR): white
 * space at a line's ends, the fence lines' backticks or tildes, a code span's
 * backticks, a heading's opening `#`s and its closing ones, the `**` of bold, an
 * escaping backslash, a link's `[`, `]` and its
 * target's parentheses (printed again around it), a list marker (the browser draws
 * the number), and invisible or direction characters in a link's label. The
 * parser is linear: no regular expression that can backtrack, every search either
 * consumes the text it read or is cached. */

type Block =
  | { t: "p"; lines: string[] }
  | { t: "code"; info: string; text: string }
  | { t: "h"; level: number; text: string }
  | { t: "list"; ordered: boolean; nums: number[]; items: Block[][] }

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

/** An anchor's authority: ASCII letters, digits, hyphens and dots between
 * non-empty labels, with an optional port. */
const AUTHORITY = /^([A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*)(:([0-9]{1,5}))?$/

/** The target as an anchor's href, or null when it may not be one: only
 * `https://`, every character printable ASCII (no space, control, invisible or
 * non-ASCII character) and no backslash, and an authority that is a plain host
 * (validHost) with an optional port up to 65535: no userinfo `@`, no `%`. */
export function safeHref(target: string): string | null {
  if (!target.startsWith("https://")) return null
  for (let i = 0; i < target.length; i++) {
    const c = target.charCodeAt(i)
    if (c < 0x21 || c > 0x7e || c === 0x5c) return null
  }
  const m = AUTHORITY.exec(authorityOf(target))
  if (!m || (m[4] !== undefined && Number(m[4]) > 65535)) return null
  return validHost(m[1]) ? target : null
}

/** A name with a letter, or a dotted-quad IPv4 (four decimal octets 0 to 255, no
 * leading zero). A host whose last label is a number (`2130706433`, `0x7f.1`) is
 * one a browser reads as an IPv4 address in another form: refused. Loopback
 * (`localhost`, `127.0.0.1`) passes; the target printed beside the label shows it. */
function validHost(host: string): boolean {
  const last = host.slice(host.lastIndexOf(".") + 1)
  if (/^[0-9]+$/.test(last) || /^0x[0-9a-f]*$/i.test(last)) return isDottedQuad(host)
  return /[A-Za-z]/.test(host)
}

function isDottedQuad(host: string): boolean {
  const parts = host.split(".")
  return parts.length === 4 && parts.every((p) => /^(0|[1-9][0-9]{0,2})$/.test(p) && Number(p) <= 255)
}

/** The authority of an `https://` target: up to its first `/`, `?` or `#`. */
function authorityOf(href: string): string {
  const rest = href.slice("https://".length)
  for (let i = 0; i < rest.length; i++) {
    const ch = rest[i]
    if (ch === "/" || ch === "?" || ch === "#") return rest.slice(0, i)
  }
  return rest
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
  const heading = headingOf(line)
  if (heading) {
    out.push(heading)
    return i + 1
  }
  if (depth < MAX_DEPTH && markerOf(line)) return parseList(lines, i, depth, out)
  return parsePara(lines, i, depth, out)
}

type Fence = { marker: string; info: string }

/** The opening fence (three or more backticks or tildes, at most three spaces in)
 * and its info string. A backtick fence whose info string holds a backtick is no
 * fence (```` ```x``` rest ```` is a line of text, as in CommonMark). */
function fenceOf(line: string): Fence | null {
  const ind = indentOf(line)
  if (ind > 3) return null
  const ch = line[ind]
  if (ch !== "`" && ch !== "~") return null
  let n = ind
  while (n < line.length && line[n] === ch) n++
  const info = line.slice(n).trim()
  if (n - ind < 3 || (ch === "`" && info.includes("`"))) return null
  return { marker: line.slice(ind, n), info }
}

/** An ATX heading: at most three spaces in, one to six `#`, then a space or a tab and
 * some text; a closing run of `#` after a space is markup and goes, as in CommonMark.
 * `#566 is open` (no space) and `####### x` (seven) are no heading, and a heading with
 * no text (`#`, `## ##`) stays its line of text, so nothing written vanishes. */
function headingOf(line: string): Block | null {
  const ind = indentOf(line)
  if (ind > 3) return null
  let n = ind
  while (n < line.length && line[n] === "#") n++
  const level = n - ind
  if (level < 1 || level > 6 || (line[n] !== " " && line[n] !== "\t")) return null
  const text = withoutClosing(line.slice(n).trim())
  return text === "" ? null : { t: "h", level, text }
}

/** The heading's text without its closing run of `#`: the run goes only when a space or
 * tab stands before it (`# C#` keeps its `#`), or when the text is the run alone. */
function withoutClosing(text: string): string {
  let end = text.length
  while (end > 0 && text[end - 1] === "#") end--
  if (end === text.length) return text
  if (end === 0) return ""
  return text[end - 1] === " " || text[end - 1] === "\t" ? text.slice(0, end).trimEnd() : text
}

function closesFence(line: string, fence: Fence): boolean {
  const own = fenceOf(line)
  return own !== null && own.marker[0] === fence.marker[0] && own.marker.length >= fence.marker.length &&
    own.info === ""
}

/** A fenced code block, kept whole and verbatim up to its closing fence or the
 * end, with its info string. */
function parseFence(lines: string[], i: number, fence: Fence, out: Block[]): number {
  let j = i + 1
  while (j < lines.length && !closesFence(lines[j], fence)) j++
  out.push({ t: "code", info: fence.info, text: lines.slice(i + 1, j).join("\n") })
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
  return isBlank(line) || fenceOf(line) !== null || headingOf(line) !== null ||
    (depth < MAX_DEPTH && interruptsPara(line))
}

/** As in CommonMark, an ordered item interrupts a paragraph only when it starts at 1,
 * so a wrapped line such as `2026. weiter` stays in its paragraph. */
function interruptsPara(line: string): boolean {
  const m = markerOf(line)
  return m !== null && (!m.ordered || m.start === 1)
}

type Marker = { indent: number; ordered: boolean; start: number; col: number; text: string }

/** A list item's marker: `-`, `*` or `+`, or one to nine digits with `.` or `)`,
 * followed by a space and some content (a line that is only `-` or `2026.` is
 * no item). */
function markerOf(line: string): Marker | null {
  const indent = indentOf(line)
  const end = markEnd(line, indent)
  if (end < 0 || line[end] !== " " || isBlank(line.slice(end))) return null
  const ordered = isDigit(line[indent])
  const spaces = indentOf(line.slice(end))
  const col = end + (spaces <= 4 ? spaces : 1)
  const start = ordered ? Number(line.slice(indent, end - 1)) : 1
  return { indent, ordered, start, col, text: line.slice(col) }
}

function isDigit(ch: string | undefined): boolean {
  return ch !== undefined && ch >= "0" && ch <= "9"
}

/** The index just past the marker at `indent`, or -1 when there is none. */
function markEnd(line: string, indent: number): number {
  const c = line[indent]
  if (c === "-" || c === "*" || c === "+") return indent + 1
  let end = indent
  while (end - indent < 9 && isDigit(line[end])) end++
  return end > indent && (line[end] === "." || line[end] === ")") ? end + 1 : -1
}

/** A list: its items, each item's lines (dedented) parsed again as blocks one
 * level deeper. A line indented at least two past the marker (or at the item's
 * text) belongs to the item, so a nested list or a second paragraph goes in it. */
function parseList(lines: string[], i: number, depth: number, out: Block[]): number {
  const head = markerOf(lines[i])!
  const items: string[][] = []
  const nums: number[] = []
  let col = head.col
  let j = i
  while (j < lines.length) {
    const m = markerOf(lines[j])
    if (m && isSibling(m, head)) {
      items.push([m.text])
      nums.push(m.start)
      col = m.col
      j++
      continue
    }
    const next = continueItem(lines, j, head, col, items[items.length - 1])
    if (next === j) break
    j = next
  }
  out.push({ t: "list", ordered: head.ordered, nums, items: items.map((it) => parseBlocks(it, depth + 1)) })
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
  const lazy = !isBlank(item[item.length - 1]) && markerOf(line) === null && fenceOf(line) === null &&
    headingOf(line) === null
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
  if (b.t === "code") return renderCode(b.info, b.text, key)
  if (b.t === "p") return <p key={key}>{withBreaks(b.lines)}</p>
  if (b.t === "h") return renderHeading(b.level, b.text, key)
  if (!b.ordered) return <ul key={key}>{b.items.map((it, i) => <li key={i}>{renderBlocks(it)}</li>)}</ul>
  // each item keeps the number written for it (`1.` then `5.` reads 1 and 5)
  return <ol key={key}>{b.items.map((it, i) => <li key={i} value={b.nums[i]}>{renderBlocks(it)}</li>)}</ol>
}

/** A code block with its info string (```` ```sh ````) shown as its first line. */
function renderCode(info: string, text: string, key: number): ReactNode {
  return (
    <pre key={key}>
      {info && <span className="md__info">{info}{"\n"}</span>}
      <code>{text}</code>
    </pre>
  )
}

/** A heading inside the ask card, below the page's own `h1` and the card's captions:
 * `#` is an `h3`, `##` an `h4`, `###` an `h5`, deeper ones `h6`; the written level stays
 * in the class, so the card's sizes follow it. Its text is inline Markdown. */
function renderHeading(level: number, text: string, key: number): ReactNode {
  const className = `md__h md__h${level}`
  const body = inline(text, false)
  if (level === 1) return <h3 key={key} className={className}>{body}</h3>
  if (level === 2) return <h4 key={key} className={className}>{body}</h4>
  if (level === 3) return <h5 key={key} className={className}>{body}</h5>
  return <h6 key={key} className={className}>{body}</h6>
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

/** A backslash before a character that would otherwise be markup here (a
 * backslash, backtick, `*`, `[`, `]` or `!`) makes it plain; every other
 * backslash stays, so `C:\_tmp` keeps its own. */
function escaped(sc: Scan): boolean {
  const ch = sc.s[sc.i + 1]
  if (ch === undefined || !"\\`*[]!".includes(ch)) return false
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

/** Just past the code span whose opening run starts at j, or just past that run
 * when it has no closing run (then the run is plain text). */
function pastCode(sc: Scan, j: number): number {
  const k = runLength(sc.s, j)
  const close = sc.noRun.has(k) ? -1 : findRun(sc.s, j + k, k)
  if (close >= 0) return close + k
  sc.noRun.add(k)
  return j + k
}

/** `code`: its content verbatim, nothing inside it is markup. */
function codeSpan(sc: Scan): boolean {
  const k = runLength(sc.s, sc.i)
  const end = pastCode(sc, sc.i)
  if (end === sc.i + k) {
    sc.text += sc.s.slice(sc.i, end)
    sc.i = end
    return true
  }
  let body = sc.s.slice(sc.i + k, end - k)
  if (body.length > 2 && body.startsWith(" ") && body.endsWith(" ") && body.trim() !== "") body = body.slice(1, -1)
  emit(sc, <code key={sc.out.length}>{body}</code>)
  sc.i = end
  return true
}

const SPACE = /\s/u
const PUNCT = /[\p{P}\p{S}]/u

/** CommonMark's left-flanking delimiter run, by the characters just before and
 * after it (undefined: the line's start or end, which counts as white space):
 * not followed by white space, and not followed by punctuation unless preceded
 * by white space or punctuation. Right-flanking is its mirror image. */
function leftFlanking(before: string | undefined, after: string | undefined): boolean {
  if (after === undefined || SPACE.test(after)) return false
  return !PUNCT.test(after) || before === undefined || SPACE.test(before) || PUNCT.test(before)
}

/** The whole character (code point) starting at `at`, or undefined past the end. */
function charAt(s: string, at: number): string | undefined {
  const cp = s.codePointAt(at)
  return cp === undefined ? undefined : String.fromCodePoint(cp)
}

/** The whole character (code point) ending just before `at`, or undefined at the
 * start: a surrogate pair (an emoji) is read as one character, not its low half. */
function charBefore(s: string, at: number): string | undefined {
  const pair = at >= 2 ? s.codePointAt(at - 2) : undefined
  return pair !== undefined && pair > 0xffff ? String.fromCodePoint(pair) : s[at - 1]
}

/** Whether the `**` at `j` may open bold (left-flanking) or close it (right-flanking). */
const opens = (s: string, j: number) => leftFlanking(charBefore(s, j), charAt(s, j + 2))
const closes = (s: string, j: number) => leftFlanking(charAt(s, j + 2), charBefore(s, j))

/** The closing `**` at or after `from`, skipping code spans and escapes, or -1.
 * Only a right-flanking `**` closes, as in CommonMark. */
function boldEnd(sc: Scan, from: number): number {
  let j = from
  while (j < sc.s.length - 1) {
    const c = sc.s[j]
    if (c === "*" && sc.s[j + 1] === "*" && closes(sc.s, j)) return j
    j = c === "\\" ? j + 2 : c === "`" ? pastCode(sc, j) : j + 1
  }
  return -1
}

/** **bold**: its content parsed again for code and links, not for bold. A `**`
 * inside a code span does not close it. Only a left-flanking `**` opens, so
 * `rm logs/** but keep data/**` and `2 ** 10` stay text. */
function bold(sc: Scan): boolean {
  if (!opens(sc.s, sc.i)) return false
  const close = sc.noBold ? -1 : boldEnd(sc, sc.i + 2)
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


/** [label](target) and ![alt](src), with `open` at the `[`. A link becomes an
 * anchor only for a safe target (safeHref). A refused link and every image show
 * their whole source as text, so no target is hidden from the reader. A label
 * holding a `[` is no link: a linked image stays its source. */
function link(sc: Scan, open: number): boolean {
  const close = nearest(sc, "]", open + 1)
  if (close < 0 || close - open > MAX_LABEL || sc.s[close + 1] !== "(") return false
  const label = sc.s.slice(open + 1, close)
  if (label.includes("[")) return false
  const paren = targetEnd(sc, close)
  if (paren < 0) return false
  const href = open === sc.i ? safeHref(sc.s.slice(close + 2, paren).trim()) : null
  if (href) emit(sc, anchor(label, href, sc.out.length))
  else sc.text += sc.s.slice(sc.i, paren + 1)
  sc.i = paren + 1
  return true
}

/** The server's set of control, invisible and direction characters, range for
 * range: `natsbus._CARD_CONTROL` in mcp/src/choirbus/natsbus.py.
 * A change to one is a change to both (markdown.test.tsx compares them). */
export const CARD_CONTROL = String.raw`\u0000-\u001f\u007f-\u009f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\ufff9-\ufffb\ud800-\udfff\u{e0000}-\u{e007f}`

/** Invisible and direction characters dropped from a label, so it cannot turn
 * the target printed beside it around: the server's set (CARD_CONTROL) and the
 * other format characters, fillers and selectors (combining grapheme joiner,
 * Hangul fillers, Khmer inherent vowels, Mongolian variation selectors, the rest
 * of U+2060-206F, variation selectors, musical format characters, and the
 * variation selectors supplement with the rest of the tag plane to U+E0FFF). */
const INVISIBLE = new RegExp(`[${CARD_CONTROL}` +
  String.raw`\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2060-\u206f\u3164\ufe00-\ufe0f\uffa0\u{1d173}-\u{1d17a}\u{e0080}-\u{e0fff}]`, "gu")

/** The anchor always shows where it goes: the label, then the full target in
 * parentheses; an empty label is the target itself. Label and target are each
 * isolated from the text around them (markdown.css), and the target is the
 * anchor's title too. */
function anchor(label: string, href: string, key: number): ReactNode {
  const shown = label.replace(INVISIBLE, "").trim()
  return (
    <Fragment key={key}>
      <a href={href} title={href} rel="noopener noreferrer" target="_blank" className="md__label">{shown || href}</a>
      {shown && <span className="md__target"> (<span className="md__url">{href}</span>)</span>}
    </Fragment>
  )
}
