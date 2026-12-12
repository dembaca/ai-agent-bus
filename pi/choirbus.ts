// pi extension: Choirbus in pi sessions (RT-6.27 in
// docs/arc42/06-runtime-view.md; install: adapters/pi.md; ADR-009 phase 3).
// Written against pi-coding-agent 1.3.0: its docs/extensions.md and the
// declarations of `ExtensionAPI` and its events (dist/core/extensions/types.d.ts).
//
// Thin glue, as the OpenCode plugin (RT-6.20): the session's MCP server decides
// and words everything; this file turns pi's events into calls to the server's
// hook API (RT-6.17) and the server's answers into session input:
//   session_start       the MCP server (pi.registerMcpServer) and the long poll
//   before_agent_start  the server's instructions (GET /v1/instructions, asked
//                       lazily while missing, #153: pi drops an MCP server's own
//                       `instructions` with exposure direct) as a system prompt
//                       section
//   resources_discover  the skill
//   input               a human's prompt (any source but "extension") starts a
//                       turn: the counter, drain rounds and backoff afresh
//   agent_start         presence working (not awaited; the presence calls go
//                       one at a time, presenceQueue)
//   agent_settled       the final idle signal, not agent_end (which pi may
//                       follow with a retry, a compaction or queued input):
//                       GET /v1/turn-end → drain, answer (a bus post without
//                       a reply in its thread) or sign-off as a user message
//                       that starts the next run, else presence "on the bus"
//                       (the server's gates hold) or idle; aborted (Escape):
//                       idle, no checks, no wake-up until the human's next
//                       prompt (RT-6.9)
//   turn_end, agent_settled
//                       the context use (ctx.getContextUsage) → POST /v1/usage
//                       for the status (ADR-008), not awaited
//   session_compact     GET /v1/handoff → the own posts and the bus skill as
//                       context that starts no run, not shown (RT-6.7)
//   context, message_end
//                       the token split (RT-6.9 step 2): each request's
//                       messages as segments by category, its usage laid over
//                       them; POST /v1/stat {k: usage} at agent_settled, numbers
//                       only, changing nothing the model sees
//   one long poll       GET /v1/wake?wait=50 (ADR-009) from session_start to
//                       session_shutdown: a wake → pi.sendUserMessage, at once
//                       when idle, deliverAs "followUp" while a human's run
//                       goes (after its tools, never in a tool call); none
//                       while a run this extension started goes, nor while
//                       pi compacts (it refuses a prompt then)
//   session_shutdown    ends the poll (idempotent)
// It holds no token and no secret, writes no file, and fails open: without a
// server or a bus session every call comes back empty and nothing happens. It
// finds the server as the OpenCode plugin does: the helpers between the
// keep-in-step markers are that plugin's (opencode/plugin/choirbus.ts),
// copied, because pi loads a symlinked extension from the link's directory,
// where no relative import of the checkout resolves; pi/test/ compares the two.

import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent"
import { execFileSync } from "node:child_process"
import { createHash } from "node:crypto"
import { existsSync, lstatSync, readFileSync, realpathSync, statSync } from "node:fs"
import { homedir } from "node:os"
import { basename, delimiter, dirname, isAbsolute, join } from "node:path"
import { fileURLToPath } from "node:url"

export const SERVER = "choirbus"
export const SKILL = "choirbus"
const QUICK_MS = 3000
// /v1/turn-end reads several channels (the Stop hook's 8 s).
const SLOW_MS = 8000
// The long poll of /v1/wake: the server holds it WAIT_SEC (at most 55).
export const WAIT_SEC = 50
// After a failed or empty-handed poll, and the base of the pause after "replaced".
export const RETRY_SEC = 15

// The same unread counter, stall or reaction again after the turn it woke:
// wait 1, 2, 4 … min, at most 30.
export const WAKE_BACKOFF_MS = 60_000
export const WAKE_BACKOFF_MAX_MS = 30 * 60_000
// The long poll's read timeout is a margin above its wait (RT-6.17 step 7).
const READ_MARGIN_MS = 10_000
const REPLACED_MAX_MS = 60_000
// Nothing to ask for (aborted, a run of ours): asked again when something
// changes, at the latest after this.
const IDLE_PAUSE_MS = 60_000
// A message of ours whose run never came (pi refused it, which it reports as an
// extension error, not to the caller): poll again after this.
const OURS_MS = 60_000
// A compaction whose end never came (another extension cancelled it): poll
// again after this.
const COMPACT_MAX_MS = 10 * 60_000
// The texts of ours the token split recognizes in the context: the latest.
const OURS_KEPT = 256
// pi's per-request timeout for the bus tools (s; its default is 60):
// wait_for_events waits 60 s by default and may be asked for more.
export const MCP_TIMEOUT_SEC = 180
// The context use is reported when it moved a point, else at most once a
// minute, as the status line helper does (RT-6.10 step 3).
export const USAGE_EVERY_MS = 60_000

// The tests' seams: the environment, where this file lies, the poll's timing.
export type Deps = { env?: Env; here?: string; waitSec?: number; retrySec?: number }

type Env = Record<string, string | undefined>

type Json = Record<string, any>

// keep-in-step: from here to the end marker, the same text in
// opencode/plugin/choirbus.ts and pi/choirbus.ts
// (pi/test/ compares them; RT-6.20 step 2, RT-6.27 step 2).

// The CB_ names (docs/env-names.md, #169): the reading rule of the bus's page,
// after its fallbacks went in REMOVAL ("refuse, never ignore"). A person's
// setting is read under its new name only: its old name set without the new one
// is an EnvRefused naming both, never a value, and the plugin does not start the
// bus; both set to the same value pass with one warning per process that the old
// name can go (none in a keyless sandbox, whose host hook wrote them). The
// relay's internal values, which the host hook writes, still take the old name
// when only it is set, without a warning: a value the bus wrote itself is no
// setting a person could lose. An unexpanded ${NAME} counts as unset; an empty
// value counts as set, so an empty new name never falls back; two names with
// different values are an EnvConflict naming both, never a value. Either is
// reported once per process (the plugin then behaves as without a bus). A file
// the bus wrote keeps the last line of either spelling, nothing refuses.
const PLACEHOLDER = /^\$\{[A-Za-z_][A-Za-z0-9_]*\}$/
const warned = new Set<string>()
const conflictsWarned = new Set<string>()
export const REMOVAL = "0.106.0"

export class EnvConflict extends Error {}
// An old name set without its new one: refused, never ignored.
export class EnvRefused extends EnvConflict {}

export function envFirst(env: Env, names: readonly string[], internal = false): string {
  const found = names
    .map((n) => [n, env[n]] as const)
    .filter(([, v]) => v !== undefined && !PLACEHOLDER.test(v as string))
  if (!found.length) return ""
  if (new Set(found.map(([, v]) => v)).size > 1) {
    throw new EnvConflict(`${found.map(([n]) => n).join(", ")} are set to different values; ` +
                          `set only ${names[0]}`)
  }
  const [from, value] = found[0]
  if (internal) return value as string
  if (from !== names[0]) {
    throw new EnvRefused(`${from} is no longer read since ${REMOVAL}; set ${names[0]} instead`)
  }
  for (const [old] of found.slice(1)) {
    if (keyless(env) || warned.has(old)) continue
    warned.add(old)
    console.warn(`[${SERVER}] ${old} is no longer read since ${REMOVAL} and can go: ` +
                 `${names[0]} holds the same value`)
  }
  return value as string
}

// The relay's values, which the host hook sets: the old name still read, never a warning.
export function relayEnv(env: Env, names: readonly string[]): string {
  return envFirst(env, names, true)
}

// A keyless sandbox: the host hook started the session's server and wrote the
// settings here, an older hook under the old names only (#169). As
// config.keyless_sandbox: an empty value counts as set, ${NAME} as unset.
export function keyless(env: Env): boolean {
  return ["CB_BUS_MCP_ENDPOINT", "MM_BUS_MCP_ENDPOINT"].some((n) => {
    const v = env[n]
    return v !== undefined && !PLACEHOLDER.test(v)
  })
}

export function reportConflict(e: EnvConflict): void {
  if (conflictsWarned.has(e.message)) return
  conflictsWarned.add(e.message)
  console.warn(`[${SERVER}] ${e.message}`)
}

// A setting of one of the bus's own files: the last line of either spelling
// wins (cli/choirbus-lib.sh's cb_kv and config.value read alike).
export function fileFirst(text: string, names: readonly string[]): string {
  let got = ""
  for (const line of text.split("\n")) {
    const i = line.indexOf("=")
    if (i > 0 && names.includes(line.slice(0, i))) got = line.slice(i + 1)
  }
  return got
}
function sha16(text: string): string {
  return createHash("sha1").update(text).digest("hex").slice(0, 16)
}

function real(dir: string): string | null {
  try {
    return realpathSync(dir)
  } catch {
    return null
  }
}

// The endpoint file of the workspace's MCP server (an OpenCode location, a pi
// session's directory), whose CB_WORKSPACE names that real directory (RT-6.17
// step 2; the name as cb_bus_file in cli/choirbus-lib.sh writes it). No session id, no other
// variable, no walk-up: inherited from a Claude Code shell, or a parent
// directory's file, they may name another session's server.
// The state folder (#356, session_file.STATE_DIR_NAMES and STATE_DIR_NAME): `choirbus` alone since
// 0.113.0; `mm-agent-bus`, written before 0.111.0, was read until 0.112.0. It counts only as a real
// directory of this user, which may be open to the group (a shell's `mkdir -p` under umask 002
// makes it 0775: session_file.written_dir_problem).
export const STATE_NAMES = ["choirbus"]
export const STATE_NAME = "choirbus"

const trustedDir = (dir: string, mask: number): boolean => {
  try {
    const st = lstatSync(dir)
    const uid = typeof process.geteuid === "function" ? process.geteuid() : st.uid
    return st.isDirectory() && st.uid === uid && (st.mode & mask) === 0
  } catch {
    return false
  }
}

export function busFile(env: Env, directory: string, prefix = "endpoint"): string | null {
  const base = env.XDG_STATE_HOME || join(env.HOME || homedir(), ".local", "state")
  const dir = real(directory)
  if (!dir) return null
  let best: string | null = null
  let bestAt = -1
  for (const name of STATE_NAMES) {
    if (!trustedDir(join(base, name), name === STATE_NAME ? 0 : 0o022)) continue
    const f = join(base, name, `${prefix}-${sha16(dir)}.env`)
    let at: number
    try {
      at = Math.floor(statSync(f).mtimeMs / 1000)
    } catch {
      continue
    }
    if (at > bestAt) [best, bestAt] = [f, at]
  }
  return best
}

// One call to the hook API; null for no server, no bus session or any failure.
// missing: called when no endpoint file is there. client: the harness session
// the caller speaks for, sent as CLIENT_HEADER (the host refuses another one's
// with 403 and client_session "refused", RT-6.18 step 6); forbidden: called then.
export const CLIENT_HEADER = "X-Bus-Client-Session"

// The keys of the theft warnings an answer carries (RT-6.34), strings only.
export const theftKeysOf = (r: any): string[] =>
  Array.isArray(r?.theft_keys) ? r.theft_keys.filter((k: unknown): k is string => typeof k === "string") : []

// The join command (RT-6.34 step 10, #555, #772): `/choirbus-join [again]` (`/choirbus-login` stays an
// alias for one release) shows this session's join and NATS login as cli/choirbus-login.sh prints it
// for Claude Code's `/choirbus:join`: only the named
// fields of the server's answer, never the answer itself, so nothing else it might carry is shown.
// tests/vectors/login-lines.json holds the lines all three must print for the same answer.
export const LOGIN_COMMAND = "choirbus-join"
export const LOGIN_ALIAS = "choirbus-login"
export const LOGIN_USAGE = `usage: /${LOGIN_COMMAND} [again]`
export const LOGIN_NO_SERVER = "No MCP server of this session answers, so its login state is not known here."
const LOGIN_STATES = new Set(["token", "waiting", "cooling", "error", "starting", "none"])

// One field as one printable line, as the script's jq: a number in whole units, a string as it is,
// control characters dropped, at most 300 characters; "" for anything else.
export function loginField(r: any, k: string): string {
  const v = r?.[k]
  const s = typeof v === "number" ? (Number.isFinite(v) ? String(Math.floor(v)) : "") : typeof v === "string" ? v : ""
  return Array.from(s.replace(/\p{Cc}/gu, "")).slice(0, 300).join("")
}

// One field of the answer's `join` object, strings only (a number is left out), as loginField cuts it.
function joinField(j: any, k: string): string {
  const v = j?.[k]
  return typeof v === "string" ? loginField({ [k]: v }, k) : ""
}

// The join command, as the server sends it (`line`); an older server sends none, so the build is
// taken from its note's version. The line needs uv and git.
function joinCommand(j: any): string {
  const line = joinField(j, "line")
  if (line) return line
  const ver = /choirbus@v([0-9][0-9.]*)#/.exec(joinField(j, "note"))?.[1] ?? "<version>"
  return `uvx --from 'git+https://github.com/dembaca/choirbus@v${ver}#subdirectory=mcp' choirbus join '<url>'`
}

// The join lines, before the login state; none when `join` is no object.
function joinLines(r: any): string[] {
  const j = r?.join
  if (typeof j !== "object" || j === null || Array.isArray(j)) return []
  const out: string[] = []
  const source = joinField(j, "source")
  const file = joinField(j, "file")
  const withLine = `Join with, in your own shell on this host: ${joinCommand(j)}`
  if (source === "file") out.push(`Join: from the join file${file ? ` (${file})` : ""}`)
  else if (source === "env") out.push("Join: from CB_JOIN_URL")
  else if (source === "none") out.push("Join: none yet. Get a join URL from the console's \"Add agent\".", withLine)
  for (const [k, label] of [["console", "Console"], ["home", "Home"], ["owner", "Owner"], ["reason", "Join refused"]]) {
    const v = joinField(j, k)
    if (!v) continue
    out.push(`${label}: ${v}`)
    if (k === "reason" && source !== "none") out.push(withLine)
  }
  return out
}

// The link and the code together, or neither: an https link and a device-flow code, as the
// server checked them; the person opens the link and types the code there.
function linkAndCode(r: any): string[] {
  const link = loginField(r, "link")
  const code = loginField(r, "code")
  if (!/^https:\/\/\S+$/.test(link) || !/^[A-Za-z0-9]{4,10}(-[A-Za-z0-9]{4,10})?$/.test(code)) return []
  return [`Link: ${link}`, `Code: ${code}`, "To approve: open the link, log in and type the code."]
}

// The lines for an answer of /v1/login/state or /v1/login/again; null without a known state.
export function loginLines(r: any): string[] | null {
  const state = loginField(r, "state")
  if (!LOGIN_STATES.has(state)) return null
  const out = [...joinLines(r), `Login state: ${state}`]
  const who = typeof r?.logged_in_as === "string" ? loginField(r, "logged_in_as") : ""
  if (who) out.push(`Logged in as: ${who}`)
  const reason = loginField(r, "reason")
  if (reason) out.push(`Reason: ${reason}`)
  const by = loginField(r, "by")
  if (by === "link") out.push("Approve at: this machine (the device login)")
  if (by === "approval") out.push("Approve at: the responsible human's direct message")
  out.push(...linkAndCode(r))
  const expires = loginField(r, "expires_in")
  if (/^[0-9]+$/.test(expires)) out.push(`Good for: ${expires} s`)
  const again = loginField(r, "again_in")
  if (/^[0-9]+$/.test(again)) out.push(`New approval possible in: ${again} s`)
  return out
}

// The command's text for its argument: the state, or a new approval with `again` (at most 4 an
// hour, never while one waits, a token is held or the cooldown runs: the server decides).
export async function loginCommand(bus: (method: "GET" | "POST", path: string, body?: Json) => Promise<Json | null>,
                                   args: string): Promise<string> {
  const arg = args.trim()
  if (arg !== "" && arg !== "again") return LOGIN_USAGE
  const r = arg === "again" ? await bus("POST", "/v1/login/again", {}) : await bus("GET", "/v1/login/state")
  if (r === null) return LOGIN_NO_SERVER
  return loginLines(r)?.join("\n") ?? "The MCP server gave no login state."
}

// Where this session's server answers (#610, RT-6.17): the file it writes first, since it names
// the server that runs now; the environment's CB_BUS_ENDPOINT/CB_BUS_KEY only without one, or
// with one that names neither. Since the plan B cutover only an old corral host hook sets those,
// and they name a dead endpoint. Endpoint and key always come from one place. null: no server
// (missing() is called when there is no file either), or a conflict in the environment's names.
export function busTarget(env: Env, directory: string,
                          missing: () => void = () => {}): { endpoint: string; key: string } | null {
  const f = busFile(env, directory)
  if (f) {
    try {
      const text = readFileSync(f, "utf8")
      const found = { endpoint: fileFirst(text, ["CB_BUS_ENDPOINT", "MM_BUS_ENDPOINT"]),
                      key: fileFirst(text, ["CB_BUS_KEY", "MM_BUS_KEY"]) }
      if (found.endpoint && found.key) return found
    } catch {
      return null
    }
  }
  try {
    const found = { endpoint: relayEnv(env, ["CB_BUS_ENDPOINT", "MM_BUS_ENDPOINT"]),
                    key: relayEnv(env, ["CB_BUS_KEY", "MM_BUS_KEY"]) }
    if (found.endpoint && found.key) return found
  } catch (e) {
    if (!(e instanceof EnvConflict)) throw e
    reportConflict(e)
    return null
  }
  if (!f) missing()
  return null
}

export function hookApi(env: Env, directory: string, missing: () => void = () => {},
                        client: { session?: () => string; forbidden?: () => void } = {}) {
  // signal: ends the call when it aborts (an unload, a shutdown), as the timeout does.
  return async (method: "GET" | "POST", path: string, body?: Json, ms = QUICK_MS, signal?: AbortSignal): Promise<Json | null> => {
    const target = busTarget(env, directory, missing)
    if (!target) return null
    const { endpoint, key } = target
    const session = client.session?.() || ""
    try {
      const res = await fetch(endpoint.replace(/\/$/, "") + path, {
        method,
        headers: { Authorization: `Bearer ${key}`, ...(body ? { "Content-Type": "application/json" } : {}),
                   ...(session ? { [CLIENT_HEADER]: session } : {}) },
        body: body ? JSON.stringify(body) : undefined,
        signal: signal ? AbortSignal.any([AbortSignal.timeout(ms), signal]) : AbortSignal.timeout(ms),
      })
      // Only the host's refusal of another session, not a route's own 403.
      if (res.status === 403 && (await res.json().catch(() => null))?.client_session === "refused") client.forbidden?.()
      if (res.status !== 200) {
        // A turn end without a bus session still carries the login line (#198, plan B):
        // the caller reads `login` and treats `error` as the failed check it is. The login
        // routes answer 503 without a NATS login in this session, with its state `none` and
        // the reason (RT-6.34 step 10): the login command shows them, not "no server".
        if (res.status === 503 && /^\/v1\/(turn-end|login\/(state|again))(\?|$)/.test(path))
          return (await res.json().catch(() => null)) as Json | null
        return null
      }
      return (await res.json()) as Json
    } catch {
      return null
    }
  }
}

// The presence, one call at a time (RT-6.20 step 3, RT-6.27 step 3): nothing
// waits for it unless it awaits the promise, and a state goes out only once the
// call before it has settled, so the server never sees a `working` after the
// `idle` that followed it. A state superseded while it waited is not sent.
export function presenceQueue(send: (state: string) => Promise<unknown>): (state: string) => Promise<void> {
  let chain: Promise<void> = Promise.resolve()
  let wanted = ""
  return (state: string) => {
    wanted = state
    chain = chain.then(async () => {
      if (wanted === state) await send(state)
    }).catch(() => {})
    return chain
  }
}

// The MCP server's Python environment (RT-6.20 step 1, RT-6.27 step 1): uv
// keeps a project's in <project>/.venv, which a read-only tree refuses (a
// corral read grant on a checkout, or the host copy), so it goes into
// the user's cache, one per tree (by its real path: one per release of the
// host copy). The tree stays untouched: with --locked uv only reads uv.lock,
// and the project goes in as an editable install that points at its sources.
export function venvDir(env: Env, root: string): string {
  const cache = env.XDG_CACHE_HOME || join(env.HOME || homedir(), ".cache")
  return join(cache, "mm-agent-bus", `venv-${sha16(real(root) || root)}`)
}

// Package mode (ADR-015 point 3; RT-6.20 step 1, RT-6.27 step 1): the package's
// directory carries build-info.json ({"commit", "version"}), which only
// scripts/pack-packages.sh writes and nothing commits, its start.py and its pins
// (pins.txt, build-pins.txt, both with hashes). start.py makes an environment of its
// own per commit (the owner's decision of 2026-12-03, bus ask n1:ai-agent-bus-dev:8036):
// the dependencies with --require-hashes, the project from the repository at that
// commit, never from a checkout: a tag's name can be pointed elsewhere, a commit cannot.
export const BUILD_INFO = "build-info.json"
export const PINS_FILE = "pins.txt"
export const BUILD_PINS_FILE = "build-pins.txt"
export const START_FILE = "start.py"
// The least uv with every flag start.py and its start use (measured for #464:
// `uv pip install --require-build-hashes` came with 0.13.0).
export const UV_LEAST = "0.13.0"
// The bound of a start in package mode (ms): a first one clones, builds and downloads.
export const START_MS = 180_000
const PKG_COMMIT = /^[0-9a-f]{40}$/
const PKG_VERSION = /^[0-9]+\.[0-9]+\.[0-9]+$/
// uv and python: the programs found for this start (packageNotes), "" in readPackage.
export type Pkg = { dir: string; commit: string; version: string; pins: string; buildPins: string; start: string;
  uv: string; python: string }

// A pins file that holds hashed pins; the reason when it does not.
function hashedPins(path: string): string {
  let text: string
  try {
    text = readFileSync(path, "utf8")
  } catch {
    return `${path} is missing: the package starts no server without its pins`
  }
  return text.includes("--hash=sha256:") ? "" : `${path} holds no hashed pin: the package starts no server without them`
}

// The package's build in `dir`: null without build-info.json or inside a checkout (a
// checkout is never a package: mcp/pyproject.toml beside the directory), the reason
// when it is refused (no server then: never a start without its commit or its pins).
export function readPackage(dir: string): Pkg | string | null {
  const info = join(dir, BUILD_INFO)
  if (!existsSync(info) || existsSync(join(dirname(dir), "mcp", "pyproject.toml"))) return null
  let data: any
  try {
    data = JSON.parse(readFileSync(info, "utf8"))
  } catch {
    return `${info} is not readable JSON`
  }
  const commit = data?.commit
  const version = data?.version
  if (typeof commit !== "string" || !PKG_COMMIT.test(commit)) return `${info}: the commit is not 40 lower-case hex digits`
  if (typeof version !== "string" || !PKG_VERSION.test(version)) return `${info}: the version is not x.y.z`
  const pins = join(dir, PINS_FILE)
  const buildPins = join(dir, BUILD_PINS_FILE)
  const start = join(dir, START_FILE)
  const why = hashedPins(pins) || hashedPins(buildPins)
  if (why) return why
  if (!existsSync(start)) return `${start} is missing`
  return { dir, commit, version, pins, buildPins, start, uv: "", python: "" }
}

// The commit's own environment in the user's cache, made by start.py once; an absolute
// path only (a relative XDG_CACHE_HOME or HOME counts as unset).
export function packageVenv(env: Env, commit: string): string {
  const abs = (p: string | undefined) => (p && isAbsolute(p) ? p : "")
  const cache = abs(env.XDG_CACHE_HOME) || join(abs(env.HOME) || homedir(), ".cache")
  return join(cache, "ai-agent-bus", "venvs", commit)
}

// The UV_* variables a uv call of the package keeps, the same set as start.py's
// UV_KEPT: where uv keeps its cache and its Pythons, how it talks to the network.
// Every other one (an index, pins, overrides, no hash checks, a config file, a Python
// preference, an env file, …) is emptied for the server and left out of the lookup.
export const UV_KEPT = ["UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_HTTP_TIMEOUT", "UV_HTTP_RETRIES",
  "UV_NATIVE_TLS", "UV_OFFLINE", "UV_NO_PROGRESS"]
const dropsUv = (name: string) => name.startsWith("UV_") && !UV_KEPT.includes(name)
// Variables that pick a Python environment, never inherited by the lookup.
const PY_SELECT = ["VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH"]

// The program on PATH (an absolute path), "" when none.
export function onPath(env: Env, name: string): string {
  for (const d of (env.PATH ?? "").split(delimiter).filter((x) => isAbsolute(x))) {
    if (existsSync(join(d, name))) return join(d, name)
  }
  return ""
}

// The interpreter start.py runs under: `uv python find --system`, never a virtual
// environment of the workspace or one VIRTUAL_ENV names; with no config, run in the
// package's directory, without the UV_* variables outside UV_KEPT (UV_PYTHON,
// UV_PYTHON_PREFERENCE, UV_ENV_FILE, …) and the Python-selecting ones. `finder` is the
// tests' to replace.
export const finder = {
  run: (uv: string, env: Record<string, string>, cwd: string): string =>
    execFileSync(uv, ["python", "find", "--no-config", "--no-project", "--system", ">=3.11,<3.15"],
                 { env, cwd, encoding: "utf8", timeout: 20_000, stdio: ["ignore", "pipe", "pipe"] }),
}
export function findPython(uv: string, env: Env, cwd: string): string {
  const clean: Record<string, string> = {}
  for (const [k, v] of Object.entries(env)) {
    if (v !== undefined && !dropsUv(k) && !PY_SELECT.includes(k)) clean[k] = v
  }
  try {
    const found = finder.run(uv, clean, cwd).trim().split(/\r?\n/).pop() ?? ""
    return isAbsolute(found) && existsSync(found) ? found : ""
  } catch {
    return ""
  }
}

// The start in package mode: start.py under that interpreter with -I (the workspace,
// the cwd, off its path, no PYTHON* variable), separate arguments, never through a
// shell. The last argument names what start.py runs, so the entry reads as the bus's
// server (runsBus).
export function packageCommand(pkg: Pkg, env: Env): string[] {
  return [pkg.python, "-I", pkg.start, pkg.commit, pkg.dir, packageVenv(env, pkg.commit), "choirbus-mcp"]
}

// What the package hands its server: the commit (bus_info's pin compares it, the
// server's start check holds it to the installed one); the uv it found (start.py's);
// git bounded, so a start without network ends with a reason, never a hang (no
// credential prompt, an abort below 1 kB/s for 30 s); and every UV_* variable of the
// session's environment outside UV_KEPT emptied, the rule start.py applies to its uv
// calls, which drop them.
export function packageEnv(pkg: Pkg, env: Env = {}): Record<string, string> {
  const emptied = Object.fromEntries(Object.keys(env).filter(dropsUv).map((n) => [n, ""]))
  return { ...emptied, CB_RUNNING_COMMIT: pkg.commit, UV: pkg.uv, GIT_TERMINAL_PROMPT: "0",
           GIT_HTTP_LOW_SPEED_LIMIT: "1000", GIT_HTTP_LOW_SPEED_TIME: "30" }
}

// The package's line for the person when it adds no server: a refused build, a
// program missing that every start needs, or no Python 3.11 to 3.14. Checkout mode
// (null) has none.
export function packageNotes(found: Pkg | string | null, env: Env): { pkg: Pkg | null; notes: string[] } {
  if (found === null) return { pkg: null, notes: [] }
  if (typeof found === "string") return { pkg: null, notes: [`${SERVER}: no MCP server: ${found}`] }
  const uv = onPath(env, "uv")
  const missing = [...(uv ? [] : [`uv (${UV_LEAST} or later)`]), ...(onPath(env, "git") ? [] : ["git"])]
  if (missing.length) {
    return { pkg: null, notes: [`${SERVER}: no MCP server: ${missing.join(" and ")} not on PATH, which the package's start needs`] }
  }
  const python = findPython(uv, env, found.dir)
  if (!python) {
    return { pkg: null, notes: [`${SERVER}: no MCP server: uv finds no Python 3.11 to 3.14 outside a virtual ` +
      "environment (`uv python install 3.13` installs one)"] }
  }
  return { pkg: { ...found, uv, python }, notes: [] }
}
// keep-in-step: end

// The long poll's wait in seconds, 10 to 55.
export function waitSec(sec: number = WAIT_SEC): number {
  return Math.min(55, Math.max(10, Number.isFinite(sec) && sec > 0 ? Math.floor(sec) : WAIT_SEC))
}

// The least pause after a failed poll: a server that is gone must not be
// asked in a tight loop. `timing` is the tests' to lower.
export const timing = { minRetrySec: 5 }

export function retryMs(sec: number = RETRY_SEC): number {
  return Math.max(timing.minRetrySec, Number.isFinite(sec) && sec > 0 ? sec : RETRY_SEC) * 1000
}

export function wakeBackoffMs(repeats: number): number {
  return Math.min(WAKE_BACKOFF_MS * 2 ** repeats, WAKE_BACKOFF_MAX_MS)
}

// The kinds of text put into the context the stats know (stats.INJECT_KINDS, RT-6.9 step 1);
// any other counts as "other". Only the kind and the length go to the server, never the text.
const INJECT_KINDS = new Set(["start", "check", "digest", "drain", "signoff", "listen", "idle", "compact", "wake"])
export function injectKind(name: string): string {
  return INJECT_KINDS.has(name) ? name : "other"
}

// A text's length in Unicode code points, as the server (Python's len) and the hooks
// (jq's length) count it; String.length would count UTF-16 units (RT-6.9).
// Counted without building an array: it runs over each request's whole context.
export function chars(text: string): number {
  let n = text.length
  for (let i = 0; i < text.length - 1; i++) {
    const hi = text.charCodeAt(i)
    if (hi >= 0xd800 && hi <= 0xdbff) {
      const lo = text.charCodeAt(i + 1)
      if (lo >= 0xdc00 && lo <= 0xdfff) {
        n -= 1 // a surrogate pair: one code point
        i += 1
      }
    }
  }
  return n
}

// ---- The token split (RT-6.9 step 2, ADR-017 method 1; issue #139 stage 2b) ----
// The rules of mcp/src/…/overhead.py over what pi shows an extension: the
// `context` event (the messages of each model request, without the system
// prompt and the tool docs) and the assistant message at `message_end` (its
// usage). In process and silent: nothing here adds text to the context, and
// only numbers go to the server (`usage`, once per settled run).
export const TASK = 0
export const OVERHEAD = 1
export const COORDINATION = 2
export const CHARS_PER_TOKEN = 4
export type Shares = [number, number, number]
const CATS = [TASK, OVERHEAD, COORDINATION]
// The bus's MCP server keys, for the count of a session's turns, also old ones: `ai-agent-bus`
// (before 0.111.0) and `mattermost-agent-bus` (before 0.96.0) stay here alone (#356's last step).
const BUS_KEYS = ["ai-agent-bus", "mattermost-agent-bus", "choirbus"]
// a2a.WORDS; HELLO, IDLE and BYE are overhead (overhead.OVERHEAD_WORDS).
const BUS_WORDS = new Set(["TASK", "DELEGATE", "ACK", "PROGRESS", "BLOCKED", "WAITING", "RESULT", "DONE", "NO",
  "CANCEL", "HELLO", "IDLE", "BYE", "HANDOVER", "ASSIGNMENTS"])
const OVERHEAD_WORDS = new Set(["HELLO", "IDLE", "BYE"])
const POSTING = new Set(["post_message", "reply_in_thread"])
const COORDINATING = new Set(["ask_human", "resolve_ask", "coordinator", "get_file", "attach", "get_thread",
  "list_recent"])
// a2a.word: the convention word a message starts with ("PR #12" is a RESULT).
const PR_FIRST = /^[^\p{L}\p{N}_@#]*PR\s*#\d+/iu
const FIRST = /^[^\p{L}\p{N}_@#]*([A-Z]{2,11})(?![A-Za-z])/u

export function busWord(message: string): string | null {
  if (PR_FIRST.test(message)) return "RESULT"
  const m = FIRST.exec(message)
  return m && BUS_WORDS.has(m[1]) ? m[1] : null
}

// pi names an MCP tool `mcp__<server>__<tool>`, everything but [A-Za-z0-9_]
// turned into `_` (pi-mcp createMcpToolName): the bus tool, or null.
const BUS_NAMES = new Set(BUS_KEYS.flatMap((k) => [k, k.replace(/[^A-Za-z0-9_]/g, "_")]))
export function busTool(name: string): string | null {
  const m = /^mcp__(.+?)__(.+)$/.exec(name)
  return m && BUS_NAMES.has(m[1]) ? m[2] : null
}
const isBus = (name: string) => busTool(name) !== null
// pi's read tool on the bus skill's folder (relative or absolute).
// The skill's folder under its name and, for the count of old sessions, its name before the
// rename to Choirbus (#356).
const SKILL_PATH = new RegExp(`(^|[/\\\\])skills[/\\\\](${SKILL}|ai-agent-bus)[/\\\\]`)
export const isWait = (name: string) => busTool(name) === "wait_for_events"

// A tool call and its result: a bus tool's category, reading the bus skill
// overhead, anything else task work.
export function toolCategory(name: string, args: unknown): number {
  if (!isBus(name)) {
    const path = (args as Json | null)?.path
    return name === "read" && typeof path === "string" && SKILL_PATH.test(path) ? OVERHEAD : TASK
  }
  const tool = busTool(name) ?? ""
  const a = (args && typeof args === "object" ? args : {}) as Json
  if (POSTING.has(tool)) {
    // The word as the agent passed it (`kind`), else the one the message starts with.
    let word = String(a.kind ?? "").trim().toUpperCase()
    if (!BUS_WORDS.has(word)) word = busWord(String(a.message ?? "")) ?? ""
    return OVERHEAD_WORDS.has(word) ? OVERHEAD : COORDINATION
  }
  return COORDINATING.has(tool) ? COORDINATION : OVERHEAD
}

const textOf = (content: unknown): string =>
  typeof content === "string" ? content
    : Array.isArray(content) ? content.map((c) => (c?.type === "text" ? String(c.text ?? "") : "")).join("")
      : ""
// JSON as Python's json.dumps(ensure_ascii=False) writes it (", " and ": "):
// the size overhead.py gives a tool call's input.
export function pyJson(v: unknown): string {
  if (v === null || v === undefined) return "null"
  if (Array.isArray(v)) return "[" + v.map(pyJson).join(", ") + "]"
  if (typeof v === "object") {
    return "{" + Object.entries(v as Json).map(([k, x]) => JSON.stringify(k) + ": " + pyJson(x)).join(", ") + "}"
  }
  if (typeof v === "boolean") return v ? "true" : "false"
  return JSON.stringify(v) ?? "null"
}
const callChars = (c: any) => chars(pyJson(c?.arguments ?? {}))

// overhead._events: a wait_for_events result (or one of its content blocks,
// an item each) as [overhead, task, coordination] characters. Each delivered
// post's body is coordination, a trusted human's task work; the server's own
// items, the JSON around the bodies, an empty result and what does not parse
// are overhead.
export function waitResult(body: string): Shares {
  const whole: Shares = [chars(body), 0, 0]
  let items: any
  try {
    items = JSON.parse(body)
    if (items && typeof items === "object" && !Array.isArray(items) && typeof items.result === "string") {
      items = JSON.parse(items.result)
    }
  } catch {
    return whole
  }
  if (items && typeof items === "object" && !Array.isArray(items) && "result" in items) items = items.result
  if (items && typeof items === "object" && !Array.isArray(items)) items = [items]
  if (!Array.isArray(items)) return whole
  let task = 0
  let coord = 0
  for (const item of items) {
    const post = item && typeof item === "object" ? item.post : null
    if (!post || typeof post !== "object" || Array.isArray(post) || (!post.id && item.kind !== "reaction")) continue
    const n = chars(String(post.message ?? ""))
    if (item.from_trusted_human === true) task += n
    else coord += n
  }
  return [Math.max(0, whole[0] - task - coord), task, coord]
}

// The context's segments in order (category, characters), as running sums.
export class Segments {
  ends = [0]
  cats = [TASK]
  sums: Shares[] = [[0, 0, 0]]
  fresh: Shares = [0, 0, 0] // the input since the last request, by category

  add(cat: number, n: number, isNew = true) {
    if (!(n > 0)) return
    const s = [...this.sums.at(-1)!] as Shares
    s[cat] += n
    this.ends.push(this.ends.at(-1)! + n)
    this.cats.push(cat)
    this.sums.push(s)
    if (isNew) this.fresh[cat] += n
  }
  addSplit(n: number, shares: Shares, isNew = true) {
    for (const cat of CATS) this.add(cat, n * shares[cat], isNew)
  }
  get total(): number {
    return this.ends.at(-1)!
  }
  // The characters of each category in the first q characters.
  before(q: number): Shares {
    if (q >= this.total) return [...this.sums.at(-1)!] as Shares
    let lo = 1
    let hi = this.ends.length - 1
    while (lo < hi) {
      const mid = (lo + hi) >> 1
      if (this.ends[mid] < q) lo = mid + 1
      else hi = mid
    }
    const out = [...this.sums[lo - 1]] as Shares
    out[this.cats[lo]] += q - this.ends[lo - 1]
    return out
  }
  shares(): Shares {
    const t = this.total
    return t ? this.sums.at(-1)!.map((x) => x / t) as Shares : [1, 0, 0]
  }
  driver(): Shares {
    const t = this.fresh[0] + this.fresh[1] + this.fresh[2]
    return t ? this.fresh.map((x) => x / t) as Shares : [1, 0, 0]
  }
}

// The extension's own custom messages: SERVER, and the name before the rename to Choirbus (#356)
// in a session an earlier release wrote: that session's history, not a setting, so it stays.
const OWN_TYPES = new Set([SERVER, "ai-agent-bus"])

const anyUsage = (u: any) => !!u && [u.input, u.output, u.cacheRead, u.cacheWrite].some((x) => Number(x) > 0)

// One request's context (the `context` event's messages) as segments: the
// texts the extension put in (`ours`, by text; its handoff is a custom message
// of SERVER) are overhead, bus tool calls and their results by the tool's
// category (a wait_for_events result by its items, waitResult), a compaction
// summary by the shares the context had before it, everything else task work.
export function contextSegments(messages: readonly any[], ours: (text: string) => number | undefined,
                                summary: Shares | null = null): Segments {
  const seg = new Segments()
  const tools = new Map<string, number>()
  for (const m of messages ?? []) {
    switch (m?.role) {
      case "user": {
        const text = textOf(m.content)
        seg.add(ours(text) ?? TASK, chars(text))
        break
      }
      case "custom":
        seg.add(OWN_TYPES.has(m.customType) ? OVERHEAD : TASK, chars(textOf(m.content)))
        break
      case "toolResult":
        if (isWait(String(m.toolName ?? ""))) {
          // One block, or one text block per item: each on its own.
          const blocks = Array.isArray(m.content) && m.content.length > 1 ? m.content.map((b: any) => textOf([b]))
            : [textOf(m.content)]
          for (const block of blocks) {
            const [o, t, c] = waitResult(block)
            seg.add(OVERHEAD, o)
            seg.add(TASK, t)
            seg.add(COORDINATION, c)
          }
        } else {
          seg.add(tools.get(m.toolCallId) ?? TASK, chars(textOf(m.content)))
        }
        break
      case "compactionSummary":
        seg.addSplit(chars(String(m.summary ?? "")), summary ?? [1, 0, 0])
        break
      case "branchSummary":
        seg.add(TASK, chars(String(m.summary ?? "")))
        break
      case "bashExecution":
        seg.add(TASK, chars(String(m.command ?? "")) + chars(String(m.output ?? "")))
        break
      case "assistant": {
        // Its text and thinking by the categories of its request's new input
        // (the driver); a request that cost nothing (an error) drove nothing.
        const driver = seg.driver()
        if (anyUsage(m.usage)) seg.fresh = [0, 0, 0]
        for (const c of Array.isArray(m.content) ? m.content : []) {
          if (c?.type === "toolCall") {
            const cat = toolCategory(String(c.name ?? ""), c.arguments)
            tools.set(c.id, cat)
            seg.add(cat, callChars(c), false)
          } else {
            seg.addSplit(chars(String(c?.text ?? c?.thinking ?? "")), driver, false)
          }
        }
        break
      }
      default:
        seg.add(TASK, chars(textOf(m?.content)))
    }
  }
  return seg
}

const TYPES = ["in", "read", "w", "out"] as const
export type Tokens = Record<(typeof TYPES)[number], number>
const zero = (): Tokens => ({ in: 0, read: 0, w: 0, out: 0 })
const tokens = (u: any): Tokens => ({ in: Number(u?.input) || 0, read: Number(u?.cacheRead) || 0,
                                      w: Number(u?.cacheWrite) || 0, out: Number(u?.output) || 0 })

// RT-6.9 step 2: one request's tokens by category. The input by position over
// the known segments (cache read the oldest, then cache write, then fresh
// input; 4 characters a token, scaled down when the segments are longer): the
// front they do not cover is pi's system prompt and tool docs, task work here
// (the server adds the bus's share of it). The output: the tool calls by their
// tool's category, the rest (text, thinking) by the driver. The fourth entry:
// of each input type the tokens the segments did not cover (amendment A6;
// within task work), where the server places the bus's fixed head.
export function requestSplit(usage: any, seg: Segments, message: any): [Tokens, Tokens, Tokens, Tokens] {
  const u = tokens(usage)
  const out: [Tokens, Tokens, Tokens, Tokens] = [zero(), zero(), zero(), zero()]
  const known = seg.total / CHARS_PER_TOKEN
  const total = u.read + u.w + u.in
  const scale = known ? Math.min(1, total / known) : 0
  const base = total - scale * known
  const at = (p: number): Shares => {
    if (p <= base || scale <= 0) return [Math.min(p, base), 0, 0]
    const c = seg.before((p - base) / scale * CHARS_PER_TOKEN)
    return [base + scale * c[TASK] / CHARS_PER_TOKEN, scale * c[OVERHEAD] / CHARS_PER_TOKEN,
            scale * c[COORDINATION] / CHARS_PER_TOKEN]
  }
  let lo: Shares = [0, 0, 0]
  let edge = 0
  for (const k of ["read", "w", "in"] as const) {
    out[3][k] = Math.max(0, Math.min(edge + u[k], base) - Math.min(edge, base))
    edge += u[k]
    const hi = at(edge)
    for (const c of CATS) out[c][k] = Math.max(0, hi[c] - lo[c])
    lo = hi
  }
  const calls: Shares = [0, 0, 0]
  for (const c of Array.isArray(message?.content) ? message.content : []) {
    if (c?.type === "toolCall") calls[toolCategory(String(c.name ?? ""), c.arguments)] += callChars(c) / CHARS_PER_TOKEN
  }
  const sum = calls[0] + calls[1] + calls[2]
  const fit = sum > u.out ? u.out / sum : 1
  const driver = seg.driver()
  for (const c of CATS) out[c].out = calls[c] * fit + (u.out - sum * fit) * driver[c]
  return out
}

const USAGE_MAX = 1e9
// The requests of a run summed; fields() is the `usage` stat: 18 integers,
// o_x + c_x <= a_x for each type x and h_x <= a_x - o_x - c_x for the input
// types, or null without a request.
export class Meter {
  req = 0
  reqOvh = 0
  reqCoord = 0
  all = zero()
  ovh = zero()
  coord = zero()
  front = zero()

  // One assistant message, with the segments of its request's context.
  add(message: any, seg: Segments | null) {
    if (message?.role !== "assistant" || !anyUsage(message.usage)) return
    const s = seg ?? new Segments()
    const split = requestSplit(message.usage, s, message)
    const u = tokens(message.usage)
    this.req += 1
    for (const k of TYPES) {
      this.all[k] += u[k]
      this.ovh[k] += split[OVERHEAD][k]
      this.coord[k] += split[COORDINATION][k]
      this.front[k] += split[3][k]
    }
    // A request whose new input held no task work: coordination when any of
    // it was, else overhead.
    const f = s.fresh
    if (!f[TASK] && f[COORDINATION]) this.reqCoord += 1
    else if (!f[TASK] && f[OVERHEAD]) this.reqOvh += 1
  }

  fields(): Json | null {
    if (!this.req) return null
    const n = (x: number) => Math.min(USAGE_MAX, Math.max(0, Math.round(x)))
    const out: Json = { req: n(this.req), req_ovh: n(this.reqOvh), req_coord: n(this.reqCoord) }
    for (const k of TYPES) {
      const a = n(this.all[k])
      const o = Math.min(n(this.ovh[k]), a)
      const c = Math.min(n(this.coord[k]), a - o)
      Object.assign(out, { [`a_${k}`]: a, [`o_${k}`]: o, [`c_${k}`]: c })
      if (k !== "out") out[`h_${k}`] = Math.min(n(this.front[k]), a - o - c)
    }
    return out
  }
}
// ---- end of the token split ----

// The bus checkout: CB_AGENT_BUS_ROOT, or the checkout this file really lies in
// (pi/; a symlink into ~/.pi/agent/extensions/ resolves). A conflict is reported
// once and the own checkout counts; the old MM_AGENT_BUS_ROOT alone is refused,
// reported once, and yields none: no MCP server, no bus (docs/env-names.md,
// "refuse, never ignore").
export function busRoot(env: Env, here: string): string | null {
  let configured = ""
  try {
    configured = envFirst(env, ["CB_AGENT_BUS_ROOT", "MM_AGENT_BUS_ROOT"])
  } catch (e) {
    if (!(e instanceof EnvConflict)) throw e
    reportConflict(e)
    if (e instanceof EnvRefused) return null
  }
  for (const dir of [configured, dirname(dirname(real(here) || here))]) {
    if (dir && existsSync(join(dir, "mcp", "pyproject.toml"))) return dir
  }
  return null
}

// Package mode (RT-6.27 step 1): CB_AGENT_BUS_ROOT names no checkout and the
// package's directory (the extension file's own) carries build-info.json. null:
// checkout mode, as before.
export function busPackage(env: Env, here: string): Pkg | string | null {
  let configured = ""
  try {
    configured = envFirst(env, ["CB_AGENT_BUS_ROOT", "MM_AGENT_BUS_ROOT"])
  } catch (e) {
    if (!(e instanceof EnvConflict)) throw e
    reportConflict(e)
    if (e instanceof EnvRefused) return null
  }
  if (configured && existsSync(join(configured, "mcp", "pyproject.toml"))) return null
  return readPackage(dirname(real(here) || here))
}

const shq = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`

// The registration secret for the server alone: pi runs an env value that
// starts with "!" as a command for that server's environment only, so the
// secret never enters pi's environment or the agent's shell. From
// MM_REG_SECRET_GOPASS (the gopass path, as the corral hooks read it), else
// MM_REG_SECRET_CMD (any command that prints it). Only the command goes into
// the config, never the secret. None under corral (CB_BUS_MCP_ENDPOINT, the old
// MM_ name still read): the
// host hooks registered the bot, the server is a relay (RT-6.18).
export function secretCommand(env: Env): string | null {
  try {
    if (relayEnv(env, ["CB_BUS_MCP_ENDPOINT", "MM_BUS_MCP_ENDPOINT"])) return null
  } catch (e) {
    if (!(e instanceof EnvConflict)) throw e
    reportConflict(e)
    return null  // a relay is there: the secret stays out of the config
  }
  const path = env.MM_REG_SECRET_GOPASS?.trim()
  if (path) return `!gopass show -o ${shq(path)}`
  const cmd = env.MM_REG_SECRET_CMD?.trim()
  return cmd ? `!${cmd}` : null
}

// The MCP server as pi.registerMcpServer takes it (an mcp.json entry). Its
// environment is pi's plus these: a Claude Code session's id and project,
// inherited when pi was started from its shell, would key the server's files
// on that session: blanked, and the workspace named, where the extension
// looks (RT-6.27 step 1, as RT-6.20 step 2). No channel push: Claude Code's.
// Its Python environment in the user's cache (venvDir). Its tools are declared
// to the model ("direct"), not left to codemode.
// session: the pi session's id (ctx.sessionManager.getSessionId()), as PI_SESSION_ID: the
// server ties its kept state to it across a restart (RT-6.2 step 9); blank without one, so
// an inherited value never names another session. It keys no file (RT-6.27 step 1).
// Package mode (root a Pkg): the package's start.py, which makes the commit's own
// environment with hashes once, the commit handed on, no project environment; pi's
// timeout bounds the first start too, and a failed one shows the reason in /mcp.
export function mcpConfig(root: string | Pkg, workspace: string, env: Env = {}, session = "") {
  const secret = secretCommand(env)
  const start = typeof root === "string"
    ? { args: ["run", "--locked", "--project", join(root, "mcp"), "choirbus-mcp"],
        // a checkout does not know its commit: an inherited one is blanked
        env: { UV_PROJECT_ENVIRONMENT: venvDir(env, root), CB_RUNNING_COMMIT: "" } }
    : { args: packageCommand(root, env).slice(1), env: packageEnv(root, env) }
  return {
    command: typeof root === "string" ? "uv" : root.python,
    args: start.args,
    // The two settings under their new names only (#169).
    env: { CLAUDE_CODE_SESSION_ID: "", CLAUDE_PROJECT_DIR: "", PI_SESSION_ID: session,
           CB_CHANNEL_PUSH: "0", CB_WORKSPACE: workspace,
           ...start.env, ...(secret ? { MM_REG_SECRET: secret } : {}) },
    cwd: workspace,
    exposure: "direct" as const,
    timeout: MCP_TIMEOUT_SEC,
    description: "Choirbus: post, reply, wait for events, ask a human (skill choirbus)",
  }
}

// The pi session's id, "" when the context has none (an older pi, a test).
function sessionId(c: any): string {
  try {
    const id = c?.sessionManager?.getSessionId?.()
    return typeof id === "string" ? id.trim().slice(0, 256) : ""
  } catch {
    return ""
  }
}

type Turn = {
  running: boolean // a run goes (agent_start until agent_settled)
  working: boolean // the presence the extension set last is "working"
  drains: number
  signoffAsked: boolean
  byBus: boolean
  aborted: boolean // until the human's next prompt: no checks, no wake-up
  listening: boolean // the server's gates held at the last turn end
  ours: number // epoch ms: a message of ours is out, its run not settled (0: none)
  idleAt: number // epoch ms: the last turn end, the long poll's `since`
  human: number // the human's prompts so far: a check they overtook is dropped
  wakeKey: string // the last wake-up's counter (reason:count), "" for new posts
  wakeRepeats: number
  wakeAfter: number // epoch ms: no wake-up for the same counter before
  usageCtx: number // the context % reported last (-1: none)
  usageAt: number
  compacting: number // epoch ms: pi compacts since (0: not)
}

export function create(pi: ExtensionAPI, deps: Deps = {}) {
  const env = deps.env ?? (process.env as Env)
  const here = deps.here ?? fileURLToPath(import.meta.url)
  // Package mode (build-info.json beside the extension) or a checkout (RT-6.27 step 1).
  const { pkg, notes: pkgNotes } = packageNotes(busPackage(env, here), env)
  const root = pkg || pkgNotes.length ? null : busRoot(env, here)
  const WAIT = waitSec(deps.waitSec)
  const RETRY = retryMs(deps.retrySec)
  const t: Turn = { running: false, working: false, drains: 0, signoffAsked: false, byBus: false, aborted: false,
    listening: false, ours: 0, idleAt: Date.now(), human: 0, wakeKey: "", wakeRepeats: 0, wakeAfter: 0,
    usageCtx: -1, usageAt: 0, compacting: 0 }
  let ctx: ExtensionContext | null = null
  let bus: ReturnType<typeof hookApi> = async () => null
  let uiReported = false // #788 (reportUi)
  let label = ""
  // The MCP instructions the server serves its model (RT-6.27, #153); "" while none came.
  let instructions = ""
  let ac: AbortController | null = null
  let closed = true

  const stat = (k: string, fields: Json = {}) => bus("POST", "/v1/stat", { k, ...fields })
  // A text the extension puts into the context, by kind and length only, never the text (RT-6.9 step 1).
  const inject = (name: string, text: string) => stat("inject", { name: injectKind(name), chars: chars(text) })
  // The token split (RT-6.9 step 2): the run's requests, the segments of the
  // request under way, the texts this extension put in (overhead: none of
  // them carries a post's body), the shares before the last compaction.
  const split = { meter: new Meter(), seg: null as Segments | null, ours: new Map<string, number>(),
                  summary: null as Shares | null, last: null as Shares | null }
  const ours = (text: string) => {
    split.ours.delete(text)
    split.ours.set(text, OVERHEAD)
    if (split.ours.size > OURS_KEPT) split.ours.delete(split.ours.keys().next().value!)
  }
  const usageStat = async () => {
    const fields = split.meter.fields()
    split.meter = new Meter()
    if (fields) await stat("usage", fields)
  }
  // One call at a time: an abort's `idle` never overtakes the run's `working`.
  const presence: (state: "working" | "idle" | "bus") => Promise<void> =
    presenceQueue((state) => bus("POST", "/v1/presence", { state, label }))
  const notify = (text: string) => {
    try {
      if (text && ctx?.hasUI) ctx.ui.notify(text, "info")
    } catch {
      // no UI: nothing to show
    }
  }

  // The NATS login approval waiting now, as one line in the TUI (#198): link and code
  // only, never a token; marked shown so a later turn's notice does not repeat it.
  // The waiting login line reaches the UI once, and is marked shown only after it did
  // (#198). At a session's start it comes from GET /v1/login, at a turn's end from the
  // turn-end answer, which carries the same line.
  const showLogin = async (line: string): Promise<void> => {
    if (!line || !ctx?.hasUI) return // no display, nothing to mark
    notify(line)
    await bus("POST", "/v1/login/shown", {})
  }

  // The theft warning of a copied login key (RT-6.34): the server's line for the human, by
  // notify() only (never into the model's context), marked shown with its keys once out.
  const showTheft = async (text: string, keys: string[]): Promise<void> => {
    if (!text || !keys.length || !ctx?.hasUI) return
    notify(text)
    await bus("POST", "/v1/notice/shown", { keys })
  }

  const loginLine = async () => {
    try {
      if (!ctx?.hasUI) return
      // start=1: every live theft warning, again at each session start while it lives (RT-6.34).
      const r = await bus("GET", "/v1/login?start=1")
      await showTheft(typeof r?.theft === "string" ? r.theft : "", theftKeysOf(r))
      const line = typeof r?.line === "string" ? r.line : ""
      if (line) {
        await showLogin(line) // the server's own wording (#198)
        return
      }
      const link = typeof r?.link === "string" ? r.link : ""
      const code = typeof r?.user_code === "string" ? r.user_code : ""
      if (!link || !code) return // the link and the code together: the person types the code there
      await showLogin(`Bus login: open ${link}, log in and type the code ${code} shown here.`)
    } catch {
      // no server yet: a later turn shows the same line
    }
  }

  // A user message of ours: at once when idle, else after the run's tools
  // (followUp), never into a tool call. pi reports a refusal as an extension
  // error, not here: OURS_MS bounds the wait for its run.
  const deliver = (text: string) => {
    t.ours = Date.now()
    ours(text)
    if (!ctx || ctx.isIdle()) pi.sendUserMessage(text)
    else pi.sendUserMessage(text, { deliverAs: "followUp" })
  }
  const compacting = () => t.compacting > 0 && Date.now() - t.compacting < COMPACT_MAX_MS

  // A pause the loop ends early when something changes (nudge).
  let poke: (() => void) | null = null
  const pause = (ms: number) =>
    new Promise<void>((resolve) => {
      const done = () => {
        clearTimeout(timer)
        if (poke === done) poke = null
        resolve()
      }
      const timer = setTimeout(done, ms)
      ;(timer as any).unref?.()
      poke = done
    })
  const nudge = () => poke?.()

  // ADR-008: the context use for the status, when it moved or once a minute.
  const usage = async () => {
    let u: any
    try {
      u = ctx?.getContextUsage()
    } catch {
      return
    }
    const pct = Number(u?.percent)
    if (u?.percent == null || !Number.isFinite(pct)) return
    const ctxPct = Math.min(100, Math.max(0, Math.round(pct)))
    if (Math.abs(ctxPct - t.usageCtx) < 1 && Date.now() - t.usageAt < USAGE_EVERY_MS) return
    t.usageCtx = ctxPct
    t.usageAt = Date.now()
    const size = Number(u.contextWindow)
    await bus("POST", "/v1/usage", { ctx: ctxPct, ...(Number.isInteger(size) && size > 0 ? { ctx_size: size } : {}) })
  }

  // The Stop hook's checks, asked of the server (RT-6.27 step 4; RT-6.2 steps 1–2).
  const turnEnded = async (aborted: boolean) => {
    t.running = false
    t.ours = 0
    if (aborted || t.aborted) {
      // The human stopped the run: no checks, no turn end (RT-6.9), no wake-up
      // until their next prompt.
      t.aborted = true
      if (t.working) {
        t.working = false
        await presence("idle")
      }
      await usage()
      return
    }
    t.idleAt = Date.now()
    const human = t.human
    // unanswered=1: a bus post without a reply in its thread blocks once (RT-6.2 step 2).
    const q = `drains=${t.drains}&signoff_asked=${+t.signoffAsked}&by_bus=${+t.byBus}&push=1&unanswered=1`
    const r = await bus("GET", `/v1/turn-end?${q}`, undefined, SLOW_MS)
    // The answer carries the waiting login line (#198): one call, no second endpoint.
    const login = typeof r?.login === "string" ? r.login : ""
    // And the theft warning for the human (RT-6.34).
    const theft = typeof r?.theft === "string" ? r.theft : ""
    const theftKeys = theftKeysOf(r)
    // The human typed meanwhile, or a wake-up went out: that run ends with its own check.
    if (t.human !== human || t.running || t.ours) return
    // The posts an answer names are marked only now that the block goes out, so
    // a dropped check leaves them due; an answer alone that cannot be marked
    // does not block, so a server that cannot mark never blocks in a loop.
    const posts = Array.isArray(r?.posts) ? r.posts : []
    const marked = posts.length > 0 && !!(await bus("POST", "/v1/reminded", { post_ids: posts }))
    // The same again: a prompt that came during the mark takes over.
    if (t.human !== human || t.running || t.ours) return
    if (r && (r.action === "drain" || (r.action === "answer" && marked) || r.action === "signoff")) {
      if (r.action === "drain") t.drains += 1
      else if (r.action === "signoff") t.signoffAsked = true
      await stat("block", { kind: r.action })
      await inject(r.action, String(r.reason))
      notify([String(r.banner || ""), login, theft].filter(Boolean).join("\n"))
      if (login && ctx?.hasUI) await bus("POST", "/v1/login/shown", {})
      if (theft && theftKeys.length && ctx?.hasUI) await bus("POST", "/v1/notice/shown", { keys: theftKeys })
      deliver(String(r.reason))
      return
    }
    if (r && !r.error) await stat("turn_end")
    await showLogin(login) // the line alone when nothing blocked the turn
    await showTheft(theft, theftKeys)
    // A window the server opened (RT-6.2 step 3) says its gates hold: reachable
    // between turns, for as long as the session lives (ADR-009). A failed check
    // changes nothing about that.
    if (r && !r.error) t.listening = (Number(r.listen_until) || 0) * 1000 > Date.now()
    t.working = false
    await (t.listening ? presence("bus") : presence("idle"))
    await usage()
    nudge()
  }

  // The listener (RT-6.27 step 5, ADR-009): one long poll of /v1/wake from
  // session_start to session_shutdown, renewed when it ends. The server
  // decides, by its gates; it only looks.
  // #788: whether pi's UI shows the login to the person (print and RPC mode have none), told to
  // the server from the session's start, again every RETRY until it took it (POST /v1/client/ui,
  // a route that needs no registered session): the server waits for it only a while after the
  // handshake (UI_WAIT_SEC), shorter than a long poll (iykn's read of #791).
  const reportUi = async (signal: AbortSignal): Promise<void> => {
    while (!uiReported && !closed && !signal.aborted) {
      uiReported = !!(await bus("POST", "/v1/client/ui", { login_shown: !!ctx?.hasUI }))
      if (!uiReported) await pause(RETRY)
    }
  }
  const listen = async (signal: AbortSignal) => {
    let replaced = 0
    while (!closed && !signal.aborted) {
      // Aborted by the human, a message of ours whose run has not settled, or
      // a compaction (pi refuses a prompt meanwhile).
      if (t.aborted || compacting() || (t.ours && Date.now() - t.ours < OURS_MS)) {
        await pause(t.aborted ? IDLE_PAUSE_MS : OURS_MS)
        continue
      }
      const asked = Date.now()
      const since = t.idleAt
      // `until` (a day ahead) is for a server before 0.71.8, as the OpenCode plugin sends it.
      const until = Math.floor(asked / 1000) + 86400
      const r = await bus("GET", `/v1/wake?since=${since}&until=${until}&wait=${WAIT}`, undefined,
                          WAIT * 1000 + READ_MARGIN_MS, signal)
      if (closed || signal.aborted) break
      if (!r) {
        await pause(RETRY) // no server, 503 (not registered yet), a failure
        continue
      }
      if (r.reason === "replaced") {
        // Another poller of the session took over: back off, or two replace each other.
        replaced += 1
        await pause(Math.min(RETRY * 2 ** (replaced - 1), REPLACED_MAX_MS))
        continue
      }
      replaced = 0
      if (!r.wake) {
        t.wakeKey = ""
        // An empty answer long before the wait ran out: a server that does not hold it.
        if (Date.now() - asked < (WAIT - 5) * 1000) await pause(RETRY)
        continue
      }
      // A poll that was out when one of these began: its answer is dropped.
      if (t.aborted || t.ours || compacting()) continue
      // New posts are counted since the last turn end; the counters, a stall
      // and reactions are not: the same one again backs off.
      const key = r.reason === "addressed" || r.reason === "digest" ? "" : `${r.reason}:${r.count}`
      const now = Date.now()
      if (key && key === t.wakeKey) {
        if (now < t.wakeAfter) {
          await pause(RETRY)
          continue
        }
        t.wakeRepeats += 1
      } else {
        t.wakeRepeats = 0
      }
      t.wakeKey = key
      t.wakeAfter = now + wakeBackoffMs(t.wakeRepeats)
      const idle = !t.running
      await stat("wake", { reason: String(r.reason || "") })
      await inject(r.reason === "digest" ? "digest" : "other", String(r.text))
      deliver(String(r.text))
      if (idle) {
        // The bus's turn keeps the drain rounds: only the human's next prompt
        // starts them afresh.
        t.byBus = true
        await stat("turn", { by: "bus" })
      }
    }
  }

  pi.on("session_start", async (_event, c) => {
    ctx = c
    const dir = real(c.cwd) || c.cwd
    label = basename(dir).slice(0, 64) // the presence label's limit (RT-6.17)
    bus = hookApi(env, dir)
    uiReported = false
    void loginLine() // a grant that is already waiting reaches the terminal (#198)
    // A new session reads the served text again: a reload may meet another mode (RT-6.12),
    // and before_agent_start asks lazily, so a server that is not up yet still counts.
    instructions = ""
    for (const note of pkgNotes) notify(`${note} (adapters/pi.md)`)
    const source = pkg ?? root
    if (source) {
      try {
        pi.registerMcpServer(SERVER, mcpConfig(source, dir, env, sessionId(c)))
      } catch (e) {
        notify(`${SERVER}: MCP server not registered: ${e instanceof Error ? e.message : String(e)}`)
      }
    }
    Object.assign(split, { meter: new Meter(), seg: null, summary: null, last: null })
    ac?.abort()
    ac = new AbortController()
    closed = false
    void reportUi(ac.signal)
    void listen(ac.signal)
  })

  // The package carries the skill in its own directory (scripts/pack-packages.sh).
  const skillRoot = root ?? pkg?.dir
  pi.on("resources_discover", () => (skillRoot ? { skillPaths: [join(skillRoot, "skills", SKILL)] } : undefined))

  // The instructions as a system prompt section, tagged with the server's name (RT-6.27,
  // #153): every run of the session carries them, as an MCP client that passes an MCP
  // server's instructions would. Asked lazily while they are missing — outside corral the
  // server starts after session_start — and a run that still has none drops the section, so
  // a reload into another mode cannot leave a stale one.
  pi.on("before_agent_start", async (event) => {
    if (!instructions) {
      const asked = await bus("GET", "/v1/instructions")
      instructions = typeof asked?.instructions === "string" ? asked.instructions : ""
    }
    if (instructions) event.systemPromptOptions.sections[SERVER] = instructions
    else delete event.systemPromptOptions.sections[SERVER]
  })

  // A human's prompt (RT-6.27 step 3): pi's own input from an extension, ours
  // included, is not one.
  pi.on("input", async (event, c) => {
    ctx = c
    if (event.source === "extension") return
    t.human += 1
    Object.assign(t, { aborted: false, drains: 0, signoffAsked: false, byBus: false, wakeKey: "", wakeRepeats: 0,
                       wakeAfter: 0 })
    await stat("turn", { by: "human" })
    nudge()
  })

  // Not awaited, here and at turn_end: pi waits for its handlers, and a run
  // must not wait for the bus.
  pi.on("agent_start", (_event, c) => {
    ctx = c
    t.running = true
    if (!t.working) {
      t.working = true
      void presence("working").catch(() => {})
    }
  })

  pi.on("turn_end", (_event, c) => {
    ctx = c
    void usage().catch(() => {})
  })

  // The token split: each request's context, then its answer's usage. Reads
  // only: the handler returns nothing, so pi sends the messages unchanged.
  pi.on("context", (event) => {
    try {
      split.seg = contextSegments(event.messages, (text) => split.ours.get(text), split.summary)
      split.last = split.seg.shares()
    } catch {
      split.seg = null // the split is an estimate: without it, the request counts as task work
    }
  })
  pi.on("message_end", (event) => {
    if ((event.message as any)?.role !== "assistant") return
    try {
      split.meter.add(event.message, split.seg)
    } catch {
      // as above
    }
    split.seg = null
  })

  // Not awaited: pi waits for its settle handlers, and the human must not.
  pi.on("agent_settled", (event, c) => {
    ctx = c
    void usageStat().catch(() => {})
    void turnEnded(Boolean(event.aborted)).catch(() => {})
  })

  // A compaction: no wake-up meanwhile (RT-6.27 step 5).
  pi.on("session_before_compact", (_event, c) => {
    ctx = c
    t.compacting = Date.now()
  })
  pi.on("session_compact_failed", (_event, c) => {
    ctx = c
    t.compacting = 0
    nudge()
  })

  // After a compaction: the own latest posts and the bus skill as context that
  // starts no run, not shown: the human needs neither in the terminal (RT-6.7).
  pi.on("session_compact", async (_event, c) => {
    ctx = c
    t.compacting = 0
    split.summary = split.last // the summary stands for the context it replaced
    nudge()
    const r = await bus("GET", "/v1/handoff")
    const text = String(r?.context || "")
    if (!text) return
    await stat("compact", { chars: text.length })
    try {
      pi.sendMessage({ customType: SERVER, content: text, display: false }, { triggerTurn: false })
    } catch {
      // the next turn goes without it
    }
  })

  // The join command (RT-6.34 step 10, #555), for the person at the machine: pi runs it at
  // once, also during a turn, and its lines go to ctx.ui.notify alone, never into the model's
  // context. Without a UI there is nowhere to show them: the log says the command ran.
  if (typeof (pi as any).registerCommand === "function") {
    // /choirbus-login is the old name of /choirbus-join, an alias for one release (#772).
    for (const name of [LOGIN_COMMAND, LOGIN_ALIAS]) {
      pi.registerCommand(name, {
        description: "This session's bus join and login: its state, a waiting approval's link and code, or a new approval (again)",
        getArgumentCompletions: (prefix: string) => ("again".startsWith(prefix.trim()) ? [{ value: "again", label: "again" }] : null),
        handler: async (args: string, c: any) => {
          const text = await loginCommand(bus, args)
          if (c?.hasUI) c.ui.notify(text, "info")
          else console.warn(`[${SERVER}] /${name} ran: no UI here to show the login state in`)
        },
      })
    }
  }

  pi.on("session_shutdown", () => {
    closed = true
    ac?.abort() // ends a long poll in flight
    nudge()
  })

  return { state: t }
}

export default function mattermostAgentBus(pi: ExtensionAPI) {
  create(pi)
}
