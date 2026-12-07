# Prüfberichte zu „Zentrale Rechte und der Nachweis gegen Fernsteuerung"

Drei unabhängige Prüfer (Unteragenten des Verfassers), 2026-12-06, gekürzt wiedergegeben. Geprüft wurde die erste Fassung des Abschnitts. Die Urteile im Überblick stehen in [`zentrale-rechte.md`](zentrale-rechte.md), Abschnitt 7.9. Die Prüfer haben die meisten Quellen nur als Zusammenfassung gelesen; der Verfasser hat keine nachgelesen. Die Angaben zum Code beziehen sich auf den Zweig für Version 0.111.0 des Bus-Repositorys, Stand 2026-12-06.

## 1. Der heutige Stand, gegen den Code geprüft

Zur Rollentabelle:

- **Rechte des Administrators: gestützt.** Routen mit Prüfung der Gruppe in `services/auth/internal/admin/admin.go`.
- **Notbremse als Recht des Administrators: widerlegt.** Sie ist eine Datei am Login-Dienst (`services/auth/internal/callout/brake.go`); wer sie bedient, ist dessen Betreiber.
- **„Verweigert nur neue Zugänge": teilweise widerlegt.** Sie entfernt auch die bestehende Zustellung an die Gehaltenen (`services/auth/internal/consumers/manager.go`); die Verbindung selbst trennt sie nicht.
- **Kein Löschen eines Homes: gestützt.**
- **Home-Owner ohne Befugnis: gestützt, nur per Suche geprüft.**
- **Mandat braucht eine vertraute Person: gestützt** (`mcp/src/choirbus/mandate.py`).

Zur Tabelle der Wege:

- **Administrator überschreibt die Zuordnung von Name zu Person: gestützt** (`admin/accounts.go`, `directory/directory.go`). Schranken: Ziel-Identität einmal angemeldet, Revision, Protokollzeile. Eine Prüfung gegen Mattermost gibt es für diese Zuordnung nicht.
- **Wirkung auch ohne die Einstellung „allein der Login-Dienst": gestützt** (`mcp/src/choirbus/nats_port.py`); eine Freigabe braucht dort zusätzlich einen Freigeber-Datensatz, ebenfalls vom Login-Dienst.
- **Der Administrator schaltet die Einstellung selbst ein: gestützt**; der Rechner hat kein Veto (`mcp/src/choirbus/planb.py`).
- **Bescheinigung unsigniert: gestützt** (`callout/attest.go`).
- **Bridge: gestützt**, unvollständig: Sie signiert auch den Datensatz für die Fehlersicht, für die Krone und für Versionshinweise. Den Setzer eines Mandats schreibt die Bridge.
- **Betrieb über Mattermost: gestützt** (`mcp/src/choirbus/client.py`).
- **Kein Rechner prüft die Signatur einer Version: gestützt** (`mcp/src/choirbus/release.py`).
- **„Übernommener Konsolen-Server: heute nichts dergleichen": widerlegt.** Er liefert jeden Commit über den Marketplace und ändert die Einstellungen außerhalb des Fingerabdrucks. Richtig ist nur, dass er heute nicht als Person antworten kann.

Übersehene Wege: die Paket-Registry; DNS und Zertifikat der Konsole; der Kronen-Datensatz der Bridge; der Registrar im Betrieb über Mattermost; Schreibrecht auf den Verzeichnis-Speicher im Nachrichtenserver.

Nicht geprüft: der Code der Bridge, die Rechte im Nachrichtenserver, die Architekturentscheidungen im Wortlaut, der Web-Teil der Konsole, das Verhalten im Betrieb.

## 2. Kryptographie

- **Die Signatur bindet Wortlaut, Kennung und Sitzung: gestützt, nur als Eigenbau.** Die Browser-Erweiterungen dafür wurden 2020 gestrichen; die bestätigte Zahlung im Browser gibt es nur für Zahlungen. Üblich ist der Hashwert eines eindeutig kodierten Objekts als Herausforderung. Gebunden werden sollte die typisierte Handlung: Bei erzählten Karten gelangen in einer Arbeit Fälschungen in 0,54 der Fälle, bei gebundenen in 0,03.
- **Der Server des Agenten prüft selbsttätig: gestützt.** Folge: Der Passkey hängt an der Domain der Konsole; sie wird Vertrauensanker, ein Wechsel entwertet alle Schlüssel.
- **„Ein Klick": unentschieden, eher widerlegt.** Jede Signatur braucht eine eigene Geste, mit Prüfung der Person einen Dialog des Betriebssystems (nur aus Suchzusammenfassungen).
- **Passkeys nehmen die Schlüsselverwaltung ab: gestützt, zu schwach gewichtet.** Der Abgleichdienst wird eine neue zentrale Partei; abgeglichene Passkeys erreichen bei NIST höchstens die mittlere Stufe.
- **Anheften am Rechner, neuer Schlüssel nach Verlust: unentschieden.** Offen ist, wie der Schlüssel echt zum Rechner kommt. Vergleiche von Fingerabdrücken scheitern in Studien (21 von 28 Teilnehmenden ohne erfolgreiche Prüfung).
- **Signatur des Herstellers: als Verbesserung gestützt, als Erfüllung der Regel widerlegt.** Der Schlüssel des Herstellers ist der letzte Steuerweg; nötig sind Schutz gegen Zurückstufen, getrennte Rollen, Schwellenwert, ein öffentliches Protokoll.
- **Vorab signierte Regeln: unentschieden.** Widerruf braucht Zustand und Verteilung; ein zentraler Dienst kann ihn zurückhalten.
- **„Angezeigt ist nicht signiert": gestützt; die Abhilfen sind zu optimistisch.** Der zweite Anzeigeweg ergab in 137 von 140 Fällen keinen Unterschied.
- **Tests als Nachweis: unentschieden.** Kein gefundenes Vergleichsprodukt belegt „der Server kann bei dir nichts ausführen".

Quellen:

- W3C WebAuthn, Streichung der Transaktions-Erweiterungen: https://github.com/w3c/webauthn/issues/1386
- Secure Payment Confirmation, Unterstützung: https://caniuse.com/wf-secure-payment-confirmation
- Approve What, Exactly?, 2026: https://arxiv.org/html/2610.21063v1
- Prüfung von Passkey-Signaturen durch Dritte: https://github.com/intyga-dev/verify
- NIST SP 800-63B-4: https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-63B-4.pdf
- When Signal hits the Fan, NDSS 2017: https://www.ndss-symposium.org/wp-content/uploads/2017/09/09-when-signal-hits-the-fan-on-the-usability-and-security-of-state-of-the-art-secure-mobile-messaging.pdf
- The Update Framework, Spezifikation: https://github.com/theupdateframework/specification/blob/master/tuf-spec.md
- Survivable Key Compromise in Software Update Systems, 2010: https://www.freehaven.net/~arma/tuf-ccs2010.pdf
- Transparenzprotokolle mit Zeugen: https://arxiv.org/pdf/1503.08768
- Capability-Token (Macaroons, Biscuit, UCAN), Überblick: https://nhimg.org/capability-tokens-macaroons-biscuits-and-ucan-guide
- Entwurf zu signierten Bestätigungen: https://datatracker.ietf.org/doc/html/draft-yossif-psea-02
- Selbst gehostete Bauläufer als Hintertür: https://www.sysdig.com/blog/how-threat-actors-are-using-self-hosted-github-actions-runners-as-backdoors
- Kaseya VSA 2021: https://www.cloudskope.com/breaches/kaseya-vsa-ransomware-2021

Abgerufen und zusammengefasst gelesen: die erste, dritte und vierte Quelle; alle übrigen nur als Suchzusammenfassung.

## 3. Bedienbarkeit und Akzeptanz

- **„Selten Vertrauen herstellen, häufig signiert entscheiden löst die Sorge der Betreuung": widerlegt in der Gewichtung.** Die Signatur macht Freigaben echt, nicht seltener. Nutzer nehmen 93 Prozent der Rechteabfragen an; aus zweiter Hand: Nur 13,6 Prozent von 1.053 Testern erkannten einen gefährlichen Befehl, die Ablehnquote fiel nach 50 Abfragen von 17 auf 5 Prozent. Tragend sind die vorab signierten Regeln: Abgrenzung statt Rückfrage senkte Abfragen in einem Bericht um 84 Prozent.
- **Passkey bindet den Wortlaut: unentschieden, schwächer als dargestellt.** Eine übernommene Konsole bleibt Steuerserver, solange sie die Seite ausliefert.
- **Signaturprüfung am Rechner: gestützt, unvollständig.** Eine gültige Signatur half beim Einbruch in ein Bausystem nicht; es fehlen Schwellensignatur, Schutz gegen Zurückstufen, Transparenzprotokoll, nachvollziehbarer Bau, Selbstaktualisierung als Voreinstellung aus.
- **Tests als Nachweis: unentschieden, für regulierte Kunden zu schwach.** Verlangt werden laut Sekundärquellen ein unabhängiger Penetrationstest, ein Prüfbericht, Auditrechte, Stückliste und Herkunftsnachweis. Primärtexte der Aufsicht nicht gelesen.
- **Ein Administrator „nimmt nur weg oder ordnet zu": widerlegt in der Formulierung.** Zuordnen ist Befehlsgewalt, sobald es Personen trifft. Es fehlen: Ausscheiden einer Person, echter Not-Halt, Aufbewahrungs- und Löschfristen, Vier-Augen-Prinzip und unveränderliches Protokoll, Trennung von Administrator und Betreiber, Mitbestimmung bei Protokollen über Freigaben.
- **Wahrnehmung als Steuerserver: gestützt.** Entschärfend wirkten bei vergleichbaren Werkzeugen: nur ausgehende Verbindungen, kein zentraler Ausführungsweg, enge Rechte.
- **Erst der Versuch mit signierten Antworten, dann der Admin-Bereich: widerlegt.** Zuerst: Signaturprüfung am Rechner; die Einstellung „allein der Login-Dienst" nicht durch den Administrator schaltbar; Vier-Augen-Prinzip und Protokoll; Antworten im Chat nur für niedrige Klassen; vorab signierte Regeln.

Quellen:

- Anthropic, Claude Code auto mode: https://www.anthropic.com/engineering/claude-code-auto-mode
- Anthropic, Claude Code sandboxing: https://www.anthropic.com/engineering/claude-code-sandboxing
- W3C WebAuthn, Vorschlag zur Anzeige von Transaktionstext: https://github.com/w3c/webauthn/issues/2022
- Human-in-the-loop breaks at the fiftieth approval: https://dev.to/steve-o/human-in-the-loop-breaks-at-the-fiftieth-approval-2i71
- Gewöhnung an Sicherheitswarnungen: https://scholarsarchive.byu.edu/cgi/viewcontent.cgi?article=7401&context=facpub
- Kaseya VSA ransomware attack: https://en.wikipedia.org/wiki/Kaseya_VSA_ransomware_attack
- Fernwartungswerkzeuge als Angriffsweg: https://adminbyrequest.com/en/blogs/how-attackers-turn-your-remote-management-tools-against-you
- Mitbestimmung bei Software und KI-Systemen: https://hammer-rechtsanwaelte.de/neuigkeiten-detail/mitbestimmung-des-betriebsrats-bei-software-und-ki-systemen
