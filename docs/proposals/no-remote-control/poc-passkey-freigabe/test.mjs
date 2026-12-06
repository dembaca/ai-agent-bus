// Start: node test.mjs
// Prüft das Prüfprogramm mit einem nachgebildeten Passkey (ein Schlüsselpaar
// in diesem Prozess, das Signaturen im Format eines Passkeys erzeugt).
// Das ersetzt keinen Versuch mit einem echten Passkey im Browser.

import { createHash, generateKeyPairSync, sign } from "node:crypto";
import assert from "node:assert/strict";
import { canon, b64u, utf8 } from "./canon.mjs";
import { verifyApproval } from "./verify.mjs";

const sha256 = (b) => createHash("sha256").update(b).digest();
const ORIGIN = "http://localhost:8787";
const passkey = generateKeyPairSync("ec", { namedCurve: "P-256" });
const other = generateKeyPairSync("ec", { namedCurve: "P-256" });
const spki = (k) => b64u(k.publicKey.export({ format: "der", type: "spki" }));

function passkeySign(object, { key = passkey, origin = ORIGIN, flags = 0x05, rpId = "localhost" } = {}) {
  const clientDataJSON = Buffer.from(JSON.stringify({ type: "webauthn.get", challenge: b64u(sha256(utf8(canon(object)))), origin }));
  const authenticatorData = Buffer.concat([sha256(utf8(rpId)), Buffer.from([flags]), Buffer.from([0, 0, 0, 1])]);
  const signature = sign("sha256", Buffer.concat([authenticatorData, sha256(clientDataJSON)]), key.privateKey);
  return { authenticatorData: b64u(authenticatorData), clientDataJSON: b64u(clientDataJSON), signature: b64u(signature) };
}

const NOW = 1_800_000_000;
const merge = { class: "mittel", type: "merge", target: "Pull-Request 42", scope: "in release/1.4, Commit 9c1e2ab" };
const install = { class: "hoch", type: "werkzeug", target: "Bash außerhalb der Sandbox", scope: "brew install jq" };
let counter = 0;
const newHost = () => ({ origin: ORIGIN, rpId: "localhost", session: "s1", pinnedKey: spki(passkey), maxSessionSeconds: 8 * 3600,
  usedNonces: new Set(), openAsks: new Map([["a1", { action: merge }], ["a2", { action: install }]]) });
const approval = (ask_id, action, extra = {}) => ({ v: 1, kind: "approval", ask_id, session: "s1", action, answer: "ja",
  exp: NOW + 300, nonce: `n${++counter}`, ...extra });
const run = (env, host = newHost()) => verifyApproval(env, host, NOW);

const tests = {
  "Geste je Freigabe wird angenommen": () => {
    const a = approval("a1", merge);
    assert.equal(run({ approval: a, assertion: passkeySign(a) }).ok, true);
  },
  "geänderte Handlung nach dem Signieren wird abgelehnt": () => {
    const a = approval("a1", merge);
    const forged = { ...a, ask_id: "a2", action: install };
    assert.match(run({ approval: forged, assertion: passkeySign(a) }).reason, /anderer Wortlaut/);
  },
  "fremder Schlüssel wird abgelehnt": () => {
    const a = approval("a1", merge);
    assert.match(run({ approval: a, assertion: passkeySign(a, { key: other }) }).reason, /angehefteten Schlüssel/);
  },
  "fremde Herkunft wird abgelehnt": () => {
    const a = approval("a1", merge);
    assert.match(run({ approval: a, assertion: passkeySign(a, { origin: "http://localhost:9999" }) }).reason, /Herkunft/);
  },
  "fremde Domain wird abgelehnt": () => {
    const a = approval("a1", merge);
    assert.match(run({ approval: a, assertion: passkeySign(a, { rpId: "example.org" }) }).reason, /anderen Domain/);
  },
  "ohne Prüfung der Person wird abgelehnt": () => {
    const a = approval("a1", merge);
    assert.match(run({ approval: a, assertion: passkeySign(a, { flags: 0x01 }) }).reason, /Prüfung der Person/);
  },
  "abgelaufene Freigabe wird abgelehnt": () => {
    const a = approval("a1", merge, { exp: NOW - 1 });
    assert.match(run({ approval: a, assertion: passkeySign(a) }).reason, /abgelaufen/);
  },
  "zweite Verwendung wird abgelehnt": () => {
    const host = newHost();
    const a = approval("a1", merge);
    const env = { approval: a, assertion: passkeySign(a) };
    assert.equal(run(env, host).ok, true);
    assert.match(run(env, host).reason, /schon einmal/);
  },
  "Freigabe für eine andere Sitzung wird abgelehnt": () => {
    const a = approval("a1", merge, { session: "s2" });
    assert.match(run({ approval: a, assertion: passkeySign(a) }).reason, /Sitzung/);
  },
  "Handlung, die nicht angefragt war, wird abgelehnt": () => {
    const a = approval("a1", install);
    assert.match(run({ approval: a, assertion: passkeySign(a) }).reason, /nicht die angefragte/);
  },
  "ohne angehefteten Schlüssel wird abgelehnt": () => {
    const a = approval("a1", merge);
    assert.match(run({ approval: a, assertion: passkeySign(a) }, { ...newHost(), pinnedKey: null }).reason, /kein Schlüssel/);
  },
  "Sitzungsschlüssel: mittlere Klasse wird angenommen": () => {
    const s = sessionEnvelope(approval("a1", merge));
    assert.equal(run(s).ok, true);
  },
  "Sitzungsschlüssel: hohe Klasse braucht eine frische Geste": () => {
    assert.match(run(sessionEnvelope(approval("a2", install))).reason, /frische Geste/);
  },
  "Sitzungsschlüssel: abgelaufen wird abgelehnt": () => {
    assert.match(run(sessionEnvelope(approval("a1", merge), { iat: NOW - 7200, exp: NOW - 1 })).reason, /abgelaufen/);
  },
  "Sitzungsschlüssel: zu lange Laufzeit wird abgelehnt": () => {
    assert.match(run(sessionEnvelope(approval("a1", merge), { exp: NOW + 30 * 86400 })).reason, /länger/);
  },
  "Sitzungsschlüssel: nicht vom Passkey beglaubigt wird abgelehnt": () => {
    assert.match(run(sessionEnvelope(approval("a1", merge), {}, other)).reason, /angehefteten Schlüssel/);
  },
  "Sitzungsschlüssel: geänderte Handlung wird abgelehnt": () => {
    const env = sessionEnvelope(approval("a1", merge));
    env.approval = { ...env.approval, answer: "nein" };
    assert.match(run(env).reason, /Sitzungsschlüssels passt nicht/);
  },
  "Sitzungsschlüssel: selbst erweiterte Klassen werden abgelehnt": () => {
    const env = sessionEnvelope(approval("a2", install));
    env.delegation = { ...env.delegation, classes: ["niedrig", "mittel", "hoch"] };
    assert.match(run(env).reason, /anderer Wortlaut/);
  },
};

function sessionEnvelope(a, overrides = {}, signer = passkey) {
  const session = generateKeyPairSync("ec", { namedCurve: "P-256" });
  const delegation = { v: 1, kind: "session-key", key: spki(session), iat: NOW, exp: NOW + 8 * 3600,
    classes: ["niedrig", "mittel"], nonce: `d${++counter}`, ...overrides };
  const sessionSignature = b64u(sign("sha256", Buffer.from(utf8(canon(a))), { key: session.privateKey, dsaEncoding: "ieee-p1363" }));
  return { approval: a, sessionSignature, delegation, delegationAssertion: passkeySign(delegation, { key: signer }) };
}

let failed = 0;
for (const [name, fn] of Object.entries(tests)) {
  try { fn(); console.log(`ok    ${name}`); } catch (e) { failed++; console.log(`FEHL  ${name}\n      ${e.message}`); }
}
console.log(`\n${Object.keys(tests).length - failed} von ${Object.keys(tests).length} bestanden`);
process.exit(failed ? 1 : 0);
