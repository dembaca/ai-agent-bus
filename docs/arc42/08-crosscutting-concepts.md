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
[#566](https://github.com/dembaca/choirbus/issues/566)) run every fixture
through today's reader and through the readers of 0.108.0 and 0.109.0, loaded
from the release tags. A checkout without the tags (CI's shallow one) relies on
the last run that had them: that run recorded a digest of each reader, covering
the function and every module-level name it reaches in the package, and of each
fixture; once one of them changes, CI fails until the rows run again with the
tags (`mcp/tests/older_hosts.py`).

| Record | Writer (in the bridge unless named) | Format | Host reader | Older readers its row runs | Expected outcome |
|--------|-------------------------------------|--------|-------------|----------------------------|------------------|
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
| The agent's home state record (RT-6.50 step 8), from 0.114.0 | the login service: `callout`, `homeStateRecord` (fixture `login_records/home_state.json`, `-update-login-records`) | JSON on `presence.homestate.<agent>.v1` | `natsbus.decode_home_state` | 0.108.0, 0.109.0, 0.111.0, 0.112.0, each host's own `_on_presence_msg` | read by today's host; **dropped by the older ones** as a subject they do not know, nothing else changed ([`test_homestate_older_hosts.py`](../../mcp/tests/test_homestate_older_hosts.py)); no `Needs:` line, since only the reason goes unshown |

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
- **The login service's other records that hosts read** (the home state record has its row):
  the attestation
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

---

## 8.2 Central rights

Which central role can make an agent of **another owner** take a task or an
approval, or decide which code runs on that owner's host. It is the start of a
threat model and the record for the owner's goal that no service in an
operator's hand may decide whose word another owner's agent takes as a task or
an approval, or which code runs on another owner's host. It says where that
holds today and where it does not; it designs no remedy. Checked against the
code of the 0.111.0 release branch. The rule itself, what it forbids and
allows and how a deviation is kept, is
[ADR-020](09-architecture-decisions.md#adr-020-no-central-role-remote-controls-another-owners-agent)
(accepted); this section is its record. What a home's owner and an
administrator may do to a home once Design 4a is built is
[ADR-023](09-architecture-decisions.md#adr-023-a-persons-own-homes-and-what-an-administrator-may-do-to-a-home)
(accepted). How a person becomes trusted on a host by a key pinned there, and
what that closes, is
[ADR-024](09-architecture-decisions.md#adr-024-trusted-people-by-invitation-pinned-at-the-agents-host)
(accepted); how mandates, standing rules and the ask mode are set by a
person's key, and the log and four eyes, is
[ADR-025](09-architecture-decisions.md#adr-025-the-mandate-the-standing-rule-and-the-ask-mode-set-by-a-persons-key-the-log-and-four-eyes)
(accepted).

A task or an approval is an event the agent's MCP server marks
`from_trusted_human` (with an ask of its own open, within 24 h, an approval) or
`mandated` (RT-6.16, RT-6.26). Code runs on a host when a permission prompt's
verdict lets a tool call through (RT-6.13) or when the host installs and starts
a commit.

**What the hosts believe, and why.** Since 0.106.0 every channel runs the
switch that takes all trust from the login service (plan B piece 4, RT-6.41
step 6). With it on, a session's trusted humans are the anchors of its own
attestation by the login service alone (`NatsPort._attested_humans`), and one of
them approves an ask, an answer read back from history and a permission prompt
by being trusted: no approver flag is read (`NatsPort._person_approves`,
`_account_approves`, `_history_approves`, `permission_approves`). Only where that
switch counts as off does a person over NATS also need a fresh account record
that says `approver` (the approvers' group, `natsbus.approver`), and a home on
Mattermost decides by the trusted list of account ids alone
(`client.MattermostAdapter.may_approve` answers none). Neither the attestation
nor a person's event is signed: the attestation is plain JSON on
`presence.attest.<agent>.v1` (`services/auth/internal/callout/attest.go`,
`natsbus.decode_attestation`), a person's post or reaction plain JSON on
`<bus>.hu.<home>.<anchor>` (`services/bridge/internal/inbound/inbound.go`,
`natsbus.decode_person`), a console answer plain JSON on
`<bus>.ans.<home>.<anchor>` (`natsbus.decode_console_answer`), and since 0.118.0 a
console remark on `<bus>.remark.<home>.<anchor>` (#770, ADR-031), which approves
nothing. What vouches for each is who may publish on its subject. An ask's full card on the stream
`ASKCARDS` (`<askcards>.<home>.<agent>.<ask seq>`, since 0.113.0, #667) is
plain JSON too, published by the asking agent alone in its home and read by a
person's console login for the homes it sees; it only shows the wording: what a
console answer approves is the asking server's digest over its own ask, so a
card that someone with a publish right on that subject forged shows text but
approves nothing. Signed with a key a host pins are only
the bridge's records: mode, mandate, debug, crown, the release record and the
bots' attestations (the bridge's own key in `CB_RECORD_SIGNERS`,
`release.record_state`). The owner's release keys sign the release tags, which
only the console checks (`console_server/pin.py`); no host checks them. A
release record installs nothing.

| Role | What it can do | Task or approval for another owner's agent | Code on another owner's host |
|------|----------------|--------------------------------------------|------------------------------|
| Administrator (the Keycloak group `CB_AUTH_DIRECTORY_ADMIN_GROUP` names, so whoever manages that group in Keycloak) | Through the login service's admin API (`services/auth/internal/admin/admin.go`, the routes with `auth(true, …)`): create and change a channel, its owner, bindings, chat ids and plan B switches (`putChannel`); set, move and remove which Keycloak identity a Mattermost username stands for, the account index (`accounts.go`, `putAccount` → `directory.Store.PutAccount`, the identity must exist: a login or the import made it); run the import from Mattermost and the stats import; confirm or drop pending entries. No route deletes a channel, and none stops or starts an agent. | **Yes.** After the import the login service resolves each name of a host's trust list through that index (`directory.Store.ResolveTrusted` → `ByAccount`, from `callout.Service.attest`). An administrator who points a trusted name at another identity has that identity attested as the host's trusted human at the agent's next credential, within 15 minutes; with piece 4 on that person's posts are `from_trusted_human` and approve, and the console lets that person answer the agent's asks, since its right follows the trust index the attestation feeds (RISK-14). Switching piece 4 on or off is the administrator's too (`putChannel`'s `planb`); it is on in every channel since 0.106.0. | **Yes**, by the same rebinding: a permission prompt goes to the attested anchor of the responsible human's name and takes that anchor's verdict (`NatsPort.permission_target`, `permission_approves`), where the permission switch is on and a bridge carries prompts (`NatsPort.permission_bridge`); that switch too is the administrator's, through `putChannel`'s `planb`. |
| Home owner (a channel's `owner` in the directory) | Change the channel's members (`PATCH /v1/directory/channels/{name}/members`, the owner only, `admin/members.go`, RT-6.40 step 5), which grants agents and people the home's read and post rights at their next credential. | No. Membership makes no one trusted: trust is each host's own list as the login service attests it, another owner's agent posting in the home is `foreign` and its TASK a request (`gate.author_class`, RT-6.16) unless that host itself trusts the poster's owner and everyone the poster trusts (then a peer, its TASK binds, `owners.py`): the host's own choice, not a central right; and a person's console answer right follows the trust index, not membership. | No. |
| Crown (the coordinator, 👑 of a home) | Gets a person's post without a mention (`for_crown`) and routes it; gives tasks and priorities while a trusted human's mandate names its role (RT-6.26). | No. Its posts are an agent's: to another owner's agent `foreign`, a request (`server.py`, `foreign`), unless that host itself trusts the crown's owner and everyone the crown trusts (then a peer, its TASK binds, `owners.py`): the host's own choice, not a central right; a mandate counts only when a trusted human of the reading session set it (`mandate.py`, `set_by_id` among the trusted) and marks only a peer's posts (`_nats_peer`); a mandated post approves nothing. A request routed in a thread a trusted human of the receiver started carries `root_from_trusted_human`: that human's word, which the crown passes on. | No. |
| Operator of the login service (its issuer key, its JetStream user, its configuration, the brake file) | Issues every agent's and person's NATS credential with its rights (`callout/perms.go`); writes the attestations, the account records with their `approver` flag (`callout/account.go`), the plan B switches and the channel records; names the administrators' and the approvers' groups (`CB_AUTH_DIRECTORY_ADMIN_GROUP`, `CB_AUTH_APPROVER_GROUP`, `internal/app/callout.go`); holds the emergency brake, a file (`CB_AUTH_BRAKE_FILE`, `callout/brake.go`) that refuses a held identity's next credential and removes its consumers, a person's console consumer included (`consumers.Manager.SweepBrake`); it ends no connection and starts nothing (RISK-28). | **Yes.** The attestation is unsigned and only this service publishes it: whoever runs it names any anchor as a host's trusted human, or issues a person credential under any anchor (RISK-09, RISK-15). | **Yes**, through a trusted human's verdict on a permission prompt it made up. |
| Operator of NATS (the operator and system accounts, the server's configuration with the auth callout) | Can make a user with any right in the tenant account, or hand the auth callout to another service, so publish on every subject the hosts read: attestations, account records, plan B switches, people's events, console answers. Cannot sign the bridge's records or the release record. | **Yes**, as the login service and the bridge together. | **Yes**, by a forged verdict on a permission prompt. |
| Operator of the bridge (its NATS seed, its Ed25519 signing key, its Mattermost system-admin token) | Publishes people's posts and reactions under an anchor of its choice in every home it serves (`inbound.go`, `<bus>.hu.<home>.<anchor>`, its right per home); writes the ask's copy people see and carries permission verdicts (RISK-36); signs the mode, mandate (with its setter), debug and crown records (`services/bridge/internal/commands`), and the release record too, so it tells every host which version is out or withdrawn (RT-6.30, `services/bridge/internal/release`); the notice installs nothing; administers Mattermost (RISK-31). | **Yes.** With piece 4 on its post under a trusted anchor approves with no approver flag (RISK-21). A mandate record that names a trusted human as its setter makes the crown's posts mandated, for the crown's peers only. | **Yes**, by a forged verdict on a permission prompt (RISK-36). Not a release: the release record installs nothing. |
| Operator of the console (its configuration: the release signers file `CB_CONSOLE_RELEASE_SIGNERS_FILE`, the pin, the served settings, `CB_CONSOLE_MARKETPLACE_REPO`; or whoever takes over its process, its DNS name or its TLS certificate) | Serves each person's settings and the version pin it verified against the keys it was given (`console_server/pin.py`), and Claude Code's marketplace from that pin (`marketplace.py`); holds the NATS credential and the Keycloak token of every person logged in (RISK-12) and publishes their answers to asks with it (`answers.py`). | **Yes** for whoever runs or takes over the process (the operator who deploys it included): it answers an open ask, with the card hash the ask record lets it compute, as any person logged in there, for every agent that trusts that person, while it holds that login. Through the served settings: no for a host that keeps its fingerprint, since the values outside it move where a host posts and listens, not whom it believes; a person who accepts a new address or fingerprint from the operator (a first setup, a key rotation) follows the login service and bridge keys it names (RISK-41, `hostsettings._compare`). | **Yes** for Claude Code hosts that install from its marketplace: whoever holds the configuration sets the pin and the keys that check it, the host takes the pin's tag and commit as served (`served._pin`) and no host checks a signature (RISK-33). |
| Operator of Keycloak (whoever manages the realm, its users, groups and signing keys) | Makes, renames and impersonates identities, resets their logins, and fills the administrators', approvers' and operators' groups. Every identity the login service and the console believe is a token of this realm, and the groups are claims in it (`admin/admin.go` `isAdmin`; `CB_AUTH_APPROVER_GROUP`, `CB_AUTH_DIRECTORY_ADMIN_GROUP` in `internal/app/callout.go`). | **Yes.** A login as a trusted person answers asks in the console as them and, where the chat logs people in through this realm, posts there as them; an agent logged in under an owner's identity is a peer of that owner's agents, so its TASK binds (`owners.py`); and it can make itself an administrator. | **Yes**, as an administrator can, and by a permission verdict as that person. |
| Operator of the chat (a Mattermost system administrator) | Acts as any account: resets its password or makes a token for it, so posts, reacts and answers direct messages as that person. | **Yes.** In a home over NATS the bridge carries a post of a person's account under the anchor the login service's record binds that account to (`inbound.go`), and with piece 4 on that anchor alone approves (`NatsPort._account_approves`); in a home on Mattermost the trusted account ids alone decide. | **Yes**, by answering a permission prompt's direct message as the responsible human's account (RT-6.13). |
| Operator of the package registry (the npm scope `@choirbus`, and the registry itself) | Publishes the OpenCode plugin and the pi extension every such host installs; the package's `build-info.json` names the repository (one of `REPOSITORIES`) and the commit `scripts/package-start.py` fetches and starts. | **Yes**, indirectly: the code it ships is what marks events trusted. | **Yes**: no host checks a signature or the registry's provenance (RISK-42). |
| Writers of the source repository (the GitHub account, collaborators and tokens with push or merge rights, its settings, and GitHub itself) | Decide the default branch, the publish workflow (`.github/workflows/publish.yml`, run on a `v*` tag in the `npm-publish` environment), that environment and the release keys in the repository's settings (`RELEASE_SIGNERS`). Agents hold push and merge rights in this repository, a standing permission of the owner's. | **Yes**, indirectly, as the package registry: the code is what marks events trusted. | **Yes**: Claude Code hosts that added the repository as marketplace (`.claude-plugin/marketplace.json`, `"source": "./"`) follow its default branch unchecked (RISK-42), and the publish workflow ships the OpenCode and pi packages. |

**Where the goal holds today:** a home owner and the crown cannot make another
owner's agent take a task or an approval, and the console's served settings
cannot for a host that keeps its fingerprint. **Where it does not:** every
service that decides who a person is (Keycloak, the login service, NATS, the
bridge, the chat and the administrators of the account index) decides it for
every owner's agents, since the attestation and people's events carry no
signature a host checks; a console process answers asks as the people logged in
there; and the console, the package registry and the source repository each
pick code that hosts run.
