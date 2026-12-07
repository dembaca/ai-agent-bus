# PoC: Freigaben mit Passkey

Ein Versuch zu Abschnitt 7 des Papiers [`../zentrale-rechte.md`](../zentrale-rechte.md): Wie fühlt es sich an, wenn eine Person Freigaben mit einem eigenen Schlüssel signiert und der Rechner des Agenten selbst prüft? Kein Entwurf für den Einbau in den Choirbus, und ohne Verbindung zum Bus.

## Starten

```
cd poc-passkey-freigabe
node server.mjs
```

Dann `http://localhost:8787` in Chrome oder Safari öffnen (genau diese Adresse; `127.0.0.1` geht nicht, weil der Passkey an `localhost` hängt). Das Terminal zeigt die Urteile des Rechners. Braucht nur Node, keine Pakete.

## Was zu sehen ist

1. **Schlüssel anlegen und anheften:** einmal; den Fingerabdruck auf der Seite mit dem im Terminal vergleichen.
2. **Sitzungsschlüssel beglaubigen:** eine Geste; danach sind Freigaben niedriger und mittlerer Klasse ein Klick ohne Systemdialog.
3. **Drei Beispiel-Anfragen** (niedrig, mittel, hoch), je mit „Ja, mit Geste" und „Ja, ein Klick". Die hohe Klasse lehnt der Rechner mit dem Sitzungsschlüssel ab.
4. **Zwei Fälschungen:** Der Überbringer ändert die Freigabe nach dem Signieren (wird abgelehnt). Die Seite zeigt etwas anderes an, als sie signieren lässt (wird angenommen: Dagegen schützt die Signatur nicht).

## Dateien

- `index.html`: die Seite, in der Rolle der Konsole.
- `server.mjs`: liefert die Seite aus und reicht Freigaben an das Prüfprogramm.
- `verify.mjs`: das Prüfprogramm, in der Rolle des Rechners des Agenten.
- `canon.mjs`: die eindeutige Kodierung, von beiden Seiten benutzt.
- `test.mjs`: 18 Prüfungen des Prüfprogramms mit einem nachgebildeten Passkey (`node test.mjs`).

## Was der Versuch nicht zeigt

- Den Weg des Schlüssels zum Rechner: Hier heftet die Seite ihn über den Server an; echt wäre das ein eigener Schritt am Rechner.
- Mehrere Geräte, Verlust eines Schlüssels, abgeglichene Passkeys.
- Antworten aus dem Chat.
- Der Sitzungsschlüssel lebt nur im geöffneten Tab; nach dem Neuladen ist er weg.
- Mit einem echten Passkey im Browser hat der Verfasser es nicht ausprobiert; geprüft ist das Prüfprogramm mit nachgebildeten Signaturen und dass der Server startet.
