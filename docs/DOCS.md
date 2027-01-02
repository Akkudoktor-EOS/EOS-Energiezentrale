# Einrichtung und Betrieb

## EOS-Verbindung

Die Basisadresse enthält nur Schema, Host und Port, zum Beispiel
`http://homeassistant.local:8503`, beim Add-on `http://ec9bffb2-eos:8503`. Kein `/v1/config` anhängen.
Die Verbindung wird bei der Einrichtung mit `GET /v1/config` geprüft.
Ein Optimierungsplan darf beim Start noch fehlen; Live-Werte bleiben dann nutzbar.
Ressourcen heißen standardmäßig `battery1` und `ev1` und müssen unterschiedlich sein.

## Quellsensoren

PV und Netz sollten lokal und zeitnah aktualisiert werden. Bei einer Neuinstallation
sind keine Sensoren vorbelegt; die Entitäten unten sind Beispiele:

| Größe | Entität | Erwartung |
|---|---|---|
| PV | `sensor.pv_power` | W oder kW, positiv |
| Netz | `sensor.grid_power` | W oder kW, Bezug positiv, Einspeisung negativ; ein Zähler mit umgekehrtem Vorzeichen wird mit der Option „Vorzeichen der Netzleistung“ umgedreht |
| Haus gesamt | `sensor.house_power` | einschließlich Auto und Wärmepumpe |
| Wärmepumpe | `sensor.heat_pump_power` | W oder kW |
| Auto-SoC | `sensor.ev_soc` | Faktor 0–1; alternativ Prozent im Dialog wählen |

Preis: EUR/kWh oder ct/kWh. Die Anzeige erfolgt in ct/kWh.
Für den dargestellten Hausverbrauch werden Auto und Wärmepumpe vom Gesamtverbrauch
abgezogen. Fehlende Messwerte werden nicht als Null ausgegeben.

## Hardware

Die Fronius-Modbus- und NRGkick-Integrationen müssen bereits eingerichtet sein.
Die Energiezentrale nutzt deren native Dienste und prüft Gerätebestätigungen.
Die Defaults im jeweiligen Treiber lassen sich mit JSON-Objekten überschreiben,
zum Beispiel `{"mode":"select.mein_speicher_modus"}` oder
`{"current":"number.mein_ladestrom"}`. Zulässig sind ausschließlich die im Treiber
definierten Schlüssel und Entitätsdomänen. Kein frei ausführbarer Plugin-Code im UI.

Neue Treiber implementieren `BatteryDriver` oder `WallboxDriver` in
`custom_components/eos_energiezentrale/energy/control/drivers.py` und werden in der
entsprechenden Registry sowie der Typauswahl registriert. Fachliche Tests ergänzen.

## Speicher über SolarAssistant

Das Plugin `solarassistant` (Deye, Sunsynk, Sol-Ark) setzt die Einstellungen, die SolarAssistant
in Home Assistant anlegt: Lade-, Entlade- und Netzladestrom, das Ziel der sechs Zeitfenster
(Spannung oder Ladestand) und optional Arbeitsmodus und PV-Einspeisung. Die Einrichtung steht in
[PLUGINS.md](PLUGINS.md#solarassistant-deye-sunsynk-sol-ark-über-home-assistant); die Erkennung
füllt alle Entitäten vor und nennt fehlende oder in Home Assistant ausgeschaltete.

Wie die Regelung mit dem Plugin arbeitet:

- SolarAssistant schreibt nacheinander (etwa 5 s je Wert) und meldet einen Wert erst nach 3 bis
  55 s zurück. Das Plugin wartet nie: Es vergleicht in jedem Zyklus Wunsch und Zustand und
  schreibt nur Abweichendes. Ein noch unterwegs befindlicher anderer Wert wird überschrieben.
- Ohne Rückmeldung wird nach `readback_timeout_s` (Vorgabe 120 s) erneut geschrieben, höchstens
  dreimal. Derselbe Wert wird danach erst nach sechs Stunden wieder geschrieben, ein geänderter
  Wert sofort; die Diagnose zeigt „Einstellung nicht bestätigt“ ohne Entität und Wert.
- Der Wechselrichter speichert jeden geschriebenen Wert im Flash-Speicher, der sich abnutzt. Das
  Plugin spart deshalb Schreibvorgänge: Ein Strom wird nur geschrieben, wenn er um mindestens
  `current_step_a` (Vorgabe 2 A) oder `current_step_percent` (Vorgabe 5 %) des Sollwerts vom
  gemeldeten abweicht, je nachdem, was größer ist; eine schwankende Batteriespannung schreibt ihn
  nicht in jedem Zyklus neu. 0 A, das Maximum (auch bei der Rückgabe) und der Strom, den eine
  Stützentladung braucht, werden immer sofort und genau geschrieben. Die Befehle zählt die Seite
  [Schreibbefehle](#schreibbefehle-zählen). Die Spannung für die Umrechnung gilt `voltage_max_age_s`
  (Vorgabe 30 min) als aktuell; danach, bei `unavailable` oder `unknown` rechnet das Plugin mit der
  zuletzt gemessenen weiter (bis zu sieben Tage), die Nennspannung nur bis zur ersten Messung.
  Details in [PLUGINS.md](PLUGINS.md#schreibvorgänge-sparen).
- Ist eine nötige Entität nicht verfügbar, wird nichts geschrieben; der Zyklus wiederholt sich.
- Die Rückgabe (Automatik: kein Netzladen, Ziele auf den Ruhewert, Ströme auf das Maximum,
  Arbeitsmodus normal) wird aus dem Lesezyklus zurückgelesen und bei Bedarf wiederholt, weil die
  Regelung das Plugin nach der Rückgabe nicht mehr aufruft.
- Im Probebetrieb (`writes_via_home_assistant`) wird nichts geschrieben und nicht gewartet.

Bei einer Einspeisesperre (siehe [Einspeisesperre bei negativem Preis](#einspeisesperre-bei-negativem-preis))
schaltet das Plugin die PV-Einspeisung bei vollem Akku aus und wählt einen Zero-Export-Arbeitsmodus;
Einzelheiten in [PLUGINS.md](PLUGINS.md#einspeisesperre).

Nicht abgedeckt: ein Preis- oder Einspeisemodell (nur die eingestellten Arbeitsmodi), eine Regel
„nur mit frischem Ladestand über dem Minimum entladen“ (ohne Plan oder bei unbekanntem
Ladestand arbeitet der Speicher im [Ausfallschutz](#ladestand-halten-und-ausfallschutz-des-speichers)) und eine Korrektur der Uhr des Wechselrichters
(nur der Abstand `window_margin_min` an der Fenstergrenze).

## Regelung

Die Integration prüft alle fünf Sekunden, einschließlich jeder vollen Minute.
EOS-Pläne werden höchstens alle 15 Sekunden, Prognosen alle 60 Sekunden abgerufen.
Vor jedem Planabruf wird zusätzlich der EOS-Health-Status gelesen. Eine laufende
Berechnung beziehungsweise das Warten auf einen aktuellen Plan wird oben im Panel
mit Laufzeit angezeigt. Bei erreichbarem EOS erhalten temporäre Abrufprobleme
bis zu fünf Minuten ohne Fehlermeldung; erneute Versuche verlängern das Fenster
nicht. Ein nicht mehr frischer Status unterdrückt keine Warnung. Alte EOS-Versionen
ohne Phasenstatus werden anhand ihrer Start- und Abschlusszeitpunkte ausgewertet;
bei mehrdeutigen gerundeten Zeitpunkten wird nur das Warten auf den Plan angezeigt.
Plangültigkeit, Stopps und Gerätefehler gelten weiterhin unverändert.
Bereits gelesene zukünftige Anweisungen werden anhand ihrer Ausführungszeit aktiviert.
Das Strom-Regelintervall begrenzt die Schreibfrequenz; eine neue Netzmessung nach dem
letzten Schreibvorgang ist ebenfalls erforderlich.
Ein unveränderter PV-Wert von 0 bis einschließlich 2 W bleibt nachts bis zu
12 Stunden gültig, auch bei Sensoren mit kW-Einheit nach Umrechnung. Für
PV-Leistung über 2 W gilt weiterhin die kurze Aktualitätsprüfung von 45 Sekunden.
Bei zeitweilig fehlendem Wert wird die PV-Quellenwarnung fünf Minuten
zurückgestellt. Nach zuletzt 0–2 W gilt stattdessen die längere Frist bis
12 Stunden nach dem ursprünglichen Messzeitpunkt. Der letzte kleine Wert bleibt
mit Altersangabe sichtbar; fehlende aktuelle Werte bleiben dennoch für die
Regelung ungültig. Diese Frist wird auch bei wiederholt fehlenden Modbus-Werten
nicht verlängert. Gerätefehler und ungültige Einheiten werden dadurch nicht verdeckt.

Das PV-Regelbudget berücksichtigt Netzleistung und Speicherentladung. Während
laufender PV-Autoladung darf die optionale Speicherunterstützung die EOS-Sperre
aufheben, soweit Speichergrenzen und Messwerte das zulassen. Für Fronius gilt
standardmäßig 4760 W als Lade- und Entladebasis. Netzlimit: 17250 W.

Phasenwechsel benötigen stabilen Überschuss beziehungsweise Mangel über die
eingestellte Wartezeit (standardmäßig 60 s). Reicht der Überschuss nicht für die aktuellen
Phasen, sinkt der Strom sofort auf den kleinsten Wert (6 A); nur Stopp und Phasenwechsel warten,
und erst am Ende der Wartezeit entscheidet sich, welcher von beiden folgt. Lässt die
Netzbezugsgrenze auch den kleinsten Strom nicht zu, stoppt die Wallbox sofort. Vor dem Umschalten werden frische
Nullleistungsmessungen nach Abschalten verlangt. Stromauflösung und maximaler
Strom werden aus der Wallbox-Entität berücksichtigt; 0,1 A sind bei passender
Geräte-Schrittweite möglich.

`NON_EXPORT` sperrt hier die Speicherentladung; es setzt keine anlagenweite
dynamische Null-Einspeisung um. Fehler bei Gerätebefehlen deaktivieren die Regelung. Eine unbestätigte
Rückgabe bleibt als Störung sichtbar und kann mit Ausschalten erneut versucht werden.

### Ladestand halten und Ausfallschutz des Speichers

Ein Ladestandssensor, der nur bei Änderung meldet (Home Assistant erneuert den Meldezeitpunkt
eines unveränderten MQTT-Werts nicht), gilt weiter, auch wenn er länger als die übliche Frist
schweigt: standardmäßig 12 Stunden, einstellbar mit **Letzten Batterie-Ladestand halten für
(Stunden)** unter **Regelung (Experte)** (`battery_soc_hold_h`, 0–48, `0` schaltet das Halten aus).
Das gilt nur für Speicher, die ihren Ladestand über Home-Assistant-Entitäten lesen (Generischer
HA-Speicher, Fronius über HA, Victron über HA); Plugins mit eigener Verbindung bleiben unverändert.
Ist die Entität kurz nicht verfügbar, gilt der letzte Wert noch 30 Sekunden. Ein gehaltener Wert
löst keine Quellenwarnung aus; die Messung heißt im Plugin-Ergebnis `soc_source = 'held'`.

Ohne gültigen Plan oder bei unbekanntem Ladestand gibt die Regelung den Speicher nicht mehr an
den Wechselrichter zurück, sondern arbeitet im **Ausfallschutz**: Eigenverbrauch zwischen
Mindest- und Höchstladestand mit den eingestellten Leistungen, kein Netzladen, keine Einspeisung
aus dem Speicher. Bei unbekanntem Ladestand zählt dieser als Mindestladestand: der Speicher
entlädt nicht, das Laden aus PV und ein geplantes Netzladen bleiben möglich. Das Panel nennt den
Grund (EOS nicht erreichbar, kein gültiger Plan, Ladestand unbekannt), das Protokoll einmal je
Änderung. Der Ausfallschutz wechselt nur mit seiner Ursache; solange sie besteht, bleibt der
Befehl gleich. Ausschalten der Speicherregelung gibt den Speicher weiterhin ganz zurück.

Ein Plan, den EOS ohne den Ladestand des Speichers gerechnet hat, obwohl die Regelung ihn
kennt, wird nicht übernommen. Der letzte gültige Plan läuft bis zu seinem Ablauf weiter, danach
greift der Ausfallschutz.

## Netzbezugsgrenze

`grid_limit_w` begrenzt den gesamten Netzbezug. Fahrzeuge und das Netzladen des Speichers
teilen sich die Grenze. EOS kennt sie nicht und plant das Netzladen weiter mit voller
Leistung; die Energiezentrale kürzt den Befehl auf das, was die übrigen Lasten übrig lassen.
Bleibt für das Netzladen nichts übrig, hält der Speicher: Er entlädt nicht, PV darf ihn aber weiter
laden, wie EOS es plant. Fehlt während einer geplanten Netzladung ein frischer Messwert von Netz oder
Speicher, wird der Speicher gar nicht geladen, auch nicht aus PV.

Geräte und Netzzähler melden zu verschiedenen Zeiten. Kurz nach einem Befehl kann das Gerät
schon die neue Leistung zeigen und der Zähler noch die alte, oder umgekehrt. Damit dieselbe
Leistung nicht zweimal vergeben wird, gilt (`energy/control/storage_power.py`,
`GRID_FEEDBACK_S` = 10 s):

| Zeit | Ereignis | Was die Regelung annimmt |
|---|---|---|
| 0 s | Befehl „Speicher 3000 W aus dem Netz laden“ | 3000 W gelten sofort als belegt, schon vor der Bestätigung: Auch ein unbeantworteter Befehl kann ausgeführt werden. |
| 2 s | Speicher meldet 3000 W | Der Zähler kann sie noch nicht enthalten; die 3000 W bleiben reserviert. |
| 5 s | Netzzähler meldet einen Wert | Zu kurz nach dem Befehl: Er gilt als Wert ohne die neue Leistung, außer er ist seit dem Befehl um die neue Leistung gestiegen (schnelle Zähler). |
| 12 s | Netzzähler meldet einen Wert | Mindestens 10 s nach dem Befehl: Er enthält die gemessene Leistung. Bis zum Ende der Einschwingzeit (`command_settle_s`, 60 s) bleibt nur reserviert, was der Speicher noch nicht erreicht hat. |
| 60 s | Befehl „auf 1000 W verringern“ | Die 2000 W werden erst frei, wenn der Speicher eine Leistung von mindestens 10 s nach der Verringerung meldet. Eine ältere Meldung mit 3000 W gibt nichts frei. |
| 360 s | Befehl „wieder auf 2500 W erhöhen“ (frühestens 300 s nach der letzten Änderung, siehe Hysterese unten) | Bis eine Speichermeldung von nach der Verringerung kommt, gilt höchstens die verringerte Leistung (1000 W) als gemessen, auch nach der Erhöhung. |

Ist eine Gerätemeldung neuer als die Netzmessung, zählt nur die Leistung, die das Gerät bis zum
Zeitpunkt der Netzmessung gemeldet hatte: Ein Fahrzeug kann auch erst 15 s nach der Freigabe
anlaufen. Eine Freigabe des Speichers gilt wie eine Verringerung auf 0 W.

Für Fahrzeuge gilt dasselbe mit dem freigegebenen Ladestrom; ein Befehl, der wegen eines
Lesefehlers nicht gesendet wurde (`DeviceReadError`), reserviert nichts; startet ein Plugin ein Fahrzeug
neu (`WallboxDriver.restarts`, siehe [PLUGINS.md](PLUGINS.md)), zählt das wie eine neue Freigabe.

Haushaltsgeräte mit automatischem Start (siehe [Geräte](de/devices.md#haushaltsgeräte-anlegen-und-einplanen), auch mit Programmauswahl wie bei
Home Connect, die zusätzlich auf Fernstart und Bereitschaft des Geräts wartet und es auf Wunsch einmal je Start
einschaltet) starten nur, wenn ihre
mittlere Leistung noch in die Grenze passt. Wartet ein Start oder ist ein gestartetes Gerät noch
nicht am Zähler sichtbar (bis 60 s), lassen Speicher und Fahrzeuge dessen Leistung frei
(`bridge/appliances.py`, `Controller.appliance_reserve_w`). Ein Gerät über der ganzen Grenze wartet
auf PV-Überschuss, ohne Leistung zu reservieren.

Nahe der Grenze schwankt die Hauslast von Zyklus zu Zyklus. Jede neue Netzladeleistung ist
ein Gerätebefehl, Start und Stopp der Zwangsladung sind bei manchen Speichern (z. B. Huawei)
mehrere Schreibzugriffe. Deshalb gilt eine Hysterese (`energy/model/domain.py`):

- Eine Kürzung wirkt sofort und in 100-W-Schritten, die Grenze hält also immer.
- Eine Erhöhung, auch der Start, folgt frühestens 300 s nach der letzten Änderung der
  Netzladeleistung (`GRID_CHARGE_HOLD_S`), auch nach einem Stopp. Eine Kürzung landet knapp
  unter der Grenze; ohne Haltezeit würde die nächste kleinere Hauslast sofort wieder erhöhen
  und die nächste Lastspitze erneut kürzen.
- Außerdem muss die Erhöhung mindestens 500 W betragen, oder danach müssen noch mindestens
  500 W bis zur Grenze frei bleiben (`GRID_CHARGE_STEP_W`).

Der Speicher wird in jedem Zyklus (alle 5 s) geregelt, das Regelintervall bremst nur die Wallbox.
Bei 5 kW geplantem Netzladen knapp über der freien Leistung und einer
gleichverteilt um ±300 W (±800 W) schwankenden Hauslast ändert sich die Ladeleistung so etwa
33-mal (37-mal) pro Stunde statt etwa 195-mal (450-mal) ohne Haltezeit. Dafür bleibt nach
einer Kürzung bis zu 5 Minuten Ladeleistung ungenutzt.

Für Fahrzeuge beim Schnell- und Planladen gilt dieselbe Haltezeit (`vehicle_within_import_limit`):
Kürzen, Stoppen und der Wechsel auf eine Phase wirken sofort. Hat die Grenze die Ladeleistung
verändert, folgen Erhöhung und Neustart frühestens 300 s später und bleiben 300 W unter der Grenze
(`VEHICLE_IMPORT_MARGIN_W`). Der Abstand gilt nur zur Netzbezugsgrenze: Ist genug Leistung frei, lädt
das Auto wieder mit voller Leistung. Hat die Grenze auf eine Phase gekürzt, kommen drei Phasen beim Schnell- und
Planladen frühestens nach 15 Minuten zurück (`THREE_PHASES_HOLD_S`), weil jeder Wechsel das Laden
unterbricht. Bei im Mittel 4,5 kW freier Leistung, 4,14 kW dreiphasiger Mindestleistung und einer um
±800 W schwankenden Hauslast startet die Wallbox so in der Simulation etwa 12- bis 16-mal statt rund
100-mal oder öfter pro Stunde. Dafür lädt das Auto nach einer einzelnen kurzen Lastspitze bis zu
15 Minuten einphasig. Wurde das Fahrzeug nicht von der Grenze eingeschränkt, folgt es dem Plan ohne
Haltezeit.

Die Haltezeiten beginnen mit der Kürzung, beim Wechsel auf eine Phase also schon vor dem Umschalten.
Maßgeblich ist die zuletzt befohlene Leistung, auch wenn die Wallbox ihre Freigabe erst später
meldet. Ist auch ihr Leistungswert noch älter als der letzte Befehl, kürzt die Regelung das eigene
Laden bis zu 90 s lang (`VEHICLE_READING_WAIT_S`) nicht, nur weil der Netzzähler es schon enthält;
liegt der Netzbezug über der Grenze, kürzt sie sofort. Bei einer Wallbox, die nur ein- und
ausschalten kann, zählt ihre volle Leistung, sobald der Plan sie einschaltet. Stoppt die Grenze sie
weniger als 5 Minuten nach dem Start, startet sie erst nach 15 statt 5 Minuten wieder
(`SHORT_CHARGE_HOLD_S`), sonst würde eine schnell schwankende Hauslast nahe der Grenze das Schütz alle
paar Minuten für wenige Sekunden Laden schalten. In der Simulation (17.250 W Grenze, 5,9 kW ± 800 W
Hauslast alle 5 s) sind es so etwa 4 statt 11 Starts pro Stunde. Dafür wartet das Auto auch dann bis zu
15 Minuten, wenn vorher wieder genug Leistung frei ist.

## Einspeisesperre bei negativem Preis

Solange der Einspeisepreis negativ ist, soll die Anlage nichts ins Netz einspeisen. Die
Energiezentrale liest dafür den Einspeisetarif aus EOS (feste Vergütung oder die Preisreihe
`feed_in_tariff_wh`, nicht den Strombezugspreis) alle 5 Minuten, solange der Speicher geregelt
wird (auch im Probebetrieb). Ist der Preis im aktuellen Zeitabschnitt negativ, oder beginnt in
den nächsten 120 Sekunden ein negativer Abschnitt (der Speicher-Baustein braucht Zeit zum
Umschalten), trägt der Speicherbefehl `export_allowed=False`; ein geplantes Entladen ins Netz
wird zu `limits`. Die Sperre endet am ersten Abschnitt, der nicht negativ ist. Bei einer festen
Vergütung sperrt sie nur, wenn diese nach Abzug der in EOS eingetragenen Einspeisegebühr negativ ist.

- Ein Speicher-Baustein, der die Einspeisung sperren kann (derzeit `solarassistant`), setzt dafür
  seine Einstellungen. Alle anderen Bausteine bekommen den Befehl nie; das Panel zeigt dann den
  Hinweis, dass die Sperre nicht möglich ist.
- Option **Einspeisung bei unbekanntem Einspeisepreis** (Konfigurieren → Netzgrenzen): `allow`
  (Vorgabe) speist weiter ein, `block` sperrt, solange EOS für den Zeitpunkt keinen Preis hat.
  Eine fehlgeschlagene Abfrage behält die zuletzt gelesene Reihe, solange sie den Zeitpunkt abdeckt.
- Die Diagnose zeigt den Zustand als `export_block` (`off`, `negative_price`, `price_unknown`,
  `unsupported`); das Panel zeigt dazu einen Hinweis, das Log eine INFO-Zeile je Wechsel.
- Im Probebetrieb zeigt der aufgezeichnete Befehl `export_allowed=False`; geschrieben wird nichts.

## Speichergrenzen

Mindest- und Maximal-SoC werden unter Panel → Einstellungen → Hausspeicher oder
über die zugehörigen Zahlenentitäten eingestellt. Mindest-SoC muss kleiner als
Maximal-SoC sein; gültiger Gesamtbereich ist 0–100 %. Lokale Regelung und EOS
verwenden dieselben gewünschten Grenzen.

Beim Speichern beziehungsweise Ändern der Zahlenentitäten werden die Werte auch
im Lesemodus an `devices.batteries.<battery_resource>` in EOS übergeben und
zurückgelesen. Ein eigener Status im Panel und ein Binärsensor zeigen die
Bestätigung. Die Geräteansteuerung wird dadurch nicht aktiviert. Bestehende
EOS-Grenzen werden ohne diese ausdrückliche Übergabe nicht automatisch übernommen.

Gespeicherte Vorgaben werden nach Neustarts weiter synchronisiert. Bei Fehlern
erfolgt nach 30 Sekunden ein weiterer Versuch; bestätigte Werte werden alle
60 Sekunden überprüft und bei externen Abweichungen wiederhergestellt. Andere
Batterieparameter und Geräte bleiben erhalten. Die nächste EOS-Optimierung
erstellt den Plan unter Berücksichtigung der geänderten Konfiguration.

## Alltagsplanung

Unter **Auto → Ladeplanung** stehen PV-Überschussladen mit eigenem PV-Ziel,
Schnellladen mit Standard-/Schnellladeziel und automatische Phasenwahl. Schnellladen
wird nach Neustart nicht automatisch wieder eingeschaltet. Die Liste mit bis zu
32 Ladezielen je Fahrzeug enthält einmalige oder wiederkehrende Abfahrten,
jeweils mit eigenem Ziel-SoC und Aktivschalter. Beim Löschen wird eine Bestätigung
abgefragt; Änderungen gelten nach dem Speichern. Das Backend wählt das nächste
aktive Ziel, bei gleichzeitigem Termin den höheren Ziel-SoC, und synchronisiert
es mit EOS. Ein abgelaufener Einzeltermin wird nicht automatisch gelöscht.

Einmalige Termine verwenden im API einen ISO-Zeitstempel mit Zeitzone. Im Panel
interpretiert das Backend die lokale Datumsauswahl in der Anlagenzeitzone.
Wiederkehrende Termine verwenden ebenfalls diese Zeitzone und Wochentage,
optional ergänzt durch gesetzliche Feiertage. Auch reine Feiertagspläne sind
möglich. Unter **Einstellungen** werden Bundesland und örtliche Feiertagsregeln
für Deutschland festgelegt; die Berechnung erfolgt lokal über `holidays`.
Allgemeine Speichergrenzen und E-Auto-Regelparameter gelten für alle Fahrzeuge.
Bestehende Einzelpläne werden beim ersten Speichern in die neue Liste übernommen;
danach erfolgt die Bearbeitung im Fahrzeugpanel anstelle der bisherigen nativen
Zeitplan- und Abfahrtsentitäten.

## Verlauf und Speicherung

Lokale Mess- und Modusdaten werden minütlich für zwei Tage in SQLite gespeichert.
InfluxDB 1.x ergänzt die letzten 24 Stunden; diese Verbindung ist optional.
Konfiguriere einen reinen Lesebenutzer. Zugangsdaten bleiben in der HA-Konfiguration
und werden weder an den Browser geschickt noch in Diagnosen ausgegeben.
Aktiviere die normale Home-Assistant-InfluxDB-Integration für die gewünschten
nativen Energiezentrale-Entitäten, wenn sie langfristig aufgezeichnet werden sollen.

Eigene Daten liegen unter `.storage/eos_energiezentrale/<config-entry-id>/`.
Sie werden bei Updates nicht aus dem HACS-Codeverzeichnis überschrieben und sind
Teil einer vollständigen HA-Konfigurationssicherung. Beim Entfernen der Integration
bleiben sie zur Wiederherstellung erhalten.

## Schreibbefehle zählen

Die Seite **Schreibbefehle** (`#writes`) zeigt, wie oft die Integration Einstellungen an Geräte
schickt. Der Zähler beobachtet nur: Er ändert weder, was geschrieben wird, noch wann. Ein Fehler
beim Zählen oder Speichern wird protokolliert (`write_monitor …`) und erreicht keinen Befehl.

Was zählt: ein Befehl, den das Gerät bestätigt hat oder erreicht haben kann (auch bei ausbleibender
Antwort). Abgelehnte oder nie gesendete Befehle und alles im Probebetrieb zählen nicht. Erfasst sind
die Wege über Home-Assistant-Entitäten, Modbus TCP (Deye, Huawei, Victron, Fronius), go-e und
NRGkick über ihre lokale API, OCPP (Ladeprofil, Ladestart, Messwert-Einstellungen; nie die
RFID-Kennung) und die Befehle an Haushaltsgeräte.

Nicht erfasst: Änderungen durch andere Programme, die App des Herstellers, Automationen oder
SolarAssistant selbst, das Schreiben nach EOS (kein Gerät) sowie Plugins mit eigenem Transport, die
`written` nicht aufrufen. Ruft Home Assistant einen Dienst für eine nicht verfügbare Entität auf,
ohne einen Fehler zu melden, wird der Befehl mitgezählt.

Wird eine Einstellung eines Speichers oder Wechselrichters an einem Tag (Ortszeit) öfter als 48 Mal
befohlen, steht einmal je Einstellung und Tag eine Warnung im Log (`write_monitor frequent_writes`).
Ein stündlicher Planwechsel erzeugt höchstens 24, mehr deutet auf flatternde Werte oder einen Wert,
der nicht ankommt. Keine Warnung gibt es für Wallboxen, Haushaltsgeräte und Einstellungen, die das
Gerät nur im Arbeitsspeicher hält. Bei Vorgaben, die am Gerät ablaufen und deshalb erneuert werden
müssen (Fronius über Modbus TCP: Lade-/Entladerate, Zeitbegrenzung und Steuermodus), zählen für die
Warnung nur geänderte Werte und Wiederholungen, die deutlich über die nötigen Erneuerungen
hinausgehen (Fronius: mehr als 408 Befehle am Tag). Dieser Zähler steht nur im Arbeitsspeicher und beginnt nach einem
Neustart neu.

Gespeichert werden Stundensummen (Stunde in UTC, Gerät, Einstellung, Anzahl, davon mit geändertem
Wert) für 400 Tage und die letzten 100 Befehle mit Wert, in `writes.sqlite3` im Datenverzeichnis der
Integration. Geschrieben wird höchstens einmal pro Minute und beim Entladen. Ist die Datei gesperrt,
wird später erneut gespeichert; ist sie beschädigt, ruht nur der Zähler, bis die Integration neu
geladen wird (Datei dann von Hand entfernen oder wiederherstellen). Nach einem Neustart gilt der erste
Befehl je Einstellung als geändert.

Die Hochrechnung pro Jahr verwendet die vollen Tage der letzten 30 Tage; der angebrochene erste Tag
und heute zählen nicht. Eine Haltbarkeit erscheint nur, wo ein Hersteller eine Zahl nennt: Deye nennt
für über Modbus geschriebene Einstellungen 1.000.000 Zyklen je Einstellung
([Auskunft des Deye-Supports](https://akkudoktor.net/t/43283)), nur ein geänderter Wert kostet einen.
Bei `solarassistant` ist das als Angabe von Deye gekennzeichnet, weil dort auch andere Wechselrichter
angeschlossen sein können. Die Diagnosedatei enthält die Summen je nummeriertem Gerät ohne Namen und
Werte.

## Anlagen-Check

Die Seite **Anlagen-Check** (Reiter **Check**, `#check`) wertet nur aus, was Home Assistant schon
speichert: die 5-Minuten-, Stunden- und Monatswerte des Recorders, die Solaranlagen des
Energie-Dashboards, die in EOS eingetragenen Anlagen, die [Energiezähler in EOS](de/setup.md) und das
Ergebnis der Prüfung der Messwerte. Sie
ändert keine Einstellung, sendet keinen Befehl, schickt keine Benachrichtigung und legt keine
Reparaturmeldung an.

Aufbau der Seite, von oben:

- **Kopf:** was die Anlage gespart hat (siehe [Ersparnis](#was-die-anlage-spart)), für den letzten
  Monat oder das ganze Jahr. Ohne diese Zahl fehlt der Kopf.
- **Vier Kacheln:** **Läuft alles?**, **Grundlast**, **Was wäre, wenn?** und **Mein Tarif**. Jede
  zeigt ihre wichtigste Zahl; ein Klick öffnet den Bereich darunter. Zuerst offen ist
  **Läuft alles?**, wenn der Check warnt, sonst **Was wäre, wenn?**.

**Läuft alles?** zeigt einen Ring mit einem Stück je Prüfung, je Solaranlage den Ertrag der letzten
12 Monate, je Befund eine Karte mit Text, meist einem passenden Bild und **Das ist bei mir so**,
**In Ordnung**, **Noch offen** und die offenen und zuletzt behobenen **Meldungen** mit dem Weg zu
**Alle Meldungen**.

Die Übersicht zeigt die Prüfung kurz als Karte, rechts die Ersparnis im Jahr (solange sie nicht
gemessen ist, die größte Ersparnis aus den Befunden); die Zahl am Reiter **Check** zählt die
Warnungen des Checks und die offenen Meldungen ab der Stufe Warnung.

Jede Prüfung endet in einem von drei Zuständen: **auffällig**, **in Ordnung** oder **noch nicht
prüfbar** (immer mit Grund). „Nicht prüfbar“ zählt nie als „in Ordnung“.

| Prüfung | Meldet, wenn |
|---|---|
| Messwerte des Hauses, Solarleistung in der Nacht | die bestehende Prüfung der Messwerte etwas findet |
| Speicher am Zähler (Teil der Solarleistung in der Nacht) | der Zähler einer Solaranlage an mindestens 5 Tagen auch im Dunkeln Ertrag zeigt und an mindestens 2 dieser Tage (zusammen 3 Stunden) tagsüber über der Eintragung in EOS liegt; nur als Hinweis |
| Tägliche Lücken | ein Sensor in den letzten 7 Tagen an mindestens 5 Tagen zur selben Zeit mindestens 10 Minuten lang fehlt |
| Aussetzer am Tag | ein Sensor in den letzten 7 Tagen mehr als dreimal bei Tageslicht ausfällt |
| Ausfall einer Solaranlage | eine Anlage an mindestens 3 Tagen in Folge bis heute höchstens 2 % ihres üblichen Tagesertrags (Mittel der 60 Tage davor) liefert oder keine Werte mehr sendet; begann das in einem Monat mit Schnee (November bis März, südlich des Äquators Mai bis September), erst ab 10 Tagen; immer als Warnung |
| Ertrag der Solaranlagen | eine Anlage gegenüber den anderen auf weniger als die Hälfte fällt und das bis heute anhält, jeder weitere Rückgang für sich; wird in den zwei Wochen danach fast nichts eingespeist (unter 2 % des Solarertrags), nur als Hinweis |
| Größe der Solaranlagen | die Spitzen deutlich über der Eintragung in EOS liegen (ab 1,2-fach) oder an sonnigen Sommertagen unter 40 % bleiben |
| Abregelung der Solaranlage | im letzten Jahr mindestens 1 % des Ertrags fehlte, weil weder Speicher noch Netz den Strom nahmen, oder das Haus nie einspeist und deshalb abgeregelt wird; als Warnung nur, was vermutlich nicht gewollt war und in den letzten 30 Tagen an mindestens 3 Tagen zusammen drei übliche Tageserträge kostete |
| Verbrauch nachts | die ruhigste Nachtstunde in der letzten Woche um mindestens 50 W und 20 % höher liegt als in den vier Wochen davor und, wenn dort mindestens 14 Nächte Werte haben, als in den vier Wochen vor diesen, und das in fast allen Nächten der Woche |
| Strom aus dem Netz trotz Speicher | nachts dauerhaft zwischen 50 und 300 W bezogen werden, obwohl der Speicher genug Ladung hat |
| Energiezähler in EOS | EOS für eine Energie mehrere Zähler zusammenzählt oder auf einen früheren Zähler der Energiezentrale wartet (beides als Warnung); EOS keinen Zähler für PV-Erzeugung oder Hausverbrauch hat, noch Sensoren der Energiezentrale selbst liest oder seine Zähler nicht für die Prognose nutzt (als Hinweis) |

Die **Energiezähler in EOS** werden alle 15 Minuten und sofort nach einer Auswahl neu bewertet, nicht nur
einmal am Tag; der Link am Befund führt zu **Einstellungen → EOS-Assistent**. In Ordnung sind auch ein
Zähler aus anderer Quelle und mehrere, die du mit **So lassen** bestätigt hast. Fehlende Zähler für
Netzbezug und Einspeisung meldet der Check nicht, weil EOS sie nur speichert, ebenso wenig einen fehlenden
Zähler, aus dem die gewählte Prognose nicht lernen kann. Zum Senden rät er nur, wenn die
Energiezentrale gerade mindestens einen der Werte misst; fehlt ihr ein Wert, den EOS zum Lernen von ihr
bekommen soll, ist die Prüfung **noch offen**. Ein ausgeblendeter Befund zu doppelten oder veralteten Zählern kommt wieder,
sobald sich die Zähler ändern. Antwortet EOS eine Zeit lang nicht, gilt der letzte Stand; hat es seit dem
Start noch nie geantwortet oder plant ein anderes Programm mit EOS, ist die Prüfung nicht möglich.

Fehlt bei allen Sensoren derselbe Zeitraum, gilt das als Neustart von Home Assistant. Der Vergleich
der Anlagen setzt aus, solange die Sonne mittags tiefer als 25 Grad steht (in Deutschland etwa von
November bis Mitte Februar); der Ausfall wird das ganze Jahr geprüft. Eine ausgefallene Anlage wird
nicht mehr mit den anderen verglichen und nicht auf eine zu kleine Spitze geprüft. Fehlen nach rund
acht Monaten ohne Ertrag die früheren Werte zum Vergleichen, steht sie unter **Noch offen**, nie unter
**In Ordnung**. Anlagen werden über den Namen den Einträgen in EOS zugeordnet.
Bleibt dabei genau eine Anlage ohne Eintrag und sind Einträge übrig, gehören diese zu ihr, etwa die
zwei Strings eines Wechselrichters. Weil einer davon auch zu einer Anlage gehören kann, die im
Energie-Dashboard fehlt, gilt für sie nur die obere Grenze. Bei den anderen Anlagen heben diese
Einträge die obere Grenze dann noch an, falls der Name einen String übersehen hat, aber höchstens
bis zum Doppelten ihrer eigenen Eintragung.

Die Größe der Solaranlagen heißt erst „in Ordnung“, wenn auch die untere Grenze geprüft ist: an den
30 sonnigsten Tagen von April bis September aus den letzten 90 Tagen. Von Dezember bis April liegen
dafür zu wenige Sommertage zurück, dann ist die Größe noch nicht prüfbar. Zu hohe Spitzen werden
das ganze Jahr gemeldet. Die Tage, an denen ein Speicher am selben Zähler mitgezählt hat, bleiben
beim Vergleich und bei der Größe außen vor. Speist das Haus nichts ein, liefert eine Anlage nur, was
Haus und Speicher aufnehmen: Bleibt sie dabei unter den 40 %, ist ihre Größe nicht prüfbar.

Was eine **abgeregelte** Anlage nicht liefert, misst kein Zähler; die Seite schätzt es aus den
Stundenwerten des letzten Jahres und nennt jede Menge geschätzt und jede Ursache vermutet. Belegt wäre
die Abregelung nur, wenn der Wechselrichter sie selbst meldet; das liest bisher kein Geräte-Plugin aus.
Als abgeregelt gilt eine helle Stunde, in der der Speicher ruht, aus dem Netz nichts kommt und nichts
hineingeht und die Anlage nur liefert, was das Haus gerade braucht, und das mindestens drei Stunden in
Folge. Hat das Haus eine zweite Solaranlage, die weiterläuft, genügen zwei Stunden, in denen die erste
deutlich weniger liefert als sonst. Was möglich gewesen wäre, ergibt sich aus derselben Uhrzeit der drei
Wochen davor und danach und aus dem Wetter: dem Ertrag der anderen Anlagen, dem deutschen Solarstrom
(nur mit Börsenpreisen) oder den freien Stunden desselben Tages. Die Schätzung ist vorsichtig; kurze
Abregelungen und Tage mit wenig davon fehlen, ebenso, was über der vollen Ladeleistung des Speichers
liegen blieb. **Unklar** heißt es, wenn an mehr als zehn Tagen stundenlang genau so viel Solarstrom kam,
wie das Haus brauchte, und nichts sagt, was möglich gewesen wäre, oder wenn das Haus nie einspeist und
der deutsche Solarstrom zum Vergleich fehlt. Dann steht keine Menge da, auch keine null. **Vermutlich
gewollt** ist, was auf Stunden mit einem Börsenpreis von null oder darunter fiel, und in einem Haus, das
nie einspeist, das Abregeln bei vollem Speicher. **Vermutlich nicht gewollt** ist der Rest, etwa wenn
der Speicher keine Messwerte schickte, trotz Platz nicht lud oder die Einspeisung ausblieb. Die Karte
zeigt beides je Woche und die fünf größten Zeiten mit dem Grund. Zeigt eine von mehreren Anlagen länger
als von einem Abend zum nächsten kein Lebenszeichen, gilt sie als ausgefallen oder verschneit und nicht
als abgeregelt. Auch Tage, an denen das Haus dabei mehr als doppelt so viel nahm wie sonst, zählen
nicht: Dort hat wohl ein Heizstab oder das Auto den Überschuss genommen. Regelt ein solches Haus
außerdem ab, kommt eher zu wenig heraus. Stunden, in denen ein Zähler stehen blieb, bleiben außen vor.
Nicht erkannt werden eine feste Einspeisegrenze (etwa 60 %) und eine Anlage, die mit einer weiter
einspeisenden am selben Zähler hängt. Nicht prüfbar ist es ohne Einspeisung im Energie-Dashboard, mit
Zählern, die nur ganze Kilowattstunden zeigen, und wenn ein Solarzähler mit mindestens einem Viertel des
Ertrags auch nachts zählt: Dann hängt ein Speicher hinter den Modulen, dessen Laden wie Abregeln
aussieht. Das Ergebnis kommt aus der Rechnung für **Was wäre, wenn?** und steht nach deren erstem Lauf
da.

Richtung und Neigung aus EOS gehen in den Vergleich der Anlagen und in die Größenprüfung ein: Was
allein an der Jahreszeit liegt, etwa ein Norddach oder eine steile Fläche im Herbst, ist kein Befund.
Diese Rechnung kann Warnungen nur wegnehmen. Ohne Richtung und Neigung oder bei Modulen, die der
Sonne folgen, bleibt es beim einfachen Vergleich.

Damit normales Verhalten keine Meldung auslöst, gilt außerdem:

- Viele Wechselrichter liefern nachts keine Werte. Beim Solarsensor zählt eine Lücke deshalb nicht,
  wenn sie eine dunkle Stunde oder die zwei Stunden davor oder danach berührt, auch dann nicht, wenn
  er tagelang ganz fehlt.
- Als Spitze zählt nur eine Stunde, deren Nachbarstunden je mindestens ein Viertel davon liefern.
  So zählt ein Portal nicht, das den Tagesertrag auf einmal bucht. Zeigt ein Zähler nur ganze
  Kilowattstunden, darf eine Stunde außerdem eine Kilowattstunde darüber liegen.
  Hat eine Anlage Ertrag, aber keine einzige solche Stunde, ist ihre Größe noch nicht prüfbar.
- Ist in EOS eine Wechselrichterleistung unter der Modulleistung eingetragen, gelten die 40 % für
  diese kleinere Leistung.
- Ein Tag, an dem Home Assistant gar nichts aufgezeichnet hat, zählt beim Ausfall weder dafür noch
  dagegen.
- Wurde in den Tagen eines Ausfalls fast nichts eingespeist, nennt die Warnung außerhalb der Monate
  mit Schnee auch das Abregeln bei vollem Speicher als möglichen Grund.
- Schwanken die Nächte stark, etwa durch elektrisches Heizen, ist der Verbrauch nachts nicht prüfbar.
  Stunden, in denen der Speicher lädt, zählen nicht.
- Die Heizzeit wird nur im Oktober und November als möglicher Grund genannt (südlich des Äquators
  im April und Mai).

Der Bereich **Grundlast** zeigt einen ruhigen Tag (Median je Stunde aus den 14 ruhigsten Nächten
in Folge der letzten 90 Tage, ab 10 Nächten), was davon immer läuft, wie viele Kilowattstunden das im
Jahr sind und, mit einem Jahr Messwerte, welcher Teil des Verbrauchs. Drei Möglichkeiten:

- **Weniger verbrauchen:** Der Schieberegler rechnet ab 10 W bis höchstens 200 W aus, was eine
  Ersparnis rund um die Uhr im Jahr bringt; als Geld zählt nur der Anteil, der aus dem Netz kommt.
  Läuft weniger als 100 W immer, oder brächte 50 W weniger unter 20 € im Jahr, steht dort, dass kaum
  etwas zu holen ist.
- **Dauernd einspeisen:** welcher Anteil einer gleichbleibenden Leistung zwischen 100 und 1.200 W im
  Haus bleibt, etwa aus einem Balkonspeicher, gerechnet mit den 5-Minuten-Werten des Hausverbrauchs.
- **Balkonsolar:** welcher Anteil einer Balkonanlage mit 400 bis 2.000 Wp (höchstens 800 W
  Einspeisung) das Haus direkt nutzt, wenn es sonst keine Solaranlage hat.

Beim Netzbezug trotz geladenem
Speicher steht die Summe im Jahr (aus den letzten 30 Tagen) auf der Karte des Befunds. Geld steht nur
als Spanne von plus und minus 30 Prozent; als Ersparnis oben auf der Seite, auf der Übersicht und beim
Netzbezug erst ab 20 € im Jahr. Ohne Strompreis stehen Kilowattstunden.

Elektrisches Heizen läuft in jeder Winternacht mit und soll den Dauerverbrauch nicht hochtreiben.
Außerhalb von Mai bis September (südlich des Äquators November bis März) zählen darum die ruhigsten
Nächte der warmen Monate des letzten Jahres, wenn sie klar darunter liegen; die Prüfung liest dafür
den Hausverbrauch über ein Jahr. Darunter steht dann, was zurzeit nachts läuft, meist wegen der
Heizung. Ohne warme Messwerte und ohne eingetragenen Sensor der Wärmepumpe steht dort, dass
elektrisches Heizen mit drinsteckt.

Geprüft wird fünf Minuten nach dem Start, dann einmal am Tag und beim Öffnen der Seite, wenn der
Stand älter als eine Stunde ist. Lag dabei die Prüfung der Messwerte noch nicht vor, etwa kurz nach
einem Neustart, oder fehlte noch die Rechnung für das Jahr, wird schon nach einer Stunde erneut
geprüft, und beim Öffnen der Seite, sobald deren Ergebnis da ist. **Das ist bei mir so** blendet
eine Meldung aus, bis sie sich ändert: Ein weiterer Rückgang oder Ausfall derselben Anlage
erscheint als neue Meldung, derselbe, den mehr Daten bis zu 21 Tage früher oder später datieren,
bleibt ausgeblendet. Gespeichert wird nur die Kennung der ausgeblendeten Meldung
(`plant_check.json` im Datenverzeichnis der Integration).

### Was die Anlage spart

Die Zahl im Kopf ist gemessen: Was der Verbrauch ohne Solar und Speicher zum Preis jeder Stunde gekostet
hätte, minus dem, was Bezug und Einspeisung tatsächlich gekostet haben, gerechnet mit dem heutigen
Tarif. Verkauft der an der Börse, ist die Gebühr dafür abgezogen (anteilig nach Tagen), denn ohne die
Anlage gäbe es sie nicht; die Minderung nach §14a zählt nicht mit, die bekommt man auch für Wallbox oder
Wärmepumpe. Ist der Tarif unbekannt, oder folgt er außerhalb Deutschlands der Börse, gilt als fester
Preis das Mittel der eigenen aufgezeichneten Preise des letzten Jahres, ohne genug Preise (72 Stunden)
35 ct; das steht dabei. War der Strom mit der Anlage teurer, etwa in einem dunklen Monat durch die
Gebühr oder die Verluste des Speichers, steht das genauso da. Hat im gezeigten Zeitraum laut
Anlagen-Check ein Solarzähler einen Speicher als Ertrag mitgezählt, steht darunter, dass die Zahl etwas
zu hoch ist, bis der Befund ausgeblendet wird.

### Was wäre, wenn? und Mein Tarif

Beide Bereiche rechnen mit den Stundenwerten des Energie-Dashboards (Netzbezug, Einspeisung, Solar,
Speicher) der letzten 365 Tage; dafür müssen mindestens 90 Tage vorliegen und davon drei Viertel
gemessen sein. Lücken bis zu einem Tag werden verteilt. Tage mit längeren Lücken oder unmöglichen
Werten ersetzen gute Tage daneben: die erste Hälfte einer solchen Zeit die Tage davor (rückwärts),
die zweite die Tage danach, jeden nur einmal. Unter 335 Tagen steht nirgends „im Jahr“, sondern „in N
Monaten“, ohne Empfehlung und ohne Jahre bis zur Bezahlung. Fehlt etwas, sagt der Bereich, was.
Kleine Widersprüche zwischen den Zählern, etwa bei Zählern in ganzen Kilowattstunden oder bei
verspäteten Werten, gleichen die Nachbarstunden aus; ein Tag fällt erst weg, wenn mehr als 15 %
seiner Energie (mindestens 1 kWh) nicht passen. Reichen die Tage vor allem deshalb nicht, heißt es,
dass die Messwerte nicht zusammenpassen, mit dem Weg zum Energie-Dashboard. Geht fast der ganze
Solarstrom ins Netz (Volleinspeisung), rechnet die Seite nicht. Liegt der Verbrauch an mehr als jedem
vierten sonnigen Tag mittags deutlich unter dem der Nacht, weist sie darauf hin, dass im
Energie-Dashboard wohl eine Solaranlage fehlt, etwa am Balkon.

- **Was wäre, wenn?** plant jede Stunde mit 0 bis 8 kWp mehr Solar und 0 bis 15 kWh mehr Speicher
  und zeigt den Unterschied zum heutigen Stand beim gewählten Tarif, was ein Speicher je nach Größe
  bringt und an wie vielen Tagen der heutige zu klein war (mit gewähltem Solar: wie oft er mit der
  größeren Anlage zu klein wäre). Aus den Kosten ergibt sich, nach wie vielen
  Jahren sich eine Vergrößerung bezahlt hat; die Regler beginnen bei der, die sich am schnellsten
  bezahlt (mindestens 20 € im Jahr, höchstens 20 Jahre). Neue Module liefern je kWp so viel wie die
  eigenen, solange die eingetragene Leistung dazu passt (600 bis 1.300 kWh je kWp im Jahr, außerhalb
  Deutschlands bis 2.000, in kürzerer Zeit entsprechend; wo nichts eingespeist wird, auch weniger).
  Sonst rechnet die Seite mit 950 kWh je kWp im Jahr, verteilt wie der Ertrag der eigenen Anlage, ohne
  eigene wie der deutsche Solarstrom (nur mit Börsenpreisen; ohne beides gibt es den Regler nicht).
  Zählt laut Anlagen-Check ein Solarzähler auch einen Speicher mit (auch bei ausgeblendetem Befund),
  richten sich neue Module nur nach den übrigen Zählern und ihrer eingetragenen Leistung; gibt es keine
  übrigen, nach dem deutschen Solarstrom (nur mit Börsenpreisen, sonst wie ohne Befund).
  Eine Anlage bis 2 kWp, etwa am Balkon, sagt über ein Dach wenig: Mit Börsenpreisen rechnet die Seite
  dann mit den 950 kWh, verteilt wie der deutsche Solarstrom. Neue Module bekommen ihre eigene
  Einspeisevergütung; mit mehr Solar gilt für jede eingespeiste Kilowattstunde das nach Leistung
  gewichtete Mittel aus heutiger und neuer. Der Planer kennt Wetter und Preise im Voraus: In der Praxis
  spart die Anlage etwas weniger, und mehr Speicher bringt eher etwas mehr, weil er auch Fehler der
  Prognose auffängt.
  Verglichen werden die Stromkosten: Netzbezug mal Preis minus Einspeisung mal Vergütung, heute und
  danach, bei gleichem Verbrauch, gleicher Sonne und gleichen Preisen. Beide Speicher beginnen und enden
  leer. Kostet etwas mehr als heute, steht das auch so da. Der Speicher arbeitet zwischen der unteren
  und der oberen Ladegrenze und mit den Leistungen aus den Einstellungen (Laden, Entladen, dazu die
  Netzladeleistung aus EOS); mehr Kilowattstunden ändern daran nichts. Was doppelte Leistung statt mehr
  Kilowattstunden brächte, steht unter **So wird gerechnet**, ebenso, welche Werte fehlen und angenommen
  sind. Ein erster Speicher ist in der Rechnung in zwei Stunden voll (2,5 bis 10 kW, 10 bis 100 %
  nutzbar). Der Planer lädt und entlädt nur, wenn es mehr als 1 ct je kWh bringt. Dieser Cent lenkt den
  Plan und steht in keinem Betrag.
  Was der Speicher tun soll, richtet sich nach den Einstellungen und dem, was er bisher tat, und lässt
  sich unter **Annahmen ändern** wählen: nur Solarstrom laden, auch aus dem Netz laden, nur Solarstrom
  laden und auch verkaufen, oder aus dem Netz laden und verkaufen. Ohne Verkauf an der Börse verkauft er
  nie. Lädt er aus dem Netz und verkauft auch, rechnet die Seite mit dem reinen Börsenpreis: Für Strom
  aus so einem Speicher gibt es keine Marktprämie (§ 19 Abs. 3a EEG), und weil ein einzelner Zähler ihn
  nicht vom übrigen Solarstrom trennt, zählt sie vorsichtshalber auch dafür nicht. Sonst kommt sie dazu,
  in einem Haus ohne Speicher also immer. Darf der Speicher beides, zählt für alle Größen die der beiden
  Arten zu verkaufen, mit der das heutige Haus in der ganzen Zeit weniger zahlt; ohne Speicher
  entscheidet ein neuer mit 5 kWh. Die Abgaben, die es ab Oktober 2027 für verkauften Netzstrom
  zurückgibt, fehlen in der Rechnung. Wer das Laden aus dem Netz wählt, obwohl EOS keines erlaubt,
  bekommt es mit der Ladeleistung gerechnet. Darf ein Haus nicht einspeisen, bleibt der Überschuss
  ungenutzt, an der Börse der von Stunden mit negativem Preis; für 0 ct einspeisen darf es dagegen und
  verliert dabei nichts.
  **Was sich dabei ändert** stellt heute und danach nebeneinander: Netzbezug, Einspeisung, ungenutzter
  Solarstrom und was der Speicher abgibt, im Ganzen und je Kilowattstunde Größe, dazu die Stunden über
  95 % Ladung. Das ist aus dem Plan gerechnet, nicht gemessen. Wie schnell ein Speicher altert, hängt
  auch von Zellart, Alter und Temperatur ab, und ruhend altert er ebenfalls; die Seite kennt das nicht
  und nennt deshalb dafür keinen Betrag.
  Abgeregelter Solarstrom (siehe oben) zählt als vorhanden mit, denn ein größerer Speicher hätte ihn
  aufnehmen können; darunter steht, wie viel es geschätzt war, oder dass es unklar ist. Nur die Probe
  gegen den Zähler und die Ersparnis im Kopf bleiben beim Gemessenen. Speist ein Haus nie ein und wird
  es deshalb abgeregelt, bringt Überschuss dort nichts (0 ct Einspeisevergütung, änderbar). Wie viel an
  den meisten Tagen fehlt, sagen dort nur die in EOS eingetragene Leistung und der deutsche Solarstrom
  (nur mit Börsenpreisen). Fehlt eines davon oder hängt ein Speicher hinter den Modulen, sagt die Seite
  das und zeigt für Speicher weder Regler noch Zahl. Steht im Energie-Dashboard keine Einspeisung, weist
  sie darauf hin, denn dann zählt jeder Überschuss als Verbrauch.
- **Mein Tarif** vergleicht die Stromkosten bei festem Preis, dynamischem Tarif, dynamischem Tarif mit
  Netzentgelt nach §14a (Modul 3, dazu die pauschale Minderung nach Modul 1) und mit Verkauf an der
  Börse (abzüglich Gebühr), dazu beim eigenen Tarif mit festen Uhrzeiten oder mit anderen Preisen am
  Wochenende diesen. Den eigenen Tarif liest die Seite aus den aufgezeichneten Preisen der letzten 3 bis
  60 Tage, eine Preisänderung ist nach wenigen Tagen erkannt; liefert der Preis-Sensor seit Monaten
  nichts, gilt der Tarif als unbekannt. §14a und Direktvermarktung gibt es nur in
  Deutschland. §14a empfiehlt die Seite nur mit etwas, das der Netzbetreiber dimmen kann (Speicher mit
  mehr als 4,2 kW Ladeleistung, Wallbox oder Wärmepumpe in der Energiezentrale, ein Modul nach §14a in
  der Einrichtung oder schon ein Tarif mit den Zeitfenstern); sonst steht sein Balken am Ende, und die
  Direktvermarktung rechnet mit dem einfachen dynamischen Preis. Die pauschale Minderung (Modul 1) hängt
  am Gerät, nicht am Tarif. Hat das Haus sie schon, ist sie in jedem Balken abgezogen: wenn der heutige
  Tarif die Zeitfenster hat (Modul 3 gibt es nur zusammen mit Modul 1), wenn die Einrichtung Modul 1
  oder 3 kennt oder nach einem Klick auf **Die bekomme ich schon**. Sonst steckt sie nur in den Balken
  mit §14a, und ein Tipp sagt, dass es sie meist auch ohne neuen Tarif gibt. Dafür muss das Gerät beim
  Netzbetreiber als steuerbar angemeldet sein; Geräte von vor 2024 können freiwillig wechseln. Der
  Stromanbieter muss die Minderung auf der Rechnung zeigen, aber nicht in jedem Fall weitergeben. Bei
  Modul 2 entfällt der Tipp. Günstiger nennt die Seite einen anderen Tarif erst ab 3 % der heutigen
  Kosten, mindestens ab 50 € im Jahr (in kürzeren Zeiten anteilig); sonst sagt sie, was der heutige
  gegenüber dem festen Preis spart, oder dass er passt. Bei Preisen, die sich stündlich ändern, lebt der
  Speicher davon, dass der Planer Wetter und Preise im Voraus kennt. Im Alltag fehlt ein Teil davon,
  angenommen sind 15 % dessen, was der Speicher bei diesem Tarif bringt, höchstens aber, was er dort
  mehr bringt als beim festen Preis (den Überschuss für den Abend aufzuheben, geht ohne Vorhersage). Mit
  Verkauf an der Börse ist es nie weniger als beim gleichen Preis ohne Verkauf. Um so viel weiter muss
  ein solcher Tarif gegenüber dem festen Preis vorn liegen, gegenüber einem anderen um den Unterschied;
  ohne Speicher entfällt das. Die Balken zeigen den Plan ohne diesen Abzug.
  Unter den Balken steht, was der Verkauf an der Börse dem heutigen Haus gegenüber der Vergütung bringt:
  der Erlös, was Strom aus dem Netz dafür mehr kostet und was höchstens bleibt, noch ohne die Gebühr.
  Das lässt sich neben die Abrechnung des Vermarkters legen, der seine Gebühr dort schon abzieht. Der
  Erlös enthält keine Umsatzsteuer; weist die Abrechnung welche aus, steht dort entsprechend mehr. Die
  Seite rechnet mit Stundenpreisen, abgerechnet wird nach Viertelstunden: Beim Verkauf kommt deshalb
  meist etwas mehr heraus. Dafür kennt der Planer Wetter und Preise im Voraus, im Alltag bleibt eher
  weniger. Solange niemand die Gebühr eingetragen hat, nennt die Seite ihre Annahme und einen anderen
  Tarif nur dann günstiger, wenn das auch ohne diese Gebühr stimmt; sonst sagt sie, dass es auf die
  Gebühr ankommt.
  Die üblichen Annahmen, alle änderbar: 35 ct fester Preis, 7,8 ct Einspeisevergütung heute (die von EOS,
  wenn dort ein gleichbleibender Satz steht), 7 ct für neue Module (0 ct, wenn heute nichts vergütet
  und nichts eingespeist wird), 18,5 ct Aufschlag auf den Börsenpreis, 125 € Minderung, 140 €
  Gebühr, je kWp 1.000 € mit vorhandener Solaranlage, sonst 1.400 €, und je kWh 300 € mit
  vorhandenem Speicher, sonst 500 € (eine erste Anlage braucht auch Wechselrichter, Gerüst und
  Anschluss). Erkannter Preis und Aufschlag ersetzen die üblichen.

**Börsenpreise** (nur in Deutschland) lädt die Integration erst nach einem Klick von
[SMARD.de](https://www.smard.de) der Bundesnetzagentur und danach einmal am Tag; dabei wird nichts von
der Anlage übertragen. **Nicht mehr laden** löscht sie wieder. Ein dynamischer Tarif ist ohne sie
nicht berechenbar. Ohne eigene Solaranlage und ohne diese Preise kennt die Seite die Sonne nicht und
sagt dann nicht, dass alles passt. Ist in Home Assistant kein Land eingestellt, gilt die Zeitzone
Europe/Berlin als Deutschland.

Gerechnet wird zehn Minuten nach dem Start, dann einmal am Tag, nach geänderten Annahmen oder
Börsenpreisen sofort. Gibt es noch kein Ergebnis des Anlagen-Checks, startet er zuerst, und die
Rechnung wartet bis zu fünf Minuten darauf. Die Rechnung läuft im Hintergrund und ändert nichts an
der Anlage. Gespeichert werden Annahmen, die Zustimmung zu den Börsenpreisen und das letzte Ergebnis
(`what_if.json` im Datenverzeichnis der Integration).

## Sprache

`auto` übernimmt die Frontend-Sprache von Home Assistant; nicht unterstützte
Sprachen fallen auf Englisch zurück. Inbetriebnahme-Option: `auto`, `en`, `de`, `es`.
Panel-Sprachdateien liegen in `energy/i18n`, native Dialog- und Entitätstexte in
`translations`. Weitere Sprachen ergänzen beide Bereiche, die Sprachauswahl
(`LANGUAGES` in `const.py`), die Startmeldungen in `frontend/src/utils/startupMessages.ts`
und Tests. Deutsch, Englisch und Spanisch (`es`) werden vollständig gepflegt; die Tests
verlangen für alle drei dieselben Schlüssel. Englisch bleibt der Rückfall.


## EOS wird von außen geplant

Die Option `eos_planning` (`own`, Vorgabe, oder `external`) legt fest, wer EOS versorgt.
Bei `external` (`energy/sdk/planning.py`) schreibt die Energiezentrale nichts nach EOS und
startet keine Planung: `EOS.writable()` in `energy/adapters/eos_api.py` lehnt jeden Schreibzugriff
mit dem festen Grund `eos_external_planning` ab, die Aufrufer überspringen ihn vorher
(`Controller.external_eos()`, `bridge/eos_sync.py`, `bridge/appliances.py`,
`energy/eos/measurements.py`); die Einrichtung (`EOSSetup.preview`/`apply`) und `guided.run`
lehnen ab. Der Profil-Editor (`energy/adapters/eos_profiles.py`) bleibt unverändert. Fahrzeug
und Haushaltsgeräte folgen allein dem Plan (`vehicle_plan_ready`, `Appliances._follow_plan`);
siehe [Steuerung](de/control.md#eos-wird-von-außen-geplant).

## Probebetrieb

Je Bereich (`battery`, `vehicle`) lässt sich neben Aus und Ein ein Probebetrieb wählen:
die Regelung rechnet vollständig und schreibt nichts, die gewünschten Befehle landen
in einem Ringpuffer (100 je Bereich, nur im Arbeitsspeicher) und im Diagnosesensor
`shadow_battery` bzw. `shadow_vehicle`. Der Probebetrieb steht getrennt in
`control_shadow.json`; `control_scope.json` zeigt den Bereich als aus, eine fehlende
oder defekte Datei bedeutet aus. Beschreibung, Vergleich und Umstieg stehen in der
[Steuerung](de/control.md#probebetrieb-mitrechnen-ohne-zu-schreiben).

Technisch hält der Adapter je Bereich Schreibzugriffe zurück
(`energy/control/shadow.py`); Treiber, Bestätigungen und Wiederholungen bleiben
unverändert und warten im Probebetrieb nicht. Plugins mit eigener Verbindung
(`writes_via_home_assistant` nicht gesetzt, siehe [PLUGINS.md](PLUGINS.md)) bieten
ihn nicht an. Ausnahme: ein Plugin mit `shadow_capable = True` fragt vor jedem eigenen
Schreibzugriff `self.ha.hold(schlüssel, wert)` und sendet nichts, solange es `True` liefert
(go-e). Haushaltsgeräte haben ein eigenes Feld `shadow` (`energy/control/appliances.py`):
bei `auto` aus wird der Start nur festgehalten (`ShadowState`, Bereich `appliances`).

## Persistente Steuerfreigabe

Ein- und Ausschalten der Energiesteuerung speichert die Freigabe separat in
`control.json` im Datenverzeichnis der Integration. Ein normaler HA-Stopp oder
Integrations-Reload gibt Geräte zurück, behält aber die gewünschte Freigabe.
Beim nächsten Start wartet eine gespeicherte Freigabe auf gültige Messwerte und
einen aktuellen EOS-Speicherplan, bevor Gerätebefehle wieder ausgeführt werden.
Der Wartezustand wird im Panel angezeigt. Regelfehler setzen die Freigabe dauerhaft
auf aus; ein Fehler beim Speichern wird sichtbar gemeldet.

Nach dem ersten Update auf diese Funktion die Steuerung einmal aktivieren, damit
die Freigabe gespeichert wird. Für eine Erstinstallation ohne gespeicherte
Freigabe bleibt der Lesemodus der Standard. Schnellladung wird weiterhin nicht
automatisch nach einem Neustart aktiviert.
