# Backend, Oberfläche und Protokollierung

Die Regelung läuft im Backend auch bei geschlossenem Panel. Geräte- und EOS-Abrufe,
Bestätigungen, Fristen, Messwertgültigkeit und Steuerbefehle werden dort geprüft.
Auch fachliche Anzeigewerte entstehen im Backend: PV-Tagesenergie und -Prognosesummen,
zusammengeführte Verbrauchsbilanzen, gewichtete Preise, nächste Planmodi und
Zeitintervalle mit Datenlücken. Lokale Abfahrtsvorgaben werden in der Anlagenzeitzone
interpretiert; nicht existierende Uhrzeiten beim Sommerzeitwechsel werden abgelehnt.

Das Frontend übermittelt Eingaben und stellt die Antworten dar. Übersetzung,
Zahlen-/Datumsformatierung, Diagrammkoordinaten, Auswahl und Bedienung bleiben im
Browser. Browserseitige Eingabehilfen ersetzen keine Backendvalidierung. Es gibt
keine browserseitige Ladefreigabe oder Ersatzberechnung bei fehlenden Backendwerten.

## Warnungen und Fehler

Ohne Strompreis-Sensor oder Plugin-Preis wird der EOS-Preis als Quelle `eos`
ausgewiesen. Fehlgeschlagene oder unvollständige Preisabrufe verwenden die Kennung
`system/eos_price` mit festen Fehlerdetails, unabhängig von Browserabrufen.
HTTP-Debugmeldungen verwenden `eos_prediction_series`, ohne URL, Rohantwort oder
Preiswerte zu protokollieren. Erfolgreiche Folgeabrufe beheben die Meldung.
Nicht mehr aktuelle Preisintervalle und mindestens zwei Minuten alte Abrufe
werden für Livewerte, Steuerung und neue Bilanzbuchungen verworfen.
Bis der erste Preisabruf nach dem Start oder nach einer neuen EOS-Einrichtung
beantwortet ist, höchstens zwei Minuten lang, ist der Preis noch unbekannt
(Ursache `pending`) und erzeugt keine Warnung `sources_unavailable`; ein
fehlgeschlagener Abruf beendet diese Wartezeit sofort.

Der EOS-Einrichtungsassistent verwendet die Kennung `api/eos_setup` für Anzeige,
Backend-Log und Diagnose. Ungültige Eingaben, abgelaufene Vorschauen,
Konfigurationskonflikte sowie fehlende Schreib-/Speicherbestätigungen werden dort
mit festen Ursachenkennungen erfasst und dedupliziert. Koordinaten, vollständige
Konfigurationen, Vorschauwerte, Tokens und Anbieterzugangsdaten werden nicht
protokolliert. Ein Smartphone-Ortungsfehler bleibt ausschließlich im Browser.
Die Plansperre nach einer Änderung wird als `setup_plan_pending` im bestehenden
EOS-Planfehler erfasst und mit einem neuen gültigen Plan behoben.

Für die Fahrzeugplanung protokolliert die Integration als Information, warum sie EOS
neu rechnen lässt und welcher Plan das Laden steuert. Jede Meldung erscheint nur bei
einer Änderung; Messwerte, Ziel-SoC und Abfahrtszeit werden nicht protokolliert:

- `Vehicle goal sent to EOS: reason=…` mit `unconfirmed`, `set`, `retry`,
  `changed:target`/`changed:departure` oder `cleared:<Ursache>`
  (`vehicle_disconnected`, `soc_unavailable`, `profile_inactive`, `no_departure`).
  `profile_inactive` entsteht, wenn die Wallbox keinen gültigen Leistungswert oder
  Status liefert, etwa nach einer Zeitüberschreitung.
- `Vehicle charging limits sent to EOS: changed=…` mit den geänderten Teilen des
  Ladeprofils (`maximum`, `minimum`, `rates`, `active`). Unveränderte, regelmäßig
  wiederholte Übertragungen erscheinen nur im Debug-Log.
- `Vehicle plan decision: state=… order=… factor=… since=… plan=…`: ob der Plan
  gilt oder worauf die Regelung wartet (`goal_pending`, `limits_pending`,
  `plan_pending`), die geplante EOS-Betriebsart mit Faktor, der Beginn der aktuellen
  Planvorgabe und der Berechnungszeitpunkt des Plans.
- `Vehicle late charging decision: state=…` für ein Ladeziel „so spät wie möglich“:
  `off`, `hold` (Netzladen wartet auf den spätesten Start) oder `charge` (der späteste
  Start ist erreicht, es wird mit voller Leistung geladen, auch ohne EOS-Plan).
  SoC, Ziel und Startzeit werden nicht protokolliert.

Für den Speicher protokolliert die Integration als Information, was sie vorgibt und
warum sie geplantes Netzladen kürzt, einmal je Änderung und höchstens alle 60 Sekunden:
`Storage control: order=… mode=… charge=… discharge=… cut=… appliance_reserve=… shadow=…`.
Leistungen, Ladestand und Grenzwerte stehen nicht darin.

- `order`: die geplante EOS-Betriebsart; `mode`: der wirksame Speicherbefehl, `released`
  für einen Speicher, der sich selbst regelt. Gibt die Energiezentrale den Speicher zurück,
  etwa beim Ausschalten der Steuerung, steht dafür eine eigene Zeile (`order=None mode=released`).
- `charge`, `discharge`: `blocked` (Vorgabe 0 W), `allowed` oder `own` (bei `released`).
  Zeigt ein Victron GX #6 (Laden gesperrt), während hier `charge=allowed` steht, kommt die
  Sperre nicht aus dem Befehl der Energiezentrale.
- `cut`: warum geplantes Netzladen gekürzt oder gesperrt ist: `import_limit`
  (Netzbezugsgrenze), `import_limit_hold` (wieder Platz, aber noch in der Haltezeit von
  5 Minuten), `measurement_missing`, `eos_threshold` (die Lastspitzenschwelle von EOS kürzt
  oder sperrt), `eos_grid_power` (EOS gibt keine Netzladeleistung frei), `pv_support`
  (die PV-Unterstützung des Fahrzeugs sperrt das Laden), `max_soc`, `refused_by_storage`
  oder `none`.
- `appliance_reserve=True`: Bei der Kürzung zählt ein startendes Haushaltsgerät mit.
- `shadow=True`: Probebetrieb, nichts wird gesendet.

Änderungen an Einstellungen und Steuerung stehen als INFO mit ihrer Quelle im Log:
`Charging mode changed: mode=<fast|pv|phase_auto|battery_pv_support|battery_pv_start>
state=<on|off> scope=vehicle/<n> source=<quelle>` für die Schalter,
`Charging settings changed: keys=<namen> scope=vehicle/<n> source=<quelle>` für alle
übrigen Einstellungen, nur mit ihren Namen (Ziel-SoC, Abfahrtszeiten oder Grenzwerte
werden nicht protokolliert), und `Control changed: area=<all|battery|vehicle>
state=<on|off> source=<quelle>` für das Übernehmen und Abgeben der Steuerung. Die Quelle
ist `panel`, `entity:user` (eine Person über die HA-Oberfläche), `entity:automation`
(eine Automation oder ein Skript) oder `entity:system` (z. B. eine andere Integration);
Benutzerkennungen werden nicht protokolliert. Eine abgelehnte Änderung erscheint nur als
Hinweis `invalid_settings` bzw. `change_unconfirmed`.

Die Anordnung der Übersicht verwendet die Kennung `api/overview` für Anfragen,
`overview_layout` für eine unlesbare oder ungültige gespeicherte Anordnung
(`overview_layout_invalid`; die Standardanordnung wird angezeigt, bis eine neue
gespeichert ist) und `overview` für nicht verfügbare Monats- oder Jahresauswertungen
(`report_unavailable`). Inhalte der Anordnung und Messwerte werden nicht protokolliert.

Haushaltsgeräte verwenden `api/appliances` für Anfragen des Panels, `appliances` für unlesbare
gespeicherte Geräte (`appliances_unreadable`; die Datei `appliances.json` bleibt unverändert, die übrige
Regelung läuft weiter) und `appliances_eos`, wenn EOS die Läufe nicht übernimmt
(`appliances_unconfirmed`; Grund `appliances_unsupported` bei einem EOS ohne Haushaltsgeräte). Starts,
Enden und verpasste Zeitfenster erscheinen als `Appliance run started/finished/missed its window:
appliance=<kennung>`. Ein fehlgeschlagener oder unbestätigter Schaltbefehl erscheint als `appliance_command`
mit der Kennung `appliance/<kennung>` und dem Grund (`entity_unavailable`, `settings_unconfirmed`,
`entity_in_use`), solange er besteht, und danach als behoben. Ein Start über eine Programmauswahl, der auf das
Gerät wartet, erscheint nicht als Fehler, sondern einmal je Änderung als Hinweis `appliances_waiting` (Kennung
`appliance_waiting`, Grund `release_missing` Fernstart nicht freigegeben, `appliance_not_ready` Gerät nicht
bereit, `program_missing` Programm nicht mehr angeboten oder `power_on_unanswered` Gerät eingeschaltet, aber nicht
bereit; die beiden Letzten als Warnung) und danach als behoben. Das Einschalten selbst steht einmal je Start als
`Appliance switched on for its start: appliance=<kennung>` im Protokoll.
`appliances_unsaved` steht an,
solange eine bereits geltende Entscheidung (Ausschalten, Entzug des automatischen Starts) nicht gespeichert
werden konnte. Befehle an Geräte laufen außerhalb des
Regeltakts; ein hängendes Gerät verzögert Speicher und Wallbox nicht.
Die Kennung entsteht aus dem Gerätenamen; Entitäten und Messwerte werden nicht protokolliert.
Änderungen über die Entitäten eines Haushaltsgeräts erscheinen als `Appliance settings changed:
appliance=<kennung> keys=<namen> source=<quelle>` ohne Werte; eine abgelehnte Änderung als Hinweis
`invalid_settings` bzw. `change_unconfirmed` unter `api/appliances`.

Bestätigter Notstrombetrieb erscheint als normale Information (`INFO`)
`backup_power_active`, ein nicht
bestätigter zuvor unterstützter oder konfigurierter Status als
`backup_power_unknown`. Beide verwenden die gemeinsame Kennung
`system/power_supply` in Anzeige, Backend-Log und Diagnosedaten. Der Wechsel
zu unbekannt bleibt eine aktive Warnung; bestätigter Netzbetrieb behebt sie.
Die Betriebszustände `backup` und `power_supply_waiting` beschreiben die
automatische Regelpause mit erhaltenem Steuerungswunsch. Erwartbar nicht
verfügbare Netz-/Hausmesswerte erzeugen nur bei bestätigtem Notstrom keine
Panel-Warnung; Rohmesswerte und Plugin-Diagnosen bleiben erhalten. Unbestätigte
Freigaben sind weiterhin Fehler. Der Wiederanlauf benötigt bestätigten
Netzbetrieb, erfolgreiche Freigabe und die normalen gültigen Regelgrundlagen.
Die im Notstrom abgeleitete Gesamtverbrauchsquelle ist in `source_configuration`
als Typ `backup` mit Eingangsgröße `inverter_ac` gekennzeichnet. Fehlende oder
ungültige AC-Werte bleiben als Verbrauchswarnung sichtbar. Eine erneut gestartete
Wallbox wird bei aktiver Standardsperre wieder gestoppt; unbestätigte Stopps
verwenden weiterhin `wallbox_stop`. Der native Binärsensor `backup_power` gibt
nur bestätigte Betriebszustände aus; normale Informationsmeldungen aktivieren
den Problembinärsensor nicht.

Kurze Kommunikationsfehler mit EOS (Zeitüberschreitung, abgewiesene oder
abgebrochene Verbindung, HTTP 408/409/423/429/500/502/503/504) erscheinen erst als
Hinweis und Warnung im Log, wenn sie zwei Minuten anhalten. Das betrifft
`system/eos`, `system/eos_price`, `system/eos_measurements`, `system/goal`,
`system/battery_limits`, `system/vehicle_limits` sowie `accounting/eos_error` und
`accounting/pv_error`. So erzeugt ein EOS, das während der Optimierung kurz nicht
antwortet, keine Meldungsflut. In den ersten fünf Minuten nach einem gemeldeten
Berechnungsstart bleiben solche Fehler auch dann ausgeblendet, wenn EOS die
Statusabfrage währenddessen nicht mehr beantwortet. Die Regelung sieht den Fehler sofort; er wird nur
für Anzeige und Log zurückgehalten. Jeder fehlgeschlagene Abruf steht weiterhin
als DEBUG-Eintrag `Backend request failed` im Log. Andere Fehler, etwa HTTP 404
oder ungültige Antworten, erscheinen sofort. Ein angezeigter Hinweis bleibt bis zur
Behebung sichtbar, auch wenn die Ursache zu einer Zeitüberschreitung wechselt.
Die Wartezeit auf EOS-Antworten ist mit `eos_timeout_s` einstellbar (Standard
10 Sekunden); InfluxDB und die Fronius Solar API verwenden weiterhin 5 Sekunden.

Das Backend liefert `notices` mit Kennung, Schweregrad und Kontext. Dieselben
Meldungen erzeugen die HA-Problemanzeige und Einträge unter
`custom_components.eos_energiezentrale`, unabhängig davon, ob ein Browser sie abruft.

- **WARNING:** fehlende/veraltete Messquellen, fehlgeschlagene EOS-Abgleiche,
  Planabrufe, Verlaufs-/Bilanzabrufe und abgelehnte API-Eingaben.
- **ERROR:** Regelungsfehler, nicht bestätigtes Stoppen oder Freigeben von Geräten
  sowie fehlgeschlagene Speicherung der Steuerfreigabe.
- **INFO:** Behebung eines Problems und Wechsel des Steuerungsstatus, einschließlich
  regulärem Warten auf eine neue Fahrzeugplanung. Das Erreichen des Speicher-Minimums
  ist ebenfalls ein Informationsereignis.
- **DEBUG:** Beginn, Ende, Fehlerklasse und Dauer von HTTP-Abrufen, mit festen
  Vorgangsbezeichnungen wie `eos_plan` oder `eos_vehicle_config`.

Die Übertragung der Messwerte an EOS (Ladestand und Leistung von Speicher und
Fahrzeugen) schickt alle Werte in einem Aufruf (`PUT /v1/measurement/dataframe`),
meldet Fehler als Warnung `eos_measurements` und wiederholt den Aufruf nach
einer Minute. Rechnet EOS gerade, gilt eine Zeitüberschreitung nicht als Fehler: Die
Energiezentrale versucht es nach einer Minute erneut, spätestens aber, sobald EOS
fertig ist (DEBUG `EOS measurements postponed while EOS calculates`). Als laufend gilt
die zuletzt gemeldete Berechnung auch dann, wenn EOS die Statusabfrage währenddessen
nicht beantwortet, höchstens aber 15 Minuten. Bietet EOS keine Mess-API, steht einmalig
`eos_measurements_unsupported` im Log (INFO); fehlen Schlüssel in EOS, nennt
`eos_measurement_keys_missing` einmalig die betroffenen Schlüssel. Die Diagnosedatei
enthält unter `eos_measurements`, ob die API unterstützt wird, welche Schlüssel
gesendet werden, welche fehlen und wann zuletzt gesendet wurde, ohne Messwerte.

Ein einzelner fehlgeschlagener Abruf eines Speichers, der den Netzstatus selbst
meldet, erzeugt `backup_power_unknown` erst, wenn der zuletzt bestätigte Netzbetrieb
älter als 60 Sekunden ist; der Lesefehler bleibt als `plugin_read_failed` sichtbar.

Kurze Kommunikationsprobleme mit Speicher oder Wallbox beeinflussen die Regelung
nicht. Antwortet ein Gerät nicht oder liefert es keinen einzigen Messwert, gilt
bis zu 30 Sekunden (Wallbox: 120 Sekunden) nach dem letzten gültigen Abruf dieser
Abruf weiter. In dieser Zeit erhält das Gerät keinen neuen Befehl; der zuletzt bestätigte Ladestrom bzw.
Speicherbefehl bleibt bestehen. Eine laufende Ladung wird also nicht gestoppt, und
EOS-Ladeziel und Plan bleiben erhalten. Die Steuerung wird in dieser Zeit weder
übernommen noch ausgeschaltet. Dauert der Ausfall länger, gilt das bisherige
Verhalten: Die Wallbox wird gestoppt bzw. die Steuerung pausiert (`control_resume`).
Während einer Notstrompause gilt keine Überbrückung. Ebenso erscheint ein
`plugin_read_failed` mit kurzer Ursache (Zeitüberschreitung, abgewiesene oder
abgebrochene Verbindung, HTTP 408/409/423/429/500/502/503/504) erst als Hinweis
und Warnung im Log, wenn er 30 Sekunden anhält. Andere Lesefehler, etwa HTTP 404
oder ungültige Antworten, erscheinen sofort; die Regelung überbrückt sie trotzdem
höchstens 30 Sekunden (Wallbox: 120 Sekunden). Überschreitet der frische Netzbezug
während einer überbrückten Wallbox-Ablesung die Netzbezugsgrenze, stoppt die Regelung
die Wallbox trotzdem (`grid_limit_during_wallbox_hold`), ebenso bei erreichtem Ladeziel
(`no_charge_demand`) und an der Speicher-Untergrenze der PV-Unterstützung
(`battery_support_floor`). Ein gescheiterter Stopp wird im nächsten Zyklus wiederholt.
Beginn und Ende einer solchen Überbrückung stehen nur im Debug-Log:
`Device reading held: area=<wallbox_read|battery_read>` und
`Device reading hold ended: area=… reason=<valid_reading|not_held>`.

Dasselbe gilt, wenn eine zum Laden freigegebene Wallbox mit angestecktem Fahrzeug
(„verbunden“ oder „lädt“) keine Ladeleistung liefert und sich sonst nichts geändert hat; ein Wechsel nur zwischen
„verbunden“ und „lädt“ zählt nicht als Änderung. Die letzte gültige Ablesung gilt bis
zu 120 Sekunden weiter, und `plugin_measurements_incomplete` für `car` erscheint erst,
wenn die Leistung 30 Sekunden fehlt. Ändern sich dabei Freigabe, Grenzen oder Phasen,
ist kein Fahrzeug angesteckt oder war die Wallbox nicht freigegeben, wirkt das wie
bisher sofort. Kann ein Plugin die
Wallbox unmittelbar vor einem Ladebefehl nicht lesen (`DeviceReadError`), sendet es
nichts; die Regelung behandelt das wie einen fehlgeschlagenen Abruf und behält den
zuletzt bestätigten Befehl.

Das go-e-Plugin `goe_http_v2` fragt einen schnell fehlgeschlagenen oder unvollständigen
Status einmal sofort erneut ab; eine Zeitüberschreitung nicht. Eine leicht negative
Gesamtleistung (bis −50 W, Messrauschen) gilt als 0 W. Fehlt die Leistung trotzdem,
nennt `plugin_measurements_incomplete` die Ursache `not_reported`, `invalid_value` oder
`out_of_range` mit Stufe `nrg`, ohne den Wert.

Auch ein Speicherbefehl, der kurz keine Bestätigung erhält, beendet die Steuerung
nicht sofort. Gemeint sind eine Zeitüberschreitung, eine abgebrochene Verbindung,
ein Gerät, das einen geschriebenen Wert nicht rechtzeitig zurückmeldet
(`readback_mismatch`), einen Schreibbefehl nicht korrekt quittiert (`not_acknowledged`)
oder mit der Modbus-Ausnahme 5 bzw. 6 meldet, dass es ausgelastet ist (z. B. ein
überlasteter Huawei-SDongle). Die Steuerung bleibt an, und der nächste Regelzyklus sendet
den Befehl erneut und liest den Wert wieder zurück; ein verspätet übernommener Wert
gilt dann als bestätigt (das Huawei-Plugin liest ihn sogar vor dem Schreiben und
schreibt ihn dann nicht erneut). Gelingt das 30 Sekunden lang nicht,
gilt wie bisher `runtime` bzw. `control_resume`. Bei `runtime` nennen die Details eines
Modbus-Fehlers die feste Ursache (`reason`: `rejected`, `not_acknowledged`,
`readback_mismatch`, `invalid_response`) und gegebenenfalls `exception_code`, ohne Register-
oder Messwerte; der Hinweis zeigt dazu einen eigenen Text, bei Code 5 oder 6 „ausgelastet“.
Ebenso erscheint
`plugin_operation_failed` für einen solchen Fehler eines Plugin-Befehls, auch eines
Wallbox-Befehls, erst nach 30 Sekunden; ein abgewiesener Befehl (Modbus-Ausnahme)
oder eine ungültige Antwort sofort. Als anhaltend zählt ein solcher Lese- oder
Befehlsfehler nur, solange er sich wiederholt: Liegt der vorige Fehlschlag desselben
Abrufs bzw. Befehls mehr als 150 Sekunden (30 Sekunden plus längstes Regelintervall)
zurück, beginnt die 30-Sekunden-Frist neu. Ein einzelner Timeout eines Befehls, der
nach einem früheren Ausfall länger nicht gesendet wurde (z. B. `release` oder `apply`
nach einem Planwechsel), erscheint so nicht mehr sofort als Fehler.

Verbietet der Zustand eines Speichers einen Befehl, wird nichts geschrieben und nicht
wiederholt; `runtime` nennt die Ursache unter `details.reason` mit eigenem Hinweistext:
`storage_mode` (Huawei: nicht „Eigenverbrauch maximieren“), `remote_block_unreadable`
(Deye: Register 1100 liefert `0xFFFF`), `forcible_foreign` (fremde
erzwungene Ladung/Entladung), `telemetry_missing` (kein gültiger Akkuzustand),
`device_identity` (anderes Gerät am Anschluss), `protocol_unsupported` (Deye: Protokoll
älter als V104), `control_unsupported` (GoodWe: Baureihe oder zweiter Akku, nur lesbar),
`fallback_unsafe` (GoodWe: Der Wechselrichter würde sich ohne Befehle abschalten),
`inverter_stopped` (GoodWe: Er steht oder stand auf „Stopp“), `power_limits_invalid`, `limit_unit_missing`
(Speicher über Home Assistant: einer Lade- oder Entladegrenze fehlt die Einheit W oder kW)
oder `limit_range_unsuitable` (ebenso: ungeeigneter Wertebereich, z. B. `min` über 100 W).
`device_identity` und `protocol_unsupported` verhindern schon das Lesen: Sie stehen auch in
`plugin_read_failed` unter `details.reason` und bei Geräten der Geräteliste in der
Messwert-Diagnose der Einstellungen. Lehnt der
Speicher ein von EOS geplantes Netzladen ab, weil „Laden aus dem Netz“ im Wechselrichter
ausgeschaltet ist (`reason` `grid_charge_disabled`), läuft die Steuerung dagegen weiter:
Sie hält den Ladestand (Entladesperre, PV-Laden bleibt möglich), und die Warnung
`battery_grid_charge` (Kennung `system/battery_grid_charge`) bleibt sichtbar, bis Netzladen
wieder angenommen wird oder nicht mehr geplant ist; Beginn und Ende stehen im Log.

Ist ein Gerät während der Steuerung nicht erreichbar (auch Modbus-Ausnahme 10 oder 11
eines Gateways wie des Victron GX, ein Gerätename wie `wechselrichter.local`, den das
Netzwerk gerade nicht findet, oder ein ausgelasteter Sungrow WiNet-S, der anhaltend mit Ausnahme 4 oder nur mit Nullen antwortet),
erscheint statt `runtime`
die Warnung `control_resume`: Die Steuerung ist pausiert und wird jede Minute
wieder aufgenommen. Gelingt ein Regelzyklus, wird `control_resume` als behoben
protokolliert. Nach 30 Minuten ohne Verbindung wird daraus der Fehler `runtime`,
und die Steuerung bleibt aus. Eine nicht bestätigte Freigabe während des Ausfalls
bleibt der Fehler `release` und wird in jedem Zyklus wiederholt. Er endet, sobald eine
Freigabe bestätigt ist oder die wieder aufgenommene Steuerung das Gerät erneut regelt.

Genauso pausiert die Steuerung, wenn ein Victron GX keine ESS-Regelung (`hub4`) anbietet,
z. B. mit Multi RS oder kurz nach einem Neustart des GX. `control_resume` erscheint dann
sofort, mit `details.reason` `ess_service_missing` und eigenem Hinweistext; nach 30 Minuten
nennt `runtime` denselben Grund. Ebenso mit `limit_not_returnable`, wenn ein
Sungrow-Wechselrichter zurzeit weder seine eigene Lade- oder Entladegrenze annimmt noch die
Leistung, die der Akku gerade zulässt, oder wenn der Akku keine nennt, und mit
`device_fault`, wenn ein GoodWe-Wechselrichter eine Störung oder ein Firmware-Update meldet.

Die Warnung `held_limits` erscheint, wenn sich die Datei `held_limits.json` nicht lesen oder
speichern lässt (gesetzte Speichergrenzen, siehe `VICTRON_MODBUS.md`). Die Steuerung läuft weiter.

Die Meldungskennung bleibt zwischen Anzeige, Log und Diagnosedaten gleich.
`sources_unavailable` enthält beispielsweise den Messwerttyp `solar`, die Ursache
`stale` und die erlaubte Höchstaltergrenze. EOS-Fehler enthalten nach Möglichkeit
HTTP-Status, Fehlerklasse, Verbindungsursache oder feste Ursachenkennungen wie
`effective_limits_differ` samt betroffenen Feldnamen. Ein begrenzter Aufrufpfad
enthält nur Modul, Funktion und Zeilennummer, ohne absolute Dateipfade oder Quelltext.

Ein unverändertes Problem wird nicht bei jedem Poll erneut protokolliert. Beim
Auftreten, bei einer Änderung der Ursache und bei Behebung entsteht ein Eintrag.
Die Diagnosedatei enthält unter `issues` die aktiven Meldungen und die letzten
50 Übergänge seit dem Start. Für ältere Ereignisse dient das Home-Assistant-Log.
Adressen, Zugangsdaten, Namen, Messwerte, Ladeziele, rohe Antworten und rohe
Exception-Texte werden nicht in diese Diagnoseeinträge übernommen.

Für zusätzliche Informationen kann der vorhandene `logger`-Abschnitt in
`configuration.yaml` beispielsweise um Folgendes ergänzt werden:

```yaml
logger:
  default: warning
  logs:
    custom_components.eos_energiezentrale: info
```

Für die Dauer einer Fehlersuche kann statt `info` der Wert `debug` genutzt werden.
Home Assistants eigene Log-Konfiguration entscheidet über Speicherung und Filterung.
Bei einem auf `error` eingeschränkten Logger werden Warnungen entsprechend gefiltert.

Die Seite **Prognosen** liest die Übersicht über die Panelaktion `forecast_overview`. Schlägt das Lesen aus
EOS fehl (Netzwerk-, HTTP- oder Formatfehler), erscheint die Kennung `forecast_overview` mit festen
Fehlerdetails (Ausnahmeklasse, HTTP-Status), und die Seite zeigt „nicht lesbar“; der nächste erfolgreiche
Abruf behebt die Meldung. Ein EOS ohne den Endpunkt (HTTP 404 oder 405) ist keine Störung: Die Antwort
trägt den Status `unsupported`, es gibt weder Meldung noch Logeintrag. Prognose-, Mess- und Preiswerte
werden nicht protokolliert. Der Wert der Restladung und die Kostenaufteilung des Plans stammen aus einer
zweiten Abfrage; schlägt sie fehl, bleibt die Übersicht vollständig, die Kennung `plan_value` erscheint mit
festen Fehlerdetails (Ausnahmeklasse, HTTP-Status), und der nächste erfolgreiche Abruf behebt sie. Ein EOS ohne
diese Werte (HTTP 404 oder 422, noch kein Lauf) ist keine Störung. Die Antwort mit einem Lesefehler wird nicht
zwischengespeichert, der nächste Abruf liest also gleich wieder. Die Preisstufen, das günstigste Fenster und die
Preistabelle des Backends werden aus den Preisdaten der Übersicht berechnet; kann es sie nicht lesen (etwa wegen
eines unmöglichen Zeitstempels), fehlen nur diese Angaben, die Kennung `price_facts` erscheint mit festen
Fehlerdetails (Ausnahmeklasse), und der nächste Abruf mit lesbaren Daten behebt sie.

Die Kennfeld-Ansicht (Einstellungen → **Kennfelder**) liest und schreibt über die Panelaktion `profiles`. Das Öffnen
schreibt nichts. Ein Speichern wird mit INFO protokolliert (`EOS map saved: device_type=… device=… profile=… status=…`:
Gerätetyp, Geräte-ID, Profilname, Ergebnis; keine Kurven- oder Messwerte); das Entfernen einer eigenen Profildatei, die ein
Standardprofil ersetzt, ebenfalls mit INFO (`EOS profile override removed: device_type=… device=… profile=… status=…`, dieselben
Felder). Schlägt das Lesen oder Schreiben fehl
(Netzwerk-, HTTP- oder Formatfehler), erscheint die Kennung `profiles` mit festen Fehlerdetails (Ausnahmeklasse,
HTTP-Status), und die Ansicht nennt den Grund in einfachen Worten; ein erfolgreicher Folgeabruf behebt die Meldung. Eine
Ablehnung durch die Integration selbst (geändertes Profil, ungültiger Name oder ungültige Kurve) ist keine
Störung: Sie steht nur in der Antwort, ohne Meldung und ohne Logeintrag, und eingegebene Werte werden nie zurückgegeben. Lehnt
EOS eine Änderung mit einer Meldung ab (HTTP 400, 409 oder 422), steht diese Meldung als einfacher Text in der Antwort an die
Ansicht (höchstens 600 Zeichen, ohne Steuerzeichen); sie kommt weder in den Log noch in die Meldung `profiles`. Ist
ein Profil in EOS gespeichert, die Konfigurationsdatei aber nicht beschreibbar (HTTP 409), meldet die Ansicht „gespeichert, aber
nicht dauerhaft“ und der Log enthält eine WARNING `EOS profile change is not saved to the configuration file:
exception=…`. HTTP-Debugmeldungen der Profil-Endpunkte verwenden `eos_profile`, ohne URL, Rohantwort oder Kennfeldwerte. Die Operationen
`curve` (Verlustmodell anpassen) und `check` (physikalische Prüfung) protokollieren nichts. `check` rechnet nur mit den Angaben
der Anfrage, greift nicht auf EOS zu und wartet nicht auf die Arbeitssperre; es läuft im Executor, damit eine große Karte
die Ereignisschleife nicht blockiert. `curve` liest die Geräte aus EOS (für die Achse des Verlustmodells, die höchste C-Rate der
Geräte, die die Kurve nutzen), unter der eigenen Sperre der Kennfeld-Ansicht statt unter der Arbeitssperre und ebenfalls im Executor. Scheitert dieses Lesen,
erscheint wie oben die Kennung `profiles` mit festen Fehlerdetails; die Kurve selbst ist reine Rechnung und verändert nichts.

Während einer Home-Assistant-Sicherung schreibt die Integration nicht in ihre Datenbanken.
`storage_paused` und `storage_resumed` melden Beginn und Ende als Information. Die Warnung
`storage_pause_expired` heißt: Home Assistant hat nach 60 Minuten kein Ende gemeldet, die
Integration schreibt wieder, und eine noch laufende Sicherung kann beschädigte Datenbanken
enthalten.

## Plugin- und Konfigurationsfehler

Die gemeinsame Plugin-Leseschnittstelle protokolliert auch Ausfälle, die nicht in
einer ausgewählten Haus-/PV-Quelle sichtbar werden. Das umfasst geworfene und intern
abgefangene Lesefehler, fehlende bzw. ungültige Messwerte, unbekannte Gerätezustände
und fehlende Steuerdaten angeschlossener Wallboxen. Gültige Nullwerte sind keine
Fehler; abgewählte optionale Messquellen werden nicht verlangt.

Die Einträge nennen die Plugin-Kennung und einen technischen Ort wie `device/2`
oder `vehicle/1/wallbox`. Nummern entsprechen der Reihenfolge der Geräte bzw.
Fahrzeuge. Bei Victron-Modbusfehlern werden Leseabschnitt, Unit, Registeradresse,
Anzahl und Ausnahme-Code übernommen, soweit vorhanden. Wiederholungen werden pro
Plugin-Instanz dedupliziert; ein wieder erfolgreicher Abruf erzeugt einen INFO-Eintrag.
Dies gilt auch für die bisherige Fronius-Speichergruppe.

Kann die Einrichtung einen Speicher nicht nach Größe, Leistung und Netzzähler fragen, steht der
Grund unter `configuration/device_nameplate` im Log. Die Seite fragt den Benutzer dann selbst
nach Größe und Leistung; als Netzquelle wird das Gerät nicht übernommen.

Alle drei Victron-Plugins (`victron_modbus`, `victron_ha`, `victron_gx`) erfassen
zusätzlich Fehler beim Ermitteln der Leistungsgrenzen, bei ESS-Steuerbefehlen und
bei der Gerätefreigabe als `plugin_operation_failed` mit eigenem Vorgang im Ort
(z. B. `device/1/apply`). Modbusfehler enthalten den aktuellen Registerkontext,
HA-basierte Fehler den festen Steuerparameter und Prüfschritt. Fehlende Entitäten,
nicht verfügbare Zustände, falsche Einheiten und veraltete Messungen bleiben als
unterschiedliche Ursachen erkennbar. Ein erfolgreicher Leseabruf bestätigt keinen
fehlgeschlagenen Steuerbefehl; erst der erfolgreiche jeweilige Vorgang behebt ihn.
Diese Prüfung nutzt simulierte GX-/HA-Antworten und ersetzt keinen Hardwaretest.

Das go-e-Plugin (`goe_http_v2`) liest bei jeder Abfrage auch die eigene
Ladeentscheidung der Wallbox mit: Fahrzeugzustand (`car`), erzwungener Zustand
(`frc`), Ladefreigabe (`alw`), Begründung (`modelStatus`, z. B.
`NotChargingBecauseAccessControlWait`), Zugangskontrolle (`acs`), Logikmodus
(`lmo`), Fehlercode (`err`), „Ausstecken immer simulieren“ (`sua`) und die
Firmware-Version. Jede Änderung erscheint als INFO-Eintrag `go-e charger status`;
der letzte Stand steht in den Diagnosedaten unter `wallbox_status`. Ladeleistung,
Ladestrom, Kartennummern und Adressen werden dabei nicht protokolliert. So lässt
sich klären, warum ein freigegebenes Fahrzeug keinen Strom aufnimmt, ohne die
Wallbox-API von Hand abzufragen. Ist im Plugin `simulate_unplugging` aktiviert und
nimmt ein freigegebenes Fahrzeug 60 Sekunden lang keine Leistung auf, steht jeder
Neustart mit simuliertem Ausstecken (höchstens zwei je Fahrzeugsitzung) als INFO-Eintrag
`go-e simulated unplugging` mit Versuchsnummer und Fahrzeugzustand im Log,
einschließlich, ob die go-e-Einstellung `sua` dafür eingeschaltet wurde.

Das Plugin `generic` schaltet einen Shelly EV Charger, der auf das Auto wartet
(`charger_wait`) und dessen Schalter schon „aus“ meldet, zum Beenden kurz ein und wieder
aus. Der erste Versuch steht als INFO-Eintrag `Waiting charger is switched on and off` im
Log. Wartet der Charger beim nächsten Versuch noch immer, folgt einmal die Warnung
`Charger still waits for the vehicle`: Das Auto könnte trotz Stopp laden. Weitere Versuche
erscheinen nicht, bis der Charger das Warten verlässt oder die Energiezentrale das Laden
neu freigibt. Im Probebetrieb entfallen beide Einträge.

Gibt die Wallbox seit drei Minuten bestätigt frei, will die Energiezentrale laden und
nimmt das angeschlossene Fahrzeug höchstens 30 W auf, erscheint der Hinweis
`vehicle_idle` („Fahrzeug lädt trotz Freigabe nicht“, Kennung `system/vehicle_idle`
bzw. `vehicle/<n>/vehicle_idle`) als Warnung im Log und in den Diagnosedaten. Die feste
Ursache aus dem Wallbox-Plugin steht unter `details.reason`, etwa `vehicle_complete`,
`vehicle_waiting`, `access_control` oder `load_management`; ohne Angabe `unknown`.
Ein Ursachenwechsel wird als Änderung, Laden oder das Ende der Freigabe als Behebung
protokolliert. Der Hinweis beeinflusst die Regelung nicht. Ohne Fahrzeug-SoC (Gastfahrzeug
oder Fahrzeug ohne SoC-Sensor) erscheint er auch, wenn das Fahrzeug voll ist.

Die Prüfung der Messwerte des Hauses (PV, Netz, Hausverbrauch) liest Stundenmittel von sieben
Tagen aus der Statistik von Home Assistant und dem lokalen Verlauf, zwei Minuten nach dem
Start und danach täglich (stündlich, solange der Verlauf fehlt). Findet sie etwas, erscheint
der Hinweis `measurement_check` (Kennung `system/measurement_check`, Stufe Info) mit den
betroffenen Messgrößen; die Einzelheiten stehen in der Diagnose der Messquellen. Ein
Prüffehler erscheint nur als WARNING `Measurement check failed (<Ausnahmetyp>)` (in der
Einrichtung: `Measurement check could not run (<Ausnahmetyp>)`) und beeinflusst die Regelung
nie. Beim Einschalten der Steuerung muss ein klarer Befund einmal bestätigt werden
(INFO `Measurement check: findings confirmed when the control was switched on: <Befundcodes>`);
die Steuerung wird nie gesperrt. Gespeichert wird nur, welche Befunde bestätigt wurden
(`measurement_check.json`). Zahlen der Prüfung, Sensornamen und Messwerte stehen weder im
Log noch im Hinweis.

Der Anlagen-Check (Seite `#check`) prüft fünf Minuten nach dem Start, dann täglich und beim
Öffnen der Seite, wenn der Stand älter als eine Stunde ist, und schon nach einer Stunde erneut,
solange die Prüfung der Messwerte oder die Rechnung hinter **Was wäre, wenn?** noch fehlte. Jeder
Befund erscheint einmal als `EOS issue active` mit dem Code `plant_<Befund>` im Log (Warnungen als
WARNING, Hinweise als INFO) und in den Diagnosedaten, ohne Sensornamen, Zahlen und Werte;
verschwindet er oder wird er ausgeblendet, folgt `EOS issue resolved`. Seine Kennung bleibt gleich, wenn mehr Daten den Tag
eines Rückgangs oder Ausfalls anders schätzen; ein weiterer Rückgang derselben Anlage bekommt eine
eigene. Fehler erscheinen nur als WARNING
`plant_check <Schritt>_failed: <Ausnahmetyp>` (Schritte `schedule`, `run`, `read`, `dashboard`,
`store`) und beeinflussen nie die Regelung; lässt sich EOS nicht nach den eingetragenen Anlagen
fragen, steht das nur als DEBUG `plant_check planes_failed`. Gespeichert wird nur, welche Befunde
ausgeblendet wurden (`plant_check.json`).

Die Rechnung hinter **Was wäre, wenn?** und **Mein Tarif** läuft zehn Minuten nach dem Start, dann
täglich, nach geänderten Annahmen oder Börsenpreisen sofort und beim Öffnen der Seite, wenn der Stand
älter als ein Tag ist. Was fehlt, erscheint einmal als `EOS issue active` mit dem Code
`recorder_missing`, `recorder_failed`, `timeout` oder `market_prices_unavailable`, eine
abgebrochene Rechnung als `what_if_failed`; danach folgt `EOS issue resolved`. Einzelne Fehler
erscheinen als WARNING `what_if <Schritt>_failed: <Ausnahmetyp>` (Schritte `schedule`, `load`,
`read`, `dashboard`, `storage`, `market`, `store`) und beeinflussen nie die Regelung; lässt sich EOS
nicht nach den eingetragenen Anlagen oder dem Speicher fragen, steht das nur als DEBUG
`what_if eos_failed`. Gespeichert werden die gesetzten Annahmen, die Zustimmung zu den Börsenpreisen
und das letzte Ergebnis (`what_if.json`), dazu die geladenen Börsenpreise (`market_prices.json`);
die Diagnose nennt Zustände, keine Beträge und Verbräuche. `load_failed` heißt, dass `what_if.json`
da, aber nicht lesbar ist: Dann gilt nichts davon. Eine einzelne Annahme, die nicht mehr passt,
entfällt allein und ohne Meldung.

Der [Netzmonitor](de/panel.md) liest die Statistik auf Anfrage. Scheitert der Abruf oder
die Berechnung, erscheint `grid_observation unavailable (<Ausnahmetyp>)` als WARNING.
Der gleiche Fehler wird erst bei einem Ursachenwechsel oder nach einer Behebung erneut
protokolliert. Der nächste erfolgreiche Abruf meldet `grid_observation available again`
als INFO. Bei optionalen Abfragen gibt es folgende DEBUG-Meldungen.

- `grid_observation frequency statistics unavailable` (Frequenz),
  `grid_observation power statistics unavailable` (PV) oder
  `grid_observation price history unavailable` (Preis).
- `grid_observation minutes unavailable (<Ausnahmetyp>)` (Shelly-Minutenfenster)
  oder `grid_observation week unavailable (<Ausnahmetyp>)` (Shelly-Wochensuche).

Die 5-Minuten-Spannungswerte bleiben bei diesen optionalen Fehlern verfügbar.
Messlücken und Indexstufen erzeugen keine Warnung. Die Meldungen enthalten weder
Messwerte noch Sensornamen oder Geräteadressen.

Kann die EOS-Prognose nicht gelesen werden, erscheint `forecast` (Kennung
`system/forecast`) mit der festen Ursache unter `details.reason`: `timeout` (EOS antwortet
nicht rechtzeitig), `unreachable` (keine Verbindung), `http_error` (EOS meldet einen
HTTP-Fehler), `start_unknown` (Start der Lösung passt nicht zum Lauf, etwa durch eine
abweichende Zeitzone oder eine laufende Berechnung), `invalid_solution` (unvollständige
oder unerwartete Antwort) oder `unknown`. Panel und Log zeigen dieselbe Ursache; Adresse
und Antworttext werden nicht übernommen. Ein Ursachenwechsel wird als Änderung, ein
erfolgreicher Abruf als Behebung protokolliert.

Kann ein EOS-Plan nicht verwendet werden, nennt der Hinweis `eos` (`PlanIncomplete`) die
Ursache unter `details.reason`: `plan_stale`, wenn EOS seit über einer Stunde keinen neuen
Plan liefert (häufig ein ausgefallener Prognoseanbieter in EOS, siehe EOS-Log),
`plan_incomplete`, wenn dem Plan eine aktuelle Anweisung für ein Gerät fehlt, oder
`plan_without_soc`, wenn EOS ein Gerät ohne dessen Ladestand geplant hat (Warnung
`battery_soc_missing` oder `vehicle_soc_missing` in der EOS-Lösung), obwohl die
Energiezentrale ihn kennt. Die Anweisung dieses Plans gilt dann für das Gerät nicht. (Wird EOS
von außen geplant, gilt beides nur für den Speicher: Ein Fahrzeug folgt dem Plan, ohne Hinweis.)
Lädt die Energiezentrale ein Ladeziel mangels Plan ersatzweise selbst, erscheint `plan_fallback`
(Kennung `system/plan_fallback` bzw. `vehicle/<n>/plan_fallback`) als Warnung mit
`details.reason` `charge` oder `wait` und `details.prices`. Das Log enthält nur
`Vehicle plan fallback: state=…`, ohne Ladestand, Ziel oder Preise; fehlen die Preise, zusätzlich
den Ausnahmetyp. Mit einem gültigen Plan wird der Hinweis als behoben protokolliert.

Die Einspeisesperre bei negativem Preis erscheint als `export_block` (Kennung `system/export_block`,
Stufe info) mit `details.reason` `negative_price`, `price_unknown` oder `unsupported` (der
Speicher-Baustein kann die Einspeisung nicht sperren). Das Log enthält je Wechsel eine Zeile
`Export block: state=…`, ohne Preise; ein nicht lesbarer Einspeisetarif steht als Warnung mit dem
Ausnahmetyp im Log, die Regelung läuft mit der zuletzt gelesenen Reihe weiter.

Kann die Zuordnung von Fahrzeugen zu Wallboxen nicht in `assignment.json` gespeichert
werden, erscheint `assignment_save` (Kennung `system/assignment_save`) mit dem
Ausnahmetyp. Die Regelung arbeitet mit der Zuordnung im Speicher weiter; nach einem
Neustart wird das Fahrzeug neu erkannt. Ein erfolgreicher Speicherversuch behebt den Hinweis.

Kann das gelernte Verhältnis Reichweite je SoC-Prozent nicht aus `range_factors.json`
gelesen oder dort gespeichert werden, steht einmal je Ursache die Warnung `Vehicle range
factors could not be read: <ausnahme>` bzw. `… could not be saved: <ausnahme>` im Log; nach
einem erfolgreichen Speichern folgt INFO `Vehicle range factors saved again`. Die Anzeige
nutzt das Verhältnis im Speicher weiter, Regelung und Ladeplanung sind nicht betroffen.
Werte werden nicht protokolliert.

Plant EOS nach geänderten Fahrzeugvorgaben neu, läuft eine bereits laufende planbasierte
Ladung mit der letzten Planentscheidung weiter, statt bis zum neuen Plan zu pausieren:
INFO `Vehicle charging continues with the previous EOS plan while EOS replans` und
`Vehicle plan hold ended: <grund>` (`plan_ready`, `ended`, `timeout` nach höchstens
15 Minuten). Das Ende einer Schnellladung wird nie überbrückt. Fehlt bei einem
angeschlossenen Fahrzeug nur die Ladeleistung der Wallbox (`plugin_measurements_incomplete`
mit `car`), bleiben bestätigte Ladegrenzen, EOS-Ladeziel und Plan bis zu 120 Sekunden
gültig; ohne Leistungswert wird trotzdem kein Ladebefehl gesendet.

Die Ersparnis-Simulation protokolliert je Fahrzeug als INFO `Savings comparison vehicle
session started`, `… goal changed` (Ladeziel oder Akkugröße nach dem Anstecken geändert),
`… session restored` (Sitzung einer früheren Version mit Anzahl ihrer Stunden übernommen)
und `… session ended` mit Grund (`unplugged`, `removed` für ein entferntes Fahrzeug,
`goal_removed` für ein gelöschtes oder abgelaufenes Ladeziel, `goal_reached`) und der Anzahl
korrigierter Stunden. Energie, SoC und Kosten werden dabei nicht protokolliert.

Pausiert die Regelung eine Wallbox, steht der Grund einmal je Ursachenwechsel im Log:
`Vehicle charging paused by control: reason=<grund> mode=<plan|pv|fast> scope=<ort>
charging=<true|false>`. Fehlende oder unbrauchbare Geräte- und Messdaten sind eine
Warnung: `wallbox_power_missing`, `wallbox_phases_missing`, `wallbox_current_missing`,
`wallbox_limits_missing`, `grid_missing`, `battery_discharge_missing`, `solar_missing`,
`measurement_feedback_timeout`, `wallbox_error` und `grid_limit_during_wallbox_hold`.
Reguläre Pausen sind INFO:
`no_charge_demand`, `below_minimum_power`, `vehicle_unplugged`, `battery_support_floor`
und `battery_support_ended`. Gibt die Regelung danach wieder frei, folgt INFO
`Vehicle charging released by control after pause: reason=<grund>`. Messwerte werden
dabei nicht protokolliert.

Scheitert der Speicherbefehl, der das Laden des Fahrzeugs unterstützen soll (z. B. weil der
Speicher zu kalt ist), endet nur diese Unterstützung: Das Fahrzeug pausiert mit
`battery_support_ended`, die Steuerung läuft weiter. Die Warnung `Storage support for the vehicle
ended, its command failed: <Fehlerklasse> reason=<grund>, next attempt after 15 min` nennt die
Ursache. Die Wartezeit gilt für alle Fahrzeuge; geänderte Einstellungen der Unterstützung beenden
sie sofort. Ist der Speicher nicht erreichbar, pausiert die Steuerung wie sonst auch. Lässt sich
die Wallbox dabei nicht pausieren, schaltet sich die Steuerung mit `runtime` ab.

Stoppt das Fahrzeug bei eingeschalteter Speicherunterstützung früher als 15 Minuten nach seinem
letzten Start, nennt INFO `The vehicle stopped, its next start with storage support follows after
<n> s at the earliest` die restliche Wartezeit. Reicht der PV-Überschuss allein, startet es früher.

Fehlt beim Fronius-Plugin `fronius_modbus` eine MPPT-Leistung, nennt
`plugin_measurements_incomplete` die Ursache je Messwert: `not_implemented` (Register
meldet „nicht verfügbar“), `scale_invalid` (Skalierungsfaktor außerhalb −10 bis +10)
oder `out_of_range` (unplausibler skalierter Wert), dazu Stufe `mppt`, Unit-ID und
Registeradresse.

Beim GoodWe-Plugin `goodwe_modbus` heißt `sign_conflict`, dass die Richtung einer Leistung anderen
Angaben des Wechselrichters widerspricht, und `second_battery`, dass zwei Akkus angeschlossen sind.
Die Warnung `goodwe_modbus inverter_stopped` oder `goodwe_modbus fallback_unsafe` erscheint, wenn der
Wechselrichter nach der Freigabe abschaltet oder das ohne Befehle täte. Das Plugin hält ihn dann mit
einem Befehl im Regeltakt, frühestens alle 8 s, in Betrieb. Dieselbe Ursache steht als
`plugin_operation_failed` mit Stufe `after_release` in den Diagnosen. `settings_unconfirmed` mit
dieser Stufe heißt, dass der Wechselrichter den Eigenverbrauch auch nach drei Wiederholungen nicht
anzeigt; das Plugin sendet ihn dann noch einmal pro Stunde. Die Warnung `goodwe_modbus device_exchanged`
heißt, dass unter der Adresse seit mindestens einer Minute ein anderer Wechselrichter antwortet als der
gesteuerte; dieser kann noch ruhen oder laden. Die Stufe `keep_running` heißt, dass der Wechselrichter
den Befehl, der ihn in Betrieb hält, ablehnt oder nicht befolgt. Fehlt mit
`grid_meter_enabled` aus der Zählerwert für die Steuerung, meldet das `plugin_measurements_incomplete`
mit Stufe `control_meter`.

Begrenzt ein Plugin den Speicher über Einstellungen, die im Gerät stehen bleiben, gibt es zwei Warnungen mit
seinem Namen davor: `settings_assumed`, wenn die gemerkten eigenen Einstellungen nicht mehr lesbar sind und
die im Gerät jetzt als die eigenen gelten, obwohl eine Begrenzung von früher darin stehen kann; und
`device_exchanged`, wenn unter der Adresse ein anderes Gerät antwortet und im alten noch Begrenzungen
stehen können. Ändert etwas anderes eine Einstellung, mit der das Plugin gerade begrenzt, wird die Steuerung
mit `forcible_foreign` abgeschaltet.

Das OCPP-Plugin protokolliert nach jeder Verbindung oder jedem Neustart der Wallbox
das Ergebnis der automatischen Einrichtung als INFO `OCPP charge point setup`
(Profilebene, Einheit, Remote Trigger und geänderte Konfigurationsschlüssel) und warnt,
wenn die Wallbox kein Smart Charging meldet. Abgewiesene Anmeldungen und
Protokollfehler erscheinen als `plugin_unavailable` mit festem Grund
(`authentication_failed`, `protocol_unsupported`, `duplicate_connection`,
`protocol_error`, `connection_lost`); fehlgeschlagene Befehle als
`plugin_operation_failed` mit der Stufe (`set_charging_profile`,
`remote_start_transaction`) und festen Gründen wie `ocpp_command_rejected`,
`ocpp_command_timeout`, `ocpp_start_unconfirmed` oder `ocpp_unsafe_state`.
Protokoll-Rohdaten, Passwörter, RFID- und Transaktionskennungen werden nie geloggt.

Deye-Modbus protokolliert für Speicher und PV-Wechselrichter den fehlgeschlagenen
Leseabschnitt, die konfigurierte Unit-ID, Registeradresse, Anzahl und gegebenenfalls
den Modbus-Ausnahme-Code. Ungültige Teilwerte behalten ihre Feldadresse; gültige
übrige Werte bleiben erhalten. Fernsteuerung, Leistungsgrenzen und Freigabe werden
als eigene Vorgänge überwacht. Schlägt nach einer Aktivierung auch das Rücksetzen
fehl, bleiben beide Ursachen getrennt sichtbar.

Generic-Speicher, -Wechselrichter und -Wallbox sowie Fronius über HA unterscheiden
fehlende Entitäten, nicht verfügbare Zustände, ungültige Einheiten und veraltete
Messungen. Wallbox-Steuerdaten nennen nur feste Parameter wie `current` oder
`phase_feedback`, niemals Entitätsnamen. Steuerfehler enthalten den jeweiligen
Vorgang und Prüfschritt. Normales Warten auf Phasenrückmeldung bleibt fehlerfrei;
eine zuvor fehlgeschlagene Umschaltung wird erst durch bestätigte Phasen behoben.
Fronius behält seine Wartefrist für modusabhängige Leistungsentitäten bei und
protokolliert sowohl das Warten als auch den Ablauf der Bestätigungsfrist.

Fehler beim Laden von Plugins, bei der Integrationseinrichtung und in den nativen
HA-Konfigurationsdialogen werden ebenfalls im Backend erfasst. Bei einem ungültigen
Plugin-Parameter wird dessen Feldname statt seines Inhalts protokolliert. Aktive
Plugin-Leseprobleme und Konfigurationsereignisse stehen zusätzlich in den Diagnosen.

Die Kostenbilanz protokolliert bei Wirkungsgrad-Quelle EOS, welches Modell gilt:
`EOS efficiency model for accounting: battery_inverter`, `battery` oder `constant`
(INFO, nur bei einem Wechsel). Fehlen Kurven aus einem anderen Grund als einem
Speicher ohne Batterieprofil, erscheint einmalig eine Warnung
`EOS efficiency curves incomplete for accounting` mit festem Grund, etwa
`profile_api_missing`, `battery_profile_invalid`, `inverter_unassigned` oder
`inverter_profile_unavailable`. Derselbe Grund steht in den Kosteneinstellungen.

## Browser- und Verbindungsfehler

Ladefehler von UI-Dateien, Darstellungsfehler und fehlgeschlagene Verbindungen sind
Browserereignisse. Sie bleiben in der Oberfläche bzw. Browserkonsole. Es gibt weder
einen Meldepuffer noch eine Nachlieferung an das Backend, auch nicht nach einem
HA-Neustart. Frühere Panels können noch alte Meldungen gepuffert haben: Diese
werden ohne Auswertung, Speicherung oder Logeintrag quittiert und verworfen.
Auch normale Panelanfragen während des HA-Starts erzeugen keinen zusätzlichen
Integrations-Logeintrag für den vorübergehenden Zustand „noch nicht geladen“.
Meldungen anderer HA-Integrationen, etwa `cover/set_cover_position`, gehören zum
HA-Core bzw. zur betroffenen Integration und werden nicht als EOS-Fehler ausgegeben.

## English

Device control, EOS requests, confirmations, measurement freshness, deadlines and
all domain calculations run in the backend. This includes PV energy/forecast
totals, merged accounting totals, weighted prices and plan/gap classification.

With the EOS efficiency source, the accounting logs its efficiency model once per
change: `EOS efficiency model for accounting: battery_inverter`, `battery` or
`constant` (INFO). Curves missing for another reason than a battery without profile
log one warning `EOS efficiency curves incomplete for accounting` with a fixed reason
such as `profile_api_missing`, `battery_profile_invalid`, `inverter_unassigned` or
`inverter_profile_unavailable`; the cost settings show the same reason.
Local departure input uses the installation timezone. The frontend handles input,
translation, formatting and drawing, and consumes backend notices/statuses directly.

Every backend notice is logged even without an open panel. Unchanged incidents
are deduplicated; activation, changed causes and recovery are recorded. Warning
and error events contain stable codes, exception/HTTP context and safe field names;
they never include addresses, credentials, device names, measurements, targets or
raw exception messages. Diagnostics retain the last 50 transitions in memory.
INFO includes recovery/normal waiting; DEBUG adds bounded HTTP operation timings.

While Home Assistant creates a backup, the integration does not write to its databases:
`storage_paused` and `storage_resumed` (INFO) mark start and end. The warning
`storage_pause_expired` means that no end was reported within 60 minutes: the integration
writes again, and a backup still running may contain damaged databases.

Short EOS communication failures (timeout, refused or dropped connection, HTTP
408/409/423/429/500/502/503/504) become a notice and a log warning only once they
last two minutes. This covers `system/eos`, `system/eos_price`,
`system/eos_measurements`, `system/goal`, `system/battery_limits`,
`system/vehicle_limits`, `accounting/eos_error` and `accounting/pv_error`, so an EOS
that briefly stops answering while it optimizes does not flood the notices. During
the first five minutes after a reported calculation start, transient EOS failures
stay hidden even if EOS no longer answers the health check meanwhile.
Control sees the failure at once; only display and log wait. Every failed request
is still logged at DEBUG as `Backend request failed`. Other failures, such as HTTP
404 or an invalid response, are shown at once, and a shown notice stays until it is
resolved. The EOS response timeout is configurable as `eos_timeout_s` (default
10 seconds); InfluxDB and the Fronius Solar API keep 5 seconds.

All measured values go to EOS in one call (`PUT /v1/measurement/dataframe`); a failed call
is repeated as a whole after one minute. A timeout while EOS calculates is no failure: the
values are sent again after one minute, or as soon as the run ends (DEBUG
`EOS measurements postponed while EOS calculates`).
The last reported run counts as ongoing even if EOS does not answer the health check
meanwhile, for at most 15 minutes.

A device that cannot be reached during control (timeout, refused or dropped
connection, Modbus gateway exception 10/11, a device name such as `inverter.local` that the
network does not find at the moment, or a busy Sungrow WiNet-S that keeps answering with
exception 4 or only zeros) raises the warning `control_resume` instead of `runtime`: control is
paused, not stored as switched off, and taken back every minute once readings and
an EOS plan are valid. After 30 minutes it becomes the `runtime` error and control
stays off. Refusals and wrong confirmations of a device still switch control off.
An unconfirmed release during the outage remains the `release` error and is retried
every cycle. It ends once a release is confirmed or resumed control commands the device again.

Control pauses in the same way if a Victron GX offers no ESS control (`hub4`), e.g. with a
Multi RS or shortly after a restart of the GX. `control_resume` then appears at once, with
`details.reason` `ess_service_missing` and its own notice text; after 30 minutes `runtime`
names the same cause. The same happens with `limit_not_returnable` if a Sungrow inverter
accepts neither its own charge or discharge limit at the moment nor the power the battery
allows right now, or if the battery reports none, and with `device_fault` if a GoodWe
inverter reports a fault or a firmware update.

The warning `held_limits` appears if the file `held_limits.json` cannot be read or stored
(limits set on the storage, see `VICTRON_MODBUS.md`). Control keeps running.

A single failed read of a storage device that reports the power supply raises
`backup_power_unknown` only once the last confirmed grid report is older than
60 seconds; the read failure itself stays visible as `plugin_read_failed`.

Brief communication problems with the storage or the wallbox do not affect
control. If a device does not answer or returns no value at all, its last valid
read stands in for up to 30 seconds (a wallbox: 120 seconds). Meanwhile the device
receives no new command
and keeps the last confirmed charging current or storage command, so a running
charge is not stopped and the EOS goal and plan remain. Control is neither taken
over nor switched off during that time. A longer outage acts as before: the
wallbox is stopped or control is paused (`control_resume`). No read is bridged
during a backup pause. A `plugin_read_failed` with a short-lived cause (timeout,
refused or dropped connection, HTTP 408/409/423/429/500/502/503/504) also becomes
a notice and log warning only once it lasts 30 seconds. Other read failures, such
as HTTP 404 or invalid answers, appear at once; control still bridges them for at
most 30 seconds (a wallbox: 120 seconds). If the fresh grid import exceeds the grid
limit while a wallbox reading is bridged, control still stops the wallbox
(`grid_limit_during_wallbox_hold`), as it does when the charge target is reached
(`no_charge_demand`) and at the lowest storage SoC of PV support (`battery_support_floor`).
A failed stop is repeated in the next cycle.
The start and end of such a bridge are only in the debug log:
`Device reading held: area=<wallbox_read|battery_read>` and
`Device reading hold ended: area=… reason=<valid_reading|not_held>`.

For vehicle planning the integration logs at INFO, once per change, why EOS replans and
which plan controls charging: `Vehicle goal sent to EOS: reason=…`,
`Vehicle charging limits sent to EOS: changed=…`,
`Vehicle plan decision: state=… order=… factor=… since=… plan=…` and, for a goal
"as late as possible", `Vehicle late charging decision: state=<off|hold|charge>`.
Measurements, target SoC, departure and the latest start time are not logged.

For the storage it logs at INFO, once per change and at most every 60 seconds, what it
commands and why planned grid charging is cut: `Storage control: order=… mode=…
charge=<allowed|blocked|own> discharge=<allowed|blocked|own> cut=… appliance_reserve=…
shadow=…`. `cut` is `import_limit`, `import_limit_hold` (room again, but within the hold time
of 5 minutes), `measurement_missing`, `eos_threshold` (the peak shaving threshold of EOS cuts
or blocks), `eos_grid_power` (EOS gives no grid charging power), `pv_support` (the battery
support of a vehicle blocks charging), `max_soc`, `refused_by_storage` or `none`. Handing the
storage back, for example when control is switched off, gets its own line
(`order=None mode=released`). Powers, SoC and limits are not logged.

Settings and control changes are logged at INFO with their source:
`Charging mode changed: mode=<fast|pv|phase_auto|battery_pv_support|battery_pv_start>
state=<on|off> scope=vehicle/<n> source=<source>` for the switches,
`Charging settings changed: keys=<names> scope=vehicle/<n> source=<source>` for all
other settings, by name only (no targets, departure times or limits), and
`Control changed: area=<all|battery|vehicle> state=<on|off> source=<source>` for taking
over and releasing control. The source is `panel`, `entity:user` (a person in the HA
interface), `entity:automation` (an automation or script) or `entity:system` (for
example another integration); user identities are not logged. A rejected change only
appears as the notice `invalid_settings` or `change_unconfirmed`.

The same applies when a wallbox released for charging with a plugged vehicle
("connected" or "charging") returns no charging power and nothing else changed; a change only between
"connected" and "charging" does not count. Its last valid read stands in for up to
120 seconds, and `plugin_measurements_incomplete` for `car` appears only once the
power has been missing for 30 seconds. A changed permission, limit or phase count,
an unplugged vehicle or a wallbox that was not released still acts at once. If a
plugin cannot read the wallbox right before a charge command (`DeviceReadError`), it
sends nothing; control treats this like a failed poll and keeps the last confirmed
command.

The go-e plugin `goe_http_v2` repeats a status read that failed fast or was
incomplete once at once, but not a timeout. A slightly negative total power (down to
-50 W, measurement noise) counts as 0 W. If the power is still missing,
`plugin_measurements_incomplete` names the cause `not_reported`, `invalid_value` or
`out_of_range` with stage `nrg`, without the value.

A storage command that briefly lacks its confirmation does not end control at once
either: a timeout, a dropped connection, a device that does not report a written
value back in time (`readback_mismatch`), does not acknowledge a write correctly
(`not_acknowledged`) or reports being busy with Modbus exception 5 or 6 (e.g. an
overloaded Huawei SDongle). Control stays on and the next control
cycle sends the command again and reads the value back; a value the device applied
late is confirmed then (the Huawei plugin even reads it before writing and then does
not write it again). If that does not succeed within 30
seconds, `runtime` or `control_resume` applies as before. For `runtime`, the details of a
Modbus failure name the fixed cause (`reason`: `rejected`, `not_acknowledged`,
`readback_mismatch`, `invalid_response`) and, if any, `exception_code`, without register or
measured values; the notice shows its own text for it, "busy" for code 5 or 6. Likewise,
`plugin_operation_failed` for such a failure of a plugin command, including a
wallbox command, appears only after 30 seconds; a refused command (Modbus
exception) or an invalid answer appears at once. Such a read or command failure
counts as lasting only while it recurs: if the previous failure of the same read or
command lies more than 150 seconds (30 seconds plus the longest control interval)
back, the 30-second period starts again. A single timeout of a command not sent for
a while after an earlier outage (e.g. `release` or `apply` after a plan change) thus
no longer appears as an error at once.

If the state of a storage forbids a command, nothing is written and nothing is retried;
`runtime` names the cause under `details.reason` with its own notice text: `storage_mode`
(Huawei: not "Maximise self-consumption"), `remote_block_unreadable` (Deye: register 1100
reads `0xFFFF`), `forcible_foreign` (a forced charge/discharge
from elsewhere), `telemetry_missing` (no valid battery state), `device_identity` (another
device at the connection), `protocol_unsupported` (Deye: protocol older than V104),
`control_unsupported` (GoodWe: series or second battery, can only be read), `fallback_unsafe`
(GoodWe: without commands the inverter would shut down), `inverter_stopped` (GoodWe: it is or was
set to "stopped"), `power_limits_invalid`, `limit_unit_missing` (storage through Home
Assistant: a charge or discharge limit has no unit W or kW) or `limit_range_unsuitable`
(likewise: unsuitable range, e.g. `min` above 100 W). `device_identity` and
`protocol_unsupported` already prevent reading: they also appear in `plugin_read_failed` under
`details.reason` and, for devices of the device list, in the source diagnostics of the settings.
If the storage refuses a grid charge
planned by EOS because "Charge from grid" is off in the inverter (`reason`
`grid_charge_disabled`), control keeps running instead: it holds the state of charge (no
discharge, PV charging stays possible), and the warning `battery_grid_charge` (ID
`system/battery_grid_charge`) stays visible until a grid charge is accepted again or no
longer planned; its start and end are logged.

Plugin reads are monitored independently of the selected HA measurement sources.
Exceptions, suppressed partial failures, incomplete/invalid telemetry and missing
charger controls are logged per instance, with plugin ID, ordinal scope and safe
protocol context. Valid zero readings and disabled optional sources remain valid.
Native configuration forms, plugin registration and integration setup log rejected
configurations with parameter names, never parameter values.

The go-e plugin (`goe_http_v2`) also reads the charger's own decision on every
poll: vehicle state (`car`), force state (`frc`), permission (`alw`), reason
(`modelStatus`, e.g. `NotChargingBecauseAccessControlWait`), access control
(`acs`), logic mode (`lmo`), error code (`err`), "always simulate unplugging"
(`sua`) and firmware version. Each change is logged at INFO as
`go-e charger status`; the latest state is in the diagnostics under
`wallbox_status`. Power, current, card numbers and addresses are not logged.
With `simulate_unplugging` enabled, each restart of a released vehicle that takes no
power for 60 seconds (at most two until the vehicle is unplugged or charges with
power for 60 seconds; a brief "charging" report after a restart does not count) is logged at INFO as
`go-e simulated unplugging` with attempt number and vehicle state, including whether
the charger setting `sua` was switched on for it.

To stop a Shelly EV charger that waits for the vehicle (`charger_wait`) while its switch
already reports "off", the plugin `generic` switches it on and off again. The first attempt
is logged at INFO as `Waiting charger is switched on and off`. If the charger still waits at
the next attempt, the warning `Charger still waits for the vehicle` follows once: the vehicle
may charge despite the stop. Further attempts are not logged until the charger leaves the
waiting or the Energiezentrale releases the charge again. Shadow mode logs neither.

If the wallbox has confirmed the release for three minutes, the Energiezentrale wants
to charge and the connected vehicle takes at most 30 W, the warning notice
`vehicle_idle` ("vehicle not charging despite release", ID `system/vehicle_idle` or
`vehicle/<n>/vehicle_idle`) appears in the log and diagnostics. The wallbox plugin's
fixed cause is in `details.reason`, e.g. `vehicle_complete`, `vehicle_waiting`,
`access_control` or `load_management`, otherwise `unknown`. A changed cause is logged
as a change; charging or the end of the release as resolved. The notice never affects
control. Without a vehicle SoC (guest vehicle or vehicle without SoC sensor) it also
appears when the vehicle is full.

The check of the house measurements (PV, grid, house consumption) reads hourly means of
seven days from the Home Assistant statistics and the local history, two minutes after
the start and then daily (hourly while there is no history). If it finds something, the
notice `measurement_check` (ID `system/measurement_check`, level info) appears with the
measurements concerned; the details are in the diagnostics of the measurement sources. A
failing check only appears as the WARNING `Measurement check failed (<exception type>)` (in
the setup: `Measurement check could not run (<exception type>)`) and never affects control.
A clear finding must be confirmed once when the control is switched on (INFO
`Measurement check: findings confirmed when the control was switched on: <finding codes>`);
the control is never locked. Only which findings were confirmed is stored
(`measurement_check.json`). Numbers of the check, sensor names and measured values appear
neither in the log nor in the notice.

The plant check (page `#check`) runs five minutes after the start, then daily and when the page
is opened and the result is older than an hour, and again after an hour while the measurement check
or the calculation behind **Was wäre, wenn?** was still missing. Each finding appears once as
`EOS issue active` with the code `plant_<finding>` in the log (warnings as WARNING, notes as INFO)
and in the diagnostics, without sensor names, numbers or values; when it is gone or dismissed,
`EOS issue resolved` follows. Its id stays the same when more data moves the estimated day of a
drop or an outage; a further drop of the same system gets its own. Failures only appear as the WARNING
`plant_check <step>_failed: <exception type>` (steps `schedule`, `run`, `read`, `dashboard`,
`store`) and never affect control; if EOS cannot be asked for the entered systems, only the DEBUG
message `plant_check planes_failed` appears. Only which findings were dismissed is stored
(`plant_check.json`).

The calculation behind **Was wäre, wenn?** and **Mein Tarif** runs ten minutes after the start, then
daily, at once after changed assumptions or exchange prices, and when the page is opened and the
result is older than a day. What is missing appears once as `EOS issue active` with the code
`recorder_missing`, `recorder_failed`, `timeout` or `market_prices_unavailable`, a calculation that
ended early as `what_if_failed`; `EOS issue resolved` follows. Single failures appear as the WARNING
`what_if <step>_failed: <exception type>` (steps `schedule`, `load`, `read`, `dashboard`,
`storage`, `market`, `store`) and never affect control; if EOS cannot be asked for the entered
systems or the storage, only the DEBUG message `what_if eos_failed` appears. Stored are the
assumptions set, the consent for the exchange prices and the last result (`what_if.json`) and the
loaded exchange prices (`market_prices.json`); the diagnostics name states, no amounts or
consumption. `load_failed` means that `what_if.json` is there but cannot be read: then nothing of it
counts. A single assumption that no longer fits is left out on its own, without a message.

The [Grid monitor](en/panel.md) reads statistics on demand. A failed read or calculation
logs `grid_observation unavailable (<exception type>)` at WARNING level. The same
failure is logged again only after a change of cause or recovery. The next successful
read logs `grid_observation available again` at INFO level. Optional queries can log
the following DEBUG messages.

- `grid_observation frequency statistics unavailable` (frequency),
  `grid_observation power statistics unavailable` (PV) or
  `grid_observation price history unavailable` (price).
- `grid_observation minutes unavailable (<exception type>)` (Shelly minute window)
  or `grid_observation week unavailable (<exception type>)` (Shelly weekly scan).

Five-minute voltage readings remain available if these optional queries fail.
Gaps and index levels do not trigger warnings. These messages omit readings,
sensor names and device addresses.

If the EOS forecast cannot be read, `forecast` (ID `system/forecast`) appears with the
fixed cause in `details.reason`: `timeout` (EOS did not answer in time), `unreachable`
(no connection), `http_error` (EOS returned an HTTP error), `start_unknown` (the
solution start does not match the run, e.g. a different time zone or a running
optimization), `invalid_solution` (incomplete or unexpected response) or `unknown`. Panel
and log show the same cause; address and response text are not included. A changed
cause is logged as a change, a successful read as resolved.

If an EOS plan cannot be used, the `eos` notice (`PlanIncomplete`) names the cause in
`details.reason`: `plan_stale` when EOS has not delivered a new plan for over an hour (often a
failed prediction provider in EOS, see the EOS log), `plan_incomplete` when the plan lacks a
current instruction for a device, or `plan_without_soc` when EOS planned a device without its
state of charge (warning `battery_soc_missing` or `vehicle_soc_missing` in the EOS solution)
although the Energiezentrale knows it. The instruction of that plan then does not count for the
device. (With external planning both apply to the storage only: a vehicle follows the plan,
without a notice.) If the Energiezentrale charges a charge goal on its own for lack of a plan,
`plan_fallback` (ID `system/plan_fallback` or `vehicle/<n>/plan_fallback`) appears as a warning
with `details.reason` `charge` or `wait` and `details.prices`. The log only contains
`Vehicle plan fallback: state=…` without SoC, goal or prices; without prices also the exception
type. A valid plan logs the notice as resolved.

The grid export block at a negative price appears as `export_block` (ID `system/export_block`,
severity info) with `details.reason` `negative_price`, `price_unknown` or `unsupported` (the
storage plugin cannot block grid export). The log has one `Export block: state=…` line per change,
without prices; an unreadable feed-in tariff is logged as a warning with the exception type, and
control goes on with the last series read.

If the assignment of vehicles to wallboxes cannot be saved to `assignment.json`,
`assignment_save` (ID `system/assignment_save`) appears with the exception type.
Control continues with the assignment in memory; after a restart the vehicle is
detected again. A successful save resolves the notice.

If the learned range per SoC percent cannot be read from or saved to
`range_factors.json`, the warning `Vehicle range factors could not be read: <exception>`
or `… could not be saved: <exception>` is logged once per cause; a later successful save
logs INFO `Vehicle range factors saved again`. The display keeps the value in memory;
control and charge planning are not affected. Values are not logged.

While EOS replans after changed vehicle inputs, a running plan-based charge keeps its
last plan decision instead of pausing until the new plan: INFO `Vehicle charging
continues with the previous EOS plan while EOS replans` and `Vehicle plan hold ended:
<reason>` (`plan_ready`, `ended`, `timeout` after at most 15 minutes). Ending fast
charging is never held. If only the wallbox charging power of a connected vehicle is
missing (`plugin_measurements_incomplete` for `car`), confirmed charging limits, the EOS
goal and the plan stay valid for up to 120 seconds; no charge command is sent without
a power reading.

The savings simulation logs per vehicle at INFO `Savings comparison vehicle session
started`, `… goal changed` (charge target or capacity changed after plug-in), `… session
restored` (a session of an earlier release taken over with its number of hours) and
`… session ended` with its reason (`unplugged`, `removed` for a removed vehicle,
`goal_removed` for a deleted or expired charge goal, `goal_reached`) and the number of
corrected hours. Energy, SoC and costs are not logged.

When control pauses a wallbox, the cause is logged once per change:
`Vehicle charging paused by control: reason=<cause> mode=<plan|pv|fast> scope=<scope>
charging=<true|false>`. Missing or unusable device data is a warning
(`wallbox_power_missing`, `wallbox_phases_missing`, `wallbox_current_missing`,
`wallbox_limits_missing`, `grid_missing`, `battery_discharge_missing`, `solar_missing`,
`measurement_feedback_timeout`, `wallbox_error`, `grid_limit_during_wallbox_hold`);
regular pauses are INFO
(`no_charge_demand`, `below_minimum_power`, `vehicle_unplugged`,
`battery_support_floor`, `battery_support_ended`). A later release logs INFO
`Vehicle charging released by control after pause: reason=<cause>`. No measurements
are logged.

If the storage command that should support charging the vehicle fails (e.g. because the storage is
too cold), only this support ends: the vehicle pauses with `battery_support_ended` and control keeps
running. The warning `Storage support for the vehicle ended, its command failed: <exception type>
reason=<cause>, next attempt after 15 min` names the cause. The wait applies to all vehicles; changed
settings of the support end it at once. An unreachable storage pauses control as before. If the
wallbox cannot be paused, control switches off with `runtime`.

If the vehicle stops less than 15 minutes after its last start while the storage support is on, INFO
`The vehicle stopped, its next start with storage support follows after <n> s at the earliest` gives
the remaining wait. It starts earlier if the PV surplus alone is sufficient.

If the `fronius_modbus` plugin lacks an MPPT power, `plugin_measurements_incomplete`
names the cause per measurement: `not_implemented` (register reports "not
available"), `scale_invalid` (scale factor outside -10 to +10) or `out_of_range`
(implausible scaled value), with stage `mppt`, unit ID and register address.

For the GoodWe plugin `goodwe_modbus`, `sign_conflict` means that the direction of a power
contradicts other values of the inverter, and `second_battery` that two batteries are connected.
The warning `goodwe_modbus inverter_stopped` or `goodwe_modbus fallback_unsafe` appears if the
inverter shuts down after the release or would do so without commands. The plugin then keeps it
running with a command per control cycle, at the earliest every 8 s. The same cause is listed as
`plugin_operation_failed` with stage `after_release` in the diagnostics. `settings_unconfirmed` with
this stage means that the inverter does not show self-use even after three repetitions; the plugin then
sends it once an hour. The warning `goodwe_modbus device_exchanged` means that another inverter than the
controlled one has answered at the address for at least a minute; the former one may still rest or
charge. The stage
`keep_running` means that it refuses this command or does not follow it. If the meter reading that
control needs is missing while `grid_meter_enabled` is off, `plugin_measurements_incomplete` with stage
`control_meter` reports that.

If a plugin limits the storage by settings that stay in the device, there are two warnings with its name in
front: `settings_assumed` when the remembered settings of the user cannot be read any more and those in the
device now count as such, although a limit of before may be left among them; and `device_exchanged` when
another device answers at the address and the former one may still have limits. If something else changes a
setting the plugin is limiting with at the moment, control is switched off with `forcible_foreign`.

After every connection or charger reboot, the OCPP plugin logs the result of its
automatic setup at INFO as `OCPP charge point setup` (stack level, rate unit, remote
trigger and changed configuration keys) and warns if the charger does not report
Smart Charging. Rejected logins and protocol errors appear as `plugin_unavailable`
with a fixed cause (`authentication_failed`, `protocol_unsupported`,
`duplicate_connection`, `protocol_error`, `connection_lost`); failed commands as
`plugin_operation_failed` with the stage (`set_charging_profile`,
`remote_start_transaction`) and fixed causes such as `ocpp_command_rejected`,
`ocpp_command_timeout`, `ocpp_start_unconfirmed` or `ocpp_unsafe_state`. Raw
protocol frames, passwords, RFID tags and transaction IDs are never logged.

All three Victron plugins (`victron_modbus`, `victron_ha`, `victron_gx`) also log
power-limit, ESS command and release failures as `plugin_operation_failed`, with
the operation in the scope (for example `device/1/apply`). Safe details identify
the Modbus register or fixed HA control parameter and validation step. Missing
entities, unavailable states, invalid units and stale samples have distinct causes.
A successful read cannot resolve a failed command; only that operation's success
resolves it. Simulated GX/HA regression tests do not replace hardware testing.

Deye storage and PV drivers include the failed read stage, configured unit ID,
register address/count and Modbus exception code when available. Invalid partial
values retain their field address while other valid readings remain available.
Remote control, power limits and release have separate incidents. A failed
activation and a failed cleanup retain both causes independently.

Generic storage/inverter/wallbox drivers and Fronius HA distinguish missing entities,
unavailable states, invalid units and stale samples. Wallbox control diagnostics
use fixed parameter names, never entity IDs. Command failures include the operation
and validation step. Normal pending phase feedback is not an error and cannot
resolve a previously failed switch. Fronius retains its mode-dependent limit wait
period and logs both the pending control and confirmation timeout.

Browser-only failures stay in the browser. They are neither queued nor forwarded
to the backend after reconnect/restart. Old reports from cached previous panels are
acknowledged and discarded without logging or persistence. Ordinary panel requests
during HA startup do not produce integration-not-ready log spam. Other integrations'
service failures remain HA/the respective integration's responsibility.

The page **Forecasts** reads the overview through the panel action `forecast_overview`. If reading it
from EOS fails (network, HTTP or format error), the notice `forecast_overview` appears with fixed
details (exception class, HTTP status) and the page says the data cannot be read; the next successful
read resolves it. An EOS without the endpoint (HTTP 404 or 405) is no fault: the answer carries the
status `unsupported`, with neither notice nor log entry. Forecast, measurement and price values are not
logged. The worth of the battery charge left at the plan end and the cost split of the plan come from a second
request; if it fails, the overview stays complete, the notice `plan_value` appears with fixed details
(exception class, HTTP status) and the next successful read resolves it. An EOS without these values (HTTP 404
or 422, no run yet) is no fault. An answer with a read error is not cached, so the next request reads again.
The price levels, the cheapest stretch and the price table of the backend are worked out from the price data of the
overview; if it cannot read them (an impossible time stamp, say), only these facts are missing, the notice
`price_facts` appears with fixed details (exception class) and the next request with readable data resolves it.

The characteristic-map view (Settings → **Characteristic maps**) reads and writes through the panel action `profiles`.
Opening it writes nothing. A save is logged at INFO (`EOS map saved: device_type=… device=… profile=… status=…`: device
type, device id, profile name, result; no curve or measured values); removing an own profile file that replaces a standard
profile is logged at INFO as well (`EOS profile override removed: device_type=… device=… profile=… status=…`, the same
fields). If reading or writing fails (network, HTTP or format
error), the notice `profiles` appears with fixed details (exception class, HTTP status) and the view says the reason in
plain words; a successful follow-up resolves it. A refusal by the integration itself (changed profile, invalid
name or curve) is no fault: it appears only in the answer, with neither notice nor log entry, and submitted values are never
echoed. If EOS refuses a change with a message (HTTP 400, 409 or 422), that message appears as plain text in the answer to the
view (at most 600 characters, no control characters); it reaches neither the log nor the notice `profiles`. If a profile is stored in EOS but the configuration file cannot be written (HTTP 409), the view reports "saved,
but not permanent" and the log carries a WARNING `EOS profile change is not saved to the configuration file:
exception=…`. HTTP debug messages of the profile endpoints use `eos_profile`, without URL, raw response or map values. The operations
`curve` (fit the loss model) and `check` (physical check) log nothing. `check` computes only from the data of the request,
does not access EOS and does not wait for the work lock; it runs in the executor so that a large map does not block the event
loop. `curve` reads the devices from EOS (for the axis of the loss model: the highest C-rate of the devices that use the curve),
under the map view's own lock instead of the work lock and in the executor as well. If that read fails, the notice `profiles` appears
with fixed details as above; the curve itself is plain arithmetic and changes nothing.
