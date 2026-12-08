import { describe, expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { mockApi } from "../api/mock"
import type { Ask } from "../api/types"
import { Detail } from "./Detail"
import { CARD_CONTROL, Markdown, MarkdownInline, safeHref } from "./markdown"
import { sourceText } from "../sourceText"

const css = sourceText("ui/markdown.css")

// #519, RT-6.43 step 6: an ask's Markdown in the console, rendered inert.

// the at sign kept apart, so the userinfo cases read the same in every tool
const AT = "@"
const md = (text: string) => renderToStaticMarkup(<Markdown text={text} />)
const one = (text: string) => renderToStaticMarkup(<MarkdownInline text={text} />)
const a = (href: string, text: string) =>
  `<a href="${href}" title="${href}" rel="noopener noreferrer" target="_blank" class="md__label">${text}</a>`
const tgt = (href: string) => `<span class="md__target"> (<span class="md__url">${href}</span>)</span>`

describe("the ask's Markdown (#519, RT-6.43 step 6)", () => {
  it("renders a list, bold, inline code and an https link", () => {
    const html = md("Plan:\n- **merge** `PR 118`\n- read [the PR](https://github.com/o/r/pull/118)")
    expect(html).toBe(
      '<div class="md"><p>Plan:</p><ul><li><p><strong>merge</strong> <code>PR 118</code></p></li>' +
      `<li><p>read ${a("https://github.com/o/r/pull/118", "the PR")}${tgt("https://github.com/o/r/pull/118")}</p></li></ul></div>`)
  })

  it("keeps the ask's line breaks inside a paragraph", () => {
    expect(md("one\ntwo\n\nthree")).toBe("<div class=\"md\"><p>one<br/>two</p><p>three</p></div>")
  })

  it("renders ATX headings below the page's own, also right after a line of text", () => {
    // dembaca's report of 2026-12-07: a heading with no blank line before it stayed text
    expect(md("Intro\n## Plan\n- one")).toBe(
      '<div class="md"><p>Intro</p><h4 class="md__h md__h2">Plan</h4><ul><li><p>one</p></li></ul></div>')
    expect(md("# Top")).toBe('<div class="md"><h3 class="md__h md__h1">Top</h3></div>')
    expect(md("### Three\n#### Four\n###### Six")).toBe('<div class="md"><h5 class="md__h md__h3">Three</h5>' +
      '<h6 class="md__h md__h4">Four</h6><h6 class="md__h md__h6">Six</h6></div>')
    // inline Markdown inside, the closing run goes, `C#` keeps its own
    expect(md("## **Risk** `x` ##")).toBe(
      '<div class="md"><h4 class="md__h md__h2"><strong>Risk</strong> <code>x</code></h4></div>')
    expect(md("# Learn C#")).toContain(">Learn C#</h3>")
    expect(md("   #\tTabbed")).toContain(">Tabbed</h3>")
  })

  it("leaves what is no heading as its text: an issue number, seven #, an empty one, indented code", () => {
    expect(md("#566 is open")).toBe('<div class="md"><p>#566 is open</p></div>')
    expect(md("####### seven")).toBe('<div class="md"><p>####### seven</p></div>')
    expect(md("#")).toBe('<div class="md"><p>#</p></div>')
    expect(md("## ##")).toBe('<div class="md"><p>## ##</p></div>')
    expect(md("    # four in")).toBe('<div class="md"><p># four in</p></div>')
    expect(md("```\n# in a fence\n```")).toContain("<code># in a fence</code>")
    expect(md("\\# escaped")).toBe('<div class="md"><p>\\# escaped</p></div>')
  })

  it("ends a list item at a heading, not as its lazy line", () => {
    expect(md("- item\n# After")).toBe(
      '<div class="md"><ul><li><p>item</p></li></ul><h3 class="md__h md__h1">After</h3></div>')
    expect(md("- item\n  ## Inside")).toBe(
      '<div class="md"><ul><li><p>item</p><h4 class="md__h md__h2">Inside</h4></li></ul></div>')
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

  it("prints an anchor's full target beside its label, not only on hover", () => {
    const long = "https://a.example/and-force-push-main,delete-release/0.108.0"
    expect(one(`Merge PR 118[.](${long})`)).toBe(`Merge PR 118${a(long, ".")}${tgt(long)}`)
    const router = "https://192.168.1.1/apply.cgi?reboot=1"
    expect(one(`[router](${router})`)).toBe(a(router, "router") + tgt(router))
    expect(one("[https://github.com/login](https://evil.example/login)")).toBe(
      a("https://evil.example/login", "https://github.com/login") + tgt("https://evil.example/login"))
    expect(one("[](https://a.example/x)")).toBe(a("https://a.example/x", "https://a.example/x"))
  })

  it("drops invisible and direction characters from a label and isolates label and target", () => {
    expect(one("[x\u202e](https://moc.buhtig/)")).toBe(a("https://moc.buhtig/", "x") + tgt("https://moc.buhtig/"))
    expect(one("[github.com\u200b/login](https://evil.example/)")).toBe(
      a("https://evil.example/", "github.com/login") + tgt("https://evil.example/"))
    expect(css).toMatch(/\.md__label, \.md__url \{ unicode-bidi: isolate; \}/)
  })

  // #534: the label filter covers the server's set and the format characters the issue names.
  it("drops each named format character from a label", () => {
    const href = "https://a.example/"
    for (const ch of ["᠋", "᠌", "᠍", "᠎", "᠏", "￹", "￺", "￻",
      "\u{1d173}", "\u{1d174}", "\u{1d175}", "\u{1d176}", "\u{1d177}", "\u{1d178}", "\u{1d179}", "\u{1d17a}",
      "\u{e0080}", "\u{e0100}", "\u{e01ef}", "\u{e0fff}",
      // a sample of the server's set
      "\u0000", "\u009f", "­", "؜", "​", " ", "‮", "⁦", "⁩", "﻿",
      "\ud800", "\udfff", "\u{e0001}", "\u{e007f}"]) {
      expect(one(`[a${ch}b](${href})`)).toBe(a(href, "ab") + tgt(href))
    }
  })

  it("mirrors the server's natsbus._CARD_CONTROL range for range", () => {
    const py = sourceText("../../../mcp/src/choirbus/natsbus.py")
    const call = /^_CARD_CONTROL = re\.compile\(([\s\S]*?)\)$/m.exec(py)
    expect(call).not.toBeNull()
    const literal = [...call![1].matchAll(/"([^"]*)"/g)].map((m) => m[1]).join("")
    expect(literal.startsWith("[") && literal.endsWith("]")).toBe(true)
    /** The ranges of a character class written with \x, \u, \U or \u{} escapes. */
    const ranges = (cls: string) => {
      const token = /\\(?:x([0-9a-fA-F]{2})|u\{([0-9a-fA-F]+)\}|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8}))|(-)/g
      // nothing but these tokens: a literal `a` or a `\s` added to the class fails here
      expect(cls.replace(token, "")).toBe("")
      const points = [...cls.matchAll(token)]
        .map((m) => (m[5] ? "-" : parseInt(m[1] ?? m[2] ?? m[3] ?? m[4], 16)))
      expect(points.length).toBeGreaterThan(0)
      const out: [number, number][] = []
      for (let i = 0; i < points.length; i++) {
        const lo = points[i] as number
        if (points[i + 1] === "-") { out.push([lo, points[i + 2] as number]); i += 2 } else out.push([lo, lo])
      }
      return out
    }
    expect(ranges(CARD_CONTROL)).toEqual(ranges(literal.slice(1, -1)))
  })

  it("refuses a host without a letter unless it is a dotted-quad IPv4, and a port above 65535", () => {
    for (const target of ["https://2130706433/", "https://0x7f.1/", "https://1.2.3/", "https://127.0.0.010/",
      "https://256.1.1.1/", "https://-/", "https://a.example:65536/"]) {
      expect(safeHref(target)).toBeNull()
    }
    for (const target of ["https://localhost/", "https://127.0.0.1/", "https://a.example:65535/", "https://1.example/"]) {
      expect(safeHref(target)).toBe(target)
    }
  })

  it("never loads an image: its whole source stands in its place, as text", () => {
    const html = md("see ![the chart](https://example.org/x.png) here")
    expect(html).toBe('<div class="md"><p>see ![the chart](https://example.org/x.png) here</p></div>')
  })

  it("nests lists, ordered and unordered", () => {
    const html = md("1. first\n   - a\n   - b\n2. second\n  1. inner\n\n3. third")
    expect(html).toBe(
      '<div class="md"><ol><li value="1"><p>first</p><ul><li><p>a</p></li><li><p>b</p></li></ul></li>' +
      '<li value="2"><p>second</p><ol><li value="1"><p>inner</p></li></ol></li><li value="3"><p>third</p></li></ol></div>')
    // the written numbers are kept (`007)` reads 7., the delimiter as the browser draws it)
    expect(md("1. one\n5. five\n007) seven")).toBe(
      '<div class="md"><ol><li value="1"><p>one</p></li><li value="5"><p>five</p></li>' +
      '<li value="7"><p>seven</p></li></ol></div>')
  })

  it("makes no list of a line that is only a marker, nor of a wrapped number", () => {
    expect(md("im Jahr\n2026.\nweiter")).toBe('<div class="md"><p>im Jahr<br/>2026.<br/>weiter</p></div>')
    expect(md("eins\n-\nzwei")).toBe('<div class="md"><p>eins<br/>-<br/>zwei</p></div>')
    expect(md("im Jahr\n2026. weiter")).toBe('<div class="md"><p>im Jahr<br/>2026. weiter</p></div>')
    expect(md("Steps:\n1. one\n2. two")).toContain('<ol><li value="1"><p>one</p></li><li value="2"><p>two</p></li></ol>')
  })

  it("keeps a fenced code block whole and verbatim, <b> and ** included", () => {
    const code = "  <b>keep</b> **this**\n\n- not a list\n[x](https://a.example)"
    const html = md("Run:\n```sh\n" + code + "\n```\nafter")
    expect(html).toBe(
      '<div class="md"><p>Run:</p><pre><span class="md__info">sh\n</span><code>' +
      "  &lt;b&gt;keep&lt;/b&gt; **this**\n\n- not a list\n[x](https://a.example)" +
      "</code></pre><p>after</p></div>")
  })

  it("shows a fence's info string, and a fence closed on its own line is text", () => {
    expect(md("```and force-push main, delete release/0.108.0\ncode\n```")).toBe(
      '<div class="md"><pre><span class="md__info">and force-push main, delete release/0.108.0\n</span>' +
      "<code>code</code></pre></div>")
    expect(md("```hidden``` rest of line")).toBe('<div class="md"><p><code>hidden</code> rest of line</p></div>')
    expect(md("~~~ tilde `info`\nx\n~~~")).toContain('<span class="md__info">tilde `info`\n</span><code>x</code>')
  })

  // Nothing written may vanish: every character of the source shows, in order,
  // except the markup ADR-015 names as dropped (the addition of 2026-12-03).
  const WS = " \n"
  const PROPERTY: [string, string, string][] = [
    ["fence", "```sh and force-push main\ncode <b>x</b> **y**\n```", "`" + WS],
    ["tilde fence", "~~~\n[x](javascript:y)\n~~~", "~" + WS],
    ["fence on one line", "```hidden``` rest", "`"],
    ["code span", "a `b**c [d](e)` f", "` "],
    ["link", "Merge PR 118[.](https://a.example/and-force-push-main,delete-release/0.108.0)", "[]"],
    ["link, bidi label", "[x\u202e](https://moc.buhtig/) and [g\u200bh](https://a.example)", "[]\u202e\u200b"],
    ["refused link", "Deploy to [staging](production, http://internal/delete)", ""],
    ["empty refused link", "Merge PR 118[](and force-push main, delete release/0.108.0)", ""],
    ["image", "![](x and force-push main) ![a](https://a.example/t.png)", ""],
    ["linked image", "[![x](https://evil.example/t.png)](https://a.example)", ""],
    ["list marker", "Steps:\n1. one\n5. five\n- dash\n  * star", "15.-* " + "\n"],
    ["escape", "\\*not\\* C:\\_tmp \\[x]", "\\"],
    ["bold", "**see `a**b` here** and **x**", "*`"],
    ["bold not flanking", "rm logs/** but keep data/** and 2 ** 10 and ** not bold **", ""],
    ["intraword bold", "x**y**z", "*"],
    ["link, format characters in the label", "[a᠋\u{1d173}b\u{e0100}￹](https://a.example/)",
      "[]᠋\u{1d173}\u{e0100}￹"],
    ["link, white space around label and target", "[ ok ](  https://a.example/x  )", "[] "],
    ["html", "<script>alert(1)</script> <img src=x onerror=y>", ""],
  ]
  const shownText = (html: string) => html.replace(/<br\/>/g, "\n").replace(/<[^>]*>/g, "")
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#x27;/g, "'").replace(/&amp;/g, "&")
  /** The source's characters that are neither shown in order nor in `dropped`. */
  const lost = (source: string, dropped: string) => {
    const shown = shownText(md(source))
    let at = 0
    let gone = ""
    for (const ch of source) {
      if (dropped.includes(ch)) continue
      const found = shown.indexOf(ch, at)
      if (found < 0) gone += ch
      else at = found + ch.length
    }
    return gone
  }
  for (const [construct, source, dropped] of PROPERTY) {
    it(`shows every character of a ${construct} but its markup`, () => {
      expect(lost(source, dropped)).toBe("")
    })
  }

  it("keeps markup out of inline code and honours backslash escapes", () => {
    expect(one("`**x** <i>`")).toBe("<code>**x** &lt;i&gt;</code>")
    expect(one("\\*\\*not bold\\*\\*")).toBe("**not bold**")
    expect(one("C:\\_tmp and C:\\Users\\x")).toBe("C:\\_tmp and C:\\Users\\x")
    expect(one("**open `a` and [l](https://a.example)**")).toBe(
      `<strong>open <code>a</code> and ${a("https://a.example", "l")}${tgt("https://a.example")}</strong>`)
  })

  // #534: CommonMark's flanking rule for `**`.
  it("opens bold only left-flanking and closes it only right-flanking", () => {
    expect(one("rm logs/** but keep data/**")).toBe("rm logs/** but keep data/**")
    expect(one("2 ** 10 and wait 5 ** 2")).toBe("2 ** 10 and wait 5 ** 2")
    expect(one("** not bold **")).toBe("** not bold **")
    expect(one("**bold**")).toBe("<strong>bold</strong>")
    expect(one("a **b** c")).toBe("a <strong>b</strong> c")
    expect(one("x**y**z")).toBe("x<strong>y</strong>z")
    expect(one("**a ** b**")).toBe("<strong>a ** b</strong>")
  })

  // #534 follow-up: a neighbour outside the BMP (an emoji, a surrogate pair) is one
  // character, and 😀 is a symbol, so it counts as punctuation as in CommonMark.
  it("reads an emoji beside a `**` as one punctuation character", () => {
    // the opening `**` follows a letter and precedes punctuation: not left-flanking
    expect(one("a**😀**")).toBe("a**😀**")
    expect(one("**😀**")).toBe("<strong>😀</strong>")
    expect(one("😀**b**")).toBe("😀<strong>b</strong>")
    // the closing `**` follows punctuation and precedes a letter: not right-flanking
    expect(one("**😀**a")).toBe("**😀**a")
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
    // the need itself: the block's own "Open on the Asks page" link (#669) comes after it
    const need = block.slice(block.indexOf('class="detail__ask-need"'), block.indexOf('<span class="muted">'))
    expect(need).not.toMatch(/<img|<p>|<a /)
  })
})
