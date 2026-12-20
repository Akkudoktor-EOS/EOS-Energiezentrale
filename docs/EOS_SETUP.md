# EOS-Einrichtungsassistent

Unter **Einstellungen → EOS-Assistent** lässt sich Akkudoktor EOS für die
Energiezentrale einrichten oder nach Hardwareänderungen abgleichen. Der Assistent
nutzt die EOS-Konfigurations-API und benötigt keinen Besuch der EOS-Oberfläche.
Er steht wie das übrige Panel nur Home-Assistant-Administratoren zur Verfügung.

![EOS-Einrichtungsassistent mit Standortübernahme und Schrittfolge](screenshots/wizard.jpg)

## Voraussetzungen

- EOS ist installiert, gestartet und über die in der Integration hinterlegte
  API-Adresse erreichbar. Die Installation des EOS-Servers übernimmt der Assistent
  nicht.
- Die EOS-Version bietet `/v1/config`, `/v1/config/file`, OpenAPI sowie die
  Batterie-/Wechselrichter-Profil-API. Der Assistent prüft die schreibbaren Felder
  gegen das Schema der verbundenen Instanz und bricht bei fehlender Unterstützung ab.
- Speicher, Wechselrichter und Fahrzeuge zuerst in der Home-Assistant-Konfiguration
  der Energiezentrale hinzufügen. Die dort zugeordneten EOS-Kennungen, bekannten
  Kapazitäten, Leistungsgrenzen und Speicher-SoC-Grenzen werden übernommen. So
  stimmen die spätere Messwertübertragung und Gerätesteuerung mit EOS überein.

## Ablauf

1. Die Gerätesteuerung über **Steuerung zurückgeben** beenden. Unbestätigte
   Gerätefreigaben zuerst beheben. Danach die bestehende Konfiguration laden.
2. **Standort:** Koordinaten prüfen, den Home-Assistant-Anlagenstandort übernehmen
   oder vor Ort den Smartphone-Standort verwenden. Die Anlagenzeitzone prüfen.
3. **PV & Wetter:** pro Ausrichtung eine PV-Fläche mit kWp, Neigung, Ausrichtung,
   AC-Leistung und Verlusten anlegen. Norden entspricht 0°, Osten 90°, Süden 180°,
   Westen 270°. Ohne PV keine Fläche anlegen und die leere Einstellung beibehalten.
   Der Wetteranbieter ist die Quelle, aus der EOS selbst Wetterdaten abruft
   (z. B. `ClearOutside`, `BrightSky` oder `OpenMeteo`, je nach EOS-Version).
   Eine Home-Assistant-Wetterentität wie `weather.forecast_home` wird nicht hier,
   sondern optional unter **Quellsensoren** gewählt und nur für die Anzeige genutzt.
   „Beibehalten“ erscheint nur, wenn EOS bereits einen Anbieter verwendet.
4. **Speicher & Fahrzeuge:** Gerätezuordnungen und Profile prüfen. Bekannte
   Hardwaregrenzen sind übernommen und werden in der HA-Konfiguration geändert.
   Fehlt die Speicherkapazität, kann sie für EOS angegeben werden. Die
   Wechselrichter-Nennleistung und dessen Zuordnung prüfen. Weitere, nicht von der
   Energiezentrale verwaltete EOS-Geräte werden nicht entfernt.
5. **Tarif & Verbrauch:** einen Festpreis oder einen verfügbaren dynamischen
   Anbieter wählen. Dynamische Preise verwenden einen Netto-Aufschlag und eine
   prozentuale Steuer. Ein fester Netzpreis wird brutto eingegeben und erhält keine
   zusätzlichen Bezugsaufschläge. Für Tarife mit Tageszeiten (z. B. Octopus Go mit
   günstigem Nachtstrom) bis zu 12 Preiszonen anlegen: Jede Zone gilt ab ihrer Uhrzeit
   bis zur nächsten, die letzte über Mitternacht bis zur ersten, an jedem Tag. Für
   Octopus Go also eine Zone ab 00:30 mit dem Nachtpreis und eine ab 05:30 mit dem
   Tagespreis. EOS erhält daraus Zeitfenster, die nicht über Mitternacht laufen; ein
   vorhandener Tarif aus solchen Zeitfenstern wird beim Laden wieder als Zonen
   angezeigt; ohne zusätzliche Aufschläge ist `ElecPriceFixed` dann vorausgewählt.
   Tarife mit Wochentagen, Monaten oder Datumsangaben kann der Assistent
   nicht abbilden; dafür „Beibehalten“ wählen. Einspeisevergütung und Jahresverbrauch ohne
   separat optimierte Fahrzeugladung ergänzen. Bestehende andere Anbieter können
   einschließlich ihrer Zugangsdaten beibehalten werden. Neu auswählbar sind
   Anbieter ohne zusätzliche Zugangsdaten: Akkudoktor/Forecast.Solar für PV sowie
   Energy-Charts, Akkudoktor und SMARD für Netzpreise.
6. **Wärmepumpe** (ab EOS 0.4.0rc4): siehe [Wärmepumpe einplanen](#wärmepumpe-einplanen).
   Ältere EOS-Versionen planen keine Wärmepumpen; der Schritt zeigt dann nur einen
   Hinweis und schreibt nichts.
7. **Planung:** Planungshorizont, Prognosezeitraum und Neuberechnungsintervall
   prüfen. Der Prognosezeitraum muss auch einen bereits konfigurierten
   Nachlauf (`tail_horizon_hours`) abdecken. Bis EOS 0.4.0rc3 schreibt der
   Assistent den Planungshorizont in die GENETIC-Einstellungen
   (`optimization.genetic.horizon_hours`, Algorithmus GENETIC); ab EOS 0.4.0rc4
   (Optimierer OHMRAKEL42) in `optimization.horizon_hours`. Welche Form gilt,
   erkennt er an den Feldern, die EOS anbietet. Die Energiezentrale übernimmt
   Messwertübertragung und Gerätesteuerung; EOS-Geräteadapter werden daher
   abgeschaltet.
8. **Prüfen & übertragen:** Änderungen vergleichen, bestätigen und in EOS
   übernehmen. EOS muss die Werte, wirksamen Profilgrenzen und die dauerhafte
   Speicherung bestätigen. Die Vorschau gilt zehn Minuten und wird bei geänderten
   betroffenen EOS-Werten oder einer anderen Hardwarezuordnung zurückgewiesen.

Der Assistent verändert gezielt seine Konfigurationsfelder. Er überträgt weder die
vollständige gelesene Konfiguration noch maskierte Zugangsdaten zurück an EOS.
Die Tarifhistorie der **Kostenbilanz** bleibt separat unter **Kosten** konfiguriert.
Ohne separaten Strompreis-Sensor oder Plugin-Preis liest die Energiezentrale den
aktuellen Bezugspreis automatisch aus den EOS-Preisprognosen einschließlich der
dort konfigurierten Aufschläge. Die Anzeige, Messhistorie und Kostenbilanz nutzen
diesen gemeinsamen Wert; ein fertiger Optimierungsplan ist dafür nicht nötig.
Solange EOS noch keine aktuellen Preisdaten bereitstellt, bleibt der Preis
unbekannt und ein Verfügbarkeitshinweis sichtbar. In der Quellendiagnose steht
dafür **EOS: Akkudoktor EOS**.

Nach dem Übertragen werden aktuelle Gerätewerte erneut an EOS gesendet. Neue
Fahrzeuge starten in EOS ohne Ladefreigabe, bis die normale Synchronisierung der
Energiezentrale ihren Zustand bestätigt. Prognosen und ein neuer Plan können einige
Minuten benötigen. Die Steuerung bleibt aus und wird anschließend selbst
freigegeben. Pläne, die vor der Konfigurationsänderung erzeugt wurden, werden auch
nach einem HA-Neustart nicht verwendet.

## Wärmepumpe einplanen

EOS 0.4.0rc4 plant eine Wärmepumpe als Wärmequelle (`devices.heat_sources`) mit
einer Heizzone (`thermal.zones`). Gesteuert wird die Wärmepumpe noch nicht: EOS
kennt die Live-Steuerung (`thermal.mode = control`) nicht, der Assistent schaltet
die Wärmeplanung daher im Modus `shadow` ein. Ob EOS das unterstützt, erkennt der
Assistent an den Feldern der EOS-API, nicht an der Versionsnummer.

**Voraussetzungen:** In den Integrationsoptionen unter **Sensoren** die
Raumtemperatur der Heizzone (`room_temperature_entity`) und die Außentemperatur
(`outdoor_temperature_entity`) wählen. Ohne beide Sensoren lehnt der Assistent die
Wärmepumpe ab. Die Leistung der Wärmepumpe (`heat_entity`) ist optional; ohne sie
lernt EOS den Verbrauch nicht aus Messwerten, und das Gebäudemodell kann nicht
geschätzt werden.

**Wärmemengenzähler (optional):** Mit dem Sensor Wärmeleistung
(`heat_thermal_entity`, `W` oder `kW`) sendet die Energiezentrale die abgegebene
Wärme jede Minute als `heatpump1-thermal-power-w` an EOS. Der Assistent bindet ihn
als `thermal_power_measurement_key`; EOS liest die Wärme dann direkt, statt sie aus
Stromaufnahme, COP und Standby-Leistung abzuleiten. Negative Werte beim Abtauen
werden übernommen (bis −50 kW, darunter gilt der Wert als Sensorfehler). Werte älter
als 2 Minuten werden nicht gesendet; EOS verlangt einen Wert, der höchstens
`thermal.measurement_max_age_seconds` (180 s) alt ist, und plant sonst nicht. Ein
Modbus-Zähler mit 20–40 s Takt reicht, wenn Home Assistant den Zustand bei jeder
Abfrage meldet (`last_reported`). Wird der Sensor wieder entfernt, löst der
Assistent beim nächsten Übernehmen die Bindung (er schreibt dafür die Wärmequellen
als Ganzes) und setzt Anlaufverluste auf 0.

**Warmwasserladung (optional):** EOS 0.4.0rc4 plant nur die Heizzone, kein
Warmwasser. Bei Warmwasservorrang unterbricht die Wärmepumpe das Heizen und lädt
den Speicher; Stromaufnahme und Wärmemengenzähler laufen weiter, und EOS hielte
diese Wärme für Raumwärme. Mit einer Zustandsentität (`heat_dhw_entity`, `sensor`
oder `binary_sensor`) und dem Zustand während der Ladung (`heat_dhw_state`,
Standard `on`, Groß-/Kleinschreibung egal) gilt deshalb:

- Live sendet die Energiezentrale während der Ladung Leistung und Wärme der
  Wärmepumpe mit 0 W an EOS (kein Weglassen, sonst meldet EOS nach 180 s einen
  veralteten Messwert).
- **Verlauf an EOS übertragen** überträgt Minuten mit Ladung ebenfalls mit 0 W.
- **Aus Verlauf schätzen** zählt von jedem 5-Minuten-Wert nur den Anteil ohne
  Ladung.

Ein unveränderter Zustand gilt wie eine Temperatur bis zu 3 Stunden. Ein
ungültiger (`unavailable`, `unknown`) oder älterer Zustand ist kein Nachweis einer
Ladung; dann zählen die Messwerte wie ohne die Entität. Für die Wolf CHA über
wolflink eignet sich das 3-Wege-Umschaltventil
(`sensor.3_wege_umschaltventil_hz_ww`, Zustand `warmwasser`). Die Werte kommen dort
aus der Cloud und erreichen Home Assistant mit einigen Minuten Verzug; Beginn und
Ende einer Ladung werden entsprechend verspätet erkannt.

**Gerätedaten:** Für folgende Modelle sind Werte aus Herstellerdokumenten
hinterlegt und werden als eigenes EOS-Profil (`custom_profile`) übertragen: COP
und Heizleistung je Außen- und Vorlauftemperatur, Leistungsbereiche min–max,
Einsatzgrenzen und, wenn dokumentiert, die Standby-Leistung. Die Stromaufnahme in
der Übersicht ist Heizleistung geteilt durch COP. Die maximale Stromaufnahme wird
aus dem Dokument vorgeschlagen und kann angepasst werden.

| Modell | Quelle |
|---|---|
| Wolf CHA-07/400V, CHA-10/400V | Betriebsanleitung für die Fachkraft 3066072_201912, Technische Daten S. 99–100, Heizleistungsdiagramme S. 120–121, ErP-Daten S. 127 |
| Lambda EU10L, EU13L, EU15L, EU20L, EU35L | Technisches Datenblatt EU-L Serie, Version 2026/4 |
| Lambda EU08L | Technisches Datenblatt EU08L/EU13L/EU15L/EU20L, PDF vom 08.01.2024 (im Datenblatt 2026/4 nicht enthalten) |

EOS nutzt ein Kennfeld nur, wenn Außen- und Vorlauftemperatur zwischen
dokumentierten Punkten liegen; sonst meldet es das Kennfeld als nicht unterstützt
und plant nicht. Für Wolf baut der Assistent deshalb ein vollständiges Raster
(Außentemperatur −20 … +35 °C, Vorlauf 25 … 65 °C in 5-K-Schritten):

- **COP** aus den ErP-Daten (COPd nach EN 14825, mittleres Klima, bei
  Tj −10/−7/+2/+7/+12 °C). Die zugehörigen Vorlauftemperaturen sind die der Norm
  für variablen Vorlauf (Niedertemperatur 35,3/34/30/27/24 °C, Mitteltemperatur
  55,3/52/42/36/30 °C). Zwischen diesen Punkten wird der Gütegrad
  (COP · (Vorlauf − Außen)/(Vorlauf + 273,15)) entlang des Vorlaufs interpoliert
  und darüber hinaus gehalten. Unter −10 °C bleibt der Gütegrad, über +12 °C der COP
  konstant. Die dokumentierten COPd-Werte werden damit auf 3,5 % genau getroffen.
  Abtauen ist in den COPd-Werten enthalten (`cop_includes_defrost`).
- **Heizleistung min/max** aus den Kurven der Heizleistungsdiagramme, auf 0,1 kW
  gerundet. Bei 65 °C Vorlauf beginnen die Kurven erst bei −10 °C (CHA-07) bzw.
  −15 °C (CHA-10).

Bei Lambda hält EOS eine Vorlauftemperatur mit nur einem Punkt über alle
Außentemperaturen konstant; solche Einzelpunkte werden deshalb nur bei der
kältesten dokumentierten Außentemperatur verwendet. Alternativ steht jede EOS-Vorlage (`preset`) zur Wahl,
ein bereits eingerichtetes Profil kann beibehalten werden.
Beim Wechsel zwischen EOS-Vorlage und dokumentiertem Modell schreibt der Assistent
die Wärmequellen als ganze Gruppe (`PUT /v1/config/devices/heat_sources`), weil
EOS in `PUT /v1/config` leere Werte ignoriert und Vorlage und Profil zusammen
ablehnt.

**Heizkurve:** Die Heizkurve der Regelung wird im Backend in die EOS-Heizkurve
umgerechnet: eine Gerade von der Normaußentemperatur (maximaler Vorlauf) bis zur
Heizgrenze (minimaler Vorlauf) mit einer Raumkorrektur. Der Assistent zeigt die
berechneten Werte und ein Diagramm.

- **Wolf (Regelung BM-2):** Sockeltemperatur, Startpunkt der Heizkurve,
  Normaußentemperatur, Vorlauftemperatur bei Normaußentemperatur und
  Temperaturanpassung (−4 … +4) aus dem Fachmann-Menü. Die Kurve ist bereits eine
  Gerade; die Temperaturanpassung verschiebt sie um (Vorlauf bei
  Normaußentemperatur − Sockeltemperatur)/10 je Stufe. Das Beispiel der
  Anleitung (−10 °C außen → 48,2 °C) liegt 0,6 K unter dieser Geraden.
- **Viessmann:** Neigung, Niveau, Raumsollwert, Normaußentemperatur, Heizgrenze und
  minimale/maximale Vorlauftemperatur. Die Viessmann-Kurve
  (VL = RT + Niveau − Neigung · Δ · (1,4347 + 0,021 · Δ + 247,9 · 10⁻⁶ · Δ²),
  Δ = AT − RT) ist gekrümmt und wird durch die Gerade durch ihre Werte bei
  Normaußentemperatur und Heizgrenze angenähert; die größte Abweichung wird
  angezeigt. Die Formel ist in der Community dokumentiert, nicht von Viessmann
  veröffentlicht.
- **Manuell:** die sechs Werte der EOS-Heizkurve direkt.

EOS speichert nur die EOS-Heizkurve. Beim nächsten Laden erscheint sie deshalb als
manuelle Kurve.

**Standby-Leistung:** Stromaufnahme bei stehendem Verdichter, vorgeschlagen aus dem
Datenblatt (0 … 500 W, leer = nicht eintragen). Der Assistent schreibt sie als
`heat_pump.electrical.standby_power_w` mit `extras_are_outside_cop = true`. EOS
wertet eine gemessene Leistung bis zu diesem Wert als 0 W Heizwärme. Liegt der
tatsächliche Stillstandsverbrauch (Regelung, Umwälzpumpe, Kurbelwannenheizung)
darüber, hält EOS ihn für Heizbetrieb unterhalb der kleinsten Modulation und plant
nicht.

**Laufzeitmuster** (nur wenn die EOS-API die Felder kennt):

- *Leistung konstant je Block* (15, 30, 45 oder 60 min) schreibt
  `thermal.electric_power_block_seconds`. EOS hält die Stromaufnahme der Wärmepumpe
  je Block konstant (Vorgabe von EOS: 30 min). Ein geplanter Lauf dauert damit
  mindestens einen Block, eine Pause ebenso. Laut EOS ist das keine Mindestlaufzeit
  des Geräts; eine solche Einstellung gibt es in EOS 0.4.0rc4 nicht. Ist in EOS ein
  anderer Wert eingestellt (z. B. `null`), bleibt er erhalten, bis ein Block gewählt
  wird. Zurück auf `null` lässt er sich über den Assistenten nicht setzen, weil EOS
  beim Zusammenführen `null`-Werte verwirft.
- *Ein/Aus-Muster nachbessern* (0 … 30 s) schreibt `thermal.pattern_polish_seconds`.
  EOS verwendet diese Zeit, um kurze Läufe und Pausen im Plan zu entfernen. Sie
  zählt zur Planungszeit der Wärmeplanung (`thermal.planning_time_limit_seconds`,
  Vorgabe 60 s), daher höchstens die Hälfte davon.

**Anlaufverluste** (nur mit Wärmemengenzähler): *Zusätzlicher Strom je Start*
(0 … 5000 Wh, `heat_pump.electrical.startup_energy_wh`) und *Anlaufzeit*
(0 … 900 s, `startup_warmup_seconds`). EOS rechnet jeden Start mit diesen Werten als
zusätzlichen Stromverbrauch (die Anlaufzeit bewertet mit der Stromaufnahme beim
Start) und plant dadurch weniger, längere Läufe. Ohne Wärmemengenzähler lehnt der
Assistent positive Werte ab: EOS 0.4.0rc4 kann die Heizwärme dann nicht mehr aus der
Stromaufnahme ableiten und plant die Wärmepumpe nicht („Wärme nicht ableitbar“).

Warum EOS meist volle Leistung oder nichts plant: Das COP-Kennfeld hängt nur von
Außen- und Vorlauftemperatur ab, und die Heizkurve legt den Vorlauf unabhängig von
der Leistung fest. Teillast ist im Modell daher nicht effizienter, und EOS legt die
benötigte Wärme mit voller Leistung in die günstigsten Zeiten. Modulieren würde EOS
erst mit Betriebspunkten, die bessere Teillastwerte belegen.

**Wohlfühlband:** minimale, Ziel- und maximale Raumtemperatur der Heizzone.

**Gebäudemodell:** EOS 0.4.0rc4 plant die Wärmepumpe nur, wenn die Heizzone
Gebäudekennwerte hat (`thermal.zones.zone1.model_parameters`, Typ
`ThermalBuildingRC2Parameters`): Wärmeverlust des Raums (`room_loss_per_hour`),
Austausch mit der Gebäudemasse (`room_mass_exchange_per_hour`), Verhältnis
Speichermasse zu Raum (`mass_capacity_ratio`) und Erwärmung je kWh Heizwärme
(`heat_gain_kelvin_per_kwh`). EOS enthält eine Schätzung dieser Werte, führt sie
aber nicht aus. Ohne die Werte meldet EOS in der Lösung
(`/v1/energy-management/optimization/solution/OHMRAKEL42`, `warnings`) den Grund
`thermal_not_planned`, und der Wärmeplan bleibt leer. Der Assistent zeigt dann
einen Hinweis.

**Aus Verlauf schätzen** berechnet die Werte im Backend wie EOS, ohne etwas zu
schreiben:

- Grundlage sind die 5-Minuten-Mittelwerte der letzten 7 Tage aus dem
  Home-Assistant-Recorder für Raumtemperatur, Außentemperatur und Leistung der
  Wärmepumpe. Alle drei Sensoren brauchen Langzeitstatistik (`state_class`); Home
  Assistant rechnet die Werte in °C und W um.
- Die Heizwärme ist die Leistung oberhalb der Standby-Leistung mal COP, mit dem
  COP-Kennfeld des gewählten Profils beim Vorlauf der Heizkurve. Für EOS-Vorlagen
  liegt kein Kennfeld vor. Liefert ein Wärmemengenzähler für mindestens 90 % der
  5-Minuten-Werte eine Statistik, wird stattdessen die gemessene Wärme verwendet,
  einschließlich negativer Werte beim Abtauen. Der Assistent nennt die Grundlage.
- Aus den Zeiten mit stehendem Verdichter (unter der Hälfte der kleinsten
  modulierten Stromaufnahme) ermittelt die Schätzung den Stillstandsverbrauch
  (95-%-Wert, auf 5 W aufgerundet). Liegt er über der eingetragenen
  Standby-Leistung, wird er für die Umrechnung verwendet und als neue
  Standby-Leistung übernommen.
- Wie EOS sagt das Modell jeweils 30 Minuten aus der gemessenen Raumtemperatur
  voraus, lernt aus den ersten zwei Dritteln und prüft am letzten Drittel. Es
  braucht mindestens 24 Stunden mit Heizbetrieb. Übersteigt die mittlere
  Abweichung im letzten Drittel 0,75 K, wird nichts vorgeschlagen.
- Abtauen und, ohne Entität für die Warmwasserladung (siehe oben), die
  Warmwasserbereitung sind in der Leistung enthalten und verschlechtern die
  Schätzung. Mit der Entität zählt von jedem 5-Minuten-Wert nur der Anteil ohne
  Ladung.

Das Ergebnis erscheint mit der Abweichung im Assistenten. Erst nach Prüfung und
**Übernehmen** wird es in die Zone geschrieben. Ohne neue Schätzung bleiben
vorhandene Werte in EOS unverändert. Danach braucht EOS noch den eigenen
Raumtemperaturverlauf der Zone (`minimum_state_history_hours`, Standard
12 Stunden), bevor der erste Wärmeplan entsteht.

**Messverlauf für EOS:** EOS braucht für den Zustand der Zone mindestens 12 Stunden
Raumtemperatur ohne Lücke über 30 Minuten und hält jeden Wert höchstens
`thermal.measurement_max_age_seconds` (Standard 180 s). Die Energiezentrale sendet
die Werte erst ab der Einrichtung. Ist die Wärmepumpe in EOS eingerichtet, überträgt
**Verlauf an EOS übertragen** die Raum- und Außentemperatur und, falls
konfiguriert, die Leistung und die Wärmeleistung der letzten 24 Stunden aus dem Home-Assistant-Recorder
(`PUT /v1/measurement/series`):

- Grundlage sind die aufgezeichneten Zustandsänderungen, nicht die
  5-Minuten-Statistik. Jeder Wert gilt bis zur nächsten Änderung, höchstens
  3 Stunden; ein ungültiger Zustand (z. B. `unavailable`) beendet ihn. Daraus
  entsteht ein Wert je Minute, in °C bzw. W umgerechnet und mit denselben
  Plausibilitätsgrenzen wie die laufenden Messwerte.
- Minuten, zu denen EOS im Abstand von 90 s schon einen Wert hat, bleiben
  unverändert; die laufend gesendeten Werte werden nie überschrieben.
- Die Einstellungen in EOS ändern sich nicht. Ergebnis sind die Anzahlen der
  übertragenen Minuten je Sensor.

War Home Assistant selbst bis zu 3 Stunden aus, überbrückt der gehaltene Wert diese
Zeit; der Recorder enthält dafür keine Daten.

**Geschriebene Einstellungen:** `devices.heat_sources.heatpump1` (Art
`heat_pump`, Leistungsgrenzen, Messschlüssel der Leistung, Zone `zone1`, Profil
und Heizkurve), `thermal.zones.zone1` (Messschlüssel der Raum- und
Außentemperatur, Wohlfühlband, `model_reference` und, wenn geschätzt, das
Gebäudemodell), `thermal.mode = shadow` und die Messkanäle
`heatpump1-room-temperature-c`, `heatpump1-outdoor-temperature-c` (°C) sowie
`heatpump1-electric-power-w` (W). Die Energiezentrale sendet diese Messwerte
danach mindestens jede Minute an EOS, nur gültige und frische Werte; Fahrenheit-
und Kelvin-Sensoren werden umgerechnet. Viele Raum- und Außentemperatursensoren
melden nur bei Änderung. Ein unveränderter Temperaturwert gilt deshalb wie beim
**Verlauf an EOS übertragen** bis zu 3 Stunden als aktuell und wird weiter jede
Minute gesendet; ein ungültiger Zustand (z. B. `unavailable`) beendet ihn sofort.
Bei einer kürzeren Grenze entstünde in einem gleichmäßig warmen Raum nach einer
Stunde eine Lücke: EOS meldet nach 180 s einen veralteten Messwert und braucht
nach mehr als 30 Minuten Lücke erneut 12 Stunden Raumtemperaturverlauf. Leistung
und Wärmeleistung gelten weiterhin nur 2 Minuten. Wird die Wärmepumpe im Assistenten
abgeschaltet, setzt er nur `enabled = false`; Zone und Profil bleiben erhalten.

**Wärmeplan im Panel:** Sind Raum- und Außentemperatur eingerichtet, liest die
Energiezentrale mit der Prognose (jede Minute, nicht während EOS rechnet)
`/v1/energy-management/thermal-plan` und die Lösung
`/v1/energy-management/optimization/solution/OHMRAKEL42`. Die Seite der
Wärmepumpe zeigt dann zusätzlich:

- **Geplante Heizleistung (Wärme):** `controls.heatpump1_heat_w` der Lösung. EOS
  plant die abgegebene Wärme, nicht die Stromaufnahme; das Diagramm ist deshalb
  getrennt von der gemessenen elektrischen Leistung.
- **Raumtemperatur:** gemessen (lokaler Verlauf) sowie Ziel, Minimum und Maximum
  des Plans je Viertelstunde.

Ein abgelaufener Wärmeplan (`valid_until`) oder eine Lösung, die älter als eine
Stunde ist, wird nicht angezeigt. Plant EOS die Wärmepumpe nicht
(`thermal_not_planned` in `warnings`), erscheint ein Hinweis mit einer festen
Ursache: fehlendes Gebäudemodell, nicht ableitbare Wärme aus der Leistung (z. B.
beim Anlaufen oder bei zu niedriger Standby-Leistung), fehlender
Raumtemperaturverlauf, fehlende Außentemperatur in der Wetterprognose, fehlender
oder veralteter Messwert oder sonstige Ursache. Der Text von EOS kann Messwerte
enthalten und wird nicht übernommen. Ohne Wärmeplan bleibt der bisherige Hinweis.

## Anwesenheit an EOS melden

Hat ein Klimagerät im Bereich **Wärme** einen Belegungssensor (Einstellungen → Wärme),
sendet die Energiezentrale die Anwesenheit der Heizzone an EOS: `1`, wenn mindestens
einer der Sensoren Anwesenheit meldet, `0`, wenn alle bekannten Sensoren Abwesenheit
melden. Ein unbekannter oder nicht verfügbarer Sensor sendet nichts und gilt nie als
Abwesenheit. Der Bereich sendet auch in der Betriebsart **Aus**.

EOS nimmt den Wert nur an, wenn der Messkanal dort angelegt ist. Der EOS-Assistent legt
ihn nicht an; die Zuordnung ist Sache der EOS-Konfiguration (ab EOS 0.4.1). Mit der
EOS-Konfigurations-API oder in der EOS-Oberfläche anlegen:

```json
{
  "measurement": {"channels": {"zone1-presence": {"quantity": "presence", "unit": "1"}}},
  "presence": {"provider": "PresenceHistory",
               "zones": {"home": {"measurement_key": "zone1-presence"}}},
  "thermal": {"zones": {"zone1": {"presence_area_id": "home"}}}
}
```

`home` ist ein frei gewählter Name der Anwesenheitszone. Der Kanal muss die Größe
`presence` haben und der Schlüssel genau `zone1-presence` lauten. Eine bereits
vorhandene `presence`-Konfiguration nicht überschreiben, sondern die Zone ergänzen.

Fehlt der Kanal, zeigt das Panel unter **Einstellungen → Wärme** „Anwesenheit kann nicht
an EOS gemeldet werden“, und das Log meldet einmalig `climate_presence_channel_missing`;
die Wärmesteuerung selbst arbeitet unverändert weiter. Die Diagnosedatei führt den
Schlüssel unter `eos_measurements.missing`.

## SG-Ready-Empfehlung (Schattenbetrieb)

EOS 0.4.0rc4 kennt kein SG-Ready. Unter **Konfigurieren → SG-Ready-Wärmepumpe
(Schattenbetrieb)** leitet die Energiezentrale aus dem EOS-Wärmeplan einen
SG-Ready-Zustand ab. Im Schattenbetrieb zeigt die Wärmepumpenseite die Empfehlung
mit Grund und Beginn, und das Log hält jede Änderung fest; **kein Kontakt wird
geschaltet**. Die Empfehlung braucht Raum- und Außentemperatur sowie einen
aktuellen EOS-Wärmeplan (siehe oben).

| Zustand | Wann |
|---|---|
| 4 Anhebung | EOS plant jetzt mindestens das 1,5-Fache der mittleren geplanten Wärme der nächsten 24 Stunden und mindestens 500 W mehr (Vorheizen). |
| 1 Sperre | EOS plant jetzt höchstens ein Zehntel der mittleren Wärme, und keine Schutzregel greift. |
| 2 Normal | Alles andere, auch ohne Heizbedarf (Mittel unter 200 W) oder ohne aktuellen Plan. |

Das Mittel der nächsten 24 Stunden steht für die Wärme, die die Heizkurve ohnehin
liefert; es braucht mindestens 6 Stunden Plan. Zustand 3 wird nicht verwendet.

Schutzregeln haben immer Vorrang vor dem Plan und wirken sofort:

- **Keine Sperre**, wenn der Raum weniger als 0,3 K über der Untergrenze des
  EOS-Raumbands liegt, bei Außentemperatur unter dem eingestellten Wert (Vorgabe
  −10 °C), wenn das Warmwasser unter seiner Mindesttemperatur (Vorgabe 45 °C) liegt
  oder seine Temperatur unbekannt ist. Eine Sperre stoppt auch das Warmwasser;
  ohne Warmwassertemperatur sperrt der Plan deshalb nie.
- **Grenzen der Sperre:** höchstens die eingestellte Dauer am Stück (Vorgabe
  120 min), danach mindestens die eingestellte Zeit Normalbetrieb (Vorgabe 60 min),
  höchstens die eingestellte Zahl von Sperren je 24 Stunden (Vorgabe 3).
- **Keine Anhebung**, wenn der Raum weniger als 0,3 K unter der Obergrenze des
  Raumbands liegt oder die Außentemperatur unter dem eingestellten Wert liegt
  (Vorgabe −5 °C, etwa der Bivalenzpunkt, unter dem der Verdichter ein angehobenes
  Soll nicht mehr allein deckt).
- Fehlt Raum- oder Außentemperatur oder der Plan, gilt Normal.

Ein Zustand aus dem Plan gilt mindestens 30 Minuten (ein Block), damit die
Wärmepumpe nicht ständig umschaltet. Nach einer Schutzregel wartet der Plan
ebenfalls 30 Minuten.

**Externe Sperranforderung (optional):** Eine Entität (`binary_sensor`, `sensor`
oder `input_boolean`) mit einem Zustand (Vorgabe `on`) sperrt unabhängig vom Plan,
zum Beispiel eine Kachelofensteuerung, die bisher den EVU-Eingang geschaltet hat.
Nur Warmwasser unter seiner Mindesttemperatur hat Vorrang. Solche Sperren zählen
nicht gegen Dauer, Pause und Tageszahl; nach ihrem Ende wirkt der Plan sofort.

**Wolf CHA-07/CHA-10:** SG-Ready nutzt die Eingänge X1 9/10 (SG_0, bisher EVU) und
X1 11/12 (SG_1) mit WP025 = SG; beide Kontakte offen ist Zustand 2. Für die
spätere Steuerung empfohlen: WP026 (Anhebung Heizung) etwa +3 K, WP027 (Anhebung
Warmwasser) etwa +5 K, WP028 = WP (nur Verdichter, kein Heizstab während der
Anhebung). Die Zuordnung der Zustände vor der Inbetriebnahme am Gerät unter
„Status SmartGrid“ prüfen; den Anschluss macht eine Elektrofachkraft. Die
Warmwassertemperatur liefert wolflink als `sensor.warmwassertemperatur`.

Die Empfehlung beginnt nach jedem Neustart der Integration ohne Sperrhistorie.
Unter **Einstellungen → Diagnose · Messquellen** zeigt der Abschnitt
**Wärmepumpe** die Eingänge (Warmwasserladung, Sperranforderung,
Warmwassertemperatur) mit Alter und Status sowie die Empfehlung mit der jetzt
geplanten und der mittleren geplanten Wärme, an der sie sich ausrichtet.

## Smartphone-Standort

**Aktuellen Standort verwenden** fragt die Browser-Geolocation genau einmal ab.
Der Browser kann dafür eine Berechtigung verlangen. Den Knopf nur am Standort der
Anlage verwenden; es gibt keine laufende Ortung. Die Koordinaten bleiben zunächst
im Formular und werden erst mit **Änderungen prüfen** an das authentifizierte
Backend geschickt. Nach Bestätigung speichert EOS sie als Anlagenstandort und
kann sie für externe Prognoseanbieter verwenden. Die Energiezentrale schreibt
keine Koordinaten oder Zugangsdaten in ihre Diagnoselogs.

Geolocation benötigt einen sicheren Browserkontext, normalerweise HTTPS oder
localhost. Bei Zugriff über `http://homeassistant.local:8123` kann der Browser sie
verweigern. Manuelle Eingabe und die Übernahme des Home-Assistant-Standorts stehen
weiterhin zur Verfügung. Das gilt auch bei abgelehnter Berechtigung oder nicht
verfügbarer Ortung.

<details>
<summary>Smartphone-Ansicht mit synthetischen Beispieldaten</summary>

<img src="docs/screenshots/wizard-mobile.jpg" width="375" alt="EOS-Assistent auf einem schmalen Bildschirm mit optionaler Ortung und manuellen Standortfeldern">

</details>

## Wenn eine Bestätigung fehlt

Bei Zeitüberschreitungen oder nicht bestätigter Speicherung können Werte in EOS
bereits aktiv sein. Der Assistent zeigt dies als Fehler und wiederholt den
Schreibvorgang nicht automatisch. Die Konfiguration neu laden, prüfen und eine
neue Vorschau erstellen. Alte Pläne bleiben gesperrt. Probleme erscheinen außerdem
in den Hinweisen und im Home-Assistant-Log, ohne rohe Antworten oder Zugangsdaten.

Lehnt EOS die Einstellungen bei der eigenen Prüfung ab (HTTP 422), ist nichts
geändert. Der Assistent meldet „EOS hat die Einstellungen abgelehnt“; der Hinweis
`invalid_settings` mit dem Grund `setup_rejected` nennt unter `locations` die
betroffenen Einstellungspfade und Fehlerarten von EOS (z. B.
`devices/heat_sources/heatpump1/heat_pump/electrical:value_error`), ohne Werte.

API-Vertrag: [offizielles EOS-OpenAPI-Schema](https://github.com/Akkudoktor-EOS/EOS/blob/main/openapi.json).
Die Backendtests verwenden einen reduzierten Auszug der Eingabeschemas vom
22. November 2026 und prüfen zusätzlich Konflikte, Bestätigungen, Profile,
Datenschutz und die Plansperre. Eine echte Anlage wird in Tests nicht verändert.
