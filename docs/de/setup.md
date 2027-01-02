# Installation und Einrichtung

Installation, geführte Ersteinrichtung, Quellsensoren und InfluxDB.

[Startseite](../../README.de.md) · Installation und Einrichtung · [Geräte](devices.md) · [Steuerung](control.md) · [Verbrauch und Kosten](costs.md) · [Oberfläche](panel.md) · [Messwerte prüfen und Fehler beheben](troubleshooting.md)

## Installation

Für die anschließende EOS-Konfiguration steht unter **Einstellungen → EOS-Assistent**
ein geführter Ablauf bereit: Standort mit optionaler Smartphone-Ortung, PV-Flächen,
Geräteprofile, Tarife, Verbrauch und Planung. Er zeigt eine Vorschau und speichert
die bestätigten Änderungen dauerhaft in EOS. Neue Hardware vorher in der
Home-Assistant-Konfiguration der Integration hinzufügen. [Anleitung und Voraussetzungen](eos-setup.md).

Voraussetzung: Home Assistant **2026.12.2 oder neuer** und ein erreichbarer
EOS-Server. Ältere Versionen laden die JSON-Bibliothek `orjson` 3.13.0 mit bekannten
Sicherheitslücken; ab 2026.12.2 verwendet Home Assistant stattdessen `meteorjson`.
Installiert wird über den Marketplace, der seit Home Assistant 2026.11
eingebaut ist; HACS ist nicht mehr nötig.

1. **Einstellungen → Marketplace** öffnen. Beim ersten Besuch zeigt Home Assistant einen
   Risikohinweis: **Ich bin mir der Risiken bewusst und stimme zu** anhaken, dann
   **Fortfahren**. Oben rechts **Über Link hinzufügen** wählen.
2. `https://github.com/Akkudoktor-EOS/EOS-Energiezentrale` eintragen, **Hinzufügen**
   wählen und EOS Energiezentrale installieren. Ein Repository über einen Link
   hinzuzufügen braucht eine GitHub-Verbindung: Home Assistant zeigt einen Code, den du
   auf GitHub eingibst; dafür ist ein GitHub-Konto nötig. Die Installation aus dem
   Katalog des Marketplace kommt ohne GitHub aus.
3. Home Assistant neu starten.
4. Einstellungen → Geräte & Dienste → Integration hinzufügen → **EOS Energiezentrale**.
5. Im Assistenten nacheinander angeben: EOS-Adresse, Zuhause und Jahresverbrauch,
   Solaranlage, Geräte (Speicher, Wechselrichter, Fahrzeuge), Strompreis und Einspeisevergütung.
   Eine Zusammenfassung zeigt vor dem Schreiben, was in EOS geändert wird. Danach lässt
   EOS einmal planen; der erste Plan einer frisch installierten EOS dauert bis zu drei
   Minuten, weil sie zuerst Preis- und Wetterdaten lädt. Die Messwerte des Hauses
   (Netzanschlussleistung, Hausverbrauch, PV-Leistung) kommen später unter
   **Konfigurieren → Messwerte des Hauses**; ohne sie rechnet EOS mit dem Jahresverbrauch.
6. Das Panel **EOS Energiezentrale** in der Seitenleiste öffnen. Messwerte zunächst
   im Lesemodus prüfen. Erst danach über **Steuerung übernehmen** im Statusband alle
   steuerbaren Bereiche oder unter **Einstellungen → System → Gerätesteuerung** nur die
   Speichersteuerung bzw. die E-Auto-Ladesteuerung einschalten.

Alternativ `custom_components/eos_energiezentrale` aus einem Release-Tag nach
`/config/custom_components/eos_energiezentrale` kopieren und HA neu starten. Releases
enthalten das gebaute Panel-Bundle `panel/web/vue/eos-vue.js`. Aus einem Quellbranch
vorher das Frontend bauen (Node.js 24):

```sh
cd frontend
npm ci
npm run build
```

Der Build schreibt das Bundle nach `custom_components/eos_energiezentrale/panel/web/vue/`;
danach den gesamten Ordner `custom_components/eos_energiezentrale` kopieren.
Eine Aufnahme in den Katalog des Marketplace ist dafür nicht erforderlich.

Für Release Candidates und Entwicklungsstände im Marketplace auf der Seite der
Integration im Menü **Vorabversionen einschließen** aktivieren; der Release-Titel nennt den Branch.

## Konfiguration

Die Energiezentrale wird unter **Einstellungen → Geräte & Dienste → Integration
hinzufügen → EOS Energiezentrale** eingerichtet. Die geführte Ersteinrichtung endet
mit einem Plan von EOS; danach gibt es drei Orte für Änderungen:

- **Geräte** (Speicher, PV-Wechselrichter, Fahrzeuge, Haushaltsgeräte) auf der Seite
  der Integration: **Speicher hinzufügen**, **PV-Wechselrichter hinzufügen**,
  **Fahrzeug hinzufügen**, **Haushaltsgerät hinzufügen**. Je Gerät öffnet
  **Neu konfigurieren** ein Menü „Was willst du ändern?“ mit den Seiten des Geräts
  (siehe [Geräte Seite für Seite](#geräte-seite-für-seite)); **Löschen** entfernt es.
- **Optionen** (**Konfigurieren**): nur Einstellungen der ganzen Anlage, je Thema ein
  kurzer Schritt: Verbindung, Messwerte des Hauses, Netz & Grenzen, Regelung (Experte),
  Verlauf (InfluxDB), Sprache & Wartezeit (Experte) und **Einrichtung erneut ausführen**.
- Alltägliche Einstellungen im Panel.

### Geführte Ersteinrichtung

Die Einrichtung ist für Menschen ohne Vorwissen gebaut: ein Thema je Seite, ein, zwei Sätze, wozu
der Wert gebraucht wird und wo er steht (Stromrechnung, Datenblatt, App des Herstellers), und nur
Fragen, die Home Assistant nicht selbst beantworten kann. Was sich ableiten lässt, wird nicht
gefragt; selten geänderte Werte stehen eingeklappt unter **Erweitert**. Eine Wohnung ohne
Solaranlage mit einer Steckdose für die Spülmaschine braucht 8 Seiten, ein Haus mit Solaranlage,
erkanntem Speicher und Börsenstrompreis 11.

EOS steuert nach der Einrichtung nichts: Jeder Speicher und jede Wallbox wird zuerst **nur
angezeigt** („EOS plant, steuert aber noch nichts“). Gesteuert werden sie erst, wenn im
Panel die Steuerung für sie eingeschaltet wird. Ein Haushaltsgerät startet erst von selbst, wenn du nach
der Einrichtung seinen [automatischen Start](devices.md#haushaltsgeräte-anlegen-und-einplanen) erlaubst.

| Seite | Fragt | Hinweis |
|---|---|---|
| Mit EOS verbinden | Adresse von EOS | Die Seite sagt, was EOS ist. Hat Home Assistant EOS schon im Netz gefunden (siehe [EOS automatisch finden](#eos-automatisch-finden)), steht dessen Adresse im Feld. Sonst sucht die Einrichtung EOS zuerst als Add-on unter seiner internen Adresse (`http://ec9bffb2-eos:8503`, lokal installiert `http://local-eos:8503`), dann unter `http://eos:8503`, `http://homeassistant.local:8503` und `http://localhost:8503` und trägt nur eine Adresse ein, unter der EOS antwortet; findet sie keins, verweist sie auf die Installationsanleitungen von EOS. |
| Messwerte des Hauses | Solarleistung, Netzleistung, Hausverbrauch | Nur wenn das Energie-Dashboard keine Leistungssensoren nennt und Home Assistant passende Messwerte kennt; sonst entfällt die Seite. Nennt das Dashboard mehrere Solaranlagen, fragt die Seite nach einem Sensor mit ihrer gesamten Leistung, auch wenn eine davon keinen Leistungssensor hat. Anlagen, die nur aus importierten Statistiken bestehen, zählen dabei nicht. Die übrigen Werte des Dashboards werden ohne Frage übernommen und in der Zusammenfassung genannt. Ohne Messwerte rechnet EOS mit dem Jahresverbrauch. |
| Dein Zuhause | Standort, Stromverbrauch im Jahr | Standort aus Home Assistant vorbelegt. |
| Deine Solaranlage | Größe in kWp, Himmelsrichtung, Dachneigung, „noch eine Dachfläche“ | Keine Solaranlage: Feld leer lassen. Dann gibt es keine PV-Vorhersage und keine Frage nach der Einspeisung. „Ja“ mit 0 kWp gibt es nicht. Flächen, die EOS schon hat, bleiben mit allen Angaben (Verluste, Horizont, Leistungsgrenze) erhalten; **Bisherige Flächen ersetzen** korrigiert eine Eingabe, statt eine weitere Fläche anzulegen. |
| Deine Geräte | Eine Liste zum Anhaken | Was Home Assistant schon kennt (siehe [Gefundene Geräte](#gefundene-geräte)), mit dem Namen aus Home Assistant und Hersteller und Modell in Klammern, dazu **Speicher / E-Auto / Haushaltsgerät von Hand eintragen**. Steht schon ein E-Auto in der Liste (auch als „E-Auto an der Wallbox“) oder ist eines eingetragen, heißt der Eintrag **Weiteres E-Auto von Hand eintragen**. Nichts angehakt heißt: keine Geräte. |
| je angehaktem Gerät eine Seite | nur, was Home Assistant nicht weiß | Speicher: Name, Größe, bei einem Gerät mit eigener Netzwerkadresse diese Adresse, „Darf EOS den Speicher steuern?“ (Vorgabe: nur anzeigen). E-Auto: Name, Akkugröße, Ladestand, Wallbox. Haushaltsgerät: Art, Name, Schalter. Siehe [Geräte Seite für Seite](#geräte-seite-für-seite). |
| Wie bezahlst du deinen Strom? | Festpreis (mit Preis), Börsenpreis, Tibber oder feste Preise je nach Uhrzeit | Siehe [Strompreis und Einspeisung](#strompreis-und-einspeisung). Preiszone und Mehrwertsteuer kommen aus dem Land von Home Assistant und stehen unter **Erweitert**. Kein Preis ist vorbelegt. |
| Günstigeres Netzentgelt? | nein / weiß nicht, Modul 1, 2 oder 3 | Nur mit Speicher oder E-Auto (beim erneuten Ausführen auch mit Wärmepumpe). Siehe [§14a EnWG](#14a-enwg). |
| Einspeisung | feste Vergütung, Direktvermarktung, keine Vergütung | Nur mit Solaranlage. Die feste Vergütung ist aus dem Energie-Dashboard vorbelegt, wenn dort eine steht. |
| Messwerte geprüft | – | Nur wenn Sensoren für PV, Netz oder Hausverbrauch gesetzt sind. Die Seite steht zuletzt, weil erst dann die Größe der Anlage und der Jahresverbrauch bekannt sind, und sagt in ein bis drei Sätzen, was die Prüfung der letzten Tage fand oder dass sie nach 24 Stunden folgt. Sie ändert nichts und hält die Einrichtung nie auf. Siehe [Prüfung der Messwerte](#prüfung-der-messwerte). |
| Zusammenfassung | – | Zeigt in ganzen Sätzen, was in EOS eingetragen wird. |
| Ergebnis | – | Die Einrichtung schreibt die Einstellungen über den [EOS-Einrichtungsassistenten](eos-setup.md) in EOS und lässt EOS einmal planen. Die Seite nennt je Gerät, ob es im Plan ist oder warum nicht (etwa „wird nur angezeigt“ bei einem E-Auto ohne Wallbox), sagt, dass der letzte Knopf den Eintrag anlegt, wo der Plan zu sehen ist (Seitenleiste **EOS Energiezentrale**) und dass noch nichts geschaltet wird. Hat EOS keinen Plan, nennt sie den Grund und bietet **Noch einmal versuchen**, **Angaben ändern** (Zuhause, Solaranlage, Geräte hinzufügen oder entfernen, Strompreis) und **Trotzdem fertigstellen**. |

**Einrichtung erneut ausführen** (Optionen) zeigt dieselben Seiten ohne die Geräte und nennt, was
zurzeit gilt.

Panelsprache (`auto`: Sprache von Home Assistant) und Wartezeit auf EOS (10 s)
stehen nur in den Optionen unter **Sprache & Wartezeit (Experte)**.

#### Strompreis und Einspeisung

Die Einrichtung schreibt den Tarif über den [EOS-Einrichtungsassistenten](eos-setup.md) in EOS
(Schlüssel aus `elecprice`, `elecfee`, `feedintariff` von EOS):

| Auswahl | Fragt | In EOS |
|---|---|---|
| Fester Preis | Preis mit allen Steuern und Abgaben | `elecprice.provider: ElecPriceFixed`, ein Tagesfenster; Gebühren 0 |
| Dynamischer Preis | Preiszone, Aufschlag (Netzentgelt, Abgaben, Marge), Mehrwertsteuer | Für DE-LU `ElecPriceResidualLoad` (Preisprognose bis 5 Tage), wenn EOS ihn kennt, sonst `ElecPriceEnergyCharts`, jeweils mit `energycharts.bidding_zone`; ein Börsenpreis-Anbieter, den EOS schon hat, bleibt. Aufschlag und Mehrwertsteuer in `elecfee.elecfeefixed.consumption_amt_kwh` / `consumption_percent_amt` |
| Tibber | Token (Passwortfeld), Zuhause-ID optional | `ElecPriceTibber` mit `tibber.access_token`; Gebühren 0, weil Tibbers Preis Steuern und Netzentgelt enthält. Der Token geht nur an EOS; Home Assistant speichert ihn nicht, das Protokoll nennt ihn nicht. Hat EOS schon einen, bleibt das Feld leer. |
| Zeitvariabler Tarif, eigene Zeitfenster | Abschnitte **Normalpreis**, **Günstige Zeiten** und **Teure Zeiten**, je Preis und Zeiten als Text, z. B. `0-6` oder `10:00-14:00, 22-24` (Gedankenstrich geht auch, `24` ist das Tagesende, `22-6` geht über Mitternacht; ohne Überschneidung, höchstens so viele Preiswechsel, wie EOS annimmt). Ein leerer Abschnitt wird nicht genutzt. Früher gespeicherte Fenster erscheinen beim erneuten Öffnen als Text; mehrere günstige Fenster mit verschiedenen Preisen zeigen dabei den Preis des ersten | `ElecPriceFixed` mit Tagesfenstern in `elecpricefixed.elecprice_marketprice_amt_kwh`; Gebühren 0 |
| Zeitvariabler Tarif, später einrichten | Beispiel und normaler Preis, günstiger/teurer Preis optional | Wie oben mit Beispielwerten: „günstige Nacht (z. B. Go)“ 0–5 Uhr günstig; „Wärmepumpen-Tarif mit Mittags- und Nachtfenster (z. B. Heat)“ 2–6 und 12–16 Uhr günstig, 17–21 Uhr teuer. Ohne eigene Preise: günstig 10 ct/kWh unter, teuer 10 ct/kWh über dem normalen Preis. Die Zusammenfassung nennt sie Beispielwerte; anpassen unter **Optionen → Einrichtung erneut ausführen**. Es sind keine Tarife eines Anbieters. |
| Feste Einspeisevergütung | Vergütung in ct/kWh | `feedintariff.provider: FeedInTariffFixed`; `direct_marketing_enabled: false` |
| Direktvermarktung | Börsenpreis von Energy-Charts (mit Preiszone) oder SMARD, Gebühr des Direktvermarkters | `FeedInTariffEnergyCharts` (`energycharts.bidding_zone`) bzw. `FeedInTariffSMARD`, `direct_marketing_enabled: true`; die Gebühr wird über `elecfee.elecfeefixed.feedin_amt_kwh` vom Börsenpreis abgezogen. EOS nimmt keine negativen Werte, ein Bonus lässt sich deshalb nicht eintragen. |
| Keine Vergütung | – | `FeedInTariffFixed` mit 0 |

Bei fester Vergütung und ohne Vergütung setzt die Einrichtung die Gebühr des Direktvermarkters auf 0
und schaltet die Direktvermarktung aus, wo EOS den Schalter kennt. Die Antworten zum Tarif (ohne Token)
merkt sich der Eintrag, damit **Einrichtung erneut ausführen** sie wieder zeigt; die Regelung liest sie
nicht und wird ihretwegen nicht neu geladen.

#### §14a EnWG

Für eine Wärmepumpe, Wallbox oder einen Speicher, der beim Netzbetreiber als steuerbares Gerät nach
§14a EnWG angemeldet ist:

| Auswahl | Wirkung in EOS |
|---|---|
| Nein / weiß nicht | keine |
| Modul 1 (pauschale Gutschrift) | keine: der Preis pro kWh bleibt gleich. Der Anlagen-Check zieht die Gutschrift dann bei jedem Tarif ab. |
| Modul 2 (eigener Zähler, reduziertes Netzentgelt) | keine. EOS kennt bisher einen Strompreis für das ganze Haus und rechnet auch für dieses Gerät mit ihm; die Wahl wird gespeichert und die Seite sagt das. |
| Modul 3 (zeitvariables Netzentgelt) | Standard-, Hoch- und Niedertarif (ST, HT, NT, netto aus dem Preisblatt des Netzbetreibers) in den Abschnitten **Normaltarif (Standardtarif)**, **Niedertarif** und **Hochtarif**, NT und HT je mit Zeiten als Text wie beim zeitvariablen Tarif (z. B. Hochtarif `17-21`, Niedertarif `10-14`, sonst Normaltarif). Ein leerer Abschnitt wird nicht genutzt; ein Fehler (Format, Überschneidung von NT und HT) steht am Abschnitt mit einem Beispiel. Der eingegebene Strompreis enthält schon das ST-Netzentgelt; EOS rechnet nur den Unterschied (HT − ST bzw. NT − ST) dazu. Fester und zeitvariabler Preis: mit 19 % Mehrwertsteuer in die Preisfenster von `elecpricefixed` eingerechnet. Dynamischer Preis: als Zeitfenster in `elecfee.elecfeefixed.consumption_amt_kwh` auf den Aufschlag, EOS rechnet die Mehrwertsteuer dazu. Tibber: Tibbers Preis gilt unverändert, die Seite sagt das. EOS nimmt keine Werte unter 0; fiele ein Preis darunter, nennt die Seite das. **Später einrichten** ändert nichts und erinnert in der Zusammenfassung. |

Der EOS-Einrichtungsassistent nimmt die Zeitfenster der Netzentgelte als optionales Feld `fee_zones`
(`{start, fee_ct}`); hat EOS solche Fenster, gibt er sie im Entwurf zurück, damit das Panel sie unverändert
lässt.

#### Gefundene Geräte

Für die Seite **Deine Geräte** sucht die Einrichtung in den Geräte- und Entitätsregistern von
Home Assistant und im Energie-Dashboard (Akku, einzelne Verbraucher), was es schon gibt
(`flow/detect.py`, nur lesend, ohne Netzwerk). Gefundenes steht in der Liste zum Anhaken, mit dem
Namen, den das Gerät in Home Assistant trägt, und Hersteller und Modell in Klammern; vorgewählt
ist, was sicher erkannt wurde. Für jedes angehakte Gerät folgt eine Seite, schon ausgefüllt:
Plugin (die Auswahl entfällt), Name, Messwerte, beim E-Auto die Wallbox, an der es gefunden
wurde, sonst die einzige gefundene. Nichts angehakt heißt: keins. Auf der Integrationsseite
zeigen **Speicher hinzufügen**, **Fahrzeug hinzufügen** und **Haushaltsgerät hinzufügen** die
Liste zum Auswählen eines Geräts, mit **Ein anderes von Hand eintragen**. Ein Gerät, dessen
Entitäten schon ein Gerät dieser Einrichtung nutzt, wird nicht mehr angeboten. Was die Erkennung
ein Gerät nennt („Speicher über Home Assistant“, „E-Auto an der Wallbox“, „Akkupacks (nur
Messwerte)“), steht in der Sprache des Nutzers.

Erkannt wird nach Integration (Tabelle `INTEGRATIONS` in `flow/detect.py`), sonst nach Name,
Modell und Entitäten eines Geräts. Ein Akku im Energie-Dashboard ist dafür nicht nötig; er
macht einen Speicher über Home Assistant nur sicher.

- **Speicher:** ein Akku-Ladezustand in % mit Leistungssensoren. Zeigt eine
  Speicher-Integration eine Anlage als mehrere Geräte (Victron: System, Batteriemonitor,
  Wechselrichter), wird sie einmal angeboten.
- **Wallbox:** ein Gerät, dessen Name oder Modell Wallbox, EVSE, Ladestation oder Ladepunkt
  sagt, oder eines mit Stecker-Sensor, Ladeleistung und Ladestrom in A. Sie ist nie ein
  Speicher, auch wenn sie den Ladezustand des Autos meldet. Zeigen zwei Integrationen dieselbe
  Wallbox (dieselbe Adresse oder Seriennummer in der Gerätekennung), wird sie einmal angeboten,
  mit dem Gerät, das mehr Felder füllt.
- **E-Auto:** ein Ladezustand mit Reichweite oder Stecker-Sensor. Ohne Fahrzeug-Integration
  wird das Auto angeboten, dessen Ladezustand eine Wallbox meldet („E-Auto an der Wallbox“),
  zusammen mit dieser Wallbox; nie vorgewählt.
- **Haushaltsgerät:** eine Steckdose (Shelly, Tasmota, TP-Link, FRITZ!, ZHA; über MQTT, etwa
  aus Zigbee2MQTT, ein Gerät mit eigenem Schalter), wenn ihr Name die Art nennt (Waschmaschine,
  Spülmaschine …) oder das Energie-Dashboard sie als Verbraucher führt; eine Steckdose ohne
  solchen Namen (etwa eine Lampe) wird nicht angeboten. Geschaltet wird der Schalter der
  Steckdose, keine ihrer Einstellungen (LED, Tastensperre).
- **Energiemanager** (ein Gerät mit Werten für Akku, Wallbox oder Auto und Heizung zugleich):
  höchstens als „Speicher über Home Assistant“ mit seinem Ladezustand, nie vorgewählt und ohne
  Steuerfelder.
- **Akkupacks** (ein BMS je Pack): neben einem Speicher gar nicht, allein als ein Eintrag
  „Akkupack (nur Messwerte)“ mit dem Ladezustand des ersten Packs.
- Entitäten, die eine andere Home-Assistant-Instanz spiegelt (`remote_homeassistant`), werden
  nicht angeboten; das Gerät selbst wird dort gefunden.

Ein Feld bekommt eine Entität nur, wenn Art, Geräteklasse und Einheit passen (Leistung in
W oder kW, Ladezustand als Akku in %, Ladestrom in A), ihr Name das Feld nennt und nichts
anderes (Wallbox, Auto, Heizung, Haushaltsgerät). Eine Grenze, ein Ziel- oder Sollwert ist
kein Messwert; eine vorzeichenbehaftete Akkuleistung ist weder Lade- noch Entladeleistung des
Speichers über Home Assistant. Passt keine Entität oder passen zwei gleich gut, bleibt das Feld
in der Fundliste leer; die Seite des Geräts schlägt dafür nur Entitäten desselben Geräts vor,
nach denselben strengen Regeln (lieber leer als falsch). So bekommt ein Energiemanager als
Speicher seinen Ladestand und seine Akkuleistung mit Vorzeichen, nie die Sollleistung des
Heizstabs oder die Leistung der Wallbox. Ein Energiemanager oder Akkupacks lassen sich als
Speicher anlegen, der nur gemessen wird: mit einem Leistungssensor mit Vorzeichen oder allein
mit dem Ladestand. Deaktivierte Entitäten und Diagnosewerte werden nicht verwendet.

Stand der Erkennung je Integration: **HA core** heißt in Home Assistant 2026.12 enthalten und
mit nachgebauten Registern getestet; **echtes Register** heißt Geräte, Entitäten, Einheiten
und Kennungen wie im Register einer echten Installation nachgebaut und getestet. Beides ist
kein Test am Gerät. **nur Name** heißt nach dem Namen der Integration erkannt und ungetestet.

| Art | Integration (Domain) | Plugin | Stand |
|---|---|---|---|
| Speicher | `victron_gx`, `fronius`, `solaredge`, `sma`, `solarman`, `growatt_server`, `goodwe` | Victron GX, Fronius Modbus, SMA Modbus (nicht vorausgewählt), sonst Speicher über Home Assistant | HA core |
| Speicher | `solaredge_modbus` (auch die gleichnamige HACS-Integration) | SolarEdge über Home Assistant, `solaredge_ha`: Ladestand und Akkuleistung; die Einstellungen zum Steuern werden auf der Steuerungsseite gewählt | HA core |
| Speicher | beliebige Integration (meist `mqtt`) mit Entitäten, deren `unique_id` auf `_inverter_<Nummer>_<Einstellung>` endet (SolarAssistant: Deye, Sunsynk, Sol-Ark) | SolarAssistant über Home Assistant, `solarassistant`; nennt fehlende oder ausgeschaltete Steuer-Entitäten. Erkannt an der Kennung, nicht am Namen | Kennung aus einer Deye-Anlage, nicht öffentlich belegt |
| Speicher | `victron` (HACS, Victron über Modbus TCP) | Victron GX (Modbus), `victron_modbus`; fragt nur die Adresse des GX. Nie vorgewählt | echtes Register |
| Speicher | `huawei_solar`, `victron_mqtt`, `fronius_modbus`, `sungrow`, `sungrow_modbus`, `deye` | Huawei Modbus, Victron über HA, Fronius, Sungrow Modbus (vorausgewählt nur, wenn der Akku im Energie-Dashboard steht), sonst Speicher über Home Assistant | nur Name (HACS) |
| Akkupack | `bms_ble` | – (nur Messwerte) | echtes Register (HACS) |
| Akkupack | `jk_bms`, `batmon`, `daly_bms` | – (nur Messwerte) | nur Name |
| E-Auto | `tesla_fleet`, `teslemetry`, `tessie`, `bmw_connected_drive`, `renault`, `nissan_leaf`, `volvo` | – | HA core |
| E-Auto | übrige Fahrzeug-Integrationen der Vorschlagsliste (z. B. `volkswagen_we_connect_id`, `volkswagencarnet`, `kia_uvo`, `myskoda`, `mbapi2020`, `polestar_api`, `ford`) | – | nur Name |
| Wallbox | `openevse` | Wallbox über Home Assistant: Ladeleistung, Ladestrom, Stecker; Freigabe und Phasen bleiben leer | HA core und echtes Register |
| Wallbox | `shelly` (Shelly EV Charger „Top AC Portable“) | Wallbox über Home Assistant: Ladeleistung, Status, Freigabe, Ladestrom; Phasen bleiben leer (dreiphasig), Phasenumschaltung aus, siehe [Einrichtung](../PLUGINS.md#shelly-ev-charger-top-ac-portable) | HA core, am Gerät geprüft |
| Wallbox | `nrgkick`, `wallbox`, `keba` | NRGkick, sonst Wallbox über Home Assistant | HA core |
| Wallbox | `goecharger_api2`, `goecharger`, `ocpp`, `easee`, `openwbmqtt` | go-e (HTTP v2), OCPP, sonst Wallbox über Home Assistant | nur Name |
| Haushaltsgerät | `home_connect`, `miele`, `lg_thinq`, `electrolux` | – | HA core |
| Haushaltsgerät | `electrolux_status` | – | nur Name |

Die HACS-Integration `victron` liest das GX über Modbus TCP. Ihre Auswahl- und Zahlen-Entitäten
tragen weder die Optionen noch die Einheiten, die die Plugins für Victron-Entitäten
(`victron_gx`, `victron_ha`) zum Steuern brauchen. Angeboten wird deshalb das Plugin, das
dasselbe GX selbst über Modbus TCP liest und steuert; der Dienst ist am GX schon eingeschaltet.
Siehe [Victron GX direkt über Modbus TCP](../VICTRON_MODBUS.md).

#### Geräte Seite für Seite

Ein Gerät wird in kleinen Seiten angelegt, jede mit ein, zwei Sätzen, wozu sie dient.
Ersteinrichtung und Integrationsseite zeigen dieselben Seiten. Passende Entitäten sind
vorgeschlagen: aus dem Energie-Dashboard, sonst nach Gerätetyp, Einheit und Namen. Von
den passenden gewinnt die, die am besten zu den schon gewählten Entitäten dieses Geräts
passt: dasselbe Gerät in Home Assistant (z. B. der Akku im Dashboard), dann die Integration
des gewählten Geräts, dann der gemeinsame Anfang der Entity-ID (etwa `ez_akku_` oder
`ez_wallbox_` neben `ez_auto_`), dann gemeinsame Wörter. Eine Entität, die schon ein
anderes Gerät nutzt, wird nicht vorgeschlagen, einem Fahrzeug, seiner Wallbox oder einem
Haushaltsgerät auch keine Entität des Hauses (Messwerte des Hauses, Quellen im
Energie-Dashboard wie der Hausakku); eine, die näher an einem anderen Gerät liegt, kommt zuletzt.
Optionale Messwerte bleiben leer, damit nichts doppelt zählt.

Für einen Speicher gilt „lieber leer als falsch“: Ein Messwert wird nur vorgeschlagen, wenn
Geräteklasse oder Einheit passen und der Name ihn nennt. Der Ladestand muss einen Speicher
nennen (Akku, Batterie, Speicher, SoC …); der Ladestand eines Autos, eines Telefons oder die
Batterie eines Funksensors (Diagnosewert) ist keiner. Leistung der Solaranlage, einer Wallbox,
eines Autos oder einer Heizung wird nie als Leistung des Speichers vorgeschlagen, eine Grenze,
ein Ziel- oder Sollwert und eine Nennleistung nie als Messwert. Für die PV- und die
Wechselrichterleistung eines Hybridgeräts zählen weder Netzzähler, Hausverbrauch und Notstromausgang
noch einzelne Phasen oder die Gleichstromleistung des Akkus; gibt es eine Summe („Total“, „Gesamt“),
wird sie vorgeschlagen. Was im Namen des Geräts selbst steht („PV-Wechselrichter“), zählt dafür nicht.

Das **Vorzeichen der Leistung** ist vorgewählt: beim Sensor des Energie-Dashboards nach dessen
Regel, sonst danach, ob der Ladestand in den letzten 7 Tagen bei positiver Leistung gestiegen oder
gefallen ist. Ist das nicht eindeutig, steht „Positiv = der Speicher lädt“; dann bitte prüfen.

In der Ersteinrichtung steht ein Gerät auf **einer** Seite (siehe
[Geführte Ersteinrichtung](#geführte-ersteinrichtung)); die Tabelle zeigt die Seiten auf der
Integrationsseite und unter **Neu konfigurieren**.

| Gerät | Seiten |
|---|---|
| Speicher | **Von welchem Hersteller ist dein Speicher?** (alle Hersteller mit eigenem Plugin und **Anderer Hersteller (über Home Assistant)**; vorgewählt nach der Integration des Akkus, den Home Assistant kennt, nicht nach einer PV-Integration) → **Wie ist er angebunden?** nur, wenn mehrere Plugins des Herstellers passen und die installierten Integrationen es nicht entscheiden → **Adresse** nur bei Plugins, die Größe und Leistung vom Gerät lesen (das Gerät füllt danach die Eckdaten aus; nur SMA-Geräte werden im Netz gesucht) → **Ein Gerät oder zwei?** (hängt der Speicher am Wechselrichter der Solarmodule; nur wenn das Gerät es nicht selbst beantwortet: Huawei und Deye sind Hybrid, Victron getrennt; gespeichert als `topology`, änderbar unter **Eckdaten**) → **Eckdaten** (Name, Größe, größte Lade-/Entladeleistung) → **Messwerte** (Ladestand; Leistung als ein Sensor mit Vorzeichen oder je ein Sensor für Laden und Entladen; ein Gerät mit eigener Netzwerkadresse fragt diese Adresse und prüft beim Absenden, ob dort etwas antwortet) → **Darf EOS den Speicher steuern?** (**Nur anzeigen** zuerst und ohne weitere Seite, sonst die Steuerarten des Plugins). |
| PV-Wechselrichter | **Welcher Wechselrichter?** → **Eckdaten** (Name) → **Messwerte**. Er steuert nichts. |
| Fahrzeug | **Eckdaten** (Name, Akkugröße; keine Größe ist vorbelegt) → **Datenquelle** (Ladestand, Reichweite, eingesteckt; vorgeschlagen aus einer Auto-Integration, nie der Hausakku) → **Wallbox** (vorgewählt aus einer vorhandenen Integration; „Keine eigene Wallbox / später – EOS zeigt das Auto dann nur an“ steht zuletzt) → **Wallbox** (Felder der Wallbox, Ladestrom, Phasen). Die EOS-Ressource vergibt die Einrichtung selbst; sie wird nur gefragt, wenn EOS mehrere Fahrzeuge kennt. Bei einer Wallbox über Home Assistant stehen Freigabe, Ladestrom und Phasen unter **Erweitert** und bleiben leer, bis EOS steuern soll: Ohne sie wird die Wallbox nur gemessen und angezeigt. Ist die Wallbox schon bei einem anderen E-Auto eingetragen, sagt die Seite bei welchem; dann die Felder ändern, dieses Auto ohne eigene Wallbox speichern oder es als dasselbe Auto nicht noch einmal anlegen. |
| Haushaltsgerät | **Gerät** (Art; ohne Namen heißt es wie die Art) → **Verbrauch** (Leistungssensor nach der Art vorgeschlagen, Energie, Dauer) → **Zeitfenster** → **Schalten** (Schalter desselben Geräts wie der Leistungssensor vorgeschlagen, Automatik; bei einem Home-Connect-Gerät stattdessen die Programmauswahl, danach die Seite **Programm**, siehe [Geräte mit Programmauswahl](devices.md#geräte-mit-programmauswahl-home-connect)). |

Steuerarten der Speicher, wie die Plugins sie brauchen:

| Gerät | Steuerarten |
|---|---|
| Anderer Speicher über Home Assistant | **Nur anzeigen** (keine Regler nötig) oder **Über Betriebsmodus und Lade-/Entladegrenzen** (Modus-Auswahl und beide Grenzen). Danach **Modi zuordnen**, nichts ist Pflicht („Was du leer lässt, nutzt EOS nicht“), und „ins Netz entladen“ wird nur gefragt, wenn es eingeschaltet ist: welche Option der Auswahl-Entität zu Normalbetrieb, Grenzen von EOS, Entladen sperren, aus dem Netz laden und ins Netz entladen gehört, vorgeschlagen aus den Namen der Optionen (z. B. „Entladesperre“, „Zwangsladen“). |
| Fronius GEN24 mit BYD (über Home Assistant) | **Über Betriebsmodus und Lade-/Entladegrenzen**. |
| Victron GX (Integration, Venus MQTT, Modbus) | **Nur anzeigen** oder **Über den Netz-Sollwert (ESS)**; die Werte bei Rückgabe sind mit dem heutigen Wert der Grenze vorbelegt. |
| Huawei, Deye (Modbus) | **Nur anzeigen** oder **Speicher steuern**. |
| SMA (Modbus) | **Nur anzeigen** oder **EOS darf steuern** (Lade- und Entladegrenzen; Netzladen als eigener Schalter, ab Werk aus). |
| Weitere Speicher über Modbus | **Nur anzeigen**; kann das Plugin steuern, auch **EOS darf steuern**. Was es dann darf, steht in [seinem Abschnitt](../PLUGINS.md). |
| Deye, Sunsynk, Sol-Ark über SolarAssistant | **Nur anzeigen** oder **Speicher steuern** (Art des Ziels der Zeitfenster, Ladeziel, Ruhewert, Beginn der sechs Zeitfenster; alles Weitere eingeklappt unter **Erweitert**). |
| Fronius GEN24 (Modbus) | **Speicher steuern**. |

Selten geänderte Felder mit gültigem Standard (Port, Modbus-Adresse, Wirkungsgrade,
Zuordnungen …) stehen eingeklappt unter **Erweitert**. Ein falscher Wert wird am Feld
erklärt; liegt er unter **Erweitert** oder auf einer anderen Seite, nennt die Meldung
diesen Ort. **Neu konfigurieren** öffnet die Seiten einzeln: Speicher **Eckdaten /
Messwerte / Steuerung** (bei einem PV-Wechselrichter ohne Steuerung), Fahrzeug
**Eckdaten / Datenquelle / Wallbox / Steuerung der Wallbox**, Haushaltsgerät **Gerät /
Verbrauch / Zeitfenster / Schalten** (bei einer Programmauswahl zusätzlich **Programm**); jede Seite speichert für sich, ein anderes Gerät
führt durch seine Messwerte und Steuerung. Gespeicherte Geräte behalten ihr Format,
ihre IDs und Entitäten.

#### Prüfung der Messwerte

Falsch zugeordnete Sensoren sind der häufigste Grund, warum EOS still falsch rechnet.
Die Prüfung liest Stundenmittel der letzten sieben Tage aus der Statistik von Home
Assistant (der Recorder ist optional; fehlt er, dient der lokale Verlauf) und sucht:

| Befund | Woran er erkannt wird |
|---|---|
| Vorzeichen der Netzleistung oder des Speichers umgekehrt | Mit viel PV steigt der Bezug, statt zu sinken; die Bilanz geht nur mit umgekehrtem Vorzeichen auf. Stunden am Tag, in denen der Speicher mit mehr als der PV-Leistung lädt, also aus dem Netz, zählen beim ersten Merkmal nicht. |
| Einheit um den Faktor 1000 daneben | Der Sensor liegt um den Faktor 1000 neben der Größe der Anlage oder der Anschlussgrenze, die Bilanz geht mit dem Faktor auf. |
| PV-Leistung nachts nicht null | Mittelwert in den Nachtstunden über 20 W: vermutlich ein Verbrauchs- oder Tageszähler. |
| Netz und Hausverbrauch vertauscht | Die Bilanz geht nur mit getauschten Sensoren auf. |
| Hausverbrauch oft negativ, Netz über der Anschlussgrenze | Ein Vorzeichen oder die Einheit stimmt nicht. |
| Bilanz geht nicht auf, PV über oder weit unter der Anlagengröße, Hausverbrauch passt nicht zum Jahresverbrauch | Ruhige Hinweise ohne feste Ursache. Eine PV-Leistung weit unter der Anlagengröße ist im Winter normal. |

Eine Ursache nennt die Prüfung nur, wenn genau eine Erklärung die Bilanz zum Passen
bringt; sonst nennt sie den Befund ohne Vorschlag. Mit zu wenig Verlauf (weniger als 24
Stunden) sagt sie nur, dass sie später prüft, und verwendet bei fehlendem Hausverbrauch
den aus PV, Netz und Speicher errechneten Wert.

- **Einrichtung:** Die Seite **Messwerte geprüft** steht zuletzt vor der Zusammenfassung.
  Sie nennt das Ergebnis in ein bis drei Sätzen und ändert nichts.
- **Konfigurieren → Messwerte des Hauses:** Wer einen der Sensoren PV, Netz oder
  Hausverbrauch ändert, sieht die Seite vor dem Speichern; das Speichern bleibt immer möglich.
- **Danach** prüft die Integration zwei Minuten nach dem Start und dann täglich im
  Hintergrund (stündlich, solange noch kein Verlauf da ist). Ein Befund erscheint im Panel als
  ruhiger Hinweis; Einzelheiten stehen in den Einstellungen unter **Diagnose · Messquellen**.
- **Steuerung einschalten:** Bei einem klaren Befund (alle Zeilen der
  Tabelle außer der letzten) nennt das Panel ihn deutlich und verlangt einmal eine Bestätigung. Die Steuerung
  wird nie gesperrt, dieselben Befunde werden nicht noch einmal gefragt, ein anderer Befund
  schon. Der Schalter in Home Assistant kann nicht fragen: Er meldet, dass die Bestätigung
  im Panel erfolgt. Der [Probebetrieb](control.md#probebetrieb-mitrechnen-ohne-zu-schreiben) steuert nichts und fragt nicht; beim Wechsel
  von dort auf **Ein** kommt die Frage wie bei jedem Einschalten.

Gespeichert wird nur, welche Befunde bestätigt wurden (`measurement_check.json` im
Konfigurationsordner der Integration), keine Messwerte.

**Vorzeichen der Netzleistung.** Die Energiezentrale rechnet mit Bezug positiv und
Einspeisung negativ. Zählt der Zähler andersherum, wird das nicht im Sensor geändert:
Unter **Konfigurieren → Messwerte des Hauses** steht die Option **Vorzeichen der
Netzleistung** (Vorgabe: Bezug positiv; bestehende Einrichtungen ändern sich nicht). Mit
„Einspeisung positiv“ dreht die Energiezentrale den Wert dort um, wo sie den Sensor liest
(Regelung, Importgrenze, PV-Unterstützung, Anzeige, Abrechnung und der Verlauf aus InfluxDB
sehen danach dasselbe wie bei einem Zähler mit Bezug positiv). Findet die Prüfung genau ein
umgekehrtes Vorzeichen, bietet die Seite **Messwerte geprüft** den Haken **Vorschlag
übernehmen** an; die Option wird nur gesetzt, wenn er angehakt und abgesendet wird. Der
Haken ist immer aus. Ein bereits gespeicherter lokaler Verlauf behält das Vorzeichen, mit dem
er aufgezeichnet wurde.

#### EOS automatisch finden

Ab der EOS-Version mit mDNS-Ankündigung ([Akkudoktor-EOS/EOS#1737](https://github.com/Akkudoktor-EOS/EOS/pull/1737))
meldet sich EOS im Netz als `_akkudoktor-eos._tcp`. Home Assistant zeigt dann unter
**Einstellungen → Geräte & Dienste** unter **Gefunden** die Karte **EOS (<Rechnername>)**.

- **Hinzufügen** fragt einmal nach: „Home Assistant hat EOS (keller) (EOS 0.4.0) unter
  `http://192.0.2.20:8503` gefunden.“ Danach geht die geführte Einrichtung ohne den Schritt
  **EOS verbinden** weiter, die Adresse ist schon geprüft.
- Die Adresse ist die IPv4-Adresse, die EOS meldet (sonst die IPv6-Adresse in eckigen
  Klammern), mit dem Port des EOS-Servers.
- Antwortet EOS unter der gemeldeten Adresse nicht, sendet es keine Kennung (`id`) oder läuft
  dort etwas anderes, erscheint keine Karte. Ein mit **Ignorieren** ausgeblendetes EOS bleibt
  ausgeblendet.
- Die Integration steuert eine Anlage und erlaubt einen Eintrag: Sobald er besteht, zeigt die
  Integrationsseite kein **Hub hinzufügen** mehr, und Home Assistant bietet kein weiteres EOS an.
- Der Eintrag merkt sich die Kennung von EOS. Solange er läuft, achtet die Integration selbst auf
  die Ankündigung: Bekommt EOS eine neue IP-Adresse, übernimmt der Eintrag sie und lädt neu;
  antwortet EOS dort nicht, bleibt die alte. Eine Adresse mit Namen (etwa
  `http://homeassistant.local:8503`) bleibt unverändert, weil sie weiter funktioniert. Trägst du
  selbst eine andere Adresse ein (Konfigurieren → Verbindung), folgt der Eintrag dem bisherigen EOS
  nicht mehr; die Kennung des neuen übernimmt er, sobald es sich unter dieser Adresse meldet. Dafür muss
  die Zeroconf-Integration von Home Assistant laufen (Teil der Standardkonfiguration).
- Ein von Hand eingerichteter Eintrag mit derselben Adresse erhält die Kennung beim ersten
  Fund; es entsteht kein zweiter Eintrag.

Gefunden wird EOS nur, wenn die mDNS-Pakete Home Assistant erreichen:

- EOS lauscht im Netz (`server.host` `0.0.0.0`), nicht nur auf `localhost`.
- EOS in Docker braucht das Host-Netzwerk (`network_mode: host`, unter Linux). In einem
  Docker-Bridge-Netzwerk und mit Docker Desktop unter macOS oder Windows kommt die Ankündigung
  nicht im Netz an; dann die Adresse wie bisher von Hand eintragen. Dasselbe gilt für Home
  Assistant selbst in Docker ohne Host-Netzwerk.
- EOS und Home Assistant liegen im selben Netz; mDNS geht nicht über Router oder VLAN-Grenzen.

Die Integration unterstützt ausschließlich die Einrichtung über die Oberfläche.
Ein eigener Block `eos_energiezentrale:` in `configuration.yaml` wird nicht
unterstützt. Die weiter unten gezeigten YAML-Beispiele gehören zur
Home-Assistant-InfluxDB-Integration und zu optionalen Template-Sensoren.

### EOS-Verbindung und Sprache

Die Anbindung unterstützt auch die neue EOS-Batterieprofilstruktur, etwa im
Add-on-Build `0.3.0.dev2611122196862169`.
[Kompatibilität, Feldzuordnung und Hinweise bei fehlender Bestätigung](../EOS_COMPATIBILITY.md).

[Backend-/Frontend-Trennung, Warnungen und Diagnose-Logs](../LOGGING.md).

| Feld / interner Schlüssel | Beispiel oder Standard | Bedeutung |
|---|---|---|
| EOS-API-Basisadresse / `eos_url` | `http://homeassistant.local:8503` | Erreichbare Adresse des separat laufenden EOS-Servers, einschließlich Port. |
| Wartezeit auf EOS-Antworten / `eos_timeout_s` | `10` | 3–60 Sekunden ohne Daten von EOS, bevor ein Abruf als Zeitüberschreitung gilt. Während der Optimierung antwortet EOS auf einem ausgelasteten Host verzögert; dann den Wert erhöhen. |
| Panel-Sprache / `language` | `auto` | Übernimmt die Sprache des HA-Frontends. Alternativen: `de`, `en`, `es`; Rückfall ist Englisch. |
| Planung in EOS / `eos_planning` | `own` | `own`: Die Energiezentrale versorgt EOS und startet die Planung (Vorgabe). `external`: EOS wird von einem anderen Werkzeug versorgt und geplant, die Energiezentrale liest nur den Plan, siehe [EOS wird von außen geplant](control.md#eos-wird-von-außen-geplant). |
| Speicher in EOS / `battery_resource` | `battery1` | Ressourcen-ID des Hausspeichers im EOS-Plan; in den Optionen aus der Liste der Speicher gewählt, die EOS kennt. |

Die EOS-Ressource eines Fahrzeugs gehört zum Fahrzeug: **Fahrzeug hinzufügen** bzw.
**Neu konfigurieren → Steuerung der Wallbox** bietet eine neue ID oder ein in EOS vorhandenes
Fahrzeug zur Auswahl.

Läuft EOS als Add-on, ist `http://ec9bffb2-eos:8503` die beste Adresse. Sie gilt nur innerhalb von Home
Assistant und braucht keinen veröffentlichten Port. Nutzt sonst nichts die API von EOS über das Netz, kannst
du den Port schließen, denn EOS hat keine Anmeldung:

1. Unter **Konfigurieren → Verbindung** `http://ec9bffb2-eos:8503` eintragen und speichern. Bestehende
   Einträge behalten sonst ihre bisherige Adresse.
2. Beim Add-on EOS unter **Konfiguration → Netzwerk** das Feld für `8503/tcp` leeren, speichern und das
   Add-on neu starten.

`ec9bffb2` steht für das Repository `https://github.com/Akkudoktor-EOS/EOS`. Bei einem Fork oder einer
anders geschriebenen Adresse (etwa mit `.git`) lautet es anders; den Hostnamen zeigt die Seite des Add-ons.

Die Adresse enthält nur Schema, Host und gegebenenfalls Port, beispielsweise
`http://192.168.178.56:8503`. Pfade wie `/v1/config` werden von der Integration
angehängt. Zum Prüfen der Erreichbarkeit kannst du im Browser
`http://192.168.178.56:8503/v1/config` öffnen. Die Verbindung muss auch vom
HA-Core-System aus erreichbar sein; `localhost` bezeichnet dessen eigene
Laufzeitumgebung, nicht automatisch eine andere App.

Die Ressourcen-IDs müssen zu deiner EOS-Konfiguration passen und unterschiedlich
sein. Die Integration übernimmt die Zeitzone aus Home Assistant; dafür gibt es
kein eigenes Eingabefeld. Die Sprache nativer HA-Dialoge und Entitäten folgt den
Home-Assistant-Spracheinstellungen; `language` steuert das eigene Panel.

### Quellsensoren

Wähle im Sensor-Dialog die tatsächlichen Entitäts-IDs deiner Installation. Bei
einer Neuinstallation sind keine Sensoren vorbelegt; leere Felder werden, soweit
möglich, von den eingerichteten Plugins versorgt. Die Entitäten in der Tabelle sind
nur Beispiele. Beim Bezugspreis wird ohne Sensor oder Plugin automatisch der
aktuelle EOS-Preis einschließlich der dort konfigurierten Aufschläge verwendet.
Das Feld dafür leer lassen; ein ausdrücklich eingetragener, nicht verfügbarer
Sensor wird nicht durch EOS ersetzt. EOS-Preise werden jede Minute aus den
Preisprognosen gelesen, unabhängig davon, ob bereits ein Optimierungsplan vorliegt.
Nur das aktuelle Preisintervall und höchstens zwei Minuten alte Abrufe gelten;
Lücken, fehlende Preise und abgelaufene Intervalle bleiben unbewertet:

| Feld / Schlüssel | Beispiel-Entität | Erwarteter Wert |
|---|---|---|
| PV-Leistung / `pv_entity` | `sensor.pv_power` | Positive Leistung in W oder kW. |
| Gesamter Hausverbrauch / `house_entity` | `sensor.house_power` | Positive Leistung in W oder kW, einschließlich Auto und Wärmepumpe. |
| Netzleistung / `grid_entity` | `sensor.grid_power` | W oder kW; positiv = Bezug, negativ = Einspeisung. Zählt der Zähler andersherum, stellt **Vorzeichen der Netzleistung** (`grid_power_sign`, siehe [Prüfung der Messwerte](#prüfung-der-messwerte)) auf „Einspeisung positiv“ um. |
| Wärmepumpenleistung / `heat_entity` | `sensor.heat_pump_power` | Positive Leistung in W oder kW, einschließlich Standby-Verbrauch. |
| Bezugspreis / `price_entity` | `sensor.electricity_price` | Optional. `EUR/kWh`, `€/kWh`, `ct/kWh` oder `c/kWh`. Ohne Sensor oder Plugin-Preis automatisch aus EOS. |
| CO₂-Intensität Netzstrom / `co2_entity` | `sensor.electricity_maps_co2_intensity` | Optional, nur für die CO₂-Einsparung, z. B. aus der HA-Integration Electricity Maps. `gCO2eq/kWh`, `g/kWh` oder `kg/kWh`; Werte älter als zwei Stunden gelten als fehlend. Ohne Sensor oder Messwert gilt der feste CO₂-Faktor aus den Kosteneinstellungen. |
| Fahrzeug-SoC / `car_soc_entity` | `sensor.ev_soc` | Numerischer Ladezustand, passend zur folgenden Einheit. |
| Fahrzeug-SoC-Einheit / `car_soc_scale` | `factor` (Vorgabe) | `factor`: 0–1, beispielsweise `0.33`; `percent`: 0–100, beispielsweise `33`. |
| Fahrzeugreichweite / `car_range_entity` | `sensor.ev_range` | Optional. Reichweite in `km` oder `mi` (wird in km umgerechnet). Nur für die Anzeige. Mit Fahrzeugliste gilt der Sensor am Fahrzeug (`range_entity`); ist dort keiner eingetragen, wird dieser bei genau einem Fahrzeug verwendet. |

Mit einem Reichweitensensor bildet das Backend aus Reichweite und gemessenem SoC
das Verhältnis Kilometer je Prozent. Es wird nur bei einem gemessenen, nicht
geschätzten SoC ab 10 % neu bestimmt und bleibt bis zur nächsten passenden Meldung
erhalten, je Fahrzeug auch über einen Neustart hinweg (`range_factors.json` im
Speicherordner der Integration). So zeigt der Regler die Reichweite auch dann, wenn das
Auto nach einem Neustart unter 10 % steht. Die Auto-Ansicht zeigt die aktuelle Reichweite; liefert das Fahrzeug
gerade keine, wird sie aus dem SoC geschätzt (≈). Unter den SoC-Feldern für
PV-Ladeziel, Schnellladeziel und die Ladeziele steht ein SoC-Schieberegler mit dem
eingestellten SoC und der dazu erwarteten Reichweite (z. B. „70 % · ≈ 294 km“).
Regler und Zahlenfeld folgen einander, und die Reichweite aktualisiert sich schon
während des Verschiebens oder Eintippens. PV- und Schnellladeziel werden beim
Loslassen gespeichert, Ladeziele wie bisher mit „Speichern“. Ohne Sensor oder ohne
gelerntes Verhältnis zeigt der Regler nur den SoC. Regelung und Ladeplanung nutzen die
Reichweite nicht. Die Diagnose „Messquellen“ zeigt den Sensorwert.

Der dargestellte Hausverbrauch wird so berechnet:

```text
Haus ohne Auto und Wärmepumpe = Gesamtverbrauch − Wallbox-Leistung − Wärmepumpenleistung
```

Der Speicher-SoC wird über die Hardware-Zuordnung konfiguriert und erwartet
**Prozent von 0 bis 100**. Die technische Fahrzeugkapazität wird in **Wh**
eingetragen. **kW** bezeichnet Leistung, **kWh** eine Energiemenge.

### InfluxDB-Verbindung für historische Daten

InfluxDB **1.x / InfluxQL** ist optional. Ohne Verbindung bleibt der lokale Verlauf
nutzbar. Im Dialog **InfluxDB-Verlauf** eintragen:

| Feld / Schlüssel | Beispiel |
|---|---|
| Adresse / `influx_url` | `http://a0d7b954-influxdb:8086` |
| Datenbank / `influx_database` | `homeassistant` |
| Benutzer / `influx_user` | Vorhandener DB-Benutzer, beispielsweise `homeassistant`; vorzugsweise ein eigener Lesebenutzer. |
| Passwort / `influx_password` | Tatsächliches Passwort dieses Datenbankbenutzers. |
| Passwort-Umgebungsvariable / `influx_password_env` | Optional: Name einer Umgebungsvariable im **Home-Assistant-Core-Prozess**. Anstelle des Passworts wird nur dieser Name in der Integration gespeichert. |

Der Hostname ist ein Beispiel für die entsprechende HA-App. Verwende den Host
deiner Installation; im HA-Core-Container muss dieser auflösbar und erreichbar sein.
Eine leere Adresse deaktiviert den InfluxDB-Zugriff. Pfade wie `/query` werden
automatisch angehängt. InfluxDB 2.x mit Bucket/Token wird aktuell nicht unterstützt.

Die Energiezentrale liest nur aus InfluxDB. Das Schreiben deiner HA-Sensoren
übernimmt weiterhin die normale HA-InfluxDB-Integration aus dem folgenden
YAML-Beispiel. Die Fronius- und NRGkick-Quellsensoren müssen darin enthalten sein.
Der aktuelle Leser erwartet die HA-Tags `domain` und `entity_id` sowie
Measurements nach Einheit, beispielsweise `W`, `kW` und `%`; für einheitenlose
Werte wird auch `state` abgefragt. Eine abweichende eigene Measurement-Struktur
erfordert eine Anpassung des Lesers.

## YAML-Beispiele

Die folgenden Blöcke beziehen sich auf die genannten Home-Assistant-Dateien.
Vorhandene `influxdb:`- und `template:`-Abschnitte entsprechend ergänzen, statt
denselben obersten Schlüssel mehrfach anzulegen. Bei ausgelagerter Konfiguration
die Inhalte in die bereits eingebundenen Dateien übernehmen.

### InfluxDB-Schreibverbindung in configuration.yaml

Beispiel für die vorhandene InfluxDB-1.x-App. Host und Datenbankbenutzer bei Bedarf
anpassen. Der Filter nimmt Sensoren und Binärsensoren auf; vorhandene weitere
Filter deiner Installation beibehalten oder zusammenführen.

```yaml
influxdb:
  api_version: 1
  host: a0d7b954-influxdb
  port: 8086
  database: homeassistant
  username: homeassistant
  password: !secret influx_homeassistant_password
  max_retries: 3
  measurement_attr: unit_of_measurement
  default_measurement: state
  tags_attributes:
    - friendly_name
  include:
    domains:
      - sensor
      - binary_sensor
```

In `/config/secrets.yaml` den tatsächlich vergebenen Wert hinterlegen:

```yaml
influx_homeassistant_password: "HIER_DAS_TATSAECHLICHE_DB_PASSWORT"
```

Im Integrationsdialog für die Energiezentrale wird das **Passwort selbst**
eingetragen. Der Ausdruck `!secret influx_homeassistant_password` wird dort nicht
aufgelöst. Die äußeren YAML-Anführungszeichen gehören nicht zum Passwort.
Falls du für die Energiezentrale einen separaten Lesebenutzer anlegst, dessen
Passwort im Dialog verwenden; die YAML-Schreibverbindung behält ihren Schreibbenutzer.

Offizielle Referenz: [Home Assistant InfluxDB](https://www.home-assistant.io/integrations/influxdb/).

### Messwerte an EOS übertragen

EOS liest den Start-Ladestand jedes Speichers und Fahrzeugs für die Optimierung
aus seinem Messwertspeicher (`<Ressource>-soc-factor`). Fehlt ein aktueller Wert,
rechnet EOS mit 0 % und plant zum Beispiel eine volle Ladung aus dem Netz.
Einem solchen Plan folgt die Energiezentrale nicht, wenn sie den Ladestand des Geräts
selbst kennt (EOS meldet den fehlenden Wert ab Version 0.4.0, bei älteren Versionen
bleibt alles wie bisher): Der Speicher folgt weiter dem letzten gültigen Plan, höchstens
bis eine Stunde nach dessen Berechnung, danach greift der
[Ausfallschutz](control.md#ladestand-halten-und-ausfallschutz). Ein Fahrzeug folgt ihm noch fünf
Minuten und kann danach wie bei einem Ausfall von EOS ersatzweise laden. Das Panel nennt
die Ursache. Gibt es nach einem Neustart noch keinen Plan mit Ladestand, beginnt die Regelung
trotzdem: der Speicher im Ausfallschutz, ein Fahrzeug nach seinem Plan. Wird
[EOS von außen geplant](control.md#eos-wird-von-außen-geplant), gilt das nur für den Speicher: Ein
Fahrzeug folgt dort auch einem Plan ohne Ladestand, denn sein Ziel liegt im anderen Werkzeug,
und es gibt kein Ersatzladen.

Die Energiezentrale überträgt deshalb automatisch, was sie selbst geprüft gemessen hat:

| EOS-Messschlüssel | Quelle in der Energiezentrale |
|---|---|
| `<Speicherressource>-soc-factor` | Speicher-SoC (Faktor 0–1) |
| `<Speicherressource>-charge-power-w`, `-discharge-power-w` | Lade- und Entladeleistung des Speichers in W |
| `<Fahrzeugressource>-soc-factor` | Fahrzeug-SoC, wie ihn Panel und Regelung verwenden |
| `<Fahrzeugressource>-charge-power-w` | Ladeleistung der Wallbox in W |

Gesendet wird über `PUT /v1/measurement/dataframe`: alle bekannten Werte in einem
Aufruf, mindestens einmal pro Minute, eine SoC-Änderung ab einem Prozentpunkt sofort,
neben der Regelung: Ein langsames EOS hält sie nicht auf. Lehnt EOS den Aufruf ab oder
antwortet es nicht, gilt das für alle Werte; die Energiezentrale versucht es eine Minute
später erneut.
Nur Schlüssel, die EOS unter `GET /v1/measurement/keys` anbietet, werden geschrieben
(EOS übergeht unbekannte Schlüssel in diesem Aufruf stillschweigend); die Liste wird alle
15 Minuten neu gelesen. Fehlt ein Messwert oder ist er ungültig, wird für ihn nichts
gesendet, nie eine Null. Bei mehreren Fahrzeugen sendet jedes Fahrzeug seine eigenen
Werte; der gemeinsame Speicher wird einmal gesendet. Ältere EOS-Versionen ohne
Mess-API bleiben unberührt (Hinweis im Log). Ein eigener EOS-Messeingang für
dieselben Schlüssel ist damit nicht mehr nötig; die Werte stimmen überein.

**Energiezähler** sendet die Energiezentrale ebenfalls selbst, etwa einmal pro Minute und mit der Uhrzeit,
zu der der Stand gehört. EOS braucht dafür keinen Zugriff auf Home Assistant:

| EOS-Messschlüssel | EOS-Liste unter `measurement` | Wofür EOS ihn nutzt |
|---|---|---|
| `energiezentrale-pv-emr` | `pv_production_emr_keys` | PV-Prognose kalibrieren |
| `energiezentrale-load-emr` (Verbrauch ohne Auto) | `load_emr_keys` | Lastprognose lernen |
| `energiezentrale-house-emr` (auch ohne Wärmepumpe) | `load_emr_keys`, wenn EOS die Wärmepumpe selbst plant | Lastprognose lernen |
| `energiezentrale-grid-import-emr` | `grid_import_emr_keys` | nur Speicherung |
| `energiezentrale-grid-export-emr` | `grid_export_emr_keys` | nur Speicherung |

Die Stände stammen aus den [Zeitscheiben](troubleshooting.md#energie-auf-zeitscheiben-vergleichslauf): aus den
Leistungswerten, mit eingetragenen oder vom Gerät gelesenen Zählern genauer. Dieselben Stände gibt es als
Sensoren „… (berechnet)“; sie sind aus und werden für EOS nicht gebraucht.

Der [EOS-Einrichtungsassistent](eos-setup.md) trägt die Schlüssel in EOS ein, auch über **Einrichtung erneut
ausführen**. Die Energiezentrale sendet nur, was dort steht. Der Assistent im Panel bietet an, die
PV-Prognose zu kalibrieren (`pvforecast.akkudoktor.calibration_enabled`, mit `PVForecastAkkudoktor`), und wählt bei
einer neuen Einrichtung die lernende Lastprognose `LoadAkkudoktorAdjusted`. Sie nutzt die letzten sieben Tage; ohne
Messwerte rechnet sie wie das einfache Profil. Die geführte Einrichtung stellt auch beim erneuten Ausführen auf sie
um, außer das einfache Profil wurde gewählt, während die Energiezentrale den Verbrauch schon sendet.

**Ein Zähler je Energie.** EOS zählt alle Zähler einer Energie zusammen. Kommen die Werte schon aus
einer anderen Quelle (Automation, Node-RED, der EOS-Adapter `HomeAssistant`), würde derselbe Verbrauch
doppelt zählen. Die Energiezentrale prüft das in beiden Assistenten und danach alle 15 Minuten. Findet sie
mehrere Zähler, erscheint ein Hinweis in den **Einstellungen** des Panels und unter **Einstellungen → System →
Reparaturen**. Auch der [Anlagen-Check](../DOCS.md#anlagen-check) meldet es, dazu fehlende Zähler und solche, aus denen EOS
noch nicht lernt. Von selbst ändert sie nichts; du entscheidest unter **Energiezähler in EOS**:

| Auswahl | Wirkung |
|---|---|
| Energiezentrale sendet | Die anderen Zähler werden aus EOS ausgetragen, auch aus `adapter.homeassistant`. |
| Nur die anderen Zähler | Der Schlüssel der Energiezentrale wird ausgetragen; sie sendet den Wert nicht mehr. |
| So lassen | Die Zähler bleiben nebeneinander. Wartet EOS noch auf einen früheren Schlüssel der Energiezentrale, wird er durch den aktuellen ersetzt (oder ausgetragen, wenn sie den Wert nicht mehr liefern kann). Richtig, wenn der andere Zähler eine zweite Anlage misst, die die Energiezentrale nicht kennt. Der Hinweis kommt erst wieder, wenn ein anderer Zähler dazukommt oder wegfällt. |

Steht für eine Energie nur ein fremder Zähler in EOS, ist das kein Fehler: Er bleibt, bis du etwas anderes
wählst. Kein Zähler ist, was ein inzwischen abgeschalteter EOS-Adapter `HomeAssistant` in den Listen hinterlassen
hat: Dafür kommen keine Werte mehr, die Einrichtung trägt stattdessen den Schlüssel der Energiezentrale ein. Die Änderung geht auch bei eingeschalteter Steuerung. Eine Automation, die den anderen
Zähler sendet, läuft weiter, wirkt aber nicht mehr; du kannst sie löschen.

Ohne Auswahl bleiben zwei Zähler nebeneinander stehen, auch wenn die Einrichtung erneut läuft, und der Hinweis
bleibt. Die allererste Einrichtung merkt sich **So lassen** noch nicht, weil die Integration dann noch nicht läuft:
Die Prüfung fragt danach einmal nach. Einen Wert, den die Energiezentrale gerade nicht misst (etwa in den ersten Minuten nach einem Neustart
oder solange die Wallbox nicht antwortet), kann sie nicht anstelle eines anderen Zählers senden: **Energiezentrale
sendet** steht dann nicht zur Wahl.

Nicht erkennen lässt sich, ob ein fremder Verbrauchszähler Auto oder Wärmepumpe mitzählt, ob zwei fremde Zähler
dasselbe messen und ob eine Automation unter dem Schlüssel der Energiezentrale sendet.

**Hausverbrauch.** Was EOS selbst plant, darf der Zähler nicht enthalten, sonst zählt es doppelt. Die
Energiezentrale zieht das Auto ab und, wenn EOS sie plant, auch die Wärmepumpe; dafür muss deren Leistung
gemessen werden (`heat_entity`). Hast du einen eigenen Zähler ohne beides, gib ihn unter **Konfigurieren →
Messwerte des Hauses** an (`load_energy_entity`): Dann sendet sie dessen Stand.

- Fehlt eine Leistung, sendet die Energiezentrale für diese Energie nichts. Antwortet die Wallbox nicht,
  fehlt auch der Verbrauch, weil das Auto darin stecken könnte; eine mobile Wallbox, die nicht angeschlossen ist, und eine ausgeschaltete Steckdose zählen als 0 W.
- Eine kurze Lücke wird überbrückt: nach einem Neustart bis 10 Minuten, beim Ausfall einer einzelnen Quelle
  im laufenden Betrieb rund 3 Minuten. Nach einer längeren beginnt der Stand bei null: EOS lässt diese
  Stunde aus, statt zu wenig Verbrauch zu lernen.
- Die Werte folgen der Messung um etwa eine bis drei Minuten, mit Zählern bis zehn Minuten.
- Misst die Solaranlage ihre Leistung auf der Gleichstromseite, stecken die Verluste des Wechselrichters
  im Hausverbrauch.
- Speicher, Wallbox und Wärmepumpe haben in EOS keine eigene Zählerliste.

**Geänderte Quellen.** Setzt sich ein Gesamtzähler anders zusammen, etwa durch einen weiteren
PV-Wechselrichter, Speicher, eine weitere Wallbox oder eine andere Netz- oder Wärmepumpenmessung, beginnt er
unter einem neuen Schlüssel mit Nummer (`…-2`) bei null, damit EOS alte und neue Werte nicht
vermischt. Derselbe Hinweis bittet dich, ihn in EOS zu übernehmen; bis dahin bekommt EOS für diese Energie
keine neuen Werte. Auch der Sensor bekommt eine Nummer im Namen; nutzt du ihn im Energie-Dashboard, wähle dort
den neuen. Eine neue IP-Adresse, ein Passwort, ein ergänzter Energiezähler oder die Entitäten, mit denen ein Gerät
gesteuert wird, gelten nicht als andere Quelle.

**Zugriff von EOS auf Home Assistant** ist nur nötig, wenn EOS Zähler weiter selbst lesen soll: als
Add-on von selbst, sonst mit Adresse und langlebigem Zugriffstoken. Beides nimmt der Assistent im Panel im
Schritt **Planung** entgegen und gibt es an EOS weiter (`base_url`, `token` unter `adapter.homeassistant`); die
Energiezentrale prüft den Token und speichert ihn nicht. Den Token einer Anmeldung lehnt sie ab, weil er nach
einer halben Stunde endet. EOS bekommt Adresse und Token nur, solange es einen Zähler darüber liest.

### Optionaler Speicher-SoC-Faktor für einen EOS-Eingang

Wenn ein von dir eingerichteter EOS-Messeingang den Speicher-SoC als Faktor 0–1
erwartet, kann ein Template den Prozentwert umrechnen. Dieser Helfer gehört zur
Messwertversorgung von EOS; im Speicher-Entitäten-JSON bleibt der Prozentsensor.
Existiert der Helfer bereits, dessen Definition anpassen und keine zweite anlegen.

```yaml
template:
  - sensor:
      - name: "BYD HVM SoC"
        unique_id: byd_hvm_soc
        state_class: measurement
        availability: >-
          {{ is_number(states('sensor.byd_battery_box_premium_hv_ladezustand')) }}
        state: >-
          {{ (states('sensor.byd_battery_box_premium_hv_ladezustand') | float(0) / 100) | round(4) }}
```

Beispiel: `55.4` % ergibt `0.554`. Die tatsächliche erzeugte Entity-ID in HA
prüfen; `unique_id` reserviert keine feste Entity-ID. Die Zuordnung dieses Helfers
zum Messeingang erfolgt in deiner EOS-Konfiguration separat.

### Optionaler Fahrzeug-SoC-Faktor

Wenn dein vorhandener Sensor bereits 0–1 liefert, direkt auswählen und
`car_soc_scale: factor` im Dialog wählen. Für einen Prozentsensor genügt stattdessen
`percent`; eine zusätzliche Umrechnung ist für die Energiezentrale nicht nötig.

Ein vorhandener gültiger Fahrzeug-SoC darf unverändert bleiben, auch wenn der
Sensor längere Zeit keine Aktualisierung meldet. Ein Wert, dessen letzte Meldung
(`last_reported`, sonst `last_updated`) mehr als 36 Stunden zurückliegt, gilt
jedoch als veraltet und wird weder für Ladeentscheidungen noch als Startwert der
SoC-Schätzung verwendet. Eine SoC-Warnung erscheint erst,
wenn mehr als fünf Minuten durchgehend kein gültiger Wert vorhanden ist. Sobald
wieder ein gültiger Wert vorliegt, verschwindet die Warnung und eine spätere
Unterbrechung erhält erneut die volle Frist. Im Mehrfahrzeugbetrieb gilt dies
für jedes Fahrzeug separat. Die Altersprüfungen anderer Messquellen bleiben bestehen.

Falls ein anderer Verbraucher einen Faktor benötigt, ist folgendes Template
möglich. `sensor.mein_fahrzeug_soc_prozent` ist ein Platzhalter und muss ersetzt
werden. Dieser Sensor darf nicht wieder auf sich selbst verweisen.

```yaml
template:
  - sensor:
      - name: "ID4 SoC Faktor"
        unique_id: id4_soc_faktor
        state_class: measurement
        availability: >-
          {{ is_number(states('sensor.mein_fahrzeug_soc_prozent')) }}
        state: >-
          {{ (states('sensor.mein_fahrzeug_soc_prozent') | float(0) / 100) | round(4) }}
```

Die Beispiele sind zwei Alternativen beziehungsweise Ergänzungen innerhalb
deines vorhandenen `template:`-Blocks. Die Verfügbarkeit verhindert, dass ein
fehlender Quellwert als gültiger SoC von 0 ausgegeben wird.
Offizielle Referenz: [Home Assistant Template](https://www.home-assistant.io/integrations/template/).

Nach YAML-Änderungen die HA-Konfiguration prüfen und Home Assistant neu starten;
Template-Änderungen können alternativ über die angebotene Template-Neuladefunktion
übernommen werden. Bei Änderungen am Python-Code der Integration ist ein
HA-Neustart erforderlich; reine Panel-JavaScript-/CSS-Updates benötigen eine
vollständige Browser-Aktualisierung, beispielsweise Strg + F5.

## Wechsel vom bisherigen Energiezentrale-Add-on

Der EOS-Server bleibt als separater Dienst bestehen. Zustände bisheriger
Regelungs-Packages werden von der Integration nicht ausgewertet.

Die Add-on-Optionen werden nicht automatisch aus Supervisor übernommen. Trage sie
im Einrichtungsassistenten erneut ein. Es ist kein Supervisor-Token und kein
Home-Assistant-Zugriffstoken erforderlich. Vorher ein HA-Backup erstellen.

InfluxDB bleibt unverändert nutzbar. Der lokale Kurzzeitverlauf beginnt zunächst neu.
Optional können bei gestopptem Add-on und entladener Integration dessen Dateien
`daily.json` und `history.sqlite3` aus einer Datensicherung nach
`/config/.storage/eos_energiezentrale/<config-entry-id>/` übernommen werden.
Die Integration erzeugt dieses Verzeichnis beim ersten Einrichten. Anschließend
neu laden. Schnellladung wird nicht wiederhergestellt. Die Steuerfreigabe wird separat
in `control.json` gespeichert; fehlt diese Datei bei der erstmaligen Einrichtung, ist die Steuerung aus.

## Schutz der InfluxDB-Zugangsdaten

Ohne Passwort-Umgebungsvariable speichert Home Assistant das eingegebene Passwort in
seinem Konfigurationseintrag. Es wird beim späteren Öffnen des Formulars nicht
wieder angezeigt; ein leeres, nicht übermitteltes Feld behält das Passwort bei, nach einem
Fehler in einem anderen Feld das zuletzt eingegebene.
Vorhandene Backups und Logdateien werden durch die Migration nicht bereinigt.

Alternativ stellt der Administrator das Passwort vor dem Start des
**Home-Assistant-Core-Prozesses** über eine Umgebungsvariable bereit und trägt nur
deren Namen ein. Die Bereitstellung ist installationsabhängig; eine Variable in
einem separaten Add-on reicht nicht aus. Beim Umstellen wird das gespeicherte
Passwort aus dem aktiven Eintrag entfernt. Ist die Variable nicht vorhanden, kann
die Integration nicht mit diesem Zugang starten. Zugriff auf Prozessumgebung und
Backups muss weiterhin geschützt werden. Ein externer Secret Manager oder eine
TPM-gestützte Bereitstellung kann dafür verwendet werden, wird von dieser
Integration aber nicht selbst eingerichtet oder garantiert.

Für die InfluxDB-Verbindung TLS und ein Benutzerkonto mit möglichst geringen
Leserechten verwenden. Ein Hash mit Salt und Pepper ersetzt dieses Passwort nicht:
für die Anmeldung an InfluxDB benötigt der Client das ursprüngliche Geheimnis.
