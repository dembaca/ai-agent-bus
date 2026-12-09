"""``console-settings-fingerprint <console address>``: the operator's command
for the fingerprint a person gives beside the console's address (RT-6.48 step
6; ADR-015, the addition of 2026-12-03, point 2).

It fetches the console's served settings as a host will (https only, no
redirect, a bounded size and a deadline; the URL, the reading and the
fingerprint all come from ``choirbus.served``), prints the six
values it hashed and the fingerprint, and says what they are: values the
console served, which prove nothing alone. The operator compares them with the
services' own configuration (Keycloak, NATS, the bridge) before handing the
fingerprint out by another way than the console; a console taken over before
the first hand-out would otherwise be vouched for by its own operator.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence

import httpx

from choirbus import dnsfp, served

WARNING = ("These values were fetched from the console and prove nothing alone. "
           "Compare each of the six with the services' own configuration "
           "(Keycloak's realm and client, the NATS server, the bridge's records "
           "address and signing keys, the Mattermost server) before you publish the "
           "TXT record or hand the fingerprint out, and hand it out by another way "
           "than the console (the operator guide's hand-out, a chat message).")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="console-settings-fingerprint",
        description="Fetch a console's served settings (/settings/v1) and print the "
                    "six fingerprinted values and their fingerprint. " + WARNING)
    ap.add_argument("console", help="the console's address, https://… (as a person is given it)")
    ap.add_argument("--timeout", type=float, default=served.TIMEOUT,
                    help="seconds for the whole fetch (default %(default)s)")
    return ap


# A value as the operator reads it: the escaping the hosts use too (served.shown).
shown = served.shown


def report(url: str, answer: served.Answer) -> str:
    """What the command prints: the six values, the fingerprint, the warning."""
    values = answer.settings
    lines = [f"Fetched from {url}", ""]
    for name in served.FINGERPRINTED:
        value = values.get(name, "")
        if name == served.KEYS:
            value = served.canonical_keys(value)
        lines.append(f"  {name}={shown(value)}" if name in values else f"  {name}= (not served: counts as empty)")
    fp = served.fingerprint(values)
    lines += ["", f"fingerprint: {fp}"]
    # The record hosts read it from (ADR-028 point 2), after the same comparison.
    try:
        lines.append(f'TXT record:  {dnsfp.record_name(url)}. TXT "v=cb1 fp={fp}"')
    except served.Refused as exc:
        lines.append(f"TXT record:  none, the console's host has no name for one ({exc}): "
                     "hand the fingerprint out")
    lines.append("")
    if answer.pin_tag:
        lines.append(f"pin: {answer.pin_tag} {answer.pin_commit} (verified by the console)")
    else:
        lines.append(f"pin: none served ({answer.pin_status})")
    lines += ["", WARNING]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None, transport: httpx.BaseTransport | None = None,
         environ: Mapping[str, str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        url = served.settings_url(args.console)
        answer = served.parse_answer(served.fetch(url, args.timeout, transport,
                                                  os.environ if environ is None else environ))
        text = report(url, answer)
    except served.Refused as exc:
        print(f"console-settings-fingerprint: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
