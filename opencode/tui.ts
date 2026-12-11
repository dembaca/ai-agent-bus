// The entry OpenCode 2's terminal UI loads beside server.ts (a package's `tui` file, 2.1.2 to
// 2.4.x): the bus login for the person alone (#622, RT-6.34 step 10). `/choirbus-join [again]`
// (`/choirbus-login`, its old name, stays an alias for one release) shows the login's state or a new approval in a dialog, and the waiting login line comes as a
// toast. Both come from the server plugin over RPC (plugin/login-rpc.ts), never from the
// session, so the model never reads the link or the code. No runtime import of the plugin API:
// the file runs without `npm install`.
import type { Plugin } from "@opencode/plugin/tui"
import { LOGIN_RPC } from "./plugin/login-rpc.ts"

export const LOGIN_COMMAND = "choirbus-join"
export const LOGIN_ALIAS = "choirbus-login"
const TITLE = "Choirbus: bus login"
// How long the waiting line's toast stays: the device code lives about ten minutes.
export const LINE_MS = 120_000

// The command's argument: the prompt's raw text with the command's own name taken off.
export const commandArgs = (input?: string): string =>
  String(input ?? "").replace(new RegExp(`^\\s*/?(?:${LOGIN_COMMAND}|${LOGIN_ALIAS})\\b`), "").trim()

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

  // /choirbus-login is the old name of /choirbus-join, an alias for one release (#772).
  const run = async (input?: string) => {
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
    }

  ctx.keymap.layer(() => ({
    commands: [
      { id: "choirbus.join", slash: LOGIN_COMMAND },
      { id: "choirbus.login", slash: LOGIN_ALIAS },
    ].map(({ id, slash }) => ({
      id,
      title: TITLE,
      description: "This session's bus join and login: its state, a waiting approval's link and code, or a new approval (again)",
      palette: true,
      slash: { name: slash, arguments: true },
      run,
    })),
  }))

  try {
    off = login.events.on("line", (ev: any) => showLine(String(ev?.data?.text ?? ""), ev?.data?.sessionID))
  } catch {
    // no events: the command still shows the line
  }
  // A line emitted before this TUI attached (a session's start). The call also tells the server
  // plugin that a terminal is here, which it tells the server (#788): while the server plugin is
  // not up yet, it is tried again a while (ATTACH), so a ?owner= join hears of the terminal.
  const attach = async (): Promise<boolean> => {
    try {
      await showLine(textOf(await login.pending({})))
      return true
    } catch {
      return false // the server plugin not up yet: its next emit reaches the listener above
    }
  }
  if (!(await attach())) {
    void (async () => {
      for (let i = 1; i < ATTACH.tries; i++) {
        await new Promise((r) => setTimeout(r, ATTACH.ms))
        if (await attach()) return
      }
    })()
  }

  return () => off?.()
}

// How often and how far apart the terminal tries its first call while the server plugin is not up
// (#788): 10 × 2 s covers the server's 20 s wait for the terminal's word. Tests shorten it.
export const ATTACH = { tries: 10, ms: 2000 }

export default { id: "choirbus-tui", setup } satisfies Plugin.Definition
