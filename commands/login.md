---
description: The old name of /choirbus:join (one more release) - this session's join and bus login, shown to you only
argument-hint: "[again]"
disable-model-invocation: true
---

`/choirbus:login` is the old name of `/choirbus:join`, kept for one release. Both are answered
by the bus's prompt hook before they reach you: the person sees the join and the login in
their terminal, and you never see them (ADR-028, RT-6.34 step 10). If you read this, the hook
did not answer: no bus in this session, its settings refused (the session start said why),
the hook ran out of time, an argument other than `again`, or the command typed without the
plugin's name (`/join`), which the hook does not take: it answers only `/choirbus:join`
typed in full.

Run nothing: no tool, no script, no bus tool that shows the login. Tell the person in one
sentence that the command got no answer from the bus here (typed without the plugin's name,
it should be typed in full as `/choirbus:join`), and that they can run
`choirbus-login.sh` (with `again` for a new approval) in their own shell, from the folder
`cli/` beside this plugin. Never ask for, repeat or post a login link or code.
