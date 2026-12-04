# Operator console, server and browser app

The operator console ([ADR-015](../../docs/arc42/09-architecture-decisions.md)),
stage 1, **reading only**:

- [`web/`](web/) — the browser app ("Choirbus"), a React + TypeScript + Vite
  pilot in the website's brand (top bar with Agents as the start page, Asks,
  Progress (the goals as their coordinators estimate them, #326) and Stats, the graph as a strip that unfolds beside the agents list (#353),
  the detail as a drawer from the right, agents by the name they
  state or, first, the readable name the login service issued (#522), light and dark), built against a mock of the API in development; its footer
  shows the console's version and commit from the image build (#182).
- [`server/`](server/) — the console server: it reads the NATS homes' presence,
  crown claims and memberships, the agents' records of their open asks (over
  Mattermost and, since #380, over NATS) and
  their STATS lines (RT-6.43, decoded strictly; the asks shown, never
  answered) and serves the API of ADR-015 point 10
  (`/v1/fleet` streamed over SSE, `/v1/me`, `/v1/asks`, `/v1/graph` (the graph strip of the list's scope, #353), `/v1/groups` (the
  agents list's groups and the panel's numbers, counted on the server, #283),
  `/v1/goals` (the Progress page's goals of the homes in view, #326), `/v1/stats`, `/v1/agent-stats` (own or trusted agents only), `/v1/notices` (the theft notices about the operator's own login key, RT-6.34; a copied one stays until its owner says "Seen", `POST /v1/notices/confirm`, the console's one write, and is then gone in every browser of that owner), `/v1/threads/<id>`), plus the built browser app. A card
  names its `home` and its `guests` (#147).
