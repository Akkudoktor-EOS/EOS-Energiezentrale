# Verbrauch und Kosten

Energiequellen, Kosten, Ersparnis und Bilanzierung.

[Startseite](../../README.de.md) · [Installation und Einrichtung](setup.md) · [Geräte](devices.md) · [Steuerung](control.md) · Verbrauch und Kosten · [Oberfläche](panel.md) · [Messwerte prüfen und Fehler beheben](troubleshooting.md)

## Verbrauch, Energiequellen und Kosten

Die Übersicht zeigt den bisher erfassten Tagesverbrauch und die variablen Energiekosten
für Haus, Wärmepumpe und E-Auto. Der Hausverbrauch enthält weder Wärmepumpe noch Fahrzeuge.
Optionale Verbraucher werden ausgeblendet. Bei mehreren Fahrzeugen enthält die Übersicht
deren Summe; die Einzelauswertungen sind über die jeweilige Fahrzeug-Detailseite erreichbar.

Bei den Kostensummen steht zusätzlich der berechnete Durchschnittspreis in ct/kWh,
beispielsweise **1,00 € · Ø 25 ct/kWh** bei 4 kWh Verbrauch. Dieser Preis wird aus
der gesamten Kostensumme und der zugehörigen Energiemenge berechnet, auch über
mehrere Energiequellen oder zusammengeführte Live- und historische Daten hinweg.
Er steht in den Tageskarten und der Gesamtsumme, unter der Kosten-Kennzahl der
Verbraucher-Detailseiten sowie in den Diagramm-Hinweisen für jeden Zeitraum und
jede Quelle. Die Quellentabelle zeigt ihn in der eigenen Spalte **ct/kWh**.
Bei teilweise unbekannten Kosten wird ein geschätzter Durchschnittspreis mit
**≈** angezeigt. Grundlage sind die bekannten Teilkosten geteilt durch die
zugehörige bewertete Energiemenge. Beispiel: Von 4 kWh sind 2 kWh mit 0,60 €
bewertet; daraus ergibt sich **Ø ≈ 30 ct/kWh**. Die unbekannten 2 kWh werden nicht
als kostenlos in den Nenner eingerechnet. Die Annahme ist, dass der bewertete
Anteil als Schätzgrundlage für den Durchschnitt dienen kann; die UI kennzeichnet
diesen Preis ausdrücklich als Schätzung. Kostensummen bleiben weiterhin bekannte
Teilsummen und werden nicht auf die gesamte Energiemenge hochgerechnet.
Ohne ausreichende bewertete Energiemenge oder ohne Verbrauch bleibt der Preis
**— ct/kWh**. Ein tatsächlich kostenloser bewerteter Verbrauch zeigt **0 ct/kWh**.

Die Kacheln **Heute** in der Übersicht zeigen je Verbraucher Energie, Eigenanteil und
Kosten, dazu **Einspeisung** (Vergütung und Netzbezug) und **Gesamtverbrauch**
(Kosten und Netto). Jede Kachel öffnet ihre Auswertung; der Netz-Knoten im
Energiefluss öffnet **Netz & Einspeisung**, der PV-Knoten **PV-Erzeugung**, Haus und Wärmepumpe ihre Verbrauchsauswertung.

**PV-Erzeugung** macht den Energiefluss je Stunde, Tag oder Monat sichtbar. Oberhalb der
Nulllinie steht der PV-Strom nach Ziel: Haus, E-Auto, Wärmepumpe, Akku laden und
Netzeinspeisung; die Höhe ist die Erzeugung. Unterhalb steht der Verbrauch dieser
Verbraucher, den PV nicht gedeckt hat, nach Herkunft: Akku (PV-geladen, netzgeladen oder
Herkunft unbekannt), Netz oder unbekannte Quelle. So ist erkennbar, ob PV reicht, wie groß
die Unterdeckung ist und wohin der PV-Strom fließt. Akkuladung aus dem Netz zählt weder
als PV-Ziel noch als Unterdeckung. Für den Rest des Zeitraums steht die EOS-Prognose als
umrandeter Balken darüber; sie reicht etwa zwei Tage voraus. In der Tagesansicht zeigt
**kW** dieselbe Aufteilung als Flächen über die Uhrzeit und die Prognose als gestrichelte
Linie; die Anzeige am Mauszeiger nennt alle Werte. Die Aufteilung folgt der Abrechnung
(anteilig nach PV, Netzbezug und Akkuentladung); die Herkunft des Akkustroms stammt in
kWh aus dem Akkubestand, in kW aus dem Anteil der jeweiligen Stunde. Alle Werte berechnet
das Backend.

Alle Auswertungen sind gleich aufgebaut. Oben wechseln Chips zwischen PV-Erzeugung, Haus, Auto
(bei mehreren Fahrzeugen auch je Fahrzeug), Wärmepumpe, Netz & Einspeisung und Gesamt:

- **Tag / Monat / Jahr:** stündliche Werte, Tageswerte oder Monatswerte. Der zuletzt gewählte Zeitraum bleibt lokal im Browser gespeichert; ohne Browserspeicher gilt die Auswahl für die laufende Sitzung.
- **‹ ›** blättern; **Aktuell** springt zurück in den laufenden Zeitraum. Ein Tages- oder Monatsbalken öffnet die nächstfeinere Ansicht, ein Stundenbalken zeigt seine Werte.
- **Kernaussage und vier Kennzahlen:** bei Verbrauchern Verbrauch, Eigenversorgung, Kosten und Ersparnis gegenüber reinem Netzbezug (Eigenstrommenge × Ø-Netzstrompreis des Zeitraums − Eigenstromkosten); in der Gesamtbilanz Verbrauch, Autarkie, Kosten inklusive Grundpreis und Netto; bei Netz & Einspeisung Einspeisung, Bezug, Eigenverbrauchsquote und Autarkie.
- **Verlauf:** gestapelt nach PV, Akku, Netz und unbekannter Quelle; bei Netz & Einspeisung der Bezug nach oben und die Einspeisung nach unten. Die Tagesansicht bietet drei Darstellungen: **kW** zeigt die Leistung über die Uhrzeit als farbig gefüllte, übereinanderliegende Flächen; beim Überfahren mit der Maus (oder Antippen) erscheinen Uhrzeit, Gesamtleistung und die Anteile am Zeiger. Grundlage sind die minütlichen Messwerte des lokalen Verlaufs: Das Backend teilt jeden Messpunkt wie die Abrechnung anteilig auf PV, Akku und Netz auf (bei nicht aufgehender Bilanz auf Unbekannt) und fasst je 2 Minuten zusammen; Lücken über 10 Minuten bleiben Lücken. Der lokale Verlauf reicht etwa zwei Tage zurück; für ältere Tage zeigt kW die Stundenbalken. **kWh** und **€** zeigen Balken je Stunde, ein angeklickter Balken zeigt seine Details. Monat und Jahr bieten kWh und € als Balken je Tag bzw. Monat. Der Umschalter **kWh / €** zeigt statt der Energie die Kosten je Quelle (PV zum PV-Kostenansatz, Akku zum Speicherpreis, Netz zum Bezugspreis) bzw. bei Netz & Einspeisung die Bezugskosten nach oben und die Einspeisevergütung nach unten. Die Beträge je Zeitabschnitt berechnet das Backend; Kosten unbekannter Herkunft fehlen im Balken und sind im Tooltip als bekannter Anteil gekennzeichnet. Die Auswahl merkt sich der Browser.
- **Preise & Kosten:** Bei Verbrauchern und der Gesamtbilanz zeigen das Preisfeld im Kopf und die Überschrift über der Aufschlüsselung den energiegewichteten Durchschnittspreis aus allen Quellen (PV, Speicher und Netz) für den gewählten Zeitraum. Grundlage sind die bekannten Energiekosten geteilt durch die zugehörige bewertete Energiemenge; Schätzungen tragen `≈`, ohne Preisgrundlage steht `—`. Grundpreis und Einspeisevergütung gehören nicht zu diesem Energiepreis. Die Zeilen zeigen Netzbezug, PV direkt (zum PV-Kostenansatz) sowie den Speicherstrom getrennt nach Herkunft seiner Ladung: PV-geladen (PV-Kostenansatz) und netzgeladen (Netzpreis beim Laden), jeweils einschließlich der Speicherverluste, und Summe. Der Speicher führt dafür mit, wie viel seines Inhalts aus PV bzw. dem Netz stammt, und gibt diese Anteile beim Entladen anteilig weiter. Speicherstrom ohne erfasste Herkunft, etwa aus der Zeit vor dieser Aufschlüsselung, steht als „Herkunft unbekannt“ mit dem Speicherpreis. Gesamtbilanz und Netz & Einspeisung enthalten zusätzlich den anteiligen Grundpreis und die Einspeisevergütung; die Gesamtbilanz nimmt für das Netto den PV-Kostenansatz selbst genutzten PV-Stroms wieder heraus und rechnet die Ladekosten von eingespeistem Speicherstrom hinzu (Zeile „Verrechnung PV und Speicher“); Netz & Einspeisung zeigt den Saldo gegenüber dem Netz einschließlich Speicherladung aus dem Netz.
- **Woher kam der Strom?** bzw. bei Netz & Einspeisung **Wohin ging der PV-Strom?** (direkt verbraucht, in den Speicher, eingespeist).
- **Was auffällt:** Das Backend wählt beste und schwächste Zeitabschnitte, höchste Einspeisung und höchsten Bezug, Tagesdurchschnitte, Ladetage und die Ersparnis aus; die Gesamtbilanz verlinkt hier die einzelnen Verbraucher.
- **Ersparnis durch die Energiezentrale:** geschätzte Ersparnis in € und % gegenüber einem Haus mit gleichem Verbrauch, gleicher PV-Erzeugung und gleichen Preisen, aber ohne Steuerung, mit Kosten ohne und mit Steuerung. Die Gesamtbilanz, PV-Erzeugung und Netz & Einspeisung zeigen das ganze Haus (die Gesamtbilanz zusätzlich aufgeteilt auf Auto und übrige Verbraucher), Auto und jedes Fahrzeug ihren eigenen Wert, Haus und Wärmepumpe ihren Anteil. Anders als die Kennzahl „Ersparnis gegenüber reinem Netzbezug“ vergleicht sie mit einer PV-Anlage samt gleich großem Akku, die einfach nach Eigenverbrauch arbeitet. Siehe [Ersparnis durch die Energiezentrale](#ersparnis-durch-die-energiezentrale).
- **Simulation:** Der Chip **Simulation** stellt den Realbetrieb neben das simulierte Haus ohne Steuerung, siehe [Realbetrieb und Simulation vergleichen](#realbetrieb-und-simulation-vergleichen).
- Auf schmalen Bildschirmen sind Preise, Herkunft, Ersparnis und „Was auffällt“ zunächst eingeklappt.

Die neue lokale Bilanz speichert Stundenaggregate dauerhaft in
`.storage/eos_energiezentrale/<entry_id>/accounting.sqlite3` und ist unabhängig vom
kurzen Diagrammcache. Datenbank und Kostenbestand gehören in die HA-Sicherung.
Während Home Assistant eine Sicherung erstellt, schreibt die Energiezentrale nicht in ihre Datenbanken,
damit die kopierten Dateien vollständig sind. Die Gerätesteuerung läuft weiter. Die Bilanz holt die Zeit
danach angenähert nach (**≈**, siehe unten); im Kurzzeitverlauf fehlen diese Minuten. Kosteneinstellungen
lassen sich so lange nicht speichern. Meldet Home Assistant kein Ende, schreibt sie nach einer Stunde weiter.
Der letzte Messpunkt wird zusammen mit dem Kostenbestand gespeichert. Nach einem
Neustart oder bei Messlücken bis **sechs Stunden** werden die Werte zwischen dem
letzten und dem nächsten Messpunkt linear angenähert und in höchstens fünf Minuten
langen Abschnitten ausgewertet. Stunden-, Tages- und Zeitumstellungsgrenzen bleiben
erhalten. Solche Verbräuche und ihre Kosten sind mit **≈** gekennzeichnet. Bei einem
einseitig fehlenden Wert dient der verfügbare Nachbarwert als Näherung; fehlen beide,
wird kein beliebiger Nullwert erfunden. Bei längeren Ausfällen bleibt die
Verbrauchslücke offen, während der bekannte Akkupreis erhalten bleibt.

Für Zeiträume vor Beginn der lokalen Bilanz liest die Auswertung vorhandene Messwerte
aus der konfigurierten InfluxDB 1.x. Diese Rekonstruktion verwendet Fünf-Minuten-Mittelwerte,
interpoliert Lücken zwischen Messpunkten bis sechs Stunden und überlappt die neue
Bilanz nicht. Sie ist ausdrücklich eine Schätzung. Für den anfänglichen Akkuinhalt
gelten dieselben Preisannahmen wie für den Live-Bestand; fehlt jede Preisgrundlage,
bleibt der Kostenanteil unbekannt.
Historische Auswertungen verwenden für die Rekonstruktion die aktuell eingestellten
PV-Kosten und Speicherparameter. Bereits dauerhaft bewertete Kosten werden nicht
neu bewertet. Noch unbewertete Akkuanteile erhalten in der Berichtskopie eine
gekennzeichnete Näherung zum verfügbaren Akkupreis, ohne die ursprünglichen
Datenbankeinträge zu überschreiben.
Die Datenbankabfragen laufen außerhalb der Gerätesteuerung und sind zeitlich begrenzt.

### Ersparnis durch die Energiezentrale

Die Gesamtbilanz schätzt, was die Energiezentrale im gewählten Zeitraum gespart hat. Verglichen
wird mit einem nachgerechneten Haus mit demselben Verbrauch, derselben PV-Erzeugung und
denselben Preisen, aber ohne Steuerung. Gerechnet wird in jedem Fünf-Minuten-Abschnitt der
Bilanz, das Ergebnis wird stündlich gespeichert:

- **Vergleichshaus:** Vom echten Haus werden nur die Leistungskurve aller Verbraucher und die
  PV-Erzeugung übernommen, alles andere wird nachgerechnet. PV versorgt zuerst die Verbraucher.
  Der Überschuss lädt einen virtuellen Akku mit derselben Kapazität, denselben (bei
  Wirkungsgradkurven leistungsabhängigen) Wirkungsgraden, derselben maximalen Lade- und
  Entladeleistung und demselben SoC-Bereich wie der echte; der Rest wird eingespeist. Fehlt
  Leistung, liefert der virtuelle Akku bis zum Mindest-SoC und bis zu seiner maximalen
  Entladeleistung, den Rest das Netz, etwa wenn das Auto mehr Leistung braucht. Niemand steuert
  ihn: Er lädt nie aus dem Netz und speist nie aus dem Akku ein. Bei der ersten Berechnung
  steht er auf dem Mindest-SoC.
- **Kosten** sind in beiden Häusern dieselbe Geldrechnung: Netzbezug mal Strompreis minus
  Einspeisung mal Einspeisevergütung (PV-Kostenansatz). Selbst genutzter PV-Strom kostet
  nichts extra; die entgangene Vergütung steckt schon in der fehlenden Einspeisung. Energie im
  Speicher zählt in der Stunde, in der sie entnommen wird: In den Speicher geladener PV-Strom
  wird wie Einspeisung gutgeschrieben und kostet diesen Betrag bei der Entnahme,
  einschließlich der Lade- und Entladeverluste bei der jeweiligen Leistung; Netzladung kostet
  bei der Entnahme den Netzpreis beim Laden, auch wenn der Speicher ins Netz entlädt. Steht der
  Speicher wieder beim gleichen Inhalt und stimmen die eingestellten Wirkungsgrade, sind die
  Kosten Bezug minus Einspeisung. **Mit der
  Energiezentrale** sind die Kosten genau die der Bilanz in denselben Stunden: Netto ohne
  Grundpreis. Die Grundgebühr ist in beiden Häusern gleich und fällt heraus. Ein rückwirkend
  eingetragener fester Arbeitspreis gilt für den Netzbezug beider Häuser. Für Stunden, die eine
  frühere Version gebucht hat, ist der Netzbezug des Vergleichshauses dabei angenähert (**≈**).
  War ihr Netzbezug ganz ohne Preis gebucht, gilt der feste Arbeitspreis für beide Häuser; war
  der Preis nur für einen Teil der Stunde bekannt, fehlt sie im Vergleich. Ohne eigenen
  Netzbezug in der Stunde gilt der Preis, mit dem das Vergleichshaus damals gerechnet hat, wenn
  es in ihr alles aus dem Netz bezogen hat; sonst fehlt sie im Vergleich.
- **Auto:** Im Vergleichshaus lädt das Auto ab dem Anstecken mit voller Leistung, bis die
  Energie für das aktuelle Ladeziel geladen ist, mindestens aber so viel wie tatsächlich.
  Maßgeblich sind der SoC beim Anstecken sowie das aktuelle Ladeziel und die Akkugröße; ein
  nach dem Anstecken angelegter oder geänderter Ladeplan wirkt sofort. Abgerechnet wird die
  Sitzung, wenn das Auto abgesteckt wird (mindestens fünf Minuten lang gemeldet), wenn das
  Ladeziel gelöscht wird oder abläuft und wenn der tatsächliche SoC das Ladeziel erreicht. Hat
  das Vergleichsauto bis dahin mehr geladen als das echte, wird der Überschuss aus den letzten
  simulierten Ladestunden dieser Sitzung entfernt, mit Energie und Kosten. Bleibt das Auto
  angesteckt, beginnt eine neue Sitzung beim aktuellen SoC; ohne aktives Ladeziel folgt sie der
  tatsächlich geladenen Energie. Beide Häuser laden dann in jedem Zeitraum dieselbe Energie, auch über
  Mitternacht hinweg. Für diese Stunden wird der virtuelle Akku nicht neu gerechnet; die
  entfernte Energie zählt als Netzbezug. Solange das Auto angesteckt ist und die Simulation mehr
  geladen hat, ist der Vergleich vorläufig und wird so gekennzeichnet. Ein kurz fehlender
  Ladeleistungswert beendet die Sitzung nicht. Ohne bekannten SoC, bekanntes Ziel oder bestätigt
  angestecktes Fahrzeug lädt das Vergleichsauto nur die tatsächlich geladene Energie, dafür
  sofort mit voller Leistung.
- **Aufteilung:** Der Anteil **Auto** ist der Unterschied zwischen den Mehrkosten des sofort
  ladenden Autos im Vergleichshaus und den tatsächlichen Autokosten der Bilanz. Der Rest der
  Gesamtersparnis entfällt auf die **übrigen Verbraucher** (Speichersteuerung, Netzladen,
  Einspeisung). Beide Teile ergeben zusammen immer die Gesamtersparnis. Bei mehreren
  Fahrzeugen hat jedes seinen eigenen Wert. Haus und Wärmepumpe teilen sich die Ersparnis
  der übrigen Verbraucher und deren Vergleichskosten nach ihrem Verbrauch.
- **Prozent:** Der Prozentwert ist die Ersparnis bezogen auf die Kosten ohne Steuerung,
  z. B. 5 %; war die Steuerung teurer, ist er negativ. Liegen die Kosten ohne Steuerung unter
  1 ct oder ist die Ersparnis größer als sie, entfällt er: An sonnigen Tagen gleicht die
  Einspeisung die Kosten fast aus, und ein Anteil an fast null sagt nichts.
- **Gleiche Zeiträume:** Die tatsächlichen Kosten zählen nur für die Stunden, in denen auch das
  Vergleichshaus gerechnet wurde. Zeiten vor dem Update zählen daher nicht. Deckt die
  Vergleichsrechnung eine Stunde nur teilweise ab, etwa die Stunde, in der sie begann, zählt von
  den Kosten dieser Stunde nur der Anteil des in dieser Zeit gemessenen Verbrauchs.
- **Übersicht:** Die Kennzahl **Ersparnis heute** oben in der Übersicht zeigt die Ersparnis
  des laufenden Tages in €, darunter klein, um wie viel Prozent der Tag günstiger oder teurer
  war als ohne Steuerung. Sie ersetzt in der Standardanordnung die frühere Kennzahl
  „Strompreis jetzt“. Diese lässt sich wie Ersparnis, Verbrauch und Kosten für Monat oder
  Jahr unter **Einstellungen → Übersicht** als Kachel hinzufügen.

Die Rechnung beginnt mit der ersten Bilanzierung nach dem Update; frühere Zeiträume haben
keine Ersparnis. Der virtuelle Akku startet leer auf dem Mindest-SoC. Stunden, die eine
frühere Version mit doppelt gezählter Einspeisevergütung gebucht hat, rechnet das Update einmalig
um; die Aufteilung auf Auto und übrige Verbraucher ist dort angenähert (**≈**), ebenso die Kosten
von Stunden, in denen nach dem Abstecken Ladung abgezogen wurde und auch der Speicher lief. Ist die damalige
Vergütung einer Stunde nicht mehr zu ermitteln, gilt die der nächstgelegenen Stunde (**≈**). Die
Ladekosten von Speicherstrom, der vor dem Update ins Netz entladen wurde, rechnet das Update aus den
stündlichen Aufzeichnungen nach: zum Speicherpreis derselben Stunde, wenn auch das Haus Speicherstrom
bezog, sonst aus Herkunft und Kosten der vorherigen Ladungen (**≈**). Geht die Bilanz beim Laden nicht
auf, wird die Ladung nach den Messwerten aufgeteilt: Der mögliche PV-Anteil wird mit dem geschätzten Wert
gutgeschrieben, den seine Entnahme später kostet, der Netzanteil kostet den Netzpreis (**≈**). Ohne
Messwert für eine der Quellen gibt es keine Gutschrift. Beschädigte Stunden bleiben unverändert und
stehen als Anzahl im Log.

Vor der Umrechnung legt das Update neben der Datenbank die Kopie `accounting-before-conversion.sqlite3`
an. Eine ältere Version löscht die umgerechneten Vergleichsstunden und beginnt den Vergleich neu. Für eine
Rückkehr mit den alten Werten Home Assistant stoppen und `accounting.sqlite3` durch die Kopie ersetzen; was
seit dem Update gebucht wurde, fehlt dann. Wer nicht zurückkehren will, kann die Kopie löschen.

Abschnitte mit angenäherten Messwerten kennzeichnet die Anzeige mit **≈**. Was die
Energiezentrale durch Verschieben der Wärmepumpe spart, ist nicht enthalten: Deren
Verbrauch fließt im Vergleichshaus zu denselben Zeiten ein. Akkuverschleiß und eine
Einspeisebegrenzung werden nicht berücksichtigt.

### Realbetrieb und Simulation vergleichen

Unter **Auswertung → Simulation** steht der Realbetrieb neben dem simulierten Haus ohne
Steuerung, für denselben Tag, Monat oder dasselbe Jahr wie in den übrigen Auswertungen:

- **Kennzahlen:** Energiekosten des Realbetriebs (Netto der Bilanz ohne Grundpreis) und der
  Simulation, die Ersparnis in € und % sowie die Autarkie beider Häuser.
- **Vergleichswerte:** Tabelle mit Realbetrieb, Simulation und Differenz (Realbetrieb −
  Simulation) für PV-Erzeugung, Verbrauch, Netzbezug, Einspeisung, Speicher geladen und
  entladen, Autarkie, Eigenverbrauchsquote, Speicher-SoC am Ende des Zeitraums und
  Energiekosten. Getrennt aufgeführt sind die geladene Fahrzeugenergie, der Fahrzeug-SoC am
  Ende des Zeitraums (bei einem Fahrzeug), die Ladekosten des Fahrzeugs und die Energiekosten
  ohne Fahrzeug. Darunter steht, wie viel Energie der virtuelle Akku geliefert hat und was sie
  zum Einspeisetarif einschließlich der Verluste gekostet hat, und ob der Fahrzeugvergleich
  noch vorläufig ist.
- **Diagramme** je Stunde, Tag oder Monat: Energiekosten beider Häuser, die seit Beginn des
  Zeitraums aufgelaufene Ersparnis, Netzbezug und Einspeisung beider Häuser sowie in der
  Tagesansicht der Speicher-SoC am Ende jeder Stunde (sonst die entladene Speicherenergie).
  Hat ein Fahrzeug geladen, zeigt ein weiteres Diagramm die geladene Energie beider Häuser als
  Balken und den Fahrzeug-SoC am Ende jedes Abschnitts als Linien auf einer Prozentachse.
  Zeigen oder Tippen auf einen Abschnitt zeigt seine Werte.

Autarkie ist der Anteil des Verbrauchs, der nicht aus dem Netz kam; Netzladen des echten Akkus
zählt dabei als Netzbezug. Die Eigenverbrauchsquote ist der Anteil der PV-Erzeugung, der nicht
eingespeist wurde. Die Werte des Realbetriebs sind die Messwerte derselben Abschnitte, in denen
die Simulation gerechnet wurde. Alle Werte berechnet das Backend; das Panel zeigt sie nur an.

### Einstellungen zur Bilanzierung

Unter **Einstellungen → Kosten** stehen zur Verfügung (Wirkungsgrade und
Anfangspreis eingeklappt unter **Wirkungsgrade und Anfangspreis**):

| Einstellung | Bedeutung |
| --- | --- |
| Quelle für PV-Kostenansatz | Standard EOS-Einspeisevergütung, zur Laufzeit per REST gelesen; alternativ manuell. |
| PV-Kostenansatz | ct/kWh; im EOS-Modus wird der verwendete Wert angezeigt. Manuelle Vorgabe nur im manuellen Modus. |
| Quelle für Speicherwirkungsgrad | Standard EOS; alternativ manuelle Parameter. Mit EOS-Profilen leistungsabhängig, siehe unten. |
| Lade-/Entladewirkungsgrad | Jeweils Faktor 0,1 bis 1; nur im manuellen Modus. |
| Speicherkapazität | Wh; im manuellen Modus die eigene nutzbare Kapazität eintragen. |
| Grundgebühr Netzbezug | Liste mit „Grundgebühr ab“, Betrag in € brutto und Abrechnung pro Monat oder Tag. Tarifwechsel sind rückwirkend und für die Zukunft möglich; je Kalendertag gilt der letzte Eintrag ab seinem Datum. Ein leerer Beginn übernimmt bestehende Monatswerte ab Aufzeichnungsbeginn. Vor dem ersten datierten Eintrag bzw. bei leerer Liste fällt keine Grundgebühr an. Monatsbetrag × 12 / 365 bzw. Tagesbetrag, ohne Zwischenrundung, ab Aufzeichnungsbeginn bis heute; nur Gesamtbilanz und Netz & Einspeisung. Tarifabschnitte werden getrennt ausgewiesen. Standard 0. |
| Stromtarif / Arbeitspreis | Je Eintrag wahlweise zeitabhängiger Preis (Standard) oder fester Brutto-Arbeitspreis in ct/kWh. Zeitabhängig verwendet den Bezugspreis der jeweiligen Stunde aus dem Sensor „Bezugspreis“, sonst aus einem Plugin, sonst aus EOS; ohne Sensor gilt damit auch ein Tarif mit Preiszonen aus dem EOS-Assistenten. Der Eintrag gilt ab demselben Datum wie die Grundgebühr. Direkter Netzbezug und Netzladung des Speichers verwenden den Festpreis; für diesen Zeitraum ist zur Kostenbewertung kein Preissensor erforderlich. Rückwirkende Änderungen bewerten sowohl den aktuellen netzgeladenen Akkuinhalt als auch bereits entladene Netzanteile in vergangenen Auswertungen nach dem jeweiligen Ladetag und einschließlich der Speicherverluste neu. PV-Anteile und Energiemengen bleiben erhalten. Neue Buchungen speichern die Ladetage mit; bei älteren Stundenbuchungen sind Reihenfolge innerhalb der Stunde und damalige Wirkungsgrade nicht vollständig rekonstruierbar, daher ist deren Neubewertung eine gekennzeichnete Schätzung. Ohne rekonstruierbaren Ladetag wird kein später beginnender Tarif unterstellt; ein Eintrag ohne Beginn deckt auch diese Anteile ab. Die Messhistorie wird nicht überschrieben. Die EOS-Planung hat ihre eigene Tarifkonfiguration in EOS. |
| Anfangsbestand: Preis | Optionaler Preis je gespeicherter kWh bei der ersten Initialisierung. Leer: Schätzung als PV-Ladung zum aktuellen PV-Kostenansatz einschließlich Ladeverlusten. |
| CO₂-Faktor Netzstrom | g CO₂ je kWh Netzstrom für die CO₂-Einsparung, 0 bis 2000; Standard 380 (Größenordnung des deutschen Strommixes der letzten Jahre, bitte anhand aktueller Angaben, etwa des Umweltbundesamts, anpassen). Gilt für alle Stunden ohne Messwert des optionalen Sensors „CO₂-Intensität Netzstrom“. |

**CO₂-Einsparung:** Jede kWh aus eigener PV, direkt oder über den Speicher, ersetzt Netzstrom.
Das Backend bewertet diese Energie stundenweise mit dem Mittelwert des CO₂-Intensitätssensors
dieser Stunde, ohne Messwert mit dem festen Faktor. Aus dem Netz geladene Speicherenergie spart
nichts; die Einspeisung wird nicht angerechnet. Die Kachel nennt die vermiedenen Netz-kWh und
die Grundlage (fester Faktor, gemessen oder anteilig gemessen). Die Einsparung zählt ab dem
Update; ältere, nachträglich aus InfluxDB rekonstruierte Zeiträume enthalten sie nicht.

Bei der Grundgebühr werden auch mehr als fünf Nachkommastellen akzeptiert. Die Tarifanzeige
rundet auf höchstens sechs Nachkommastellen; gespeichert und berechnet wird ohne diese Anzeigerundung.

Aus EOS werden `devices.batteries.<battery_resource>.capacity_wh`, `charging_efficiency`
und `discharging_efficiency` gelesen. Dies verändert keine EOS-Konfiguration. Fehlen diese
Werte, bleibt die Bewertung von Akkuenergie unbekannt, bis EOS bereit ist oder manuelle
Parameter eingestellt sind. Der letzte gültige Parametersatz wird auch über
Neustarts erhalten und bei vorübergehend fehlender EOS-Verbindung als gekennzeichnete
Näherung für diese Auswertung weitergenutzt. Die aktuell verwendeten Parameter
werden im Einstellungsbereich angezeigt.

PV, Netz und Akku werden anteilig auf die gleichzeitig gemessenen Verbraucher,
Speicherladung und Einspeisung verteilt. Eine eindeutige physische Quellenzuordnung
pro Verbraucher ist mit den vorhandenen Zählern nicht möglich. Größere Widersprüche
in der Leistungsbilanz erscheinen als unbekannte Quelle. Die Berechnung setzt die
Leistungen als Werte auf derselben AC-Bilanzgrenze voraus; abweichende DC-Speichermessungen
führen zu zusätzlichen Modellabweichungen.

Unbekannte Herkunft ergänzt die Auswertung nachträglich aus den bekannten
Quellenanteilen davor und danach: Die Anteile von PV, Akku und Netz werden nach
Zeitabstand linear interpoliert und auf den unveränderten unbekannten Verbrauch
verteilt. Die beiden Stützpunkte dürfen höchstens sechs Stunden auseinanderliegen;
ohne beidseitige Grundlage bleibt die Herkunft unbekannt. Bereits bekannte Anteile
werden erhalten. Im kW-Diagramm erfolgt dies vor der Zwei-Minuten-Zusammenfassung
an den vorhandenen Messpunkten; fehlende Messpunkte und Lücken werden nicht ergänzt.
Geschätzte Quellenleistungen tragen im Tooltip **≈**. Die Stützpunkte dürfen auch
vom angrenzenden Tag stammen, soweit der lokale Verlauf sie noch enthält.

Die dauerhafte lokale Bilanz hat nur Stundenaggregate: Dort werden unbekannte
Verbraucheranteile aus den bekannten Anteilen benachbarter Stunden desselben
Verbrauchers geschätzt, bevor die Tages-, Monats- und Jahressummen entstehen.
Auch teilweise bekannte Stunden können mit ihrem bekannten Anteil als Stützpunkt
dienen. Liegt eine Störung innerhalb nur einer Stunde, ist die Ergänzung deshalb
gröber als im Leistungsdiagramm; fehlen Nachbarstunden, bleibt sie offen.
Kosten und Herkunft der Akkuenergie werden anteilig aus diesen Stützpunkten
angenähert; dort fehlende Preise bleiben unbewertet. Die ergänzte Energie und ihre
Kosten sind mit **≈** gekennzeichnet. Dies gilt auch für schon aufgezeichnete lokale
Bilanzdaten. Die gespeicherten Rohaggregate und der laufende Akku-Kostenbestand
werden dabei nicht verändert. Speicherladung und Einspeisung werden nicht auf
diese Weise umverteilt; die Influx-Rekonstruktion bleibt beim oben beschriebenen
Verfahren. Keine dieser Schätzungen fließt in die Gerätesteuerung ein.

Einspeisung und Speicherladung werden je Stunde mitgeschrieben. Die Einspeisung wird
mit dem PV-Kostenansatz (standardmäßig der EOS-Einspeisevergütung) des jeweiligen
Zeitpunkts bewertet; ist er unbekannt, bleibt die Vergütung als unbekannt markiert.
Die Speicherladung wird nach PV und Netz aufgeteilt. Daraus berechnet das Backend
je Zeitraum Autarkie, Eigenverbrauchsquote des PV-Stroms, physischen Netzbezug,
Ø-Netzstrompreis, Ersparnis gegenüber reinem Netzbezug und Netto (Netzbezug + Grundpreis
− Einspeisevergütung, mit Speicherenergie in der Stunde ihrer Entnahme). Die Kosten der
Verbraucher bewerten PV-Strom mit der entgangenen Vergütung; im Netto wird dieser Betrag
wieder herausgerechnet (Zeile „Verrechnung PV und Speicher“), weil die Einspeisevergütung nur
die tatsächliche Einspeisung enthält. Netzgeladene Speicherenergie zählt
dabei nur einmal, nämlich über den Akku-Kostenbestand bei der Entnahme, auch bei Entladung
ins Netz. Autarkie und
Eigenversorgung zählen nur PV-Direktstrom und Speicherstrom, der nicht aus dem Netz
geladen wurde; netzgeladener Speicherstrom ist zeitversetzter Netzstrom. Speicherstrom
ohne erfasste Herkunft (aus der Zeit vor der Herkunftserfassung) zählt weiterhin als
eigene Versorgung. Die Ersparnis bewertet dagegen allen PV- und Speicherstrom, weil
auch günstig geladener Netzstrom gegenüber dem Netzpreis spart. Einspeisung
wird erst ab diesem Update erfasst; ältere Zeiträume zeigen sie nur, soweit sie aus
InfluxDB rekonstruiert werden.

Netzladung erhöht den Akku-Kostenbestand zum jeweiligen Strompreis, PV-Ladung zum
PV-Kostenansatz. Ladeverluste reduzieren die eingelagerte Energie; bei Entladung wird
die für die gelieferte Energie nötige gespeicherte Energie einschließlich Entladeverlusten
ausgebucht. Energie und Kosten werden mit gewichtetem Durchschnitt entnommen.
Der Kostenbestand bleibt über Neustarts erhalten. Ein Messausfall löscht weder
bekannte Kosten noch den zuletzt bewerteten Preis. Der nach einer Lücke gemeldete
SoC begrenzt den Bestand: Minderungen buchen Energie und Kosten proportional aus;
zusätzliche, nicht beobachtete Energie wird zum verfügbaren gewichteten Akkupreis
angenähert. Ist noch kein Akkupreis bekannt, wird der manuelle Anfangspreis oder
der PV-Kostenansatz einschließlich Ladeverlusten verwendet. Auch eine rechnerische
Bestandsunterschreitung bei gemessener Entladung wird mit diesem Preis geschätzt,
statt Strom kostenlos zu behandeln. Es werden keine Grundgebühren
oder Einspeiseerlöse des übrigen Hauses verrechnet. Negative Arbeitspreise sind zulässig.

Mit der Wirkungsgrad-Quelle EOS und einem Speicher mit Batterieprofil gelten
leistungsabhängige Wirkungsgrade. Die Energiezentrale liest dafür aus EOS die
Wirkungsgradkurven des Batterieprofils über der C-Rate (`/v1/profile/battery/<profil>`)
und des Wechselrichters, der dem Speicher in EOS zugeordnet ist, über seiner Auslastung
(`/v1/profile/inverter/<profil>`, AC-Leistung im Verhältnis zur wirksamen Nennleistung).
Die Kostenbilanz bucht Wechselstrommengen; jede Lade- und Entladeleistung wird deshalb
mit Wechselrichter- × Akkuwirkungsgrad bei der gemessenen Leistung verrechnet. Kleine
Leistungen verlieren so mehr Energie als mittlere, wie in der EOS-Planung. Die Kurven
werden wie in EOS ausgewertet: linear oder nächster Stützpunkt, außerhalb des
Bereichs der Randwert. Fehlt das Profil oder die Profil-API, gelten die bisherigen
festen EOS-Werte; fehlt nur der zugeordnete Wechselrichter, gilt die Akkukurve allein.
Ein bekannter Wirkungsgrad in `profile_adjustment` des Speichers oder Wechselrichters wirkt
wie in EOS: Bei Profilen mit `scale_efficiency_curves` skaliert er die Verluste der Kurve
seiner Richtung, sonst ersetzt er sie. Hat das Batterieprofil eine eigene Bezugskapazität
(`efficiency_reference_capacity_wh`), gilt die C-Rate wie in EOS für diese.
Die Einstellungen zeigen den verwendeten Bereich und gegebenenfalls den Grund. Bereits
gebuchte Akkuinhalte behalten ihren damaligen Wirkungsgrad; Preis- und
Bestandsschätzungen ohne Messleistung verwenden die festen EOS-Werte.

Ohne ausdrücklich angegebenen Anfangspreis wird der anfängliche Akkuinhalt als
PV-Ladung geschätzt: gespeicherte kWh geteilt durch den Ladewirkungsgrad, bewertet
zum aktuellen PV-Kostenansatz (standardmäßig EOS-Einspeisevergütung). Bei der
Entladung kommen die Entladeverluste hinzu. Auch der noch unbekannte Rest eines
bisherigen Kostenbestands wird einmalig so bewertet; bekannte Kosten bleiben erhalten.
Fehlt jede Preisgrundlage, wartet diese Schätzung auf einen gültigen Wert. Spätere
Datenlücken verwenden den vorhandenen gewichteten Preis als Näherung. Fehlende
Akku-Leistungswerte können für die Auswertung aus PV-Leistung, Netzleistung und
Gesamtverbrauch abgeleitet werden. Die tatsächliche Gerätesteuerung verwendet
weiterhin ausschließlich ihre eigenen gültigen Messwerte.

Bei nur teilweise bekannten Kosten zeigt die UI die bekannte Teilsumme mit `≈` an;
bei vollständig unbekannten Kosten steht `—`. Unbekannte Energie wird nicht als kostenlos bewertet.
Auch vollständig bewertete, aber interpolierte oder geschätzte Werte tragen `≈`.
Das gilt ebenfalls für den berechneten Preis je kWh. Ein echter Null- oder
Negativtarif bleibt ein gültiger Preis; fehlende Preise werden nicht als 0 angesetzt.
Die Auswertung dient der Orientierung und Prognose und ersetzt keine Stromrechnung.

Der PV-Kostenansatz wird zur Laufzeit aus der **EOS-REST-API** gelesen. Es werden keine
Werte aus einer bereitgestellten Konfigurationssicherung eingebaut. Bei einer konstanten
Einspeisevergütung wird `GET /v1/config` mit dem aktiven `FeedInTariffFixed`-Anbieter
ausgewertet (`feedintariff.feedintarifffixed.feed_in_tariff_amt_kwh`). Die dortigen
€/kWh werden in ct/kWh umgerechnet. Bei zeitabhängigen Fenstern, einer Einspeisegebühr
(`elecfee.elecfeefixed.feedin_amt_kwh` bzw. `feedin_percent_amt`) oder anderen Anbietern
wird `GET /v1/prediction/series?key=feed_in_tariff_wh` verwendet; dessen €/Wh werden mit
100000 in ct/kWh umgerechnet. Tarifintervalle werden einschließlich negativer Werte beachtet.
Ein fehlender Tarif ist nicht gleich 0: Direkte PV-Nutzung und neue PV-Speicherladungen
werden bis zum Vorliegen eines Tarifs mit unbekannten Kosten geführt. Während eines
vorübergehenden Fehlers bleibt ein zuletzt gelesener konstanter Tarif erhalten; zeitabhängige
Tarife werden nur innerhalb ihrer gültigen Intervalle verwendet; eine Lücke in der Preisreihe
gilt als unbekannter Preis und übernimmt nicht den vorherigen, auch wenn EOS sie für den
aktuellen Zeitpunkt meldet. Tarife werden alle fünf
Minuten erneut gelesen, nach Fehlern nach einer Minute.

Die frühere Standardeinstellung 0 wird auf automatische EOS-Übernahme umgestellt;
bereits eingestellte manuelle Werte ungleich 0 bleiben als manuelle Vorgabe erhalten.
Eine bewusste manuelle Vorgabe von 0 ist weiterhin möglich. Änderungen bewerten bereits
gespeicherte Bilanzintervalle und den bisherigen Akku-Kostenbestand nicht rückwirkend neu.
