// The entry OpenCode 2's terminal UI loads beside server.ts (a package's `tui` file, 2.1.2 to
// 2.4.x): the bus login for the person alone (#622, RT-6.34 step 10). `/choirbus-login [again]`
// shows the login's state or a new approval in a dialog, and the waiting login line comes as a
// toast. Both come from the server plugin over RPC (plugin/login-rpc.ts), never from the
// session, so the model never reads the link or the code. No runtime import of the plugin API:
// the file runs without `npm install`.
import type { Plugin } from "@opencode/plugin/tui"
import { LOGIN_RPC } from "./plugin/login-rpc.ts"

export const LOGIN_COMMAND = "choirbus-login"
const TITLE = "Choirbus: bus login"
// How long the waiting line's toast stays: the device code lives about ten minutes.
export const LINE_MS = 120_000

// The command's argument: the prompt's raw text with the command's own name taken off.
export const commandArgs = (input?: string): string =>
  String(input ?? "").replace(new RegExp(`^\\s*/?${LOGIN_COMMAND}\\b`), "").trim()

// An answer's text: a plain JSON Schema output is `unknown` to the type checker.
const textOf = (v: unknown): string =>
  typeof (v as { text?: unknown } | null)?.text === "string" ? (v as { text: string }).text : ""

export async function setup(ctx: Plugin.Context) {
  const login = ctx.client.rpc(LOGIN_RPC)
  let off: (() => void) | undefined

  // The waiting line as a toast, then marked shown on the server; a line already shown
  // since is offered by the next turn end only if it waits again.
  const showLine = async (text: string, sessionID?: string) => {
    if (!text) return
    ctx.ui.toast.show({ title: TITLE, message: text, variant: "warning", duration: LINE_MS,
                        ...(sessionID ? { sessionID } : {}) })
    await login.shown({}).catch(() => {})
  }

  ctx.keymap.layer(() => ({
    commands: [{
      id: "choirbus.login",
      title: TITLE,
      description: "This session's bus login: its state, a waiting approval's link and code, or a new approval (again)",
      palette: true,
      slash: { name: LOGIN_COMMAND, arguments: true },
      run: async (input?: string) => {
        const arg = commandArgs(input)
        let text: string
        try {
          text = arg === "again" ? textOf(await login.again({}))
            : arg === "" ? textOf(await login.state({}))
            : `usage: /${LOGIN_COMMAND} [again]`
        } catch {
          text = "The Choirbus plugin does not answer in this OpenCode server, so its login state is not known here."
        }
        await ctx.ui.dialog.alert({ title: TITLE, message: text })
      },
    }],
  }))

  try {
    off = login.events.on("line", (ev: any) => showLine(String(ev?.data?.text ?? ""), ev?.data?.sessionID))
  } catch {
    // no events: the command still shows the line
  }
  // A line emitted before this TUI attached (a session's start).
  try {
    await showLine(textOf(await login.pending({})))
  } catch {
    // the server plugin not up yet: its next emit reaches the listener above
  }

  return () => off?.()
}

export default { id: "choirbus-tui", setup } satisfies Plugin.Definition
