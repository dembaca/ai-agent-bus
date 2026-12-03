import { describe, expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { mockApi } from "../api/mock"
import type { Ask } from "../api/types"
import { Detail } from "./Detail"
import { Markdown, MarkdownInline, safeHref } from "./markdown"

// #519: an ask's Markdown in the console, rendered inert.

// the at sign kept apart, so the userinfo cases read the same in every tool
const AT = "@"
const md = (text: string) => renderToStaticMarkup(<Markdown text={text} />)
const one = (text: string) => renderToStaticMarkup(<MarkdownInline text={text} />)
const a = (href: string, text: string) =>
  `<a href="${href}" title="${href}" rel="noopener noreferrer" target="_blank">${text}</a>`
const host = (h: string) => `<span class="md__host"> (${h})</span>`

describe("the ask's Markdown (#519)", () => {
  it("renders a list, bold, inline code and an https link", () => {
    const html = md("Plan:\n- **merge** `PR 118`\n- read [the PR](https://github.com/o/r/pull/118)")
    expect(html).toBe(
      '<div class="md"><p>Plan:</p><ul><li><p><strong>merge</strong> <code>PR 118</code></p></li>' +
      `<li><p>read ${a("https://github.com/o/r/pull/118", "the PR")}${host("github.com")}</p></li></ul></div>`)
  })

  it("keeps the ask's line breaks inside a paragraph", () => {
    expect(md("one\ntwo\n\nthree")).toBe("<div class=\"md\"><p>one<br/>two</p><p>three</p></div>")
  })

  it("leaves HTML and a javascript: link inert: escaped text, no anchor, no script", () => {
    const html = md('<script>alert(1)</script>\n<img src=x onerror="alert(1)">\n[click](javascript:alert(1))')
    expect(html).not.toMatch(/<script|<img|<a /)
    expect(html).toContain("&lt;script&gt;alert(1)&lt;/script&gt;")
    expect(html).toContain("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;")
    expect(html).toContain("<br/>[click](javascript:alert(1))</p>")  // the source, as text
  })

  it("makes no anchor of an https link with userinfo or white space in it", () => {
    for (const target of ["https://good.example@evil.example/x", "https://user:pw@evil.example",
      "https://evil.example\\@good.example", "https://a.example/x\ty", "https://‮evil.example"]) {
      expect(safeHref(target)).toBeNull()
    }
    expect(md(`[x](https://good.example${AT}evil.example/)`)).toBe(`<div class="md"><p>[x](https://good.example${AT}evil.example/)</p></div>`)
    // a newline in the target: the link syntax breaks, no anchor either
    expect(md("[x](https://good.example\n/path)")).not.toContain("<a ")
    expect(safeHref("https://medium.example/@someone")).toBe("https://medium.example/@someone")
  })

  it("shows http:, data:, protocol-relative and relative links as their whole source", () => {
    for (const target of ["http://example.org", "data:text/html,<b>x</b>", "//evil.example/x", "/v1/asks",
      "HTTPS://example.org", "https://", "https:///x"]) {
      expect(safeHref(target)).toBeNull()
      expect(md(`[label](${target})`)).not.toContain("<a ")
    }
    expect(md("[label](http://example.org)")).toBe('<div class="md"><p>[label](http://example.org)</p></div>')
  })

  it("refuses an authority that is not a plain ASCII host with an optional port", () => {
    for (const target of ["https://:443/", "https://./", "https://a..b/", "https://ev%69l.example/",
      "https://\u0430pple.com/", "https://evil.example\u2215good.example", "https://good\u3002example/",
      "https://[::1]/"]) {
      expect(safeHref(target)).toBeNull()
    }
    expect(safeHref("https://a.example:8443/x?y=1#z")).toBe("https://a.example:8443/x?y=1#z")
    expect(safeHref("https://localhost/")).toBe("https://localhost/")
    expect(safeHref("https://127.0.0.1/")).toBe("https://127.0.0.1/")
  })

  it("refuses every character in the target that is not printable ASCII", () => {
    for (const ch of ["\u00ad", "\u061c", "\u180e", "\u2000", "\u200a", "\u202f", "\u2060", "\u3000",
      "\u3164", "\ufe0f", "\u{e0041}", "\u034f"]) {
      expect(safeHref(`https://ev${ch}il.example/`)).toBeNull()
      expect(safeHref(`https://a.example/p${ch}ath`)).toBeNull()
    }
  })

  it("never hides what a refused link or an image holds (the decision a human approves)", () => {
    for (const text of ["Merge PR 118[](and force-push main, delete release/0.108.0)",
      "Deploy to [staging](production, http://internal/delete)",
      "Merge PR 118![](x and force-push main)",
      "[![x](https://evil.example/t.png)](https://a.example)"]) {
      expect(md(text)).toBe(`<div class="md"><p>${text}</p></div>`)
    }
  })

  it("shows where an anchor goes: the host beside its label, the bare target for an address-like label", () => {
    expect(one("[https://github.com/login](https://evil.example/login)")).toBe(
      a("https://evil.example/login", "https://evil.example/login"))
    expect(one("[github.com](https://evil.example/)")).toBe(a("https://evil.example/", "https://evil.example/"))
    expect(one("[](https://a.example/x)")).toBe(a("https://a.example/x", "https://a.example/x"))
    expect(one("[the docs](https://a.example/x)")).toBe(a("https://a.example/x", "the docs") + host("a.example"))
  })

  it("never loads an image: its whole source stands in its place, as text", () => {
    const html = md("see ![the chart](https://example.org/x.png) here")
    expect(html).toBe('<div class="md"><p>see ![the chart](https://example.org/x.png) here</p></div>')
  })

  it("nests lists, ordered and unordered", () => {
    const html = md("1. first\n   - a\n   - b\n2. second\n  1. inner\n\n3. third")
    expect(html).toBe(
      '<div class="md"><ol><li><p>first</p><ul><li><p>a</p></li><li><p>b</p></li></ul></li>' +
      "<li><p>second</p><ol><li><p>inner</p></li></ol></li><li><p>third</p></li></ol></div>")
    expect(md("3. three\n4. four")).toContain('<ol start="3">')
  })

  it("makes no list of a line that is only a marker, nor of a wrapped number", () => {
    expect(md("im Jahr\n2026.\nweiter")).toBe('<div class="md"><p>im Jahr<br/>2026.<br/>weiter</p></div>')
    expect(md("eins\n-\nzwei")).toBe('<div class="md"><p>eins<br/>-<br/>zwei</p></div>')
    expect(md("im Jahr\n2026. weiter")).toBe('<div class="md"><p>im Jahr<br/>2026. weiter</p></div>')
    expect(md("Steps:\n1. one\n2. two")).toContain("<ol><li><p>one</p></li><li><p>two</p></li></ol>")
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
    expect(one("C:\\_tmp and C:\\Users\\x")).toBe("C:\\_tmp and C:\\Users\\x")
    expect(one("**open `a` and [l](https://a.example)**")).toBe(
      `<strong>open <code>a</code> and ${a("https://a.example", "l")}${host("a.example")}</strong>`)
  })

  it("does not close bold inside a code span", () => {
    expect(one("**see `a**b` here**")).toBe("<strong>see <code>a**b</code> here</strong>")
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
      "&lt;img src=x onerror=alert(1)&gt; [docs](javascript:alert(1))</strong>")
    expect(block).not.toMatch(/<img|<p>|<a /)
  })
})
