# The asks of nine days, counted by class

The record for [ADR-021](../../arc42/09-architecture-decisions.md#adr-021-the-classes-of-what-an-agent-asks-a-human-for):
how often agents asked a person for something, and of which class, so that the classes are measured,
not guessed. Counted on 2026-12-08 for Design 2 of the goal *no-remote-control*.

## How it was counted

- **Source:** the home ~ai-agent-bus-dev, read with the bus's own read tools (`list_recent`,
  `get_thread`): the history the bridge keeps from Mattermost and the NATS stream. Nothing was
  written.
- **Period:** 2026-11-29 01:07 to 2026-12-08 08:03 (local time), as far back as the bridge reads
  (it refuses an older start; the NATS stream begins on 2026-12-06).
- **What counts as an ask:** a post with an ask card. Not counted: the 🙋 link posts in a thread
  (133), the reminders (217), and one question to the coordinator rather than a person. Withdrawn or
  superseded asks are counted with their answer "withdrawn" (16).
- **Classes:** each ask went into exactly one class, by the owner's measure (input record,
  [`zentrale-rechte.md`](zentrale-rechte.md) section 7.4). An ask that touched two went into the
  higher one and was marked mixed (23).
- **The answer:** from the reactions, a person's reply in the thread, and the agents' notes
  ("withdrawn", "approved via the console").
- **The comparison:** each ask's need, decision and answers through `askroute.floor`, the rule that
  lifts a question to an approval today (RT-6.25).
- **Who classified:** a sub-agent of the session that wrote ADR-021, from the ask's wording alone.
  The author checked the totals and a sample, not every row. The table of single asks stays out of
  the repository: it quotes the asks' wording, which names lab hosts and credentials.

## The numbers

**263 asks in nine days and a morning, every one to the same person (the owner).** That is
about 28 a day, 52 on the busiest day. 22 agent sessions asked; one of them asked 56.

| Class | Asks | Mixed | Yes or chosen | Answered by a reply | No | Withdrawn | Unanswered |
|---|---|---|---|---|---|---|---|
| Effect: project content with an effect outside the session | 131 | 9 | 121 | 4 | 0 | 4 | 2 |
| Approach: approach and order | 104 | 0 | 81 | 10 | 1 | 10 | 2 |
| Host: the host and the agent's rights | 28 | 14 | 17 | 7 | 1 | 2 | 1 |

**Only 2 of the 263 were refused.**

What the asks were about:

- **Effect:**
  - merge, 84;
  - the release PR, 9;
  - push a PR, 9;
  - deploy, 7;
  - sign and push a tag, 7;
  - publish to npm, 4;
  - push a branch, 3;
  - an issue or comment outside the session, 4;
  - other release steps, 4.
- **Approach:**
  - a design choice, 47;
  - start a session, 15;
  - scope, 11;
  - who does what, 7;
  - content, 6;
  - a goal, 5;
  - priority or order, 5;
  - other, 8.
- **Host:**
  - a harness permission prompt passed on, 4 (see below);
  - a sandbox grant, 3;
  - credentials, 3;
  - release keys, 3;
  - a login, 3;
  - a permission rule, 2;
  - settings, 2;
  - updating a host, 2;
  - a token's rights, 2;
  - other rights (a mandate, a version pin, code run on a host, who may post), 4.

**The harness's permission prompts** (RT-6.13) are not in the channel: they go to the person by
direct message. The one relay log on the counting host holds a single session's afternoon
(2026-12-02): 10 prompts, all for one tool that writes a comment in an issue tracker, 2 of them
answered from the bus and the rest in the terminal. The asks above include 6 where an agent passed
on that its harness had refused an action and asked the person to allow it there, or to do it
themselves: 4 are counted as passed-on prompts, and the other 2 as a permission rule and a token's
rights. All 6 are `host`, though most of the refused actions were merges or pushes. That is why
ADR-021 classes a prompt by its tool and input, not as `host` by its nature.

## Against today's rule

`askroute.floor` names an action word for 165 asks and none for 98. It agrees with the classes on
217 and differs on 46:

- **26 asks of the approach class** name an action word: the question is about a release, a tag or a
  merge without approving one ("hold the tag until the fix is in", "mark the release goal done").
  The rule lifts them to approvals. Today that costs the person nothing more than an approval
  would; under ADR-021's target, a lift costs a click or a gesture, so the lists must stay narrow.
- **16 asks of the host class name no word of the rule:** a sandbox grant, whether a key is in a
  container, approving a login. Today these are approvals only because the agent declared them so.
  The rule knows no host words; the one it has, "install", hit only a question about a name.
- **4 asks of the effect class name none of its forms:** a German verb ("mergen"), "open one GitHub
  issue", "file the report", "carry out the switch-on".

## What it shows

- **Effect is half the asks, and merges alone a third.** A standing rule for one class of merge,
  such as a release branch's PRs after a review ok (the standing go the owner already gives by hand),
  would spare most of them.
- **Approach is two fifths.** Most of these are decisions of content, which no signature makes safer
  and which the owner answers with a click. The 15 asks to start a session count here too: they ask
  the person to start or wake one, and the agent itself starts nothing.
- **Host is one tenth, about three a day.** That is the class where the owner's measure asks for a
  fresh gesture of the person's own key, and it is rare enough to bear one.
- **Almost nothing is refused.** An approval that is nearly always yes is the habit the input
  record's reviewers warn of (section 7.9): signatures make approvals genuine, not attentive.
  Fewer asks come from rules, not from keys.
