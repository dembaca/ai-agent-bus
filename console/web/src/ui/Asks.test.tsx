import { describe, expect, it, vi } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { mockApi } from "../api/mock"
import type { Ask } from "../api/types"
import { ANSWER_START, answeredText, answersOf, answerStep, AnswerView, askFoldKey, askGroup, askGroupFolded, askKey, Asks,
  canAnswer, choiceOf, groupAsks, holdKeyRepeat, NewBadge, REFUSED, sendAnswer, toggled, Unfolded, whyNotHere } from "./Asks"
import { DEFAULT_PREFS } from "../prefs"
import { AnswerRefused, type ConsoleApi } from "../api/types"
import { SignedOutError } from "../api/http"
import css from "./Asks.css?raw"
import { PostRow } from "./Detail"
import { ANSWER_DISABLED, ANSWER_IN_MATTERMOST, answerDisabled, overNats, ThreadDrawer } from "./ThreadDrawer"

const base: Ask = {
  id: "a1", by: "agent-x", displayName: "x", home: "dev", kind: "approval", human: "dion",
  need: "Ship it?", at: Date.now() - 60_000, end: "open", forMe: true, mayAnswer: true,
  agentGone: false, threadId: "a1", answers: [], chosen: null,
}

describe("Asks (#285)", () => {
  it("lists a row with chip, need, meta and a thread button, folded", () => {
    const html = renderToStaticMarkup(<Asks api={mockApi()} asks={[base]} onThread={() => {}} />)
    expect(html).toContain("for you")
    expect(html).toContain("Ship it?")
    expect(html).toContain('aria-expanded="false"')
    expect(html).toContain("Thread, n/a posts, 0 new")
    expect(html).not.toContain("Chat with agent")
  })

  it("draws the red count only for new posts", () => {
    expect(renderToStaticMarkup(<NewBadge n={0} />)).toBe("")
    expect(renderToStaticMarkup(<NewBadge n={3} />)).toContain(">3<")
  })

  it("disables the reply field and says why", () => {
    const html = renderToStaticMarkup(
      <ThreadDrawer api={mockApi()} ask={base} onClose={() => {}} onRead={() => {}} onFail={() => {}} />)
    expect(html).toContain("<textarea disabled")
    expect(html).toContain(ANSWER_DISABLED)
    expect(html).toContain("<button type=\"submit\" disabled")
  })

  const unfolded = (ask: Ask) =>
    renderToStaticMarkup(<Unfolded api={mockApi()} ask={ask} fresh={0} onThread={() => {}} />)
  const three = ["Ship it", "Hold until Monday", "Ask the owner"]

  it("answer 1: shows exactly the ask's own answers in order; an approval with none reads go / no-go", () => {
    expect(answersOf({ ...base, answers: ["Yes, merge", "Not now"] })).toEqual(["Yes, merge", "Not now"])
    expect(answersOf(base)).toEqual(["go", "no-go"])
    expect(answersOf({ ...base, kind: "question" })).toEqual([])  // never invented
    const html = unfolded({ ...base, kind: "question" })
    expect(html).not.toContain("<button type=\"button\" disabled")
    const ordered = unfolded({ ...base, answers: three })
    expect(ordered.indexOf("Ship it")).toBeLessThan(ordered.indexOf("Hold until Monday"))
    expect(ordered.indexOf("Hold until Monday")).toBeLessThan(ordered.indexOf("Ask the owner"))
  })

  it("answer 2: more than two answers get key caps A to D, exactly two stand side by side without letters", () => {
    const stack = unfolded({ ...base, answers: [...three, "Fourth way"] })
    expect(stack).toContain("asks__answers--stack")
    for (const key of ["A", "B", "C", "D"]) expect(stack).toContain(`>${key}</kbd>`)
    expect(stack).toContain("Fourth way")
    const side = unfolded({ ...base, answers: ["Yes", "No"] })
    expect(side).toContain("asks__answers--side")
    expect(side).not.toContain("<kbd")
    expect(unfolded(base)).not.toContain("<kbd")
  })

  const card = {
    context: "Two PRs touch the same file.\nMine is smaller.", recommendation: "Merge mine first.",
    where: "PR 118", decision: "Merge PR 118 into main",
  }

  it("answer 3: the card's Context, Recommendation and Where, each caption above its text; an empty one left out", () => {
    const html = unfolded({ ...base, ...card })
    const at = (s: string) => html.indexOf(s)
    expect(at(">Context<")).toBeLessThan(at("Two PRs touch the same file."))
    expect(at("Two PRs touch the same file.")).toBeLessThan(at(">Recommendation<"))
    expect(at(">Recommendation<")).toBeLessThan(at("Merge mine first."))
    expect(at("Merge mine first.")).toBeLessThan(at(">Where<"))
    expect(at(">Where<")).toBeLessThan(at("PR 118<"))
    expect(html).toContain("Two PRs touch the same file.<br/>Mine is smaller.")  // line breaks kept (#519)
    const some = unfolded({ ...base, ...card, recommendation: "", where: "  " })
    expect(some).toContain(">Context<")
    for (const caption of [">Recommendation<", ">Where<"]) expect(some).not.toContain(caption)
    for (const caption of [">Context<", ">Recommendation<", ">Where<"]) expect(unfolded(base)).not.toContain(caption)
  })

  it("\"Chat with agent\" comes last, below the card at its left edge (dembaca, 2026-12-07)", () => {
    const html = unfolded({ ...base, context: "Some context" })
    expect(html.indexOf("Chat with agent")).toBeGreaterThan(html.indexOf('aria-label="Answer"'))
    expect(html.indexOf("Chat with agent")).toBeGreaterThan(html.indexOf("Some context"))
    expect(css).toMatch(/\.asks__unfolded \{[^}]*flex-direction: column;[^}]*align-items: flex-start/)
  })

  it("answer 3: long text wraps at about 78 characters, never cut, never scrolled inside", () => {
    expect(css).toMatch(/\.asks__unfolded-main \{[^}]*max-width: 78ch;[^}]*overflow-wrap: anywhere/)
    expect(css).toMatch(/\.asks__text \{ white-space: pre-wrap; \}/)
    expect(css).not.toMatch(/text-overflow|line-clamp|overflow(-y)?: (auto|scroll|hidden)/)
    const long = "x ".repeat(600).trim()
    expect(unfolded({ ...base, context: long })).toContain(long)
  })

  it("the answer box counts as approval of the decision's wording, never of the title", () => {
    const html = unfolded({ ...base, ...card })
    expect(html).toMatch(/This counts as your approval of:<\/p><p class="asks__text asks__decision">Merge PR 118 into main<\/p>/)
    expect(html).not.toMatch(/asks__decision">Ship it\?/)
    const none = unfolded(base)
    expect(none).not.toContain("This counts as your approval of:")
    expect(none).toContain("states no decision of its own")
  })

  it("the card is the ask's Markdown, inert: HTML stays text (#519)", () => {
    const html = unfolded({ ...base, context: "<img src=x onerror=alert(1)> **bold**" })
    expect(html).not.toContain("<img")
    expect(html).toContain("&lt;img src=x onerror=alert(1)&gt; <strong>bold</strong>")
  })

  it("renders the card's list, bold, inline code and https link; HTML and javascript: stay inert (#519)", () => {
    const html = unfolded({
      ...base,
      context: "Two options:\n\n- **merge** `PR 118` first\n- read [the PR](https://github.com/o/r/pull/118)",
      recommendation: "<script>alert(1)</script> and [click](javascript:alert(1))",
      decision: "Merge <b>PR 118</b>",
    })
    expect(html).toContain("<ul><li><p><strong>merge</strong> <code>PR 118</code> first</p></li>")
    expect(html).toContain('<a href="https://github.com/o/r/pull/118" title="https://github.com/o/r/pull/118" ' +
      'rel="noopener noreferrer" target="_blank" class="md__label">the PR</a>' +
      '<span class="md__target"> (<span class="md__url">https://github.com/o/r/pull/118</span>)</span>')
    expect(html).not.toContain("<script")
    expect(html).toContain("&lt;script&gt;alert(1)&lt;/script&gt; and [click](javascript:alert(1))")
    expect(html).not.toContain('href="javascript:')
    expect(html).toContain("Merge &lt;b&gt;PR 118&lt;/b&gt;")
  })

  it("shows the decision an approval counts for as plain text, exactly as written (#519)", () => {
    const decision = "Merge **PR 118** [into](https://a.example) main\n  - then `tag`\n```x\ny\n```"
    const html = unfolded({ ...base, decision })
    const box = html.slice(html.indexOf("This counts as your approval of:"))
    expect(box).toContain(`<p class="asks__text asks__decision">${decision.replace(/\n/g, "\n")}</p>`)
    expect(box).not.toMatch(/<strong>PR|<a |<code>|<pre>|<li>/)
  })

  it("answer 5: the answered state replaces the state in its column", () => {
    expect(answeredText({ ...base, end: "answered", chosen: "go" })).toBe("answered: go")
    expect(answeredText({ ...base, end: "answered", answers: three, chosen: "Hold until Monday" })).toBe("answered: B")
    expect(answeredText({ ...base, end: "answered", answers: ["Yes", "No"], chosen: "No" })).toBe("answered: No")
    expect(answeredText({ ...base, end: "answered", chosen: null })).toBe("answered")  // a reply: no word invented
    const row = renderToStaticMarkup(
      <Asks api={mockApi()} asks={[{ ...base, end: "answered", chosen: "go" }]} onThread={() => {}} />)
    expect(row).toContain("answered: go")
    expect(row).not.toContain("chip--open")
  })

  it("answer 6: the narrow window keeps the chip, on a line above the need", () => {
    const narrow = css.slice(css.indexOf("@media (max-width: 799px)"))
    expect(narrow).toMatch(/\.asks__chip \{ grid-column: 1 \/ -1; \}/)
    expect(narrow).not.toMatch(/\.asks__chip[^{]*\{ display: none/)
    expect(narrow).not.toMatch(/\.asks__chip, \.asks__age/)
  })

  it("a reader the API gives the title only sees no caption and an approval's go / no-go as plain text", () => {
    const html = unfolded({ ...base, forMe: false, mayAnswer: false })
    expect(html).not.toContain("asks__box")
    for (const caption of [">Context<", ">Recommendation<", ">Where<"]) expect(html).not.toContain(caption)
    expect(html).toContain("asks__plain")
    expect(html).toContain("no-go")
  })

  it("answer 7: not the operator's to answer, no answer box and the answers as plain text", () => {
    const html = unfolded({ ...base, forMe: false, mayAnswer: false, answers: three })
    expect(html).not.toContain("asks__box")
    expect(html).not.toContain("<button type=\"button\" disabled")
    expect(html).toContain("asks__plain")
    expect(html).toContain("Hold until Monday")
    expect(html).toContain("you read it")
    expect(unfolded(base)).toContain("asks__box")
  })

  it("answer 8: the thread button is a labelled inline svg and the number alone", () => {
    const html = renderToStaticMarkup(<Asks api={mockApi()} asks={[base]} onThread={() => {}} />)
    expect(html).toMatch(/<svg[^>]*role="img"[^>]*aria-label="Thread"/)
    expect(html).not.toContain("posts</")
    expect(html).not.toMatch(/[\u{1F300}-\u{1FAFF}]/u)
  })

  it("keeps every write disabled: buttons and reply field", () => {
    const html = unfolded({ ...base, answers: three })
    expect(html.match(/<button type="button" disabled/g)?.length).toBe(3)
  })

  it("says where an ask is answered here and that it goes out under the operator's name", () => {
    const html = renderToStaticMarkup(<Asks api={mockApi()} asks={[base]} onThread={() => {}} />)
    expect(html).toContain("answer here where an ask shows its buttons")
    expect(html).toContain("goes out under your own")
    expect(html).not.toContain("answering here comes with its own build")
  })
})

describe("an ask over NATS (#380)", () => {
  const nats: Ask = {
    ...base, id: "n1:dev:2105", threadId: "n1:dev:2105", need: "Turn piece 6 on?",
    context: "Asked over NATS.", decision: "Turn piece 6 on for dev", answers: ["go", "no-go"],
  }
  const unfolded = (ask: Ask) =>
    renderToStaticMarkup(<Unfolded api={mockApi()} ask={ask} fresh={0} onThread={() => {}} />)

  it("is a row of the same list, keyed by its NATS post id, marked over NATS", () => {
    const html = renderToStaticMarkup(<Asks api={mockApi()} asks={[base, nats]} onThread={() => {}} />)
    expect(html.match(/class="asks__item"/g)?.length).toBe(2)
    expect(html).toContain("Turn piece 6 on?")
    expect(html.match(/over NATS</g)?.length).toBe(1)  // the Mattermost ask has no mark
    expect(overNats(nats)).toBe(true)
    expect(overNats(base)).toBe(false)
    expect(overNats({ id: "n1:@dm:5" })).toBe(false)  // a direct message is no ask
    expect(overNats({ id: "8xqk3b1zwtrd5mfy6nqpe4hc1o" })).toBe(false)
  })

  it("shows its card and says to answer in Mattermost, every button disabled", () => {
    const html = unfolded(nats)
    expect(html).toContain("Asked over NATS.")
    expect(html).toContain("Turn piece 6 on for dev")
    expect(html).toContain(`Disabled: ${ANSWER_IN_MATTERMOST}.`)
    expect(html).not.toContain(ANSWER_DISABLED)
    expect(html.match(/<button type="button" disabled/g)?.length).toBe(2)
    expect(answerDisabled(base)).toBe(ANSWER_DISABLED)
    const drawer = renderToStaticMarkup(
      <ThreadDrawer api={mockApi()} ask={nats} onClose={() => {}} onRead={() => {}} onFail={() => {}} />)
    expect(drawer).toContain("<textarea disabled")
    expect(drawer).toContain(ANSWER_IN_MATTERMOST)
  })

  it("keeps its title and card plain text, never markup", () => {
    const html = unfolded({ ...nats, need: "<b>x</b>", context: "<img src=x onerror=alert(1)>" })
    expect(html).not.toContain("<img")
    expect(html).toContain("&lt;img src=x onerror=alert(1)&gt;")
    const row = renderToStaticMarkup(
      <Asks api={mockApi()} asks={[{ ...nats, need: "<script>alert(1)</script>" }]} onThread={() => {}} />)
    expect(row).not.toContain("<script>")
    expect(row).toContain("&lt;script&gt;alert(1)&lt;/script&gt;")
  })

  it("two agents listing the same id are two rows, each with its own key and unfolding on its own", () => {
    const mine = { ...base, by: "agent-x" }
    const theirs = { ...base, by: "agent-y", need: "Ship theirs?" }
    const errors = vi.spyOn(console, "error").mockImplementation(() => {})
    const html = renderToStaticMarkup(<Asks api={mockApi()} asks={[mine, theirs]} onThread={() => {}} />)
    expect(errors).not.toHaveBeenCalled()  // no "two children with the same key"
    errors.mockRestore()
    expect(html.match(/class="asks__item"/g)).toHaveLength(2)
    expect(html).toContain("Ship it?")
    expect(html).toContain("Ship theirs?")
    expect(askKey(mine)).not.toBe(askKey(theirs))
    const one = toggled(new Set(), askKey(mine))
    expect(one.has(askKey(mine))).toBe(true)
    expect(one.has(askKey(theirs))).toBe(false)
    const both = toggled(one, askKey(theirs))
    expect([...both].sort()).toEqual([askKey(mine), askKey(theirs)].sort())
    expect(toggled(both, askKey(mine)).has(askKey(theirs))).toBe(true)  // folding one keeps the other
  })

  it("the mock's ask over NATS may be answered here: its two answers enabled", async () => {
    const nats = (await mockApi().asks()).find((a) => overNats(a))!
    expect(nats.answers).toEqual(["go", "no-go"])
    expect(canAnswer(nats)).toBe(true)
    const html = unfolded(nats)
    expect(html).not.toContain("<button type=\"button\" disabled")
    expect(html.match(/aria-pressed="false"/g)).toHaveLength(2)
    expect(html).not.toContain("Disabled:")
  })

  it("the reader the API gives the title only sees no card of it", () => {
    const { context: _c, decision: _d, ...titleOnly } = nats
    const html = unfolded({ ...titleOnly, forMe: false, mayAnswer: false })
    expect(html).not.toContain("Asked over NATS.")
    expect(html).toContain("This ask is not meant for you")
  })
})

describe("the mock's threads match its asks (#285, owner review)", () => {
  it("every mock ask's thread id has sample posts, the root first", async () => {
    const api = mockApi()
    for (const ask of await api.asks()) {
      const page = await api.thread(ask.threadId)
      expect(page.posts.length, ask.threadId).toBeGreaterThan(0)
      expect(page.posts[0].id).toBe(ask.threadId)
      expect(page.posts[0].rootId).toBeNull()
    }
  })

  it("the drawer's rows for the first mock ask show its posts", async () => {
    const api = mockApi()
    const [first] = await api.asks()
    const page = await api.thread(first.threadId)
    const html = renderToStaticMarkup(<>{page.posts.map((p) => <PostRow key={p.id} post={p} />)}</>)
    expect(html).toContain("documented")
    expect(html).toContain(page.posts[0].author)
  })
})

describe("answering from the console (RT-6.43 step 14)", () => {
  const card = "c".repeat(64)
  const here: Ask = {
    ...base, id: "n1:dev:2105", threadId: "n1:dev:2105", decision: "Turn piece 6 on for dev",
    answers: ["go", "no-go"], cardSha256: card, cut: false, consoleAnswer: true,
  }
  const unfolded = (ask: Ask) =>
    renderToStaticMarkup(<Unfolded api={mockApi()} ask={ask} fresh={0} onThread={() => {}} />)

  it("sends only where the server says so, the card hash in hand, open, the operator's to answer", () => {
    expect(canAnswer(here)).toBe(true)
    for (const not of [
      { ...here, consoleAnswer: false }, { ...here, consoleAnswer: undefined },
      { ...here, cardSha256: undefined }, { ...here, cardSha256: "short" },
      { ...here, end: "answered" as const }, { ...here, end: "expired" as const },
      { ...here, forMe: false, mayAnswer: false }, { ...here, forMe: null, mayAnswer: null },
      { ...here, cut: true }, { ...here, cut: true, full: false },
    ]) expect(canAnswer(not)).toBe(false)
    // a cut record, but the whole wording read from its full card (#667 part 2)
    expect(canAnswer({ ...here, cut: true, full: true })).toBe(true)
    expect(whyNotHere({ ...here, consoleAnswer: false, cut: true, full: true })).not.toContain("whole wording")
  })

  it("says where to answer instead, by the reason", () => {
    expect(whyNotHere({ ...here, id: "8xqk3b1zwtrd5mfy6nqpe4hc1o" })).toContain("answered in the chat")
    expect(whyNotHere({ ...here, consoleAnswer: undefined })).toBe(ANSWER_IN_MATTERMOST)
    expect(whyNotHere({ ...here, consoleAnswer: false, cut: true })).toContain("whole wording")
    expect(whyNotHere({ ...here, consoleAnswer: false, agentGone: true })).toContain("gone")
    expect(whyNotHere({ ...here, consoleAnswer: false })).toContain("release")
    const html = unfolded({ ...here, consoleAnswer: false, cut: true })
    expect(html.match(/<button type="button" disabled/g)).toHaveLength(2)
    expect(html).toContain("Disabled: the console does not hold this ask")
  })

  it("maps a position to the protocol's choice", () => {
    expect(choiceOf(["go", "no-go"], 0)).toBe("go")
    expect(choiceOf(["Yes", "No"], 1)).toBe("no")
    expect(choiceOf(["a", "b", "c"], 2)).toBe("C")
    expect(choiceOf(["a", "b", "c", "d"], 0)).toBe("A")
  })

  it("names every refusal the server gives in words", () => {
    for (const state of ["body", "media_type", "card", "choice", "ambiguous", "cut", "agent_gone", "agent_release", "expired", "unknown",
                         "rate", "unavailable", "cross_site"]) {
      expect(REFUSED[state]).toBeTruthy()
    }
  })

  it("the mock takes an answer and shows the ask answered with it", async () => {
    const api = mockApi()
    const ask = (await api.asks()).find((a) => a.consoleAnswer === true)!
    expect(await api.answerAsk(ask, "no")).toBe("confirmed")
    const after = (await api.asks()).find((a) => a.id === ask.id)!
    expect(after.end).toBe("answered")
    expect(after.chosen).toBe("no-go")
    expect(canAnswer(after)).toBe(false)
  })
})

describe("the answer buttons' steps (the #601 read): a click sends nothing, Send sends", () => {
  const card = "c".repeat(64)
  const ask: Ask = { ...base, id: "n1:dev:2105", threadId: "n1:dev:2105", answers: ["go", "no-go"],
    cardSha256: card, consoleAnswer: true }
  const spyApi = (answer: () => Promise<"sent" | "confirmed">) => {
    const calls: { ask: Ask; choice: string }[] = []
    const api = { ...mockApi(), answerAsk: async (a: Ask, choice: string) => {
      calls.push({ ask: a, choice }); return await answer() } } as ConsoleApi
    return { api, calls }
  }
  const noop = () => {}

  it("a pick only marks the answer; Cancel clears it; nothing is sent by either", () => {
    const picked = answerStep(ANSWER_START, { type: "pick", at: 1 })
    expect(picked).toEqual({ picked: 1, card: null, busy: false, outcome: null })
    expect(answerStep(picked, { type: "cancel" })).toEqual(ANSWER_START)
    const html = renderToStaticMarkup(<AnswerView answers={["go", "no-go"]} state={picked}
      onPick={noop} onSend={noop} onCancel={noop} />)
    expect(html).toContain('aria-pressed="true"')
    expect(html).toContain("Send “no-go”?")
    expect(renderToStaticMarkup(<AnswerView answers={["go", "no-go"]} state={ANSWER_START}
      onPick={noop} onSend={noop} onCancel={noop} />)).not.toContain(">Send<")
  })

  it("a send under way disables every button and ignores a pick or a Cancel", () => {
    const busy = answerStep(answerStep(ANSWER_START, { type: "pick", at: 0 }), { type: "sending" })
    expect(busy.busy).toBe(true)
    expect(answerStep(busy, { type: "pick", at: 1 })).toBe(busy)
    expect(answerStep(busy, { type: "cancel" })).toBe(busy)
    const html = renderToStaticMarkup(<AnswerView answers={["go", "no-go"]} state={busy}
      onPick={noop} onSend={noop} onCancel={noop} />)
    expect(html.match(/<button[^>]* disabled/g)).toHaveLength(4)   // two answers, Send, Cancel
    const sent = answerStep(busy, { type: "done", outcome: { kind: "sent" } })
    expect(answerStep(sent, { type: "pick", at: 1 })).toBe(sent)     // one went out: no second pick
  })

  it("Send sends the picked choice with the server's card hash, unchanged", async () => {
    const { api, calls } = spyApi(async () => "confirmed")
    expect(await sendAnswer(api, ask, ["go", "no-go"], 1)).toEqual({ kind: "confirmed" })
    expect(calls).toHaveLength(1)
    expect(calls[0].choice).toBe("no")
    expect(calls[0].ask.cardSha256).toBe(card)
    expect(await sendAnswer(api, { ...ask, answers: ["a", "b", "c"] }, ["a", "b", "c"], 2))
      .toEqual({ kind: "confirmed" })
    expect(calls[1].choice).toBe("C")
  })

  it("a login too old to answer: \"Log in again\" stands in place of the buttons (dembaca, 2026-12-07)", () => {
    const login = { stale: true, href: "/login?fresh=1" }
    const html = renderToStaticMarkup(<Unfolded api={mockApi()} ask={{ ...ask, decision: "Merge PR 118" }}
      fresh={0} onThread={noop} login={login} />)
    expect(html).toContain("Log in again to answer")
    expect(html).toContain("Keycloak login of the last 10 minutes")
    expect(html).toContain('<a class="asks__login-go" href="/login?fresh=1">Log in again</a>')
    expect(html).not.toContain(">go</span>")
    expect(html).not.toMatch(/<button[^>]*aria-pressed/)        // no answer button at all
    expect(html).toContain("This counts as your approval of:")    // what it would approve stays readable
    // a fresh login: the buttons, no panel
    const fresh = renderToStaticMarkup(<Unfolded api={mockApi()} ask={ask} fresh={0} onThread={noop}
      login={{ stale: false, href: "/login?fresh=1" }} />)
    expect(fresh).toMatch(/<button[^>]*aria-pressed="false"/)
    expect(fresh).not.toContain("Log in again")
    // an ask the console may not answer keeps its disabled buttons and their reason
    const elsewhere = renderToStaticMarkup(<Unfolded api={mockApi()} ask={{ ...ask, consoleAnswer: false }}
      fresh={0} onThread={noop} login={login} />)
    expect(elsewhere).not.toContain("Log in again")
    expect(elsewhere).toContain("Disabled:")
  })

  it("the panel is prominent: an inverse button and a marked edge", () => {
    expect(css).toMatch(/\.asks__login \{[^}]*border-left: 4px solid var\(--ask-fill\)/)
    expect(css).toMatch(/\.asks__login-go \{[^}]*background: var\(--btn\)/)
  })

  it("a stale login shows the link to log in again; another refusal its words", async () => {
    const stale = await sendAnswer(spyApi(async () => {
      throw new AnswerRefused("login_stale", 403, "/login?fresh=1") }).api, ask, ["go", "no-go"], 0)
    expect(stale).toMatchObject({ kind: "refused", login: "/login?fresh=1" })
    const html = renderToStaticMarkup(<AnswerView answers={["go", "no-go"]}
      state={{ ...ANSWER_START, outcome: stale }} onPick={noop} onSend={noop} onCancel={noop} />)
    expect(html).toContain('href="/login?fresh=1"')
    expect(html).toContain('role="alert"')
    const card409 = await sendAnswer(spyApi(async () => {
      throw new AnswerRefused("card", 409) }).api, ask, ["go", "no-go"], 0)
    expect(card409).toEqual({ kind: "refused", login: null, text: REFUSED.card })
  })

  it("a 401 says the session ended; a network failure says it may not have gone", async () => {
    const gone = await sendAnswer(spyApi(async () => { throw new SignedOutError() }).api,
                                  ask, ["go", "no-go"], 0)
    expect(gone).toMatchObject({ kind: "refused" })
    expect((gone as { text: string }).text).toContain("session ended")
    const lost = await sendAnswer(spyApi(async () => { throw new TypeError("fetch failed") }).api,
                                  ask, ["go", "no-go"], 0)
    expect(lost.kind).toBe("unsure")
    const html = renderToStaticMarkup(<AnswerView answers={["go", "no-go"]}
      state={{ ...ANSWER_START, outcome: lost }} onPick={noop} onSend={noop} onCancel={noop} />)
    expect(html).toContain('role="status"')
    expect(html).toContain("may not have been sent")
  })

  it("a new card clears a pick made on the old one; Send sends the hash the pick was made on", async () => {
    const other = "b".repeat(64)
    const picked = answerStep(ANSWER_START, { type: "pick", at: 0, card })
    expect(picked).toMatchObject({ picked: 0, card })
    expect(answerStep(picked, { type: "card", card })).toBe(picked)            // the same card: kept
    expect(answerStep(picked, { type: "card", card: other })).toEqual(ANSWER_START)   // decide again
    const busy = answerStep(picked, { type: "sending" })
    expect(answerStep(busy, { type: "card", card: other })).toBe(busy)        // a send under way stays
    // The page re-read the ask with new wording before Send: the pick's hash goes out, so the
    // server refuses the stale card instead of the person approving wording they never saw.
    const { api, calls } = spyApi(async () => "sent")
    await sendAnswer(api, { ...ask, cardSha256: other }, ["go", "no-go"], 0, card)
    expect(calls[0].ask.cardSha256).toBe(card)
  })

  it("a held Enter does not click Send: its repeat is ignored", () => {
    const pressed = { repeat: true, prevented: false, preventDefault() { this.prevented = true } }
    holdKeyRepeat(pressed)
    expect(pressed.prevented).toBe(true)
    const once = { repeat: false, prevented: false, preventDefault() { this.prevented = true } }
    holdKeyRepeat(once)
    expect(once.prevented).toBe(false)
    const html = renderToStaticMarkup(<AnswerView answers={["go", "no-go"]}
      state={answerStep(ANSWER_START, { type: "pick", at: 0 })} onPick={noop} onSend={noop} onCancel={noop} />)
    expect(html).toContain(">Send<")
  })

  it("the steps name the operator the answer goes out as; the outcome region is there from the start", () => {
    const html = renderToStaticMarkup(<AnswerView answers={["go", "no-go"]} who="ann"
      state={answerStep(ANSWER_START, { type: "pick", at: 0 })} onPick={noop} onSend={noop} onCancel={noop} />)
    expect(html).toContain("It goes out as ann")
    const sent = renderToStaticMarkup(<AnswerView answers={["go", "no-go"]} who="ann"
      state={{ ...ANSWER_START, outcome: { kind: "sent" } }} onPick={noop} onSend={noop} onCancel={noop} />)
    expect(sent).toContain("Sent as ann.")
    const empty = renderToStaticMarkup(<AnswerView answers={["go", "no-go"]}
      state={ANSWER_START} onPick={noop} onSend={noop} onCancel={noop} />)
    expect(empty).toContain('role="status" tabindex="-1"')
  })

  it("two answers with the same text are two buttons", () => {
    const html = renderToStaticMarkup(<AnswerView answers={["same", "same", "other"]}
      state={ANSWER_START} onPick={noop} onSend={noop} onCancel={noop} />)
    expect(html.match(/aria-pressed/g)).toHaveLength(3)
  })
})


describe("Asks grouped by home, repo or owner (#800)", () => {
  const a = (id: string, over: Partial<Ask> = {}): Ask => ({ ...base, id, threadId: id, forMe: false, ...over })
  const rows = [
    a("1", { home: "ops", repo: "acme/infra", owner: "carol" }),
    a("2", { home: "dev", repo: null, owner: "dion" }),
    a("3", { home: "web", repo: "acme/bus", owner: "dion", forMe: true }),
    a("4", { home: "dev", repo: "acme/bus", owner: null, forMe: true, end: "answered" }),
  ]

  it("keys an ask by its home, repo or owner, the missing ones under no repo or no owner", () => {
    expect(askGroup(rows[0], "home")).toEqual(["ops", "ops"])
    expect(askGroup(rows[1], "repo")).toEqual(["", "no repo"])
    expect(askGroup({ home: "x" }, "owner")).toEqual(["", "no owner"])  // a server before 0.117.0
    expect(askGroup(rows[0], "none")).toEqual(["all", "All asks"])
  })

  it("puts the groups with an ask that waits on you first, then by name, keeping the rows' order", () => {
    expect(groupAsks(rows, "home").map((g) => [g.label, g.asks.map((x) => x.id)])).toEqual([
      ["web", ["3"]], ["dev", ["2", "4"]], ["ops", ["1"]],  // an answered ask for you waits on nobody
    ])
    expect(groupAsks(rows, "owner").map((g) => g.label)).toEqual(["dion", "carol", "no owner"])
  })

  it("folds a group the operator folded, never one with an ask for them or the linked ask", () => {
    const [web, dev] = groupAsks(rows, "home")
    const folded = { ...DEFAULT_PREFS, asksFolded: { [askFoldKey("home", "web")]: true, [askFoldKey("home", "dev")]: true } }
    expect(askGroupFolded(DEFAULT_PREFS, dev, null)).toBe(false)
    expect(askGroupFolded(folded, dev, null)).toBe(true)
    expect(askGroupFolded(folded, web, null)).toBe(false)  // waits on you
    expect(askGroupFolded(folded, dev, askKey(rows[1]))).toBe(false)  // the ask a link pointed at
    expect(askGroupFolded({ ...folded, asksBy: "repo" }, dev, null)).toBe(false)  // per grouping
  })

  it("draws the Group by control, the groups with their counts, and a folded group without rows", () => {
    const prefs = { ...DEFAULT_PREFS, asksFolded: { [askFoldKey("home", "ops")]: true } }
    const html = renderToStaticMarkup(<Asks api={mockApi()} asks={rows} onThread={() => {}} prefs={prefs} />)
    expect(html).toContain('aria-label="Group the asks by"')
    expect(html).toMatch(/aria-pressed="true"[^>]*>Home</)
    expect(html).toMatch(/aria-label="web".*1 ask · <span class="chip chip--for-me">1 for you/)
    expect(html).toMatch(/aria-label="ops"><button type="button" class="asks__group-head" aria-expanded="false"/)
    expect(html.indexOf('aria-label="web"')).toBeLessThan(html.indexOf('aria-label="dev"'))
    const none = renderToStaticMarkup(<Asks api={mockApi()} asks={rows} onThread={() => {}}
      prefs={{ ...DEFAULT_PREFS, asksBy: "none" }} />)
    expect(none).not.toContain("asks__group-head")
    // cqv6's nits: a held group's button is off and says why; the repo grouping names whose word it is
    expect(html).toMatch(/aria-label="web"><button type="button" class="asks__group-head" aria-expanded="true" disabled="" title="Stays open/)
    const byRepo = renderToStaticMarkup(<Asks api={mockApi()} asks={rows} onThread={() => {}}
      prefs={{ ...DEFAULT_PREFS, asksBy: "repo" }} />)
    expect(byRepo).toContain('title="The repository each agent states itself"')
  })
})
