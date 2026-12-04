# 8. Crosscutting Concepts

## Overview

Concepts that hold across several building blocks. Kept to what a change in one
of them must keep in mind.

---

## 8.1 Records across versions

The central bridge and the hosts it serves are updated apart, so a record the
bridge writes is also read by hosts of older releases, each with the strict reader
of its own release. Each plain-JSON record has a fixture in
`mcp/tests/testdata/bridge_records/` that its Go writer's test compares byte for
byte (`go test ./internal/agentbots ./internal/inbound ./internal/dmrelay
./internal/goal ./internal/requests -run HostFixture -update-bridge-records`
rewrites them). The MCP server's rows
([`test_bridge_records_older_hosts.py`](../../mcp/tests/test_bridge_records_older_hosts.py),
[#566](https://github.com/dembaca/ai-agent-bus/issues/566)) run every fixture
through today's reader and through the readers of 0.108.0 and 0.109.0, loaded
from the release tags. A checkout without the tags (CI's shallow one) relies on
the last run that had them: that run recorded a digest of each reader, covering
the function and every module-level name it reaches in the package, and of each
fixture; once one of them changes, CI fails until the rows run again with the
tags (`mcp/tests/older_hosts.py`).

| Record | Writer in the bridge | Format | Host reader | Older readers its row runs | Expected outcome |
|--------|----------------------|--------|-------------|----------------------------|------------------|
| Bot record, hash name `<prefix><NATS name>` | `agentbots`, `announce` | JSON on `presence.bot.<agent>.v1` | `natsbus.decode_bot_record` | 0.108.0, 0.109.0 | read by all |
| Bot record, readable name `<prefix><owner>-<short>` (#413), from the 0.109.0 bridge on | `agentbots`, `announce` | JSON on `presence.bot.<agent>.v1` | `natsbus.decode_bot_record` | 0.108.0, 0.109.0 | **0.108.0 refuses it** ("username is not a prefix plus the agent"), 0.109.0 and later read it; the 0.110.0 entry's `Needs:` line |
| Bot record of a bot that is gone (`bot`, `username`, `owner_account` null) | `agentbots`, `announce` | JSON on `presence.bot.<agent>.v1` | `natsbus.decode_bot_record` | 0.108.0, 0.109.0 | read by all |
| The bridge's signal, without and with `bot_prefix` and `pieces` | `inbound`, `signal` | JSON on `presence.bridge.<home>.v1` | `natsbus.decode_bridge_signal_pieces` | 0.108.0, 0.109.0 | read by all |
| A person's post and reaction; a permission prompt's answer, which is the same body | `inbound.EncodePost`, `inbound.EncodeReaction` (`permission` uses both) | JSON on `<bus>.hu.<home>.<sender>` | `natsbus.decode_person` | 0.108.0, 0.109.0 | read by all |
| A relayed DM reply | `dmrelay`, `encode` | JSON on `<bus>.relay.dm.<agent>.<user id>` | `natsbus.decode_relay` | 0.108.0, 0.109.0 | read by all |
| The goal record | `goal`, `record` | JSON on `<goals>.<home>…` | `natsbus.decode_goal` | 0.108.0, 0.109.0 | read by all |
| A request's answer, with a result and with a coded error | `requests`, `sendAnswer` | JSON on `deliver.<agent>.req.<request id>` | `requests._decode_answer` | 0.108.0, 0.109.0 | read by all |
| The mode, mandate, debug and crown records | `commands`, signed | JWS from the bridge's `/register/v1/…` routes | `attest.verify_mode`, `verify_mandate`, `verify_debug`, `verify_crown` | 0.108.0, 0.109.0 | verified by all |
| The release record, with `withdrawn` | `release`, signed | JWS from `/register/v1/release` | `attest.verify_release`, `release.record_state` | 0.108.0, 0.109.0 | verified by all, the withdrawn line shown ([`test_release_record.py`](../../mcp/tests/test_release_record.py)) |

What a 0.108.0 host loses with the refused bot record: it links the bot to no
agent, so that agent's posts carry no `shown_as`, and neither `@<prefix><name>`
nor a DM to that name resolves. It keeps the rest: the owner is still read from
the login service's record, and the agent's posts still count. A post marked
`owner: unknown` is not this: it comes from a dropped NATS link or an owner
record that cannot be read. The upgrade order that avoids it is in the
[operator guide](../operator-guide.md#hosts-before-a-bridge-that-makes-readable-bots).

**The table is not complete.** No row yet for:

- **The other direction:** records an older host writes that a newer bridge or
  console reads: a presence body, an ask record (`presence.ask.<home>.<agent>`),
  a crown claim, an agent's post, a request and a goal payload.
- **The login service's records that hosts read:** the attestation
  (`presence.attest.<agent>.v1`, `natsbus.decode_attestation`), the channel record
  (`presence.directory.<agent>.v1`, `decode_channel_record_full`), the account
  record (`presence.account.mattermost.<account>`, `decode_account`), the plan B
  switches (`presence.planb.<channel>.v1`, `decode_planb`) and the notices
  (`presence.notice.<owner anchor>.<verdict>.v1`, `decode_notice`). The login
  service writes them, not the bridge.
- **A request answer's result per kind** (a history read, a file, a goal): the
  answer's envelope has its row, the readers of each kind's result do not.

Out of scope: the keys of the bridge's own bucket (`BUS_BRIDGE`: the `j.` join
keys, the post map, the watermarks, the `u.` usernames), which only the bridge
reads.
