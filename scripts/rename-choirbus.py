#!/usr/bin/env python3
"""The rename to Choirbus, second step (#356): the mechanical part, as one rerunnable script.

    python3 scripts/rename-choirbus.py [--dry-run]

Moves the Python package (`mcp/src/choirbus`), the skill (`skills/choirbus`), the OpenCode
plugin and the pi extension (`choirbus.ts`) and the shell scripts (`bin/choirbus-<part>.sh`,
each old path left as a forwarding shim, so permission rules and status-line commands that
name it keep working), then rewrites the names in every tracked text file: the import name,
the console script, the plugin's, marketplace's, skill's and tools' names, the script paths
and the shell functions' prefix (`mm_` to `cb_`). Rerunning it on its own output changes
nothing; after a rebase it renames what came in under the old names.

Left alone: CHANGELOG.md (its entries say what each release did), the architecture decisions' and the legacy
documents' prose (only live paths change there), the Go services (the third step), the lock
files (`uv lock` makes them), and on any code line that already names `choirbus` beside an
old name, the old name: those are the lists that keep reading the old names (#356, first
step). Names on the wire (`mm-agent-*+jwt`, `urn:mm-agent-bus:…`), the state folder
`mm-agent-bus` and the `MM_*`/`CB_MM_*` settings are no rule here.

Prints the count of each old spelling before and after.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SELF = "scripts/rename-choirbus.py"
PARTS = ("lib", "listen", "login", "poll", "post", "status", "statusline", "sweep", "symbols",
         "unread", "unregister")
SOURCED = ("lib", "symbols")
MOVES = (("mcp/src/mattermost_ai_agent_bus", "mcp/src/choirbus"),
         ("skills/ai-agent-bus", "skills/choirbus"),
         ("opencode/plugin/mattermost-agent-bus.ts", "opencode/plugin/choirbus.ts"),
         ("pi/mattermost-agent-bus.ts", "pi/choirbus.ts"))
SHIM_MARK = "# The name before the rename to Choirbus (#356)"

# Files or trees no rule touches: the Go services (the third step), the CHANGELOG (its entries
# say what each release did, under the names of then), generated locks.
SKIP = re.compile(r"^(services/|CHANGELOG\.md$|.*\.lock$|.*package-lock\.json$|" + re.escape(SELF) + "$)")
# Prose that stays as written: only live paths change there.
PATHS_ONLY = ("docs/arc42/09-architecture-decisions.md", "docs/legacy-bot-setup.md",
              "docs/plan-b-piece-14.md")
PARTS_RE = "|".join(PARTS)

# Live paths: every file but the skipped ones.
PATH_RULES = (
    (re.compile(r"mcp/src/mattermost_ai_agent_bus\b"), "mcp/src/choirbus"),
    (re.compile(r"(?<![\w-]/)skills/ai-agent-bus(?![\w-])"), "skills/choirbus"),
    (re.compile(r"\b(opencode/plugin|pi)/mattermost-agent-bus\.ts"), r"\1/choirbus.ts"),
)
# The import name: everywhere outside the prose, also on the readers' lines.
IMPORT_RULES = (
    (re.compile(r"\bmattermost_ai_agent_bus\b"), "choirbus"),
)
# The names this release goes by; not applied to a code line that already names `choirbus`.
NAME_RULES = (
    (re.compile(r"\bmattermost-ai-agent-bus-mcp\b"), "choirbus-mcp"),
    (re.compile(r"mcp__plugin_ai-agent-bus_ai-agent-bus__"), "mcp__plugin_choirbus_choirbus__"),
    (re.compile(r"(?<![\w-])ai-agent-bus([@:])ai-agent-bus(?![\w-])"), r"choirbus\1choirbus"),
    (re.compile(r"/ai-agent-bus:login\b"), "/choirbus:login"),
    (re.compile(r'"skills" / "ai-agent-bus"'), '"skills" / "choirbus"'),
    (re.compile(r"\bchoirbus/skills/ai-agent-bus\b"), "choirbus/skills/choirbus"),
    (re.compile(r"(?<![\w-])mattermost-agent-bus\.ts\b"), "choirbus.ts"),
    (re.compile(rf"(?<![\w-])mm-agent-({PARTS_RE})\.sh\b"), r"choirbus-\1.sh"),
    (re.compile(r"(?<![\w-])mm-agent-\*\.sh\b"), "choirbus-*.sh"),
)
# One place each, as literal replacements (the old text, then the new): names a rule above
# would get wrong, and the lists that read the old names next to the new one.
LITERALS: dict[str, tuple[tuple[str, str], ...]] = {
    ".claude-plugin/plugin.json": (('"name": "ai-agent-bus"', '"name": "choirbus"'),
                                   ('"ai-agent-bus": {', '"choirbus": {')),
    ".claude-plugin/marketplace.json": (('"name": "ai-agent-bus"', '"name": "choirbus"'),),
    "skills/choirbus/SKILL.md": (("name: ai-agent-bus\n", "name: choirbus\n"),),
    "mcp/pyproject.toml": (
        ('name = "mattermost-ai-agent-bus"', 'name = "choirbus"'),
        ('choirbus-mcp = "choirbus.entry:main"',
         'choirbus-mcp = "choirbus.entry:main"\n'
         '# Its name before the rename to Choirbus (#356), for MCP configurations written by hand.\n'
         'mattermost-ai-agent-bus-mcp = "choirbus.entry:main"')),
    "console/server/pyproject.toml": (('"mattermost-ai-agent-bus",', '"choirbus",'),
                                      ("mattermost-ai-agent-bus = {", "choirbus = {")),
    "mcp/src/choirbus/pins.py": (('DIST = "mattermost-ai-agent-bus"', 'DIST = "choirbus"'),),
    "scripts/package-start.py": (('DIST = "mattermost-ai-agent-bus"', 'DIST = "choirbus"'),
                                 ('MARKER = ".ai-agent-bus-ready"', 'MARKER = ".choirbus-ready"')),
    "mcp/src/choirbus/server.py": (('_StrictServer("ai-agent-bus"', '_StrictServer("choirbus"'),),
    "mcp/src/choirbus/overhead.py": (('SKILL = "ai-agent-bus"', 'SKILL = "choirbus"'),
                                     ('SKILLS = (SKILL, "choirbus")', 'SKILLS = (SKILL, "ai-agent-bus")'),
                                     ("# The skill's names: today's and the one after the rename (#356).",
                                      "# The skill's names: today's and the one before the rename (#356)."),
                                     ('LISTENER = "choirbus-listen.sh"',
                                      'LISTENERS = ("choirbus-listen.sh", "mm-agent-listen.sh")'),
                                     ('\nLISTENERS = (', '\n# The listener under its name and under its name before the rename (#356).\nLISTENERS = ('),
                                     ("LISTENER in text", "any(s in text for s in LISTENERS)"),
                                     ('LISTENER in str(inp.get("command", ""))',
                                      'any(s in str(inp.get("command", "")) for s in LISTENERS)')),
    "opencode/plugin/usage.ts": (('export const SKILL = "ai-agent-bus"', 'export const SKILL = "choirbus"'),
                                 ('const SKILLS = [SKILL, "choirbus"]', 'const SKILLS = [SKILL, "ai-agent-bus"]'),
                                 ("// The skill's names: today's and the one after the rename to Choirbus (#356).",
                                  "// The skill's names: today's and the one before the rename to Choirbus (#356).")),
    "opencode/plugin/choirbus.ts": (
        ('export const SERVER = "ai-agent-bus"', 'export const SERVER = "choirbus"'),
        ('export const SKILL = "ai-agent-bus"', 'export const SKILL = "choirbus"'),
        ('export const MARK = "ai-agent-bus"', 'export const MARK = "choirbus"'),
        ('const SERVER_NAMES = new Set([SERVER, "choirbus"])', 'const SERVER_NAMES = new Set([SERVER, "ai-agent-bus"])'),
        ("// The names the bus's MCP server is known by: the one this plugin adds and the one after the\n"
         "// rename to Choirbus (#356), so an entry of a later release is the bus too.",
         "// The names the bus's MCP server is known by: the one this plugin adds and the one before the\n"
         "// rename to Choirbus (#356), so an entry configured by hand under the old name is the bus too."),
        ('REFUSAL_TOOL = "ai_agent_bus_not_in_this_session"', 'REFUSAL_TOOL = "choirbus_not_in_this_session"'),
        ('String(a).includes("choirbus-mcp"))',
         'String(a).includes("choirbus-mcp") || String(a).includes("mattermost-ai-agent-bus-mcp"))')),
    "mcp/tests/test_package_mode.py": (('name = "mattermost-ai-agent-bus"', 'name = "choirbus"'),
                                       ('"mattermost-ai-agent-bus": "9.9.9"', '"choirbus": "9.9.9"'),
                                       ('{"mattermost-ai-agent-bus": "1"}', '{"choirbus": "1"}')),
    # The MCP server's key and the skill's name where the documents name them.
    "scripts/pack-packages.sh": (('"$work/skills/ai-agent-bus" "$out/$dir/skills/ai-agent-bus"',
                                  '"$work/skills/choirbus" "$out/$dir/skills/choirbus"'),),
    "dev/vibe/entrypoint.sh": (('/repo/skills/ai-agent-bus "$VIBE_HOME/skills/ai-agent-bus"',
                                '/repo/skills/choirbus "$VIBE_HOME/skills/choirbus"'),),
    "dev/vibe/README.md": (("`/repo/skills/ai-agent-bus`", "`/repo/skills/choirbus`"),),
    "adapters/cursor.md": (("`.cursor/skills/ai-agent-bus/`", "`.cursor/skills/choirbus/`"),
                           ("`ai-agent-bus` one below", "`choirbus` one below"),
                           ('"ai-agent-bus": {', '"choirbus": {')),
    "adapters/vibe.md": (("~/.vibe/skills/ai-agent-bus", "~/.vibe/skills/choirbus"),
                         ("Load the `ai-agent-bus` skill", "Load the `choirbus` skill")),
    "adapters/claude.md": (("/path/to/ai-agent-bus/skills/ai-agent-bus \\", "/path/to/ai-agent-bus/skills/choirbus \\"),
                           ("~/.claude/skills/ai-agent-bus\n", "~/.claude/skills/choirbus\n"),
("Marketplaces → `ai-agent-bus`", "Marketplaces → `choirbus`"),
                           ("claude mcp add ai-agent-bus --", "claude mcp add choirbus --"),
                           ('{"marketplace": "ai-agent-bus", "plugin": "ai-agent-bus"}',
                            '{"marketplace": "choirbus", "plugin": "choirbus"}')),
    "adapters/codex.md": (("[mcp_servers.ai-agent-bus", "[mcp_servers.choirbus"),
                          ("'mcp_servers.ai-agent-bus.", "'mcp_servers.choirbus.")),
    "adapters/opencode.md": (("the MCP server `ai-agent-bus`", "the MCP server `choirbus`"),
                             ('"ai-agent-bus": {', '"choirbus": {'),
                             ("opencode mcp add ai-agent-bus ", "opencode mcp add choirbus ")),
    "adapters/pi.md": (("the MCP server `ai-agent-bus`", "the MCP server `choirbus`"),
                       ('"ai-agent-bus": {', '"choirbus": {')),
    "docs/arc42/06-runtime-view.md": (("adds the MCP server as `ai-agent-bus`", "adds the MCP server as `choirbus`"),
                                      ("registers the MCP server `ai-agent-bus`", "registers the MCP server `choirbus`"),
                                      ("a section tagged `ai-agent-bus`", "a section tagged `choirbus`"),
                                      ('`<channel source="plugin:ai-agent-bus:…">`',
                                       '`<channel source="plugin:choirbus:…">`')),
    "docs/env-names.md": (("`[ai-agent-bus] MM_", "`[choirbus] MM_"),),
    "dev/compose/opencode-469.sh": (("'ai_agent_bus_not_in_this_session'", "'choirbus_not_in_this_session'"),
                                    ("the tool ai-agent-bus_bus_info", "the tool choirbus_bus_info")),
    "mcp/src/choirbus/turnend.py": (("skill (ai-agent-bus) is", "skill (choirbus) is"),),
    "pi/choirbus.ts": (('export const SERVER = "ai-agent-bus"', 'export const SERVER = "choirbus"'),
                       ('export const SKILL = "ai-agent-bus"', 'export const SKILL = "choirbus"'),
                       ('const OWN_TYPES = new Set([SERVER, "choirbus"])',
                        'const OWN_TYPES = new Set([SERVER, "ai-agent-bus"])'),
                       ("SERVER, and the name after the rename to Choirbus (#356)\n// in a session a later release wrote.",
                        "SERVER, and the name before the rename to Choirbus (#356)\n// in a session an earlier release wrote."),
                       ("(skill ai-agent-bus)", "(skill choirbus)"),
                       ("// The skill's folder under its name and under its name after the rename to Choirbus (#356).",
                        "// The skill's folder under its name and under its name before the rename to Choirbus (#356)."),
                       ("(${SKILL}|choirbus)", "(${SKILL}|ai-agent-bus)")),
    "mcp/tests/test_planb_gate9_audit.py": ((".removeprefix('mm-agent-')", ".removeprefix('choirbus-')"),),
    "tests/hooks/test_pack_packages.py": (('"mattermost-ai-agent-bus" not in names', '"choirbus" not in names'),),
    "tests/hooks/test_package_start.py": (('f"mattermost-ai-agent-bus @ git+', 'f"choirbus @ git+'),),
}
# The spellings counted before and after.
SPELLINGS = ("ai-agent-bus", "ai_agent_bus", "mattermost_ai_agent_bus", "mattermost-ai-agent-bus",
             "mattermost-agent-bus", "mm-agent")
SHELL_FN = re.compile(r"\bmm_[a-z][a-z0-9_]*\b")
SHELL_DEF = re.compile(r"^\s*(?:local\s+)?(mm_[a-z][a-z0-9_]*)(?:\s*\(\)|=)", re.M)


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def tracked() -> list[str]:
    return [p for p in git("ls-files", "-z").split("\0") if p and (ROOT / p).is_file()]


def text_of(path: str) -> str | None:
    try:
        data = (ROOT / path).read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def is_shim(path: str) -> bool:
    t = text_of(path)
    return t is not None and SHIM_MARK in t


def shim(part: str) -> str:
    new = f"choirbus-{part}.sh"
    head = (f"#!/usr/bin/env bash\n{SHIM_MARK}, kept so that permission rules and status-line\n"
            f"# commands naming this path keep working (until 0.113.0, proposed): bin/{new}.\n")
    if part in SOURCED:
        return (head + "# shellcheck shell=bash\n# shellcheck source=choirbus-" + part + ".sh\n"
                f'source "${{BASH_SOURCE[0]%/*}}/{new}"\n')
    return head + f'exec "$(dirname "$0")/{new}" "$@"\n'


def move(dry: bool) -> list[str]:
    done = []
    for old, new in MOVES:
        if (ROOT / old).exists() and not (ROOT / new).exists():
            done.append(f"git mv {old} {new}")
            if not dry:
                git("mv", old, new)
    for part in PARTS:
        old, new = f"bin/mm-agent-{part}.sh", f"bin/choirbus-{part}.sh"
        if (ROOT / old).exists() and not is_shim(old) and not (ROOT / new).exists():
            done.append(f"git mv {old} {new} + shim")
            if not dry:
                git("mv", old, new)
        if not (ROOT / old).exists() or not is_shim(old):
            if (ROOT / new).exists() and not dry:
                (ROOT / old).write_text(shim(part))
                (ROOT / old).chmod(0o755)
                git("add", old)
    return done


def shell_names(files: list[str]) -> list[str]:
    """The shell functions and variables named `mm_…` the scripts define (bin, hooks)."""
    names: set[str] = set()
    for f in files:
        if f.endswith(".sh") and f.startswith(("bin/", "hooks/")):
            names.update(SHELL_DEF.findall(text_of(f) or ""))
    return sorted(names, key=len, reverse=True)


def keeps_old(line: str, path: str) -> bool:
    """A code line that names `choirbus` beside an old name: a list that reads both."""
    return not path.endswith(".md") and "choirbus" in line and re.search(
        r"ai-agent-bus|mattermost-agent-bus|mm-agent-", line) is not None


KEEP_MARK = "rename-choirbus: keep"


def rewrite_line(line: str, path: str, shell: re.Pattern[str] | None) -> str:
    if KEEP_MARK in line:  # a line that names an old path on purpose (a test of the aliases)
        return line
    keep = keeps_old(line, path)
    for rx, new in PATH_RULES:
        line = rx.sub(new, line)
    if path in PATHS_ONLY:
        return line
    for rx, new in IMPORT_RULES:
        line = rx.sub(new, line)
    if shell is not None:
        line = shell.sub(lambda m: "cb_" + m.group(0)[3:], line)
    if keep:
        return line
    for rx, new in NAME_RULES:
        line = rx.sub(new, line)
    return line


def rewrite(path: str, text: str, shell: re.Pattern[str] | None) -> str:
    out = "".join(rewrite_line(line, path, shell) for line in text.splitlines(keepends=True))
    for old, new in LITERALS.get(path, ()):
        if old in out and new not in out:
            out = out.replace(old, new)
    return out


def counts(files: list[str]) -> dict[str, int]:
    c = dict.fromkeys((*SPELLINGS, "mm_ shell functions"), 0)
    for f in files:
        if SKIP.match(f):
            continue
        t = text_of(f) or ""
        for s in SPELLINGS:
            c[s] += t.count(s)
        if f.endswith(".sh") and f.startswith(("bin/", "hooks/")):
            c["mm_ shell functions"] += len(SHELL_FN.findall(t))
    return c


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    before = counts(tracked())
    moved = move(dry)
    files = tracked()
    names = shell_names(files)
    shell = re.compile(r"\b(?:" + "|".join(map(re.escape, names)) + r")\b") if names else None
    changed = []
    for f in files:
        if SKIP.match(f) or is_shim(f):
            continue
        text = text_of(f)
        if text is None:
            continue
        new = rewrite(f, text, shell)
        if new != text:
            changed.append(f)
            if not dry:
                (ROOT / f).write_text(new)
    after = counts(tracked())
    for line in moved:
        print(line)
    print(f"files rewritten: {len(changed)}; shell names renamed: {len(names)}")
    print(f"{'spelling':<24}{'before':>8}{'after':>8}")
    for k in before:
        print(f"{k:<24}{before[k]:>8}{after[k]:>8}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
