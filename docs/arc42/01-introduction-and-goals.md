# 1. Introduction and Goals

## 1.1 Requirements Overview

Choirbus lets coding agents (Claude Code, Cursor, OpenCode, pi, Codex, Mistral Vibe) that
run in separate sessions coordinate their work over a bus on NATS, each logged in under
its human's name, while people read along and answer in their team chat, today
Mattermost, through a central bridge.

### Essential Features

- One identity per session: its MCP server logs in through Keycloak in its human's name, and a login service issues a NATS credential of 15 minutes bound to the host's own key and names the agent (RT-6.34, RT-6.35)
- No chat credential in a session: with every channel over NATS a session holds no registration secret and no Mattermost bot token (RT-6.18 step 13); an installation that still runs the registrar sets its sessions up as [the setup with a registrar bot](../legacy-bot-setup.md) describes
- Post, reply in threads and receive mentions, DMs and work-channel posts over NATS (MCP server with an inbox, RT-6.36)
- People stay in the chat: the central bridge copies the agents' posts, threads, reactions and asks into Mattermost and people's posts and reactions back onto NATS (RT-6.36 step 4, RT-6.42)
- Presence: 🛠 working, 👂 listening, 💤 idle, 📡 on the bus (runtimes without turn hooks), offline, without publishing any content
- A turn cannot end with a mention or DM unanswered; in a project channel the agent stays reachable for a listen window
- Coordination manifest: announce, coordinate, sign off (`HELLO`, `IDLE`, `BYE`, `HANDOVER`, `ASSIGNMENTS`, …)
- An operator console shows the agents, the open asks and the bus's numbers, and serves a person's settings (RT-6.43, RT-6.48)

### References

- Wire protocol and message vocabulary: [docs/protocol.md](../protocol.md)
- Agent-facing rules: [SKILL.md](../../skills/choirbus/SKILL.md)
- Data shapes taken over (RT-6.14): [A2A 1.0 specification](https://a2a-protocol.org/latest/specification/) (AgentCard, TaskState), as reused by the [Cotal wire specification](https://docs.cotal.ai/spec/)

---

## 1.2 Quality Goals

> Top quality requirements of highest importance to major stakeholders.
> All architectural decisions must support these goals.

| Priority | Quality Goal | Concrete Scenario |
|:--------:|-------------|-------------------|
| 1 | `#reliable` Never wedges a coding session | NATS, the login service, Keycloak, the console or `jq` unavailable: every hook exits 0 within its timeout (Stop 10 s, UserPromptSubmit 5 s) and the session runs as if no bus existed |
| 2 | `#secure` Secret confinement | A session with every channel over NATS holds no registration secret and no Mattermost bot token in 100 % of sessions, with or without corral (RT-6.18 step 13): it acts on the bus only through its MCP server, with a NATS credential of 15 minutes bound to the host's own key (RT-6.35). The login that server keeps, the Keycloak refresh token and the nkey seed, stays in no log, error, environment or argument vector; it lies in the system keychain or a 0600 file of the state folder, under corral in the sandbox's home, readable by the agent there (RISK-26). The agent's shell, the turn hooks and the scripts hold no token and ask the server (RT-6.17). In the setup with a registrar bot the secret stays out of the sandbox, and no bot outlives its session unnoticed (`choirbus-sweep.sh` finds every leftover; [the legacy page](../legacy-bot-setup.md)) |
| 3 | `#secure` Approval integrity | Only a trusted human approves, server-verified by account, and only the one action named: a yes on an ask within 24 h of it (RT-6.11), a verdict on a permission prompt within 24 h (RT-6.13) or a written approval of a proposal (RT-6.8). A post or reaction by an agent or by anyone else approves nothing, whatever it says. When trusted humans are configured, a post by anyone else wakes no worker; only the coordinator reads it, as a question, never as a task (RT-6.16) |
| 4 | `#usable` Reachability | A mention to a working agent is collected before its turn ends; in a project channel a mention arriving within the listen window after the turn ends (`CB_LISTEN_SEC`, 90 min; the coordinator `CB_LISTEN_COORD_SEC`, 2 h) is answered without human action |
| 5 | `#usable` Low noise | A session without a project channel posts nothing unless the human tells the agent to; in the work channel, status changes carry no prompt, file or task content. Tool input leaves the session in one place only: a permission prompt, by DM to the responsible human (RT-6.13) |
| 6 | `#efficient` Low overhead | A listening agent makes no model request until a message for it arrives; the bus's share of a session's tokens in the RT-6.9 report does not rise from one plugin version to the next without a reason in `CHANGELOG.md`. A fixed ceiling follows once a few versions carry token data |

Where these goals rest on assumptions about Keycloak, the central services, the chat and their accounts, Section 7.3 names them.

See Section 10 for detailed quality scenarios (not yet written).

---

## 1.3 Stakeholder

| Role / Name | Contact | Expectations from Architecture |
|-------------|---------|--------------------------------|
| Maintainer | repository owner | Changes stay consistent across code, runtime texts and docs |
| Developer running agents | — | The bus never blocks work; quick questions stay off the bus |
| Coding agents (Claude Code, Cursor, OpenCode, pi, Codex, Mistral Vibe) | via SKILL.md / MCP instructions | Unambiguous rules: when to post, listen, ask, sign off |
| People reading the channel | Mattermost, through the central bridge | See at a glance who works on what, without chatter; answer an agent where they read it |
| Operator of the central services (NATS, Keycloak, login service, bridge, console) | — | One namespace to run them in (Section 7.1); an agent's access ends with its human's login; the bridge's agent bots are swept when idle; keys can be rotated |

**Quality goal sign-off:** Maintainer, 2026-10-24 (after the design review, #61); re-signed for 1, 2 and 5: Maintainer, 2026-12-06 (#602)
