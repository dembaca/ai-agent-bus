"""The settings a console serves, on the host's side (RT-6.48 steps 8 onward;
ADR-015, the addition of 2026-12-03, points 1, 2 and 4).

With ``CB_SETTINGS_URL`` set, the MCP server fetches the console's settings
once at its start (``entry.main``, before the server module is imported and
reads any setting), never during a session. It computes the fingerprint over
the six values as served, before a value set by hand replaces one, and compares
it with the one or two from the first source that gives one (ADR-028 point 2):
set by hand (``CB_SETTINGS_FINGERPRINT``), else the TXT record at
``_choirbus.<the console's host>`` (``dnsfp``). On a match the served values fill
the names not set by hand; on a mismatch, with none given, with an answer
refused or with no answer and no cache, none is used and the gate stays closed:
no bus client, no NATS, no login and no release check start (``gate``). Under
``tls-only`` (the operator's explicit choice: the record ``v=cb1 tls-only`` or
``CB_SETTINGS_FINGERPRINT=tls-only`` by hand) the values are followed without a
comparison and no cache is read; a ``tls-only`` from DNS on a host with the mark
"fingerprint required" (``joinfile``) is refused. Without ``CB_SETTINGS_URL``
nothing here runs.

The cache (``served_answer``) and the confirmed set (``served_confirmed``) lie
in the login's file store (``keystore.store_directory``), under corral in the
sandbox's home. The cache is read only when the console does not answer, only
for the same address, and checked against the given fingerprint like a fresh
answer. Under corral it keeps only what ``_cacheable`` names.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import time
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import Any

from . import config, dnsfp, hostjoin, joinfile, keystore, release, served, startstage

log = logging.getLogger(__name__)

URL_ENV = "CB_SETTINGS_URL"
FINGERPRINT_ENV = "CB_SETTINGS_FINGERPRINT"
ANSWER_ENTRY = "served_answer"
CONFIRMED_ENTRY = "served_confirmed"
# the five served values outside the fingerprint: followed at the next start, named in `changed`
OTHERS = tuple(n for n in served.SERVED if n not in served.FINGERPRINTED)
TLS_ONLY = dnsfp.TLS_ONLY
LOOKUP_PAUSES = (1.0, 2.0)  # the TXT lookup is tried 3 times at a start: pauses between the tries
LOOKUP_STEP = ("restart the session; the lookup is tried 3 times at each start; an operator can "
               "check the TXT record")
# where a fingerprint comes from, in every reason that shows one (RT-6.48 step 10)
WHERE = ("A fingerprint comes only from your operator: the TXT record they publish at "
         "_choirbus.<the console's host>, or by another way than the console (the hand-out, a "
         "message); the computed value is what this console serves and must never be copied "
         f"into {FINGERPRINT_ENV}. Until the operator's value matches, this session stays off the "
         "bus (RT-6.48).")
HOW = ("ask your operator for the TXT record at _choirbus.<the console's host>, or put the "
       f"fingerprint they handed out, by another way than the console, into {FINGERPRINT_ENV} "
       "(two, comma-separated, during a rotation) and restart; never the computed value. An "
       "agent proposes no such change: it tells its human")
# CB_SETTINGS_URL's notice at every start, its last release (ADR-028 point 1)
OLD_URL_NOTE = (f"{URL_ENV} is read only until 0.115.0, which removes it: run the join line `/choirbus:join` shows (`/choirbus-join` in OpenCode and pi) "
                "in your own shell, or set CB_JOIN_URL (ADR-028)")
# the start notice under tls-only, at every start (ADR-028 point 2)
TLS_ONLY_NOTE = ("the settings from {console} are not checked against a fingerprint, by the "
                 "operator's choice (tls-only, from {where}); tls-only is never set on a post's word")


@dataclass
class State:
    """This start's served settings: where they came from and why the gate is closed."""

    source: str = "hand"          # hand (no CB_SETTINGS_URL), console, cache, none
    console: str = ""             # the URL fetched (served.settings_url)
    computed: str = ""
    given: tuple[str, ...] = ()
    differs: tuple[str, ...] | None = None   # None: no confirmed set yet
    changed: tuple[str, ...] = ()
    pin: dict[str, Any] = field(default_factory=dict)
    cached_at: int = 0
    unanswered: str = ""          # why the console did not answer (the cache was read)
    reason: str = ""              # not empty: the gate is closed
    fingerprint_source: str = ""  # hand, dns, tls-only, none (ADR-028 point 2); '' without a console
    tls_from: str = ""            # under tls-only: hand or dns
    dns: dict[str, Any] | None = None  # the lookup at _choirbus.<host>, when one was made
    notices: tuple[str, ...] = ()  # the start's notices (tls-only; a hand-set one beside a record)


_state = State()


def gate() -> str:
    """Why this session stays off the bus by its served settings; '' when it may go on.
    Checked where the bus client is made (compose.client_from_env), where NATS starts
    (compose.start_nats), by login.start and by release.check_loop (RT-6.48 step 11). Also
    the join's reason found at the MCP handshake (hostjoin.client_named, RT-6.51 step 5)."""
    return _state.reason or hostjoin.state().reason


def _cacheable(corral: bool) -> tuple[str, ...]:
    """The served names the cache keeps and restores. Under corral option (a), the owner's
    decision of 2026-12-03 (bus ask n1:ai-agent-bus-dev:7836): only the six under the fingerprint, since a steered agent can
    rewrite the cache in the sandbox's home and the five others are under no fingerprint.
    Option (b), no cache under corral, is ``()``; option (c), the whole answer, is
    ``served.SERVED``."""
    return served.FINGERPRINTED if corral else served.SERVED


@dataclass(frozen=True)
class _Got:
    answer: served.Answer
    source: str                   # console or cache
    body: bytes
    at: int = 0
    unanswered: str = ""


def hand_tls_only(text: str) -> bool:
    """CB_SETTINGS_FINGERPRINT=tls-only: the person's own choice on this host (ADR-028 point 2)."""
    return text.strip().lower() == TLS_ONLY


def given_fingerprints(text: str) -> tuple[str, ...]:
    """CB_SETTINGS_FINGERPRINT: one fingerprint, or two comma-separated (the current and
    the next) during a rotation; each as served.given_fingerprint takes it. () when unset
    or tls-only (hand_tls_only)."""
    if not text.strip() or hand_tls_only(text):
        return ()
    items = text.split(",")
    if len(items) > 2:
        raise served.Refused(f"{FINGERPRINT_ENV}: one fingerprint, or two separated by a comma "
                             "during a rotation (the current and the next)")
    try:
        return tuple(served.given_fingerprint(item) for item in items)
    except served.Refused:
        raise served.Refused(f"{FINGERPRINT_ENV}: a fingerprint is 64 hex characters, or "
                             f"{TLS_ONLY} alone") from None


def _read(body: bytes, what: str) -> served.Answer:
    """An answer, fresh or cached: form 1 (served.parse_answer) and no value with a blank,
    backslash, control or format character (served.check_values): else all of it refused."""
    try:
        answer = served.parse_answer(body)
        served.check_values(answer.settings)
    except served.Refused as exc:
        raise served.Refused(f"{what} is refused: {served.shown(str(exc))}") from None
    return answer


def _load_json(store: keystore.HostFile, name: str) -> dict[str, Any] | None:
    """A store entry as a JSON object; None when absent. A file the store refuses (a
    symlink, another owner, readable by others) or one that is no object refuses."""
    try:
        raw = store.load(name)
    except keystore.KeyStoreError as exc:
        raise served.Refused(f"the store's {name} is refused: {exc}") from None
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise served.Refused(f"the store's {name} is not readable: remove it")
    return data


def _restrict(answer: served.Answer, names: tuple[str, ...]) -> served.Answer:
    return served.Answer({k: v for k, v in answer.settings.items() if k in names},
                         answer.pin_tag, answer.pin_commit, answer.pin_status)


def _from_cache(url: str, store: keystore.HostFile, corral: bool, why: str) -> _Got:
    """The cached answer when the console did not answer: only for the same address."""
    names = _cacheable(corral)
    entry = _load_json(store, ANSWER_ENTRY) if names else None
    if entry is None or entry.get("console") != url:
        raise served.Refused(f"the console at {served.shown(url)} did not answer ({why}) and "
                             "no cache holds its settings")
    try:
        body = base64.b64decode(str(entry.get("answer", "")), validate=True)
        at = int(entry.get("at", 0))
    except (binascii.Error, ValueError):
        raise served.Refused(f"the store's {ANSWER_ENTRY} is not readable: remove it") from None
    answer = _restrict(_read(body, "the cached answer"), names)
    return _Got(answer, "cache", body, at, why)


def _obtain(url: str, env: Mapping[str, str], store: keystore.HostFile, corral: bool,
            transport: Any, cache: str = "") -> _Got:
    """A fresh answer; the cache only when none came (no connection, a timeout, a status
    not 200, over the size), and never where `cache` says why not (_cache_read). A
    malformed answer is an answer: refused, no cache read."""
    try:
        body = served.fetch(url, timeout=served.TIMEOUT, transport=transport, environ=env)
    except served.Refused as exc:
        if cache:
            raise served.Refused(f"the console at {served.shown(url)} did not answer "
                                 f"({served.shown(str(exc))}), and {cache}") from None
        return _from_cache(url, store, corral, served.shown(str(exc)))
    return _Got(_read(body, "the console's answer"), "console", body)


def _canon(name: str, value: str) -> str:
    return served.canonical_keys(value) if name == served.KEYS else value


def _differs(values: Mapping[str, str], confirmed: Mapping[str, Any]) -> tuple[str, ...] | None:
    """Which of the six differ from the last confirmed set; None without one."""
    kept = confirmed.get("settings")
    if not isinstance(kept, dict):
        return None
    return tuple(n for n in served.FINGERPRINTED
                 if _canon(n, values.get(n, "")) != _canon(n, str(kept.get(n, ""))))


def _pin(answer: served.Answer, env: Mapping[str, str]) -> dict[str, Any]:
    """The pin beside the running version: it informs, nothing runs, installs or blocks by
    it. The tag is compared, and the commit too when a harness's package names the one it
    started this server from (`CB_RUNNING_COMMIT`); a checkout does not know its own."""
    running = f"v{release.VERSION}"
    commit = release.running_commit(env)
    if answer.pin_tag and commit:
        return {"tag": answer.pin_tag, "commit": answer.pin_commit, "running": running,
                "running_commit": commit, "compared": "tag and commit",
                "differs": answer.pin_tag != running or answer.pin_commit != commit}
    if answer.pin_tag:
        return {"tag": answer.pin_tag, "commit": answer.pin_commit, "running": running,
                "differs": answer.pin_tag != running, "compared": "tag"}
    return {"status": answer.pin_status, "running": running,
            **({"running_commit": commit} if commit else {})}


def _origin(state: State) -> str:
    """Where the given fingerprint came from, for a reason."""
    if state.fingerprint_source == "dns" and state.dns:
        return f"the TXT record at {state.dns['name']}"
    return FINGERPRINT_ENV


def _mismatch(state: State, why_none: str = "") -> str:
    """The reason on a mismatch or with none given: computed and given side by side."""
    console = served.shown(state.console)
    if state.given:
        head = (f"the settings {console} serves do not match the fingerprint given in "
                f"{_origin(state)}: computed {state.computed}, given {', '.join(state.given)}")
    else:
        none = f"none is set by hand ({FINGERPRINT_ENV})" + (f" and {why_none}" if why_none else "")
        head = (f"no fingerprint is given: {none}, so nothing {console} serves is "
                f"used: computed {state.computed}, given none")
    if state.differs:
        head += f"; differs from the last confirmed set: {', '.join(state.differs)}"
    return f"{head}. {WHERE}"


def _apply(values: Mapping[str, str], env: MutableMapping[str, str]) -> None:
    """The served values fill only the names not set by hand: a value set by hand wins. A
    label is applied under its host setting's name (served.HOST_NAME, #671)."""
    for name in served.SERVED:
        value = values.get(name, "")
        host = served.HOST_NAME.get(name, name)
        if value and not config.env(host, environ=env):
            config.put(host, value, env)


def _followed(got: _Got, corral: bool) -> tuple[str, ...]:
    """The five others this answer speaks for: from a cache only those it keeps."""
    if got.source == "cache":
        return tuple(n for n in OTHERS if n in _cacheable(corral))
    return OTHERS


def _changed(values: Mapping[str, str], before: Any, names: tuple[str, ...]) -> tuple[str, ...]:
    """Which of the five others changed since the last start; none without a record."""
    if not isinstance(before, dict):
        return ()
    return tuple(n for n in names if values.get(n, "") != str(before.get(n, "")))


def _save(store: keystore.HostFile, state: State, got: _Got, others: dict[str, str],
          corral: bool) -> None:
    """The confirmed set, and the cache from a fresh answer (none under tls-only, which
    never reads one); a failure is logged, the values were confirmed all the same."""
    values = got.answer.settings
    names = _cacheable(corral) if state.fingerprint_source != "tls-only" else ()
    try:
        if got.source == "console" and names:
            body = got.body if set(values) <= set(names) else _reduced(got.answer, names)
            store.save(ANSWER_ENTRY, json.dumps({
                "console": state.console, "at": int(time.time()),
                "answer": base64.b64encode(body).decode("ascii")}))
        store.save(CONFIRMED_ENTRY, json.dumps({
            "console": state.console, "fingerprint": state.computed,
            "settings": {n: values.get(n, "") for n in served.FINGERPRINTED}, "others": others}))
    except (OSError, keystore.KeyStoreError) as exc:
        log.warning("the served settings were not kept for the next start: %s", exc)


def _reduced(answer: served.Answer, names: tuple[str, ...]) -> bytes:
    """An answer of form 1 holding only `names` (the cache under corral, _cacheable)."""
    pin: dict[str, Any] = ({"pin": {"tag": answer.pin_tag, "commit": answer.pin_commit}}
                           if answer.pin_tag else {"pin": None, "pin_status": answer.pin_status})
    settings = {k: v for k, v in answer.settings.items() if k in names}
    return json.dumps({"form": served.FORM, "settings": settings, **pin}).encode()


def _compare(state: State, got: _Got, store: keystore.HostFile, env: MutableMapping[str, str],
             corral: bool, why_none: str = "") -> None:
    """The fingerprint over the six as served, before a hand-set value replaces one;
    on a match, or under tls-only, the values go into the environment, else Refused with
    the reason."""
    values = got.answer.settings
    state.computed = served.fingerprint(values)
    state.pin = _pin(got.answer, env)
    confirmed = _load_json(store, CONFIRMED_ENTRY) or {}
    state.differs = _differs(values, confirmed)
    if state.fingerprint_source != "tls-only" and state.computed not in state.given:
        raise served.Refused(_mismatch(state, why_none))
    _apply(values, env)
    names = _followed(got, corral)
    before = confirmed.get("others")
    state.changed = _changed(values, before, names)
    others = {str(k): str(v) for k, v in before.items()} if isinstance(before, dict) else {}
    others.update({n: values.get(n, "") for n in names})
    _save(store, state, got, others, corral)


def _hand_text(env_text: str, recorded: str) -> str:
    """The fingerprint set by hand: CB_SETTINGS_FINGERPRINT or the one `choirbus join
    --fingerprint` recorded in the join file (ADR-028 point 2). Both set and different
    refuses; each is read in CB_SETTINGS_FINGERPRINT's form."""
    if not recorded.strip():
        if hand_tls_only(env_text) and (why := joinfile.fingerprint_required()):
            # the environment can come from a file an agent writes (a project's
            # .claude/settings.json): on a host joined with a fingerprint required only the
            # terminal turns the comparison off (the build's cross-review, RT-6.51)
            # the instruction before {why}, a path: the person's terminal cuts the line at 300
            raise served.Refused(f"{FINGERPRINT_ENV}={TLS_ONLY} is refused here. If your operator "
                                 "chose TLS only, add `--fingerprint tls-only` to the join line "
                                 "`/choirbus:join` shows (`/choirbus-join` in OpenCode and pi), at "
                                 f"your terminal. Why: {why}, and the environment may come from a "
                                 "file an agent writes")
        return env_text
    try:
        mine = TLS_ONLY if hand_tls_only(recorded) else ",".join(given_fingerprints(recorded))
    except served.Refused as exc:
        raise served.Refused(f"the join file's fingerprint: {exc}") from None
    if env_text.strip():
        theirs = TLS_ONLY if hand_tls_only(env_text) else ",".join(given_fingerprints(env_text))
        if set(theirs.split(",")) != set(mine.split(",")):
            raise served.Refused(f"{FINGERPRINT_ENV} and the fingerprint the join file records "
                                 "differ: remove one of them")
    return mine


def _fingerprint(state: State, env: Mapping[str, str], resolve: dnsfp.Resolve | None) -> str:
    """The fingerprint's source, in order (ADR-028 point 2): set by hand, else the TXT
    record. Sets state.given, fingerprint_source, tls_from, dns and the notices; returns why
    no source gave one ('' when one did). Refused: a hand-set value or a record of the wrong
    form, or a tls-only from DNS where a fingerprint is required (joinfile's mark)."""
    text = _hand_text(config.env(FINGERPRINT_ENV, environ=env), hostjoin.state().fingerprint)
    state.given = given_fingerprints(text)
    if state.given or hand_tls_only(text):
        state.fingerprint_source = "hand" if state.given else "tls-only"
        state.tls_from = "" if state.given else "hand"
        _beside(state, resolve)
        return ""
    state.fingerprint_source = "none"
    try:
        record = _lookup(state.console, resolve)
    except served.Refused as exc:
        state.dns = {"name": dnsfp.record_name(state.console), "refused": str(exc)}
        raise
    state.dns = record.info()
    if record.tls_only:
        if why := joinfile.fingerprint_required(env):
            raise served.Refused(f"{record.name} says {TLS_ONLY}, but {why}: a {TLS_ONLY} from DNS "
                                 "is refused there, and the record may be forged. Only if your "
                                 "operator tells you by another way than the console or the bus "
                                 f"that they chose TLS only, set {FINGERPRINT_ENV}={TLS_ONLY} by "
                                 "hand. An agent proposes no such change: it tells its human "
                                 "(ADR-028)")
        state.fingerprint_source, state.tls_from = "tls-only", "dns"
    elif record.fingerprints:
        state.fingerprint_source, state.given = "dns", record.fingerprints
    return record.why_none()


def _lookup(url: str, resolve: dnsfp.Resolve | None) -> dnsfp.Record:
    """The record, tried again after LOOKUP_PAUSES when the lookup got no answer (a record
    that answers, also 'no record', is final; at most 3 x dnsfp.TIMEOUT plus the pauses)."""
    record = dnsfp.lookup(url, resolve=resolve)
    for pause in LOOKUP_PAUSES:
        if not record.failed or not record.name:
            break
        time.sleep(pause)
        record = dnsfp.lookup(url, resolve=resolve)
    return record


BESIDE_TIMEOUT = 1.5  # the lookup beside a hand-set fingerprint only informs: kept short


def _beside(state: State, resolve: dnsfp.Resolve | None) -> None:
    """With a fingerprint set by hand the record decides nothing; one that holds a v=cb1
    record earns the start notice that the hand-set one wins (ADR-028 point 2, the way over)."""
    try:
        record = dnsfp.lookup(state.console, timeout=BESIDE_TIMEOUT, resolve=resolve)
    except served.Refused as exc:
        state.dns = {"name": dnsfp.record_name(state.console), "refused": str(exc)}
        return
    state.dns = record.info()
    if state.fingerprint_source == "tls-only":
        if record.fingerprints:
            state.notices += (f"{TLS_ONLY} is set by hand ({FINGERPRINT_ENV}), but {record.name} "
                              "publishes a fingerprint: remove the setting and this host compares "
                              "again (ADR-028)",)
        return
    if record.tls_only:
        state.notices += (f"{record.name} says {TLS_ONLY}, but a fingerprint is set by hand "
                          f"({FINGERPRINT_ENV}), which decides: the comparison stays on. Keep "
                          f"{FINGERPRINT_ENV} unless your operator tells you by another way that "
                          "they chose TLS only (ADR-028)",)
    elif record.fingerprints:
        state.notices += (f"a fingerprint is set by hand ({FINGERPRINT_ENV}) and {record.name} "
                          f"holds {len(record.fingerprints)} fingerprint record(s): the hand-set "
                          "one wins, so a change of the six needs a new one by hand on this host; "
                          f"remove {FINGERPRINT_ENV} once the record's fingerprint matches, after "
                          f"the mark {joinfile.MARK} lies in ~/.config/choirbus (choirbus join "
                          "writes it), so a forged tls-only from DNS stays refused (ADR-028)",)


def _cache_read(state: State, corral: bool) -> str:
    """Why no cache may be read at this start; '' when it may. Never under tls-only: no
    fingerprint checks a rewritten cache. Under corral never with a fingerprint from DNS:
    there a steered agent can rewrite the cache in the sandbox's home, and an attacker on
    the host's resolver forges a record that matches it, with no console breach and no
    certificate (the cross-review of ADR-028's build); a fingerprint set by hand, which no
    agent sets, still checks it."""
    if state.fingerprint_source == "tls-only":
        return f"under {TLS_ONLY} no cache is read"
    if corral and state.fingerprint_source == "dns":
        return "under corral no cache is read with a fingerprint from DNS"
    return ""


def _start(env: MutableMapping[str, str], store: keystore.HostFile | None,
           transport: Any, resolve: dnsfp.Resolve | None = None) -> State:
    joined = hostjoin.state()
    if joined.reason:  # the join keeps the session off the bus (RT-6.51)
        return State(source="none", reason=joined.reason)
    old = config.env(URL_ENV, environ=env)
    if joined.url is not None:
        raw = joined.url.console
        notes = (f"{URL_ENV} is ignored: the join URL names the console",) if old else ()
    elif old:
        raw, notes = old, (OLD_URL_NOTE,)
    else:
        return State()
    try:
        url = served.settings_url(raw)
    except served.Refused as exc:
        return State(source="none", reason=f"{URL_ENV}: {exc}", notices=notes)
    state = State(source="none", console=url, notices=notes)
    return _follow(state, env, store, transport, resolve)


def _follow(state: State, env: MutableMapping[str, str], store: keystore.HostFile | None,
            transport: Any, resolve: dnsfp.Resolve | None) -> State:
    """The fingerprint's source, the fetch (or the cache) and the comparison for the console
    in `state`; any failure is the state's reason, never a traceback at the start."""
    url = state.console
    try:
        why_none = _fingerprint(state, env, resolve)
        store = store if store is not None else keystore.HostFile(keystore.store_directory(env))
        corral = keystore.under_corral(env)
        got = _obtain(url, env, store, corral, transport, cache=_cache_read(state, corral))
        state.source, state.cached_at, state.unanswered = got.source, got.at, got.unanswered
        _compare(state, got, store, env, corral, why_none)
    except served.Refused as exc:
        state.reason = str(exc)
    except Exception as exc:  # noqa: BLE001 — fail closed, never a traceback at the start
        state.reason = f"the console's settings were not read ({type(exc).__name__})"
    if state.fingerprint_source == "tls-only":  # at every start, also one that stays off
        where = "your own setting" if state.tls_from == "hand" else (state.dns or {}).get("name", "DNS")
        state.notices += (TLS_ONLY_NOTE.format(console=served.shown(state.console), where=where),)
    return state


def checked(console: str, hand: str, environ: Mapping[str, str], *, transport: Any = None,
            resolve: dnsfp.Resolve | None = None) -> served.Answer:
    """The console's settings as `choirbus join` takes them before its login (ADR-028's
    amendment of 2026-12-11; RT-6.51 step 2): fetched fresh, never from a cache, and compared
    with the fingerprint as a session compares them (point 2). `hand` is the --fingerprint
    text: one or two fingerprints, tls-only, or '' for the TXT record. A tls-only from DNS is
    refused, since the join writes the mark "fingerprint required" (RT-6.48 step 19). Refused
    with the reason; the issuer and client the login uses come only from an answer that
    matched."""
    url = served.settings_url(console)
    given = given_fingerprints(hand)
    tls_only = hand_tls_only(hand)
    if not given and not tls_only:
        record = dnsfp.lookup(url, resolve=resolve)
        if record.tls_only:
            raise served.Refused(f"{record.name} says {TLS_ONLY}, which the join does not take "
                                 "from DNS: only if your operator tells you by another way than "
                                 f"the console or the bus that they chose TLS only, give "
                                 f"--fingerprint {TLS_ONLY} (ADR-028)")
        given = record.fingerprints
        if not given:
            raise served.Refused(record.why_none() or f"{record.name} holds no fingerprint")
    answer = _read(served.fetch(url, timeout=served.TIMEOUT, transport=transport, environ=environ),
                   "the console's answer")
    if not tls_only and served.fingerprint(answer.settings) not in given:
        raise served.Refused(f"the settings {served.shown(url)} serves do not match the "
                             "fingerprint: nothing is followed and nobody logs in. Ask your "
                             "operator, by another way than the console or the bus (RT-6.48)")
    return answer


def start(environ: MutableMapping[str, str] | None = None, *, store: keystore.HostFile | None = None,
          transport: Any = None, resolve: dnsfp.Resolve | None = None) -> State:
    """Once per process start, before the server module is imported (entry.main); never
    during a session. Returns this start's state; its reason, when set, closes the gate.
    `resolve`: the TXT lookup (dnsfp._resolve by default; tests hand in their own)."""
    global _state
    env = os.environ if environ is None else environ
    _state = _start(env, store, transport, resolve)
    if not _state.reason and (why := hostjoin.issuer_differs(env)):
        _state.reason = why  # the join's owner is bound to its login's issuer (RT-6.51 step 5)
    # with a join, the session's homes (home and guests, from any source) run over NATS too, once the
    # served CB_NATS_HOMES is in; the list is a pre-filter, the login grants members only (RT-6.51 step 6)
    hostjoin.nats_home(env)
    if _state.reason:
        log.warning("served settings: %s", _state.reason)
        failed = bool((_state.dns or {}).get("failed")) and _state.fingerprint_source == "none"
        startstage.report("settings", _state.reason, LOOKUP_STEP if failed else HOW)
    else:
        startstage.clear("settings")
    for line in _state.notices:
        log.warning("served settings: %s", line)
    return _state


def info() -> dict[str, Any]:
    """bus_info's `settings` (RT-6.48 step 12): where the values came from, the console,
    the computed and given fingerprints, which of the six differ from the confirmed set,
    which of the five others changed since the last start, the pin, and the reason."""
    s = _state
    join = {"join": hostjoin.info()}  # RT-6.51
    if s.source == "hand":
        return {"source": "hand", "fingerprint_source": "none"} | join
    out: dict[str, Any] = {"source": s.source, "console": served.shown(s.console),
                           "fingerprint_source": s.fingerprint_source or "none",
                           "computed": s.computed or None, "given": list(s.given),
                           "differs": None if s.differs is None else list(s.differs),
                           "changed": list(s.changed), "pin": s.pin or None}
    if s.dns is not None:
        out["dns"] = s.dns
    if s.notices:
        out["notices"] = list(s.notices)
    if s.source == "cache":
        out |= {"cached_at": s.cached_at, "unanswered": s.unanswered}
    if s.reason:
        out["reason"] = s.reason
    return out | join


def console_address(environ: Mapping[str, str] | None = None) -> str:
    """The console's address this start follows: the join URL's (RT-6.51), else
    CB_SETTINGS_URL; '' without either. For the header's console link (RT-6.6 step 7) and
    the MCP instructions."""
    joined = hostjoin.state().url
    if joined is not None:
        return joined.console
    return config.env(URL_ENV, environ=os.environ if environ is None else environ).strip()


def note() -> str:
    """The session start's line while the gate is closed (hookapi.start_notes); no value."""
    if not _state.reason:
        return ""
    return ("Choirbus is off in this session: the console's settings are not confirmed "
            "(bus_info's settings say why); tell your human")


def notices() -> list[str]:
    """The start's notices for the session start's line (hookapi.start_notes): tls-only at
    every start, a hand-set fingerprint beside a record (ADR-028 point 2); the join's
    (RT-6.51): its own notices, a join file that cannot be read, and, on a host that
    follows no console, that no join URL is set. Never a value an agent should copy."""
    joined = hostjoin.state()
    lines = [*joined.notices, *([joined.unreadable] if joined.unreadable else []),
             *_state.notices]
    if joined.source == "none" and _state.source == "hand" and not joined.reason:
        lines.append(f"no join URL is set: {hostjoin.WHERE}")
    return lines  # the hook puts "Bus settings: " in front (hooks/session-start-link.sh)
