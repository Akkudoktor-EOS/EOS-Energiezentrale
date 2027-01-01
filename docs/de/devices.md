# Geräte

Speicher, Wechselrichter, Wallboxen, Fahrzeuge und Haushaltsgeräte anbinden.

[Startseite](../../README.de.md) · [Installation und Einrichtung](setup.md) · Geräte · [Steuerung](control.md) · [Verbrauch und Kosten](costs.md) · [Oberfläche](panel.md) · [Messwerte prüfen und Fehler beheben](troubleshooting.md)

## Hardware: Fronius-Speicher und NRGkick

Das direkte Fronius-Modbus-Plugin unterstützt bis zu acht Wechselrichter mit
eigenen IP-Adressen, Ports und Unit-IDs. An einem oder mehreren Geräten können
Batterien hängen; reine PV-Wechselrichter werden nur gelesen. PV und AC-Leistung
werden über alle Geräte summiert, der gemeinsame Netzanschlusszähler einmal
ausgelesen. Mehrere Batterien erscheinen als gemeinsamer Speicher mit
kapazitätsgewichtetem SoC und individuellen SoC-Grenzen bei der Steuerung.
Die Gesamtkapazität und konfigurierten Gesamtleistungsbudgets werden an die
vorhandene EOS-Speicherressource übergeben. Einrichtung und JSON-Beispiel stehen
unter [Mehrere Wechselrichter und Batteriespeicher](../PLUGINS.md#mehrere-wechselrichter-und-batteriespeicher).

Für **NRGkick Gen2** steht das Plugin **NRGkick Gen2 local JSON API**
(`nrgkick_local`) zur Verfügung. Es liest und steuert den NRGkick direkt über
dessen lokale API. Zusätzliche HA-Wallbox-Sensoren oder Steuerentitäten sind dafür
nicht erforderlich. Die JSON-API in der NRGkick-App aktivieren und im Plugin die
lokale API-Adresse eintragen. Das bestehende HA-Plugin `nrgkick` bleibt verfügbar.
Einrichtung, optionale Anmeldung und Phasenumschaltung sind unter
[NRGkick lokal](../PLUGINS.md#nrgkick-gen2-direkt-über-die-lokale-json-api) beschrieben.

Ein **mobiles Ladegerät an einer schaltbaren Steckdose** (etwa ein Juice Booster hinter
einem schaltbaren Hutschienenmodul) steuert das Plugin **Schaltbare Steckdose (Ein/Aus,
fester Ladestrom)** (`switched_socket`). Es braucht nur Schalter und Leistungssensor sowie
den am Ladegerät eingestellten Strom und die Phasenzahl als feste Werte; die Regelung
schaltet nur ein, wenn die volle Leistung gewünscht und möglich ist. Details unter
[Schaltbare Steckdose](../PLUGINS.md#schaltbare-steckdose-einaus-fester-ladestrom).

**OCPP-1.6J-Wallboxen** können sich direkt mit dem Plugin **OCPP 1.6J – direct
connection** (`ocpp`) verbinden. Das Plugin betreibt einen eigenen WebSocket-Port;
eine zusätzliche OCPP-Integration ist nicht erforderlich. Einrichtung, Anmeldung,
automatische Einrichtung der Wallbox und Voraussetzungen stehen unter
[OCPP direkt](../PLUGINS.md#ocpp-16j-direkt-anbinden).

Adapter-, Strom- und Phasengrenzen bestimmen die an EOS übermittelte maximale
Ladeleistung. Ist der NRGkick nicht erreichbar oder kein Fahrzeug angeschlossen,
wird das Auto ausgegraut und die Fahrzeugplanung deaktiviert. Speicher und andere
Fahrzeuge bleiben regelbar. Ein unbestätigter Ladestopp bleibt als Hinweis sichtbar;
beim Wiederverbinden werden Ladegrenzen und der gespeicherte Zeitplan übernommen.

Alternativ zur Fronius-Steuerung über zusätzliche HA-Entitäten steht das neue
Speicher-Plugin **Fronius GEN24 direct Modbus TCP** (`fronius_modbus`) zur Auswahl.
Es steuert direkt den GEN24 und liest SoC sowie Lade-/Entladeleistung ebenfalls
über Modbus. Zusätzliche Speichersensoren sind nicht erforderlich. Einrichtung,
DC-Leistungsdefinition und Rückgabe an die Automatik stehen in
[Hardware-Plugins](../PLUGINS.md#fronius-gen24-direkt-über-modbus-tcp).

Auch die Netzanschlussleistung kann dieses Plugin über den am GEN24 angebundenen
Primärzähler liefern (Gateway-Unit-ID üblicherweise 200). Dafür den Netzsensor unter
**Konfigurieren → Messwerte des Hauses** leeren. Allgemein gilt für Messwerte: Ein explizit
gewählter Sensor hat Vorrang; ohne Sensor kann ein Plugin mit entsprechender
Messfähigkeit einspringen. Fehlt beides, nennt das Panel die fehlende Konfiguration.
Ein vorübergehender Ausfall einer eingerichteten Quelle wird separat angezeigt.

Beim Plugin `fronius_modbus` können **PV-Leistung**, **Hausverbrauch** und
**Netzleistung** gemeinsam leer bleiben. PV kommt aus den PV-Kanälen; Hausverbrauch
wird aus der Summe der konfigurierten AC-Wechselrichterleistungen und dem
Netzanschlusszähler berechnet. Weitere Fronius-Wechselrichter unter
`additional_inverters` eintragen. Bei anderen, nicht erfassten Erzeugern einen
eigenen Hausverbrauchssensor verwenden. Gemeint sind aktuelle
Leistungen in W; ein kumulativer PV-Energiezähler in kWh ist hierfür nicht erforderlich.

Unter **Konfigurieren → Hardware-Treiber → Fahrzeugname** kannst du das Fahrzeug
benennen, beispielsweise `Mein ID.4`. Der Standard ist **E-Auto**. Der Name erscheint
im Stromfluss, auf der Fahrzeug-Detailseite, in der Modus-Zeitlinie und in den
zugehörigen Sensorbezeichnungen. Zulässig sind 1–60 sichtbare Zeichen; vorhandene
Installationen ohne diese Option verwenden automatisch E-Auto. Die Bezeichnung
ändert weder die EOS-Ressourcen-ID `ev1` noch die konfigurierten Quellsensoren.

Wähle als Speichertreiber **`fronius`** und als Wallbox-Treiber **`nrgkick`**.
Die zugehörigen HA-Integrationen müssen die Sensoren und Stellgrößen bereits
bereitstellen. Aktuell stehen diese beiden Typen im Einrichtungsdialog zur Auswahl.

Die Felder **Speicher-Entitäten (JSON)** und **Wallbox-Entitäten (JSON)** erwarten
ein JSON-Objekt. Wenn die Standard-Entitäten passen, genügt in jedem Feld:

```json
{}
```

Du kannst sämtliche Zuordnungen oder nur einzelne abweichende IDs angeben.
Verwende doppelte Anführungszeichen und keine Kommentare oder abschließenden
Kommas. YAML-Zeilen wie `soc: sensor.mein_sensor` gehören nicht in diese Felder.

**Vollständige Speicher-Zuordnung für Fronius / BYD:**

```json
{
  "mode": "select.byd_battery_box_premium_hv_storage_control_mode",
  "soc": "sensor.byd_battery_box_premium_hv_ladezustand",
  "charge_power": "sensor.fronius_symo_gen24_storage_charging_power",
  "discharge_power": "sensor.fronius_symo_gen24_storage_discharging_power",
  "pv_limit": "number.byd_battery_box_premium_hv_pv_charge_limit",
  "discharge_limit": "number.byd_battery_box_premium_hv_discharge_limit",
  "grid_charge": "number.byd_battery_box_premium_hv_grid_charge_power",
  "grid_discharge": ""
}
```

| Schlüssel | Bedeutung |
|---|---|
| `mode` | Schreibbarer Fronius-Speicher-Steuermodus als `select`-Entität. |
| `soc` | Speicher-Ladezustand in Prozent. |
| `charge_power` | Gemessene Ladeleistung, positiv in W oder kW. |
| `discharge_power` | Gemessene Entladeleistung, positiv in W oder kW. |
| `pv_limit` | Schreibbare PV-Ladebegrenzung in W. |
| `discharge_limit` | Schreibbare Entladebegrenzung in W. |
| `grid_charge` | Schreibbare Netz-Ladeleistung in W. |
| `grid_discharge` | Optionale schreibbare Netz-Entladeleistung in W; leer lassen, wenn nicht vorhanden. |

Die Entladeleistung muss während einer tatsächlichen Entladung einen passenden
Wert liefern. Der Entitätsname allein bestätigt die richtige Zuordnung nicht.
Die Fronius-Stellgrößen benötigen unter anderem die Attribute `min`, `max`,
`step` und die Einheit `W`. Gemessene Leistung und Leistungsbegrenzung sind
unterschiedliche Größen; eine `number`-Begrenzung ersetzt keinen Leistungssensor.

Beispiel für die Änderung nur eines Sensors; die ID ist durch deinen tatsächlichen
Entladeleistungssensor zu ersetzen:

```json
{
  "discharge_power": "sensor.meine_gemessene_speicherentladung"
}
```

**Vollständige Wallbox-Zuordnung für NRGkick:**

```json
{
  "power": "sensor.nrgkick_id_4_gesamt_wirkleistung",
  "status": "sensor.nrgkick_id_4_status",
  "enable": "switch.nrgkick_id_4_laden_aktiviert",
  "current": "number.nrgkick_id_4_ladestromstarke",
  "phases": "number.nrgkick_id_4_phasenanzahl"
}
```

| Schlüssel | Bedeutung |
|---|---|
| `power` | Tatsächliche gesamte Wallbox-Leistung in W oder kW. |
| `status` | Rohstatus; der Treiber erkennt `connected`, `charging` und `wakeup` als verbunden, unabhängig von Groß-/Kleinschreibung. |
| `enable` | Ladefreigabe als schreibbare `switch`-Entität. |
| `current` | Schreibbare Stromvorgabe in A, mit Attributen `step` und `max`. |
| `phases` | Schreibbare Phasenanzahl, Wert `1` oder `3`. |

0,1-A-Regelung setzt voraus, dass die Stromvorgabe diese Schrittweite unterstützt
und als `step` meldet. Gerätebestätigungen werden nach Änderungen geprüft.

## Kennfelder anpassen

Unter **Einstellungen → Kennfelder** stehen die Kennfelder, mit denen EOS die Geräte rechnet, auch ohne eigene Messungen:

- **Speicher** und **Fahrzeug**: Lade- und Entladewirkungsgrad über die Leistung (in W oder kW; als C-Rate nur, wenn die Kapazität
  unbekannt ist), maximale Lade- und Entladeleistung über Ladestand und Temperatur (Anzeige wahlweise in Watt oder als C-Rate). Ein Fahrzeug nutzt ein Batterieprofil. Neuere EOS-Versionen liefern
  dafür das Fahrzeug-Standardprofil `generic-ev` (AC-Ladekette einschließlich Bordladegerät, Watt-Werte der Wirkungsgrade
  bezogen auf eine feste Kapazität von 50 kWh); die Ansicht verwendet es dann als Standard. Ein EOS ohne dieses Profil
  (0.4.1) wendet das Batterieprofil `generic-lfp` auf Fahrzeuge an; ein Hinweis sagt das und nennt, dass `generic-ev` eine
  neuere EOS-Version braucht.
- **Wechselrichter**: Wirkungsgrad DC→AC und AC→DC getrennt über die Leistung (in W oder kW der Nennleistung) und, wenn
  das Profil sie hat, die Leistungsbegrenzung über die Temperatur (eingeklappt).
- **Wärmepumpe**: COP über Außen- und Vorlauftemperatur als Heatmap, entweder ein EOS-Preset (nur mit Namen sichtbar) oder
  ein eigenes Kennfeld.
  Hat ein eigenes Kennfeld gepaarte Betriebspunkte (Wärmeleistung und Stromaufnahme je Außentemperatur), rechnet EOS mit ihnen
  und ignoriert die COP-Tabelle. Die Ansicht zeigt dann die Leistungszahl über der Wärmeleistung, eine Linie je Außentemperatur
  (blau kalt, grau um 0 °C, orange warm), mit den Werten bei Zeigen oder Fokus und allen Punkten in einer Tabelle darunter. Die Punkte lassen sich nur ansehen, nicht ändern.

So wird bearbeitet: Gerät wählen. Zu jeder Richtung (Laden, Entladen, DC→AC, AC→DC) gibt es **ein Bild**: den Wirkungsgrad in Prozent
über der Leistung des Geräts (in W oder kW), die Linie „Ihr Gerät“ und, nur wenn sie sich unterscheidet, den Standard als
gestrichelte graue Linie. Die Kurve ist keine Linie durch beliebige Punkte, sondern das Verlustmodell des Geräts:
Wirkungsgrad = Leistung / (Leistung + Verlust), Verlust = Leerlauf + lastabhängige Verluste × Leistung + Widerstandsverluste × Leistung².
Alle drei Anteile sind nicht negativ; deshalb bleibt der Wirkungsgrad unter 100 %, hat genau ein Maximum und fällt zu kleinen
Lasten hin. Fünf Griffe an festen Lasten (Wechselrichter und Lader 5/10/25/50/100 % der Nennleistung, Akku 0,05/0,1/0,25/0,5/1,0
mal die höchste C-Rate) lassen sich nach oben und unten ziehen (oder mit den Pfeiltasten, Umschalt für große Schritte), höchstens bis 99,9 %;
beim Ziehen bleibt die senkrechte Skala stehen und passt sich erst beim Loslassen an. Beim Loslassen berechnet die Integration das
Modell neu und die Griffe rasten auf der Kurve ein. Die Achse eines Akkus endet bei der höheren von zwei Größen: der höchsten C-Rate, die ein Gerät dieser Kurve
tatsächlich erreicht (größte Lade- bzw. Entladeleistung durch Kapazität), und der letzten gespeicherten C-Rate, solange diese höchstens 3 C
beträgt; so liegen alle gespeicherten Punkte im Bild. Liegt die letzte Stützstelle darüber (das alte flache Profil endet bei 1000 C),
zählt nur die echte C-Rate der Geräte, ohne Gerätewerte 3 C. Eine Kurve ohne jeden Verlust (100 % bei jeder Leistung)
gibt es nicht: Ein selbst eingegebener Wirkungsgrad darf höchstens 99,9 % betragen, eine Anpassung ohne Verluste wird abgelehnt, und die
Griffe gehen nicht über 99,9 %. Eine Richtung, die so gespeichert ist (EOS 0.4.1 schreibt bei einem übernommenen Wechselrichter 1,0 in
beide Richtungen), zeigt einen ruhigen Hinweis („EOS rechnet hier mit 100 %. Das ist physikalisch nicht möglich. Kurve anpassen?“)
mit dem Knopf **Kurve anpassen**, hält aber keine andere Änderung vom Speichern ab. Speichern wartet auf eine Anpassung, die noch unterwegs ist
(der Knopf zeigt solange „Wird gespeichert …“; nach zehn Sekunden kommt die Meldung, noch einmal zu speichern), und speichert nichts, wenn die Person
inzwischen das Gerät gewechselt oder die Änderungen verworfen hat. Ein Griff, der den Fokus verliert, schickt seine Bewegung sofort. Kann die Kurve nicht genau durch
alle Griffe gehen, steht die größte Abweichung in Prozentpunkten darunter. Darunter stehen die drei Werte des Modells
(**Verlust im Leerlauf** in W, **lastabhängige Verluste** in %, **Widerstandsverluste bei Volllast** in W) zum Eintippen, und
daraus abgeleitete Angaben: bester Wirkungsgrad und bei welcher Leistung, Wirkungsgrad bei Volllast und bei 5 % Last. Ein
gespeichertes Kennfeld wird beim Öffnen angepasst: Die gespeicherten Punkte erscheinen als kleine graue Punkte, die größte
Abweichung steht dabei; geändert wird nichts, bevor Sie speichern. Der Punkt bei der Leistung 0 wird nicht verwendet (dort ist der Wirkungsgrad nicht definiert), und die Ansicht sagt das. Die grauen
Punkte heißen „Gespeicherte Punkte“ nur, wenn sie wirklich gespeichert sind; mit einem bekannten Wirkungsgrad, der die Kurve skaliert,
heißen sie „auf Ihren Wert skaliert“, und ersetzt der Wert die Kurve durch eine Konstante, gibt es keine Punkte. Aus weniger als
drei verschiedenen Leistungen lässt sich nichts anpassen; die Ansicht sagt das und bietet an, die Kurve selbst festzulegen, ausgehend
vom gespeicherten Wirkungsgrad (konstant, also nur ein lastabhängiger Verlust von 1/η − 1). Gespeichert wird die Kurve als
Stützwerte mit linearer Interpolation (`interpolation: linear`), also im Format, das EOS schon kennt. Es sind nur so viele Punkte, wie
die Gerade braucht (bei den Standardkurven 10 bis 47): unten, wo der Wirkungsgrad steil fällt, liegen sie dicht, im flachen Teil
weit auseinander, und die Gerade trifft das Modell überall auf 0,05 Prozentpunkte. Weniger Punkte halten EOS schnell.

Die Grenzkennfelder (maximale Leistung über Ladestand und Temperatur) und die Wärmepumpen-COP-Heatmap bleiben Tabellen; die
Integration prüft sie auf physikalische Regeln: Leistung nie negativ, null außerhalb der Abschaltgrenzen, über der Temperatur
erst steigend, dann fallend, die Ladeleistung bei fast vollem Akku nicht steigend, die Entladeleistung bei fast leerem Akku nicht
sinkend; der COP über 1 und höchstens beim Carnot-Wert `(T_Vorlauf + 273,15) / (T_Vorlauf − T_außen)`, mit der Außentemperatur
steigend und mit der Vorlauftemperatur fallend. Bei einer Grenzkarte erscheint ein Hinweis, nichts wird stillschweigend
geändert; **Stimmig machen** senkt genau die unmöglichen Werte (nie erhöhen). Ein COP über dem Carnot-Wert wird schon beim
Eintippen auf den Carnot-Wert begrenzt, und die Ansicht sagt es.

Die Kurven, die EOS für ein Profil liefert, gelten **vor der Anpassung an das Gerät**; die Ansicht zeigt dagegen immer, was
EOS für dieses Gerät verwendet, einschließlich eines bekannten Wirkungsgrads. Die Grundlage des Geräts steht als eine Zeile
(„Grundlage: …· ändern“); der Wechsel wirkt erst mit **Speichern**. Dateinamen und Werte, die EOS aus Gerät und Profil
zusammensetzt, stehen unter **Erweitert**.

Einen **bekannten Wirkungsgrad** des Geräts (zum Beispiel 94 % für ein Fahrzeug mit 11 kW) tragen Sie unter der jeweiligen Kurve
in Prozent ein; EOS speichert ihn als Bruchteil in `profile_adjustment` des Geräts. Hat das Profil das Feld
`scale_efficiency_curves`, rechnet EOS die Profilkurve so um, dass sie bei der größten Leistung der Richtung (vor
vorübergehender Drosselung) genau diesen Wert ergibt; die Ansicht zeigt die so umgerechnete Kurve als „Ihr Gerät“. Ohne das Feld
gilt der Wert als ein Wirkungsgrad für jede Leistung. **Wert entfernen** bringt die Profilkurve zurück. Beim Wechselrichter
schaltet 0 % beim Wirkungsgrad AC→DC das Laden aus dem Netz ab. Eine **selbst gezeichnete Kurve** gilt beim Speichern genau so, wie
sie gezeichnet ist: Der bekannte Wirkungsgrad des Geräts für diese Richtung wird entfernt, weil EOS die Messpunkte sonst damit
skalieren oder durch eine Konstante ersetzen würde; ein Satz in der Speichermeldung sagt das. Das Profil
(`scale_efficiency_curves` eingeschlossen) und die andere Richtung bleiben unverändert, und eine 0 für das Laden aus dem Netz
bleibt, weil sie ein Schalter ist. Trägt man später doch einen Wert für eine eigene Kurve ein, warnt die Ansicht, dass er sie
erneut skaliert. Der **Eigenverbrauch im Leerlauf** des Wechselrichters (`standby_power_w`, 13 W im Standard) ist eine Schätzung
für den Leerlauf ohne PV; steckt er schon in Ihrer Hauslast, tragen Sie in einer eigenen Anpassung 0 W ein.

Ein anderer **konstanter Wert** am Gerät, der eine Kurve ersetzt (etwa eine Kurve `dc_to_ac_efficiency_curve`), wird angezeigt;
ändern Sie die Kurve des Wechselrichters, wird er beim Speichern entfernt, sonst nur auf ausdrücklichen Wunsch.

**Speichern** schreibt nie in einen Standard und nie in eine Kurve, die ein anderes Gerät nutzt: Dann entsteht automatisch
eine eigene Kopie (der Name steht unter **Erweitert**), die nur diesem Gerät zugewiesen wird. Nutzen andere Geräte dieselbe
Kurve, nennt die Ansicht sie („Diese Kurve nutzt auch: … Für alle ändern?“) und ändert sie für alle nur, wenn Sie den Schalter
einschalten. Eine eigene Kopie, die nur dieses Gerät nutzt, wird an Ort und Stelle überschrieben. EOS prüft das Dokument; erst nach
seiner Antwort wird es dem Gerät zugewiesen, und bei einer Ablehnung bleiben Ihre Eingaben stehen und die Meldung von EOS steht
unter dem Hinweis. Eine eigene Datei, die einen Standard gleichen Namens ersetzt, entfernen Sie unter **Erweitert** mit **Eigene
Datei entfernen** (`DELETE /v1/profile/…`) nach einer Bestätigung, die alle betroffenen Geräte nennt; danach gilt der Standard wieder.
**Auf Standard zurücksetzen** weist dem Gerät den Standard wieder zu, ohne eine Kurve zu schreiben. **Verwerfen** nimmt die
Änderungen zurück. Beim Öffnen und beim Wechsel der Ansicht wird nichts geschrieben; ungespeicherte
Änderungen bleiben beim Wechsel zwischen Einstellungsbereichen erhalten, ein Gerätewechsel fragt vorher.

Gespeichert wird wie bei den [Speichergrenzen](control.md#speichergrenzen-an-eos-übergeben) auch im **Lesemodus**: Es ändert die Konfiguration von EOS, nicht die
Steuerung der Geräte. Beachten Sie, dass ein Kennfeld die Rechnung von EOS für alle folgenden Läufe ändert. (Eine Konstante
`WRITE_NEEDS_CONTROL` in `bridge/profiles.py` kann das Speichern an die Freigabe der Steuerung binden; dann lassen sich
Änderungen im Lesemodus nur ausprobieren.) Fehlt eine Funktion in EOS, steht sie in `docs/EOS_COMPATIBILITY.md`.

## Hardware und Daten

Mitgelieferte Treiber: **Fronius GEN24 / BYD über callifo/fronius_modbus** und
**NRGkick**. Generische Treiberverträge und Registries ermöglichen weitere Geräte.
Entitätszuordnungen lassen sich je Gerät unter **Neu konfigurieren → Messwerte** überschreiben.
Siehe [Einrichtung und Betrieb](../DOCS.md) und [Contributing](../../CONTRIBUTING.md).

InfluxDB 1.x ist optional und wird lesend angesprochen. Home Assistant installiert
die Laufzeitabhängigkeit `holidays==0.108` für die lokale Feiertagsermittlung;
die Berechnung benötigt keinen externen Kalenderdienst.

## Optionale Verbraucher

Neue Einrichtungen starten ohne E-Auto und Wärmepumpe. Unter den Integrationsoptionen aktiviert ein ausgewählter Wärmepumpensensor die Wärmepumpe; ein leeres Feld entfernt sie. Für das E-Auto unter Hardware den Wallbox-Typ `nrgkick` auswählen, zum Deaktivieren `none`. Ohne diese Verbraucher entfallen ihre Knoten, Leitungen und Detailnavigation im Stromfluss. Der Hausverbrauch berücksichtigt nur konfigurierte Verbraucher. Ein konfigurierter, aber ausgefallener Sensor bleibt hingegen ein fehlender Messwert. Bestehende Einrichtungen behalten ihre bisherigen Einstellungen.

Ohne E-Auto bzw. Wallbox (`none`) darf die **EOS-Fahrzeugressource** leer bleiben.
Es erfolgen dann keine Fahrzeugplanung, Fahrzeugabgleiche oder SoC-Veröffentlichungen;
PV, Hausverbrauch, Speicher und eine konfigurierte Wärmepumpe arbeiten unabhängig
weiter. Sobald ein Fahrzeug konfiguriert wird, benötigt es eine gültige, eigene
EOS-Ressource; Fahrzeug- und Speicherressource müssen unterschiedlich sein.

## Haushaltsgeräte anlegen und einplanen

Unter **Geräte** im Panel werden Geschirrspüler, Waschmaschine, Trockner, Warmwasser, Pumpen und
andere Geräte mit festem Programm angelegt. EOS sucht für jeden Lauf den günstigsten Zeitpunkt im
erlaubten Zeitfenster und berücksichtigt ihn bei Speicher und Fahrzeugen. Nötig ist EOS 0.4.0 oder
neuer; in EOS selbst ist nichts einzurichten.

| Angabe | Bedeutung |
|---|---|
| Verbrauch je Lauf, Laufzeit | Energie eines Programms und seine Dauer in Schritten von 15 Minuten, höchstens 23 Stunden |
| Darf laufen ab / Fertig bis | Erlaubtes Zeitfenster, auch über Mitternacht; gleiche Zeiten bedeuten ganztägig |
| Wann einplanen? | **nur auf Wunsch**: ein Lauf je Klick auf **Einplanen** (oder Einschalten von **Lauf einplanen**); **jeden Tag**: ein Lauf je Zeitfenster |
| Schalter, Start-Taste oder Programmauswahl | Zugeordnete Entität: `switch`/`input_boolean` (z. B. Steckdose), `button`/`input_button` oder `select` (Programmauswahl, siehe [Geräte mit Programmauswahl](#geräte-mit-programmauswahl-home-connect)). Leer: EOS plant nur, gestartet wird von Hand |
| Leistungssensor | Optional: Eine Steckdose wird nach Ablauf der Laufzeit erst abgeschaltet, wenn das Gerät fünf Minuten lang unter 5 W braucht |
| Zur geplanten Zeit automatisch starten | Ausdrückliche Freigabe je Gerät, anfangs aus |

Möglich sind acht Geräte. Nach einer Änderung erscheint der Termin mit dem nächsten EOS-Lauf.

Jedes Haushaltsgerät ist auch ein Gerät in Home Assistant (siehe
[Geräte in Home Assistant](panel.md#geräte-in-home-assistant)) mit diesen Entitäten; sie zeigen und ändern
dieselben gespeicherten Angaben wie das Panel:

| Entität | Bedeutung |
|---|---|
| Lauf einplanen (Schalter) | Plant einen Lauf ein oder nimmt ihn zurück. An, solange ein Lauf besteht, auch ein gescheiterter (Ausschalten löscht ihn). Läuft das Gerät schon, wird Ausschalten abgelehnt und nichts geschaltet; nur einen Lauf ohne zugeordnete Entität beendet Ausschalten. Verfügbar nur bei **nur auf Wunsch** und nicht, wenn EOS von außen geplant wird. |
| Automatik erlauben (Schalter) | Die Freigabe **Zur geplanten Zeit automatisch starten**. Ändert nur die Freigabe; ein eingeplanter Lauf und sein EOS-Termin bleiben. Ohne zugeordneten Schalter oder Taste wird das Einschalten abgelehnt. Ausgeschaltet nimmt sie einen automatischen Einschaltbefehl zurück, den der Schalter noch nicht bestätigt hat; ein von Hand gestarteter oder laufender Lauf geht weiter. |
| Status (Sensor) | `off` nicht eingeplant, `waiting` wartet auf den EOS-Plan, `planned` geplant, `due` geplante Zeit erreicht, `starting`, `running`, `stopping`, `failed` Start nicht bestätigt, `missed` Zeitfenster verpasst |
| Nächster geplanter Start (Zeitstempel) | Beginn des Laufs, den EOS plant, nie vor dem Beginn des Zeitfensters; das geplante Ende steht im Attribut `end`. Unbekannt ohne geplanten Lauf und sobald er gestartet ist. |
| Darf laufen ab, Fertig bis (Uhrzeit) | Das Zeitfenster. Eine Änderung plant den Lauf neu wie eine Bearbeitung im Panel und wird abgelehnt, solange das Gerät läuft. |
| Programm (Auswahl, nur mit Programmauswahl) | Das Programm, das EOS startet: die Optionen der zugeordneten Auswahl mit den Namen, die Home Assistant dafür kennt; gespeichert wird die Option. Siehe [Geräte mit Programmauswahl](#geräte-mit-programmauswahl-home-connect). |
| Verbrauch je Lauf (kWh), Laufzeit (min) | Wie im Panel; die Laufzeit in Schritten von 15 Minuten. Eine Änderung plant den Lauf neu wie eine Bearbeitung im Panel und wird abgelehnt, solange das Gerät läuft. |

Damit lässt sich ein Gerät auf einem eigenen Dashboard bedienen, zum Beispiel als Karte (die
Entity-IDs zeigt Home Assistant auf der Geräteseite):

```yaml
type: entities
title: Geschirrspüler
entities:
  - entity: switch.geschirrspuler_lauf_einplanen
    name: Heute spülen
  - entity: time.geschirrspuler_fertig_bis
  - entity: select.geschirrspuler_programm
  - entity: sensor.geschirrspuler_status
```

Für ein Gerät zu fester Zeit, etwa eine Sauna, stellt man einmal Beginn und Ende passend zur Laufzeit ein
(bei zwei Stunden zum Beispiel **Darf laufen ab** 18:00 und **Fertig bis** 20:00), über die beiden Entitäten
oder im Panel. Danach genügen **Lauf einplanen** („Sauna heute“) und **Darf laufen ab** („Sauna um“); das Ende
wandert mit dem Beginn mit.

- **Eine Zeit ändern:** Eine Entität ändert immer nur eine Zeit; die andere rückt mit, wenn es nur so
  Sinn ergibt. Ist das Fenster ganztägig (oder höchstens 15 Minuten kürzer), bleibt der Beginn offen:
  Aus 00:00–00:00 wird mit „Fertig bis 07:00“ 07:15–07:00, also ab sofort und bis 7 Uhr fertig. Wird
  bei einem ganztägigen Fenster der Beginn geändert, liegt das Ende acht Stunden später (bei langen
  Läufen Laufzeit plus 15 Minuten) und lässt sich danach ändern: Aus 00:00–00:00 wird mit „Darf laufen
  ab 22:00“ 22:00–06:00. Ist das Fenster genau so lang wie die Laufzeit (fester Zeitpunkt, z. B.
  18:00–18:30 bei 30 Minuten), nimmt ein neuer Beginn oder eine neue Laufzeit das Ende mit (Beginn
  20:00 ergibt 20:00–20:30), ein neues Ende macht das Fenster nur weiter. Passt die Laufzeit nicht
  mehr hinein, rückt die andere Zeit nach.
- **Gleiche Zeiten über Entitäten:** Eine Zeit auf die andere zu stellen, macht das Fenster nicht
  ganztägig. Jeweils von 08:00–18:00 aus (zwei Stunden Laufzeit) ergibt **Darf laufen ab** 18:00 das
  Fenster 18:00–20:00 und **Fertig bis** 08:00 das Fenster 22:00–08:00 (so lang wie vorher). Ganztägig
  wird ein begrenztes Fenster nur im Panel: Dort speichert man beide Zeiten zusammen, und gleiche
  Zeiten bedeuten wie bisher ganztägig.
- **Fester Zeitpunkt ohne Schalter:** Hat ein Gerät keine zugeordnete Entität und ist sein Fenster genau
  so lang wie die Laufzeit, gilt der Lauf zur eingestellten Zeit als gestartet und endet nach der
  Laufzeit, so rechnet EOS ihn mit. Geschaltet wird dabei nichts.
- **Freigabe:** Der automatische Start gilt je Gerät und unabhängig davon, ob Speicher und Wallbox
  gesteuert werden. Wird die Steuerung insgesamt ausgeschaltet, endet auch der automatische Start
  aller Geräte; er ist danach je Gerät neu einzuschalten. Ein laufendes Gerät wird nicht unterbrochen,
  ein noch nicht bestätigter Start dagegen zurückgenommen. Im Notstrombetrieb startet kein Gerät von
  selbst.
- **Start:** Geschaltet wird nur nach einem höchstens eine Stunde alten EOS-Plan für genau diesen
  Lauf und nur, wenn die zugeordnete Entität verfügbar ist. Als laufend gilt ein Gerät erst, wenn sein
  Schalter „ein“ meldet; bis dahin wird der Befehl fünf Minuten lang wiederholt. Eine Taste gilt als
  gedrückt, wenn Home Assistant innerhalb einer Minute ihren neuen Druckzeitpunkt zeigt (`unknown`
  zählt nicht). Sie wird nie von selbst ein zweites Mal gedrückt; das Panel bittet stattdessen um
  Prüfung am Gerät.
- **Netzbezugsgrenze:** Ein automatischer Start wartet, bis die mittlere Leistung des Geräts (Energie
  geteilt durch Laufzeit) noch unter `grid_limit_w` passt; Speicher und Fahrzeuge machen dafür Platz.
  Braucht das Gerät mehr als die ganze Grenze, startet es nur mit PV-Überschuss und hält bis dahin
  niemanden zurück.
  Fehlt ein frischer Netzmesswert, wartet er ebenfalls. Ist gar kein Netzzähler eingerichtet, wird
  nicht geprüft. Ein Start von Hand bleibt immer möglich.
- **Ende:** Nach der Laufzeit wird der Schalter ausgeschaltet, bis er „aus“ meldet. Mit Leistungssensor
  darf der Lauf bis zur doppelten Laufzeit dauern, auch wenn der Sensor ausfällt oder länger als zehn
  Minuten nichts meldet. Ein Sensor, der nur Änderungen meldet, verlängert die Schaltzeit dadurch
  eventuell; das Gerät selbst ist dann längst fertig. Wer das Gerät von Hand ausschaltet, beendet den Lauf.
- **Von Hand:** **Jetzt starten** innerhalb des Zeitfensters zählt als der geplante Lauf, außerhalb als
  zusätzlicher; der nächste tägliche Lauf bleibt dann bestehen.
- **Verpasst:** Ist der letzte passende Startzeitpunkt mehr als fünf Minuten vorbei, startet nichts mehr.
  Ein in dieser Zeit begonnener Lauf endet entsprechend später als „Fertig bis“.
- **Neustart:** Läuft Home Assistant nicht, schaltet niemand aus. Nach dem Start wird ein laufendes Gerät
  weiter überwacht. Vor dem Deaktivieren oder Entfernen der Integration laufende Geräte beenden.
- **Nicht wählbar** sind Schalter der Energiezentrale selbst und Schalter einer eingerichteten Wallbox.
- **Steckdose:** Das Gerät muss nach dem Einschalten des Stroms von selbst weiterlaufen. Am besten das
  Programm starten und die Steckdose danach ausschalten.

### Geräte mit Programmauswahl (Home Connect)

Geschirrspüler, Waschmaschinen und Trockner von Home Connect lassen sich nicht über ihren Netzschalter
starten: Der **Einschalter** (`switch`, Schlüssel `power`) schaltet das Gerät nur ein, ein Programm startet er nicht. Stattdessen
wählt und startet EOS das Programm über die Auswahl **Aktives Programm** (`select`, Schlüssel
`active_program`). Das ist allgemein gehalten: Jede Programmauswahl lässt sich so zuordnen, Home Connect
ist die erste Vorgabe der Erkennung.

1. **Am Gerät den Fernstart erlauben** (Home Connect: Taste **Fernstart** am Gerät). Home Assistant zeigt
   die Freigabe als Binärsensor **Fernstart**; ob sie nach einem Lauf, beim Öffnen der Tür oder nach einer
   Zeit erlischt, bestimmt Home Connect. EOS startet nur, solange der Sensor „an“ ist.
2. **Gerät anlegen:** Unter **Haushaltsgerät hinzufügen** (oder im Panel unter **Geräte**) erkennt die
   Einrichtung ein Home-Connect-Gerät an den Schlüsseln seiner Entitäten, nicht an den Namen, also auch in
   anderer Sprache. Die Seite **Haushaltsgerät: Programm** fragt dann:

   | Angabe | Bedeutung |
   |---|---|
   | Programm | Eine Option der Programmauswahl, z. B. `dishcare_dishwasher_program_eco_50`. Vorgeschlagen wird das am Gerät gewählte Programm; ist keines gewählt, bleibt das Feld leer und ist Pflicht |
   | Fernstart erlaubt (optional) | Binärsensor, Schalter oder `input_boolean`, der „an“ ist, solange der Fernstart erlaubt ist (Home Connect: Fernstart). Leer: EOS startet ohne diese Prüfung |
   | Betriebszustand (optional) | Sensor mit dem Zustand des Geräts (Home Connect: Betriebszustand) |
   | Gerät einschalten (optional) | Schalter, mit dem EOS das Gerät vor dem Start einschaltet (Home Connect: Einschalter, `switch`, Schlüssel `power`). Die Erkennung schlägt ihn vor. Leer: EOS schaltet nichts ein |
   | Zustände für „bereit“ / „gestartet“ | Mit Komma getrennt, wie der Sensor sie meldet, bei Home Connect `ready` bzw. `run, delayedstart`. Nur mit Betriebszustand |

3. **Automatik erlauben** wie bei jedem Haushaltsgerät; ohne diese Freigabe startet EOS nichts.

Verhalten:

- **Start:** EOS startet erst, wenn das Gerät freigegeben **und** bereit ist, sonst nicht. Die Programmwahl
  ist der Start: EOS schickt `select.select_option` mit dem Programm. Ist der Fernstart nicht freigegeben,
  zeigt das Panel „Fernstart an der Maschine freigeben“; EOS prüft im offenen Zeitfenster bei jedem
  Zyklus erneut und startet, sobald das Gerät bereit ist. Das ist kein Fehler und erscheint nur einmal je
  Änderung im Protokoll (Hinweis `appliance_waiting`, siehe [LOGGING.md](../LOGGING.md)). Ist das
  Zeitfenster vorbei, bevor das Gerät bereit war, gilt der Lauf als verpasst.
- **Programmnamen:** Das Panel zeigt Programme so, wie Home Assistant die Optionen der Auswahl benennt
  (bei Home Connect z. B. „Eco 50 °C“ statt `dishcare_dishwasher_program_eco_50`), in der Sprache des
  Panels: auf der Gerätekarte, in der Vorschlagsliste und unter dem Feld **Programm**. Gespeichert und an
  Home Assistant gesendet wird immer die Option selbst; hat eine Option keinen Namen, zeigt das Panel sie
  unverändert. Die Namen stammen aus den Übersetzungen der Integration des Geräts in Home Assistant
  (`component.<integration>.entity.select.<Schlüssel>.state.<Option>`); eine Auswahl ohne Übersetzungsschlüssel
  hat keine Namen.
- **Entität Programm:** Sie zeigt dieselben Namen in der Sprache von Home Assistant (Systemsprache);
  eine Option ohne eigenen oder mit mehrfach vorkommendem Namen steht selbst da. Bietet die Auswahl
  gerade keine Programme (Gerät ohne Verbindung) oder das gespeicherte nicht an, bleibt dieses gewählt.
  Sie erscheint auch, wenn man die Programmauswahl später zuordnet.
- **Einschalten vor dem Start (optional):** Ist ein Schalter für „Gerät einschalten“ eingetragen, schaltet EOS
  ein ausgeschaltetes Gerät ein, bevor es das Programm startet. Das geschieht nur, wenn der Fernstart
  freigegeben ist (ohne Freigabe schaltet EOS nie ein), der Schalter „aus“ meldet und das Gerät nicht bereit
  ist, und höchstens **einmal je Start**. Danach wartet EOS im offenen Zeitfenster bei jedem Zyklus, ohne
  zu blockieren, bis der Betriebszustand „bereit“ zeigt (ohne Betriebszustand: bis der Schalter „an“
  meldet), und startet dann das Programm. Bleibt „bereit“ aus oder lehnt Home Assistant das Einschalten ab,
  wiederholt EOS den Befehl nicht; das Panel sagt „Das Gerät wurde eingeschaltet, meldet sich aber nicht
  bereit“ und das Protokoll warnt einmal (`appliances_waiting`, Grund `power_on_unanswered`). Ein Fehler ist
  das nicht, und EOS startet weiterhin, sobald das Gerät bereit wird. Vor der geplanten Startzeit schaltet
  EOS nichts ein. Ohne den Schalter bleibt alles wie oben beschrieben. Der Schalter darf nicht zugleich der
  Start oder der Schalter eines anderen Haushaltsgeräts sein.
- **Programm weg:** Bietet die Auswahl das Programm nicht mehr an (andere Optionen, Gerät ohne Verbindung),
  startet EOS nicht; das Panel nennt den Grund, das Protokoll warnt einmal (`program_missing`). Eine
  nicht verfügbare Auswahl, ein nicht verfügbarer Sensor oder ein nicht verfügbarer Schalter (bei Home
  Connect ein Gerät ohne Verbindung) gelten wie bei Schaltern als Fehler `entity_unavailable`.
- **Bestätigung:** Mit Betriebszustand gilt der Lauf als gestartet, sobald der Zustand einen der Werte für
  „gestartet“ zeigt; ohne Betriebszustand, sobald Home Assistant den Befehl angenommen hat. Zeigt der
  Betriebszustand innerhalb von zwei Minuten keinen dieser Werte, ist der Start nicht bestätigt: Der Lauf
  gilt als gescheitert und das Panel bittet um Prüfung am Gerät. Wie bei einer Taste wird der Befehl nie
  von selbst ein zweites Mal gesendet, weil ein zweiter Start ein laufendes Gerät stören würde. Lehnt
  Home Assistant den Befehl ab (z. B. weil das Gerät keinen Fernstart erlaubt), gilt der Start sofort
  als gescheitert.
- **Ende:** Der Lauf endet nach der eingestellten Laufzeit, wie bei einer Taste. Es wird nichts
  ausgeschaltet.
- **Bestehende Geräte:** Ein Haushaltsgerät, das schon mit dem Netzschalter eines Home-Connect-Geräts
  eingerichtet ist, wird nicht umgeschrieben. Das Panel weist an seiner Karte darauf hin, dass das Gerät
  sein Programm selbst starten kann; wer umstellen will, wählt unter **Bearbeiten** die Programmauswahl.
- **Nicht geprüft:** Wie die Home-Connect-Cloud antwortet, wenn der Fernstart nicht erlaubt oder das Gerät
  ausgeschaltet ist, steht nicht im Quelltext von Home Assistant und wurde an keinem Gerät getestet. EOS
  schaltet ein ausgeschaltetes Gerät deshalb nur mit eingetragenem Einschalter ein und nur bei erlaubtem
  Fernstart, sonst wartet es auf „bereit“ (Betriebszustand); ohne Betriebszustand und Fernstart-Sensor fehlt
  diese Prüfung. Ebenfalls nicht geprüft: ob der Fernstart-Sensor bei einem ausgeschalteten Gerät „an“ ist.
  Meldet er dann „aus“, wartet EOS auf die Freigabe und schaltet nicht ein; das Gerät muss dann einmal
  von Hand eingeschaltet oder die Freigabe auf andere Weise angezeigt werden.

Die Integration legt in EOS je Lauf ein eigenes Gerät an (`<gerät>_<zeitstempel>`) und entfernt es
danach wieder. In EOS von Hand angelegte Haushaltsgeräte bleiben unverändert. Reicht
`devices/max_home_appliances` in EOS nicht aus, wird der Wert angehoben, weil EOS sonst den gesamten
Plan ablehnt. Wärmepumpen mit Heizkurve kann EOS ebenfalls planen; die Energiezentrale legt sie noch
nicht an.

## Mehrere Fahrzeuge und Wallboxen

Unter **Integration → Konfigurieren → Fahrzeuge und Wallboxen** können Ladepunkte
über Formulare hinzugefügt, bearbeitet und entfernt werden. Die bisherige
Einzelkonfiguration wird beim ersten Hinzufügen übernommen. Alternativ steht unter
**Hardware → Mehrere Fahrzeuge / Wallboxen** die JSON-Liste zur Verfügung. Ein vollständiges Beispiel steht in
[examples/vehicles.json](../../examples/vehicles.json). `[]` verwendet weiterhin die
bisherige Einzelkonfiguration. Eine nicht leere Liste ersetzt die Einzelzuordnung.
Bis zu acht Fahrzeug-Wallbox-Paare sind möglich; für jedes Paar Name, stabile `id`,
eigene EOS-`resource` (z. B. `ev1`, `ev2`), SoC-Sensor, optional einen Reichweitensensor (`range_entity`), Kapazität und die fünf
Wallbox-Entitäten angeben. Die Fahrzeuge müssen auch in EOS angelegt sein.
Die Konfiguration erstellt oder überschreibt keine EOS-Gerätedefinitionen.

SoC- und Ladeleistungsprognosen werden im Backend anhand der `device_id` in den
EOS-Optimierungsparametern (`parameters.ev`) beziehungsweise im Ergebnis
(`ev_obj`) der passenden EOS-`resource` zugeordnet. Das gilt auch für eine Liste
mit nur einem Fahrzeug. Ab EOS 0.4.0rc4 (OHMRAKEL42) liefert EOS für jedes geplante
Fahrzeug eine eigene Kurve. Die GENETIC-Lösung älterer Versionen enthält nur eine
EV-Kurve pro Lauf; sie erscheint nur bei ihrem Fahrzeug. Fehlende, widersprüchliche oder fremde
IDs werden nicht durch die Listenposition oder das erste Auto ersetzt. Für
andere Fahrzeuge bleiben fehlende Prognosen leer. Ungültige SoC-Werte bleiben
Lücken; die Ladeleistung benötigt zusätzlich gültige Kapazität und Ladeeffizienz.
Eine SoC-Prognose überschreibt keine aktuellen Fahrzeugmesswerte.

### Welches Fahrzeug steht an welcher Wallbox?

Ein Fahrzeug kann auch **ohne eigene Wallbox** in die Liste aufgenommen werden
(Plugin **No own wallbox (vehicle only)**). Es hat keine EOS-Ressource und lädt an
der Wallbox, der es zugeordnet ist. Mindestens ein Fahrzeug braucht eine Wallbox.
Jede Wallbox ordnet bei jedem Einstecken ein Fahrzeug zu:

1. **Von Hand gewählt** in der Fahrzeugansicht unter **Fahrzeug an dieser Wallbox**.
   Die Wahl gilt bis zum Abstecken; eine Wahl bei abgestecktem Kabel gilt für das
   nächste Einstecken.
2. **Erkannt über den Steckersensor**: Optional erhält jedes Fahrzeug einen Sensor
   **Fahrzeug eingesteckt** (`connected_entity`, z. B. ein `binary_sensor` der
   Fahrzeugintegration). Meldet genau ein Fahrzeug „eingesteckt“ innerhalb des
   Zeitfensters vor oder nach der Wallbox, wird es zugeordnet. Das Zeitfenster stellt
   **Grenzen → Zeitfenster Fahrzeugerkennung** ein (Standard 300 s, 30–3600 s).
3. **Einziges Fahrzeug**: Gibt es nur ein Fahrzeug, ist es immer zugeordnet.
4. **Ausschluss**: Melden alle anderen Fahrzeuge „nicht eingesteckt“ oder stehen sie
   an einer anderen Wallbox, bleibt genau ein Fahrzeug übrig.
5. **Fahrzeug der Wallbox**: Ohne solche Hinweise gilt das Fahrzeug, mit dem die
   Wallbox eingetragen ist, solange sein Sensor nicht „nicht eingesteckt“ meldet.

Melden mehrere Fahrzeuge im Zeitfenster „eingesteckt“ oder passt keine Regel, bleibt
die Wallbox ohne Fahrzeug, bis eine Auswahl getroffen wird; bis dahin wird kein
Fahrzeug-SoC angezeigt. Bis das Zeitfenster abgelaufen ist, kann eine spätere
Fahrzeugmeldung das Ergebnis noch ändern; danach bleibt es für dieses Einstecken
bestehen. Die Zuordnung wird in `assignment.json` gespeichert und übersteht einen
Neustart. Mit mehreren Fahrzeugen übergibt die Energiezentrale EOS die Kapazität des
zugeordneten Fahrzeugs zusammen mit den Ladegrenzen der Wallbox.

Zusätzlich lässt sich **Gastfahrzeug** wählen, auch bei nur einem Fahrzeug. Ein
Gastfahrzeug nutzt keine Fahrzeugsensoren, aber die Ladegrenzen (Strom, Phasen,
Wirkungsgrad, Kapazität) des Fahrzeugs der Wallbox. Für ein Gastfahrzeug, ein nicht
zugeordnetes Fahrzeug oder ein Fahrzeug ohne SoC-Sensor sind nur **Schnellladen** und
**PV-Überschussladen** möglich: Beide laden, bis das Fahrzeug selbst aufhört, ohne
Ziel-SoC. Ladeziele und EOS-Ladeplanung ruhen; EOS erhält dann kein Ladeziel. Liefert
das Wallbox-Plugin einen Fahrzeug-SoC, gelten wieder alle Lademodi. Das generische
Wallbox-Plugin kann dafür einen SoC-Sensor der Wallbox (`soc`, in %) lesen; der Wert
zählt nur, solange ein Fahrzeug eingesteckt ist. Ein eingetragener, aber gerade
fehlender SoC-Sensor sperrt das Laden weiterhin, bis wieder ein gültiger Wert vorliegt.

Unter **Inbetriebnahme → EOS-Verbindung** erscheint bei einer eingerichteten
Fahrzeugliste für jedes Auto mit eigener Wallbox ein eigenes Ressourcenfeld, beschriftet mit Name und
stabiler Fahrzeug-ID. Dort beispielsweise `ev1` dem ID.4 und `ev2` einem zweiten
Fahrzeug zuordnen. Die Ressourcen müssen bereits in EOS vorhanden und untereinander
sowie gegenüber der Speicherressource eindeutig sein. Änderungen werden in derselben
Geräteliste gespeichert, die auch unter **Geräte** bearbeitet wird. Alle Fahrzeuge
verwenden die gemeinsame EOS-API-Basisadresse; es sind keine zusätzlichen
EOS-Verbindungen nötig. Ohne Fahrzeugliste bleibt das Feld für die bisherige
Einzelkonfiguration sichtbar. Neue Fahrzeuge weiterhin unter **Geräte** hinzufügen.

In der Ansicht des Fahrzeugs (bzw. unter **Auto** mit Fahrzeugauswahl) wirken
PV-Überschussladen mit PV-Ziel-SoC, Schnellladen mit eigenem Ziel-SoC sowie die
automatische Phasenwahl sofort. Die Liste **Ladeziele** unterstützt bis zu 32 Einträge je Fahrzeug:
einmalige Abfahrt oder wiederkehrende Abfahrt mit Uhrzeit, Wochentagen und
zusätzlichen Feiertagen, jeweils mit Ziel-SoC und Aktivschalter. Einträge lassen
sich hinzufügen und nach einer Bestätigung entfernen; erst **Speichern** übernimmt
die Änderungen. Inaktive und abgelaufene einmalige Ziele bleiben bearbeitbar.
Das Backend übergibt das zeitlich nächste aktive Ziel an EOS. Bei identischem
Termin gilt der höhere Ziel-SoC. Nach Ablauf wird das nächste Ziel ausgewählt;
EOS muss nach einer Änderung zunächst einen neuen Plan erstellen. Alle Uhrzeiten
verwenden die konfigurierte Anlagenzeitzone. Wiederkehrende Termine in der
Zeitumstellungslücke werden auf die nächste existierende Uhrzeit verschoben;
nicht existierende einmalige Uhrzeiten werden zurückgewiesen.

**Spät laden** (je Ladeziel): Das Auto wird aus dem Netz so spät wie möglich geladen,
damit es nicht stundenlang mit hohem Ladestand steht. Das schont den Fahrzeugakku und
ist vor allem ohne dynamischen Strompreis sinnvoll, weil EOS dann keinen Grund hat, spät
zu laden. Das Backend berechnet den spätesten Ladebeginn: noch fehlende Energie (Ziel-SoC
minus aktueller SoC, Kapazität, Ladewirkungsgrad) geteilt durch die Ladeleistung, mit
15 % Reserve und 30 Minuten Puffer vor der Abfahrt. Als Ladeleistung dient das bestätigte
Fahrzeugprofil, sonst der maximale Ladestrom auf den Phasen, mit denen das Fahrzeug lädt
(bei unbekannter Phasenzahl eine Phase, damit der Beginn eher zu früh liegt). Vor diesem
Zeitpunkt hält die Regelung von EOS geplantes Netzladen zurück; PV-Überschuss lädt
weiterhin jederzeit. Ab dem spätesten Beginn lädt das Auto mit voller Leistung bis zum
Ziel, auch ohne aktuellen EOS-Plan, und bleibt dabei, bis das Ziel erreicht ist. Die
Fahrzeugansicht zeigt „Spät laden ab …“ bzw. „Spät laden · lädt bis zum Ziel“. Ohne
Fahrzeug-SoC, ohne bekannte Ladeleistung oder Kapazität und bei Schnellladen wird nichts
zurückgehalten.

**Ersatzladen ohne EOS-Plan:** Liefert EOS länger als 15 Minuten keinen verwendbaren Plan
für das Fahrzeug, etwa weil in EOS ein Prognoseanbieter wie der Wetterdienst ausgefallen ist,
lädt die Energiezentrale ein aktives Ladeziel mit Abfahrt selbst. Sie wählt aus der
EOS-Preisprognose die günstigsten Zeiten vor der Abfahrt (mit 30 Minuten Puffer), die die
noch fehlende Ladezeit samt 15 % Reserve abdecken, und lädt dann mit voller Leistung. Fehlen
Preise oder reichen die bekannten Preiszeiten nicht, lädt sie sofort. Der Hinweis „Ersatzladen“
nennt den Zustand; mit dem nächsten gültigen EOS-Plan endet das Ersatzladen. Bei
**Spät laden**, Schnellladen und ohne Fahrzeug-SoC gilt es nicht.

Unter **Einstellungen → Kalender** Bundesland und gegebenenfalls
Augsburg als örtliche Sonderregelung auswählen. Für betroffene Gemeinden Bayerns,
Sachsens und Thüringens können örtliche katholische Feiertage aktiviert werden.
Diese Auswahl richtet sich nach dem Standort, nicht nach der persönlichen
Konfession. Ohne Bundesland gelten bundesweite gesetzliche Feiertage. Die Option
im Ladeziel ergänzt die Wochentage; sie schließt Feiertage an bereits ausgewählten
Wochentagen nicht aus. Auch reine Feiertagspläne sind möglich.

Bestehende Einzelpläne erscheinen unverändert als ein Ladeziel. Nach dem ersten
Speichern der neuen Liste ersetzt sie den alten Einzelplan. Die nativen Entitäten
für Zeitplan und Abfahrtsdatum/-zeit sind danach nicht verfügbar; die Liste wird
im Fahrzeugpanel bearbeitet. Der native Standard-Ziel-SoC steuert dann nur noch
die Schnellladung. Speichergrenzen, PV-Ladestartparameter, Einspeisereserve,
Regelintervall und Feiertagsregion bleiben für alle Fahrzeuge gemeinsam.
Der Stromfluss zeigt jedes konfigurierte Fahrzeug mit eigenem Namen, Ladeleistung,
fünf SoC-Balken und eigener Verbindung zur Energiezentrale. Dies gilt auch bei nur
einem Fahrzeug. Ein Klick auf das Fahrzeug öffnet dessen Messwerte, SoC und
EOS-Zeitplan. Bis zu acht Fahrzeuge stehen untereinander im Diagramm; dessen Höhe
passt sich der Anzahl sichtbarer Verbraucher an. Nicht angeschlossene oder nicht
erreichbare Fahrzeuge bleiben ausgegraut, ohne Hinweismeldung im Knoten; der
Zustand ist im Tooltip und für Screenreader verfügbar. Unbekannte Messwerte bleiben
unbekannt. Geplante Moduswechsel und das erwartete Erreichen des Ladeziels erscheinen je
Fahrzeug mit dessen Namen in der Liste **Was als Nächstes passiert**. Es entstehen eigene native Sensoren
für Leistung, SoC und Status jedes Fahrzeugs. Die Fahrzeug-ID bestimmt deren Identität.

Alle Regler verwenden denselben Netzanschluss. Nicht gemessene Leistungserhöhungen
werden bereits reserviert; Minderungen werden erst nach Messung frei. Bei knappem
Budget hat die Reihenfolge in der Liste Vorrang. Beim Abschalten werden alle Ladepunkte
pausiert und der Speicher freigegeben. Die Hausleistung zieht alle gemessenen
Fahrzeugleistungen genau einmal ab.

Die EOS-Lösungsantwort enthält eine EV-Prognose. Sie wird nur bei eindeutiger
Zuordnung der gespeicherten `device_id` zum entsprechenden Fahrzeug angezeigt.
Eine ausschließlich aus 0 % bestehende Zukunftskurve hat keinen Vorrang vor
einem bekannten positiven Fahrzeug-SoC. Ohne geplantes Fahrzeug stellt EOS
solche Nullkurven bereit; stattdessen wird der lokale Ersatzverlauf verwendet.
Fremde, fehlende oder widersprüchliche IDs übernehmen keine EOS-Kurve. Für diese
Fahrzeuge zeigt das Backend stattdessen eine ausdrücklich gekennzeichnete lokale
SoC-Schätzung, sofern ein gültiger aktueller SoC vorliegt. Ohne abschätzbare
PV-Ladung bleibt sie konstant. Eine PV-Schätzung benötigt ein angeschlossenes
Fahrzeug, aktiviertes PV-Laden, bekannte Mindest-/Maximalleistung, Kapazität,
Ladeeffizienz sowie Prognosen für PV und Hausverbrauch. Sie berücksichtigt
Einspeisereserve, prognostizierte Speicherladung und andere prognostizierte
Fahrzeuglasten. Bei mehreren PV-Fahrzeugen wird der verbleibende Überschuss
konservativ aufgeteilt. Fehlende Prognoseintervalle werden nicht durch aktuelle
PV-Leistung ersetzt. Die Schätzung ist keine Ladezusage und wird nicht zur
Steuerung oder als Messwert an EOS übergeben. PV-Prognose und ressourcenspezifische
EOS-Moduspläne bleiben verfügbar. Fahrzeughistorie wird lokal ab Einrichtung
geführt; ältere individuelle Influx-Verläufe werden hier noch nicht geladen.

## Dynamische Hardware-Plugins

**Victron**-Anlagen lassen sich über die offizielle **Victron GX**-Integration oder
**Victron Venus MQTT / HACS** anbinden: [Plugin einrichten](../VICTRON.md) (Messwerte und
optionale ESS-Mode-2-Steuerung). Alternativ [Victron GX direkt über Modbus TCP](../VICTRON_MODBUS.md)
anbinden, ohne zusätzliche Victron-Integration oder HA-Sensoren.

**go-e Charger – lokale HTTP-API v2** bindet neuere go-e Charger direkt über ihre
lokale API an. Ladeleistung, Freigabe, Stromgrenzen und optional die Phasenumschaltung
benötigen keine zusätzliche HA-Wallboxintegration. Die API-Version steht im
Plugin-Namen. [Einrichtung und Voraussetzungen](../PLUGINS.md#go-e-charger-direkt-über-die-lokale-http-api-v2).

Für den **Deye SUN-12K-SG04LP3-EU** ist eine lokale Anbindung über ein
Modbus-TCP↔RTU-Gateway verfügbar. Messwerte benötigen keine zusätzliche
HA-Sensorintegration; kompatible Firmware kann optional über den Remote-Modus
mit Watchdog gesteuert werden. Der Monitoring-Anschluss muss zur Hardwareversion
passen. [Anschluss, Einrichtung und Grenzen](../PLUGINS.md#deye-sun-12k-sg04lp3-eu-direkt-über-modbus).
Für ein Gateway auf Basis von ESPHome gibt es eine
[Anleitung mit Beispielkonfiguration](../deye-esphome-gateway.md).

Für **Deye, Sunsynk und Sol-Ark mit SolarAssistant** steuert die Energiezentrale den Speicher
über die Entitäten, die SolarAssistant in Home Assistant anlegt (Lade-, Entlade- und
Netzladestrom, Ziel der sechs Zeitfenster): ohne eigene Verbindung zum Wechselrichter und mit
[Probebetrieb](control.md#probebetrieb-mitrechnen-ohne-zu-schreiben). Die Erkennung nennt, welche nötige
Entität fehlt oder in Home Assistant ausgeschaltet ist. Weil der Wechselrichter jeden geschriebenen
Wert im Flash-Speicher ablegt, schreibt das Plugin einen Strom nur ab einem Schritt (Vorgabe 2 A
oder 5 %), wiederholt nicht bestätigte Werte nicht endlos, und die Diagnose zählt die
Schreibvorgänge je Einstellung und Tag.
[Verbindung, Einstellungen und Grenzen](../PLUGINS.md#solarassistant-deye-sunsynk-sol-ark-über-home-assistant).

Für **Huawei SUN2000 mit LUNA2000** gibt es eine lokale Anbindung über den SDongle
per Modbus TCP. Messwerte von Wechselrichter, Akku und Huawei-Netzzähler brauchen
keine zusätzliche HA-Integration; die Akkusteuerung ist optional.
[Voraussetzungen, Einrichtung und Grenzen](../PLUGINS.md#huawei-sun2000-mit-luna2000-über-modbus-tcp).

Für **SMA** (Hybrid-, Batterie- und PV-Wechselrichter) gibt es eine lokale Anbindung per
Modbus TCP. Beim Speicher kann sie optional Laden und Entladen begrenzen und, getrennt
erlaubt, aus dem Netz laden (kurz an einem Sunny Tripower Smart Energy geprüft).
[Voraussetzungen, Messwerte und Steuerung](../PLUGINS.md#sma-über-modbus-tcp).

Speicher-/Wechselrichter und Wallboxen werden über versionierte Interfaces und lokale,
dynamisch erkannte Plugins angebunden. Fronius und NRGkick sind eigene Plugins;
zusätzlich gibt es für beide Gerätearten **Generic Home Assistant**. Plugin-Name,
Fähigkeiten (z. B. Phasenumschaltung) und Konfigurationsfelder kommen vom Plugin.

Unter **Konfigurieren → Geräte → Gerät hinzufügen** zuerst die Geräteart,
dann das Plugin dieses Geräts auswählen und dessen Parameter konfigurieren.
Jeder Speicher, PV-Wechselrichter und jede Wallbox kann ein anderes Plugin nutzen.
Vorhandene Geräte erscheinen dort direkt als Liste mit ihrem Namen. Einen Eintrag
zum Bearbeiten auswählen; „Dieses Gerät entfernen“ in dessen Dialog löscht es nach
Bestätigung. Neue Installationen beginnen mit leerer Liste. Wallboxen werden zusammen
mit ihrem Fahrzeug eingerichtet. Bestehende Fronius-Untergeräte werden beim ersten
Speichern in die allgemeine Geräteliste übernommen. Bis zu acht Speicher/PV-Geräte
sind möglich. EOS kennt nur einen Hausspeicher: Mehrere Speicher werden als ein Speicher
mit der Summe ihrer Kapazitäten sowie Lade- und Entladeleistungen übergeben; dieselben
Summen nutzen Regelung und Anzeige. Die gemeinsame EOS-Planung mehrerer Batterien bleibt eine Näherung,
die in der Verbindungsansicht gekennzeichnet ist.
Die typisierten Felder erscheinen als native HA-Auswahlfelder; JSON für die gesamte
Hardwarekonfiguration ist im normalen Ablauf nicht mehr erforderlich.

Alle Plugin-Messwerte und Schreibvorgaben durchlaufen eine zentrale Prüfung.
Fehlende Messwerte bleiben fehlend; NaN, falsche Einheiten/Skalen und unmögliche
Werte werden nicht als gültige Regelgrößen übernommen. Ohne deklarierte
Phasenumschaltfähigkeit bleibt die Regelung bei der vorhandenen Phasenanzahl.

Die vollständige Schnittstelle, Plugin-Erweiterung und Beispiele sind in
[PLUGINS.md](../PLUGINS.md) beschrieben. Helfer für die generische Anbindung stehen in
[generic_hardware_helpers.yaml](../../examples/generic_hardware_helpers.yaml).
