# Victron GX und Victron Venus MQTT / HACS

Ohne zusätzliche HA-Integration ist auch eine
[direkte Modbus-TCP-Anbindung](VICTRON_MODBUS.md) verfügbar.

## Offizielle Home-Assistant-Integration Victron GX

Für die offizielle [Victron GX-Integration](https://www.home-assistant.io/integrations/victron_gx/)
zuerst unter **Einstellungen → Geräte & Dienste → Integration hinzufügen → Victron GX**
das GX-Gerät verbinden. MQTT muss auf Venus OS aktiviert und vom HA-Host erreichbar
sein. Anmeldung, TLS und gegebenenfalls Token-Pairing übernimmt die GX-Integration;
in der Energiezentrale werden keine weiteren MQTT-Zugangsdaten benötigt.

Danach unter **Inbetriebnahme → Geräte → Gerät hinzufügen → Speicher/Hybrid-Wechselrichter**
das Plugin **Victron GX (Home Assistant official)** (`victron_gx`) auswählen.
Die tatsächlich vorhandenen Sensor-, Number- und Select-Entitäten dieses
GX-Integrationseintrags zuordnen. Die Entitäten werden je nach Hardware automatisch
entdeckt und können andere IDs als bei HACS haben. Die unten dokumentierten Felder,
Vorzeichen, Einheiten, ESS-Voraussetzungen und Grenzen gelten für beide Plugins.
Der Standard ist auch hier lesend, Steuerung wird ausdrücklich freigeschaltet.

GX stellt dieselben Venus-Messungen und Stellwerte über die Bibliothek
`victron-mqtt` bereit. Deshalb verwenden beide Plugins dieselbe geprüfte ESS-Logik,
ohne interne HA-Integrationsmodule zu importieren. EOS benötigt keine zusätzliche
Laufzeitabhängigkeit. Geprüfte Vertragsgrundlage: HA 2026.11 mit `victron-mqtt`
2026.10.3. Verfügbare Stellwerte hängen von Firmware und Hardware ab; ohne die
benötigten Number-/Select-Entitäten nur lesend betreiben.

**Wechsel von HACS zu GX:** Zuerst EOS-Steuerung ausschalten und die bestätigte
Rückgabe prüfen. Den bestehenden Geräteeintrag bearbeiten, das Plugin wechseln
und alle Entitäten sowie Rückgabewerte neu zuordnen. Plugin-Parameter werden beim
Wechsel bewusst nicht übernommen. Nicht beide Plugins für dieselbe GX-Anlage
gleichzeitig als zwei Speicher konfigurieren: Leistung, Kapazität und Regelung
würden doppelt erfasst. Andere vorhandene Geräte bleiben bestehen.

## Einrichtung

Das Speicher-Plugin **Victron Venus MQTT / HACS (Home Assistant)** (`victron_ha`)
verwendet Entitäten der [HACS-Integration von tomer-w](https://github.com/tomer-w/ha-victron-mqtt).
Diese Integration samt MQTT-Verbindung zu Venus OS muss bereits funktionieren.
Das Plugin benötigt weder einen weiteren MQTT-Zugang noch VRM-Zugangsdaten oder
zusätzliche Python-Abhängigkeiten. Für die offizielle Integration stattdessen
`victron_gx` auswählen; andere HACS-Projekte sind nicht geprüft.

Unter **Inbetriebnahme → Geräte → Gerät hinzufügen → Speicher/Hybrid-Wechselrichter**
das Plugin auswählen. Kapazität und zulässige Lade-/Entladeleistung des gesamten
GX-Systems eintragen. Zunächst bleibt **Enable ESS Mode 2 control** ausgeschaltet:
Messwerte werden eingelesen, Steuerungsfähigkeiten ausdrücklich nicht gemeldet.
Entitäts-IDs hängen von der HACS-Konfiguration ab; die folgende Tabelle beschreibt
die auszuwählenden Funktionen, keine festen Entity-IDs.

| Plugin-Feld | Victron-Messung / HACS-Funktion | Einheit / Bedeutung |
| --- | --- | --- |
| `soc` | System battery state of charge | %, erforderlich |
| `battery_power` | System `/Dc/Battery/Power` | W/kW, positiv beim Laden, negativ beim Entladen |
| `battery_voltage` | System battery voltage | V, bei Ladebegrenzung in A erforderlich |
| `grid` | Total grid power | W/kW, positiv bei Bezug, negativ bei Einspeisung |
| `solar` | Total PV power | W/kW, optional; gesamte AC- und DC-PV-Leistung |
| `house_total` | Total AC consumption | W/kW, optional; einschließlich Auto/Wärmepumpe |
| `inverter_ac` | Total signed inverter AC output | W/kW, optional; positiv bei Erzeugung |

Gesamtwerte auswählen, keine einzelne Phase und keine Energiezähler in kWh.
PV weder innerhalb der Anlage noch über weitere Geräte doppelt zählen. Eine
GX-Anlage mit mehreren intern geregelten Batteriemodulen **einmal** konfigurieren:
DVCC-Grenzen und Systemmessungen betreffen die ganze Anlage. Getrennte GX-Systeme
können getrennte Geräte sein, benötigen aber eigene Entitäten und eine passende
lokale Netzmessung für ihren ESS-Regelkreis. EOS plant mehrere Batterien weiterhin
als gemeinsame, angenäherte Speicherressource.

Für den gemeinsamen Netzanschluss und direkten Hausverbrauch das Gerät als
**Netzquelle** markieren. Allgemeine Quellsensoren dürfen dann leer bleiben;
konfigurierte allgemeine Sensoren haben weiterhin Vorrang. Ein ausgewählter
direkter Hausverbrauch hat Vorrang vor der rechnerischen AC-Bilanz. Bei Ausfall
bleibt er unbekannt. Ohne direkten Hausverbrauch benötigt die Ableitung wie bisher
vollständige AC-Leistungen aller Geräte und Netzleistung.

## Optionale ESS-Steuerung

Voraussetzungen: Victron ESS im **Mode 2**, passende Firmware, schreibbare HACS-
`number`-Entitäten und korrekt eingerichteter Netzzähler. Der Adapter wechselt
nicht in Mode 3 oder „External control“. BMS-, DVCC- und Gerätegrenzen bleiben
maßgeblich. Dynamic ESS und konkurrierende Regler für dieselben Stellwerte abschalten.

**DVCC muss am GX eingeschaltet sein**, wenn `charge_limit` der Ladestrom in A ist: Ohne DVCC wirkt
diese Grenze nicht. Beim Netzladen begrenzt sie allein die Leistung; der Akku lüde sonst mit allem, was
Ladegerät und erlaubter Netzbezug hergeben. Das Plugin kann DVCC weder prüfen noch einschalten.

| Plugin-Feld | HACS-Funktion / Victron-Pfad |
| --- | --- |
| `ess_mode` | ESS **user mode** (`system_ess_batterylife_state`), nicht Hub4/`system_ess_mode` |
| `grid_setpoint` | AC grid power setpoint, `/Settings/CGwacs/AcPowerSetPoint`, W |
| `charge_limit` | Max charge current, `/Settings/SystemSetup/MaxChargeCurrent`, A; alternativ Max charge power, `/Settings/CGwacs/MaxChargePower`, W/kW |
| `discharge_limit` | Max inverter power, `/Settings/CGwacs/MaxDischargePower`, W/kW |

`ess_mode_option` muss zum rohen Select-Zustand passen:
`optimized_no_battery_life` oder `optimized_battery_life`. Das Plugin prüft den
Zustand vor Befehlen und verändert ihn nicht. BatteryLife kann EOS zusätzlich
begrenzen. Fehlen Stellwerte bei älterer Firmware/HACS, nur lesend betreiben.

Vor Aktivierung drei explizite Rückgabewerte setzen:

- `release_setpoint`: Netzsollwert in W, Vorgabe 50 W Bezug.
- `release_charge_limit`: zulässiger nativer Ladewert in der **Einheit der
  ausgewählten Entität**, beispielsweise 60 A, bei einer W-Entität entsprechend W.
- `release_discharge_limit`: zulässiger nativer Entladewert in W bzw. kW.

Diese Werte werden beim Zurückgeben an Victron bestätigt gesetzt, auch nach
Neustarts. Frühere Prozessdaten werden nicht vorausgesetzt. `-1` bedeutet bei
passenden Victron-Entitäten unbegrenzt; nur bewusst verwenden. Werte müssen zu
Min/Max und Schrittweite der Entitäten passen. Danach `control_enabled` einschalten.
Erzwungene Netzeinspeisung separat mit `grid_discharge_supported` freigeben.

EOS-Budgets und individueller SoC begrenzen Laden/Entladen. A-Ladegrenzen werden
mit frischer Batteriespannung umgerechnet und abgerundet. DVCC-Ladestrom begrenzt
auch Solar-Laderegler; ein AC-Ladebudget ist daher nicht immer gleichbedeutend mit
diesem DC-Strom. Der Netzsollwert berücksichtigt Netzleistung und aktuellen
Akku-Leistungsfluss. Jeder Schreibbefehl benötigt eine HA-Zustandsbestätigung,
bevor der nächste erfolgt. Unbestätigte Befehle und Rückgaben bleiben Fehler.

Darf der Speicher nicht entladen (EOS-Vorgabe, Mindestladestand oder Entladeleistung 0) und
bezieht das Haus Strom, ist der Netzsollwert **0 W**. Die Entladegrenze 0 wird vorher
geschrieben und bestätigt; sie verhindert das Entladen. Der aktuelle Bedarf des Hauses eignet
sich hier nicht als Sollwert: Sinkt die Last, könnte der Victron die Differenz bis zum nächsten
Befehl aus dem Netz in den Speicher laden, nach einem Absturz von Home Assistant auch dauerhaft.
Bei PV-Überschuss gilt weiter der berechnete Sollwert.

Beim Netzladen ist der Sollwert fest der **erlaubte Netzbezug**: die Netzbezugsgrenze `grid_limit_w`
oder die niedrigere Lastspitzenschwelle aus dem EOS-Plan, abzüglich der Leistung gleich startender
Haushaltsgeräte, höchstens das Maximum der Entität. Die Ladeleistung bestimmt allein der Ladestrom in
`charge_limit`. Ist dort eine Entität in W oder kW gewählt, gilt weiter der berechnete Sollwert: Ob diese
Grenze gegen einen hohen Sollwert hält, ist nicht gemessen. Der
GX misst selbst am Netzanschluss: Eine andere Hauslast braucht keinen neuen Wert in dieser dauerhaft
gespeicherten Einstellung, und würde der Bezug den Sollwert überschreiten, nimmt der GX Ladeleistung
zurück. Kann der Akku nicht laden, ist der Sollwert bei Netzbezug 0 W. In einer Speichergruppe gilt
weiter der berechnete Sollwert. Bei DC-gekoppelter PV gilt zusätzlich die Einschränkung aus
[Victron Modbus](VICTRON_MODBUS.md#grenzfälle-beim-netzladen).

**Ausfall während einer Netzladung:** Endet Home Assistant unsauber, reißt die MQTT-Verbindung ab oder
wird die Rückgabe nicht bestätigt, bleiben Sollwert und Grenzen am GX stehen, denn diese Einstellungen
verfallen nicht von selbst. Der Akku lädt dann mit der letzten Ladegrenze weiter, auch wenn die Hauslast
steigt, und entlädt nicht. Er lädt, bis er voll ist, denn den Höchstladestand der Energiezentrale
(`battery_max_soc`) kennt der GX nicht. Kann die Steuerung wieder schreiben, übernimmt sie.

Bei jedem Befehl senkt das Plugin zuerst Grenzen, schreibt dann den Sollwert und erhöht Grenzen zuletzt.
Bricht ein Befehl dazwischen ab, trifft so nie der hohe Sollwert des Netzladens auf eine gerade erhöhte
Ladegrenze.

DC-Leistung wird mit `charge_efficiency` und `discharge_efficiency` (jeweils
Standard 0,95) auf AC angenähert. Bei DC-gekoppelter PV und wechselnden Verlusten
bleibt die Energiebilanz eine Näherung. Bestätigte Sollwerte garantieren keine
physisch erreichte Leistung: BMS, Solarertrag, BatteryLife und Geräte begrenzen sie.

Zeitstempel bleiben erhalten: SoC höchstens 360 s, Akku-Leistung/Spannung 120 s,
ausgewählte Netz-/PV-/Hausmessungen hier 45 s alt. MQTT muss auch unveränderte Werte
regelmäßig neu melden. Retained-Zustände ersetzen keine aktuellen Berichte. Bei
veralteten/fehlenden Messwerten werden neue Steuerbefehle zurückgestellt; ein
MQTT-Ausfall kann auch die bestätigte Rückgabe verhindern. Geräteinterne Schutz-
und Watchdog-Funktionen bleiben erforderlich.

Der lokale Verlauf speichert normalisierte Lade-/Entladeleistungen. Ein alter
Influx-Verlauf mit einem vorzeichenbehafteten DC-Sensor ist keine historische
Quelle für zwei unabhängige AC-Leistungssensoren. Verhalten und HA-Konfiguration
sind mit simulierten Entitäten getestet; ein realer Hardwaretest steht aus.

Quellen: [HACS-Integration](https://github.com/tomer-w/ha-victron-mqtt),
[MQTT-Entitätsdefinitionen](https://github.com/tomer-w/victron_mqtt),
[Victron ESS Mode 2/3](https://www.victronenergy.com/live/ess:ess_mode_2_and_3).

## English setup notes

For the **official Victron GX integration**, configure it in Home Assistant first
(MQTT enabled on Venus OS), then select **Victron GX (Home Assistant official)**
(`victron_gx`) in the EOS device manager. Select that integration's actual entities.
Authentication/TLS remain managed by HA. Field mapping and ESS requirements below
apply to both plugins: they share the same Venus entity contract and control logic.
The inspected baseline is HA 2026.11 / `victron-mqtt` 2026.10.3. No additional EOS
runtime dependency is added. Missing controls mean read-only operation.

To migrate from HACS, disable EOS control and verify confirmed release first.
Change the existing device's plugin and reselect all entities and native release
values. Parameters are intentionally not copied across plugin changes. Never add
the same physical GX installation twice; this would duplicate power and capacity
and create competing controllers.

Install and configure tomer-w's Venus MQTT HACS integration first, then add
**Victron Venus MQTT / HACS (Home Assistant)** as a storage device. Select the
actual system SoC (%) and signed DC battery power (+ charge) entities. Optional
grid, PV and AC consumption entities replace general source sensors. Select
totals, avoid duplicate PV accounting, and mark the GX device as the common grid
source to expose its grid/direct consumption readings. General sensors take priority.

Read-only is the default. ESS Mode 2 control requires fresh grid power, the
optimized ESS user-mode select, AC grid setpoint (W), charge limit (A or W/kW),
and inverter power limit (W/kW). A-based charging also requires fresh voltage and
**DVCC enabled on the GX**: without DVCC the charge current has no effect, and while
charging from the grid it is the only limit, so the battery would take all that the charger
and the permitted import allow. The plugin can neither check nor enable DVCC.
Match `ess_mode_option` to the raw `optimized_no_battery_life` or
`optimized_battery_life` state. The adapter never changes ESS mode or enters Mode 3.
Disable competing controllers; older firmware may lack required controls.

Explicitly configure native charge/discharge limits to restore on release, in
each number entity's own unit, before enabling control. The release grid setpoint
defaults to 50 W import. All values must match entity bounds and steps. Restoration
also works after restart. Each write requires confirmation; stale telemetry blocks
new commands. Forced export requires a separate opt-in. DVCC also limits solar
charging. BMS, BatteryLife and hardware can constrain physically achieved power.

While discharging is blocked (EOS command, minimum SoC or zero discharge power) and the
house imports, the grid setpoint is 0 W. The discharge limit of 0 is written and confirmed
first and prevents discharging. With the current demand of the house as setpoint, a falling
load could charge the battery from the grid until the next command, or permanently after a
crash of Home Assistant. PV surplus still uses the calculated setpoint.

While charging from the grid the setpoint is fixed to the **permitted import**: `grid_limit_w` or the
lower peak shaving threshold of the EOS plan, less the power of household appliances about to start, at
most the maximum of the entity. The charge current in `charge_limit` alone decides on the charging power.
With an entity in W or kW the calculated setpoint still applies, because it has not been measured whether
that limit holds against a high setpoint. The GX measures the
grid connection itself: a changed house load needs no new value in this persistent setting, and the GX
lowers the charge when the import would exceed the setpoint. If the battery cannot charge, the setpoint
is 0 W while the house imports. A group of storages keeps the calculated setpoint. With DC-coupled PV the
limitation described for [Victron Modbus](VICTRON_MODBUS.md) applies as well.

**Outage during a grid charge:** after an unclean stop of Home Assistant, a lost MQTT connection or an
unconfirmed release, the setpoint and the limits stay on the GX, because these settings do not expire. The
battery then keeps charging with the last charge limit, even if the house load rises, and does not
discharge. It charges until it is full, as the GX does not know the maximum SoC of the Energiezentrale
(`battery_max_soc`). Control resumes as soon as it can write again.

Every command lowers limits first, then writes the setpoint and raises limits last. If a command fails in
between, the high setpoint of a grid charge never meets a charge limit that was just raised.

DC/AC efficiencies default to 0.95; powers are estimates, especially with DC-coupled
PV. SoC expires after 360 s, battery power/voltage after 120 s and grid/PV/consumption
after 45 s. Ensure MQTT refreshes unchanged values. A failed link may prevent
confirmed release; retain device-side protections. Configure one GX installation
once, including its internal battery modules. Separate GX installations need their
own entities and suitable local ESS meter boundaries. EOS still pools batteries
as one approximate planning resource. Tests use simulated entities; physical
hardware validation is outstanding.
