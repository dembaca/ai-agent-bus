# The rule against remote control: input record

This folder holds the input for the goal of designing the rule against remote control: no service that
an operator or administrator of the bus holds may decide whose word a foreign agent takes as a task or
an approval, or which code runs on a foreign host. It is a **proposal**, not a design and not a
decision. Of all it says, the repository's owner has decided only the rule itself, as binding
(2026-12-06). Scope, order and timing of any work that follows stay the owner's.

The texts come from a concept paper written in another project of the same owner and handed over to
this repository on 2026-12-06. They are German, as written; this note is English like the rest of
`docs/`.

| File | What it is |
|---|---|
| [`zentrale-rechte.md`](zentrale-rechte.md) | Section 7 of the concept paper: the rule, who can do what today, where the rule does not hold yet, a ranked proposal, four questions with the consequences of each answer, and 16 build tasks |
| [`pruefberichte.md`](pruefberichte.md) | The shortened reports of three independent reviewers (code, cryptography, usability and acceptance) on the paper's first draft, with their sources |
| [`ask-count.md`](ask-count.md) | The asks of nine days in the bus's home, counted by the classes of ADR-021 (Design 2), with the method; English, added 2026-12-08 |
| [`poc-passkey-freigabe/`](poc-passkey-freigabe/) | A runnable experiment: a person signs approvals with a passkey (once a day for a session key, or a fresh gesture for the high class), and a stand-in for the agent's host checks them. Node only, no packages; `node test.mjs` runs its 18 checks. An experiment, not code the build uses and not a design for one |

## How it relates to the docs

- The inventory of central rights that the paper's tables started is in the architecture docs:
  [central rights](../../arc42/08-crosscutting-concepts.md#82-central-rights), confirmed against the
  code. Where the paper and that section differ about today's behaviour, the architecture docs are
  right. Known differences, as of the merge of this folder:
  - The operator of the login service is not harmless ("nein; sie nimmt nur weg" in the paper's role
    table): the attestation is unsigned, so whoever runs the service can name any person as a host's
    trusted human.
  - The operators of Keycloak and of NATS and the writers of the source repository are paths too;
    the paper's table of paths leaves them out.
  - The identity a name is rebound to exists after a login *or* the import from Mattermost, not only
    after a login.
  - The settings a console serves outside the fingerprint move where a host posts and listens, not
    whom it believes (the bridge's signing keys are inside the fingerprint).
  - The pinned version reaches Claude Code hosts that install from the console's marketplace, not
    every host.
  - The switch "only the login service says who is trusted" (plan B piece 4) is on in every channel
    since 0.106.0; console answers shipped with 0.111.0.
- The paper refers to sections 3.4 (classes of actions) and 4.4 (a decision register per channel) of
  the concept paper; those sections are not in this repository.
- The risks the paper measures against the rule are the entries in the
  [risk register](../../arc42/11-risks-and-technical-debt.md#111-risk-register), cited there by their ids.

## What was changed for the public repository

The texts are as delivered except for these edits:

- The owner's first name is replaced by "der Owner" in its cases (der, dem, vom, des Owners;
  11 places). Elsewhere "Owner" was already in the paper as the role, the owner of an agent or a
  home, as in "vorab signierte Regeln des Owners".
- A bus post id and the name of the other project's channel, where the paper cites the owner's answer
  on the rule, are replaced by "eine Anfrage über den Bus"; in the reviewers' reports the other
  project's channel is replaced by "des Verfassers".
- Paths into the other project's repository (the concept paper's file name, its review folder) now
  point at the files in this folder.
- Section 7.8 addressed the owner directly ("du", "dein", three places); those now name the owner in the third person.
- The reviewers' reports are titled by this paper instead of the concept paper's name.
- A short note on top of `zentrale-rechte.md`; links to the files in this folder.

Nothing in the experiment's code was changed; only its README points at `../zentrale-rechte.md`
instead of the other repository.
