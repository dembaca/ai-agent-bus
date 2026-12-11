// The login's way to the person alone (#622, RT-6.34 step 10): the server plugin answers these
// calls and emits the waiting line; the package's TUI entry (../tui.ts) shows both in a toast or
// a dialog. Neither reaches the session, so the model never reads the link or the code.
//
// Plain JSON Schema (a portable definition), and no runtime import of the plugin API, so the
// file runs without `npm install`, as plugin/choirbus.ts does.
import type { Rpc } from "@opencode/plugin/rpc"

const empty = { type: "object", properties: {}, additionalProperties: false } as const
const text = { type: "object", properties: { text: { type: "string" } }, required: ["text"] } as const

export const LOGIN_RPC = {
  id: "choirbus.login",
  methods: {
    // `/choirbus-join` (alias `/choirbus-login`): the state's lines, the script's fields (tests/vectors/login-lines.json).
    state: { input: empty, output: text },
    // `/choirbus-join again`: a new approval, if the server allows one.
    again: { input: empty, output: text },
    // The waiting line, "" when none: the TUI asks once at its start for a line emitted before it.
    pending: { input: empty, output: text },
    // The TUI showed the line: mark it shown, so a later turn end does not offer it again.
    shown: { input: empty, output: empty },
  },
  events: {
    // The waiting login line, at a session start and at a turn end while it waits unshown.
    line: { schema: { type: "object", properties: { sessionID: { type: "string" }, text: { type: "string" } },
                      required: ["text"] } },
  },
} as const satisfies Rpc.PortableDefinition
