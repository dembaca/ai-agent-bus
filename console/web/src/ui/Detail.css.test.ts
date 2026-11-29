import { describe, expect, it } from "vitest"
import { sourceText } from "../sourceText"

const css = sourceText("ui/Detail.css")
const tsx = sourceText("ui/Detail.tsx")

describe("the drawer on a narrow window (#367)", () => {
  const app = sourceText("app.css")
  const bar = sourceText("ui/TopBar.tsx")

  it("starts under the top bar as tall as it is, two rows included", () => {
    expect(app).toMatch(/\.drawer\s*\{[^}]*top:\s*var\(--topbar-now,\s*var\(--topbar-h\)\)/)
    expect(bar).toMatch(/setProperty\("--topbar-now"/)
  })

  it("spans the window from edge to edge with its gutter, not 100vw past the scroll bar", () => {
    const narrow = /@media \(max-width: 799px\)\s*\{([^@]*)\}/.exec(app)?.[1] ?? ""
    const rule = /\.drawer\s*\{([^}]*)\}/.exec(narrow)?.[1] ?? ""
    expect(rule).toMatch(/left:\s*0;[^}]*width:\s*auto;/)
    expect(rule).toMatch(/padding:\s*14px 16px 24px/)
    expect(rule).not.toContain("100vw")
  })
})

describe("the agent drawer's task table at 390 px (#283)", () => {
  it("scrolls inside its container, not the page", () => {
    expect(css).toMatch(/\.detail__rows-wrap\s*\{[^}]*overflow-x:\s*auto/)
    expect(tsx).toMatch(/<div className="detail__rows-wrap">\s*<table className="detail__rows">/)
  })
})
