# Messwerte prüfen und Fehler beheben

Messquellen prüfen und häufige Probleme eingrenzen.

[Startseite](../../README.de.md) · [Installation und Einrichtung](setup.md) · [Geräte](devices.md) · [Steuerung](control.md) · [Verbrauch und Kosten](costs.md) · [Oberfläche](panel.md) · Messwerte prüfen und Fehler beheben

## Messwerte prüfen und Anzeige verstehen

Unter **Entwicklerwerkzeuge → Zustände** kontrollieren: Entitäts-ID, Zustand,
Einheit und Meldezeitpunkt. Ein numerischer Wert mit falscher Einheit oder ein
`unavailable`-Zustand ist keine gültige Leistung. Eine fehlende Entität wird
nicht automatisch als ausgeschaltetes Gerät behandelt.

Die Frischegrenzen für die Regelung betragen 45 Sekunden für PV und Netz,
120 Sekunden für Haus-, Wärmepumpen-, Wallbox- und Speicherleistungen und
3600 Sekunden für den Preis. Der Speicher-SoC wird ebenfalls mit 120 Sekunden
geprüft, der Fahrzeug-SoC mit 36 Stunden. Maßgeblich ist die letzte Meldung, auch wenn der Zahlenwert gleich bleibt.
Für PV-Leistung von **0 bis einschließlich 2 W** gilt eine Ausnahme von
**12 Stunden**, weil einige Sensoren nachts kleine Restwerte melden und keine
neuen Meldungen senden. Werte in kW werden vorher in Watt umgerechnet. Dies gilt ebenfalls für
PV-Werte aus generischen HA-Plugins. Fehlende Werte, falsche Einheiten und
zukünftige Zeitstempel werden weiterhin zurückgewiesen; PV-Leistung über 2 W
behält die kurze Frischegrenze.
Die PV-Quellenwarnung erscheint erst nach fünf Minuten ohne gültigen aktuellen
Wert. Nach einem gültigen Wert von 0–2 W wartet sie bis maximal 12 Stunden nach
diesem Messzeitpunkt. Dies deckt auch vorübergehende Modbus-N/A-Werte ab;
wiederholte Ausfälle verlängern die Frist nicht. Der letzte kleine Wert bleibt
mit Altersangabe sichtbar. Ein fehlender aktueller PV-Wert bleibt für Regelung
und Historie ungültig; der Anzeigepuffer ersetzt keine Messung. Falsche Einheiten,
zukünftige Zeitstempel und fehlende Konfiguration werden weiterhin unmittelbar
als Quellenproblem angezeigt. Geräte- und Verbindungsfehler bleiben diagnostizierbar.

Ein letzter gültiger Wärmepumpenwert kann in der Übersicht mit Altersangabe
weiter erscheinen. Der daraus berechnete Hausverbrauch trägt `≈` und den Hinweis
auf die ältere WP-Meldung. Diese Anzeige wird nicht als frische Messung an die
Regelung oder den lokalen Verlauf übergeben.

Zeitstrahl und Liste **Was als Nächstes passiert** zeigen die **Planung**. Im Lesemodus steuert die
Integration keine Geräte; der reale Speicherbetrieb kann daher davon abweichen.
Für den tatsächlichen Stromfluss zählen die konfigurierten Leistungssensoren.

### Diagnose der Messquellen

Unter **Einstellungen → Diagnose · Messquellen** zeigt das Panel alle
konfigurierten Quellen numerisch: Messgröße, Quelle (HA-Sensor mit Entitäts-ID
oder Plugin), aktueller Wert in W, %, oder ct/kWh, Alter der letzten Meldung und
Status. Ungültige oder veraltete Werte erscheinen ohne Zahlenwert mit Grund.
Fehlende Pflichtquellen bleiben sichtbar, nicht konfigurierte optionale Quellen
werden ausgelassen.

Darunter stehen die abgeleiteten Werte, gemessener und berechneter
Hausverbrauch sowie die gerade geschätzten Werte mit Grund (siehe
[Hausverbrauch aus der Energiebilanz](#hausverbrauch-aus-der-energiebilanz)).

### Hausverbrauch aus der Energiebilanz

Der Gesamtverbrauch folgt aus den Quellen: **PV + Netz (Bezug positiv,
Einspeisung negativ) + Speicherentladung − Speicherladung**. Damit geht die
Bilanz immer auf, auch wenn Sensoren zeitversetzt melden oder ein Zähler den
Verbrauch falsch erfasst. Der gemessene Hausverbrauch dient als Rückfall und als
Kontrolle: Weicht er länger als 15 Minuten um mehr als 10 % bzw. 300 W ab,
protokolliert das Backend einmalig `house_total_deviation` (Einstellungen → Geräte
& Dienste → EOS Energiezentrale → Protokolle). Dann fehlt meist eine Quelle,
z. B. eine nicht erfasste Balkon-PV, oder der Zähler misst falsch. Im
Notstrombetrieb gilt weiter die gemessene Wechselrichterleistung.

Fahrzeug und Wärmepumpe werden in diesen Gesamtverbrauch eingepasst. Melden sie
nach einem Schaltvorgang noch den alten Wert, schätzt das Backend für
höchstens 120 Sekunden:

- Hat diese Integration die Ladeleistung geändert, gilt die befohlene Leistung,
  auch beim Start, bevor die Wallbox den Anstieg meldet.
- Fällt die Leistung etwa um den letzten Wert der Wärmepumpe oder des Autos, gilt
  dieses Gerät als abgeschaltet. Der Hausverbrauch behält seinen letzten Wert.
- Sonst werden Fahrzeug und Wärmepumpe anteilig an die verfügbare Leistung angepasst.
- Fehlt ein Messwert kurz, wird der letzte Wert gehalten; fehlt er länger, bleibt
  sein Anteil im Hausverbrauch, damit der Gesamtverbrauch zugeordnet bleibt.
- Fehlt eine einzelne Quelle, folgt sie aus dem gemessenen Hausverbrauch und den
  übrigen Quellen.

Die Auswertung verbucht diese Werte als geschätzt (`≈`). Übersicht und lokaler
Verlauf zeigen nur Werte aus frischen Messungen; geschätzte Hausverbräuche
erscheinen dort nicht. „Unbekannt“ bleibt nur, wenn mehrere Quellen länger als
120 Sekunden fehlen und deshalb keine Bilanz möglich ist. Die Regelung verwendet
weiterhin nur gemessene Werte.

Ausnahme: Meldet der Schalter einer [schaltbaren Steckdose](../PLUGINS.md#schaltbare-steckdose-einaus-fester-ladestrom)
„aus“ und fehlt ihr aktueller Leistungswert, zählt sie mit 0 W. Das gilt nicht als
Schätzung: Übersicht und Verlauf zeigen diesen Wert und den daraus berechneten
Hausverbrauch ohne `≈`. Die Regelung verwendet die 0 W nicht und schaltet die Steckdose
ohne aktuellen Messwert nicht ein.

Für Gerätegruppen folgen die Einzelwerte jedes Geräts (z. B. PV, Netz,
Hausverbrauch, Speicher-SoC, Lade- und Entladeleistung), bei mehreren Fahrzeugen
Ladeleistung und SoC je Fahrzeug. Die Anzeige wird mit jedem Snapshot
aktualisiert und enthält keine Zugangsdaten.

**Messwerte kopieren** legt dieselben Werte als ausgerichteten Text in die
Zwischenablage, z. B. zum Einfügen in ein GitHub-Issue. **Messwerte exportieren**
speichert sie als Textdatei `eos-messwerte-<Zeitpunkt>.txt` für eine Analyse.
Ist die Zwischenablage im Browser gesperrt, meldet das Panel dies; der Export
funktioniert weiterhin. Der Text enthält Entitäts-IDs und Messwerte, aber keine
Zugangsdaten. Vor dem Teilen bitte prüfen, ob die Angaben veröffentlicht werden sollen.

## Letzte Sensorwerte anzeigen

Unter **Konfigurieren → Grenzen → Letzte Messwerte anzeigen für** wird die Anzeigedauer in Sekunden eingestellt (Standard 900 = 15 Minuten, Bereich 60–86400). Kurzzeitig fehlende oder nicht mehr frische Messwerte bleiben mit Altersangabe sichtbar. Abgeleitete Leistungen sind als Schätzung markiert. Die Regelung und historischen Messreihen verwenden weiterhin ausschließlich ihre regulär gültigen Werte. Der Anzeigepuffer wird bei einem Integrationsneustart neu aufgebaut.

## Unterschiedliche Aktualisierungszeiten der Messgeräte

Das Stromflussbild verwendet aktuelle Werte, ohne sie allgemein auf alte
Meldezeitpunkte zurückzurechnen. Nur nach einer angeforderten Erhöhung der
Autoladeleistung wird ein dazu passender Anstieg von Hauslast bzw. Quellenleistung
kurz zurückgehalten, solange die tatsächliche Autoleistung noch fehlt. Bis dahin
bleibt der vorherige Messwertsatz sichtbar. Sobald die Wallboxleistung nachzieht,
wird die Anzeige freigegeben; spätestens 30 Sekunden nach dem erkannten Sprung
erscheinen wieder die aktuellen Werte. Neue Ladebefehle verlängern eine bereits
laufende Wartezeit nicht. Der Sollstrom wird niemals als gemessene Leistung ausgegeben.
Unter **Konfigurieren → Grenzen** ist diese reine Anzeigeverzögerung einstellbar;
0 schaltet sie aus. Die bisherige allgemeine zeitliche Anzeigeausrichtung entfällt.

Der Regler wartet weiterhin nach einem Ladebefehl auf das Regelintervall sowie neue
Meldungen von Netzzähler und Wallboxleistung. Bei ausbleibenden Meldungen wird nach
standardmäßig 60 Sekunden pausiert. Netzgrenzüberschreitung, fehlende erforderliche
Messwerte, Abstecken und eine reguläre Stoppvorgabe werden sofort behandelt.
Diese Regelungslogik ist von der 30-Sekunden-Anzeigeverzögerung unabhängig.

## EOS-Abruf vorübergehend nicht verfügbar

Bei einem fehlgeschlagenen oder für ein Fahrzeug unvollständigen Planabruf arbeitet
die EOS-abhängige Ladung bis zu fünf Minuten mit dem letzten gültigen Plan weiter.
Die Frist beginnt beim ersten fehlgeschlagenen Abruf und wird durch weitere Fehler
nicht verlängert. Neue gültige Stoppanweisungen, bekannte geplante Stopps und explizite
Gültigkeitsenden gelten sofort. Ohne vorherigen gültigen Plan wird keine Ladung erfunden.
Nach Ablauf der fünf Minuten wird die EOS-abhängige Ladung pausiert; die Steuerfreigabe
bleibt gesetzt, damit nach Erholung automatisch fortgesetzt werden kann. Nur wenn EOS zuletzt
eine laufende Berechnung gemeldet hat, wird darauf bis zu 15 Minuten gewartet. Lokale
Sicherheitsgrenzen und die Frische der HA-Messwerte werden weiterhin geprüft. Pro Fahrzeug
wird ein eigener Plan gepuffert.

Antwortet EOS nicht, folgt der Speicher dem letzten Plan, solange dieser gültig ist: bis eine
Stunde nach seiner Berechnung, nie über `valid_until` hinaus. Erst danach beginnt der
Ausfallschutz. Antwortet EOS, aber ohne Anweisung für den Speicher, beginnt er schon nach fünf
Minuten und dauert, bis EOS wieder eine liefert, auch wenn EOS zwischendurch ausfällt. Die
Diagnose zeigt je Gerät den aktiven Puffer und seine Restzeit.

Vor dem Planabruf wird `/v1/health` gelesen. Im Text des Statusbands und unter Einrichtung
erscheint **EOS berechnet** mit verstrichenen Sekunden, wenn EOS eine laufende
Phase meldet oder der Laufstart nach dem letzten Abschluss liegt. Ältere
EOS-Versionen liefern nur gerundete Start- und Abschlusszeitpunkte. Ist damit
kein Lauf eindeutig erkennbar, EOS aber erreichbar und ein neuer Plan noch nicht
abrufbar, zeigt das Panel **Warte auf aktuellen EOS-Plan**. Beide Zustände erhalten
ein begrenztes Fenster von fünf Minuten ohne temporäre Plan-/Prognosewarnungen
oder transportbedingte EOS-Synchronisationswarnungen. Wiederholte Statusabrufe
verlängern das Fenster nicht. Ein veralteter oder fehlgeschlagener Health-Abruf
kann kein Fenster öffnen oder verlängern. Beantwortet EOS die Abfrage während einer
bereits gemeldeten Berechnung nicht, weil es ausgelastet ist, bleibt das Fenster ab
dem gemeldeten Start bis zu seinem Ende bestehen. Gerätestörungen und Konfigurationsfehler bleiben
sichtbar; die Gültigkeit vorhandener Steuerpläne wird nicht verlängert.
Zustandswechsel werden im Integrationslog auf INFO-Ebene protokolliert.
Nutzt die Regelung dabei den letzten gültigen Plan, bleibt das Statusband bei **Steuerung aktiv**; der Hinweis auf den Ersatzplan steht nur als Information im Text.
Solange EOS **berechnet** meldet, liest die Integration die EOS-Prognose nicht neu
ab; Diagramme und Plananzeigen behalten die zuletzt fertige Prognose. Nach dem Ende
der Berechnung wird die neue sofort abgerufen. Meldet EOS länger als 15 Minuten
eine laufende Berechnung, wird die Prognose wieder normal jede Minute abgerufen.

Die Panel-Warnung zur EOS-Prognose (Kennung `system/forecast`) erscheint erst,
wenn der EOS-Prognoseabruf fünf Minuten durchgehend fehlschlägt. Die Frist beginnt
beim ersten Fehlversuch und wird durch weitere Fehler nicht verlängert. Eine
erfolgreiche Prognoseantwort entfernt die Warnung sofort und setzt die Frist
zurück. Fehlerhafte Prognosedaten werden während dieser Wartezeit bereits aus
der Anzeige entfernt; die Live-Messwerte bleiben verfügbar.

## Fehler beim Öffnen der Oberfläche

Die UI-Dateien werden pro installiertem Stand gemeinsam versioniert geladen.
Nach einem Update die **vollständige** Integration übertragen und Home Assistant neu
starten, damit die neue Panel-Version registriert wird. Der Button **Erneut versuchen**
lädt die Oberfläche mit einer frischen Cache-Kennung; die Gerätesteuerung wird dadurch
nicht ein-/ausgeschaltet.

Die Meldung nennt den betroffenen Bereich: Sprachpaket, HA-Verbindung, fehlende Datei
oder Darstellung. Bei gemischten Dateiversionen die komplette Integration aktualisieren;
bei einem fehlenden Sprachpaket insbesondere `energy/i18n` mit übertragen. Bei
fehlender Adminberechtigung mit einem Administrator anmelden. Technische Details nennen
Fehlerart und gegebenenfalls die betroffene UI-Datei. Unerwartete Backendfehler stehen
zusätzlich im HA-Protokoll und werden nicht mehr als ungültige Einstellungen gemeldet.
Die frühere pauschale Anzeige `EOS Energiezentrale · /api/language` wurde entfernt.
