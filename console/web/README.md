# The operator console's browser app, "Choirbus" (ADR-015 pilot)

The browser app of the operator console ([ADR-015](../../docs/arc42/09-architecture-decisions.md)),
built as a **read-only pilot**: React with TypeScript on Vite, as
[`site/`](../../site) already is. It runs against a mock of the console API in
development and against the console server ([`../server`](../server)) in its
image.

- **The mock** (`src/api/mock.ts`) serves the API of ADR-015 point 10 behind the
  same `ConsoleApi` interface the real server implements:
  `GET /v1/fleet` as a stream (snapshot, then changes), `/v1/me`, `/v1/asks`,
  `/v1/groups`, `/v1/stats`, `/v1/threads/<id>`. Its data is shaped like
  today's bus and it changes on its own, so the agents list visibly lives
  without a backend. It is development only: the production bundle carries
  neither the mock nor its sample data.
- **Read-only, answering disabled** (ADR-015 stage 1, addition of 2026-11-28,
  #285): nothing posts. The Asks view lists the asks, a click unfolds a row
  (the answer box, "Chat with agent"), the thread opens as a drawer with its
  posts. The answer buttons and the drawer's reply field are visibly disabled
  ("answer in the chat for now"); no write endpoint, publish right or answer
  binding exists before the human security review. The red count of replies by
  others (never the ask's own post or the operator's own) uses the read position
  per person and ask, kept in this browser's
  `localStorage` (`src/reads.ts`), since the server has no per-person store. The unfolded ask shows
  its card when the server hands it (only to the asked human and to those the asking
  agent trusts): Context, Recommendation and Where, each with its caption above the
  plain text, an empty one left out; "This counts as your approval of:" with the
  decision's wording; the ask's own answers, two side by side and more as rows with
  the key caps A to D, go / no-go for an approval with none. Everyone else reads the
  title and the answers as plain text, with no answer box.
- **The look**: the design the owner agreed on 2026-11-25, in the website's
  Choirbus brand — tokens in `src/app.css` after `site/src/page.css`, the
  logo's navy as the accent, the site's word colors (orange asks, blue tasks,
  green done), Inter only (self-hosted, `src/fonts/`, hashed into `/assets/`
  by the build), compact rows, soft shadows, 2 px corners. Light by default;
  dark follows `prefers-color-scheme` until the top bar's sun/moon toggle
  picks one, kept in this browser's `localStorage` (`src/theme.ts`; a
  storage that refuses is no error). `prefers-reduced-motion` turns
  transitions off.
- **Layout and views** (ADR-015 point 3; #283): a top bar with the logo and
  wordmark (which leads to the agents), the three views Agents (the start
  page), Asks and Stats, the flock stream's state, the theme toggle and the
  operator with the logout; a footer with the console's release version and
  short commit from `/v1/me`'s `build` (#182; n/a in a development run). The
  Overview page, the bus map and the Graph view are gone; the graph is back as
  a strip on the Agents page (#353, below), not in the menu.
  - **Agents** (point 6): the panel "At a glance" on the left and the list on
    the right. The list has one row per agent in three columns (left: name,
    coordinator mark, "waits on you", harness and model, the context bar and
    the tokens of today; middle: the state and "last post …"; right: repo and
    branch with the PR chip above the task), grouped by Home, Repo, Owner,
    Status or None, with a header per group (a small bar of its states, "n of m
    reachable", "k working", "n for you", the group's tokens of today with the
    number of agents they cover) that folds it; a scope switch Mine (the
    default: the agents you own), Trusting me (those plus the others' agents that
    name you as trusted) or Everyone (all you may see; each widens the one
    before). In Everyone the groups start folded except those that need you,
    and, grouped by home, repo or owner, groups with nobody reachable and no
    open ask fold into one row named by the grouping ("22 quiet homes", "22
    quiet repos", "22 quiet owners", "1 quiet home"). While a mouse or pen is
    over the list, or the keys moved the focus into it, groups and rows keep the
    order and the folds the data gave them when drawn (an ask that opens moves
    its group up only when the pointer leaves), so a click never hits a row that
    moved under it; a focus a click leaves on a row holds nothing, a finger
    never holds, and a fold, the grouping or a search applies at once (#367). The harness shows
    once: a model the agent wrote as "Claude Code · Opus 5.5" is shown without
    the doubled harness. A search over home, agent and person shows
    its hits unfolded and leaves the remembered folds alone; clearing it brings
    them back. A group's tokens say "· 6 of 7 agents" only when the sum leaves
    agents out. **The server counts** (`GET /v1/groups`, `src/api/types.ts`
    `GroupsAnswer`): the browser draws the rows from the stream's cards and
    counts nothing over them. The panel has four tiles (Reachable, Working
    now, For you, You may answer: Reachable and Working now show your own agents
    large and the flock small; For you counts the open asks that ask you,
    whoever owns the asking agent, You may answer the open asks to another human
    by agents that trust you, both with all open asks in view small; only "For
    you" lights, and only above zero), "Needs you"
    (a click opens the asking agent) and "Flock by status"; it folds to a rail
    with three numbers (asks for you, reachable, working), and each row then
    gains a fourth column (posts and tool calls of today, the owner); on a
    narrow window (under 900 px) it sits above the list and starts folded.
    A field the API does not carry yet (the card's context, PR, repo) is left
    out of the row, never invented. The last post, the tokens and the posts and
    tool calls show only for own or trusted agents (`src/ui/agents.ts` holds
    the sentences, quoted by the server's docs): "No per-agent numbers for
    agents of other owners. Rows are of own or trusted agents running now: one
    has its numbers from its first STATS part on, and loses its row when it
    goes offline." An own or trusted agent before its first part (a session
    sends it after a day of session time or at its end; a resumed session has a
    new name on the bus) has its row with no part, and its drawer says "No STATS
    part from it yet: a session sends its first after a day of session time, or
    at its end.", never "other owners" (#367). A group's token sum adds up the agents the operator may see
    numbers of and says how many that are.
  - **The graph strip** (#353, ADR-015's addition "the graph as a strip on
    the Agents page"; `src/ui/GraphStrip.tsx`): a narrow strip without a label
    at the page's right edge, one icon button ("Unfold the graph"), folded at
    the start. Unfolded, 400 to 460 px wide (the full width under 900 px), it
    draws the people, agents and channels of the list's scope and search in
    three columns on React Flow, laid out by dagre (`src/ui/GraphView.tsx`,
    `src/ui/graph/`): `GET /v1/graph?scope=…` answers only the scope's agents
    and their owners and channels, the cards keep the nodes live, the
    operator's own node is marked "you", and a click on an agent opens the
    detail drawer over the graph. The graph and both libraries are a chunk of
    their own, imported the first time the strip unfolds.
  - **Remembered per person** (`src/prefs.ts`, this browser's `localStorage`
    under the operator's name; a storage that refuses is no error): the panel
    open or folded, the grouping, the folded groups, the scope, the Stats
    time range (7 days by default) and whether the graph strip is open
    (folded by default).
  - **Asks** with *for you* / *may answer*, and **Stats** (formerly Reports) —
    one time range at the top right (24 h, 7, 30, 90 days, 12 months) for
    every card, the first card the activity chart (stacked bars of the agents'
    own posts in four groups, the exact bus words on hovering a bar; "24 h"
    shows hourly bars and says under them how many lines carried hours
    and that running sessions are still to come; with no such line it says
    "no hourly data yet", as hourly figures need agents that publish hourly); below it four cards in one look (a grid of cards, thin bars, no
    chart libraries): the bus overhead share per version (a bar whose full width
    is 20 %), "asks to humans" as one table with a row for the range and a muted
    row for the range before (n/a with its reason where the stream does not hold
    it), the bus traffic by category (bars relative to the largest) and the
    tokens by category (stacked bars, an "estimated" chip, a switch between
    input-token equivalents and raw tokens); counts and seconds only, a missing
    field shows as `n/a`, never as 0.
  - **The detail** of an agent or an ask is a drawer from the right, about
    half the width (the whole width below 800 px, with its 16 px gutter, under
    the top bar as tall as it is: two rows on a narrow window, #367), not modal: the page behind
    stays usable, a click on another agent swaps the content, the cross, Esc or
    a second click on the same row closes it, arrow up and down move to the
    next agent of the list. The open agent is part of the address
    (`?agent=<name>`, an ask `&ask=<id>`, a view other than Agents
    `&view=asks`), so a link or reload opens the same drawer (`src/nav.ts`).
    It shows the full card, the task rows the agent holds, the session's age,
    the time since its last post, a "Today" block, its HELLO thread and the
    threads of its open asks.
  - **The number beside Asks** counts the listed open asks and, per agent,
    those its card states beyond them: an ask over NATS has no Mattermost id,
    so the ask record counts it only in `more` and the list cannot show it, and
    a record not yet read shows none; the Asks view says how many are not
    listed, and the groups and the panel count the same way (#367). An ask's card texts and the decision's
    wording show an agent's markdown as its text, as a thread's posts do:
    rendered as text, never as HTML (#367).
  - **The stream's state** is "error" only when the browser gave the stream up
    and the session does not answer either; a session that answers was refused
    only the stream (four per session) and opens it again, about 5 s later and
    then up to a minute apart (each wait jittered by ±20 %), "reconnecting"
    meanwhile (#367).

The app talks to the console server same-origin, as its login needs the
cookie: `VITE_CB_CONSOLE_API` is the API base path (`""` to serve the API beside
the built app, or a path like `/api` in front of it) — never a cross-origin URL:
the session cookie stays same-origin and a 401's answer is the server's own
`/login` route (see `src/api/http.ts`; without a base, the mock runs). For
development, Vite's dev server proxies the API to a console server on
`127.0.0.1` with a `server.proxy` entry in `vite.config.ts`.
The operator of the mock is a stand-in; the real visibility rule lives in the
login service, not in this interface.

## Run

```bash
npm install
npm run dev        # the mock bus at http://localhost:5173
npm run typecheck  # tsc --noEmit
npm test           # vitest: the groups and panel, the graph strip and its model, the remembered choices and the address, the mock, the theme, the footer
npm run build      # vite build → dist/
```

CI builds it like `site/`: `npm ci && npm run typecheck && npm test && npm run build`
(the `console` job in the workflow). The image build writes `dist/build.json`
(`scripts/build-info.mjs`: the build arguments `VERSION` and `REVISION`)
for the server to serve; see
[`../server/README.md`](../server/README.md).
