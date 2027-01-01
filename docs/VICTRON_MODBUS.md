# Victron GX direkt über Modbus TCP

Das Plugin **Victron GX direct Modbus TCP** (`victron_modbus`) verbindet sich lokal
mit dem GX-Gerät. Es benötigt keine zusätzliche Victron-HA-Integration, MQTT-
Verbindung, VRM-Anmeldung oder HA-Sensoren. Bestehende HA-/HACS-Plugins bleiben
unverändert verfügbar. Die synchronen Modbus-Abfragen laufen im HA-Executor.

## Voraussetzungen und Einrichtung

1. GX mit Venus OS, Systemdienst und unterstützten Registern. Auch Versionen
   **vor 3.50** können Messwerte liefern; maßgeblich sind die tatsächlich
   verfügbaren und gültigen ausgewählten Messregister. Für ESS-Steuerung vor
   **3.50** ist zusätzlich die unten beschriebene Legacy-Freigabe erforderlich.
   Am GX unter **Einstellungen → Dienste → Modbus TCP** den Dienst aktivieren.
   Nur im vertrauenswürdigen lokalen Netz verwenden; keine Internetfreigabe.
2. Unter **Inbetriebnahme → Geräte → Gerät hinzufügen → Speicher/Hybrid-Wechselrichter**
   das Plugin wählen. GX-IP/Hostname und Port (Standard 502) eintragen.
   Systemmessungen und ESS verwenden fest **Unit-ID 100**; die einzelnen
   Wechselrichter-/Batterie-Unit-IDs müssen nicht eingegeben werden.
3. **Phasen:** eine oder drei, passend zur gesamten Anlage. Nur vorhandene
   PV-Quellen einschalten: DC-PV ist vorbelegt, AC-PV am Eingang und Ausgang
   werden separat aktiviert. Ohne PV alle drei Quellen abschalten.
   Die Werte sind Leistungen in W, keine täglichen Energiezähler.
4. Kapazität und maximale Lade-/Entladeleistung der gesamten GX-Anlage eintragen.
   Für Netz und optional direkten Hausverbrauch den Eintrag als **Netzquelle**
   markieren. Allgemeine Quellsensoren dürfen leer bleiben; konfigurierte
   allgemeine Sensoren haben Vorrang.
5. Optional: Die Unit-ID des Netzzählers eintragen (Abschnitt **Erweitert**; am GX in der Liste der
   Modbus-TCP-Dienste). Das Plugin liest dann einmal je Minute die gesamte bezogene und
   eingespeiste Energie. Das GX selbst hat unter Unit-ID 100 keine Energiezähler. Eine falsche
   Unit-ID stört die übrigen Messwerte nicht.
6. Zuerst lesend prüfen. **Enable ESS Mode 2 control** bleibt standardmäßig aus.

### Firmware-Erkennung und Diagnose

Das Firmware-Register **834/835 gibt es erst ab Venus OS 3.70**. Ältere
Versionen wie **v3.66** liefern dort häufig zwei reservierte Wörter `0xFFFF`.
Dies bedeutet nicht, dass die Messregister oder der moderne ESS-Sollwert fehlen.
Der reine Messwertabruf benötigt keine bekannte Firmwareversion, sofern die
ausgewählten Messregister gültig antworten. Reservierte Firmwarewörter oder
Modbus-Ausnahmecode 2 für dieses optionale Register sind erlaubt; andere
Kommunikationsfehler und ungültige Versionscodierungen bleiben Fehler.

Die Auswahl hat eine feste Reihenfolge: **gelesene Version → manuelle Angabe →
Standardannahme 3.50–3.69**. Bei fehlender Erkennung kann im Plugin-Feld
**„Venus-OS-Version bei fehlender automatischer Erkennung“** die am GX geprüfte
Version eingetragen werden, beispielsweise **`v3.66`**. Eine tatsächlich gelesene
Version hat immer Vorrang, auch wenn weiterhin eine andere Version konfiguriert
ist. Ohne beide Angaben verwendet das Plugin für Steuerung und Rückgabe den
modernen Sollwert 2716/2717. Es behauptet dabei keine genaue Firmwareversion,
sondern zeigt **`v3.50–v3.69` / Standardannahme** an. Für Anlagen vor 3.50 die
tatsächliche Version manuell angeben und zusätzlich Legacy-Steuerung freigeben.

Die Gerätdiagnose unter Einstellungen zeigt **Venus OS**, die Herkunft der
Version (automatisch/manuell/Standardannahme bzw. noch unbekannt), den Registerstatus und vorhandene
Firmwarewörter in Hexadezimaldarstellung. Im HA-Diagnoseexport stehen diese Werte
unter `devices[].firmware`: `version`, `source`, `detected`, `configured`,
`register_status` und `raw_words`. Hostadressen und Seriennummern bleiben verborgen.
Änderungen der optionalen Firmware-Erkennung werden als `firmware_status` auf
INFO-Ebene protokolliert; echte Fehler und blockierte Steuerung weiter als
Plugin-Fehler mit ihrer jeweiligen Kennung.

Eine GX-Anlage wird einschließlich intern geregelter Batteriemodule nur **einmal**
angelegt. Ebenso PV-Leistung nicht zusätzlich über Geräte erfassen, die das GX
bereits in seine Summe einbezieht. Getrennte GX-Anlagen dürfen eigene Geräte sein;
jede braucht eine passende lokale Netzmessung für ihren ESS-Regelkreis. Die
übergreifende EOS-Planung bleibt eine gemeinsame Speicher-Näherung.

## ESS-Steuerung einschalten

Ab Venus OS **3.50** verwendet die Steuerung den flüchtigen Sollwert 2716/2717.
Er gehört zur ESS-Regelung des GX (Dienst `hub4`), die es nur mit MultiPlus- und
Quattro-Geräten (VE.Bus) gibt. Wechselrichter der **RS-Serie (z. B. Multi RS)**
regeln ESS im Gerät; der GX hat dann keinen `hub4`-Dienst und antwortet auf
2716/2717 mit Modbus-Ausnahme 10. Die Energiezentrale prüft das einmal je
Verbindung vor dem ersten Steuerbefehl. Fehlt der Dienst, sendet sie keinen Befehl,
pausiert die Steuerung und nennt sofort den Grund `ess_service_missing`. Sie prüft
jede Minute erneut, denn nach einem Neustart des GX kann der Dienst noch kommen;
dann läuft die Steuerung von selbst weiter. Nach 30 Minuten schaltet sie sich ab.
Antwortet der GX erst später beim Sollwert mit Ausnahme 10, prüft der nächste
Regelzyklus den Dienst vor weiteren Befehlen. Lesen funktioniert mit der RS-Serie
weiterhin.

Eine Rückgabe ohne ESS-Dienst endet ohne Fehler, wenn am GX keine Grenzen der
Energiezentrale stehen. Sonst setzt das Plugin Lade- und Entladegrenze (2705, 2704)
zurück; die Rückgabe bleibt als unbestätigt sichtbar, bis der Dienst wieder antwortet.
Ob Grenzen gesetzt sind, steht in `held_limits.json` im Datenverzeichnis der
Integration. Die Datei wird vor dem ersten Befehl und nach der bestätigten Rückgabe
geschrieben, nicht in jedem Regelzyklus, und gilt auch nach einem Neustart oder
Stromausfall: Eine offene Rückgabe wird dann nachgeholt, auch bei ausgeschalteter
Steuerung. Ist die Datei nicht lesbar und fehlt der Dienst, schreibt das Plugin nichts
und zeigt die Rückgabe als unbestätigt an; die Grenzen dann am GX selbst prüfen.
Lässt sie sich nicht speichern, läuft die Steuerung mit einem Hinweis weiter.
Eine offene Rückgabe wird auch nachgeholt, wenn die ESS-Steuerung inzwischen in den
Plugin-Optionen ausgeschaltet ist. Dafür müssen Ladestrom und Entladegrenze bei Rückgabe
eingetragen bleiben; fehlt ein Wert, schreibt das Plugin nichts und die Rückgabe bleibt
als unbestätigt sichtbar.

**Nach dem Update von einer älteren Version prüfen:** War die Steuerung mit einem
Wechselrichter der RS-Serie schon einmal eingeschaltet, können am GX noch Grenzen der
Energiezentrale stehen. Ältere Versionen haben das nicht vermerkt, deshalb erscheint kein
Hinweis. Register 2705 (Ladestrom) und 2704 (Entladeleistung) einmal am GX prüfen und bei
Bedarf zurücksetzen.

Für ältere Versionen zusätzlich **„ESS-Steuerung vor Venus OS 3.50 erlauben“**
aktivieren und damit bestätigen, dass **Dynamic ESS am GX ausgeschaltet** ist.
Die Freigabe ist standardmäßig aus; ohne sie bleibt Lesen möglich, Steuerung und
Geräterückgabe werden mit `firmware_legacy_opt_in_required` abgewiesen.

Der ältere Steuerpfad verwendet Register **2700**, mit ganzzahligen Sollwerten
von **−32768 bis 32767 W**. Auch der native Rückgabesollwert muss in diesen Bereich
passen; andernfalls wird die Steuerung vor dem ersten Schreiben abgelehnt
(`legacy_setpoint_range`). Es gibt keine stille Begrenzung oder Rundung auf
das gröber aufgelöste Register 2703. Ausnahme: Der feste Sollwert beim Netzladen wird auf
32767 W begrenzt, siehe [Grenzfälle beim Netzladen](#grenzfälle-beim-netzladen). Geänderte alte Sollwerte werden dauerhaft
gespeichert und können Flash-Schreibzugriffe und VRM-Protokollierung verursachen;
unveränderte Werte werden nicht erneut geschrieben. `legacy_persistent_setpoint`
weist im Backend einmal pro Plugin-Instanz darauf hin. Ein Update auf 3.50 oder
neuer vermeidet diese Legacy-Sollwertschreibzugriffe.

Vorausgesetzt werden eingerichtetes ESS, **aktives DVCC**, funktionierende
Netzmessung und Netzbetrieb. DVCC wird vom Plugin nicht eingeschaltet und kann
über die verwendeten Register nicht unabhängig verifiziert werden. Die Freigabe
bestätigt daher, dass DVCC am GX geprüft wurde. Dynamic ESS und andere Regler für
dieselben Stellwerte abschalten. Das Plugin prüft Dynamic-ESS-Modus 5423 = 0,
ESS/Hub4-Modus 2902 = 1 oder 2 und optimierte BatteryLife-Zustände; es ändert
diese Einstellungen nicht und wechselt nicht in Mode 3. Fehlt Register 5423 auf
einem alten Server nachweislich (Modbus-Ausnahmecode 2), gilt ausschließlich nach
Legacy-Freigabe die manuelle Bestätigung „Dynamic ESS ausgeschaltet“; dies wird
als `legacy_dynamic_ess_manual` protokolliert. Ein aktiver Dynamic-ESS-Modus,
Timeouts, andere Ausnahmecodes oder ein fehlendes Register ab 3.50 verhindern
weiterhin Befehle. Externe Regler müssen auch auf alten Versionen ausgeschaltet sein.

- `max_charge_current`: maximaler systemweiter DVCC-Ladestrom in **A DC**.
- `max_discharge_power`: zulässige Entladeleistung in **W**, in 10-W-Schritten.
- `release_setpoint`: Netzsollwert bei Rückgabe, Standard **50 W Bezug**.
- `release_charge_current`: expliziter nativer Ladestrom bei Rückgabe, ganze A;
  `-1` nur bewusst verwenden, dies hebt die DVCC-Strombegrenzung auf.
- `release_discharge_power`: explizite **endliche** native Entladegrenze bei
  Rückgabe, W in 10-W-Schritten. `-1` wird hier abgelehnt, weil das ältere Register
  2704 den Wert mit Faktor 0,1 nicht eindeutig als -1 W übertragen kann.

Die beiden Rückgabegrenzen müssen vor der Steuerungsfreigabe gesetzt werden.
Sie gelten auch nach Neustarts, ohne gespeicherte frühere Prozesszustände.
Die Freigabe `grid_discharge_supported` erlaubt zusätzlich erzwungene Einspeisung.

Das Plugin liest vor jedem Regelbefehl erneut Messwerte. Ein Abfrageblock darf
höchstens zehn Sekunden dauern. Ungültige Messwerte, unerwartete Firmware,
fehlender Netzbetrieb oder unpassende ESS-Zustände verhindern neue Befehle.
Jeder geänderte Stellwert wird durch Modbus-Rücklesen bestätigt; ein Fehler stoppt
die weiteren Befehle. Venus OS kann einen Schreibzugriff quittieren, bevor der neue Wert
lesbar ist. Das Plugin liest deshalb bis zu einer Sekunde lang alle 100 ms zurück und
akzeptiert nur den angeforderten Wert. Eine gescheiterte Rückgabe bleibt als Fehler sichtbar.
Die Rückgabe benötigt keine Akku-Leistungsmessung, prüft aber weiterhin GX und
ESS/Dynamic ESS, damit fremde Regelmodi nicht überschrieben werden.

### Last am GX

Der Modbus-Dienst des GX bedient oft weitere Programme (z. B. eine HA-Victron-Integration
oder eigene Modbus-Sensoren). Das Plugin hält deshalb **eine** TCP-Verbindung offen,
statt für jede Abfrage eine neue aufzubauen. Schließt der GX eine ruhende Verbindung,
wird die Anfrage einmal über eine neue Verbindung gesendet; nach einem Timeout oder
einer unverständlichen Antwort wird die Verbindung verworfen. Eine Leseanfrage, deren
Antwort nicht rechtzeitig kommt, wird einmal über eine neue Verbindung wiederholt, bevor
der Timeout als Fehler gilt; Schreibbefehle werden nach einem Timeout nicht wiederholt.
Nach der neuen Verbindung prüft das Plugin die GX-Kennung erneut. Ein Lesezyklus braucht
drei Abfragen: Akku, PV (je Quelle) und einen Block mit Verbrauch, Netz und aktivem
AC-Eingang (817–826). Kennung und Firmware werden beim Verbindungsaufbau, nach jedem
Fehler und sonst alle fünf Minuten geprüft, ESS-Modus und Dynamic ESS vor der Steuerung
nach jedem Fehler oder Neuverbinden und sonst einmal pro Minute. Der Netzbetrieb
(826) wird in jedem Regelbefehl frisch geprüft. Lehnt ein GX den Block als unbekannte
Adresse ab, liest das Plugin die Bereiche wieder einzeln.

Der flüchtige Netzsollwert 2716/2717 ab 3.50 vermeidet wiederholte persistente
Writes auf die alten Sollwertregister. Bei einem Kommunikationsausfall gibt es
über beide Steuerpfade **keinen garantierten automatischen Timeout** der Stellwerte.
Die Lade- und Entladegrenzen bleiben am GX stehen, nur der flüchtige Sollwert verfällt
(siehe „Auffrischen des flüchtigen Sollwerts“); Geräte-/BMS-Schutz und eine passende lokale
Ausfallstrategie sind weiter erforderlich.

### Netzsollwert bei gesperrter Entladung

Darf der Speicher nicht entladen (EOS-Vorgabe, Mindestladestand oder Entladeleistung 0) und
bezieht das Haus Strom, schreibt das Plugin den Netzsollwert **0 W**. Die Entladegrenze 0 in
Register 2704 wird vorher geschrieben und bestätigt; sie verhindert das Entladen. Der aktuelle
Bedarf des Hauses eignet sich hier nicht als Sollwert: Der Wechselrichter müsste einen Netzbezug
halten, der ohnehin anliegt, und bliebe dafür in Betrieb, statt einzuschlafen. Bei PV-Überschuss
gilt weiter der berechnete Sollwert. Liefert DC-gekoppelte PV, gilt stattdessen der folgende Abschnitt.

### Gesperrte Entladung mit DC-gekoppelter PV

Register 2704 begrenzt alles, was der Wechselrichter nach AC wandelt, auch DC-PV. Bei einer Grenze von 0
bezöge das Haus Strom aus dem Netz, während die PV nur den Akku lädt. Ab Venus OS 3.50 hält deshalb der
flüchtige Netzsollwert den Akku, solange DC-PV (Register 850) liefert: Hausbedarf abzüglich PV minus
**50 W**, mindestens 0 W. Die Entladegrenze steht dann auf der erlaubten Wechselrichterleistung.

- Darf der Akku nicht laden, etwa weil er voll ist, sind es **100 W**. Die Solarladeregler liefern erst
  mehr, wenn der Akku weniger aufnimmt, als er darf.
- Ist der Akku voll, gilt das auch ohne sichtbare PV: Mit Entladegrenze 0 drosselt der GX die
  Solarladeregler auf 0 W, auch bei eingeschalteter Einspeisung von DC-PV-Überschuss (einmal gemessen mit
  Venus OS 3.90 beta). Nachts gibt der Akku so etwas Energie ab, bis er nicht mehr als voll gilt.
- Am Mindestladestand entfällt der Abzug. Ist dann auch das Laden gesperrt, bleiben gedrosselte
  Solarladeregler gedrosselt.
- Sperrt EOS Laden und Entladen, bevor die PV liefert, und ist der Akku nicht voll, bleibt die
  Entladegrenze 0. Die PV kann dann bei 0 W bleiben, bis eines von beiden wieder erlaubt ist.
- Liefert die DC-PV 10 Minuten lang weniger als 20 W, gelten wieder Entladegrenze 0 und Sollwert 0 W.
  Wolken lösen so keinen Schreibzugriff auf das Register 2704 aus.

Der Sollwert folgt der Last erst mit dem nächsten Regelbefehl. Bei Lastsprüngen entlädt der Akku deshalb
kurz oder lädt kurz aus dem Netz. Ein kleineres `regulation_interval_s` verkürzt das. Fällt Home Assistant
aus, verfällt der Sollwert, und der Akku versorgt das Haus bis zum am GX eingestellten Mindestladestand.
Vor Venus OS 3.50 bleibt es bei der Entladegrenze 0, weil Register 2700 dauerhaft speichert.

### Netzsollwert beim Netzladen

Beim Netzladen schreibt das Plugin den **erlaubten Netzbezug** als festen Sollwert: die
Netzbezugsgrenze `grid_limit_w` oder die niedrigere Lastspitzenschwelle aus dem EOS-Plan, abzüglich
der Leistung gleich startender Haushaltsgeräte. Die Ladeleistung bestimmt allein der Ladestrom in
Register 2705. Der GX misst selbst am Netzanschluss; Änderungen der Hauslast brauchen deshalb keinen
neuen Wert. Würde der Bezug den Sollwert überschreiten, nimmt der GX Ladeleistung zurück. Das ist
kein Sofortschutz: In einem Test mit Venus OS 3.87 dauerte es 13 bis 20 Sekunden.

### Auffrischen des flüchtigen Sollwerts

Ab Venus OS 3.50 schreibt das Plugin den Sollwert in 2716/2717 bei jedem Regelbefehl
erneut, auch wenn er gleich bleibt. Der GX verwirft den flüchtigen Sollwert sonst: Mit Venus OS 3.87
verfiel er in einer Messung jedes Mal 300 Sekunden nach dem letzten Schreiben, das Register liefert dann 0.
Dann gilt der dauerhaft gespeicherte Sollwert aus Register 2700. Das betrifft auch den Sollwert 0 W: Er ist
ein eigener Wert und verfällt ebenso, am Register ist das aber nicht zu erkennen. Steht in 2700 noch ein hoher
Wert, könnte der Akku sonst ungewollt aus dem Netz laden. 2716/2717 sind flüchtig, der Flash-Speicher wird
durch das Wiederholen nicht belastet. Register 2700 wird nicht wiederholt.

### Grenzfälle beim Netzladen

Vor Venus OS 3.50 fasst Register 2700 höchstens 32767 W; ein höherer erlaubter Bezug wird darauf
begrenzt. Kann der Akku nicht laden (voll, oder die Leistung reicht nicht für 1 A), bleibt der Sollwert
bei Netzbezug des Hauses 0 W; mit DC-gekoppelter PV gilt der Abschnitt zur gesperrten Entladung. In
einer Speichergruppe gilt weiter der berechnete Sollwert, denn mehrere Speicher mit demselben Ziel würden
gegeneinander regeln.

Bei DC-gekoppelter PV gilt der Ladestrom in 2705 über DVCC auch für die Solarladeregler. Liefert die
PV beim Netzladen mehr, als der Akku laden darf, könnte der GX die Solarladeregler drosseln, und das Haus
bezöge Strom aus dem Netz. Deckt die DC-PV mindestens 90 % der erlaubten Ladeleistung, gilt ab Venus OS
3.50 deshalb nicht der feste, sondern der berechnete Sollwert minus 100 W (höchstens die erlaubte
Ladeleistung), mindestens 0 W und höchstens der erlaubte Netzbezug. Die Entladegrenze steht dabei auf der
erlaubten Wechselrichterleistung. Das bleibt so, bis die PV 10 Minuten lang darunter liegt oder
die erlaubte Ladeleistung über die zuletzt dafür ausreichende PV-Leistung steigt. In einer Speichergruppe ändert
sich nichts. Ist am GX die Einspeisung von DC-PV-Überschuss eingeschaltet, begrenzt
DVCC die Solarladeregler nach dem Quelltext von Venus OS nicht. Dieser Fall ist an einer Anlage
mit DC-PV noch nicht gemessen.

Bei jedem Befehl senkt das Plugin zuerst Grenzen, schreibt dann den Sollwert und erhöht Grenzen
zuletzt. Bricht ein Befehl dazwischen ab, trifft so nie der hohe Sollwert des Netzladens auf eine
gerade erhöhte Ladegrenze.

## Messungen, Register und Grenzen

| Funktion | Register (Unit-ID 100, direkte Adressen) | Format |
| --- | --- | --- |
| GX-Identität / Firmware | 800–805 / 834–835 | MAC-Seriennummer / 32-Bit-Version, BCD-Haupt-/Nebenversion im hohen Wort, Revision im niedrigen Wort |
| Akkuspannung / DC-Leistung / SoC | 840 / 842 / 843 | 0,1 V / signed W, positiv Laden / % |
| DC-PV | 850 | W |
| AC-PV Ausgang / Eingang | 808–810 / 811–813 | W je konfigurierter Phase |
| Gesamter AC-Verbrauch | 817–819 | W je konfigurierter Phase, einschließlich Auto/Wärmepumpe |
| Netzleistung | 820–822 | signed W je Phase, positiv Bezug |
| Bezogene / eingespeiste Energie (optional) | 2634–2635 / 2636–2637 unter der **Unit-ID des Netzzählers** | 0,01 kWh, höchstes Wort zuerst |
| Aktiver Eingang | 826 | 1 = Netz, vor Steuerbefehlen erforderlich |
| Entladegrenze / DVCC-Ladestrom | 2704 / 2705 | W = signed Register × 10 / ganze A |
| Flüchtiger Netzsollwert | 2716–2717 | signed 32-Bit W, höchstes Wort zuerst |
| Älterer Netzsollwert, vor 3.50 mit Legacy-Freigabe | 2700 | signed 16-Bit W, persistent |

Die Register 2704 und 2705 schreibt das Plugin nur, wenn sich der Wert ändert. Der Ladestrom
folgt der Leistung aus dem Plan und kleineren Werten sofort; steigt er nur, weil die
Batteriespannung sinkt, erst ab 2 A oder 5 %. Eine Spannung an einer Rundungsgrenze löst so
nicht in jedem Zyklus einen Schreibzugriff aus. Das GX speichert beide Werte dauerhaft: Nach
Victrons Quelltext gehören sie wie 2700 zu den Einstellungen (`com.victronenergy.settings`), deren
Datei nach jeder Wertänderung neu geschrieben wird.

Die verwendeten Leistungs-Messregister sind 16 Bit: Akkuleistung und Netzleistung
je Phase müssen strikt zwischen −32768 und 32766 W liegen; PV/Verbrauch je Phase
unter 65534 W. Auch die vom GX verwendete obere Sättigungsgrenze max−1 wird
als ungültig zurückgewiesen. Für größere Anlagen
oder weitere Quellen (z. B. Generator-PV) zunächst die HA-/MQTT-Anbindung verwenden.
Das Plugin fällt bei fehlenden Registern nicht auf erfundene Nullwerte zurück.
Venus kann allerdings selbst fehlende D-Bus-Werte als 0 bereitstellen; Modbus
liefert dazu keinen Messzeitstempel oder vollständigen Qualitätsstatus. Ein
erfolgreicher Read beweist deshalb nicht die Aktualität jedes internen Sensors.

Liest das Plugin Netzleistung und System-AC-Verbrauch, ergibt sich die AC-seitige
Lade- bzw. Entladeleistung aus der AC-Bilanz des GX: PV + Netz − Verbrauch. So
gehen die tatsächlichen Wandlungsverluste nicht in den Hausverbrauch ein. Weicht
dieser Wert um mehr als 500 W bzw. 25 % von der Näherung über die Wirkungsgrade ab,
etwa weil eine PV-Quelle nicht gelesen wird, gilt die Näherung. Für die Steuerung
gilt immer die Näherung. Ohne Verbrauchswerte wird die DC-Akkuleistung mit
`charge_efficiency` und `discharge_efficiency` (Standard je 0,95) auf AC angenähert. A-Ladebudgets werden mit aktueller Spannung umgerechnet
und abgerundet. DVCC begrenzt auch Solarladung. DC-PV, Verbraucher im DC-System und
wechselnde Verluste begrenzen die Genauigkeit der AC-Näherung. BMS, BatteryLife und
Geräte begrenzen weiterhin die real erreichbare Leistung; bestätigte Registerwerte
garantieren keine tatsächlich erreichte Lade-/Entladeleistung.

Verhalten, Fehler und Rückgaben sind gegen einen lokalen Modbus-TCP-Testserver
getestet. Ein Praxistest an einem Victron-GX-System mit ESS-Steuerung läuft stabil
([#33](https://github.com/Akkudoktor-EOS/EOS-Energiezentrale/issues/33)); andere
GX-Geräte, Firmwarestände und Anlagen können abweichen.

Quellen: [GX Modbus-Handbuch](https://www.victronenergy.com/live/ccgx:modbustcp_faq),
[ESS Mode 2/3](https://www.victronenergy.com/live/ess:ess_mode_2_and_3),
[Registerliste 3.81](https://www.victronenergy.com/upload/documents/CCGX-Modbus-TCP-register-list-3.81.xlsx),
[Victron-Serverimplementierung](https://github.com/victronenergy/dbus_modbustcp).

## Fehlersuche bei „Messwerte unvollständig“

Bei drei Phasen mit einem Fronius Symo am **AC-Ausgang** des MultiPlus-II:
`phases = 3`, `ac_pv_output_enabled = true`, `ac_pv_input_enabled = false`.
Ohne zusätzliche DC-Solarladeregler auch `dc_pv_enabled = false` setzen.
Die vorbelegte DC-PV-Quelle passt nicht zu einer ausschließlich AC-gekoppelten
PV-Anlage. Bei weiteren tatsächlich vorhandenen PV-Quellen diese zusätzlich
aktivieren. Das Plugin errät die Topologie nicht.

Ab Version 0.17.3 enthalten die heruntergeladenen HA-Diagnosedaten unter
`devices` die Geräte in konfigurierter Reihenfolge (Nummer statt privatem Namen),
Plugin, Verfügbarkeit und Lesefehlerklasse. Bei Victron enthält `configuration`
Phasenzahl, ausgewählte Messquellen und Steuerungsfreigabe. `failure` nennt den
Leseabschnitt, Unit-ID, Registeradresse, Anzahl und gegebenenfalls den numerischen
Modbus-Ausnahmecode. Nach erfolgreichem Lesen wird der Fehler gelöscht. Host,
Port, Seriennummer, Kapazität, Messwerte und rohe Fehlermeldungen fehlen bewusst.

- `identity` / 800: Verbindung, aktivierten Modbus-TCP-Dienst und Systemdienst
  auf Unit-ID 100 prüfen.
- `firmware` / 834–835: Firmwarefeld konnte nicht gelesen werden; Verbindung und
  Registerverfügbarkeit prüfen. Reservierte oder ausdrücklich nicht unterstützte
  Firmware-Register verhindern keine Messung. `firmware_invalid`: ungültige
  Versionscodierung. Fehlt nur die Versionsangabe, gilt die manuelle Angabe oder
  die Standardannahme 3.50–3.69.
  `firmware_legacy_opt_in_required`: Legacy-Freigabe für Steuerung vor 3.50 fehlt.
- `release_limits_missing`: Wert für die Rückgabe fehlt in den Plugin-Optionen (`parameter` nennt das Feld).
- `legacy_setpoint_range` / 2700: Sollwert oder nativer Rückgabesollwert liegt
  außerhalb von −32768 bis 32767 W; kein Schreibzugriff erfolgt.
- `battery` / 840–843: Akkuspannung, Leistung und SoC am GX prüfen.
- `dc_pv` / 850, `ac_pv_input` / 811–813, `ac_pv_output` / 808–810:
  eingeschaltete Quellen mit der tatsächlichen Installation abgleichen.
- `grid` / 820–822 oder `consumption` / 817–819: Phasenauswahl und die am GX
  verfügbaren Netz-/Verbrauchsmessungen prüfen.
- `snapshot_timeout`: Der gesamte Lesevorgang dauerte länger als zehn Sekunden.

Code 2 bedeutet eine ungültige Registeradresse, Code 10 einen nicht verfügbaren
Gateway-Pfad und Code 11 ein nicht gefundenes Zielgerät. `reason` nennt die Ursache
ohne Messwerte: `rejected` (Ausnahmeantwort mit Code), `not_acknowledged` (falsche
Schreibquittung), `readback_mismatch` (GX meldet auch nach einer Sekunde einen anderen
Wert, z. B. weil es den Wert selbst begrenzt), `invalid_response` oder
`connection_closed`. Den letzten Fehler am
GX unter **Einstellungen → Dienste → Modbus TCP** ergänzend prüfen.
Ein fehlgeschlagener ausgewählter Messkanal verwirft weiterhin den gesamten
Gerätesnapshot; fehlende Werte werden nicht als null oder als alte Messung genutzt.
`AC —` ist bei diesem Plugin auch im Erfolgsfall möglich: Es liefert keine
separate Wechselrichter-AC-Leistung (`inverter_ac`).

Vier Steuerfunktionen mit „Nein“ sind bei ausgeschaltetem `control_enabled`
erwartet. Das Einschalten der ESS-Steuerung repariert keine fehlenden Messungen.
`vehicle_limits` betrifft die Übernahme der Fahrzeug-Ladegrenzen durch EOS;
dieser Fehler ist getrennt von der Victron-Leseverbindung zu untersuchen.

## English setup

Firmware register 834/835 was only added in Venus OS 3.70. Earlier versions such
as v3.66 may return reserved words `0xFFFF/0xFFFF`. This does not imply missing
measurement or ESS setpoint registers. Reserved words and an explicit illegal
register response (code 2) allow telemetry without a known version. Transport
failures, other exception codes and malformed version data still fail.
Selection order is **detected version → configured version → assumed default
3.50–3.69**. The optional **Venus OS version if automatic detection is unavailable**
field can supply an actual checked version, e.g. `v3.66`. A detected version always
takes precedence, even if another version remains configured. Without either
value, control and release use modern registers 2716/2717. Diagnostics explicitly
show `v3.50–v3.69` with source `assumed`, rather than claiming an exact version.
For firmware before 3.50, configure its actual version and enable legacy control.

Settings display the effective version, its source, register status and raw
firmware words. Downloaded HA diagnostics expose `devices[].firmware` with
`version`, `source`, `detected`, `configured`, `register_status` and `raw_words`.
Firmware discovery changes use INFO log code `firmware_status`; actual failures
and blocked control still generate plugin error incidents. Network locations
and serial numbers are not included.

Enable Modbus TCP on a GX running Venus OS. Versions before 3.50 can supply
telemetry when all selected system registers are available and valid; missing
or invalid registers still reject the snapshot. Add **Victron GX direct
Modbus TCP** as one storage device in EOS; configure its host/port, one or three
phases and only the installed DC/AC PV sources. System/ESS Unit-ID is fixed at 100.
No HA sensor entities or other Victron integration are required. Mark the device
as the common grid source to expose grid/consumption. General sensors take priority.
Do not count a GX installation or its PV sources twice.
Optionally enter the unit ID of the grid meter (listed on the GX under the Modbus TCP services): the plugin
then reads imported and exported energy (registers 2634/2636) once a minute.

Read-only is the default. Control requires optimized ESS Mode 2, DVCC enabled,
grid-connected operation, working grid measurements and Dynamic ESS disabled.
Control and release before Venus OS 3.50 require the additional legacy-control
opt-in, which confirms that Dynamic ESS is disabled on the GX. Without it,
operations fail with `firmware_legacy_opt_in_required`; telemetry remains available.
Legacy control uses persistent register 2700 in whole watts (−32768 to 32767).
The target and native return value are checked before changing any limits;
overflow fails with `legacy_setpoint_range`, without clamping, wrapping or
coarse rounding through register 2703. Exception: the fixed setpoint while charging from
the grid is limited to 32767 W, see below. Unchanged values are not rewritten.
Changed legacy setpoints can cause flash writes and VRM logging; the backend
logs `legacy_persistent_setpoint` once per plugin instance. Venus OS 3.50 and
newer continue to use volatile 32-bit registers 2716/2717. They belong to the GX
ESS service (`hub4`), which exists only with MultiPlus and Quattro (VE.Bus)
units. Inverter/chargers of the **RS series (e.g. Multi RS)** run ESS in the
device; the GX then has no `hub4` service and answers 2716/2717 with Modbus
exception 10. The Energiezentrale checks this once per connection before the
first control command. Without the service it sends no command, pauses control and
names the reason `ess_service_missing` at once. It checks again every minute,
because the service may still start after a restart of the GX; control then resumes
on its own. After 30 minutes control switches off. If the GX answers the setpoint
with exception 10 only later, the next control cycle checks the service before any
further command. Reading still works with the RS series.
A release without the ESS service ends without an error if the GX holds no limits of
the Energiezentrale. Otherwise the plugin restores the charge and discharge limits
(2705, 2704), and the release stays visible as unconfirmed until the service answers
again. Whether limits are set is kept in `held_limits.json` in the data directory of
the integration. The file is written before the first command and after a confirmed
release, not in every control cycle, and survives a restart or power cut: an open
release is then completed, even with control switched off. If the file cannot be read
and the service is missing, the plugin writes nothing and shows the release as
unconfirmed; check the limits on the GX yourself then. If it cannot be stored, control
keeps running with a notice.
An open release is also completed if ESS control has been disabled in the plugin options
since. The charge current and discharge limit on release must stay filled in for this; if
one is missing, the plugin writes nothing and the release stays visible as unconfirmed.

**Check after updating from an older version:** if control was ever switched on with an
RS series inverter, limits of the Energiezentrale may still be set on the GX. Older
versions did not record this, so no notice appears. Check registers 2705 (charge current)
and 2704 (discharge power) on the GX once and reset them if needed.

Only an explicit illegal-register response (code 2) for Dynamic ESS register
5423 on older firmware may use the legacy opt-in's manual confirmation instead;
the backend logs `legacy_dynamic_ess_manual`. Active Dynamic ESS, transport
failures, other exception codes and missing registers on modern firmware still
block control. Other controllers must be disabled on legacy systems as well.
DVCC enablement cannot be independently verified through these registers; check
it on the GX before enabling control. Other controllers must not write the same
settings. No ESS mode or protection settings are changed.

Configure maximum charge current (A DC), inverter power (W, multiples of 10), and
explicit native release values. Release grid setpoint defaults to 50 W import.
Release charge current permits -1 (unlimited); release inverter power must be
finite and nonnegative because legacy register 2704 has a 0.1 scale factor.
Restore values work after restart. Forced export needs separate opt-in. Writes
require readback confirmation. Snapshot duration is bounded to 10 seconds; failed
reads, invalid values or wrong operating modes prevent new commands.

While discharging is blocked (EOS command, minimum SoC or zero discharge power) and the
house imports, the plugin writes a grid setpoint of 0 W. The discharge limit of 0 in
register 2704 is written and confirmed first and prevents discharging. With the current
demand of the house as setpoint, the inverter would have to hold a grid import that is
there anyway, and would keep running instead of going to sleep. PV surplus still uses
the calculated setpoint.

With DC-coupled PV this differs, because register 2704 limits everything the inverter converts
to AC, including DC PV: with a limit of 0 the house would import while the PV only charges the
battery. From Venus OS 3.50 on, the volatile grid setpoint therefore holds the battery while DC PV
(register 850) delivers: house demand less PV minus **50 W**, at least 0 W. The discharge limit is
then the permitted inverter power. If the battery may not charge, for example because it is full,
the margin is **100 W**, as the solar chargers only deliver more when the battery takes less than it
may. A full battery is held this way even without visible PV: with a discharge limit of 0 the GX
throttles the solar chargers to 0 W, also with feed-in of DC PV excess enabled (measured once with
Venus OS 3.90 beta). At night the battery thus gives off some energy until it no longer counts as
full. At the minimum SoC there is no margin; if charging is blocked as well, throttled solar chargers
stay throttled. If EOS blocks charging and discharging before the PV delivers and the battery is not
full, the limit stays at 0, and the PV can stay at 0 W until one of them is permitted again. After
10 minutes with less than 20 W of DC PV, a limit of 0 and a setpoint of 0 W apply again, so
clouds cause no write to register 2704. The setpoint follows the load with the next
control command; on load steps the battery briefly discharges or charges from the grid. A smaller `regulation_interval_s` shortens that. If Home Assistant fails,
the setpoint expires and the battery supplies the house down to the minimum SoC set on the GX.
Before Venus OS 3.50 the limit stays at 0, because register 2700 is persistent.

While charging from the grid, the plugin writes the **permitted import** as a fixed setpoint:
the import limit `grid_limit_w` or the lower peak shaving threshold of the EOS plan, less the
power of household appliances about to start. The charge current in register 2705 alone decides
on the charging power. The GX measures the grid connection itself, so changes of the house load
need no new value. If the import would exceed the setpoint, the GX lowers the charge. This is
not an instant protection: in a test with Venus OS 3.87 it took 13 to 20 seconds. From Venus OS
3.50 on, the setpoint is written to 2716/2717 again with every control command, even if
unchanged. Otherwise the GX drops it: in a measurement with Venus OS 3.87 it expired 300 seconds after
the last write every time, and the register then reads 0. The setpoint stored in register 2700 applies
then. This includes a setpoint of 0 W: it is a value of its own and expires as well, but the register
does not show it. With a high value left in 2700 the battery could otherwise charge from the grid
unintentionally. 2716/2717 are volatile, so repeating the value does not wear the flash. The persistent
register 2700 is not repeated. Before Venus
OS 3.50 register 2700 holds at most 32767 W; a higher permitted import is limited to that. If the
battery cannot charge (full, or too little power for 1 A), the setpoint stays at 0 W while the
house imports; with DC-coupled PV the margins for blocked discharging above apply. In a storage group
the calculated setpoint still applies, as several storages with the same target would work against each
other. Every command lowers limits first, then writes the
setpoint and raises limits last, so an interrupted command never leaves the high setpoint of a
grid charge together with a charge limit that was just raised.

With DC-coupled PV, the charge current in 2705 also applies to the solar chargers through DVCC. If
the PV delivers more than the battery may charge while charging from the grid, the GX could throttle
the solar chargers and the house would import from the grid. When DC PV covers at least 90 % of the
permitted charge, the calculated setpoint minus 100 W (at most the permitted charge) therefore replaces
the fixed one from Venus OS 3.50 on, at least 0 W and at most the permitted import, and the discharge
limit is the permitted inverter power. This lasts until the PV has been below that for 10 minutes
or the permitted charge rises above the PV power that last covered it.
Storage groups are unchanged. With feed-in of DC PV excess enabled on the GX, DVCC does not limit the solar chargers
according to the Venus OS source. This case has not been measured on an installation with DC PV yet.

Telemetry uses 16-bit registers: battery/grid power per phase must be strictly
inside −32768…32766 W, PV/consumption below 65534 W per phase. Endpoints, including
the GX's max−1 saturation value, are rejected.
The plugin keeps one TCP connection to the GX instead of opening one per request; an
idle connection closed by the GX is reopened once, a timeout or broken response drops
it. A read cycle needs three requests (battery, PV per source and one block of
consumption, grid and active AC input, 817–826). Identity and firmware are confirmed
on connect, after any failure and otherwise every five minutes; ESS mode and Dynamic
ESS before control after any failure or reconnect and otherwise once per minute. The
grid input (826) is checked fresh for every command. A GX rejecting the block as an
unknown address is read range by range again.
Larger systems should use the HA/MQTT plugins. Missing requests are errors, but
Venus may itself return 0 for missing internal data: Modbus has no full freshness
or quality information. With grid and system AC consumption read, the AC-side battery
power for reading is PV + grid − consumption, so actual conversion losses do not count as
house consumption; beyond 500 W / 25 % from the efficiency estimate (e.g. an unread PV
source) the estimate stays. Control always uses the estimate. Otherwise efficiencies
(default 0.95) approximate DC/AC conversion.
DVCC also limits solar charging; BMS and hardware can constrain achieved power.
Communication loss does not guarantee automatic expiry of the settings: only the volatile
setpoint expires, the charge and discharge limits remain. Retain
device-side protections and a suitable local failure strategy. Tests use a local
protocol emulator; a field test on a Victron GX system with ESS control runs stably
([#33](https://github.com/Akkudoktor-EOS/EOS-Energiezentrale/issues/33)); other
GX devices, firmware versions and installations may differ.

### Troubleshooting incomplete measurements

For a three-phase MultiPlus-II installation with a Fronius Symo on **AC out**,
select three phases and enable AC-output PV. Disable AC-input PV unless installed;
disable the default DC-PV source if there are no DC solar chargers. Enable any
additional sources only when physically present.

Since 0.17.3, downloaded HA diagnostics include `devices` in configuration order,
using a number instead of the private device name. They report the plugin,
availability and read error type. Victron also reports phase/source/control
selection under `configuration` and the failed stage, unit, register range and
optional numeric Modbus exception code under `failure`. A successful read clears
the error. Hosts, ports, serials, capacities, measurements and raw errors are
excluded. Stages identify identity (800), firmware (834–835), battery (840–843), DC PV
(850), AC-input PV (811–813), AC-output PV (808–810), grid (820–822), consumption
(817–819), or a snapshot exceeding ten seconds (`snapshot_timeout`).
The full 32-bit firmware field is read with BCD major/minor in the high word and
revision in the low word. Invalid firmware encoding is reported as
`firmware_invalid`, separately from transport errors and unsupported control.

Check the GX's last Modbus TCP error as well: code 2 means an illegal register
address, 10 an unavailable gateway path and 11 an unknown target device. `reason`
states the cause without values: `rejected`, `not_acknowledged`, `readback_mismatch`
(the GX still reports another value after one second, e.g. because it limits the value),
`invalid_response` or `connection_closed`. Writes are read back every 100 ms for up to
one second, because Venus OS may acknowledge a write before the value is readable. Any failed
selected channel still invalidates the device snapshot; missing data is never
replaced with zero or a cached reading. `AC —` can appear even on successful
reads because this plugin does not provide separate `inverter_ac` power.
Control capabilities set to “No” are expected in read-only mode; enabling control
does not repair telemetry. `vehicle_limits` concerns EOS vehicle charging limits
and must be investigated separately.
