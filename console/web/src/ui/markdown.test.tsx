import { describe, expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { mockApi } from "../api/mock"
import type { Ask } from "../api/types"
import { Detail } from "./Detail"
import { Markdown, MarkdownInline, safeHref } from "./markdown"

// #519: an ask's Markdown in the console, rendered inert.

const md = (text: string) => renderToStaticMarkup(<Markdown text={text} />)
const one = (text: string) => renderToStaticMarkup(<MarkdownInline text={text} />)

describe("the ask's Markdown (#519)", () => {
  it("renders a list, bold, inline code and an https link", () => {
    const html = md("Plan:\n- **merge** `PR 118`\n- read [the PR](https://github.com/o/r/pull/118)")
    expect(html).toBe(
      '<div class="md"><p>Plan:</p><ul><li><p><strong>merge</strong> <code>PR 118</code></p></li>' +
      '<li><p>read <a href="https://github.com/o/r/pull/118" rel="noopener noreferrer" target="_blank">the PR</a></p></li></ul></div>')
  })

  it("keeps the ask's line breaks inside a paragraph", () => {
    expect(md("one\ntwo\n\nthree")).toBe("<div class=\"md\"><p>one<br/>two</p><p>three</p></div>")
  })

  it("leaves HTML and a javascript: link inert: escaped text, no anchor, no script", () => {
    const html = md('<script>alert(1)</script>\n<img src=x onerror="alert(1)">\n[click](javascript:alert(1))')
    expect(html).not.toMatch(/<script|<img|<a /)
    expect(html).toContain("&lt;script&gt;alert(1)&lt;/script&gt;")
    expect(html).toContain("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;")
    expect(html).toContain("<br/>click</p>")
    expect(html).not.toContain("javascript:")
  })

  it("makes no anchor of an https link with userinfo or white space in it", () => {
    for (const target of ["https://good.example@evil.example/x", "https://user:pw@evil.example",
      "https://evil.example\\@good.example", "https://a.example/x\ty", "https://‮evil.example"]) {
      expect(safeHref(target)).toBeNull()
    }
    expect(md("[x](https://good.example@evil.example/)")).toBe('<div class="md"><p>x</p></div>')
    // a newline in the target: the link syntax breaks, no anchor either
    expect(md("[x](https://good.example\n/path)")).not.toContain("<a ")
    expect(safeHref("https://medium.example/@someone")).toBe("https://medium.example/@someone")
  })

  it("shows http:, data:, protocol-relative and relative links as their label", () => {
    for (const target of ["http://example.org", "data:text/html,<b>x</b>", "//evil.example/x", "/v1/asks",
      "HTTPS://example.org", "https://", "https:///x"]) {
      expect(safeHref(target)).toBeNull()
      expect(md(`[label](${target})`)).not.toContain("<a ")
    }
  })

  it("never loads an image: its alt text stands in its place, plain", () => {
    const html = md("see ![the chart](https://example.org/x.png) here")
    expect(html).toBe('<div class="md"><p>see the chart here</p></div>')
  })

  it("nests lists, ordered and unordered", () => {
    const html = md("1. first\n   - a\n   - b\n2. second\n  1. inner\n\n3. third")
    expect(html).toBe(
      '<div class="md"><ol><li><p>first</p><ul><li><p>a</p></li><li><p>b</p></li></ul></li>' +
      "<li><p>second</p><ol><li><p>inner</p></li></ol></li><li><p>third</p></li></ol></div>")
    expect(md("3. three\n4. four")).toContain('<ol start="3">')
  })

  it("keeps a fenced code block whole and verbatim, <b> and ** included", () => {
    const code = "  <b>keep</b> **this**\n\n- not a list\n[x](https://a.example)"
    const html = md("Run:\n```sh\n" + code + "\n```\nafter")
    expect(html).toBe(
      '<div class="md"><p>Run:</p><pre><code>' +
      "  &lt;b&gt;keep&lt;/b&gt; **this**\n\n- not a list\n[x](https://a.example)" +
      "</code></pre><p>after</p></div>")
  })

  it("keeps markup out of inline code and honours backslash escapes", () => {
    expect(one("`**x** <i>`")).toBe("<code>**x** &lt;i&gt;</code>")
    expect(one("\\*\\*not bold\\*\\*")).toBe("**not bold**")
    expect(one("**open `a` and [l](https://a.example)**")).toBe(
      '<strong>open <code>a</code> and <a href="https://a.example" rel="noopener noreferrer" target="_blank">l</a></strong>')
  })

  it("leaves unclosed markup as text", () => {
    expect(one("**half `tick [label](")).toBe("**half `tick [label](")
  })

  it("stays fast on long hostile input", () => {
    const hostile = "[".repeat(20_000) + "](" + "`".repeat(5_000) + "*".repeat(20_001) + "- ".repeat(20_000)
    const nested = Array.from({ length: 2_000 }, (_, i) => " ".repeat(i * 2) + "- x").join("\n")
    const t0 = performance.now()
    md(hostile)
    md(nested)
    one(hostile)
    expect(performance.now() - t0).toBeLessThan(2_000)
  })
})

describe("the detail view's ask need (#519)", () => {
  const ask: Ask = {
    id: "a1", by: "agent-x", displayName: "x", home: "dev", kind: "approval", human: "dion",
    need: "Merge **PR 118** `now`? <img src=x onerror=alert(1)> [docs](javascript:alert(1))",
    at: Date.now() - 60_000, end: "open", forMe: true, mayAnswer: true,
    agentGone: false, threadId: "a1", answers: [], chosen: null,
  }

  it("renders the need inline and inert, in one line", () => {
    const html = renderToStaticMarkup(
      <Detail api={mockApi()} card={null} ask={ask} asks={[ask]} onClose={() => {}} onFail={() => {}} />)
    const block = html.slice(html.indexOf('aria-label="The ask"'))
    expect(block).toContain('<strong class="detail__ask-need">Merge <strong>PR 118</strong> <code>now</code>? ' +
      "&lt;img src=x onerror=alert(1)&gt; docs</strong>")
    expect(block).not.toMatch(/<img|<p>|<a /)
  })
})
