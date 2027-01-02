# Oberfläche

Das Panel, seine Ansichten und die Entitäten in Home Assistant.

[Startseite](../../README.de.md) · [Installation und Einrichtung](setup.md) · [Geräte](devices.md) · [Steuerung](control.md) · [Verbrauch und Kosten](costs.md) · Oberfläche · [Messwerte prüfen und Fehler beheben](troubleshooting.md)

## Einblick in die Oberfläche

Die Screenshots zeigen das Panel im dunklen Farbschema mit **synthetischen, aber
realistischen Daten** eines Modellhaushalts (Frühjahr, 9,9 kWp PV, Hausspeicher,
Wärmepumpe, E-Auto, dynamischer Tarif). Berechnet und dargestellt werden sie vom
echten Backend der Integration; es sind keine echten Anlagendaten. Sichtbare Geräte
und Prognosen hängen von der eigenen Konfiguration und den verfügbaren Daten ab.
[Details zu den Aufnahmen](../screenshots/README.md).

### Übersicht: Energiefluss, Wetter und Tagesbilanz

Die Übersicht verbindet aktuelle Leistungen und Ladezustände mit dem animierten
Energiefluss. Name und Wert stehen unter dem jeweiligen Symbol. Hat ein Gerät einen
offenen Hinweis, trägt sein Symbol ein Warnzeichen; welcher Hinweis zu welchem
Gerät gehört, legt das Backend fest. Ein Klick auf PV öffnet die Auswertung
**PV-Erzeugung**, auf das Wettersymbol **PV & Wetter**, auf den Speicher die Detailansicht, auf Netz die Auswertung Netz & Einspeisung, auf Haus und Wärmepumpe
die Verbrauchsauswertung, auf das Auto die Fahrzeugseite und auf das EOS-Symbol
in der Mitte die Gesamtbilanz. Der
Link **Leistungsverlauf** unter dem Diagramm öffnet alle Leistungskurven.
Darunter steht in voller Breite **Was passiert wann?**: für jedes Gerät (Speicher, jedes
Fahrzeug, jedes [Haushaltsgerät](devices.md#haushaltsgeräte-anlegen-und-einplanen)) ein Band auf einer
gemeinsamen Zeitachse, von drei Stunden vor bis 24 Stunden nach „Jetzt“ (12 Stunden, wenn der Plan höchstens so weit reicht); Zeiten ohne
Messwert oder Plan sind als „Keine Daten“ umrandet. Grau bedeutet Normalbetrieb oder aus, schraffiert hält der Speicher seinen Ladestand,
farbig sind Laden, Einspeisen und laufende Geräte. Ein Name steht nur dort, wo er ganz
hineinpasst; ein angetippter Abschnitt nennt Gerät, Zeitraum und EOS-Modus. Über den
Bändern steht ein Band mit dem Netzstrompreis je Stunde (blass günstig, kräftig teuer,
geschätzte Stunden schraffiert), so ist zu sehen, warum EOS wann lädt. Eine geplante
Wärmepumpe bekommt ein eigenes Band (geplante Leistung als Blöcke, gemessene Leistung der
Vergangenheit als schmale Balken). Ein Schalter oben rechts wählt 12 oder 24
Stunden und, wenn der Plan weiter als 24 Stunden reicht, **Ganzer Plan** (bis zum Planende,
höchstens 3 Tage). Die eigene Wahl bleibt bis zum Neuladen der Seite bestehen; was weiter als 24 Stunden voraus liegt, ist
blasser als grobe Vorschau gezeichnet. Preis- und Wärmepumpenband erscheinen nur, wenn
EOS dafür Daten hat, und kommen aus derselben EOS-Abfrage wie die Seite **Prognosen**;
Speicher und Auto stehen sofort da, die übrigen Bänder folgen, sobald EOS antwortet. Es folgt die
einklappbare Liste **Was als Nächstes passiert** (mit Anzahl der
Einträge; der Browser merkt sich, ob sie auf- oder zugeklappt ist): geplante Moduswechsel von
Speicher und Fahrzeugen, der erwartete Zeitpunkt für einen vollen Speicher und
für das Erreichen des Ladeziels, jeweils mit dem Netzstrompreis zu diesem
Zeitpunkt. Moduswechsel, die kürzer als 30 Minuten gelten, erscheinen nicht in der
Liste. Bei Speicherwechseln steht, was der Speicher laut EOS-Prognose in der ersten
Stunde tut (lädt mit PV-Überschuss, lädt aus dem Netz, deckt das Haus, hält seinen
Ladestand); der EOS-Modus steht klein darunter. Folgen zwei Wechsel mit derselben
Wirkung aufeinander, erscheint nur der erste. Darunter stehen Tagesverbrauch und Kosten nach Verbrauchern.

![Desktop-Übersicht mit Statusband, Energiefluss, EOS-Plan, nächsten Ereignissen und Heute-Kacheln](../screenshots/overview.jpg)

#### Übersicht anordnen

Die Startseite wird direkt auf der Übersicht angeordnet: Das Stift-Symbol oben rechts
(**Übersicht bearbeiten**, wie bei Home-Assistant-Dashboards) oder **Einstellungen →
Übersicht → Übersicht anordnen** öffnet den Anordnungsmodus
(`#overview/edit`). Kacheln und Bereiche bleiben dabei mit ihren echten Werten
sichtbar. Kacheln lassen sich mit ←/→, Bereiche mit ↑/↓ verschieben, beide auch per
Ziehen mit der Maus, und mit ✕ entfernen. Das Feld **+ Hinzufügen** öffnet die Auswahl
für neue Elemente; eine neue Kachel zeigt schon vor dem Speichern ihren Wert, den das
Backend für die ungespeicherte Anordnung berechnet. **Anordnung speichern** übernimmt
die Änderung, **Abbrechen** verwirft sie, **Standard wiederherstellen** setzt die
bisherige Startseite zurück. Die Anordnung gilt für die ganze Installation und wird
im Integrationsverzeichnis gespeichert (`overview.json`); ändern dürfen sie wie alle
Einstellungen nur Administratoren.

- **Bereiche in voller Breite:** Energiefluss, EOS-Plan und die Karte **Anlagen-Check**,
  jeweils höchstens einmal. Die Karte zeigt, wie viele Dinge auffallen und welche, dazu die
  Ersparnis im Jahr; ein Klick öffnet den Reiter **Check**. Sie steht in der Standardanordnung
  vor dem Energiefluss. Eine vor ihrer Einführung gespeicherte Anordnung bekommt sie einmal vor
  dem ersten Bereich; wer sie entfernt, bekommt sie nicht zurück.
- **Kacheln mit aktuellen Werten:** PV heute, Netzanschluss, Speicher, Strompreis jetzt,
  Verbrauch jetzt (Haus inklusive Auto und Wärmepumpe) und Wärmepumpe jetzt.
- **Kacheln aus Prognose und Plan:**
  - **Günstigstes Netzfenster**: die günstigste Stunde der nächsten 24 Stunden laut
    Preisprognose, mit dem aktuellen Preis zum Vergleich.
  - **PV-Prognose morgen** mit dem Wert von heute.
  - **Nächstes EOS-Ereignis**: der erste Eintrag aus „Was als Nächstes passiert“.
  - **Speicher voll/leer um**: wann der Speicher laut Plan als Nächstes seine Ober- oder
    Untergrenze erreicht.
- **E-Auto: Ladestand und Reichweite** (bei mehreren Fahrzeugen je Fahrzeug): Ladestand
  und Reichweite (≈ bei geschätzter Reichweite), darunter Verbindung, Ladeleistung und
  wann das Ladeziel laut Plan erreicht ist.
- **Kacheln für einen Zeitraum** (heute, dieser Monat, dieses Jahr):
  - **Energiemenge Verbraucher**, **Kosten Verbraucher** und **Ersparnis**, jeweils für das
    ganze Haus oder einen Verbraucher (Haushalt, Wärmepumpe, E-Auto; bei mehreren
    Fahrzeugen auch je Fahrzeug).
  - **Energiemenge Netz** (Netzbezug einschließlich Speicherladung aus dem Netz, darunter
    die Einspeisung), **Kosten Netzbezug** und **Strompreis nach Zeitraum** (Ø Bezugspreis
    mit den Bezugskosten).
  - **Energiemenge aus Akku** und **Kosten Speicherentladung**: Energie, die der
    Hausspeicher an Haus, Auto und Wärmepumpe abgegeben hat, bewertet mit dem Preis der
    gespeicherten Energie.
  - **CO₂-Einsparung** (siehe Einstellungen zur Bilanzierung).
  - **PV-Erzeugung**, **Autarkie** (Anteil des Verbrauchs aus eigener PV und Speicher) und
    **Eigenverbrauchsquote** (selbst genutzter Anteil der PV-Erzeugung).
  - **Einspeisevergütung** (Euro, darunter kWh und Ø Vergütung) und **Netto-Stromkosten**
    (Bezugskosten und Grundpreis abzüglich Einspeisevergütung).
  - **Ersparnis Auto / Rest**: die Ersparnis, aufgeteilt in Fahrzeugladen und übrige
    Verbraucher.
  - **Kosten im Vergleich zum Vorzeitraum**: die bisherigen Kosten neben den Kosten des
    ganzen Vortags, Vormonats oder Vorjahrs. Ein Prozentvergleich entfällt, weil der
    laufende Zeitraum noch nicht abgeschlossen ist.
  - **Kostenprognose** (nur Monat und Jahr): die bisherigen Kosten auf den ganzen Zeitraum
    hochgerechnet, als Schätzung (≈) gekennzeichnet; frühestens nach etwa einem Tag
    (Monat) bzw. zwölf Tagen (Jahr).

Kacheln haben eine feste Größe: vier je Zeile, auf schmalen Bildschirmen zwei.
Aufeinanderfolgende Kacheln bilden ein Raster, ein Bereich dazwischen beginnt eine neue
Zeile. Die Werte berechnet das Backend aus denselben Auswertungen wie die
Verbrauchsseiten. Tageswerte kommen mit jeder Aktualisierung, Monats- und Jahreswerte
lädt die Übersicht beim Öffnen und danach alle fünf Minuten; das Backend hält diese
Auswertungen ebenso lange vor. Fehlt ein Wert, zeigt die Kachel „—“ statt einer
Schätzung. Höchstens 24 Elemente sind möglich, jede Kachel nur einmal. Ist die
gespeicherte Anordnung unlesbar, erscheint die Standardanordnung, und das Backend
protokolliert den Fehler, bis eine neue Anordnung gespeichert ist.

### Hausspeicher: Verlauf und EOS-Plan

Die farbige Zeitleiste zeigt vergangene und geplante Betriebsmodi; die Farben und die
Legende stehen für den EOS-Modus. Geplante Abschnitte heißen danach, was der Speicher laut
Prognose tut (PV-Laden, Netzladen, deckt das Haus, hält Ladestand), stundenweise geteilt,
wenn sich das ändert; ein angetippter Abschnitt nennt zusätzlich den EOS-Modus. So
erscheint etwa `NON_EXPORT` (nur „nicht einspeisen“) nachts ohne PV als „Hält Ladestand“
statt als PV-Laden. Das gilt auch für den Zeitstrahl der Übersicht. Darunter stehen
Lade-/Entladeleistung, PV-Produktion, Ladezustand und Strompreis. Durchgezogene
Linien zeigen Messwerte, gestrichelte Linien die Prognose.

![Hausspeicher mit EOS-Moduszeitleiste, Leistungs-, SoC- und Preisverlauf](../screenshots/battery.jpg)

<details>
<summary><strong>E-Auto: Ladeleistung, Ladeziel und Prognose</strong></summary>

Die Fahrzeugansicht beantwortet zuerst, ob das Auto rechtzeitig voll ist: Ein
Ring zeigt Ladestand und Ziel, daneben stehen Abfahrt, die noch fehlende Energie
und was EOS plant (z. B. „5,4 kWh aus PV bis 16:00 und 27,5 kWh Netzladen ab
02:00“). Die Schalter PV-Überschussladen, Schnellladen und Phasenautomatik sowie
die eingeklappten Ladegrenzen wirken sofort und melden „Gespeichert“.

Der **EOS-Ladeplan** bis zur Abfahrt (ohne Abfahrt: 24 Stunden) zeigt die
Ladestandskurve mit Zielzeitpunkt, einen antippbaren Zeitstrahl mit den Abschnitten
PV-Überschuss, Hausspeicher, Pause, Netzladen und Ziel erreicht sowie eine Liste mit Leistung,
Phasen, Energie, Preis und Kosten je Abschnitt. Darunter vergleicht er die Kosten
des Plans mit sofortigem Laden bei voller Leistung (≈, mit dem PV-Anteil aus der
Prognose). Netzstrom wird mit dem Preis des jeweiligen Intervalls, PV-Strom und
Strom aus dem Hausspeicher mit der Einspeisevergütung bewertet. Das Backend leitet
die Abschnitte aus der EOS-Prognose ab; ein Intervall gilt als Netzladen, wenn mehr
als die Hälfte aus dem Netz kommt. Den Rest deckt der prognostizierte PV-Überschuss
über dem Hausverbrauch, was darüber hinausgeht, kommt aus dem Hausspeicher. Das
Intervall heißt nach der größeren dieser beiden Quellen. Plant EOS etwa am Abend
ohne PV, das Auto aus dem Hausspeicher zu laden, erscheint der Abschnitt als
Hausspeicher und nicht als PV-Überschuss.
Aufeinanderfolgende Netzlade-Intervalle bilden nur bei etwa gleicher Leistung (Abweichung
höchstens 200 W bzw. 5 %) einen Abschnitt. Ändert EOS die Ladestufe, beginnt ein neuer
Abschnitt. Leistung und Phasen in der Liste entsprechen so dem, was die Wallbox in diesem
Abschnitt ausführt.
Ist Schnellladen an, ist der Plan „überstimmt“. Schnellladen endet beim eigenen
Schnelllade-Ziel-SoC, nicht beim Ziel des Ladeplans; ist es erreicht, steht dort
„Schnellladeziel erreicht“, und nur noch das Netzladen aus dem EOS-Plan gilt. Meldet die Wallbox einen Fehler,
ist er „ausgesetzt“; im Lesemodus dient er „nur zur Anzeige“. Ohne EOS-Kurve für
das Fahrzeug gibt es keine Abschnitte und keinen Kostenvergleich.

Die **Ladeziele** erscheinen als kompakte Zeilen mit Ziel-SoC, Termin und nächster
Abfahrt; das Ziel, das den Plan bestimmt, ist hervorgehoben. **Bearbeiten** öffnet
die Details, neue Ziele starten geöffnet, **Speichern** übernimmt alle Ziele.
Darunter folgen EOS-Lademodi, Wallbox-Leistung, PV-Produktion, SoC und
Bezugspreise.
Auch bei nur einem verwalteten Fahrzeug wird eine vorhandene EOS-SoC-Prognose
angezeigt, einschließlich eines eigenen SoC-Diagramms in der gemeinsamen
Autoübersicht. Ohne passende EOS-Kurve wird der aktuelle gültige SoC für die
nächsten 24 Stunden fortgeschrieben. Bei aktiviertem PV-Laden kann das Backend
anhand verfügbarer PV- und Hauslastprognosen einen Anstieg bis zum PV-Ziel
abschätzen, beim Schnellladen einen Anstieg mit maximaler Ladeleistung bis zum
Ladeziel. Die geschätzte Ladeleistung erscheint dann auch im Leistungsdiagramm:
0 kW, solange keine Ladung zu erwarten ist (Fahrzeug getrennt, Ziel erreicht oder
zu wenig PV-Überschuss), sonst die erwartete Leistung; bei mehreren Fahrzeugen
summiert die Gesamtladeleistung die Fahrzeuge, sofern für alle ein Wert vorliegt.
Ohne PV-Prognose für ein Intervall bleibt die Leistung leer. Geschätzt wird nur bei
freigegebener E-Auto-Ladesteuerung, da sonst niemand die Wallbox nach diesen Modi
regelt. Die Anzeige unterscheidet EOS-Prognose und lokale Schätzung;
aktuelle Messwerte und Regelung bleiben davon unabhängig.
Eine dauerhaft mit 0 % belegte EOS-Kurve wird bei bekanntem positivem
Fahrzeug-SoC als unplausibler Platzhalter behandelt. Der Ersatzverlauf beginnt
dann beim aktuellen SoC und berücksichtigt verfügbare PV-Überschussprognosen.

![E-Auto-Ansicht mit Ladezustand, Ladeschaltern, Ladeplan, Ladezielen sowie Lademodi, Wallbox-Leistung, SoC und Strompreis](../screenshots/vehicle.jpg)

</details>

<details>
<summary><strong>PV & Wetter: Prognose und was EOS daraus macht</strong></summary>

Aktuelle PV-Leistung und Wetter, stündliche Leiste mit Wetter über dem erwarteten
PV-Ertrag, Tageskarten für drei Tage und die Folgen für Speicher, Einspeisung und
Auto. Der bisherige Leistungsverlauf ist über **Verlauf & Diagramme** erreichbar.

![PV & Wetter mit stündlicher Prognose, Tageskarten und „Was EOS daraus macht“](../screenshots/pv.jpg)

</details>

<details>
<summary><strong>Prognosen: Was EOS erwartet und wie gut es stimmte</strong></summary>

Die Seite **Prognosen** (Menüpunkt neben der Übersicht) zeigt Prognose, Messung und Plan nebeneinander:
PV-Erzeugung mit den gelernten Korrekturen, Verbrauch mit üblicher Schwankung, den Strompreis (als
Diagramm und als Stundenraster mit der günstigsten Stunde jedes Tages; später als geschätzt
gekennzeichnete Stunden sind schraffiert), den Akku mit Plan und Netzladefenster, das Wetter und den
Heizplan. Der Rückblick lässt sich auf einen, drei oder sieben Tage stellen; Tabellen zeigen je
vergangenem Tag, um wie viel die Prognose danebenlag. Im Reiter Heizung stehen die laufende und die
nächste in EOS eingetragene Abwesenheit („Abwesend bis Fr. 18:00“) und, falls der letzte Planlauf keine
Wärme geplant hat, der Grund dafür.

Die Übersicht besteht aus einer Karte je Bereich (Strompreis, PV-Erzeugung, Verbrauch, Akku und Plan, Wetter,
Heizung), jede mit einem Satz zur wichtigsten Aussage („Am günstigsten Samstag 0–14 Uhr (18–25 ct)“, „Bester
Tag: Samstag“, wo es etwas zu sagen gibt) und dem Wert von jetzt neben dem Titel. Die Achsen tragen Einheiten (1, 2, 3 kW; 0, 50, 100 %),
darunter stehen Stundenmarken und die Wochentage; der höchste und der niedrigste Wert stehen mit Uhrzeit direkt
am Punkt, nie an jedem. Der Strompreis steht als Stundenbalken in drei Stufen: günstig (unteres Drittel der
gezeigten Stunden), mittel und teuer (oberes Drittel). Die beiden Grenzen sind als gestrichelte Linien mit ihrem
Wert eingezeichnet; sie gelten für die gezeigten Stunden, auch die vergangenen und geschätzten, und
verschieben sich deshalb mit dem Rückblick. Ändert sich der Preis nicht, gibt es keine Stufen. Unter jedem
Tag stehen bei PV und Verbrauch die Tagessumme in kWh (vergangene Tage gemessen, kommende als Prognose; ein
Tag, den die Prognose nicht ganz abdeckt, hat keine) und beim Wetter die tiefste und die höchste Temperatur.
Bei vielen Tagen, etwa mit sieben Tagen Rückblick auf dem Handy, steht nur der Wochentag und die Summe ohne
Einheit; die Einheit nennt dann die Legende. Beim Akku zeigen farbige Abschnitte, wann aus dem Netz und wann
mit PV geladen wird, und der Satz nennt den nächsten Block, in dem der Plan aus dem Netz lädt. Eine Karte
erscheint nur, wenn EOS Daten dafür hat; die Diagramme der Reiter bleiben unverändert.

Mit einem Akku in EOS (Optimierer OHMRAKEL42, ab EOS 0.4.1) zeigt die Übersicht und der Reiter Akku außerdem die
Karte **Restwert der Akkuladung**: Am Planende bleibt Strom im Akku, und der ist nicht wertlos, weil er später den
Netzbezug ersetzt. Die Karte zeigt, wie viel die Ladung gegenüber einem leeren Akku danach einspart (in Euro),
aufgetragen über der Ladung in kWh, mit einer Markierung bei der Ladung, die der Plan am Ende übrig lässt, und dem
Durchschnitt in ct/kWh. Ein Satz nennt, dass jede weitere kWh etwas weniger wert ist, aber nur, wenn die Kurve
deutlich flacher wird. Die Ersparnis steht als Kennzahl „Wert der Restladung am Planende“ daneben. Die Gutschrift,
mit der EOS rechnet, ist hier bewusst kein Wert: Sie enthält auch die Stromkosten nach dem Planende und kann negativ
sein. Ohne Akku oder bei einem EOS ohne diese Angaben gibt es weder Karte noch Kennzahl.

In der Übersicht steht unter „Was passiert wann?“ eine eingeklappte Liste **Wie setzt sich das zusammen?**: Sie
zeigt, woraus EOS den Wert des Plans rechnet, in einfachen Worten und ohne die Teile, die null sind: Stromkosten
bis zum Planende, bei einem Akku der Strom im Ausblick nach dem Planende und der Wert der Akkuladung am Ende des
Ausblicks (mit Minus) sowie Zuschläge (etwa für ein verfehltes Ladeziel des Autos). Mit einem festen Preis für die
Restladung steht sie als eine Zeile „Wert der Restladung im Akku“. Alles nach dem Planende sowie Gutschriften und
Zuschläge sind Rechengrößen, die den Plan steuern, kein Geld, das fließt. Teile, die diese Version noch nicht
benennt, stehen gesammelt als „Weitere Teile“, damit die Zeilen zur Summe passen.

Die Seite zeigt nur, was das eigene EOS liefert, und braucht nichts Besonderes: Eine Anlage mit nur
einer PV-Prognose sieht die Übersicht und den PV-Reiter. Bereiche, die EOS nicht hat, bleiben als
ausgegraute Reiter stehen; ein Klick nennt in einer Zeile den Grund, etwa „In EOS ist kein Akku
eingerichtet“ oder „In EOS sind keine PV-Zähler eingerichtet, darum fehlt der Vergleich mit der
gemessenen Erzeugung“. Nur der Preisbereich mit Unsicherheitsband, der Heizplan und die gelernten
PV-Korrekturen setzen bestimmte EOS-Anbieter voraus (siehe `docs/EOS_COMPATIBILITY.md`).

Die Daten liefert der EOS-Endpunkt `GET /v1/prediction/overview`. Die Integration liest sie im Backend
und hält die Antwort fünf Minuten vor; der Browser spricht nie selbst mit EOS. Ein EOS ohne diesen
Endpunkt führt zu einem Hinweis auf der Seite, alles andere funktioniert wie bisher. Was die Seite daraus
aussagt, entscheidet ebenfalls das Backend: die Grenzen der drei Preisstufen und die Stufe jeder Stunde, das
günstigste Fenster, der Preis nach Tagen und Stunden mit der günstigsten Stunde jedes Tages, die Ersparnis der
Restladung und die Zeilen der Kostenaufteilung mit ihrer Summe sowie die niedrigste und die höchste Stunde, die noch
kommt. Die Oberfläche formuliert, formatiert und zeichnet sie nur. Am Tag der Zeitumstellung hat das Stundenraster im
Herbst für die doppelte Stunde (2 Uhr) eine Zelle mit dem Mittelwert, die im Hinweis darauf verweist; im Frühjahr fehlt
die Zelle der ausgefallenen Stunde. Kann das Backend die Preisangaben von EOS nicht lesen, fehlen nur die Preisstufen
und das Raster, die Prognosen bleiben (Kennung `price_facts`, siehe [LOGGING.md](../LOGGING.md)).

</details>

<details>
<summary><strong>Auswertung: Verbrauch, Herkunft und Kosten</strong></summary>

Jede Auswertung hat Tag/Monat/Jahr, eine Kernaussage, vier Kennzahlen, den Verlauf
nach Herkunft, Preise & Kosten, „Woher kam der Strom?“ und „Was auffällt“.
Der Preis über der Kostenaufschlüsselung ist der energiegewichtete Mittelwert
aus PV, Speicher und Netz für den gewählten Zeitraum. Die Quellen behalten ihre
jeweiligen Preise. Die gezeigte Monatsansicht enthält die seit dem 9. November
erfassten Werte.

![Monatsauswertung Hausverbrauch mit Durchschnittspreis aller Quellen und Aufschlüsselung der Speicherherkunft](../screenshots/usage.jpg)

</details>

<details>
<summary><strong>Netzmonitor (Alpha)</strong></summary>

Tippe in der Übersicht auf **Netz** und klappe im Bericht **Netz & Einspeisung** den
**Netzmonitor** auf. Du findest ihn auch unter **Netz & Tarif**. Er zeigt Messwerte
an und hat keinen Einfluss auf die EOS-Optimierung oder die Gerätesteuerung.

**Spannungssensoren.** Prüfe die automatische Zuordnung oder wähle ein bis drei Sensoren
am Netzanschluss (je Phase gegen Neutralleiter in V). Mit **Verlauf anzeigen** merkt
sich dieser Browser die Auswahl. Der Verlauf nutzt die 5-Minuten-Statistik des
Home-Assistant-Recorders der letzten sieben Tage bis zur letzten abgeschlossenen
Viertelstunde. Prüfe bei Lücken, ob die Sensoren aktiviert sind und Statistikdaten liefern.

**Netzzustand.** Der Spannungsindex vergleicht das Mittel jeder Viertelstunde mit den
ersten sechs Tagen. −2 und −1 zeigen ungewöhnlich niedrige, +1 und +2 ungewöhnlich hohe
Spannung. Bei 0 liegt die Spannung im üblichen Bereich am Anschluss.
Die Grenzen sind die Perzentile 1, 5, 95 und 99. Der Index braucht mindestens 461 von
576 Referenzwerten und mindestens 0,2 V Abstand zwischen dem 5. und 95. Perzentil.
Andernfalls bleibt er leer. Die Netzfrequenz in Hz hat darauf keinen Einfluss.
Die angezeigten Grenzen beziehen sich auf 230 V und 50 Hz. Die Linien für EN 50160 dienen nur zur Orientierung.

- Mit drei Phasen und Netzleistung (W oder kW) schätzt der Monitor bei deutlichen
  Lastwechseln, wie stark dein eigener Bezug oder deine Einspeisung die Spannung
  verändert. Bestätigen spätere Messungen die Korrektur, siehst du die gemessene
  Spannung gestrichelt und die bereinigte durchgezogen. Sonst zählt der Messwert.
  Unter **Rechenweg** findest du die Berechnung und die Grenzen.
- Unter **Ereignisse** siehst du die Änderungen zwischen benachbarten 5-Minuten-Werten.
  Der Vergleich braucht alle drei Phasen und die Netzleistung. Standardmäßig
  müssen sich die Spannungen gleichgerichtet um je mindestens 1 V und im Mittel um
  mindestens 2 V ändern, die Netzleistung zusammen um höchstens 200 W. Auch bei Index
  0 kann die Spannung springen. Ein Treffer belegt weder eine Trafoumschaltung noch
  eine Überlastung. Kurze Wechsel können im Mittel verschwinden.
  Unter **Index & KIT · Home Assistant · 5 min** siehst du die Indexstufen vor,
  während und nach den Treffern. Der Zeitstempel gehört zum zweiten Messintervall.
  Ein Wechsel kann im Fünfminutenraster mehrere Treffer erzeugen. Unter **Vorher**
  zählt eine Folgeviertelstunde mit mindestens einem Treffer einmal. Der Vergleich
  berücksichtigt nur Folgeviertelstunden mit drei prüfbaren Übergängen. So siehst
  du auch, wie oft eine auffällige Indexstufe ohne erkannten Sprung bleibt.
- Unter **Wissenschaftliche Analyse** vergleichst du zeitgleiche Viertelstunden,
  wiederkehrende Muster (Fourier) und gemeinsame Spannungsänderungen der Phasen (PCA).
  Die Indexzeile nutzt nur bereinigte Werte. PV-Leistung und Bezugspreis kommen aus
  den dafür eingerichteten Sensoren. Beim Preis zählt der letzte aufgezeichnete Zustand
  vor Intervallende, höchstens eine Stunde alt. Fehlende Werte bleiben offen.
  Korrelationen belegen keine Ursache.

**Trafostufen? · 1 min** liest auf Anfrage das Minutenarchiv eines Shelly Pro 3EM.
Die konfigurierte Netzleistung muss die Gesamtwirkleistung dieses Zählers sein.
Aktiviere seine Spannungssensoren A, B und C in Home Assistant. Alle vier Sensoren
müssen Werte liefern. Die Zuordnung über die Shelly-Integration ist unabhängig von
Sprache und Entitätsnamen. Erforderlich ist lokaler HTTP-Lesezugriff über eine
private IPv4-Adresse auf Port 80 ohne Anmeldung. Ist das nicht möglich,
bleibt der 5-Minuten-Verlauf verfügbar. Der erste Wochenabruf kann einige Minuten dauern.

Das separate Messbeispiel unter **Index & KIT** stammt von
[Marvin Dorn et al., KIT, 2026](https://doi.org/10.5281/zenodo.22826984), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
Die Grafik zeigt ausgewählte Kanäle einer Minute als Sekundenmittel aus 100-ms-Werten,
jeweils relativ zum Median der ersten zehn Sekunden. Bei 400 V zählt das Phasenmittel.

</details>

<details>
<summary><strong>Gesamtbilanz: Durchschnittspreis und Grundgebühr</strong></summary>

Die Gesamtbilanz schlüsselt Netzbezug, direkten PV-Verbrauch und Speicherstrom
nach Herkunft auf. Grundgebühr und Einspeisevergütung sind eigene Bilanzposten;
sie sind nicht im Durchschnittspreis der verbrauchten Energie enthalten.
Eine tägliche Grundgebühr erscheint mit bis zu sechs Nachkommastellen. Die
Berechnung verwendet den eingegebenen Betrag ohne diese Anzeigerundung.

![Gesamtbilanz mit Kosten, täglicher Grundgebühr, Kosten nach Herkunft und Ersparnis](../screenshots/costs.jpg)

</details>

<details>
<summary><strong>Tarifeinstellungen: Monats- oder Tagesgebühr und fester kWh-Preis</strong></summary>

Unter **Einstellungen → Kosten → Netztarif und Grundgebühr** erhält jeder
Tarifwechsel einen Eintrag mit **Grundgebühr ab**. Als Betrag sind Monats- oder
Tagesgebühren möglich, auch mit mehr als fünf Nachkommastellen. Je Eintrag wird
zwischen zeitabhängigem Preis (Sensor, Plugin oder EOS) und festem Brutto-Arbeitspreis in ct/kWh gewählt.
Die Liste kann vergangene und zukünftige Änderungen enthalten.

Rückwirkende Festpreise bewerten auch vorhandene und bereits entladene Netzanteile
des Speichers anhand ihrer Ladetage und einschließlich der Speicherverluste neu.
Aus älteren Stundenbuchungen rekonstruierte Ladeanteile bleiben als Schätzung
gekennzeichnet. Ohne bekannten Ladetag wird kein später beginnender Tarif
unterstellt; ein Eintrag ohne Beginn deckt auch diese Anteile ab.
Der Tarif für die EOS-Planung wird weiterhin separat in EOS eingestellt.

Die Aufnahme zeigt beispielhaft den Wechsel von Monats- zu Tagesgebühr und einen
zukünftigen Festpreis. Die Beträge sind synthetische Beispiele.

![Tarifliste mit Gültigkeitsdatum, Monats- und Tagesgebühr sowie festem Arbeitspreis](../screenshots/settings.jpg)

</details>

<details>
<summary><strong>Handyansicht der Übersicht</strong></summary>

Die Oberfläche passt sich schmalen Bildschirmen an. Hier der obere Bereich der
Übersicht; Tagesbilanz und weitere Informationen folgen darunter beim Scrollen.

<img src="../screenshots/mobile.jpg" width="390" alt="Oberer Bereich der mobilen Übersicht mit Kennzahlen, Energiefluss und Navigationsleiste">

</details>

### Schreibbefehle an Geräte

Viele Wechselrichter speichern jede geänderte Einstellung dauerhaft, und dieser Speicher verträgt nur
eine begrenzte Zahl an Änderungen. Die Seite **Schreibbefehle** (verlinkt von der Speicherseite, von
**Geräte** und aus den Einstellungen) zeigt, wie oft die Energiezentrale Speicher, Wallbox und
Haushaltsgeräte schaltet: je Stunde, Tag oder Monat, je Einstellung und hochgerechnet auf ein Jahr.
Sie zählt nur und ändert nichts an der Steuerung.
[Was genau gezählt wird](../DOCS.md#schreibbefehle-zählen).

### Anlagen-Check

Der Reiter **Check** (auch über die Karte auf der Übersicht und aus den Einstellungen) öffnet den
**Anlagen-Check**. Er schaut in die Werte, die Home Assistant schon speichert, und zeigt oben, was
die Anlage spart, darunter vier Bereiche:

- **Läuft alles?** Was auffällt (meist mit einem Bild je Befund), was in Ordnung ist, was noch nicht
  prüfbar ist und die offenen Meldungen. Hier steht auch, wann die Solaranlage nach der Schätzung
  abgeregelt wurde und was davon vermutlich nicht gewollt war, und ob EOS seine Energiezähler bekommt,
  jeden nur einmal; der Link am Befund führt zu den Einstellungen dafür.
- **Grundlast:** was immer läuft und was weniger Verbrauch, Einspeisen oder Balkonsolar bringt.
- **Was wäre, wenn?** Was mehr Solar oder mehr Speicher gebracht hätte, auch wenn es ein Minus wäre,
  mit den Jahren, bis es bezahlt ist, und was der Speicher dabei mehr oder weniger arbeitet.
- **Mein Tarif:** die Stromkosten des Hauses bei anderen Tarifen, auch, was der Verkauf an der Börse
  gegenüber der Vergütung bringt. Börsenpreise lädt die Integration dafür erst nach einem Klick.

Die Zahl am Reiter zählt die Warnungen des Checks und die offenen Meldungen ab der Stufe Warnung. Der
Check ändert nichts an der Anlage. Damit er einzelne Solaranlagen vergleichen kann, gehört jede mit
eigenem Ertragssensor ins Energie-Dashboard und sollte in EOS denselben Namen tragen.
[Was geprüft und gerechnet wird](../DOCS.md#anlagen-check).

## Oberfläche und native Entitäten

- Animierter Stromfluss mit PV, Netz, Haus, Speicher, Auto und Wärmepumpe.
- Detailseiten mit historischen Messwerten, EOS-Prognosen, Strompreis und Modus-Zeitlinien.
- Native Leistungssensoren in **kW**, SoC in **%**, zusätzlicher Auto-SoC-Faktor **0–1**.
- Native Schalter für Steuerfreigabe (gesamt sowie getrennt für Speicher und E-Auto), PV-Überschussladen, Schnellladen und Phasenautomatik.
- Ziel-SoC, PV-Ziel, Einspeisereserve und Regelintervall als `number`-Entitäten.
- Einmalige und wiederkehrende Abfahrtsplanung mit Wochentagsauswahl im Panel.
- Geschätzter Auto-SoC während der Ladung, falls das Fahrzeug keine neuen Werte meldet.
- Jeder Wert, den eine Kachel der Übersicht anzeigen kann, als nativer Sensor (siehe unten).

### Geräte in Home Assistant

Unter **Einstellungen → Geräte & Dienste → EOS Energiezentrale** erscheinen neben dem Gerät
**EOS Energiezentrale** jeder Speicher, jedes Fahrzeug und jedes Haushaltsgerät als eigenes Gerät,
jeweils „verbunden über“ EOS Energiezentrale. Ein Speicher heißt wie in der Geräteliste, ein Fahrzeug wie in
der Fahrzeugliste; als Modell steht das Plugin des Speichers bzw. der Wallbox des Fahrzeugs. Ein
Speicher, der vor der Geräteliste eingerichtet wurde, heißt wie sein Plugin. Wechselrichter ohne
Speicher erhalten kein eigenes Gerät. Ein neues Gerät übernimmt beim Anlegen den Bereich des Geräts
EOS Energiezentrale. Auf der Seite der Integration steht jedes dieser Geräte in der Karte seines
Eintrags („Hausakku – Speicher“, „E-Auto – Fahrzeug“, „Geschirrspüler – Haushaltsgerät“); unter
„Geräte, die nicht zu einem Untereintrag gehören“ bleibt nur EOS Energiezentrale. Wird ein Speicher
oder Fahrzeug aus der Konfiguration entfernt, verschwindet sein Gerät mit den Entitäten, die an ihm
hängen (etwa die Sensoren eines Fahrzeugs der Fahrzeugliste). Speicherwerte und Ladeeinstellungen
wechseln beim Neuladen zum neuen Gerät oder zu EOS Energiezentrale und erhalten dabei ihre bisherige
Entity-ID zurück, zum Beispiel beim Wechsel von einer Wallbox zur Fahrzeugliste. Haushaltsgeräte erscheinen und
verschwinden mit ihren Entitäten sofort, wenn sie im Panel angelegt oder entfernt werden; ist die
gespeicherte Geräteliste unlesbar, bleiben ihre Geräte und Entitäten bestehen. Ein laufendes
Haushaltsgerät lässt sich nicht löschen: sein Eintrag kommt mit Gerät und Entitäten zurück.

Die Entitäten hängen an dem Gerät, das sie beschreiben. Ihre eindeutige ID und ihre Entity-ID bleiben
dabei gleich; Verlauf, Statistiken und Automationen bleiben erhalten.

| Entitäten (Schlüssel der eindeutigen ID) | Gerät |
|---|---|
| Speicher Laden / Entladen (`battery`), Speicher-Ladeleistung (`battery_charge`), Speicher-Entladeleistung (`battery_discharge`), Speicher-SoC (`battery_soc`), EOS-Speichermodus (`battery_mode`), EOS-Speichergrenzen bestätigt (`battery_limits_confirmed`), Speichersteuerung (`control_battery`), Speicher Mindest-/Maximal-SoC (`battery_min_soc`, `battery_max_soc`), Speicherunterstützung beim PV-Laden (`battery_pv_support`), Speichergestützter PV-Ladestart (`battery_pv_start`), Hausspeicher-Untergrenze, Überschusswartezeit und Schwelle für den PV-Ladestart (`battery_pv_min_soc`, `battery_pv_wait_s`, `battery_pv_surplus_w`) | der Speicher; bei mehreren Speichern EOS Energiezentrale, weil die Werte die ganze Speichergruppe beschreiben |
| Ladeleistung (`car`), SoC (`car_soc`), SoC-Faktor (`car_soc_factor`), EOS-Modus (`car_mode`), Ladestatus (`car_status`), E-Auto-Ladesteuerung (`control_vehicle`) | das Fahrzeug der einzigen Wallbox; mit Fahrzeugliste EOS Energiezentrale, weil sie dann alle Fahrzeuge zusammenfassen |
| Standard-/Schnelllade-Ziel-SoC (`target_soc`), PV-Ziel-SoC (`pv_target_soc`), PV-Überschussladen (`pv`), Schnellladen (`fast`), Phasenautomatik (`phase_auto`), Abfahrtsplanung (`schedule`), Einmalige und Wiederkehrende Abfahrt (`departure`, `departure_time`) | das Fahrzeug der einzigen Wallbox; mit Fahrzeugliste das erste Fahrzeug mit Wallbox, dessen Einstellungen sie ändern |
| Je Fahrzeug der Fahrzeugliste: Ladeleistung, SoC, SoC-Faktor, EOS-Modus, Ladestatus (`vehicle_<id>_<schlüssel>`) | dieses Fahrzeug |
| Kachelsensoren Reichweite und Ladeziel (`tile_vehicle:…_range_km`, `…_reached_at`) | ihr Fahrzeug; mit mehreren Fahrzeugen ohne eigenes Fahrzeug EOS Energiezentrale |
| Je Speicher einer Speichergruppe: Ladestand, Ladeleistung, Entladeleistung (`<gerät>_battery_soc`, `…_battery_charge`, `…_battery_discharge`), wie sein Plugin sie liest | dieser Speicher |
| Kachelsensoren Energie und Kosten aus dem Speicher, „Speicher voll oder leer um“ (`tile_…`) | der Speicher; bei mehreren Speichern EOS Energiezentrale |
| Kachelsensoren Verbrauch, Kosten und Ersparnis eines Fahrzeugs und die Werte „E-Auto“ (`tile_…`) | dieses Fahrzeug; die „E-Auto“-Werte beim einzigen Fahrzeug, sonst EOS Energiezentrale |
| Je Haushaltsgerät: Automatik erlauben, Status, Nächster geplanter Start, Verbrauch je Lauf, Laufzeit (`appliance_<id>_<schlüssel>`) | dieses Haushaltsgerät |
| Zähler der Geräte (`counter_<name>`, je Fahrzeug der Fahrzeugliste `vehicle_<id>_counter_car`), siehe unten | geladene Energie der Wallbox am Fahrzeug, Energie des Speichers am Speicher, Netz und PV an EOS Energiezentrale |
| Solarleistung, Haus ohne Auto und Wärmepumpe, Wärmepumpenleistung, Netzbezug / Einspeisung, Haus gesamt, Bezugspreis, Energiesteuerung (`control`), PV-Einspeisereserve (`reserve_w`), Regelintervall (`regulation_interval_s`), EOS-Plan aktuell, Reglerstörung, Gerätefreigabe ausstehend, Notstrombetrieb, alle übrigen Kachelsensoren | EOS Energiezentrale |

Ohne Wallbox bleiben die Fahrzeugentitäten an EOS Energiezentrale, ohne Speicher in der Geräteliste
die Speicherentitäten. Ein Fahrzeug ohne eigene Wallbox bekommt kein eigenes Gerät.

Entitäten am Gerät eines Speichers oder Fahrzeugs wiederholen dessen Art nicht: die Geräteseite zeigt
„Ladestand“, „Laden / Entladen“, „Steuerung“, „Mindest-Ladestand“, „Maximaler Ladestand“,
„Untergrenze für PV-Ladestart“ oder „Voll oder leer um“ am Gerät „Hausakku“ und „Ladeleistung“,
„SoC“, „Ladesteuerung“ oder „Kosten heute“ am Gerät „E-Auto“. Home Assistant setzt Geräte- und
Entitätsnamen zum Anzeigenamen „Hausakku Ladestand“ zusammen. An EOS Energiezentrale (Speichergruppe,
Summen der Fahrzeugliste) behalten die Namen Speicher bzw. Fahrzeug, etwa „Speicher-SoC“. Bestehende
Entity-IDs ändern sich dadurch nicht; nur neu angelegte Entitäten erhalten die kürzere ID.

Auf der Geräteseite stehen selten geänderte Einstellungen unter **Konfiguration**: Speicher Mindest-
und Maximal-SoC, Speicherunterstützung beim PV-Laden, Speichergestützter PV-Ladestart mit
Untergrenze, Wartezeit und Schwelle, PV-Einspeisereserve, Regelintervall und Phasenautomatik,
bei Haushaltsgeräten Verbrauch je Lauf und Laufzeit.
Technische Zustände stehen unter **Diagnose**: EOS-Speichergrenzen bestätigt, Gerätefreigabe
ausstehend, EOS-Plan aktuell und der SoC-Faktor für einen EOS-Eingang. Energiesteuerung, Speicher-
und E-Auto-Ladesteuerung, Ziel-SoC, PV-Ziel-SoC, PV-Überschussladen, Schnellladen und die Abfahrt
bleiben Steuerelemente, ebenso **Automatik erlauben** eines Haushaltsgeräts, das beim Ausschalten
der Energiesteuerung zurückgesetzt wird; Reglerstörung bleibt ein Sensor. Home Assistant zeigt Entitäten unter
Konfiguration und Diagnose nicht im automatisch erstellten Dashboard; in eigenen Dashboards und
Automationen bleiben sie nutzbar.

### Zähler der Geräte als Sensoren

Liest ein Geräte-Plugin Energiezähler (welche das sind, zeigt die Tabelle unter
[Energie auf Zeitscheiben](troubleshooting.md#energie-auf-zeitscheiben-vergleichslauf)), gibt es dafür je einen Sensor in kWh (`total_increasing`), der
sich für das Energie-Dashboard eignet. Diese Sensoren sind **deaktiviert** angelegt, weil viele
Anlagen denselben Zähler schon über eine andere Integration haben; aktiviert werden sie unter
**Einstellungen → Geräte & Dienste → Entitäten**. Sie zeigen immer den Zähler des Geräts, auch wenn
für die Auswertung ein anderer Sensor eingetragen ist. Jeder Speicher und jede Wallbox hat eigene
Sensoren an ihrem Gerät, ein PV-Wechselrichter einen mit seinem Namen. Ist das Gerät nicht erreichbar, bleibt
der letzte Stand stehen, auch über einen Neustart; ein Gerät ohne Zähler bleibt „unbekannt“.

### Kachelwerte als Sensoren

Alle Werte der Übersichtskacheln stehen unabhängig von der gewählten Anordnung auch als
Sensoren am Gerät **EOS Energiezentrale** bereit (Reichweite und Ladeziel am Gerät des Fahrzeugs), je Zeitraum (heute, dieser Monat,
dieses Jahr) und je Verbraucher bzw. Fahrzeug, z. B. *Kosten diesen Monat Wärmepumpe*,
*Autarkie dieses Jahr*, *Günstigstes Netzfenster* oder *Leapmotor Reichweite*. Dazu kommt
*Haus gesamt* als aktuelle Leistung inklusive Auto und Wärmepumpe.

- **Aktiviert** sind Ersparnis (heute, Monat, Jahr), Kosten, Netto-Stromkosten, Autarkie
  und Einspeisevergütung des laufenden Monats, CO₂-Einsparung (Monat, Jahr), PV heute, PV-Prognose morgen, Günstigstes
  Netzfenster, Speicher voll/leer um sowie Reichweite und Ladeziel je Fahrzeug. Alle anderen
  werden deaktiviert angelegt und lassen sich unter **Einstellungen → Geräte & Dienste →
  Entitäten** einzeln aktivieren.
- Energiemengen und Beträge eines Zeitraums sind Summen mit Rücksetzung zu Beginn des
  Tages, Monats oder Jahres (`state_class: total`, `last_reset`); sie eignen sich für
  Statistiken. Quoten und Durchschnittspreise sind Messwerte; Zeitpunkte (Netzfenster,
  Speicher voll/leer, nächstes EOS-Ereignis, Ladeziel) sind Zeitstempel.
- Nebenwerte stehen als Attribute, etwa die Einspeisung beim Netzbezug, der aktuelle Preis
  beim Netzfenster, die Ersparnis des Autos bei *Ersparnis ohne Auto*.
- *Kosten gestern/Vormonat/Vorjahr* zeigen den ganzen Vorzeitraum, *Kostenprognose* eine
  Hochrechnung (frühestens nach etwa einem Tag bzw. zwölf Tagen).
- *Voll oder leer um* am Speicher zeigt die Minute und ändert sich erst, wenn sich die Prognose
  um mindestens 5 Minuten verschiebt oder zwischen voll, leer und gleichbleibend wechselt; ist der
  Zeitpunkt schon erreicht, bleibt er stehen, statt der Uhr zu folgen. So entsteht im Logbuch des
  Speichers nicht bei jeder Aktualisierung ein Eintrag.
- Heutige und aktuelle Werte folgen jeder Aktualisierung. Monats-, Jahres- und
  Vergleichswerte berechnet das Backend nur für aktivierte Sensoren, im Hintergrund
  alle 15 Minuten und außerhalb der Gerätesteuerung; ein neu aktivierter Sensor erhält
  seinen Wert bei der nächsten Aktualisierung.

Die Entitäten werden über ihre eindeutige ID registriert. Die tatsächlich vergebenen
Entity-IDs findest du unter dem jeweiligen Gerät (siehe [Geräte in Home Assistant](#geräte-in-home-assistant)). Bereits bestehende
Helper werden nicht überschrieben. Einen bisherigen EOS-SoC-Eingang bei Bedarf
auf den neuen nativen Auto-SoC-Faktor umstellen.

Allgemeine Einstellungen für Kosten/Bilanzierung, Hausspeicher, PV-Ladestart und
Regelintervall stehen im Panel unter **Einstellungen**. Fahrzeugbezogene
Ladeoptionen und Ladeziele stehen in der Detailansicht **Auto**.
Native Entitäten ergänzen die Bedienung einzelner Parameter.
Inbetriebnahme-Einstellungen findest du unter Geräte & Dienste → EOS Energiezentrale:
Geräte auf der Seite der Integration, alles Übrige unter **Konfigurieren**. Nach einer
Änderung wird die Integration neu geladen; Haushaltsgeräte ändern sich ohne Neuladen. Die
gespeicherte Steuerfreigabe bleibt erhalten und wird nach Prüfung der Eingangsdaten wieder aktiv.

Das eigene Panel ist Administratoren vorbehalten und verwendet die bestehende
HA-Anmeldung. Es nutzt den vorhandenen HA-Webserver und keinen eingebetteten Token.
Einen eigenen Port öffnet nur das optionale OCPP-Plugin für die Verbindung der Wallbox.
Die Sprache folgt standardmäßig Home Assistant; Englisch ist der Rückfall.

## Interaktive Energie-Diagramme

Ein Klick auf **Energie** in der Mitte des Stromflussbilds öffnet alle verfügbaren Energieflüsse. Speicher- und Fahrzeugdiagramme enthalten zusätzlich die PV-Messwerte und PV-Prognose. Mausbewegung oder Tippen zeigt Werte und Messzeitpunkte; per Tab und Pfeiltasten ist dieselbe Auswahl möglich. Historie ist durchgezogen, Prognose gestrichelt. Fehlende Daten bleiben Lücken. Die Hausgesamtprognose enthält Auto und Wärmepumpe und wird entsprechend beschriftet.

## Leistungsringe im Stromfluss

Die Außenringe für PV, Akku und E-Auto zeigen die momentane Leistung als linearen
Anteil der Bezugsleistung: Beginn oben bei 12 Uhr, Füllung im Uhrzeigersinn, 25 %
entsprechen einem Viertelkreis. Der übrige Ring ist dunkel. Batterie- und Auto-SoC
bleiben separat innerhalb der Symbole sichtbar.

Das Auto wird in Seitenansicht dargestellt. Wie beim Speicher zeigt der SoC fünf
vertikale Balken in 20-%-Stufen; der Prozentwert bleibt zusätzlich ablesbar. Bei
0 % sind alle fünf Balken leer, bei unbekanntem SoC werden sie ausgeblendet.
In den Fahrzeugkarten gilt dieselbe Darstellung für jedes Auto einzeln.

- **PV:** Bezugsleistung unter **Konfigurieren → Grenzen → PV-Bezugsleistung für den Ring (W)**
  einstellen (`pv_peak_w`, Standard 10000 W). Dies verändert keine Regelgrenze.
- **Akku:** Bezug auf die maximale Lade- bzw. Entladeleistung der Integration, je nach
  aktueller Flussrichtung. Der Ring stellt Leistung und nicht den Ladezustand dar.
- **E-Auto:** maximal mögliche Ladeleistung aus dem eingestellten Maximalstrom,
  höchstens 11 kW. Bei fester Phasenanzahl wird diese berücksichtigt, bei einem
  einphasigen Fahrzeug (`max_phases` = 1) eine Phase; bei mehreren Fahrzeugen werden
  deren Bezugsleistungen addiert.
- **Wärmepumpe:** optional unter **Konfigurieren → Messwerte des Hauses** eine Entität für die
  Leistungsauslastung (`heat_load_entity`) und die Skalierung (`heat_load_scale`:
  `percent` für 0–100, `factor` für 0–1) auswählen. Ohne Entität bleibt der bisherige
  Ring unverändert. Ungültige Werte werden nicht als 0 interpretiert; bei fehlenden
  Daten bleibt der Leistungsring dunkel. Für diese reine Anzeige gilt der vorhandene
  längere Anzeigepuffer, nicht die kürzere Regelungsfrist.

### Wetter im Energieflussdiagramm

Unter **Einstellungen → Geräte & Dienste → EOS Energiezentrale → Konfigurieren →
Messwerte des Hauses** kann eine optionale `weather.*`-Entität ausgewählt werden. Das
Diagramm zeigt deren aktuelle Wetterlage und Temperatur (°C, °F oder K).
Ohne Auswahl wird die alphabetisch erste verfügbare Wetterentität verwendet;
ohne Wetterentität bleibt die Anzeige verborgen. Nicht verfügbare oder länger
als eine Stunde nicht gemeldete Werte erscheinen als unbekannt, nicht als 0 °C.
Die Wetteranzeige hat keinen Einfluss auf die Energieregelung oder EOS-Prognose.

Ein Klick auf das **Wettersymbol** oder den PV-Knoten öffnet die Ansicht
**PV & Wetter**. Oben stehen die aktuelle PV-Leistung, der heutige Ertrag, der
erwartete Rest und die Prognose für morgen. Darunter folgen das aktuelle Wetter mit
Bewölkung und der Vergleich „PV jetzt ≈ x % der Prognose“, eine stündliche Leiste bis
zum Ende des nächsten Tages mit Wetter, Temperatur und Bewölkung über dem erwarteten
PV-Ertrag je Stunde sowie Tageskarten für heute, morgen und übermorgen. Stunden ohne
PV-Ertrag fasst das Backend zu einem Nachtblock mit Tiefsttemperatur zusammen;
Stunden ohne PV-Prognose bleiben sichtbar und gelten nicht als Nacht. Antippen einer
Stunde zeigt Wetter, Niederschlag, Regenwahrscheinlichkeit und PV-Ertrag. Die
Tageskarten zeigen einen Erwartungswert, keine Spanne. Beginnt die stündliche
Wetterprognose erst mit der nächsten vollen Stunde, zeigt „Jetzt“ das aktuelle Wetter.
Die Leiste lädt neu, wenn sich die PV-Prognose ändert, spätestens alle 15 Minuten;
bis die neue Prognose da ist, bleibt die bisherige Anzeige stehen.

**Was EOS daraus macht** fasst die nächsten 24 Stunden zusammen: deutlich weniger
oder mehr Sonne morgen (unter 50 % bzw. über 150 % von heute), Speicher wird mit PV
voll, Speicher lädt aus dem Netz (Zeitraum, Energie, Ø-Preis), Einspeisung von
PV-Überschuss und Fahrzeuge, die aus dem Netz oder mit PV laden. Das Backend leitet
diese Aussagen aus der EOS-Prognose und dem Ladeplan ab; jede Zeile führt zur
passenden Ansicht. Links führen zu **Verlauf & Diagramme** (bisherige PV-Detailansicht)
und zu **Netz & Einspeisung**.

Die Wetterquelle muss die **stündliche** Home-Assistant-Aktion
[`weather.get_forecasts`](https://www.home-assistant.io/integrations/weather/#action-weatherget_forecasts)
unterstützen. Tagesprognosen werden nicht in Stunden umgerechnet. Die Abfrage reicht
72 Stunden voraus, erfolgt erst beim Öffnen der Ansicht oder nach einer neuen
PV-Prognose und wird fünf Minuten zwischengespeichert. Die ausgewählte Wetterentität
wird nicht durch eine andere Quelle ersetzt. Temperaturwerte verwenden die HA-Einheit;
Niederschlagsmengen werden in mm angezeigt. Unbekannte Werte bleiben Lücken,
insbesondere bedeutet fehlender Niederschlag nicht 0 mm. Die PV-Leiste funktioniert
auch bei einem Wetterfehler; der Grund steht dann über der Leiste.

Nach Updates lädt die Ansicht ein fehlendes Modul bei Bedarf mit der Version des
laufenden Panels nach, auch wenn der Browser noch ein älteres Startskript verwendet.
Schlägt das Nachladen fehl, bleibt die Oberfläche benutzbar, ein Browserhinweis
erscheint und ein erneuter Aufruf der Ansicht versucht es wieder. Bei weiterhin
unvollständigen UI-Dateien die Integration vollständig aktualisieren und die
Oberfläche neu laden.
