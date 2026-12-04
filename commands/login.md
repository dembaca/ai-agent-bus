---
description: This session's bus login - its state, a waiting approval's link and code, or a new approval (again)
argument-hint: "[again]"
allowed-tools: Bash("${CLAUDE_PLUGIN_ROOT}/bin/mm-agent-login.sh"), Bash("${CLAUDE_PLUGIN_ROOT}/bin/mm-agent-login.sh" again)
disable-model-invocation: true
---

Run this one command with the Bash tool, exactly as written, and nothing else:

```bash
"${CLAUDE_PLUGIN_ROOT}/bin/mm-agent-login.sh" $ARGUMENTS
```

Then show the person the lines it printed, as they are, in a code block: no summary, no
rewording, nothing added. If it printed nothing on stdout, show its stderr the same way.

The link and the code it prints are the person's, for the approval at their machine: they
open the link, log in and type the code there. Never
post them, nor any part of them, on the bus (no post, reply, ask, file or status), never
pass them to another tool, and do not repeat them later in this session; the bus server
refuses a post that carries them (RT-6.34).

Do not run the command again on your own. A new approval is the person's decision: they ask
for it with `/ai-agent-bus:login again`.
