// The package's TUI entry (#622, RT-6.34 step 10): `/choirbus-join [again]` and the waiting
// login line reach the person in a dialog and a toast, from the server plugin over RPC. A fake
// TUI context stands in for OpenCode's terminal; a real one is tested by hand (adapters/opencode.md).
import assert from "node:assert/strict"
import { test } from "node:test"

import { LOGIN_COMMAND as SERVER_COMMAND } from "../plugin/choirbus.ts"
import { LOGIN_RPC } from "../plugin/login-rpc.ts"
import tui, { ATTACH, commandArgs, LINE_MS, LOGIN_ALIAS, LOGIN_COMMAND, setup } from "../tui.ts"

function fakeTui(answers: Record<string, any> = {}, failing = false) {
  const calls: string[] = []
  const toasts: any[] = []
  const alerts: any[] = []
  const layers: Array<() => any> = []
  let listener: ((ev: any) => any) | undefined
  const method = (name: string) => async () => {
    calls.push(name)
    if (failing) throw new Error("rpc.unavailable")
    return answers[name] ?? (name === "shown" ? {} : { text: "" })
  }
  const ctx: any = {
    client: {
      rpc: (def: any) => {
        assert.equal(def, LOGIN_RPC)
        return { state: method("state"), again: method("again"), pending: method("pending"), shown: method("shown"),
                 events: { on: (name: string, h: any) => { assert.equal(name, "line"); listener = h; return () => { listener = undefined } } } }
      },
    },
    keymap: { layer: (f: () => any) => void layers.push(f) },
    ui: { toast: { show: (o: any) => void toasts.push(o) }, dialog: { alert: async (o: any) => void alerts.push(o) } },
  }
  const command = () => layers[0]?.().commands?.find((c: any) => c.slash?.name === LOGIN_COMMAND)
  return { ctx, calls, toasts, alerts, command, layers, line: (data: any) => listener?.({ type: "rpc.choirbus.login.line", data }),
           listening: () => listener !== undefined }
}

test("#622: the TUI entry is a V2 TUI plugin and names the server's command", () => {
  assert.equal(tui.setup, setup)
  assert.equal(typeof tui.id, "string")
  assert.equal(LOGIN_COMMAND, SERVER_COMMAND)
})

test("#622: /choirbus-join shows the state, a new approval or the usage in a dialog", async () => {
  const f = fakeTui({ state: { text: "Login state: token" }, again: { text: "Login state: starting" } })
  await setup(f.ctx)
  const cmd = f.command()
  assert.ok(cmd, "the slash command is registered")
  assert.equal(cmd.slash.arguments, true)
  await cmd.run("/choirbus-join")
  assert.deepEqual(f.alerts.at(-1).message, "Login state: token")
  await cmd.run("/choirbus-join again")
  assert.deepEqual(f.alerts.at(-1).message, "Login state: starting")
  await cmd.run("now")
  assert.equal(f.alerts.at(-1).message, `usage: /${LOGIN_COMMAND} [again]`)
  assert.deepEqual(f.calls.filter((c) => c !== "pending"), ["state", "again"])
  assert.equal(f.toasts.length, 0)
  assert.equal(commandArgs("  /choirbus-login  again "), "again")
  assert.equal(commandArgs("/choirbus-join again"), "again")
  assert.equal(commandArgs(undefined), "")
})

test("#772: /choirbus-login stays an alias of /choirbus-join and runs the same handler", async () => {
  const f = fakeTui({ state: { text: "Login state: token" }, again: { text: "Login state: starting" } })
  await setup(f.ctx)
  const all = f.layers[0]().commands
  const join = all.find((c: any) => c.slash?.name === LOGIN_COMMAND)
  const old = all.find((c: any) => c.slash?.name === LOGIN_ALIAS)
  assert.equal(LOGIN_COMMAND, "choirbus-join")
  assert.equal(LOGIN_ALIAS, "choirbus-login")
  assert.ok(join && old)
  assert.equal(join.run, old.run)
  await old.run("/choirbus-login again")
  assert.equal(f.alerts.at(-1).message, "Login state: starting")
})

test("#622: a waiting line comes as a toast and is marked shown, at the start and by event", async () => {
  const line = "Bus login: open https://kc.example/device, log in and type the code ABCD-EFGH shown here."
  const f = fakeTui({ pending: { text: line } })
  await setup(f.ctx)
  assert.equal(f.toasts.length, 1)
  assert.equal(f.toasts[0].message, line)
  assert.equal(f.toasts[0].variant, "warning")
  assert.equal(f.toasts[0].duration, LINE_MS)
  assert.deepEqual(f.calls, ["pending", "shown"])
  assert.ok(f.listening())
  await f.line({ sessionID: "s1", text: line })
  assert.equal(f.toasts.length, 2)
  assert.equal(f.toasts[1].sessionID, "s1")
  assert.equal(f.calls.filter((c) => c === "shown").length, 2)
  // An empty line shows nothing and marks nothing.
  await f.line({ text: "" })
  assert.equal(f.toasts.length, 2)
  assert.equal(f.calls.filter((c) => c === "shown").length, 2)
})

test("#622: a server plugin that does not answer: the dialog says so, nothing throws", async () => {
  const f = fakeTui({}, true)
  await setup(f.ctx)
  assert.equal(f.toasts.length, 0)
  await f.command().run("")
  assert.match(f.alerts.at(-1).message, /does not answer/)
})


test("#788: the terminal tries its first call again while the server plugin is not up", async () => {
  const saved = { ...ATTACH }
  ATTACH.ms = 5
  try {
    const f = fakeTui({}, true)
    await setup(f.ctx)
    await new Promise((r) => setTimeout(r, 120))
    assert.equal(f.calls.filter((c) => c === "pending").length, ATTACH.tries, "tried again, then given up")
  } finally {
    Object.assign(ATTACH, saved)
  }
})
