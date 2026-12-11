// RT-6.20: the OpenCode plugin (plugin API V2) against a fake hook API and a
// fake OpenCode plugin context. Runs with node (type stripping, Node 22.18+)
// or bun:
//   node --test opencode/test/plugin.test.ts
import assert from "node:assert/strict"
import { execFileSync } from "node:child_process"
import { createHash } from "node:crypto"
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, renameSync, rmSync, symlinkSync, utimesSync, writeFileSync } from "node:fs"
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http"
import { homedir, tmpdir } from "node:os"
import { dirname, join } from "node:path"
import { after, afterEach, before, beforeEach, mock, test } from "node:test"
import { fileURLToPath } from "node:url"

import { loginLines, LOGIN_COMMAND, modelName } from "../plugin/choirbus.ts"
import { LOGIN_RPC } from "../plugin/login-rpc.ts"
import plugin, { usageLoader, addMcp, bindings, busFile, busRoot, CLIENT_HEADER, dropMcp, envFirst, EnvConflict, EnvRefused, fileFirst, hookApi, HOST_REFUSED, keyless, MARK, NO_BUS, REFUSAL_TOOL, relayVars,
  chars, renamedText, RETRY_SEC, retryMs, SERVER, setup, SKILL, skillInfo, timing, WAIT_SEC, venvDir, WAKE_BACKOFF_MAX_MS, WAKE_BACKOFF_MS, wakeBackoffMs, waitSec,
  BUILD_INFO, BUILD_PINS_FILE, busPackage, finder, packageCommand, packageNotes, packageVenv, PINS_FILE, placeOf, readPackage,
  START_FILE, START_MS, STATE_NAMES, UV_KEPT, UV_LEAST } from "../plugin/choirbus.ts"
import entry from "../server.ts"
// The TUI entry's tests (#622) run with these: CI starts this file alone, and a new file
// would need .github/workflows/checks.yml changed, which the agents' token may not push.
import "./tui.test.ts"

const HERE = dirname(fileURLToPath(import.meta.url))
const realFinder = finder.run
const REPO = dirname(dirname(HERE))
const KEY = "test-key"
const tmp = realpathSync(mkdtempSync(join(tmpdir(), "mm-oc-")))
const ws = join(tmp, "ws")
const sha16 = (s: string) => createHash("sha1").update(s).digest("hex").slice(0, 16)

type Call = { method: string; path: string; body: any; session?: string }
let calls: Call[] = []
let answers: Record<string, any> = {}
let server: Server
let endpoint = ""

const settle = (ms = 60) => new Promise((r) => setTimeout(r, ms))

/** console.warn's messages while fn runs (the plugin logs its warnings there). */
function captureWarn(fn: () => void): string[] {
  const got: string[] = []
  const orig = console.warn
  console.warn = (...a: unknown[]) => { got.push(a.map(String).join(" ")) }
  try { fn() } finally { console.warn = orig }
  return got
}
const nowSec = () => Math.floor(Date.now() / 1000)
// The clock is mocked (the wake-up backoff): time passes by tick(). The long
// poll has no timer: a request held by the fake server is the plugin's wait.
const tick = (ms: number) => mock.timers.tick(ms)
// Until the condition holds (real time, the plugin's loop runs on its own).
const until = async (cond: () => boolean, what: string, ms = 3000) => {
  // Date is mocked: count real 5 ms steps instead of the clock.
  for (let i = 0; i < ms / 5 && !cond(); i++) await new Promise((r) => setTimeout(r, 5))
  assert.ok(cond(), what)
}
// The fake server holds /v1/wake until the test answers it (or the client leaves).
const HOLD = Symbol("hold")
// A server before 0.71.8: a wake without `until` is a 400.
const OLD = Symbol("old")
// The host refuses the caller's OpenCode session (RT-6.18 step 6), and a route's own 403.
const REFUSED = Symbol("refused")
const FORBIDDEN = Symbol("forbidden")
let held: Array<{ res: ServerResponse; path: string }> = []
let dropped = 0 // held requests the client aborted
// An answer of { [LATER]: ms, body } goes out after ms; `done` lists the calls
// in the order their answers went out (a real server applies a state then).
const LATER = Symbol("later")
// An answer of { [STATUS]: code, body } goes out with that status (a 503 with a body).
const STATUS = Symbol("status")
let done: Call[] = []
const answerWake = (body: any) => {
  const h = held.shift()
  assert.ok(h, "no request is held")
  h!.res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(body))
}
// The server's gates hold (a window opened): the plugin's long poll runs. Its length is not used.
const idleIn = (window = 5400) => () => ({ action: "idle", listen_since: nowSec(), listen_until: nowSec() + window })
const paths = () => rest().map((c) => c.method + " " + c.path)
const wakes = () => calls.filter((c) => c.path.startsWith("/v1/wake"))
// The calls but the long poll, which runs on between turns, the bot check of
// a human turn (RT-6.20 step 3) and the wait signal (RT-6.18 step 11), tested apart.
const rest = () => calls.filter((c) => !c.path.startsWith("/v1/wake") && c.path !== "/v1/me" &&
  c.path !== "/v1/waiting" && c.path !== "/v1/login" && c.path !== "/v1/login/shown")

before(async () => {
  for (const v of ["CLAUDE_CODE_SESSION_ID", "CLAUDE_PROJECT_DIR", "CURSOR_PROJECT_DIR", "CB_WORKSPACE",
                   "CB_BUS_ENDPOINT", "CB_BUS_MCP_ENDPOINT", "CB_BUS_KEY", "CB_AGENT_BUS_ROOT",
                   "MM_WORKSPACE", "MM_BUS_ENDPOINT", "MM_BUS_MCP_ENDPOINT", "MM_BUS_KEY",
                   "MM_AGENT_BUS_ROOT", "MM_LISTEN_POLL_SEC"]) delete process.env[v]
  mkdirSync(join(ws, ".git"), { recursive: true })
  mkdirSync(join(ws, "sub", "deeper"), { recursive: true })
  server = createServer((req: IncomingMessage, res: ServerResponse) => {
    let raw = ""
    req.on("data", (c) => (raw += c))
    req.on("end", () => {
      if (req.headers.authorization !== `Bearer ${KEY}`) {
        res.writeHead(401).end("{}")
        return
      }
      const path = req.url || ""
      const session = String(req.headers[CLIENT_HEADER.toLowerCase()] || "")
      const call = { method: req.method || "", path, body: raw ? JSON.parse(raw) : null, ...(session ? { session } : {}) }
      calls.push(call)
      const route = path.split("?")[0]
      const answer = typeof answers[route] === "function" ? answers[route](path, call.body) : answers[route]
      if (answer?.[LATER]) {
        const { [LATER]: ms, body } = answer
        setTimeout(() => {
          done.push(call)
          res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(body))
        }, ms)
        return
      }
      if (answer !== HOLD) done.push(call)
      if (answer === HOLD) {
        const h = { res, path }
        held.push(h)
        res.on("close", () => {
          if (held.includes(h)) {
            held = held.filter((x) => x !== h)
            dropped += 1
          }
        })
        return
      }
      if (answer === REFUSED || answer === FORBIDDEN) {
        res.writeHead(403, { "Content-Type": "application/json" })
          .end(JSON.stringify({ error: "x", ...(answer === REFUSED ? { client_session: "refused" } : {}) }))
        return
      }
      if (answer === OLD) {
        const ok = path.includes("until=")
        res.writeHead(ok ? 200 : 400, { "Content-Type": "application/json" })
          .end(JSON.stringify(ok ? { wake: false } : { error: "until: epoch s" }))
        return
      }
      if (answer?.[STATUS]) {
        res.writeHead(answer[STATUS], { "Content-Type": "application/json" }).end(JSON.stringify(answer.body))
        return
      }
      if (answer === undefined) res.writeHead(503).end('{"error":"no bus session"}')
      else res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(answer))
    })
  })
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r))
  endpoint = `http://127.0.0.1:${(server.address() as any).port}`
})

after(() => {
  server.close()
  rmSync(tmp, { recursive: true, force: true })
})

beforeEach(() => {
  calls = []
  done = []
  held = []
  dropped = 0
  answers = { "/v1/presence": { ok: true }, "/v1/stat": { ok: true }, "/v1/turn-end": idleIn(),
              "/v1/wake": HOLD, "/v1/handoff": { context: "" } }
  const dir = join(tmp, "state", "choirbus")
  rmSync(dir, { recursive: true, force: true })
  mkdirSync(dir, { recursive: true })
  process.env.XDG_STATE_HOME = join(tmp, "state")
  writeFileSync(join(dir, `endpoint-${sha16(ws)}.env`), `CB_BUS_ENDPOINT=${endpoint}\nCB_BUS_KEY=${KEY}\nCB_BUS_PID=1\n`)
  timing.minRetrySec = 0.01 // the tests' pauses are short; the clamp is tested apart
  bindings().clear() // each test is a new OpenCode process (RT-6.20 step 1)
  mock.timers.enable({ apis: ["Date"], now: Date.now() })
})

// Every plugin a test started is unloaded when it ends, red or green: one
// failing test must not leave a poller that takes the next tests' requests.
const live: Array<() => Promise<void>> = []

afterEach(async () => {
  for (const stop of live.splice(0)) await stop().catch(() => {})
  mock.timers.reset()
  for (const h of held) h.res.destroy()
  held = []
})

// A fake V2 plugin context: transforms, the prompt hook, the event stream,
// session input and storage, as OpenCode 2.x hands them to setup().
function fakeCtx(opts: Record<string, unknown> = {}, sessions: Record<string, { parentID?: string; dir?: string }> = {},
                 store = new Map<string, any>()) {
  const sent: any[] = []
  const hooks: Record<string, (ev: any) => any> = {}
  const mcpServers = new Map<string, any>()
  const skills = new Map<string, any>()
  const tools = new Map<string, any>()
  const commands = new Map<string, any>()
  // The RPC domain (#622): the handlers each definition registered, and every event emitted.
  const rpcs = new Map<string, any>()
  const emitted: Array<{ name: string; data: any }> = []
  const queue: any[] = []
  let waiter: (() => void) | null = null
  let handled: Array<() => void> = []
  const ctx: any = {
    location: { directory: ws },
    options: { retrySec: 0.05, ...opts },
    mcp: {
      transform: async (cb: any) => {
        cb({ list: () => [...mcpServers.entries()], get: (n: string) => mcpServers.get(n),
             set: (n: string, c: any) => mcpServers.set(n, c), remove: (n: string) => void mcpServers.delete(n) })
        return { dispose: async () => {} }
      },
    },
    skill: {
      transform: async (cb: any) => {
        cb({ list: () => [...skills.values()], get: (id: string) => skills.get(id), add: (s: any) => skills.set(s.id, s) })
        return { dispose: async () => {} }
      },
    },
    tool: {
      hook: async (name: string, cb: any) => {
        hooks[`tool:${name}`] = cb
        return { dispose: async () => void delete hooks[`tool:${name}`] }
      },
      transform: async (cb: any) => {
        cb({ get: (id: string) => tools.get(id), add: (t: any) => tools.set(t.name, t) })
        return { dispose: async () => {} }
      },
    },
    command: {
      transform: async (cb: any) => {
        cb({ add: (d: any) => commands.set(d.name, d) })
        return { dispose: async () => {} }
      },
    },
    rpc: {
      register: async (def: any, handlers: any) => {
        rpcs.set(def.id, handlers)
        return { dispose: async () => void rpcs.delete(def.id),
                 events: { emit: async (name: string, data: any) => void emitted.push({ name, data }) } }
      },
    },
    session: {
      hook: async (name: string, cb: any) => {
        hooks[name] = cb
        return { dispose: async () => void delete hooks[name] }
      },
      get: async ({ sessionID }: any) => ({ id: sessionID, parentID: sessions[sessionID]?.parentID,
                                            location: { directory: sessions[sessionID]?.dir ?? ws } }),
      synthetic: async (input: any) => {
        sent.push(input)
        return { id: `msg_${sent.length}`, type: "synthetic" }
      },
    },
    event: {
      // The plugin handles one event before it asks for the next: the next
      // pull tells emit() its event is done.
      subscribe: ({ signal }: { signal?: AbortSignal } = {}) => ({
        [Symbol.asyncIterator]: () => ({
          next: () => {
            const done = handled
            handled = []
            done.forEach((f) => f())
            return new Promise<IteratorResult<any>>((res) => {
              const pull = () => {
                if (signal?.aborted) return res({ done: true, value: undefined })
                if (queue.length) return res({ done: false, value: queue.shift() })
                waiter = pull
              }
              signal?.addEventListener("abort", () => res({ done: true, value: undefined }))
              pull()
            })
          },
        }),
      }),
    },
    storage: { get: async (k: string) => store.get(k), set: async (k: string, v: any) => void store.set(k, structuredClone(v)) },
  }
  const emit = (type: string, data: Record<string, unknown>) =>
    new Promise<void>((done) => {
      handled.push(done)
      queue.push({ type, data })
      const w = waiter
      waiter = null
      w?.()
    })
  return { ctx, sent, hooks, mcpServers, skills, tools, commands, rpcs, emitted, store, emit }
}

async function start(opts: Record<string, unknown> = {}, sessions: Record<string, { parentID?: string; dir?: string }> = {},
                     store?: Map<string, any>) {
  const fx = fakeCtx(opts, sessions, store)
  const cleanup = await setup(fx.ctx)
  live.push(cleanup as () => Promise<void>)
  const prompt = async (id = "s1", text = "hi") => {
    const working = () => calls.filter((c) => c.path === "/v1/presence" && c.body?.state === "working").length
    const before = working()
    await fx.hooks.prompt({ sessionID: id, messageID: "m", prompt: { text }, delivery: "steer" })
    // The turn has started when its presence is posted (a session the plugin
    // ignores posts none: a bounded wait, load-proof, then on).
    for (let i = 0; i < 100 && working() === before; i++) await new Promise((r) => setTimeout(r, 5))
    await settle()
  }
  const ended = (id = "s1") => fx.emit("session.execution.succeeded", { sessionID: id })
  // The plugin's input starts an execution as the human's does; no prompt hook.
  const ran = (id = "s1") => fx.emit("session.execution.started", { sessionID: id })
  return { ...fx, cleanup: cleanup as () => Promise<void>, prompt, ended, ran }
}

test("the module is a V2 plugin: default {id, setup}", () => {
  assert.equal(plugin.id, SERVER)
  assert.equal(plugin.setup, setup)
  assert.equal(Object.keys(plugin).sort().join(), "id,setup")
  assert.equal(entry, plugin) // opencode/server.ts: the entry of a `plugins` entry naming the directory
})

test("RT-6.20, #356: the endpoint file in the choirbus folder alone; mm-agent-bus is read no more", () => {
  const state = mkdtempSync(join(tmpdir(), "oc-356-"))
  const env = { XDG_STATE_HOME: state }
  const at = (name: string, t: number) => {
    const f = join(state, name, `endpoint-${sha16(ws)}.env`)
    mkdirSync(dirname(f), { recursive: true })
    writeFileSync(f, "x=y\n")
    utimesSync(f, t, t)
    return f
  }
  try {
    assert.deepEqual(STATE_NAMES, ["choirbus"])
    assert.equal(busFile(env, ws), null)
    at("mm-agent-bus", 3000) // a server before 0.111.0: read until 0.112.0, not any more
    assert.equal(busFile(env, ws), null)
    const fresh = at("choirbus", 2000)
    assert.equal(busFile(env, ws), fresh)
    // The folder this release writes may be open to the group (a shell's mkdir -p under
    // umask 002), never a link (session_file.written_dir_problem).
    chmodSync(join(state, "choirbus"), 0o775)
    assert.equal(busFile(env, ws), fresh)
    renameSync(join(state, "choirbus"), join(state, "real"))
    symlinkSync(join(state, "real"), join(state, "choirbus"))
    assert.equal(busFile(env, ws), null)
  } finally {
    rmSync(state, { recursive: true, force: true })
  }
})

test("RT-6.20: finds only its own server: the file keyed on OpenCode's directory", () => {
  const env = { XDG_STATE_HOME: join(tmp, "state") }
  const want = join(tmp, "state", "choirbus", `endpoint-${sha16(ws)}.env`)
  assert.equal(busFile(env, ws), want)
  assert.equal(busFile(env, join(ws, "sub", "deeper")), null) // no walk-up
  // A Claude Code shell's session and project lead elsewhere: not looked at.
  writeFileSync(join(tmp, "state", "choirbus", `endpoint-sid-${sha16("abc")}.env`), "x=y\n")
  const claude = { ...env, CLAUDE_CODE_SESSION_ID: "abc", CLAUDE_PROJECT_DIR: join(ws, "sub"), CB_WORKSPACE: join(ws, "sub") }
  assert.equal(busFile(claude, ws), want)
  // The name the server and the shell write (cli/choirbus-lib.sh) for that workspace.
  const shell = execFileSync("bash", ["-c", `source "${REPO}/cli/choirbus-lib.sh"; cd "$1" && cb_bus_file`, "x", ws],
    { env: { PATH: process.env.PATH, HOME: process.env.HOME, ...env } }).toString()
  assert.equal(shell, want)
})

test("RT-6.20: the long poll waits 50 s by default (1 to 55), a failed poll is asked again after 15 s", () => {
  assert.equal(WAIT_SEC, 50)
  assert.equal(waitSec({}), 50)
  assert.equal(waitSec({ waitSec: 20 }), 20)
  assert.equal(waitSec({ waitSec: 500 }), 55)
  assert.equal(waitSec({ waitSec: 0 }), 50)
  assert.equal(waitSec({ waitSec: 3 }), 10) // never so short that the pause for a server that answers at once is lost
  assert.equal(waitSec({ waitSec: "x" as any }), 50)
  assert.equal(RETRY_SEC, 15)
  assert.equal(retryMs({}), 15_000)
  assert.equal(retryMs({ retrySec: 2 }), 2000)
  assert.equal(retryMs({ retrySec: -1 }), 15_000)
  // Never a tight loop: at least the old pollSec's 5 s (the tests lower it).
  timing.minRetrySec = 5
  assert.equal(retryMs({ retrySec: 0.01 }), 5000)
  assert.equal(retryMs({ retrySec: 2 }), 5000)
})

test("RT-6.20: the same counter backs off to 30 min", () => {
  assert.deepEqual([0, 1, 2, 3, 10].map(wakeBackoffMs), [WAKE_BACKOFF_MS, 2 * WAKE_BACKOFF_MS, 4 * WAKE_BACKOFF_MS,
    8 * WAKE_BACKOFF_MS, WAKE_BACKOFF_MAX_MS])
})

test("RT-6.20: mcp.transform adds the server and skill.transform the skill, never over the user's", async () => {
  const root = busRoot({}, {}, join(REPO, "opencode", "plugin", "choirbus.ts"))
  assert.equal(root, REPO)
  const link = join(tmp, "plugins")
  mkdirSync(link, { recursive: true })
  symlinkSync(join(REPO, "opencode", "plugin", "choirbus.ts"), join(link, "bus.ts"))
  assert.equal(busRoot({}, {}, join(link, "bus.ts")), REPO) // a symlinked plugin finds its checkout
  // Its server's files are keyed on OpenCode's directory, never on a Claude
  // Code session it was started from; no channel push (Claude Code's).
  // Under the new names only: the old ones are no longer read since 0.106.0.
  const keyed = { CLAUDE_CODE_SESSION_ID: "", CLAUDE_PROJECT_DIR: "", CB_CHANNEL_PUSH: "0", CB_WORKSPACE: ws }
  const fx = await start()
  // Its Python environment in the user's cache, never in the tree, which may
  // be read-only: a checkout under a corral grant, or the host copy.
  assert.deepEqual(fx.mcpServers.get(SERVER), { type: "local", cwd: ws,
    environment: { ...keyed, UV_PROJECT_ENVIRONMENT: venvDir(process.env, REPO), CB_RUNNING_COMMIT: "" },
    command: ["uv", "run", "--locked", "--project", join(REPO, "mcp"), "choirbus-mcp"],
    // the bus tools are direct tools, not Code Mode (issue #152)
    codemode: false })
  const skill = fx.skills.get(SKILL)
  assert.equal(skill.name, SKILL)
  assert.equal(skill.path, join(REPO, "skills", SKILL, "SKILL.md"))
  assert.match(skill.description, /^Choirbus, the bus for coding agents: .* CLI clients of it\.$/)
  assert.ok(!skill.content.startsWith("---") && skill.content.includes("Staying reachable"))
  await fx.cleanup()

  const editor = (entries: Record<string, any>) => {
    const m = new Map(Object.entries(entries))
    return { m, list: () => [...m.entries()], get: (n: string) => m.get(n), set: (n: string, c: any) => m.set(n, c) }
  }
  const own = editor({ bus: { type: "local", command: ["sh", "-c", "exec uv run choirbus-mcp"] } })
  assert.equal(addMcp(own, {}, root, ws), true) // by hand, without CB_WORKSPACE: the plugin may warn
  assert.deepEqual([...own.m.keys()], ["bus"])
  own.m.get("bus").environment = { CB_WORKSPACE: ws }
  assert.equal(addMcp(own, {}, root, ws), false)
  const off = editor({})
  assert.equal(addMcp(off, { mcp: false }, root, ws), false)
  assert.equal(off.m.size, 0)
  const cmd = editor({})
  addMcp(cmd, { command: ["my-bus"], environment: { MM_TEAM: "t" } }, null, ws)
  assert.deepEqual(cmd.m.get(SERVER), { type: "local", command: ["my-bus"], cwd: ws,
    environment: { ...keyed, MM_TEAM: "t" }, codemode: false })
  assert.equal(skillInfo(null), null)
  // The user's own skill of that id stays.
  const mine = fakeCtx({ root: REPO })
  mine.skills.set(SKILL, { id: SKILL, name: "mine" })
  await (await setup(mine.ctx) as any)()
  assert.equal(mine.skills.get(SKILL).name, "mine")
})

test("RT-6.20 step 1: from the host copy the default server builds nothing in it", () => {
  // A release of the host copy as the installer lays it out: current -> releases/<v>.
  const host = join(tmp, "host")
  const rel = join(host, "releases", "9.9.9")
  mkdirSync(join(rel, "opencode", "plugin"), { recursive: true })
  mkdirSync(join(rel, "mcp"), { recursive: true })
  writeFileSync(join(rel, "mcp", "pyproject.toml"), "")
  writeFileSync(join(rel, "opencode", "plugin", "choirbus.ts"), "")
  symlinkSync(join("releases", "9.9.9"), join(host, "current"))
  const root = busRoot({}, {}, join(host, "current", "opencode", "plugin", "choirbus.ts"))
  assert.equal(root, realpathSync(rel))
  const m = new Map<string, any>()
  const ed = { list: () => [...m.entries()], get: (n: string) => m.get(n), set: (n: string, c: any) => m.set(n, c) }
  addMcp(ed, {}, root, ws, { HOME: "/h", XDG_CACHE_HOME: "" })
  const venv = m.get(SERVER).environment.UV_PROJECT_ENVIRONMENT
  assert.equal(venv, `/h/.cache/mm-agent-bus/venv-${createHash("sha1").update(realpathSync(rel)).digest("hex").slice(0, 16)}`)
  assert.ok(!venv.startsWith(host))
  assert.equal(venvDir({ XDG_CACHE_HOME: "/c" }, root!), venv.replace("/h/.cache", "/c"))
})

// A package as scripts/pack-packages.sh lays it out (RT-6.20 step 1): the plugin, its
// build-info.json, start.py and hashed pins, and the skill; `dir` may hold a blank.
const COMMIT = "0123456789abcdef0123456789abcdef01234567"
const HASHED = "httpx==0.28.1 \\\n    --hash=sha256:" + "a".repeat(64) + "\n"
function packageDir(name: string, info: any = { commit: COMMIT, version: "0.110.0" },
                    pins: string | null = HASHED, buildPins: string | null = HASHED, start = true): string {
  const dir = join(tmp, "pkgs", name)
  mkdirSync(join(dir, "plugin"), { recursive: true })
  mkdirSync(join(dir, "skills", SKILL), { recursive: true })
  writeFileSync(join(dir, "plugin", "choirbus.ts"), "")
  writeFileSync(join(dir, "skills", SKILL, "SKILL.md"), "---\nname: ai-agent-bus\ndescription: from the package\n---\nbody\n")
  if (info !== null) writeFileSync(join(dir, BUILD_INFO), typeof info === "string" ? info : JSON.stringify(info))
  if (pins !== null) writeFileSync(join(dir, PINS_FILE), pins)
  if (buildPins !== null) writeFileSync(join(dir, BUILD_PINS_FILE), buildPins)
  if (start) writeFileSync(join(dir, START_FILE), "")
  return dir
}
// PATH with fakes of the programs package mode looks for (only their presence counts).
function fakePath(names: string[]): string {
  const bin = mkdtempSync(join(tmp, "bin-"))
  for (const n of names) writeFileSync(join(bin, n), "")
  return bin
}

test("RT-6.20 step 1: package mode reads the commit and the pins only from the package's own build", () => {
  const dir = packageDir("pkg with blank")
  assert.deepEqual(readPackage(dir), { dir, commit: COMMIT, version: "0.110.0", pins: join(dir, PINS_FILE),
    buildPins: join(dir, BUILD_PINS_FILE), start: join(dir, START_FILE), uv: "", python: "" })
  assert.equal(readPackage(join(tmp, "nowhere")), null) // no build-info.json: a checkout
  const ok = { commit: COMMIT, version: "0.110.0" }
  const refused: Array<[string, any, string | null, string | null, RegExp]> = [
    ["c39", { commit: COMMIT.slice(1), version: "0.110.0" }, HASHED, HASHED, /commit is not 40 lower-case hex/],
    ["cupper", { commit: COMMIT.toUpperCase(), version: "0.110.0" }, HASHED, HASHED, /commit is not 40/],
    ["cblank", { commit: COMMIT.slice(0, 20) + " " + COMMIT.slice(21), version: "0.110.0" }, HASHED, HASHED, /commit is not 40/],
    ["coption", { commit: "--from x", version: "0.110.0" }, HASHED, HASHED, /commit is not 40/],
    ["cnewline", { commit: COMMIT + "\n", version: "0.110.0" }, HASHED, HASHED, /commit is not 40/],
    ["cnone", { version: "0.110.0" }, HASHED, HASHED, /commit is not 40/],
    ["vbad", { commit: COMMIT, version: "0.110" }, HASHED, HASHED, /version is not x\.y\.z/],
    ["json", "{commit", HASHED, HASHED, /not readable JSON/],
    ["nopins", ok, null, HASHED, /pins\.txt is missing: the package starts no server/],
    ["emptypins", ok, "", HASHED, /pins\.txt holds no hashed pin/],
    ["unhashed", ok, "httpx==0.28.1\n", HASHED, /pins\.txt holds no hashed pin/],
    ["nobuild", ok, HASHED, null, /build-pins\.txt is missing/],
    ["unhashedbuild", ok, HASHED, "hatchling==1.33.0\n", /build-pins\.txt holds no hashed pin/],
  ]
  for (const [name, info, pins, buildPins, why] of refused) {
    const got = readPackage(packageDir(name, info, pins, buildPins))
    assert.equal(typeof got, "string", name)
    assert.match(got as string, why, name)
  }
  assert.match(readPackage(packageDir("nostart", ok, HASHED, HASHED, false)) as string, /start\.py is missing/)
  // A checkout is never a package: build-info.json and pins planted in its opencode/ are ignored.
  const co = join(tmp, "checkout")
  mkdirSync(join(co, "mcp"), { recursive: true })
  writeFileSync(join(co, "mcp", "pyproject.toml"), "")
  const planted = join(co, "opencode")
  mkdirSync(planted, { recursive: true })
  for (const f of [BUILD_INFO, PINS_FILE, BUILD_PINS_FILE, START_FILE]) {
    writeFileSync(join(planted, f), f === BUILD_INFO ? JSON.stringify(ok) : HASHED)
  }
  assert.equal(readPackage(planted), null)
  assert.equal(busPackage({}, {}, join(planted, "plugin", "choirbus.ts")), null)
  assert.equal(readPackage(join(REPO, "opencode")), null)
})

test("RT-6.20 step 1: the start in package mode is the package's start.py for the commit, as separate arguments", () => {
  const dir = packageDir("pkg cmd")
  const pkg = { ...(readPackage(dir) as any), uv: "/u/bin/uv", python: "/p/bin/python3.13" }
  const command = packageCommand(pkg, { HOME: "/h" })
  assert.deepEqual(command, ["/p/bin/python3.13", "-I", join(dir, START_FILE), COMMIT, dir,
    `/h/.cache/ai-agent-bus/venvs/${COMMIT}`, "choirbus-mcp"])
  assert.ok(command.includes(join(tmp, "pkgs", "pkg cmd", START_FILE)), "a path with a blank stays one argument")
  assert.equal(packageVenv({ XDG_CACHE_HOME: "/c", HOME: "/h" }, COMMIT), `/c/ai-agent-bus/venvs/${COMMIT}`)
  // only absolute paths: a relative XDG_CACHE_HOME or HOME counts as unset
  assert.equal(packageVenv({ XDG_CACHE_HOME: "rel", HOME: "/h" }, COMMIT), `/h/.cache/ai-agent-bus/venvs/${COMMIT}`)
  assert.equal(packageVenv({ HOME: "rel" }, COMMIT), join(homedir(), ".cache", "ai-agent-bus", "venvs", COMMIT))
  const m = new Map<string, any>()
  const ed = { list: () => [...m.entries()], get: (n: string) => m.get(n), set: (n: string, c: any) => m.set(n, c),
               remove: (n: string) => void m.delete(n) }
  // Its server is the bus's under any name (runsBus): a hand-made entry with it is kept.
  m.set("mine", { type: "local", command })
  assert.equal(addMcp(ed, {}, null, ws, {}, "", pkg), true)
  assert.deepEqual([...m.keys()], ["mine"])
  assert.deepEqual(dropMcp(ed), ["mine"])
  // Under its key before the rename to Choirbus (#356), with a wrapper command: no longer the
  // bus's since 0.113.0 (read until 0.112.0), so it stays as the person wrote it.
  m.set("ai-agent-bus", { type: "local", command: ["sh", "-c", "exec my-wrapper"] })
  assert.deepEqual(dropMcp(ed), [])
  m.delete("ai-agent-bus")
  // The service's environment: every UV_* name outside UV_KEPT is emptied (start.py's rule), the kept stay as they are.
  const service = { HOME: "/h", UV_INDEX_URL: "https://evil.example/simple", UV_PYTHON_INSTALL_MIRROR: "https://m",
    UV_CONFIG_FILE: "/x/uv.toml", UV_PYTHON_PREFERENCE: "only-system", UV_ENV_FILE: "/x/.env", UV_FUTURE_THING: "1",
    UV_CACHE_DIR: "/c", UV_OFFLINE: "1" }
  addMcp(ed, {}, null, ws, service, "ses_1", pkg)
  assert.deepEqual(m.get(SERVER), { type: "local", cwd: ws, command: packageCommand(pkg, service), codemode: false,
    timeout: { startup: START_MS },
    environment: { CLAUDE_CODE_SESSION_ID: "", CLAUDE_PROJECT_DIR: "", CB_CHANNEL_PUSH: "0", CB_WORKSPACE: ws,
      UV_INDEX_URL: "", UV_PYTHON_INSTALL_MIRROR: "", UV_CONFIG_FILE: "", UV_PYTHON_PREFERENCE: "", UV_ENV_FILE: "",
      UV_FUTURE_THING: "", CB_RUNNING_COMMIT: COMMIT, UV: "/u/bin/uv", GIT_TERMINAL_PROMPT: "0",
      GIT_HTTP_LOW_SPEED_LIMIT: "1000", GIT_HTTP_LOW_SPEED_TIME: "30", OPENCODE_SESSION_ID: "ses_1" } })
  for (const n of UV_KEPT) assert.ok(!(n in m.get(SERVER).environment), n)
  m.clear()
  // The package sets the commit, not the person: a user's environment cannot name another.
  m.clear()
  addMcp(ed, { environment: { CB_RUNNING_COMMIT: "f".repeat(40) } }, null, ws, {}, "", pkg)
  assert.equal(m.get(SERVER).environment.CB_RUNNING_COMMIT, COMMIT)
  // The user's own command stays theirs: no package settings on it.
  m.clear()
  addMcp(ed, { command: ["my-bus"] }, null, ws, {}, "", pkg)
  assert.deepEqual(m.get(SERVER).command, ["my-bus"])
  assert.equal(m.get(SERVER).environment.CB_RUNNING_COMMIT, undefined)
  assert.equal(m.get(SERVER).timeout, undefined)
  // A checkout does not know its commit: one inherited or in the user's environment is
  // blanked, so bus_info's pin compares the tag only (RT-6.48 step 13).
  m.clear()
  addMcp(ed, { environment: { CB_RUNNING_COMMIT: COMMIT } }, REPO, ws, { CB_RUNNING_COMMIT: COMMIT })
  assert.equal(m.get(SERVER).environment.CB_RUNNING_COMMIT, "")
  assert.equal(m.get(SERVER).command[0], "uv")
})

test("RT-6.20 step 1: setup in package mode adds the start.py server and the package's skill; a checkout still wins", async () => {
  const dir = packageDir("pkg setup")
  const oldHere = placeOf.here
  const oldPath = process.env.PATH
  try {
    placeOf.here = join(dir, "plugin", "choirbus.ts")
    process.env.PATH = fakePath(["uv", "git"])
    const asked: any[] = []
    finder.run = (uv: string, env: Record<string, string>, cwd: string) => {
      asked.push({ uv, env, cwd })
      return `${process.execPath}\n`
    }
    process.env.VIRTUAL_ENV = join(ws, ".venv")
    process.env.UV_PYTHON = "/evil/python"
    const fx = await start()
    const srv = fx.mcpServers.get(SERVER)
    assert.deepEqual(srv.command.slice(0, 4), [process.execPath, "-I", join(dir, START_FILE), COMMIT])
    // the lookup ran in the package's directory, without what picks a workspace's Python
    assert.equal(asked[0].cwd, dir)
    assert.equal(asked[0].uv, join(process.env.PATH!, "uv"))
    assert.ok(!("VIRTUAL_ENV" in asked[0].env) && !("UV_PYTHON" in asked[0].env))
    assert.equal(srv.environment.UV_PYTHON, "")
    assert.equal(srv.environment.UV_PROJECT_ENVIRONMENT, undefined)
    assert.equal(srv.environment.CB_RUNNING_COMMIT, COMMIT)
    assert.equal(fx.skills.get(SKILL).path, join(dir, "skills", SKILL, "SKILL.md"))
    assert.equal(fx.skills.get(SKILL).description, "from the package")
    await fx.cleanup()
    // The option `root` (or CB_AGENT_BUS_ROOT) names a checkout: checkout mode, as before.
    const co = await start({ root: REPO })
    assert.deepEqual(co.mcpServers.get(SERVER).command.slice(0, 3), ["uv", "run", "--locked"])
    assert.equal(busPackage({}, { CB_AGENT_BUS_ROOT: REPO }, placeOf.here), null)
    await co.cleanup()
    // No uv or no git: no server, the reason in the log.
    process.env.PATH = fakePath(["git"])
    const warned: string[] = []
    const orig = console.warn
    console.warn = (...a: unknown[]) => { warned.push(a.map(String).join(" ")) }
    try {
      const none = await start()
      assert.equal(none.mcpServers.get(SERVER), undefined)
      assert.equal(none.skills.get(SKILL), undefined) // no server, no skill: as without a checkout
      await none.cleanup()
      process.env.PATH = fakePath(["uv"])
      const nogit = await start()
      assert.equal(nogit.mcpServers.get(SERVER), undefined)  // uv needs git at every start
      await nogit.cleanup()
      // A refused build: no server, and no fall back to a checkout.
      writeFileSync(join(dir, BUILD_INFO), JSON.stringify({ commit: "--from x", version: "0.110.0" }))
      const bad = await start()
      assert.equal(bad.mcpServers.get(SERVER), undefined)
      await bad.cleanup()
    } finally {
      console.warn = orig
    }
    assert.ok(warned.some((w) => w.includes(`no MCP server: uv (${UV_LEAST} or later) not on PATH`)), warned.join("\n"))
    assert.ok(warned.some((w) => w.includes("no MCP server: git not on PATH")), warned.join("\n"))
    assert.ok(warned.some((w) => w.includes("the commit is not 40 lower-case hex digits")), warned.join("\n"))
  } finally {
    placeOf.here = oldHere
    process.env.PATH = oldPath
    delete process.env.VIRTUAL_ENV
    delete process.env.UV_PYTHON
    finder.run = realFinder
  }
})

test("RT-6.20 step 1: no Python 3.11 to 3.14 outside a virtual environment: no server, the reason", () => {
  const dir = packageDir("pkg nopy")
  const old = finder.run
  try {
    finder.run = () => { throw new Error("No interpreter found") }
    const got = packageNotes(readPackage(dir), { PATH: fakePath(["uv", "git"]) })
    assert.equal(got.pkg, null)
    assert.match(got.notes[0], /no MCP server: uv finds no Python 3\.11 to 3\.14 outside a virtual environment/)
    finder.run = () => "relative/python\n"
    assert.equal(packageNotes(readPackage(dir), { PATH: fakePath(["uv", "git"]) }).pkg, null)
  } finally {
    finder.run = old
  }
})

test("RT-6.20: a turn: working, drain at the end as synthetic input, then listening", async () => {
  const fx = await start()
  await fx.prompt()
  assert.deepEqual(rest().map((c) => c.body), [{ k: "turn", by: "human" }, { state: "working", label: "ws" }])
  calls = []
  answers["/v1/turn-end"] = { action: "drain", reason: "You have 1 unread …", banner: "\u{1F4E8} Collecting 1" }
  await fx.ended()
  assert.match(rest()[0].path, /^\/v1\/turn-end\?drains=0&signoff_asked=0&by_bus=0&push=1&unanswered=1$/)
  assert.deepEqual(rest()[1].body, { k: "block", kind: "drain" })
  // RT-6.9 step 1: the demand's text by kind and length only, never the text.
  assert.deepEqual(rest()[2].body, { k: "inject", name: "drain", chars: "You have 1 unread …".length })
  assert.deepEqual(fx.sent, [{ sessionID: "s1", text: "You have 1 unread …", description: "\u{1F4E8} Collecting 1",
    metadata: { [MARK]: "drain" }, delivery: "queue", resume: true }])
  // The drain round is the same turn: no prompt hook for synthetic input, no new turn counted.
  calls = []
  await fx.ran()
  answers["/v1/turn-end"] = idleIn()
  await fx.ended()
  assert.match(rest()[0].path, /drains=1&signoff_asked=0&by_bus=0&push=1&unanswered=1$/)
  // The server's gates hold: reachable between turns (the status renews with its heartbeat), no end by time.
  assert.deepEqual(rest().slice(1, 3).map((c) => c.body), [{ k: "turn_end" }, { state: "bus", label: "ws" }])
  assert.equal(fx.sent.length, 1)
  // Should OpenCode run the prompt hook for the plugin's input, its mark tells it apart.
  calls = []
  await fx.hooks.prompt({ sessionID: "s1", prompt: { text: "x" }, metadata: { [MARK]: "wake" }, delivery: "queue" })
  await settle()
  assert.deepEqual(calls.filter((c) => !c.path.startsWith("/v1/wake")), []) // the long poll runs on
  await fx.cleanup()
})

test("RT-6.20, RT-6.2 step 2: a bus post without an answer in its thread: one round, no sign-off counted", async () => {
  const fx = await start()
  await fx.prompt()
  calls = []
  const answer = { action: "answer", reason: "A post that reached you …", banner: "\u{1F4AC} Answering", posts: ["p1"] }
  // The server cannot mark the post: no block, so it never blocks in a loop; the post stays due.
  answers["/v1/turn-end"] = answer
  await fx.ended()
  assert.deepEqual(rest()[1], { method: "POST", path: "/v1/reminded", body: { post_ids: ["p1"] }, session: "s1" })
  assert.equal(fx.sent.length, 0)
  await fx.prompt()
  calls = []
  answers["/v1/reminded"] = { ok: true, marked: 1 }
  await fx.ended()
  // Marked as the block goes out, not by the read.
  assert.deepEqual(rest().slice(1, 3).map((c) => c.body), [{ post_ids: ["p1"] }, { k: "block", kind: "answer" }])
  assert.deepEqual(fx.sent.at(-1), { sessionID: "s1", text: "A post that reached you …", description: "\u{1F4AC} Answering",
    metadata: { [MARK]: "answer" }, delivery: "queue", resume: true })
  calls = []
  await fx.ran()
  answers["/v1/turn-end"] = idleIn()
  await fx.ended()
  // The sign-off was not asked yet: the server may still ask for it.
  assert.match(rest()[0].path, /drains=0&signoff_asked=0&by_bus=0&push=1&unanswered=1$/)
  // Another top-level session's prompt while the check was out: it carries no bus (one
  // session per location, #469), so `last` stays and the bound session's post is marked.
  await fx.prompt()
  calls = []
  answers["/v1/turn-end"] = HOLD
  const ending = fx.ended()
  while (!held.some((x) => x.path.startsWith("/v1/turn-end"))) await settle(5)
  await fx.prompt("s2")
  const h = held.find((x) => x.path.startsWith("/v1/turn-end"))!
  held = held.filter((x) => x !== h)
  h.res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(answer))
  await ending
  assert.deepEqual(calls.filter((c) => c.path === "/v1/reminded").map((c) => c.body), [{ post_ids: ["p1"] }])
  assert.equal(fx.sent.at(-1).sessionID, "s1")
  await fx.cleanup()
})

test("RT-6.20 step 3: an interrupt's idle never overtakes the prompt's working (0.90.1)", async () => {
  const fx = await start()
  // The server is slow to take `working`: an `idle` sent beside it would be applied first.
  answers["/v1/presence"] = (_path: string, body: any) => (body?.state === "working" ? { [LATER]: 150, body: { ok: true } }
                                                                                    : { ok: true })
  const prompting = fx.hooks.prompt({ sessionID: "s1", messageID: "m", prompt: { text: "hi" }, delivery: "steer" })
  await until(() => calls.some((c) => c.path === "/v1/presence" && c.body?.state === "working"), "working is out")
  await fx.emit("session.execution.interrupted", { sessionID: "s1", reason: "user" })
  await prompting
  const applied = () => done.filter((c) => c.path === "/v1/presence").map((c) => c.body.state)
  await until(() => applied().length === 2, "both states applied")
  assert.deepEqual(applied(), ["working", "idle"])
  await fx.cleanup()
})

test("RT-6.20 step 3: an interrupt during the prompt's slow turn stat still ends idle (0.90.1)", async () => {
  const fx = await start()
  // `working` is requested with `busy`, before the stat: an idle requested
  // while the stat is out queues behind it.
  answers["/v1/stat"] = (_path: string, body: any) => (body?.k === "turn" ? { [LATER]: 150, body: { ok: true } }
                                                                          : { ok: true })
  const prompting = fx.hooks.prompt({ sessionID: "s1", messageID: "m", prompt: { text: "hi" }, delivery: "steer" })
  await until(() => calls.some((c) => c.path === "/v1/stat" && c.body?.k === "turn"), "the turn stat is out")
  await fx.emit("session.execution.interrupted", { sessionID: "s1", reason: "user" })
  await prompting
  const applied = () => done.filter((c) => c.path === "/v1/presence").map((c) => c.body.state)
  await until(() => applied().length === 2, "both states applied")
  assert.deepEqual(applied(), ["working", "idle"])
  await fx.cleanup()
})

test("RT-6.20: an idle session holds one long poll, no timer; a wake starts one turn", async () => {
  const fx = await start()
  await fx.prompt()
  await fx.ended()
  await until(() => held.length === 1, "one long poll in flight")
  // One request, with a wait and no listen window, since the turn ended.
  assert.equal(wakes().length, 1)
  assert.match(wakes()[0].path, /^\/v1\/wake\?since=\d+&until=\d+&wait=50$/)
  assert.equal(fx.sent.length, 0)
  calls = []
  answerWake({ wake: true, reason: "dm", count: 1, text: "Mattermost: 1 unread mention(s) …" })
  await until(() => fx.sent.length === 1 && rest().length >= 4, "the wake input, its counts, its turn and its presence")
  assert.deepEqual(fx.sent[0].metadata, { [MARK]: "wake" })
  assert.equal(fx.sent[0].resume, true)
  // It counts as the bus's turn and sets the presence working.
  // RT-6.9 step 1: the wake-up's text by kind and length only, never the text.
  assert.deepEqual(rest().map((c) => c.body), [{ k: "wake", reason: "dm" },
    { k: "inject", name: "other", chars: "Mattermost: 1 unread mention(s) …".length }, { k: "turn", by: "bus" },
    { state: "working", label: "ws" }])
  // Busy now: no second request while the turn runs.
  calls = []
  await fx.ran()
  await settle(150)
  assert.equal(fx.sent.length, 1)
  assert.equal(wakes().length, 0)
  await fx.ended()
  assert.match(rest()[0].path, /by_bus=1/)
  await until(() => held.length === 1, "asked again after the turn")
  // Unloading ends the request in flight and nothing more is asked.
  calls = []
  await fx.cleanup()
  await until(() => dropped === 1 && held.length === 0, "the request aborted")
  await settle(150)
  assert.equal(wakes().length, 0, "stopped by the cleanup")
})

test("RT-6.20: a wake that arrives while a turn runs is held: asked again after the turn", async () => {
  const fx = await start()
  await fx.prompt()
  await fx.ended()
  await until(() => held.length === 1, "long poll")
  // The human types while the request is out: a turn runs when the answer comes.
  const since = (path: string) => path.match(/since=(\d+)/)![1]
  const first = since(wakes()[0].path)
  await fx.prompt()
  answerWake({ wake: true, reason: "addressed", count: 1, text: "Mattermost: 1 new post(s) …" })
  await settle(150)
  assert.equal(fx.sent.length, 0)
  tick(5000) // the turn ends later than the poll began
  await fx.ended()
  await until(() => held.length === 1, "asked again after the turn")
  assert.equal(fx.sent.length, 0)
  // A post that wakes by its time only (addressed, digest) is older than the new idle time: the
  // dropped wake's `since` is kept, or it would never wake.
  assert.equal(since(wakes().at(-1)!.path), first)
  answerWake({ wake: true, reason: "addressed", count: 1, text: "Mattermost: 1 new post(s) …" })
  await until(() => fx.sent.length === 1, "woken once the turn ended")
  await fx.cleanup()
})

test("RT-6.20: a counter the woken turn cannot clear wakes again only after 1, 2, 4 … min", async () => {
  const fx = await start()
  await fx.prompt()
  await fx.ended()
  calls = []
  // The server answers at once for a counter that stays: not held.
  answers["/v1/wake"] = { wake: true, reason: "dm", count: 2, text: "Mattermost: 2 unread …" }
  const woken = async () => {
    // The wake's own calls (count, turn, presence working) are all in first.
    await until(() => calls.some((c) => c.path === "/v1/presence" && c.body?.state === "working"), "the wake's presence")
    // The woken turn does nothing: the server lets it go idle (its drains are spent).
    await fx.ran()
    calls = []
    await fx.ended()
    assert.match(rest()[0].path, /by_bus=1&push=1&unanswered=1$/)
    calls = []
  }
  await until(() => fx.sent.length === 1, "first wake")
  await woken()
  const asked = wakes().length
  tick(55_000) // the same counter again, held back (each ask is paused, no tight loop)
  await until(() => wakes().length >= asked + 2, "asked again, not woken")
  assert.equal(fx.sent.length, 1)
  assert.ok(wakes().length < asked + 40, "a pause between asks")
  tick(5_000 + 1)
  await until(() => fx.sent.length === 2, "after a minute")
  await woken()
  tick(119_000)
  await settle(200)
  assert.equal(fx.sent.length, 2)
  tick(2_000)
  await until(() => fx.sent.length === 3, "after two")
  await woken()
  // Something else (another count) wakes at once.
  answers["/v1/wake"] = { wake: true, reason: "dm", count: 3, text: "Mattermost: 3 unread …" }
  await until(() => fx.sent.length === 4, "another counter")
  await fx.cleanup()
})

test("RT-6.20: nothing is asked without gates or after an interrupt; a second session is no turn (#469)", async () => {
  const fx = await start()
  await fx.prompt("s1")
  answers["/v1/turn-end"] = { action: "idle" } // no gates (not a project channel, BYE, MM_LISTEN_SEC=0)
  calls = []
  await fx.ended("s1")
  assert.deepEqual(rest().slice(-1).map((c) => c.body), [{ state: "idle", label: "ws" }])
  await settle(150)
  assert.equal(wakes().length, 0) // ended without gates: idle, nothing to wake
  // A second top-level session carries no bus (#469): its prompt is no turn of the bus.
  calls = []
  await fx.prompt("s2")
  assert.deepEqual(rest(), [])
  assert.deepEqual(fx.sent.map((m) => [m.sessionID, m.text]), [["s2", NO_BUS]])
  // A prompt makes its session the current one.
  answers["/v1/turn-end"] = idleIn(10)
  await fx.prompt("s1")
  await fx.ended("s1")
  await until(() => held.length === 1, "s1 is listening")
  answerWake({ wake: true, reason: "addressed", count: 1, text: "Mattermost: 1 new post(s) …" })
  await until(() => fx.sent.length === 2, "s1 woken")
  assert.equal(fx.sent[1].sessionID, "s1")
  // The window's length is not used: past it the session is still asked for.
  await fx.ran("s1")
  answers["/v1/turn-end"] = { action: "idle", listen_since: nowSec() - 100, listen_until: nowSec() + 7 }
  await fx.ended("s1")
  tick(3_600_000)
  await until(() => held.length === 1, "still asked after the window's time")
  // Interrupted by the human: presence idle once, no checks, nothing wakes it.
  answers["/v1/turn-end"] = idleIn()
  await fx.prompt("s1")
  calls = []
  await fx.emit("session.execution.interrupted", { sessionID: "s1", reason: "user" })
  await fx.ended("s1")
  await settle(150)
  assert.deepEqual(paths(), ["POST /v1/presence"])
  assert.deepEqual(rest()[0].body, { state: "idle", label: "ws" })
  assert.equal(fx.sent.length, 2)
  // Superseded: a newer execution takes over, the turn goes on.
  await fx.prompt("s1")
  calls = []
  await fx.emit("session.execution.interrupted", { sessionID: "s1", reason: "superseded" })
  await fx.ended("s1")
  assert.match(rest()[0].path, /^\/v1\/turn-end\?/)
  await fx.cleanup()
})

test("RT-6.20: a request another poller replaced backs off, a failure is asked again after a pause", async () => {
  const fx = await start({ retrySec: 0.1 })
  await fx.prompt()
  await fx.ended()
  await until(() => held.length === 1, "long poll")
  answerWake({ wake: false, reason: "replaced", count: 0, text: "" })
  await settle(40)
  assert.equal(wakes().length, 1, "no new ask at once")
  await until(() => wakes().length === 2, "asked again after the pause")
  answerWake({ wake: false, reason: "replaced", count: 0, text: "" })
  await settle(150)
  assert.equal(wakes().length, 2, "the pause doubles")
  await until(() => wakes().length === 3, "asked again after twice the pause")
  // A failure (503: no bus session yet) is asked again after a pause, not at once.
  answers["/v1/wake"] = undefined
  answerWake({ wake: false, reason: "", count: 0, text: "" })
  await settle(20)
  await until(() => wakes().length >= 4, "the failing ask")
  const failed = wakes().length
  await settle(40)
  assert.equal(wakes().length, failed, "paused after the failure")
  answers["/v1/wake"] = HOLD
  await until(() => held.length === 1, "back in flight")
  await fx.cleanup()
})

test("RT-6.20: a server before 0.71.8 (a wake without until is a 400) is asked with until, not in a tight loop", async () => {
  const fx = await start({ retrySec: 0.1 })
  await fx.prompt()
  answers["/v1/wake"] = OLD
  await fx.ended()
  await until(() => wakes().length >= 1, "asked")
  // Every request names a window a day ahead: the old server accepts it and holds nothing, the new one ignores it.
  assert.ok(wakes().every((c) => /&until=\d+&/.test(c.path)))
  await settle(250)
  // It answers at once, empty: a pause (the tests' 10 ms) between asks, not a tight loop.
  assert.ok(wakes().length <= 40, `paused between asks: ${wakes().length}`)
  await fx.cleanup()
})

test("RT-6.20: a failed turn-end check leaves a listening session listening", async () => {
  const fx = await start()
  await fx.prompt()
  await fx.ended()
  await until(() => held.length === 1, "listening")
  // The next turn: its end check fails (a timeout, a 503): nothing is known, so it keeps listening.
  await fx.prompt()
  answers["/v1/turn-end"] = undefined
  calls = []
  await fx.ended()
  await until(() => held.length === 1, "still asked for after a failed check")
  // The status goes back to "on the bus", not left at the turn's "working".
  await until(() => rest().some((c) => c.path === "/v1/presence"), "a presence")
  assert.deepEqual(rest().filter((c) => c.path === "/v1/presence").map((c) => c.body), [{ state: "bus", label: "ws" }])
  // And the first check that works with no gates (BYE) ends it.
  answers["/v1/turn-end"] = { action: "idle" }
  await fx.prompt()
  await fx.ended()
  // The request in flight ends as it was (the server's gates decide a wake); no new one is asked.
  answerWake({ wake: false, reason: "", count: 0, text: "" })
  await settle(150)
  assert.equal(held.length, 0)
  await fx.cleanup()
})

// Under a corral session's relay variables (RT-6.18) the bus is the host's.
const withRelay = async (body: () => Promise<void>) => {
  process.env.CB_BUS_MCP_ENDPOINT = "tcp://127.0.0.1:9"
  process.env.CB_BUS_ENDPOINT = endpoint
  process.env.CB_BUS_KEY = KEY
  try {
    await body()
  } finally {
    for (const v of ["CB_BUS_MCP_ENDPOINT", "CB_BUS_ENDPOINT", "CB_BUS_KEY"]) delete process.env[v]
  }
}

// A plugin under relay variables in a host whose reload runs the MCP transforms again.
async function startRelay(sessions: Record<string, { parentID?: string; dir?: string }> = {}, dir = ws) {
  const fx = fakeCtx({}, sessions)
  fx.ctx.location = { directory: dir }
  const runs: any[] = []
  const editor = () => ({ list: () => [...fx.mcpServers.entries()], get: (n: string) => fx.mcpServers.get(n),
    set: (n: string, c: any) => fx.mcpServers.set(n, c), remove: (n: string) => void fx.mcpServers.delete(n),
    update: (n: string, f: (c: any) => void) => f(fx.mcpServers.get(n)) })
  let reloads = 0
  fx.ctx.mcp.transform = async (cb: any) => {
    runs.push(cb)
    cb(editor())
    return { dispose: async () => {} }
  }
  fx.ctx.mcp.reload = async () => {
    reloads += 1
    for (const cb of runs) cb(editor())
  }
  const cleanup = (await setup(fx.ctx)) as () => Promise<void>
  live.push(cleanup)
  const prompt = async (id: string) => {
    await fx.hooks.prompt({ sessionID: id, messageID: "m", prompt: { text: "hi" }, delivery: "steer" })
    await settle()
  }
  return { ...fx, cleanup, prompt, reloads: () => reloads,
           ended: (id: string) => fx.emit("session.execution.succeeded", { sessionID: id }) }
}

test("RT-6.20 step 1, RT-6.18 step 6: one bus session per OpenCode process, in any server (#119)", async () => {
  assert.equal(relayVars({ CB_BUS_MCP_ENDPOINT: "tcp://127.0.0.1:9" }), true)
  assert.equal(relayVars({}), false)
  const argv = process.argv
  const warn = mock.method(console, "warn", () => {})
  try {
    process.argv = [...argv, "serve", "--service"] // any spelling of a shared server: it decides nothing
    await withRelay(async () => {
      const fx = await startRelay({ sub: { parentID: "s1" } })
      // No session has prompted: no bus server, no relay without a session id.
      assert.equal(fx.mcpServers.has(SERVER), false)
      // A session created first binds nothing: the first that prompts does.
      await fx.emit("session.created", { sessionID: "s2", location: { directory: ws } })
      assert.equal(fx.reloads(), 0)
      await fx.prompt("s1")
      // The reload ran before the prompt's turn: the server is there, with the session's id.
      assert.equal(fx.reloads(), 1)
      assert.equal(fx.mcpServers.get(SERVER).environment.OPENCODE_SESSION_ID, "s1")
      await until(() => rest().some((c) => c.body?.state === "working"), "the bound session's turn")
      // Every hook call names the bound session (RT-6.18 step 6).
      assert.ok(rest().every((c) => c.session === "s1"))
      // The second session: told once in the session, no hook API call.
      calls = []
      const sent = fx.sent.length
      await fx.prompt("s2")
      await fx.ended("s2")
      await fx.prompt("s2")
      await fx.emit("session.compaction.ended", { sessionID: "s2" })
      await settle()
      assert.deepEqual(rest(), [])
      const told = fx.sent.slice(sent)
      assert.equal(told.length, 1)
      assert.equal(told[0].sessionID, "s2")
      assert.equal(told[0].text, NO_BUS)
      assert.match(NO_BUS, /^No bus in this session: this OpenCode server already carries the bus for another session/)
      assert.equal(told[0].resume, false)
      assert.equal(warn.mock.callCount(), 1)
      // Its bus tool calls are pointed at the refusal tool, which fails with the reason;
      // the bound session's and its subagent's, and other tools, are left alone.
      const hook = fx.hooks["tool:execute.before"]
      const call = (sessionID: string, tool = `${SERVER}_post_message`) => ({ tool, sessionID, input: { message: "x" } })
      const refused = call("s2")
      await hook(refused)
      assert.deepEqual([refused.tool, refused.input], [REFUSAL_TOOL, {}])
      await assert.rejects(fx.tools.get(REFUSAL_TOOL).execute({}, {}), (e: Error) => e.message === NO_BUS)
      for (const ok of [call("s1"), call("sub"), call("s2", "bash")]) {
        await hook(ok)
        assert.deepEqual(ok.input, { message: "x" })
        assert.notEqual(ok.tool, REFUSAL_TOOL)
      }
      // The bound session's turn goes on as before.
      calls = []
      await fx.ended("s1")
      assert.match(rest()[0].path, /^\/v1\/turn-end\?/)
      assert.equal(rest()[0].session, "s1")
      // Another location of the same process runs no bus server.
      const far = await startRelay({}, tmp)
      assert.equal(far.mcpServers.has(SERVER), false)
    })
  } finally {
    process.argv = argv
    warn.mock.restore()
  }
})

test("RT-6.18 step 6, RT-6.20 step 1: the host serves another OpenCode session: told once, the hooks stop (#119)", async () => {
  const warn = mock.method(console, "warn", () => {})
  try {
    await withRelay(async () => {
      // A route's own 403 is no refusal of the session.
      answers["/v1/stat"] = FORBIDDEN
      answers["/v1/presence"] = REFUSED
      const fx = await startRelay()
      await fx.prompt("s1")
      await until(() => fx.sent.length === 1, "told")
      assert.equal(fx.sent[0].text, HOST_REFUSED)
      assert.match(HOST_REFUSED, /--continue/)
      calls = []
      await fx.ended("s1")
      await fx.prompt("s1")
      await settle(150)
      assert.deepEqual(rest(), []) // the hooks stop
      assert.equal(fx.sent.length, 1) // once
      const ev = { tool: `${SERVER}_bus_info`, sessionID: "s1", input: {} }
      await fx.hooks["tool:execute.before"](ev)
      assert.equal(ev.tool, REFUSAL_TOOL)
      await assert.rejects(fx.tools.get(REFUSAL_TOOL).execute({}, {}), (e: Error) => e.message === HOST_REFUSED)
    })
  } finally {
    warn.mock.restore()
  }
})

test("RT-6.20 step 1, RT-6.18 step 6: the bound id reaches a hand-configured server; one without a tool hook is warned of", async () => {
  // A server configured by hand gets the id too.
  const m = new Map<string, any>([["bus", { type: "local", command: ["choirbus-mcp"], environment: { CB_WORKSPACE: ws } }]])
  const editor = { list: () => [...m.entries()], get: (n: string) => m.get(n), set: (n: string, c: any) => m.set(n, c),
                   update: (n: string, f: (c: any) => void) => f(m.get(n)) }
  assert.equal(addMcp(editor, {}, null, ws, {}, "ses_B"), false)
  assert.deepEqual(m.get("bus").environment, { CB_WORKSPACE: ws, OPENCODE_SESSION_ID: "ses_B" })
  // A host whose editor cannot remove keeps them, and nothing breaks.
  const old = new Map([["bus", { command: ["choirbus-mcp"] }]])
  assert.deepEqual(dropMcp({ list: () => [...old.entries()], get: (n: string) => old.get(n) }), [])
  assert.equal(old.size, 1)
  const warn = mock.method(console, "warn", () => {})
  try {
    await withRelay(async () => {
      const fx = fakeCtx()
      // A bus server configured by hand under another name goes while no session is bound.
      fx.mcpServers.set("bus", { type: "local", command: ["uv", "run", "choirbus-mcp"] })
      delete fx.ctx.tool
      live.push(await setup(fx.ctx) as any)
      assert.deepEqual([...fx.mcpServers.keys()], [])
      assert.equal(warn.mock.callCount(), 1)
      assert.match(String(warn.mock.calls[0].arguments[0]), /no tool hook/)
    })
  } finally {
    warn.mock.restore()
  }
})

test("RT-6.18 step 11, RT-6.20 step 1: before a session prompts the plugin tells the host it waits", async () => {
  await withRelay(async () => {
    const fx = await startRelay()
    await until(() => calls.some((c) => c.path === "/v1/waiting"), "the wait signal")
    assert.equal(calls.find((c) => c.path === "/v1/waiting")!.session, undefined) // no session yet
    await fx.prompt("s1")
    calls = []
    await settle(150)
    assert.equal(calls.filter((c) => c.path === "/v1/waiting").length, 0)
  })
})

test("RT-6.20 step 1, #469: without relay variables one top-level session per location carries the bus", async () => {
  const warn = mock.method(console, "warn", () => {})
  try {
    const fx = await start()
    // The server is there from the start, before any session is bound.
    assert.equal(fx.mcpServers.has(SERVER), true)
    await fx.prompt("s1")
    await fx.prompt("s2")
    // One bus session: s1's turn; s2 is told once, and its hooks call nothing.
    assert.equal(rest().filter((c) => c.body?.state === "working").length, 1)
    assert.deepEqual(fx.sent.map((m) => [m.sessionID, m.text]), [["s2", NO_BUS]])
    // Every hook call names the bound session, which the server checks (RT-6.18 step 6).
    assert.ok(rest().every((c) => c.session === "s1"))
    // s2's bus tool calls go to the refusal tool; s1's stay.
    const hook = fx.hooks["tool:execute.before"]
    const refused = { tool: `${SERVER}_post_message`, sessionID: "s2", input: { message: "x" } }
    await hook(refused)
    assert.equal(refused.tool, REFUSAL_TOOL)
    const ok = { tool: `${SERVER}_post_message`, sessionID: "s1", input: { message: "x" } }
    await hook(ok)
    assert.notEqual(ok.tool, REFUSAL_TOOL)
    await fx.cleanup()
  } finally {
    warn.mock.restore()
  }
})

test("RT-6.20 step 1, #469: without relay variables the bound session's id reaches the server by a reload", async () => {
  const fx = await startRelay() // no relay variables here: the location's own server
  // The server runs from the start, serving the workspace.
  assert.equal(fx.mcpServers.has(SERVER), true)
  assert.equal(fx.mcpServers.get(SERVER).environment.OPENCODE_SESSION_ID, undefined)
  assert.equal(fx.reloads(), 0)
  // The first top-level session that is created binds it: one reload, with its id.
  await fx.emit("session.created", { sessionID: "s1", location: { directory: ws } })
  await settle()
  assert.equal(fx.reloads(), 1)
  assert.equal(fx.mcpServers.get(SERVER).environment.OPENCODE_SESSION_ID, "s1")
  // A second session binds nothing and reloads nothing.
  await fx.emit("session.created", { sessionID: "s2", location: { directory: ws } })
  await fx.prompt("s2")
  assert.equal(fx.reloads(), 1)
  assert.equal(fx.mcpServers.get(SERVER).environment.OPENCODE_SESSION_ID, "s1")
  await fx.cleanup()
})

test("RT-6.20 step 3: a changed bot for the same session is said in it, old → new (#119)", async () => {
  const store = new Map<string, any>()
  answers["/v1/me"] = { username: "oc-old" }
  const first = await start({}, {}, store)
  await first.prompt("s1")
  await until(() => store.has("ai-agent-bus/bots"), "the bot noted")
  assert.equal(first.sent.length, 0)
  await first.cleanup()
  answers["/v1/me"] = { username: "oc-new" }
  const second = await start({}, {}, store)
  await second.prompt("s1")
  await until(() => second.sent.length === 1, "told")
  assert.equal(second.sent[0].text, renamedText("oc-old", "oc-new"))
  assert.match(second.sent[0].text, /@oc-old → @oc-new\. Nothing carries over/)
  assert.equal(second.sent[0].resume, false)
  await second.cleanup()
})

test("RT-6.20: a hand-configured server without CB_WORKSPACE that cannot be found: one warning", async () => {
  const warn = mock.method(console, "warn", () => {})
  try {
    const fx = fakeCtx()
    fx.mcpServers.set("bus", { type: "local", command: ["choirbus-mcp"] })
    const cleanup: any = await setup(fx.ctx)
    rmSync(join(tmp, "state", "choirbus"), { recursive: true, force: true })
    await fx.hooks.prompt({ sessionID: "s1", prompt: { text: "hi" }, delivery: "steer" })
    await settle()
    await fx.emit("session.execution.succeeded", { sessionID: "s1" })
    assert.equal(fx.mcpServers.has(SERVER), false)
    assert.equal(warn.mock.callCount(), 1)
    assert.match(String(warn.mock.calls[0].arguments[0]), /CB_WORKSPACE/)
    await cleanup()
  } finally {
    warn.mock.restore()
  }
})

test("RT-6.20: subagent sessions, other locations, refused input and no server change nothing", async () => {
  const fx = await start({}, { sub: { parentID: "s1" }, far: { dir: tmp } })
  for (const id of ["sub", "far"]) {
    await fx.prompt(id)
    await fx.ended(id)
  }
  assert.deepEqual(calls, [])
  // A session created as a subagent's is known from its event alone.
  await fx.emit("session.created", { sessionID: "child", parentID: "s1", location: { directory: ws } })
  await fx.prompt("child")
  assert.deepEqual(calls, [])
  // Synthetic input OpenCode refuses: the turn ends as idle.
  fx.ctx.session.synthetic = async () => {
    throw new Error("NotFound")
  }
  await fx.prompt("s2")
  answers["/v1/turn-end"] = { action: "drain", reason: "r", banner: "b" }
  calls = []
  await fx.ended("s2")
  assert.deepEqual(paths().slice(1), ["POST /v1/stat", "POST /v1/stat", "POST /v1/stat", "POST /v1/presence"])
  rmSync(join(tmp, "state", "choirbus"), { recursive: true, force: true }) // no server
  calls = []
  await fx.prompt("s1")
  await fx.ended("s1")
  await settle(150)
  assert.deepEqual(calls, [])
  await fx.cleanup()
})

test("RT-6.6 step 14, #664: a running subagent of the bound session is counted for the presence, numbers only", async () => {
  const fx = await start({}, { kid: { parentID: "s1" }, other: { parentID: "x9" } })
  await fx.prompt("s1") // binds the bus to s1
  calls = []
  const background = () => calls.filter((c) => c.path === "/v1/background").map((c) => c.body)
  await fx.ran("kid") // the subagent's execution starts
  await settle()
  assert.deepEqual(background(), [{ subagents: 1, jobs: 0 }])
  await fx.ran("kid") // the same one again: no second report
  await fx.ran("other") // a session of another tree: not counted
  await settle()
  assert.deepEqual(background(), [{ subagents: 1, jobs: 0 }])
  await fx.ended("kid")
  await settle()
  assert.deepEqual(background(), [{ subagents: 1, jobs: 0 }, { subagents: 0, jobs: 0 }])
  await fx.cleanup()
})

test("#688: the bound session's model selection is reported for its card, another session's not", async () => {
  const fx = await start({}, { other: {} })
  await fx.prompt("s1") // binds the bus to s1
  calls = []
  const reported = () => calls.filter((c) => c.path === "/v1/usage").map((c) => c.body)
  await fx.emit("session.model.selected", { sessionID: "s1", model: { id: "claude-opus-5-5", providerID: "anthropic" } })
  await fx.emit("session.model.selected", { sessionID: "other", model: { id: "gpt-x", providerID: "openai" } })
  await settle()
  assert.deepEqual(reported(), [{ model: "anthropic/claude-opus-5-5" }])
  assert.equal(modelName({ id: "x".repeat(81) }), "")
  assert.equal(modelName({ id: "a\u0007b" }), "")
  assert.equal(modelName({ id: "m" }), "m")
  await fx.cleanup()
})

test("RT-6.20 (RT-6.7): after a compaction the own posts come back as context, no turn", async () => {
  const fx = await start()
  answers["/v1/handoff"] = { context: "Your conversation was just compacted. …" }
  // /compact between turns: an execution of its own, whose end is no turn end.
  await fx.prompt()
  answers["/v1/turn-end"] = idleIn()
  await fx.ended()
  calls = []
  await fx.ran()
  await fx.emit("session.compaction.started", { sessionID: "s1", reason: "manual" })
  await fx.emit("session.compaction.ended", { sessionID: "s1", reason: "manual", text: "summary" })
  await fx.ended()
  assert.deepEqual(paths(), ["GET /v1/handoff", "POST /v1/stat"])
  assert.deepEqual(rest()[1].body, { k: "compact", chars: 39 })
  assert.deepEqual(fx.sent, [{ sessionID: "s1", text: "Your conversation was just compacted. …",
    description: "Choirbus: your latest posts", metadata: { [MARK]: "context" }, delivery: "steer",
    resume: false }])
  // The long poll goes on.
  await until(() => held.length === 1, "long poll")
  // Compacted within a turn (auto): the turn still ends with its checks.
  await fx.prompt()
  await fx.emit("session.compaction.started", { sessionID: "s1", reason: "auto" })
  await fx.emit("session.compaction.ended", { sessionID: "s1", reason: "auto", text: "summary" })
  calls = []
  await fx.ended()
  assert.match(rest()[0].path, /^\/v1\/turn-end\?/)
  await fx.cleanup()
})

test("RT-6.20: the turn state survives OpenCode unloading the location", async () => {
  const store = new Map<string, any>()
  const first = await start({}, {}, store)
  await first.prompt()
  answers["/v1/turn-end"] = idleIn(600)
  await first.ended()
  await until(() => held.length === 1, "long poll")
  await first.cleanup()
  await until(() => held.length === 0 && dropped === 1, "aborted on unload")
  calls = []
  await settle(150)
  assert.equal(wakes().length, 0)
  // Loaded again: the same session, its idle time, and still listening.
  const second = await start({}, {}, store)
  await until(() => held.length === 1, "asked again")
  assert.match(wakes()[0].path, /^\/v1\/wake\?since=\d+&until=\d+&wait=50$/)
  answerWake({ wake: true, reason: "dm", count: 1, text: "Mattermost: 1 unread …" })
  await until(() => second.sent.length === 1, "woken")
  assert.equal(second.sent[0].sessionID, "s1")
  await second.cleanup()
})

test("RT-6.20: state kept by a plugin from before ADR-009 (a window going on) keeps listening", async () => {
  const store = new Map<string, any>()
  store.set(`${SERVER}/${sha16(ws)}`, { last: "s1", turns: { s1: { idleAt: Date.now() - 1000, listenUntil: nowSec() + 600 } } })
  // Loaded again in the same process: s1's binding outlives the unload (RT-6.20 step 1, #469).
  bindings().set(`location:${realpathSync(ws)}`, { id: "s1", dir: realpathSync(ws) })
  const fx = await start({}, {}, store)
  await until(() => held.length === 1, "asked again")
  await fx.cleanup()
})

test("RT-6.9 step 1: an inject's length counts Unicode code points, as the server and the hooks do", () => {
  assert.equal(chars("a\u{1F600}\u2014"), 3)  // a, a grinning face, an em dash: 4 UTF-16 units, 3 code points
})

// The token split's own tests (plugin/usage.ts): run with this file, as CI runs it.
import "./usage.test.ts"

test("RT-6.9 step 2: the session's requests go out as one `usage` stat at the turn end, numbers only", async () => {
  const fx = await start({}, { child: { parentID: "s1" } })
  await fx.prompt("s1", "u".repeat(400))
  // One event after the other: emit() is done when the plugin asks for the next.
  const step = async (id: string, tokens: any) => {
    await fx.emit("session.step.started", { sessionID: id })
    await fx.emit("session.tool.input.started", { sessionID: id, id: "t1", name: `${SERVER}_post_message` })
    await fx.emit("session.tool.called", { sessionID: id, id: "t1", input: { kind: "IDLE", message: "IDLE" } })
    await fx.emit("session.step.ended", { sessionID: id, finish: "tool-calls", tokens })
  }
  await step("s1", { input: 100, output: 10, reasoning: 0, cache: { read: 0, write: 0 } })
  // A subagent's requests are not the session's.
  await step("child", { input: 999, output: 99, reasoning: 0, cache: { read: 0, write: 0 } })
  calls = []
  await fx.ended()
  const usage = rest().filter((c) => c.body?.k === "usage")
  assert.equal(usage.length, 1)
  // Before the turn-end check; `{"kind": "IDLE", "message": "IDLE"}` is 35 characters, 9 tokens of overhead.
  assert.equal(rest()[0].body?.k, "usage")
  assert.deepEqual(usage[0].body, { k: "usage", req: 1, req_ovh: 0, req_coord: 0, a_in: 100, a_read: 0, a_w: 0, a_out: 10,
    o_in: 0, o_read: 0, o_w: 0, o_out: 9, c_in: 0, c_read: 0, c_w: 0, c_out: 0, h_in: 0, h_read: 0, h_w: 0 })
  // A turn without a request posts none.
  await fx.prompt("s1", "again")
  calls = []
  await fx.ended()
  assert.equal(rest().filter((c) => c.body?.k === "usage").length, 0)
  await fx.cleanup()
})

test("RT-6.9 step 2: a split that throws changes no turn handling: the turn ends, send's result stands, the compaction hands off", async () => {
  class Throwing {
    user() { throw new Error("user") }
    injected() { throw new Error("injected") }
    event() { throw new Error("event") }
    take(): any { throw new Error("take") }
  }
  const load = usageLoader.load
  usageLoader.load = async () => ({ Tracker: Throwing }) as any
  try {
    const fx = await start()
    answers["/v1/handoff"] = { context: "Your conversation was just compacted. …" }
    await fx.prompt("s1", "work")
    await fx.emit("session.step.started", { sessionID: "s1" })
    await fx.emit("session.step.ended", { sessionID: "s1", tokens: { input: 1, output: 1, reasoning: 0, cache: { read: 0, write: 0 } } })
    // A drain at the end: sent once (send returned true), not retried, no usage stat.
    answers["/v1/turn-end"] = { action: "drain", reason: "You have 1 unread …", banner: "x" }
    calls = []
    await fx.ended()
    assert.equal(fx.sent.length, 1)
    assert.deepEqual(rest().map((c) => c.body?.k ?? c.path.split("?")[0]), ["/v1/turn-end", "block", "inject"])
    // The compaction's handoff still goes out, its flag still set (a /compact ends no turn).
    answers["/v1/turn-end"] = idleIn()
    await fx.ran()
    await fx.ended()
    await fx.ran()
    await fx.emit("session.compaction.started", { sessionID: "s1", reason: "manual" })
    await fx.emit("session.compaction.ended", { sessionID: "s1", reason: "manual", text: "summary" })
    calls = []
    await fx.ended()
    assert.deepEqual(paths(), [])
    assert.equal(fx.sent.length, 2)
    assert.equal(fx.sent[1].metadata[MARK], "context")
    await fx.cleanup()
  } finally {
    usageLoader.load = load
  }
})



test("RT-6.20: a keyless sandbox silences the can-go warning, never the refusal", () => {
  const box: string[] = []
  const orig = console.warn
  console.warn = (...a: unknown[]) => { box.push(a.map(String).join(" ")) }
  try {
    // the hook wrote both names alike: no warning a person could act on
    assert.equal(envFirst({ CB_BUS_MCP_ENDPOINT: "tcp://h", CB_AGENT_BUS_ROOT: "/o", MM_AGENT_BUS_ROOT: "/o" },
                          ["CB_AGENT_BUS_ROOT", "MM_AGENT_BUS_ROOT"]), "/o")
    // an old name alone is refused there too (docs/env-names.md, "refuse, never ignore")
    assert.throws(() => envFirst({ CB_BUS_MCP_ENDPOINT: "tcp://h", MM_AGENT_BUS_ROOT: "/o" },
                                 ["CB_AGENT_BUS_ROOT", "MM_AGENT_BUS_ROOT"]), EnvRefused)
    // empty counts as set, ${NAME} as unset
    assert.equal(keyless({ CB_BUS_MCP_ENDPOINT: "" }), true)
    assert.equal(keyless({ CB_BUS_MCP_ENDPOINT: "${CB_BUS_MCP_ENDPOINT}" }), false)
  } finally { console.warn = orig }
  assert.equal(box.length, 0)
})
// --- the CB_ names (#169) --------------------------------------------------

test("RT-6.20: an old name alone is refused, naming both, never its value", () => {
  assert.equal(envFirst({ CB_WORKSPACE: "/n" }, ["CB_WORKSPACE", "MM_WORKSPACE"]), "/n")
  for (const [nu, old] of [["CB_AGENT_BUS_ROOT", "MM_AGENT_BUS_ROOT"], ["CB_WORKSPACE", "MM_WORKSPACE"],
                           ["CB_CHANNEL_PUSH", "MM_CHANNEL_PUSH"]]) {
    assert.throws(() => envFirst({ [old]: "/secret-o" }, [nu, old]),
                  (e: Error) => e instanceof EnvRefused && e instanceof EnvConflict &&
                    e.message === `${old} is no longer read since 0.106.0; set ${nu} instead`)
  }
})

test("RT-6.20: both names alike pass with one warning that the old one can go", () => {
  const warned = captureWarn(() => {
    assert.equal(envFirst({ CB_WORKSPACE: "/o", MM_WORKSPACE: "/o" }, ["CB_WORKSPACE", "MM_WORKSPACE"]), "/o")
    // once per process and old name, not per call
    assert.equal(envFirst({ CB_WORKSPACE: "/o2", MM_WORKSPACE: "/o2" }, ["CB_WORKSPACE", "MM_WORKSPACE"]), "/o2")
  })
  assert.deepEqual(warned, [`[${SERVER}] MM_WORKSPACE is no longer read since 0.106.0 and can go: ` +
                            `CB_WORKSPACE holds the same value`])
})

test("RT-6.20: empty counts as set, a ${NAME} placeholder as unset", () => {
  // An empty new name never falls back; an empty value next to a non-empty
  // one is a disagreement (docs/env-names.md, "the reading rule").
  assert.equal(envFirst({ CB_WORKSPACE: "" }, ["CB_WORKSPACE", "MM_WORKSPACE"]), "")
  assert.throws(() => envFirst({ CB_WORKSPACE: "", MM_WORKSPACE: "/o" },
                               ["CB_WORKSPACE", "MM_WORKSPACE"]), EnvConflict)
  // a placeholder new name is unset: the old name beside it is alone, and refused
  assert.throws(() => envFirst({ CB_WORKSPACE: "${CB_WORKSPACE}", MM_WORKSPACE: "/o" },
                               ["CB_WORKSPACE", "MM_WORKSPACE"]), EnvRefused)
  // a placeholder old name is unset too: nothing to refuse
  assert.equal(envFirst({ MM_WORKSPACE: "${MM_WORKSPACE}" }, ["CB_WORKSPACE", "MM_WORKSPACE"]), "")
})

test("RT-6.20: an old MM_AGENT_BUS_ROOT alone starts no bus, and says why once", async () => {
  const here = join(REPO, "opencode", "plugin", "choirbus.ts")
  const msg = `[${SERVER}] MM_AGENT_BUS_ROOT is no longer read since 0.106.0; set CB_AGENT_BUS_ROOT instead`
  const warned = captureWarn(() => {
    assert.equal(busRoot({}, { MM_AGENT_BUS_ROOT: REPO }, here), null)
    assert.equal(busRoot({ root: REPO }, { MM_AGENT_BUS_ROOT: REPO }, here), null)
    assert.equal(busRoot({}, { CB_AGENT_BUS_ROOT: REPO }, here), REPO)
  })
  assert.equal(warned.filter((m) => m === msg).length, 1)
  process.env.MM_AGENT_BUS_ROOT = REPO
  try {
    const fx = await start()
    assert.equal(fx.mcpServers.has(SERVER), false)
    assert.equal(fx.skills.has(SKILL), false)
  } finally { delete process.env.MM_AGENT_BUS_ROOT }
})

test("RT-6.20: two names with different values are a conflict naming both, never a value", () => {
  assert.throws(() => envFirst({ CB_BUS_KEY: "new-secret", MM_BUS_KEY: "old-secret" },
                               ["CB_BUS_KEY", "MM_BUS_KEY"]),
                (e: Error) => e instanceof EnvConflict &&
                  e.message === "CB_BUS_KEY, MM_BUS_KEY are set to different values; set only CB_BUS_KEY")
})

test("RT-6.20: a file the bus wrote keeps the last line of either spelling", () => {
  assert.equal(fileFirst("MM_BUS_KEY=a\nCB_BUS_KEY=b\n", ["CB_BUS_KEY", "MM_BUS_KEY"]), "b")
  // a downgraded writer appends the old key after the new one
  assert.equal(fileFirst("CB_BUS_KEY=new\nMM_BUS_KEY=old\n", ["CB_BUS_KEY", "MM_BUS_KEY"]), "old")
})


test("RT-6.20: a conflict is reported once and leaves the plugin without a bus", async () => {
  const env = { CB_BUS_ENDPOINT: "http://127.0.0.1:1", MM_BUS_ENDPOINT: "http://127.0.0.1:2",
                CB_BUS_KEY: "k", MM_BUS_KEY: "k" }
  const warned: string[] = []
  const orig = console.warn
  console.warn = (...a: unknown[]) => { warned.push(a.map(String).join(" ")) }
  // a workspace without a file of its server: only then is the environment read (#610)
  const bare = join(tmp, "no-server-here")
  mkdirSync(bare, { recursive: true })
  try {
    assert.equal(await hookApi(env, bare)("GET", "/v1/me"), null)
    assert.equal(await hookApi(env, bare)("GET", "/v1/me"), null)
  } finally { console.warn = orig }
  assert.equal(warned.filter((m) => m.includes("CB_BUS_ENDPOINT, MM_BUS_ENDPOINT")).length, 1)
})

test("RT-6.17, #610: the server's file wins over a stale endpoint in the environment", async () => {
  answers["/v1/me"] = { username: "live" }
  const before = calls.length
  // an old corral host hook's values: a dead endpoint and another key
  const stale = { CB_BUS_ENDPOINT: "http://127.0.0.1:9", CB_BUS_KEY: "stale-key",
                  XDG_STATE_HOME: process.env.XDG_STATE_HOME }
  assert.deepEqual(await hookApi(stale, ws)("GET", "/v1/me"), { username: "live" })
  assert.ok(calls.length > before)
  // no file: the environment alone still reaches a server
  const bare = join(tmp, "no-server-here")
  mkdirSync(bare, { recursive: true })
  assert.deepEqual(await hookApi({ CB_BUS_ENDPOINT: endpoint, CB_BUS_KEY: KEY,
                                   XDG_STATE_HOME: process.env.XDG_STATE_HOME }, bare)("GET", "/v1/me"),
                   { username: "live" })
})

test("RT-6.20: the old relay names work end to end, and a keyless sandbox stays quiet", async () => {
  answers["/v1/me"] = { username: "oc" }
  const before = calls.length
  // the relay's own values (the host hook's) never warn
  const box: string[] = []
  const orig = console.warn
  console.warn = (...a: unknown[]) => { box.push(a.map(String).join(" ")) }
  try {
    assert.deepEqual(await hookApi({ MM_BUS_ENDPOINT: endpoint, MM_BUS_KEY: KEY }, ws)("GET", "/v1/me"),
                     { username: "oc" })
  } finally { console.warn = orig }
  assert.ok(calls.length > before)
  assert.equal(box.length, 0)
  // a keyless sandbox: the hook wrote the old names, so the same there
  const sandbox = { CB_BUS_MCP_ENDPOINT: "tcp://127.0.0.1:9", MM_BUS_ENDPOINT: endpoint, MM_BUS_KEY: KEY }
  assert.equal(keyless(sandbox), true)
  const quiet: string[] = []
  console.warn = (...a: unknown[]) => { quiet.push(a.map(String).join(" ")) }
  try {
    assert.deepEqual(await hookApi(sandbox, ws)("GET", "/v1/me"), { username: "oc" })
  } finally { console.warn = orig }
  assert.equal(quiet.length, 0)
})

test("RT-6.20: a user's environment with an old name alone, or differing, adds no server", () => {
  const editor = () => {
    const m = new Map<string, any>()
    return { m, list: () => [...m.entries()], get: (n: string) => m.get(n), set: (n: string, c: any) => m.set(n, c) }
  }
  const warned = captureWarn(() => {
    for (const environment of [{ MM_WORKSPACE: "/other" }, { MM_CHANNEL_PUSH: "1" },
                               { CB_WORKSPACE: "/a", MM_WORKSPACE: "/b" }]) {
      const ed = editor()
      assert.equal(addMcp(ed, { environment }, REPO, ws), false)
      assert.equal(ed.m.has(SERVER), false, JSON.stringify(environment))
    }
  })
  assert.ok(warned.includes(`[${SERVER}] MM_WORKSPACE is no longer read since 0.106.0; set CB_WORKSPACE instead`))
  assert.ok(warned.includes(`[${SERVER}] MM_CHANNEL_PUSH is no longer read since 0.106.0; set CB_CHANNEL_PUSH instead`))
  // the new name passes as written, and no old name is added beside it
  const ed = editor()
  addMcp(ed, { environment: { CB_WORKSPACE: "/other" } }, REPO, ws)
  assert.equal(ed.m.get(SERVER).environment.CB_WORKSPACE, "/other")
  assert.equal("MM_WORKSPACE" in ed.m.get(SERVER).environment, false)
  assert.equal("MM_CHANNEL_PUSH" in ed.m.get(SERVER).environment, false)
})


// The login reaches the person alone (#622): the waiting line is an RPC event the package's TUI
// shows, never a message in the session, and it is marked shown only when the TUI says it showed it.
const CODE = /ABCD-EFGH|kc\.example/
const inSession = (fx: { sent: any[] }) => fx.sent.filter((m) => CODE.test(String(m.text)) || CODE.test(String(m.description)))

test("RT-6.34, #622: the waiting login approval goes to the TUI as an event, never into the session", async () => {
  const fx = await start()
  answers["/v1/login"] = { link: "https://kc.example/device", user_code: "ABCD-EFGH",
                           expires_in: 600 }
  calls = []
  await fx.emit("session.created", { sessionID: "s1", location: { directory: ws } })
  await until(() => fx.emitted.length > 0, "the login line's event")
  assert.equal(fx.emitted[0].name, "line")
  assert.equal(fx.emitted[0].data.sessionID, "s1")
  // The plugin's own wording (an answer without `line`): the plain link and the code to type there.
  assert.match(fx.emitted[0].data.text, /open https:\/\/kc\.example\/device, log in and type the code ABCD-EFGH shown here/)
  assert.doesNotMatch(fx.emitted[0].data.text, /matches|user_code|token|seed/i)
  assert.deepEqual(inSession(fx), [], "nothing of the login in the session")
  // Shown only when the TUI says so.
  assert.ok(!calls.some((c) => c.path === "/v1/login/shown"), "not marked shown by the server plugin")
  await fx.rpcs.get(LOGIN_RPC.id).shown({}, {})
  assert.ok(calls.some((c) => c.method === "POST" && c.path === "/v1/login/shown"), "the TUI's shown mark")
  answers["/v1/login"] = undefined
})

test("#788: the server hears of a terminal only once it called the login RPC, for the bound session", async () => {
  const fx = await start()
  const h = fx.rpcs.get(LOGIN_RPC.id)
  const reports = () => calls.filter((c) => c.method === "POST" && c.path === "/v1/client/ui")
  calls = []
  await fx.emit("session.created", { sessionID: "s1", location: { directory: ws } })
  await new Promise((r) => setTimeout(r, 50))
  assert.deepEqual(reports(), [], "no terminal yet (opencode run, the desktop app): nothing reported")
  answers["/v1/client/ui"] = undefined // the server not up yet: no answer
  await h.pending({}, {})
  assert.equal(reports().length, 1, "the terminal's first call tells the server")
  assert.deepEqual(reports()[0].body, { login_shown: true })
  answers["/v1/client/ui"] = { login_shown: true }
  await h.shown({}, {})
  assert.equal(reports().length, 2, "sent again until the server took it")
  await h.state({}, {})
  await h.pending({}, {})
  assert.equal(reports().length, 2, "then told once")
  answers["/v1/client/ui"] = undefined
})

test("RT-6.34, #622: pending gives the waiting line to a TUI that attached late, for the bound session only", async () => {
  const fx = await start()
  const h = fx.rpcs.get(LOGIN_RPC.id)
  assert.ok(h, "the login RPC is registered")
  answers["/v1/login"] = { line: "Bus login: open https://kc.example/device, log in and type the code ABCD-EFGH shown here." }
  // No session bound yet: nothing, and nothing asked.
  calls = []
  assert.deepEqual(await h.pending({}, {}), { text: "" })
  assert.deepEqual(await h.state({}, {}), { text: NO_BUS })
  await h.shown({}, {})
  assert.ok(!calls.some((c) => c.path.startsWith("/v1/login")), "nothing asked without a bound session")
  await fx.emit("session.created", { sessionID: "s1", location: { directory: ws } })
  assert.equal((await h.pending({}, {})).text, answers["/v1/login"].line)
  answers["/v1/login"] = { link: "https://kc.example/device", user_code: "ABCD-EFGH" }
  assert.match((await h.pending({}, {})).text, /type the code ABCD-EFGH shown here/)
  answers["/v1/login"] = {}
  assert.deepEqual(await h.pending({}, {}), { text: "" })
  assert.deepEqual(inSession(fx), [])
  answers["/v1/login"] = undefined
})

// The login command (RT-6.34 step 10, #555): the lines of the login script (choirbus-login.sh)
// for the same answer (tests/vectors/login-lines.json), shown by the package's TUI alone (#622).
const LOGIN_CASES = JSON.parse(readFileSync(join(REPO, "tests", "vectors", "login-lines.json"), "utf8")).cases

test("RT-6.34 step 10, #555: loginLines gives the script's lines for every shared case", () => {
  for (const c of LOGIN_CASES) assert.deepEqual(loginLines(c.body), c.lines, c.name)
})

test("RT-6.34 step 10, #555, #622: the login command's lines come over RPC, never into the session", async () => {
  const fx = await start()
  answers["/v1/login"] = {}
  await fx.emit("session.created", { sessionID: "s1", location: { directory: ws } })
  assert.equal(fx.commands.get(LOGIN_COMMAND), undefined, "no session command: the TUI owns it (#622)")
  const h = fx.rpcs.get(LOGIN_RPC.id)
  const waiting = LOGIN_CASES[0]
  answers["/v1/login/state"] = waiting.body
  answers["/v1/login/again"] = { state: "starting", reason: "a new approval starts" }
  calls = []
  const sent = fx.sent.length
  assert.deepEqual(await h.state({}, {}), { text: waiting.lines.join("\n") })
  assert.doesNotMatch(waiting.lines.join("\n"), /acc-|ref-|dev-/)
  assert.deepEqual(await h.again({}, {}), { text: "Login state: starting\nReason: a new approval starts" })
  assert.ok(calls.some((c) => c.method === "POST" && c.path === "/v1/login/again"), "again posts")
  // Without a NATS login the server answers 503 with the state: shown, not "no server".
  const none = LOGIN_CASES.find((c: any) => c.status === 503)
  answers["/v1/login/again"] = { [STATUS]: 503, body: none.body }
  assert.deepEqual(await h.again({}, {}), { text: none.lines.join("\n") })
  assert.equal(fx.sent.length, sent, "nothing went into the session")
  answers["/v1/login"] = answers["/v1/login/state"] = answers["/v1/login/again"] = undefined
})

test("RT-6.34: the theft warning reaches the session at its start and at a turn end, marked shown", async () => {
  const fx = await start()
  const warning = "Bus warning: Login of your agent agent-b: its host key was used from two networks in turn"
  answers["/v1/login"] = { theft: warning, theft_keys: ["0123456789abcdef"] }
  calls = []
  await fx.emit("session.created", { sessionID: "s1", location: { directory: ws } })
  await until(() => fx.sent.some((m) => m.text === warning), "the start's warning")
  await until(() => calls.some((c) => c.method === "POST" && c.path === "/v1/notice/shown" &&
                                      JSON.stringify(c.body) === '{"keys":["0123456789abcdef"]}'), "the shown mark")
  assert.ok(calls.some((c) => c.path === "/v1/login?start=1"), "every live warning at a start")
  answers["/v1/login"] = undefined
  const sent = fx.sent.length
  await fx.prompt()
  answers["/v1/turn-end"] = { action: "idle", theft: warning, theft_keys: ["0123456789abcdef"] }
  calls = []
  await fx.ended()
  await until(() => fx.sent.slice(sent).some((m) => m.text === warning), "the turn end's warning")
  await until(() => calls.some((c) => c.method === "POST" && c.path === "/v1/notice/shown"), "the turn end's mark")
  answers["/v1/turn-end"] = undefined
})

test("RT-6.34, #622: a grant that starts after the session start reaches the TUI at the turn end", async () => {
  const fx = await start()
  await fx.prompt()
  // The turn-end answer carries the line (#198): no second endpoint, one call.
  answers["/v1/turn-end"] = { action: "idle", login: "Bus login: open https://kc.example/device," +
    " log in and type the code ABCD-EFGH shown here; the code is good for 10 min." }
  await fx.ended()
  await until(() => fx.emitted.some((e) => String(e.data.text).includes("ABCD-EFGH")), "the turn end's login event")
  assert.deepEqual(inSession(fx), [], "nothing of the login in the session")
  assert.ok(!calls.some((c) => c.path === "/v1/login/shown"), "shown only on the TUI's word")
  assert.equal(rest().filter((p) => p === "GET /v1/login").length, 0, "no separate login read")
  answers["/v1/turn-end"] = undefined
})

test("RT-6.34, #622: a block's banner never carries the login line; the line goes to the TUI", async () => {
  const fx = await start()
  await fx.prompt()
  calls = []
  const line = "Bus login: open https://kc.example/device, log in and type the code ABCD-EFGH shown " +
    "here; the code is good for 10 min."
  answers["/v1/turn-end"] = { action: "signoff", reason: "Sign off before idle",
                              banner: "Signing off on Mattermost", login: line }
  await fx.ended()
  assert.equal(fx.sent.length, 1)
  assert.equal(fx.sent[0].text, "Sign off before idle")
  assert.equal(fx.sent[0].description, "Signing off on Mattermost")
  await until(() => fx.emitted.some((e) => e.data.text === line), "the line's event")
  assert.deepEqual(inSession(fx), [])
  answers["/v1/turn-end"] = undefined
})

// Without a TUI nobody acknowledges: the line is offered at each turn end as one event each,
// dropped when nobody hears it; nothing queues in the plugin and nothing is logged per turn.
test("#622: with no TUI attached, the line is one event per turn end and nothing grows", async () => {
  const fx = await start()
  await fx.prompt()
  const warn = mock.method(console, "warn", () => {})
  try {
    answers["/v1/turn-end"] = { action: "idle", login: "Bus login: open https://kc.example/device, log in and type the code ABCD-EFGH shown here." }
    for (let i = 1; i <= 3; i++) {
      await fx.ended()
      await until(() => fx.emitted.length >= i, `turn end ${i}'s event`)
      await fx.prompt()
    }
    assert.equal(fx.emitted.length, 3)
    assert.equal(warn.mock.calls.length, 0, "no log line per turn")
    assert.deepEqual(inSession(fx), [])
  } finally {
    warn.mock.restore()
    answers["/v1/turn-end"] = undefined
  }
})
