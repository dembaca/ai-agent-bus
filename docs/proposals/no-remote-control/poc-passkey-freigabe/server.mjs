// Start: node server.mjs   (dann http://localhost:8787 öffnen)
// Ein Prozess spielt zwei Rollen, die im echten Aufbau getrennt wären:
//  - „Konsole": liefert die Seite aus und reicht Freigaben weiter (ihr wird nicht vertraut)
//  - „Rechner des Agenten": heftet den Schlüssel an und prüft (verify.mjs)

import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { verifyApproval, fingerprint } from "./verify.mjs";

const PORT = 8787;
const here = dirname(fileURLToPath(import.meta.url));

const host = {
  origin: `http://localhost:${PORT}`,
  rpId: "localhost",
  session: "agent-beispiel-7f3a",
  pinnedKey: null,
  maxSessionSeconds: 8 * 3600,
  usedNonces: new Set(),
  openAsks: new Map([
    ["ask-101", { text: "Wie soll ich vorgehen: erst die Tests, dann der Umbau?",
      action: { class: "niedrig", type: "vorgehen", target: "Umbau des Parsers", scope: "Reihenfolge: Tests zuerst" } }],
    ["ask-102", { text: "Merge des Pull-Requests 42 in den Release-Zweig?",
      action: { class: "mittel", type: "merge", target: "Pull-Request 42", scope: "in release/1.4, Commit 9c1e2ab" } }],
    ["ask-103", { text: "Darf ich `brew install jq` außerhalb der Sandbox ausführen?",
      action: { class: "hoch", type: "werkzeug", target: "Bash außerhalb der Sandbox", scope: "brew install jq" } }],
  ]),
};

const files = { "/": ["index.html", "text/html"], "/canon.mjs": ["canon.mjs", "text/javascript"] };

async function body(req) {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

function send(res, status, value) {
  res.writeHead(status, { "content-type": "application/json; charset=utf-8" });
  res.end(JSON.stringify(value));
}

createServer(async (req, res) => {
  try {
    if (req.method === "GET" && files[req.url]) {
      const [name, type] = files[req.url];
      res.writeHead(200, { "content-type": `${type}; charset=utf-8` });
      return res.end(await readFile(join(here, name)));
    }
    if (req.method === "GET" && req.url === "/asks") {
      return send(res, 200, { session: host.session, pinned: host.pinnedKey ? fingerprint(host.pinnedKey) : null,
        asks: [...host.openAsks].map(([id, a]) => ({ id, ...a })) });
    }
    if (req.method === "POST" && req.url === "/pin") {
      // Im echten Aufbau: ein Schritt am Rechner, bei dem die Person den Fingerabdruck vergleicht.
      const { spki } = await body(req);
      host.pinnedKey = spki;
      console.log(`\n[Rechner] Schlüssel angeheftet. Fingerabdruck: ${fingerprint(spki)}`);
      console.log("[Rechner] Vergleiche ihn mit dem Fingerabdruck auf der Seite.");
      return send(res, 200, { fingerprint: fingerprint(spki) });
    }
    if (req.method === "POST" && req.url === "/verify") {
      const result = verifyApproval(await body(req), host);
      console.log(result.ok
        ? `[Rechner] ANGENOMMEN (${result.how}): ${result.answer} zu ${result.action.type} „${result.action.target}", ${result.action.scope}`
        : `[Rechner] ABGELEHNT: ${result.reason}`);
      return send(res, 200, result);
    }
    send(res, 404, { error: "nicht gefunden" });
  } catch (e) {
    send(res, 400, { ok: false, reason: `Fehler: ${e.message}` });
  }
}).listen(PORT, "127.0.0.1", () => {
  console.log(`PoC läuft: http://localhost:${PORT}  (Strg+C beendet)`);
});
