// Das Prüfprogramm: die Rolle des Rechners, auf dem der Agent läuft.
// Es kennt nur den angehefteten öffentlichen Schlüssel der Person, die
// erwartete Herkunft der Seite und seine eigene Liste verbrauchter Einmalwerte.
// Es vertraut weder der Seite noch dem Server, der die Freigabe überbringt.

import { createHash, createPublicKey, verify as cryptoVerify } from "node:crypto";
import { canon, b64u, unb64u, utf8 } from "./canon.mjs";

const sha256 = (bytes) => createHash("sha256").update(bytes).digest();
const same = (a, b) => Buffer.compare(Buffer.from(a), Buffer.from(b)) === 0;

export function fingerprint(spkiB64u) {
  return sha256(unb64u(spkiB64u)).toString("hex").match(/.{4}/g).slice(0, 8).join(" ");
}

// Prüft eine Passkey-Signatur über ein Objekt: Die Herausforderung muss der
// Hashwert der eindeutigen Kodierung des Objekts sein.
function checkAssertion(object, assertion, host, needFreshGesture) {
  const clientDataBytes = unb64u(assertion.clientDataJSON);
  const client = JSON.parse(Buffer.from(clientDataBytes).toString("utf8"));
  if (client.type !== "webauthn.get") return "Typ der Signatur ist nicht webauthn.get";
  if (client.origin !== host.origin) return `Herkunft ${client.origin} ist nicht ${host.origin}`;
  const expected = b64u(sha256(utf8(canon(object))));
  if (client.challenge !== expected) return "Signiert wurde ein anderer Wortlaut als der vorgelegte";
  const auth = unb64u(assertion.authenticatorData);
  if (auth.length < 37) return "Authenticator-Daten zu kurz";
  if (!same(auth.subarray(0, 32), sha256(utf8(host.rpId)))) return "Signatur gehört zu einer anderen Domain";
  const flags = auth[32];
  if (!(flags & 0x01)) return "Keine Anwesenheit der Person bestätigt";
  if (needFreshGesture && !(flags & 0x04)) return "Keine Prüfung der Person (Fingerabdruck, Gesicht oder PIN)";
  const key = createPublicKey({ key: Buffer.from(unb64u(host.pinnedKey)), format: "der", type: "spki" });
  const signed = Buffer.concat([Buffer.from(auth), sha256(clientDataBytes)]);
  if (!cryptoVerify("sha256", signed, key, Buffer.from(unb64u(assertion.signature)))) {
    return "Signatur passt nicht zum angehefteten Schlüssel";
  }
  return null;
}

function checkCommon(approval, host, now) {
  if (approval.v !== 1 || approval.kind !== "approval") return "Unbekanntes Format";
  if (approval.session !== host.session) return `Freigabe gilt für Sitzung ${approval.session}, nicht für diese`;
  if (!(approval.exp > now)) return "Freigabe ist abgelaufen";
  if (host.usedNonces.has(approval.nonce)) return "Freigabe wurde schon einmal verwendet";
  const ask = host.openAsks.get(approval.ask_id);
  if (!ask) return `Keine offene Anfrage ${approval.ask_id}`;
  if (canon(ask.action) !== canon(approval.action)) return "Die freigegebene Handlung ist nicht die angefragte";
  return null;
}

// host: { origin, rpId, pinnedKey, session, usedNonces:Set, openAsks:Map }
// envelope: { approval, assertion }                      Geste je Freigabe
//       oder { approval, sessionSignature, delegation, delegationAssertion }
export function verifyApproval(envelope, host, now = Math.floor(Date.now() / 1000)) {
  const { approval } = envelope;
  if (!host.pinnedKey) return { ok: false, reason: "Am Rechner ist kein Schlüssel angeheftet" };
  let reason = checkCommon(approval, host, now);
  if (reason) return { ok: false, reason };

  let how;
  if (envelope.assertion) {
    reason = checkAssertion(approval, envelope.assertion, host, true);
    how = "frische Geste mit dem Passkey";
  } else {
    const { delegation, delegationAssertion, sessionSignature } = envelope;
    if (!delegation || delegation.kind !== "session-key") return { ok: false, reason: "Keine Beglaubigung des Sitzungsschlüssels" };
    reason = checkAssertion(delegation, delegationAssertion, host, true);
    if (!reason && !(delegation.exp > now)) reason = "Sitzungsschlüssel ist abgelaufen";
    if (!reason && delegation.exp - delegation.iat > host.maxSessionSeconds) reason = "Sitzungsschlüssel gilt länger, als dieser Rechner zulässt";
    if (!reason && !delegation.classes.includes(approval.action.class)) {
      reason = `Klasse „${approval.action.class}" braucht eine frische Geste; der Sitzungsschlüssel deckt nur ${delegation.classes.join(", ")}`;
    }
    if (!reason) {
      const sessionKey = createPublicKey({ key: Buffer.from(unb64u(delegation.key)), format: "der", type: "spki" });
      const ok = cryptoVerify("sha256", Buffer.from(utf8(canon(approval))),
        { key: sessionKey, dsaEncoding: "ieee-p1363" }, Buffer.from(unb64u(sessionSignature)));
      if (!ok) reason = "Signatur des Sitzungsschlüssels passt nicht zum vorgelegten Wortlaut";
    }
    how = "Sitzungsschlüssel, vom Passkey beglaubigt";
  }
  if (reason) return { ok: false, reason };
  host.usedNonces.add(approval.nonce);
  return { ok: true, how, action: approval.action, answer: approval.answer };
}
