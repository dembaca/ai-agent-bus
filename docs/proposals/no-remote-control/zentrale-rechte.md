# Zentrale Rechte und der Nachweis gegen Fernsteuerung

> Ein Vorschlag, kein Beschluss: Abschnitt 7 eines Konzeptpapiers aus einem anderen Projekt, übernommen
> als Eingang für das Ziel, die Regel gegen Fernsteuerung zu entwerfen. Entschieden ist nur die Regel
> selbst (7.8, Frage 1). Verweise auf andere Abschnitte des Konzeptpapiers (3.4, 4.4) zeigen auf Text,
> der nicht in diesem Repository liegt. Was für die Veröffentlichung geändert wurde, steht in der
> [README](README.md).

## 7. Zentrale Rechte und der Nachweis gegen Fernsteuerung

Stand: 2026-12-06, zweite Fassung, nach der Prüfung durch drei unabhängige Agenten überarbeitet (Abschnitt 7.9). Anlass ist ein Gespräch mit dem Owner des Repositorys am selben Tag über einen Admin-Bereich in der Konsole. Seine Vorgabe: Es darf kein Recht im Choirbus geben, das zu einer Ausführung in einem fremden Agenten führt. Bekäme der Bus die Rechte eines Steuerservers in einem Botnetz, wäre die Akzeptanz dahin, gerade in sicherheitsempfindlichen Umgebungen, und mit solchen haben wir es in der Regel zu tun. Zugleich darf die Absicherung den Nutzen nicht aufheben: Ein Produkt, das laufende Agenten nur mit dauernder Betreuung durch Freigaben arbeiten lässt, verliert seinen Zweck. Dem Gedanken, das seltene Herstellen von Vertrauen vom häufigen Entscheiden zu trennen, hat er zugestimmt; die Prüfung hat diesen Gedanken in der Richtung bestätigt und in drei Punkten zurechtgerückt (7.4).

Die Aussagen zum heutigen Stand (7.2, 7.3) stammen aus zwei unabhängigen Durchsichten des Codes und der Architekturdokumentation auf dem Zweig für Version 0.111.0 durch Unteragenten. Der Verfasser hat davon selbst nachgelesen: wie eine Sitzung über NATS ihre vertrauten Personen bestimmt, und die Risikoeinträge zur Bridge, zur Konsole als Installationsweg und zur Adresse der Konsole. Nicht geprüft sind der Code der Bridge selbst, die Rechte im Nachrichtenserver und das Verhalten im Betrieb.

### 7.1 Die Regel, die nachzuweisen ist

Kein Dienst, den ein Betreiber oder Administrator des Busses in der Hand hat, darf festlegen,

1. wessen Wort ein fremder Agent als Auftrag oder als Freigabe nimmt, oder
2. welcher Code auf einem fremden Rechner läuft.

Gemeint sind Login-Dienst, Bridge, Konsole, Nachrichtenserver und Chat sowie die Rollen Administrator, Home-Owner und Koordinator. Ein Administrator verwaltet Räume und Zustellung, nie Befehlsgewalt.

Die erste Fassung fasste die Regel weiter („kein zentrales Recht"). Das ist nicht erfüllbar, und die Prüfung hat es gezeigt. Es bleiben Vertrauensanker, die man nennen muss, statt sie zu leugnen:

- **Der Hersteller.** Wer die Versionen signiert, bestimmt den Code, sobald Rechner sich selbst aktualisieren.
- **Die Adresse der Konsole**, samt DNS und Zertifikat, wenn Schlüssel der Personen an ihr hängen (7.5).
- **Der Abgleichdienst für Schlüssel**, falls Personen abgeglichene Passkeys nutzen.

Die Regel steht so heute nirgends. Die Architekturdokumentation sagt „Befugnis kommt aus Vertrauen, nicht aus einer Rolle oder einem Kanal" und „der Koordinator leitet weiter, er ermächtigt nie". Eine Aussage zur Fernsteuerung durch zentrale Dienste fehlt.

### 7.2 Wer heute was darf

| Rolle | Was sie heute kann | Auftrag oder Freigabe beim fremden Agenten? |
|---|---|---|
| Owner eines Agenten | Vertrauensliste am Rechner setzen, Mandate geben, eigene Anfragen beantworten | nur bei den eigenen Agenten; so gewollt |
| Owner eines Homes | Mitgliederliste des Homes pflegen | nein; kein Code der Agenten liest den Home-Owner als Befugnis (per Suche geprüft) |
| Koordinator | weiterleiten, zuweisen | nein; ein Mandat braucht eine vertraute Person der jeweiligen Sitzung |
| Administrator (Mitglied einer Keycloak-Gruppe, die der Login-Dienst benennt) | Homes anlegen oder ersetzen, Owner setzen, „öffentlich" schalten, Bridge-Bindungen und die Umschalter für den Betrieb über NATS setzen, die Zuordnung von Chat-Konto zu Person setzen, Ansprüche bestätigen | **ja, mittelbar**, siehe 7.3 |
| Betreiber des Login-Dienstes | die Notbremse, eine Datei am Dienst: keine neuen Zugänge für eine Person oder für alle | nein; sie nimmt nur weg |

Was fehlt:

- Ein Home lässt sich nicht löschen.
- Laufende Agenten lassen sich zentral nicht stoppen, starten oder neu starten. Die Notbremse verweigert neue Zugänge und entfernt die Zustellung an die Gehaltenen, binnen bis zu 15 Minuten; sie trennt keine Verbindung und stoppt keinen Agenten.
- Hooks, Konfiguration oder Skill-Text lassen sich nicht in einen laufenden Agenten schieben.

### 7.3 Wo die Regel heute nicht gilt

Der Stand ist schlechter, als die Gespräche bisher annahmen. Die Architekturdokumentation führt die folgenden Punkte selbst als Risiken; neu ist nur, sie nebeneinander an der Regel zu messen.

| Wer | Weg zum Auftrag, zur Freigabe oder zum Code |
|---|---|
| Administrator des Login-Dienstes | Er kann die Zuordnung „dieser Name ist diese Person" überschreiben. In einem Home über NATS löst der Login-Dienst die Namen auf, die der Owner am Rechner als vertraut eingetragen hat. Mit der Einstellung, nach der allein der Login-Dienst sagt, wer vertraut ist (Plan B, Baustein 4), zählt vom Rechner nichts außer den Namen; der Administrator kann sie selbst einschalten, der Rechner hat kein Veto. Die Bescheinigungen des Login-Dienstes sind nicht signiert. Schranken: Die Ziel-Identität muss einmal angemeldet gewesen sein, jede Änderung trägt eine Revision und eine Protokollzeile, und sie wirkt erst mit der nächsten Bescheinigung |
| Administrator des Login-Dienstes, zweiter Weg | Wer den Namen des verantwortlichen Menschen einer Sitzung auf sich umbindet, bekommt auch deren Rechteabfragen des Harness zugestellt und kann sie beantworten. Das ist Ausführung auf einem fremden Rechner. Gefunden vom Entwicklerteam bei der Bestätigung dieser Tabelle am 2026-12-06 (Entwurf des Pull-Requests #644), vom Verfasser nicht nachgelesen |
| Wer in den Verzeichnis-Speicher im Nachrichtenserver schreiben kann | dasselbe, am Admin-Weg und am Protokoll vorbei (Risikoeintrag zum Verzeichnis, RISK-15) |
| Wer die Bridge oder ihren Zugang hält | Die Bridge allein bürgt dafür, dass ein Beitrag über NATS von einer Person stammt; sie wählt die Kennung und signiert das nicht. Sie signiert die Datensätze für Mandate, für die Zustellung von Anfragen, für die Krone, für die Fehlersicht und für Versionshinweise. Ein Mandat zählt nur, wenn sein Setzer eine vertraute Person der Sitzung ist, aber den Setzer schreibt die Bridge. Der frühere Plan, jedes Ereignis einer Person mit einem am Rechner angehefteten Schlüssel zu signieren, wurde zurückgenommen (Risikoeintrag zur Bridge, RISK-21). Im Betrieb über Mattermost signiert der Registrar dieselben Datensätze |
| Wer die Bridge hält, zweiter Weg | Er schreibt die Anfrage, die der Mensch sieht, und kann Antworten auf Rechteabfragen des Harness fälschen, die Werkzeugaufrufe freigeben (Risikoeintrag zur Bridge als einzigem Weg, RISK-36) |
| Betreiber oder Administrator des Chats | Im Betrieb über Mattermost prüft der Agent das Konto der Person mit seinem eigenen Zugang beim Chat-Server. Der Chat-Server kann jede Person vortäuschen |
| Wer die Konfiguration der Konsole hält | Er setzt die festgelegte Plugin-Version und zugleich die Schlüssel, mit denen die Konsole deren Signatur prüft. Kein Rechner prüft eine Signatur. Bei eingeschalteter Selbstaktualisierung läuft der so benannte Code auf jedem Rechner, ohne Schritt eines Menschen (Risikoeintrag zur Konsole als Installationsweg, RISK-33) |
| Übernommener Konsolen-Server, oder wer DNS oder Zertifikat der Konsole hält | Er liefert über den Marketplace jeden Commit und verlegt Rechner über die Einstellungen außerhalb des Fingerabdrucks in ein anderes Home oder einen anderen Betrieb, und bestimmt, welches Konto als Bridge gilt. Als Person antworten konnte er auf dem geprüften Stand nicht; die Antwort in der Konsole ist seit dem 2026-12-06 auf dem Zweig für 0.111.0 (drei Pull-Requests, vom Owner selbst gemergt) und bringt das mit der Veröffentlichung dazu (Risikoeintrag zur Konsole, RISK-12) |
| Wer einer Person eine falsche Konsolenadresse samt passendem Fingerabdruck gibt | Er bekommt einen fremden Login-Dienst, dessen Wort entscheidet, wer vertraut ist (Risikoeintrag zur Adresse der Konsole, RISK-41) |
| Wer in der Paket-Registry veröffentlichen kann | Er bestimmt den Code für Rechner mit OpenCode und pi; kein Rechner prüft (Risikoeintrag RISK-42) |
| Jeder, der in einem Home schreiben darf | Ein Sprachmodell liest den Beitrag. Dass er nur eine Bitte ist, ist eine Regel im Text, keine Sperre |

Zwei Folgerungen:

- **Der Bus hat heute Stellen, die einem Steuerserver gleichen.** Login-Dienst, Bridge, die Versionsfestlegung der Konsole und die Paket-Registry können je für sich bei fremden Agenten Aufträge, Freigaben oder Code auslösen. Der Schutz ist organisatorisch (wer in der Gruppe ist, wer die Geheimnisse hält, Protokoll, Durchsicht des Codes durch einen Menschen), nicht kryptographisch.
- **Die Vertrauensliste am Rechner ist in Homes über NATS eine Liste von Namen.** Wer die Namen auflöst, entscheidet.

Das ist kein Vorwurf an die bisherigen Entscheidungen: Sie haben den Agenten die Chat-Zugänge genommen und die Angriffsfläche am Rechner verkleinert. Der Preis war, dass das Vertrauen in die zentralen Dienste wanderte.

Was heute schon für den Bus spricht und nirgends als Argument steht: Die Agenten bauen nur ausgehende Verbindungen auf; es gibt keinen zentralen Weg, einen Befehl auszuführen, einen Agenten zu starten oder Konfiguration zu schieben; die Sandbox begrenzt, was ein gelenkter Agent kann.

### 7.4 Vorschlag

Die Prüfung hat die Gewichte der ersten Fassung verschoben. Signaturen machen Freigaben echt, aber weder seltener noch aufmerksamer. Die Sorge der dauernden Betreuung lösen nur Regeln, die Rückfragen ersparen. Deshalb in dieser Rangfolge:

**1. Weniger Freigaben: vorab signierte Regeln des Owners.**

- „Diese Klasse von Handlungen in diesem Umfang ohne Rückfrage", befristet, mit kurzer Laufzeit. Die heutigen Mandate sind der Anfang; die Klassen von Handlungen aus Abschnitt 3.4 des Konzeptpapiers geben den Rahmen.
- Ein Ziel für die Zahl der Freigaben je Person und Tag, gemessen. Belege aus der Prüfung: Nutzer nehmen den weit überwiegenden Teil von Rechteabfragen an, und die Ablehnquote sinkt mit der Zahl der Abfragen.
- Widerruf wirkt nicht „sofort": Ein zentraler Dienst kann ihn zurückhalten. Deshalb kurze Laufzeiten, und der Rechner lehnt Bedingungen ab, die er nicht kennt.

**2. Die billigen Schließungen zuerst.**

- **Signaturprüfung der Version am Rechner**, gegen Schlüssel, die mit der ersten Installation kommen, mit Schutz gegen das Zurückstufen auf eine alte, verwundbare Version. Selbstaktualisierung als Voreinstellung aus. Das schließt den einzigen Weg, auf dem heute Code ohne Schritt eines Menschen auf einen Rechner kommt.
  - *Als Kette (Gedanke des Owners, 2026-12-06):* Jede Version trägt den Schlüssel, mit dem die folgende geprüft wird. Nur die erste Installation braucht dann einen Abgleich. Das ist das übliche Verfahren bei Aktualisierungssystemen. Zu regeln: mindestens zwei Schlüssel, von denen einer genügt, damit ein verlorener Schlüssel die Kette nicht beendet; ein Schlüsselwechsel wird vom alten Schlüssel signiert; wer Versionen überspringt, geht die Kette der Wechsel nach; ein gestohlener Schlüssel entwertet alles danach, bis Rechner von Hand neu verankert werden. Der Schlüssel muss am Rechner außerhalb dessen liegen, was ein Agent schreiben kann. Nicht geprüft und entscheidend: ob die alte Version die neue prüfen kann, bevor deren Code läuft. Holt der Harness das Plugin selbst, wie Claude Code über den Marketplace, läuft neuer Code (Hooks) womöglich vor jeder Prüfung; dann braucht die Kette einen eigenen Weg der Aktualisierung oder einen kleinen, selten geänderten Starter, der prüft.
- **Die Einstellung „allein der Login-Dienst sagt, wer vertraut ist"** darf kein Administrator schalten; der Rechner des Owners muss zustimmen.
- **Vier-Augen-Prinzip und ein unveränderliches, einsehbares Protokoll** für Handlungen des Administrators und für die Versionsfestlegung.
- **Antworten im Chat** nur für Handlungen einer niedrigen Klasse.

**3. Schlüssel in der Hand der Person, für Handlungen hoher Klasse.**

- Die Person signiert die Freigabe mit einem Schlüssel, den nur sie hält. Gebunden wird die typisierte Handlung (was, woran, in welchem Umfang), die Kennung der Anfrage, die fragende Sitzung, eine Ablaufzeit und ein Einmalwert; nicht der freie Text, den der Agent geschrieben hat.
- Der Server des Agenten prüft selbsttätig gegen den Schlüssel, den er für diese Person angeheftet hat, und führt eine Liste verbrauchter Einmalwerte.
- Das hilft gegen Login-Dienst, Bridge und Chat. Es hilft **nicht** gegen die Konsole selbst, solange sie die Seite ausliefert, auf der signiert wird (7.6).
- Es ist kein „ein Klick": Jede Signatur braucht eine eigene Geste mit Dialog des Betriebssystems. Deshalb nur für hohe Klassen.
- **Der Mittelweg (2026-12-06, auf Wunsch des Owners „keine zusätzliche Freigabe je Anfrage"):** Einmal am Tag beglaubigt der Passkey mit einer Geste einen kurzlebigen Sitzungsschlüssel im Browser (etwa acht Stunden). Freigaben niedriger und mittlerer Klasse signiert der Browser danach still, mit einem Klick; der Rechner prüft die Kette aus Passkey, Sitzungsschlüssel und Freigabe. Nur die hohe Klasse verlangt eine frische Geste. Preis: Solange der Sitzungsschlüssel gilt, kann eine übernommene Konsolenseite damit Freigaben niedriger und mittlerer Klasse signieren. Ein lauffähiger Versuch liegt im Ordner [`poc-passkey-freigabe/`](poc-passkey-freigabe/) neben diesem Papier; der Owner nannte ihn am selben Tag „akzeptabel".
- **Die Klassen nach dem Maßstab des Owners (2026-12-06): Schutz des Rechners und privilegierte Werkzeuge.** Hoch ist, was den Rechner oder die Rechte des Agenten betrifft (Rechteabfragen des Harness, Verlassen der Sandbox, Geheimnisse, Berechtigungen, Installieren). Mittel sind Entscheidungen über den Inhalt des Projekts mit Wirkung nach außen (Merges, Tags, Deploys). Niedrig sind Fragen zu Vorgehen und Reihenfolge. Merges sind nach seinem Wort nicht unbedingt hohe Klasse. Der Schnitt ist ein Vorschlag des Verfassers und noch gemeinsam anzusehen; er weicht von den Klassen in Abschnitt 3.4 des Konzeptpapiers ab, die nach Umkehrbarkeit und Reichweite schneiden.

**4. Selten, am Rechner des Agenten:** das erste Anmelden, das Anheften des Schlüssels einer vertrauten Person, ein neuer Schlüssel nach Verlust. Der Vorschlag „Vertrauenslisten in der Konsole mit Bestätigung am Rechner" aus dem Ticket zur Einrichtung über die Konsole (#192, Abschnitt 4) passt dazu, wenn die Bestätigung einen Schlüssel anheftet und nicht nur einen Namen übernimmt. Offen ist, wie der Schlüssel echt zum Rechner kommt: Liefert ihn die Konsole, entscheidet wieder sie.

**Was ein Administrator danach darf.** Homes anlegen, Bridges binden, aussperren, einen fremden Agenten anhalten, die Version unter den signierten wählen, einem verwaisten Home einen Owner geben. Der Satz der ersten Fassung, das alles „nehme nur weg oder ordne zu", war zu glatt: Zuordnen ist Befehlsgewalt, sobald es bestimmt, wer eine Person ist oder wem ein Home gehört. Harmlos ist es nur unter zwei Bedingungen: Der Home-Owner hat keine Auftragsrechte gegenüber fremden Agenten, und wem ein Agent vertraut, hängt an einem am Rechner angehefteten Schlüssel, nicht an einem Namen.

**Was für einen Administrator noch fehlt** (aus der Prüfung): das Ausscheiden einer Person (wer widerruft ihr Vertrauen auf fremden Rechnern, wer übernimmt ihre Agenten und Regeln), ein echter Not-Halt, Aufbewahrungs- und Löschfristen, die Trennung von Administrator und Betreiber. Protokolle über die Freigaben von Personen sind zur Verhaltenskontrolle geeignet und damit ein Thema für die Mitbestimmung.

### 7.5 Was der Vorschlag ändert und kostet

- **Er nimmt drei Entscheidungen des Owners teilweise zurück:** dass die Bridge allein für Personen bürgt (statt einer Signatur je Ereignis); dass im Betrieb über NATS allein der Login-Dienst sagt, wer vertraut ist (Entscheidung vom 2026-11-27 laut Kommentar im Code); und für 0.110.0, die Signatur einer Version nur dort zu prüfen, wo der Administrator sie festlegt. Das sind seine Entscheidungen; dieser Abschnitt schlägt nur vor.
- **Die Adresse der Konsole wird Vertrauensanker.** Ein Passkey hängt an der Domain, bei der er registriert ist. Der Rechner muss sie anheften, und ein Wechsel der Domain entwertet alle Schlüssel.
- **Wortlaut binden geht nur als Eigenbau.** Die Erweiterungen der Browser, die signierten Text anzeigen, wurden gestrichen; die bestätigte Zahlung im Browser gibt es nur für Zahlungen und nicht in allen Browsern. Üblich ist, den Hashwert eines eindeutig kodierten Objekts als Herausforderung zu signieren.
- **Abgeglichene Passkeys** bringen den Abgleichdienst als weitere Partei und erreichen nach den Maßstäben der US-Normungsbehörde höchstens die mittlere Stufe. Ob ein Schlüssel an ein Gerät gebunden ist, kann der Rechner ohne Herstellernachweis nicht erzwingen.
- **Schlüsselvergleich durch Menschen scheitert oft.** In einer Studie zu einem Nachrichtendienst gelang drei Vierteln der Teilnehmenden die Prüfung nicht; häufige Schlüsselwechsel erziehen zum Durchklicken.
- **Aufwand:** Rang 1 und 2 mittel, Rang 3 und 4 groß.

Verworfen oder zurückgestellt, mit Grund:

- **Kurzlebige Zertifikate des Login-Dienstes** statt eigener Schlüssel: Sie lassen den Login-Dienst als Stelle, der alle vertrauen.
- **Eine Telefon-Anwendung mit eigener Anzeige:** die einzige Abhilfe gegen „angezeigt ist nicht signiert", aber ein eigenes Produkt; später.
- **Gerätegebundene Schlüssel (Sicherheitsschlüssel)** für die höchste Klasse: sinnvoll, als Ausbaustufe.

### 7.6 Was auch danach bleibt

- **Angezeigt ist nicht signiert.** Ohne vertrauenswürdige Anzeige liefert eine Signatur Nachweisbarkeit, keine Verhinderung. Ein zweiter Anzeigeweg half in einer Messung fast nie. Die Konsole bleibt deshalb ein Dienst, dem man vertrauen muss, solange sie die signierende Seite ausliefert.
- **Der Hersteller** und sein Signaturschlüssel. Stand der Technik dagegen: getrennte Rollen, Schwellensignatur, ein öffentliches Protokoll aller Versionen, nachvollziehbarer Bau.
- **Das Sprachmodell.** Kryptographie schützt die Freigabe, nicht davor, dass ein Modell einer gewöhnlichen Nachricht folgt. Dagegen stehen die Sandbox und die Bestätigungspflicht für gefährliche Handlungen am Rechner.
- **Der Rechner selbst.** Sitzungen eines Nutzers teilen sich den Plugin-Code; ein gelenkter Agent kann ihn für die Nachbarn ändern.
- **Verweigerung.** Zentrale Dienste können Zustellung verhindern und aussperren. Das ist Ausfall, keine Fernsteuerung, mit einer Ausnahme: Ein zurückgehaltener Widerruf ist ein Sicherheitsfall.

### 7.7 Wie der Nachweis aussieht

Die erste Fassung nannte Tests als Nachweis. Tests belegen nur die Wege, an die jemand gedacht hat. Für sicherheitsempfindliche Kunden in dieser Reihenfolge:

1. **Ein schriftliches Bedrohungsmodell** mit Vertrauensgrenzen und den Ankern aus 7.1, als erstes Lieferstück; die Tabellen aus 7.2 und 7.3 sind sein Bestand. Dazu die Regel als Architekturentscheidung.
2. **Ein beauftragter Penetrationstest von außen**, mit Nachverfolgung der Befunde.
3. **Nachweise zur Lieferkette:** signierte Versionen, Stückliste, Herkunft des Baus.
4. **Je zentralem Recht ein Test**, der mit diesem Recht in der Hand versucht, bei einem fremden Agenten einen Auftrag, eine Freigabe oder Code auszulösen, und scheitert. Das ist Schutz gegen Rückfall, nicht der Nachweis.
5. **Ein Versuch zu Schlüsseln der Person**, klein: signierte Antworten für eine einzige Art von Anfrage; gezählt werden die Dialoge je Browser und Abgleichdienst.

Kein Vergleichsprodukt, das die Prüfer fanden, belegt „der Server kann bei dir nichts ausführen". Werkzeuge zur Fernwartung und Bauläufer setzen eine vertraute Zentrale voraus. Wer es belegt, hat ein Unterscheidungsmerkmal.

### 7.8 Zur Abstimmung

Der Owner hat am 2026-12-06 angemerkt, dass eine bloße Frage schwer zu beantworten ist: Er braucht zu jeder angebotenen Antwort die unmittelbare Konsequenz, die weiteren Konsequenzen und den Hinweis, wo sie einer getroffenen Entscheidung oder einem Grundsatz widerspricht. Die vier Fragen stehen deshalb in dieser Form. Die Folgen sind Einschätzungen des Verfassers, nicht am Code geprüft, wo es nicht dabeisteht.

**Frage 1: Soll die Regel aus 7.1 als verbindliches Ziel gelten?**

**Entschieden am 2026-12-06 14:53 vom Owner: „ja, verbindlich"** (seine Antwort auf eine Anfrage über den Bus). Die Tabelle bleibt als Beleg stehen, was zur Wahl stand.

| Antwort | Unmittelbare Konsequenz | Weitere Konsequenzen | Widerspruch zu Bestehendem |
|---|---|---|---|
| Ja, verbindlich | Die Regel wird Architekturentscheidung; jede neue Funktion wird an ihr gemessen; die Wege aus 7.3 werden als Abweichungen geführt, je mit einem Plan | Die Fragen 2 bis 4 sind dann keine Wahl mehr, nur noch eine Reihenfolge. Die Antwort in der Konsole (seit dem 2026-12-06 auf dem Zweig für 0.111.0) käme als bekannte Abweichung in die Welt. Der Betrieb über NATS ohne Chat-Zugang der Agenten bleibt, braucht aber eine Signatur der Person oder eine Sperre für hohe Handlungsklassen | nimmt drei Entscheidungen teilweise zurück (7.5); die für 0.111.0 geplante Reihenfolge verschiebt sich |
| Ja, als Richtung ohne Frist | Die Regel steht in der Dokumentation als Ziel; Abweichungen werden benannt, aber nicht terminiert | Nach außen lässt sich nur sagen „wir arbeiten darauf hin". In einer Sicherheitsprüfung beim Kunden zählt der Ist-Stand aus 7.3 | keiner; die drei Entscheidungen gelten weiter |
| Nein | Der Schutz bleibt organisatorisch; die Risikoeinträge bleiben, wie sie sind | Die Aussage „der Bus kann fremde Agenten nicht fernsteuern" darf nicht gemacht werden. Für sicherheitsempfindliche Umgebungen bleibt als Argument nur der Betrieb aller zentralen Dienste durch den Kunden selbst | widerspricht der Vorgabe des Owners vom 2026-12-06 („keine Choirbus-Rechte, die zu einer Ausführung in einem fremden Agenten führen") |

**Frage 2: Welche Rangfolge?**

| Antwort | Unmittelbare Konsequenz | Weitere Konsequenzen | Widerspruch zu Bestehendem |
|---|---|---|---|
| Wie in 7.4: Regeln des Owners, dann die billigen Schließungen, Schlüssel der Person zuletzt und nur für hohe Klassen | Zuerst braucht es die Klassen von Handlungen (Abschnitt 3.4 des Konzeptpapiers) als Datenformat, denn Regeln und „hohe Klasse" hängen daran | Bis die Schlüssel der Person kommen, bürgt die Bridge weiter allein; hohe Klassen müssten so lange am Rechner bestätigt werden, also genau die Betreuung, die der Owner vermeiden will, nur seltener. Mandate bekommen Laufzeiten; ein heute unbefristetes Mandat läuft dann ab und muss erneuert werden | „Bridge bürgt allein" gilt vorerst weiter; unbefristete Mandate entfallen |
| Schlüssel der Person zuerst | Ein Versuch mit signierten Antworten, vor allem anderen | Großer Aufwand vor dem ersten Nutzen; die Zahl der Freigaben sinkt nicht; der Weg zum Code (Frage 3) bleibt so lange offen | nimmt „Bridge bürgt allein" sofort zurück |
| Nur die billigen Schließungen, Schlüssel der Person gar nicht | Mittlerer Aufwand, schnell sichtbar | Login-Dienst und Bridge bleiben Stellen, denen alle vertrauen; die Regel aus 7.1 ist dann nur für den Weg zum Code erfüllt | verträgt sich nicht mit „Ja, verbindlich" bei Frage 1 |

**Frage 3: Signaturprüfung der Version am Rechner, mit Schutz gegen Zurückstufen?**

| Antwort | Unmittelbare Konsequenz | Weitere Konsequenzen | Widerspruch zu Bestehendem |
|---|---|---|---|
| Ja | Der Rechner braucht den Schlüssel des Herstellers, bevor er prüfen kann. Er kommt mit der ersten Installation; die erste Installation selbst ist damit ungeprüft, es sei denn, die Person gleicht einen Fingerabdruck ab | Es braucht einen zweiten Ort, an dem der Fingerabdruck steht (Website, Übergabe des Betreibers), und eine Anleitung. Am einfachsten käme er in den Fingerabdruck, den der Betreiber für die Einstellungen schon aushändigt; dann bürgt aber der Betreiber für den Schlüssel des Herstellers. Schlüsselwechsel des Herstellers braucht ein Verfahren. Schutz gegen Zurückstufen heißt: Der Rechner merkt sich die höchste Version; ein gewolltes Zurück nach einer schlechten Version braucht einen Schritt am Rechner oder eine signierte Erlaubnis. Organisationen mit eigenen, geänderten Versionen brauchen einen eigenen Schlüssel am Rechner. Nicht geprüft: ob der Rechner vor dem Ausführen prüfen kann, wenn Claude Code das Plugin selbst holt; sonst erkennt die Prüfung nur nachträglich und verweigert den Start | nimmt die Entscheidung für 0.110.0 zurück (Signatur nur beim Festlegen); das Ziel „die Person installiert nichts von Hand außer dem Plugin" (Ticket #192) bekommt einen Abgleichschritt dazu |
| Ja, aber nur Selbstaktualisierung als Voreinstellung aus | Jede neue Version braucht einen Schritt der Person | Rechner bleiben auf alten Versionen stehen; die Reihenfolge „Konsole vor den Agenten" bei Versionen, die das verlangen, wird schwerer einzuhalten | keiner; mehr Handarbeit, also gegen das Ziel der einfachen Einrichtung |
| Nein | Es bleibt beim Risikoeintrag zur Konsole als Installationsweg | Wer die Konfiguration der Konsole hält, bestimmt weiter den Code auf jedem Rechner. Das ist der Punkt, der einem Botnetz am nächsten kommt | verträgt sich nicht mit „Ja" bei Frage 1 |

**Frage 4: Ein Admin-Bereich in der Konsole erst, wenn Vier-Augen-Prinzip und Protokoll stehen?**

| Antwort | Unmittelbare Konsequenz | Weitere Konsequenzen | Widerspruch zu Bestehendem |
|---|---|---|---|
| Ja, erst danach | Verwaltung bleibt vorerst auf der Kommandozeile des Login-Dienstes | Vier Augen heißt: Es braucht mindestens zwei Administratoren; in einer kleinen Installation mit einem ist das nicht erfüllbar, dort bräuchte es eine Ausnahme (etwa eine Wartefrist mit Benachrichtigung der Betroffenen). Das Protokoll hält fest, wer was verwaltet hat: Aufbewahrung, Einsicht, Mitbestimmung sind zu klären. Die Bridge muss vorher ihre Homes aus dem Verzeichnis nehmen (Ticket #318) | keiner; das Wort des Owners vom 2026-11-28, dass ein neuer Kanal später eine Funktion der Konsole sein soll, bleibt, nur später |
| Nein, Admin-Bereich gleich, mit den Rechten von heute | Die Rechte aus 7.2 bekommen eine Oberfläche | Ein Klick ändert dann, wer hinter einem Namen steht (7.3); eine übernommene Konsole erbt alle diese Rechte, und der Risikoeintrag zur schreibenden Konsole wird wirksam | verträgt sich nicht mit „Ja" bei Frage 1 |
| Admin-Bereich gleich, aber ohne die Zuordnung von Konto zu Person und ohne die Umschalter | Homes anlegen, Owner setzen, Bridges binden per Oberfläche | Der Nutzen für Administratoren kommt früh; die gefährlichen Rechte bleiben auf der Kommandozeile. „Owner setzen" ist nur harmlos, solange ein Home-Owner keine Auftragsrechte hat (7.4) | keiner, solange diese Bedingung als Grundsatz festgehalten wird |

### 7.9 Kritische Prüfung durch drei Agenten

Drei unabhängige Prüfer (Unteragenten des Verfassers) haben die erste Fassung am 2026-12-06 gelesen: einer gegen den Code, einer zur Kryptographie mit Recherche, einer zu Bedienbarkeit und Akzeptanz mit Recherche. Die gekürzten Berichte mit Quellen stehen in [`pruefberichte.md`](pruefberichte.md). Die Prüfer haben die meisten Quellen nur als Zusammenfassung gelesen; der Verfasser hat keine nachgelesen. Jede Kernaussage lag nur bei den Prüfern, zu deren Blickwinkel sie gehört; eine Mehrheit aus drei Stimmen gibt es deshalb nur, wo alle drei sich äußerten.

| Kernaussage der ersten Fassung | Code | Kryptographie | Akzeptanz | Ergebnis |
|---|---|---|---|---|
| Der heutige Stand in 7.2 und 7.3 | überwiegend gestützt, drei Fehler | – | – | gestützt, berichtigt |
| Die Regel „kein zentrales Recht" ist erfüllbar | – | widerlegt | – | enger gefasst |
| Selten Vertrauen herstellen, häufig signiert entscheiden löst die Sorge der Betreuung | – | unentschieden | widerlegt in der Gewichtung | Rangfolge umgedreht |
| Die Signatur bindet den Wortlaut | – | gestützt, nur als Eigenbau | unentschieden | bleibt, mit Einschränkung |
| „Ein Klick" je Freigabe | – | eher widerlegt | – | gestrichen |
| Signaturprüfung der Version am Rechner | – | gestützt als Verbesserung | gestützt, unvollständig | bleibt, ergänzt |
| Vorab signierte Regeln | – | unentschieden (Widerruf) | gestützt als tragender Teil | bleibt, Widerruf berichtigt |
| Ein Administrator „nimmt nur weg oder ordnet zu" | – | – | widerlegt in der Formulierung | an Bedingungen geknüpft |
| Tests als Nachweis | – | unentschieden | unentschieden, zu schwach | herabgestuft |
| Erst der Versuch mit Schlüsseln, dann der Admin-Bereich | – | – | widerlegt | Reihenfolge geändert |

Die drei Fehler zum heutigen Stand: Die Notbremse ist kein Recht des Administrators, sondern eine Datei beim Betreiber des Login-Dienstes; sie entfernt auch bestehende Zustellung; und ein übernommener Konsolen-Server kann heute sehr wohl Code und Einstellungen bestimmen, nur nicht als Person antworten.

Offen geblieben: wie der Schlüssel einer Person echt zum Rechner kommt; ob die Geste je Signatur die Aufmerksamkeit hebt oder nur stört; was Prüfer von Banken im Wortlaut verlangen (nur aus zweiter Hand gelesen).

### 7.10 Prüfung: Signatur vor dem Start bei Claude Code

Geprüft am 2026-12-06 durch einen Unteragenten anhand der Dokumentation von Claude Code (vom Verfasser nicht nachgelesen) und durch den Verfasser am Bus-Code (Plugin-Manifest und Hooks, Zweig für 0.111.0).

- **Innerhalb des Marketplace geht es nicht.** Die Dokumentation nennt keine Prüfung einer Signatur und keinen Zeitpunkt, an dem alter Code oder ein Hook des Nutzers eine neu geholte Version prüfen und ihr Laden verhindern könnte. Das Plugin startet Server und Hooks aus dem eigenen Verzeichnis; alles, was eine neue Version mitbringt, läuft beim nächsten Start ungeprüft.
- **Was Claude Code selbst erzwingt:** die Festlegung einer Quelle auf einen Commit, die Prüfsumme eines Archivs, und für Organisationen Listen erlaubter und gesperrter Marketplaces. Die Festlegung kommt aber vom Marketplace, also von der Konsole; sie schützt nicht vor ihr.
- **Entlastend:** Für Marketplaces Dritter ist die Selbstaktualisierung laut Dokumentation in der Voreinstellung aus. Eine neue Version braucht dann einen Schritt der Person. Der Weg „Code ohne Schritt eines Menschen" besteht nur, wo jemand die Selbstaktualisierung einschaltet, etwa über die Einstellungen eines Team-Repositorys.
- **Eine neue Version landet in einem eigenen Verzeichnis** und wird erst beim nächsten Start oder Neuladen wirksam; die alte bleibt 14 Tage liegen. Der laufende alte Server könnte die neue also sehen und warnen. Verhindern kann er ihr Laden auf dokumentiertem Weg nicht.
- **Der Weg, der trägt:** das Plugin für Claude Code als dünner, selten geänderter Starter, der den eigentlichen Server holt, gegen die Schlüsselkette prüft und erst dann startet. So arbeitet der Start für OpenCode und pi bereits, dort mit festem Commit und Prüfsummen statt Signatur. Hooks und Skill-Text des Starters bleiben dabei ungeprüft und müssen deshalb klein sein; Änderungen am Starter brauchen weiter einen Schritt der Person.

### 7.11 Bauaufträge, die sich aus der Diskussion ergeben

Stand 2026-12-06. Noch nichts davon ist an das Entwicklerteam gegangen. Gruppe A hängt an keiner offenen Entscheidung; die Gruppen B bis D hängen an den Antworten in 7.8.

**A. Ohne Vorentscheidung**

1. **Bestandsaufnahme der zentralen Rechte** als Kapitel der Architekturdokumentation: die Tabellen aus 7.2 und 7.3, von den Entwicklern gegen den Code bestätigt. Sie ist der Anfang des Bedrohungsmodells.
2. **Widersprüche in der Dokumentation bereinigen,** die die Durchsicht meldete (vom Verfasser nicht nachgelesen): ein Risikoeintrag nennt noch signierte Ereignisse von Personen; ein anderer nennt für Freigaben die Freigeber-Gruppe, die mit der Einstellung „allein der Login-Dienst" nicht geprüft wird; die Dokumentation verweist auf eine Funktion für Konsolen-Antworten, die auf dem Zweig fehlt.
3. **Selbstaktualisierung:** dokumentieren, dass sie aus bleiben soll, und die Einrichtung für Team-Repositorys so schreiben, dass sie sie nicht einschaltet.
4. **Folgen je Antwort in Anfragen:** die Regeln der Agenten und die Felder einer Anfrage so erweitern, dass Fragen zu Entwurf, Umfang und Grundsätzen je Antwort die unmittelbare Konsequenz, die weiteren Konsequenzen und den Widerspruch tragen.

**B. Wenn die Regel gegen Fernsteuerung gelten soll (Frage 1), die billigen Schließungen**

5. **Signaturprüfung der Version am Rechner** mit Schlüsselkette und Schutz gegen Zurückstufen; für Claude Code als dünner Starter (7.10), für OpenCode und pi im vorhandenen Starter.
6. **Die Einstellung „allein der Login-Dienst sagt, wer vertraut ist"** nur mit Zustimmung am Rechner des Owners.
7. **Die Zuordnung von Konto zu Person** nicht mehr durch einen Administrator allein überschreibbar; Benachrichtigung der Owner, deren Agenten betroffen sind.
8. **Vier-Augen-Prinzip und unveränderliches Protokoll** für Handlungen des Administrators und für die Versionsfestlegung.
9. **Die Einstellungen außerhalb des Fingerabdrucks** (Home, Betriebsart, Name der Bridge) unter den Fingerabdruck nehmen.
10. **Antworten im Chat** nur für Handlungen niedriger Klasse; setzt Auftrag 11 voraus.

**C. Weniger Freigaben (Frage 2)**

11. **Klassen von Handlungen als Datenformat** (Abschnitt 3.4 des Konzeptpapiers).
12. **Vorab signierte Regeln des Owners** mit Laufzeit, als Ausbau der Mandate; der Setzer eines Mandats darf nicht allein von der Bridge stammen.
13. **Entscheidungsregister je Kanal** (Abschnitt 4.4 des Konzeptpapiers), damit Widersprüche zu früheren Entscheidungen auffindbar sind.

**D. Später oder nur auf eigene Entscheidung**

14. **Versuch mit Schlüsseln der Person** für eine Art von Anfrage hoher Klasse.
15. **Admin-Bereich in der Konsole** (die Ausgangsfrage), nach Auftrag 8 und nachdem die Bridge ihre Homes aus dem Verzeichnis nimmt (Ticket #318); dazu Ändern und Löschen von Homes, Anzeige des Bridge-Zustands, Ausscheiden einer Person, Not-Halt.
16. **Die Antwort in der Konsole:** seit dem 2026-12-06 auf dem Zweig für 0.111.0, vom Owner selbst gemergt. Gilt die Regel verbindlich, ist sie als bekannte Abweichung zu führen, bis Schlüssel der Person sie decken; ein eigener Bauauftrag entsteht daraus erst mit Auftrag 14.

Kein Bauauftrag, aber Teil des Nachweises: ein Penetrationstest von außen; den beauftragt der Owner.
