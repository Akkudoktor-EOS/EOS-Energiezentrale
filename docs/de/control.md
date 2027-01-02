# Steuerung

Steuerfreigabe, Probebetrieb, Grenzen und alltägliche Ladeeinstellungen.

[Startseite](../../README.de.md) · [Installation und Einrichtung](setup.md) · [Geräte](devices.md) · Steuerung · [Verbrauch und Kosten](costs.md) · [Oberfläche](panel.md) · [Messwerte prüfen und Fehler beheben](troubleshooting.md)

## Technische Grenzen

Diese Werte stehen in den Optionen unter **Netz & Grenzen** bzw. **Regelung (Experte)**;
Akkugröße, Ladewirkungsgrad, Ladestrom und Ladephasen eines Fahrzeugs stehen beim Fahrzeug
(**Neu konfigurieren**):

| Schlüssel | Standard | Bereich / Bedeutung |
|---|---|---|
| `capacity_wh` | `77000` | 1000–300000 Wh; nutzbare Fahrzeug-Batteriekapazität für die SoC-Schätzung. |
| `charging_efficiency` | `0.9` | 0,1–1; angenommener Fahrzeug-Ladewirkungsgrad. |
| `grid_limit_w` | `17250` | 1380–100000 W; Begrenzung der gesamten Netzbezugsleistung. Sie gilt für das Laden der Fahrzeuge, das Netzladen des Speichers und den automatischen Start von Haushaltsgeräten gemeinsam; EOS kennt sie nicht und plant weiter mit voller Leistung. Ohne frischen Netzmesswert wird der Speicher nicht aus dem Netz geladen. Ablauf und Hysterese siehe [docs/DOCS.md](../DOCS.md#netzbezugsgrenze). |
| `battery_charge_w` | `4760` | 0–50000 W; Ladebasis des Speichers. Bei mehreren Speichern gilt stattdessen die Summe der Ladeleistungen der Geräte. |
| `battery_discharge_w` | `4760` | 0–50000 W; Entladebasis des Speichers. Bei mehreren Speichern gilt stattdessen die Summe der Entladeleistungen der Geräte. |
| `allow_battery_export` | `false` | Erlaubnis für erzwungene Speicherentladung ins Netz; benötigt eine passende `grid_discharge`-Entität. Ist sie aus und plant EOS trotzdem eine Einspeisung aus dem Speicher, deckt der Speicher nur den Hausverbrauch; PV lädt ihn dann nicht. |
| `max_current_a` | `16` | 6–32 A; zusätzliche Obergrenze für den Wallbox-Ladestrom. |
| `max_phases` | `3` | 1 oder 3; Ladephasen des Fahrzeugs. `1` für ein Auto mit einphasigem Ladegerät, auch je Fahrzeug in der Fahrzeugliste. |
| `phase_wait_s` | `60` | 10–600 s; Stabilitätswartezeit für die PV-Phasenumschaltung. |
| `regulation_interval_s` | `20` | 5–120 s; Startvorgabe für das Regelintervall, im Alltag separat einstellbar. |
| `battery_soc_hold_h` | `12` | 0–48 h; so lange gilt der Ladestand eines Speichers, dessen Sensor nur bei Änderung meldet (`0`: aus). Siehe unten. |

### Ladestand halten und Ausfallschutz

Meldet der Ladestandssensor eines Speichers nur bei Änderung, bleibt der letzte Wert bis zu
`battery_soc_hold_h` Stunden gültig; eine kurze Lücke („nicht verfügbar“) überbrückt die
Regelung 30 Sekunden. Das gilt nur für Speicher, die den Ladestand aus Home-Assistant-Entitäten
lesen; Plugins mit eigener Verbindung (Modbus u. a.) bleiben unverändert.
Fehlt ein gültiger Plan (EOS nicht erreichbar, Plan abgelaufen) oder ist der Ladestand
unbekannt, gibt die Regelung den Speicher nicht mehr an den Wechselrichter zurück, sondern
arbeitet im Ausfallschutz: Eigenverbrauch zwischen Mindest- und Höchstladestand, kein Netzladen,
keine Einspeisung; bei unbekanntem Ladestand entlädt der Speicher nicht. Das Panel zeigt den
Grund. Das Ausschalten der Speicherregelung gibt den Speicher weiterhin ganz zurück.
Einzelheiten stehen in [docs/DOCS.md](../DOCS.md#ladestand-halten-und-ausfallschutz-des-speichers).

Die tatsächlichen Geräteobergrenzen gelten zusätzlich. Das gesamte Netzlimit
bildet keine individuelle Überwachung oder Absicherung jeder einzelnen Phase ab.
`NON_EXPORT` sperrt in der Speicherregelung die Entladung; eine anlagenweite
Null-Einspeisung wird damit nicht eingerichtet.

## Alltägliche Ladeeinstellungen

Im Seitenleisten-Panel unter **Einstellungen** und teilweise als native Entitäten.
Die Einstellungsseite ist in die Bereiche **Speicher**, **E-Auto**, **Kalender**,
**Kosten** und **System** gegliedert; ohne Wallbox entfallen E-Auto und Kalender.
Selten benötigte Regelwerte stehen eingeklappt unter **Expertenwerte**. Sobald
ein Wert geändert wurde, erscheint unten eine Leiste mit der Zahl der Änderungen,
**Verwerfen** und **Speichern**; ein Klick speichert alle Bereiche gemeinsam. Lehnt
das Backend einen Wert ab, steht der Grund direkt am betroffenen Feld (zum Beispiel
an Mindest- und Maximal-SoC, wenn der Mindestwert nicht kleiner ist). Die
**Energiesteuerung** wird im Statusband oben auf jeder Seite geschaltet.

| Einstellung | Bedeutung |
|---|---|
| Energiesteuerung | Explizite Freigabe der Geräteansteuerung aller steuerbaren Bereiche; bleibt über Neustarts erhalten. Bei der ersten Einrichtung aus. Eingeschaltet, solange mindestens ein Bereich gesteuert wird. |
| Speichersteuerung | Freigabe nur für den Speicher. Nur vorhanden, wenn das Speicher-Plugin Lade- und Entladegrenzen setzen kann (z. B. nicht bei Victron ohne aktivierte ESS-Steuerung). |
| E-Auto-Ladesteuerung | Freigabe nur für die Wallbox(en). Nur vorhanden, wenn eine Wallbox konfiguriert ist. |
| Speicher Mindest-SoC | 0–99 %; kleiner als der Maximal-SoC. Startwert 20 %. Wird an EOS übergeben und lokal beachtet. |
| Speicher Maximal-SoC | 1–100 %; größer als der Mindest-SoC. Startwert 100 %. Wird an EOS übergeben und lokal beachtet. |
| Ziel-SoC | 1–100 %; Fahrzeug-Ziel für Terminplanung und Schnellladen. |
| PV-Ziel-SoC | 1–100 %; eigenständiges Ziel für PV-Überschussladen, auch ohne Termin. |
| PV-Überschussladen | Aktiviert die lokale PV-Regelung bis zum PV-Ziel. |
| Schnellladen | Lädt bis zum Ziel-SoC; wird nach Neustart nicht wieder eingeschaltet. |
| Einspeisereserve | 0–500 W; bei 0 W regelt die PV-Ladung möglichst nahe an Null-Netzleistung. |
| Regelintervall | 5–120 s; Mindestabstand zwischen Stromanpassungen, zusätzlich ist eine neue Netzmessung erforderlich. |
| Phasenautomatik | Automatischer Wechsel zwischen ein- und dreiphasigem Laden. Bei einem Fahrzeug mit `max_phases` = 1 bleibt die Wallbox einphasig. |
| Phasen ohne automatische Wahl | Erscheint in der Fahrzeugansicht, wenn die Phasenautomatik aus ist und die Wallbox Phasen umschalten kann: **Wallbox-Einstellung beibehalten** (Standard, die Energiezentrale ändert die Phasen nicht), **Fest 1-phasig** oder **Fest 3-phasig**. Die Energiezentrale schaltet die Wallbox dann bei Bedarf auf die gewählte Phasenzahl und plant mit EOS entsprechend. Ein Fahrzeug mit `max_phases` = 1 lädt immer einphasig, eine einphasig angeschlossene Wallbox nie dreiphasig. |
| Speicherunterstützung | Kann während tatsächlicher Auto-PV-Ladung die EOS-Entladesperre unter Beachtung der SoC-Grenzen aufheben. |
| Speichergestützter PV-Ladestart | Eigener Schalter, standardmäßig aus; ermöglicht den Start bei kleinem Überschuss unterhalb der Fahrzeug-Mindestleistung. Benötigt zusätzlich Speicherunterstützung und aktives PV-Laden. |
| Hausspeicher-Mindest-SoC für unterstützte PV-Ladestarts | Standard 50 %, einstellbar 0–98 %. Wirksam ist die höhere Grenze aus diesem Wert und dem allgemeinen Speicher-Mindest-SoC. Start ab zwei Prozentpunkten darüber, Ende der Unterstützung an der Grenze. |
| Überschusswartezeit | Standard 60 s, einstellbar 10–600 s. Unterbrechungen, fehlende Messwerte oder zu niedriger SoC starten die Wartezeit neu. |
| PV-Überschuss- und Defizitschwelle | Standard 150 W, einstellbar 1–5.000 W. Mindestens dieser Überschuss wird zum Start benötigt. Nach dem Start beendet ein durchgängiges PV-Defizit ab dieser Schwelle über 60 s die Unterstützung. |
| Einphasiges Fahrzeug | Unter **Konfigurieren → Grenzen** bzw. je Fahrzeug in der Fahrzeugliste **Ladephasen des Fahrzeugs** auf `1` setzen. Eine Wallbox mit Phasenumschaltung wird dann fest einphasig geregelt; bei einer Wallbox ohne Umschaltung rechnet die Energiezentrale Leistung und Strom für die eine genutzte Phase. Meldet diese Wallbox selbst drei Phasen, gibt sie die Ladung trotzdem frei; eine tatsächliche Phasenänderung zwischen Messung und Ladebefehl lehnt das Plugin weiterhin ab. Das Ladeprofil für EOS enthält nur einphasige Leistungen, sodass EOS mit der tatsächlich möglichen Ladeleistung plant. |
| Ladeziele unter Auto | Bis zu 32 aktivierbare Ziele mit eigenem SoC, einmaliger Abfahrt oder wiederkehrend mit Wochentagen und zusätzlichen Feiertagen, wahlweise mit **Spät laden**. |

Beispiel: Bei 500 W PV-Überschuss und einphasiger Mindestladung von 1.380 W
kann der Speicher die fehlenden 880 W bereitstellen. Bei einer Untergrenze von
50 % beginnt die Wartezeit ab 52 % Speicher-SoC. Die Unterstützung endet bei
50 %; ein neuer Start benötigt wieder mindestens 52 %. Die allgemeine
Speicher-Untergrenze und die konfigurierte Entladeleistungsgrenze gelten weiterhin.

Vor der Ladefreigabe wird die Speicherladung gesperrt und Entladung zur
Eigenverbrauchsdeckung bestätigt. Es wird keine erzwungene Netzentladung
verwendet; der Speicher entlädt erst, wenn das Fahrzeug tatsächlich Leistung bezieht. Während dieser lokalen PV-Unterstützung hat die Deckung der
Fahrzeug-Mindestleistung Vorrang vor dem EOS-Speicherauftrag. Bei ausreichend
PV-Leistung geht die Regelung in normales PV-Laden über; ein späterer Rückgang
aktiviert die Unterstützung innerhalb derselben Ladung ohne erneute Startwartezeit.
Beim Ausschalten des
Features oder bei fehlenden Voraussetzungen endet die Unterstützung; reicht
der reine PV-Überschuss nicht, wird das Fahrzeug pausiert.

Zum Start muss der PV-Überschuss nach Abzug der Einspeisereserve mindestens die
Schwelle (Standard 150 W) während der gesamten Startwartezeit erreichen. Nach dem
Start ist fehlender Überschuss allein kein Stoppgrund: Erst wenn die PV-Leistung
für durchgehend 60 Sekunden um mindestens die Schwelle unter dem Bedarf aller
übrigen Verbraucher liegt, wird pausiert. Das gerade ladende Auto, Speicherladung,
Speicherentladung und die Einspeisereserve werden bei dieser Defizitprüfung
herausgerechnet. Eine Erholung über die Defizitschwelle setzt die Stoppwartezeit
zurück. Beispielsweise wird ein Defizit von 149 W bei der Standardschwelle
weiterhin überbrückt; bei 150 W Defizit startet der 60-Sekunden-Timer. Die
SoC-Untergrenze bleibt ein sofortiger Stoppgrund, soweit Speicherunterstützung
benötigt wird. Ein neuer Ladestart nach einem Stopp benötigt wieder die volle
Startwartezeit und den SoC-Puffer.

Das Auto startet nur, wenn die eingestellte Entladeleistung der Speicher für die Unterstützung
reicht. Lehnt der Speicher sie ab, z. B. weil er zu kalt ist, pausiert das Auto und die Steuerung
läuft weiter; der nächste Versuch folgt nach 15 Minuten.

Dasselbe gilt, wenn das Auto trotz Unterstützung 60 s lang nicht laden darf, z. B. weil die
Netzbezugsgrenze zu klein ist: Bis der Speicher nachregelt, kann das Auto kurz aus dem Netz laden,
deshalb müssen Grenze und PV-Überschuss zusammen 100 W über seiner Mindestleistung liegen. Der
Speicher lädt dann wieder.

Ziel ist eine Netzleistung von 0 W. Mess- und Stellverzögerungen können kurzzeitig
Netzbezug verursachen. Mehr als 100 W Netzbezug oder zu wenig Speicherleistung über
30 Sekunden stoppt die Unterstützung als Sicherheitsstopp; kürzere Ausreißer entstehen
schon durch verspätete Messwerte oder einen Speicher, der langsam nachregelt. Passt das
ladende Auto nicht mehr unter die Netzbezugsgrenze, stoppt es sofort, wenn der gemessene
Netzbezug über der Grenze liegt, sonst erst nach 30 Sekunden. Fehlende Messwerte und nicht
bestätigte Gerätebefehle werden nicht überbrückt.

Damit das Schütz der Wallbox nicht ständig schaltet, startet das Auto mit Speicherhilfe
frühestens 15 Minuten nach seinem letzten Start wieder, egal warum es gestoppt hat. Bei
einer Last, die immer wieder kurz zuschaltet, z. B. einem Backofen, lädt es deshalb
weniger; der PV-Überschuss geht so lange in den Speicher. Reicht der PV-Überschuss allein,
gilt diese Wartezeit nicht.

Reicht der PV-Überschuss allein, muss er vor jedem Start für die Dauer von `phase_wait_s`
(Standard 60 s) anhalten, auch wenn die Wallbox nach dem letzten Stopp noch kurz „freigegeben“
meldet. Zeigt der Netzzähler das ladende Auto früher als die Wallbox, sieht es aus wie ein anderer
Verbraucher und passt scheinbar nicht mehr unter die Netzbezugsgrenze. Stopp oder Wechsel auf eine
Phase warten dann bis zu 30 Sekunden, solange der gemessene Netzbezug die Grenze einhält. Liegt er
darüber, stoppt das Auto sofort. Hat jemand anderes die Wallbox gestartet, z. B. in ihrer App,
regelt die Energiezentrale das Laden sofort mit, sobald das Auto Strom zieht.

Ein Speicher ohne bestätigbare Lade- und Entladebegrenzung kann den unterstützten
Start nicht freigeben. Die Funktion arbeitet auch bei mehreren Fahrzeugen mit
gemeinsamen Speichergrenzen und konservativer Netzleistungsreservierung.

Das Panel übernimmt die vollständige Termin- und Wochentagsauswahl. Für eine
einmalige Planung muss vor der Wahl von `once` über native Entitäten ein gültiger
Abfahrtszeitpunkt gesetzt sein. Im Panel werden die Angaben gemeinsam gespeichert.

## Einspeisesperre bei negativem Preis

Ist der Einspeisepreis negativ, speist die Anlage nicht ins Netz ein: Der Speicherbefehl trägt
dann `export_allowed=False`, und ein Speicher-Baustein, der das kann (derzeit SolarAssistant),
sperrt die PV-Einspeisung. Der Preis stammt aus dem Einspeisetarif von EOS (nicht aus dem
Bezugspreis) und wird alle 5 Minuten gelesen; die Sperre beginnt höchstens 120 Sekunden vor einem
negativen Zeitabschnitt und endet am ersten nicht negativen. Mit einer festen Vergütung sperrt sie
nur, wenn diese nach Abzug der in EOS eingetragenen Einspeisegebühr negativ ist. Die Option **Einspeisung bei unbekanntem Einspeisepreis** (Konfigurieren →
Netzgrenzen, Vorgabe `allow`) legt fest, ob auch ohne bekannten Preis gesperrt wird (`block`).
Einzelheiten: [docs/DOCS.md](../DOCS.md#einspeisesperre-bei-negativem-preis).

## Speichergrenzen an EOS übergeben

1. Im Panel **Einstellungen → Speicher** öffnen.
2. **Speicher Mindest-SoC** und **Speicher Maximal-SoC** setzen, zum Beispiel 30 % und 90 %.
3. In der Leiste unten **Speichern** drücken. Die Werte gelten auch für die lokale Speicherregelung.
4. Unter den Feldern die Rückmeldung prüfen: **EOS bestätigt: Speicher 30–90 %.**

Die Einstellungen stehen zusätzlich als zwei `number`-Entitäten am Gerät des Speichers
(bei mehreren Speichern an EOS Energiezentrale) zur Verfügung. Ein zusätzlicher Binärsensor meldet
**EOS-Speichergrenzen bestätigt**. Die tatsächlichen Entity-IDs im HA-Gerät nachsehen.
Bei Änderungen einzeln über Entitäten muss nach jedem Schritt Mindest-SoC < Maximal-SoC gelten.
Enthält die Geräteliste keinen Speicher, werden keine Speichergrenzen an EOS übertragen.

Die Übergabe verwendet die konfigurierte Speicherressource, standardmäßig
`battery1`. In der EOS-Antwort von `GET /v1/config` sind die Werte hier zu finden
(Ausschnitt zur Kontrolle, keine vollständige Konfiguration zum Ersetzen):

```json
{
  "devices": {
    "batteries": {
      "battery1": {
        "min_soc_percentage": 30,
        "max_soc_percentage": 90
      }
    }
  }
}
```

Die Integration liest zuerst die vorhandene Konfiguration, ändert ausschließlich
die beiden Grenzen der ausgewählten Batterie über
`PUT /v1/config/devices/batteries` und liest die Werte zur Bestätigung erneut.
Kapazitäten, Wirkungsgrade, weitere Batterien, Fahrzeuge und Wechselrichter bleiben
erhalten. Die nächste EOS-Optimierung kann diese Grenzen anschließend berücksichtigen;
die Bestätigung bedeutet nicht, dass bereits ein neuer Plan erzeugt wurde.

Speichern im Panel beziehungsweise Ändern einer dieser Zahlenentitäten ist eine
ausdrückliche EOS-Konfigurationsänderung und erfolgt **auch im Lesemodus**. Der
Lesemodus unterbindet weiterhin die Geräteansteuerung. Ohne eine solche Übergabe
werden bestehende EOS-Grenzen beim ersten Einrichten nicht automatisch überschrieben.

Nach der ersten Übergabe bleiben die gewünschten Grenzen über Neustarts erhalten.
Bei einem Fehler wird die Übertragung nach 30 Sekunden erneut versucht, der Status
zeigt die fehlende Bestätigung an. Bestätigte Vorgaben werden alle 60 Sekunden
abgeglichen; abweichende spätere Änderungen direkt in EOS werden dabei auf die in
der Energiezentrale gespeicherten Grenzen zurückgesetzt. Änderungen deshalb über
die Energiezentrale vornehmen. Die gespeicherte Steuerfreigabe wird nach Neustarts wiederhergestellt.

Bestehende Inbetriebnahme-Grenzen aus älteren Integrationsständen werden als
Startwerte übernommen, wenn noch keine alltäglichen Speichergrenzen gespeichert sind.
Sie werden jetzt im Panel und über die Zahlenentitäten gepflegt.

## Speicher und E-Auto getrennt steuern

Unter **Einstellungen → System → Gerätesteuerung** lassen sich Speicher und E-Auto-Laden
getrennt übernehmen und zurückgeben; beide Aktionen werden dort direkt bestätigt.
**Steuerung übernehmen** im Statusband übernimmt alle steuerbaren Bereiche, **Steuerung
zurückgeben** gibt alle gesteuerten Bereiche zurück. Wird nur ein Bereich gesteuert,
nennt das Statusband, welcher. Ein Bereich wird nur angeboten, wenn ein
passendes steuerbares Gerät konfiguriert ist:

- **Speicher:** Das Speicher-Plugin (bzw. alle Speicher einer Gruppe) muss Lade- und
  Entladegrenzen setzen können. Ein nur lesendes Plugin, z. B. Victron ohne aktivierte
  ESS-Steuerung, liefert weiter Messwerte, bietet aber keine Speichersteuerung an.
- **E-Auto-Laden:** Eine Wallbox muss konfiguriert sein; bei mehreren Fahrzeugen gilt
  die Freigabe für alle Wallboxen.

Ein nicht gesteuerter Bereich erhält keine Befehle der Energiezentrale, auch keine
Freigabe- oder Pausenbefehle; er bleibt in seinem eigenen Automatikbetrieb. Ohne
Speichersteuerung entfallen PV-Ladeunterstützung und der Start mit Speicherunterstützung,
die PV-Überschussladung nutzt dann nur den gemessenen Überschuss. Ohne E-Auto-Ladesteuerung
werden keine Fahrzeugziele an EOS übertragen. Beim Zurückgeben eines Bereichs wird nur
dieser freigegeben (Speicher in den Automatikbetrieb, Wallbox pausiert); der andere
Bereich wird weiter geregelt. Eine nicht bestätigte Freigabe bleibt sichtbar und wird
in jedem Zyklus wiederholt.

Der Schalter **Energiesteuerung** schaltet alle steuerbaren Bereiche gemeinsam; die
Schalter **Speichersteuerung** und **E-Auto-Ladesteuerung** schalten je einen Bereich
und werden nur bei passendem Gerät angelegt.

Plant EOS ab 0.4.0rc4 (OHMRAKEL42) im Eigenverbrauch nur einen Teil der
Entladeleistung, entlädt der Speicher höchstens mit diesem Teil. Einzelheiten stehen in
[`docs/EOS_COMPATIBILITY.md`](../EOS_COMPATIBILITY.md).

## Konfiguration von EOS belassen

Ist EOS schon eingerichtet, fragt die Ersteinrichtung zuerst, wie die Energiezentrale mit seiner
Konfiguration umgeht. Mit **Konfiguration belassen** (`eos_planning`: `keep`) ändert sie weder
Speicher noch Tarife, Solaranlage oder Haushaltsgeräte, sendet keine Speicher-Messwerte und startet
keine Planung. EOS muss deshalb selbst regelmäßig planen und den Ladestand des Speichers aus einer
anderen Quelle bekommen. Für Speicher und Haushaltsgeräte gilt dasselbe wie unter
[EOS wird von außen geplant](#eos-wird-von-außen-geplant). Später lässt sich der Modus unter
**Konfigurieren → Verbindung → Planung in EOS** ändern.

**E-Auto-Ladeplanung.** Sie ist aus, bis du sie in der Ersteinrichtung oder unter **Konfigurieren →
E-Auto-Ladeplanung** (`eos_vehicle_goals`) einschaltest. Dann gilt für jedes zugeordnete Fahrzeug mit Wallbox:

| Wert | Verhalten |
|---|---|
| Ziel-Ladestand und Abfahrt | gehen an EOS; ein dort eingetragenes Ladeziel wird ersetzt, ohne Ladeziel gelöscht |
| Höchstladestand | bleibt; nur ein höheres Ziel hebt ihn an, danach kommt der alte Wert zurück |
| Ladestand und Ladeleistung | gehen als Messwerte an EOS |
| Akkugröße, höchste Ladeleistung, Ladestufen | werden jede Minute aus EOS gelesen und übernommen, nie geändert |

Fehlt in EOS einer der drei letzten Werte oder das ganze Fahrzeug, fragt die Einrichtung, ob die
Energiezentrale ihn eintragen soll. Akkugröße und Ladeleistung lassen sich vorher anpassen, die
Ladestufen ergeben sich aus Strom und Phasen der Wallbox. Geschrieben wird nur nach **Ja, eintragen**,
nur das Fehlende und erst nach der Zusammenfassung; danach speichert EOS seine Konfiguration dauerhaft.
Ladestufen, die nur aus 0 bestehen, zählen als fehlend: So hinterlässt sie der Standardmodus bei
abgestecktem Auto. Lehnst du ab oder fehlen die Werte später, pausiert die Ladeplanung mit einem Hinweis im Panel;
**Schnell** und **PV** funktionieren weiter.

Ohne E-Auto-Ladeplanung folgt die Wallbox dem Plan von EOS nicht, auch wenn er das Auto enthält; es bleiben **Schnell**
und **PV**. Beim Ausschalten und beim Wechsel des Modus löscht die Energiezentrale das von ihr gesendete Ladeziel in EOS
(gemerkt in `vehicle_goals.json`). Kommt sie von **Energiezentrale versorgt EOS**, setzt sie den Höchstladestand dabei auf
100 %, damit EOS das Auto wieder einplanen kann. Antwortet EOS in diesem Moment nicht, bleiben Ziel und angehobener
Höchstladestand stehen; das Log nennt es. Entfernst du ein Auto oder ordnest ihm ein anderes EOS-Fahrzeug zu, räumt die
Energiezentrale beim bisherigen ebenso auf und versucht es jede Minute, bis EOS antwortet.
**Einrichtung erneut ausführen** gibt es in diesem Modus nicht, weil sie die Konfiguration schreiben würde.

Liefert die Wallbox weniger, als EOS annimmt, lädt die Energiezentrale mit der möglichen Leistung und
nennt beide Werte in einem Hinweis: EOS plant dann zu kurz, die Ladeleistung gehört in EOS angepasst.
Teilen sich mehrere Fahrzeuge Wallboxen, gilt die Akkugröße aus EOS nur für das eigene Fahrzeug der Wallbox; ein anderes
behält seine eingetragene Größe. Setzt ein anderes Werkzeug die EOS-Konfiguration regelmäßig zurück, geht das Ladeziel
verloren; dafür ist „nur Plan lesen“ gedacht.

## EOS wird von außen geplant

Manche Anlagen lassen ein anderes Werkzeug (etwa Node-RED) EOS versorgen und alle paar
Minuten die Planung starten; dieses Werkzeug setzt dabei auch die EOS-Konfiguration zurück.
Dafür gibt es unter **Konfigurieren → Verbindung** die Option **Planung in EOS**
(`eos_planning`). Mit **EOS wird von außen versorgt und geplant (nur Plan lesen)** liest die
Energiezentrale nur den Plan und schaltet die Geräte danach. Sie schreibt dann nichts mehr
nach EOS und startet keine Planung: keine Messwerte (SoC, Leistung), keine Speichergrenzen,
keine Ladegrenzen und kein Ziel des Fahrzeugs, keine Haushaltsgeräte-Läufe. Abgerufen werden
weiter Plan, Lösung, Preise, Einspeisevergütung, Konfiguration und Zustand von EOS. Die
Einrichtung (Konfigurieren → Einrichtung erneut ausführen) schreibt die EOS-Konfiguration und
startet eine Planung; sie wird in diesem Modus nicht angeboten.
Der Profil-Editor ist eine ausdrückliche Handlung mit eigenem Speicher und bleibt
unverändert. Das Panel zeigt einen Hinweis, die Diagnose nennt den Modus (`eos_planning`),
und das Protokoll nennt ihn einmal beim Start.

**Zuordnung Plan → Gerät.** Gerätekennungen sind die des anderen Werkzeugs; die
Energiezentrale legt nichts in EOS an und ändert nichts an vorhandenen Geräten.

- **Speicher:** In den Optionen unter **Speicher in EOS** einen vorhandenen Speicher wählen,
  etwa `pv_akku`. Die Steuerung folgt wie bisher dem Plan; die Speichergrenzen gelten in EOS
  nicht als verwaltet (`battery_limits_status`: `unmanaged`), ein Problem ist das nie. Den
  Ladestand muss das andere Werkzeug an EOS senden: Einem Plan, den EOS ohne ihn gerechnet hat,
  folgt der Speicher nicht, siehe [Messwerte an EOS übertragen](setup.md#messwerte-an-eos-übertragen).
- **Fahrzeug:** Beim Hinzufügen oder unter **Steuerung der Wallbox** ein vorhandenes
  EOS-Fahrzeug wählen, etwa `e-auto`; eine neue Kennung wird in diesem Modus nicht angeboten.
  Maßgeblich ist die Anweisung des Plans für diese Ressource. Ziel-SoC, Abfahrt und
  „heute Spülmaschine“ bleiben im anderen Werkzeug: Ein gültiger Plan genügt, auch wenn EOS ihn
  ohne Ladestand des Fahrzeugs gerechnet hat. Ein eigenes Ziel oder Fahrzeug-SoC braucht es
  nicht, und es wird nichts bestätigt (kein „Ziel wird gesendet“, keine 120-Sekunden-Regel).
  `FORCED_CHARGE` und `GRID_SUPPORT_IMPORT` laden mit dem geplanten Anteil der Planleistung, `NON_EXPORT` mit PV-Überschuss, jeweils ohne Zielgrenze. Spätes
  Laden und der Planersatz sind aus, weil sie Abfahrt und Ziel der Energiezentrale brauchen; die
  lokalen Betriebsarten **Schnell** und **PV** funktionieren wie bisher.
- **Haushaltsgeräte:** Je Gerät gibt es das Feld **Kennung im Plan des externen Werkzeugs**
  (`plan_resource`, optional, Buchstaben, Ziffern, `_`, `.`, `-`, bis 64 Zeichen; im Panel
  bleibt ein im Dialog der Integration gesetzter Wert beim Speichern erhalten, gesetzt wird er
  in Home Assistant über das Haushaltsgerät der Integration → **Neu konfigurieren → Schaltung**). Ein Lauf entsteht, solange der aktuelle Plan eine
  `RUN`-Anweisung für diese Kennung hat, die jetzt läuft oder in der Zukunft beginnt: Frühester
  Start ist der geplante Start, Ende der geplante Start plus die eingestellte Laufzeit. Ein
  neuerer Plan verschiebt den Lauf, solange er nicht begonnen hat; fehlt die Kennung im Plan
  vor dem Start, wird der Lauf zurückgenommen (Protokoll „withdrawn“, nicht „verpasst“). Nach
  dem Start überwacht das Gerät den Lauf wie bisher. Ein neuer Lauf braucht eine `RUN`-Anweisung
  aus einem Plan, der nach dem Ende des letzten Laufs entstand, so startet derselbe geplante
  Termin nie zweimal. Der automatische Start braucht weiter die Freigabe; Freigabe, Programm
  und Zustand des Geräts werden unverändert geprüft. Einplanen, Zeitfenster und „jeden Tag“
  sind in diesem Modus ohne Wirkung (Einplanen wird mit „EOS wird von außen geplant“
  abgelehnt); ohne Kennung bekommt ein Gerät keine automatischen Läufe, das Panel weist
  darauf hin.

## Probebetrieb: mitrechnen, ohne zu schreiben

Der Probebetrieb ist ein dritter Zustand je Bereich (Speicher, E-Auto-Laden) neben
Aus und Ein. Er ist für den Umstieg von einer anderen Steuerung gedacht, etwa
Node-RED: Die Energiezentrale rechnet die Steuerung vollständig mit den echten
Messwerten und dem EOS-Plan, schreibt aber nichts an die Geräte. Die Befehle, die sie
gesendet hätte, werden festgehalten, sodass sich einige Tage lang vergleichen lässt,
ob sie dasselbe getan hätte wie die laufende Steuerung. Danach wird bewusst
umgeschaltet.

Der Zustand wird unter **Einstellungen → System → Gerätesteuerung** je Bereich mit
**Aus**, **Probebetrieb** und **Ein** gewählt; jeder Wechsel wird bestätigt. Wechselt ein
gesteuerter Bereich in den Probebetrieb, gibt die Energiezentrale ihn zuerst zurück
(Speicher in den Automatikbetrieb, Wallbox pausiert); der Probebetrieb beginnt erst nach
bestätigter Freigabe. Der Schalter **Speichersteuerung** bzw. **E-Auto-Ladesteuerung**
in Home Assistant zeigt nur die echte Steuerung; ein Bereich im Probebetrieb steht dort
auf aus, und Einschalten übernimmt die Geräte. Auch das Statusband bleibt im Lesemodus,
solange kein Bereich wirklich gesteuert wird. Vom Probebetrieb auf Ein wechselt die
Energiezentrale nie von selbst.

**Was im Probebetrieb nicht geschieht:** Es wird nichts geschrieben, auf keinem Pfad:
weder Regelbefehle noch Freigabe-, Pause- und Stoppbefehle, Netzbezugsgrenze,
Notstrom-Pause, Rückfall auf die Speichergrenzen oder auf den Plan. Es wird auch auf
keine Bestätigung gewartet, und Wiederholungen, Fehlerzähler und Sperrzeiten der echten
Steuerung bleiben ruhig. Gelesen wird wie immer.

**Was das für die Regelung bedeutet:** Die Geräte folgen den Befehlen nicht, die echte
Steuerung bestimmt weiter ihren Zustand, und die Energiezentrale rechnet mit dem, was
gemessen wird. Wie im echten Betrieb erscheint ein Befehl nur, wenn der gemessene
Zustand vom Wunsch abweicht; ändert die andere Steuerung ein Gerät, folgt der Wunsch
der Energiezentrale dem neuen Messwert. Abläufe über mehrere Zyklen mit Rückmeldung
kommen nicht voran: Die Phasenumschaltung der Wallbox bleibt zum Beispiel beim ersten
Schritt stehen und erscheint nach einer Wartezeit als Hinweis in der Befehlsliste. Kurze Befehlsfolgen
ähneln dem echten Betrieb daher nur, solange sich der Zustand der Geräte nicht
entscheidend ändert. Die Leistung, die der Probebetrieb eines Bereichs anfordern würde,
begrenzt die Steuerung eines anderen, gesteuerten Bereichs nicht.

**Anzeige und Vergleich:**

- Je Bereich im Probebetrieb gibt es einen Diagnosesensor **Probebetrieb: letzter Befehl**.
  Sein Zustand nennt den gewünschten Befehl in Kurzform (Betriebsart, Entität=Wert), die
  Attribute `mode`, `since` und `writes` (Entität → Wert, höchstens 12). Zustand und
  Attribute ändern sich nur, wenn sich der gewünschte Befehl ändert, nicht mit jedem
  Zyklus; der Recorder von Home Assistant speichert damit nur Änderungen. Außerhalb des
  Probebetriebs ist der Sensor nicht verfügbar.
- Zum Vergleich den Verlauf des Sensors neben den Verlauf der Entitäten legen, die die
  andere Steuerung wirklich setzt (etwa Sollleistung und Betriebsart des Speichers).
  Ändert sich der Wunsch laufend, etwa eine Sollleistung in jedem Zyklus, ändert sich auch
  der Sensor entsprechend oft.
- Das Panel listet unter dem Bereich die letzten Befehle, neueste zuerst; bis zu 100 je
  Bereich liegen im Arbeitsspeicher und sind nach einem Neustart leer. Wiederholt sich ein
  Befehl, zählt die Liste ihn mit Zeitpunkt der letzten Wiederholung. Dieselbe Liste
  liefert die Panel-Aktion `shadow`; die Diagnose enthält sie ohne Entitätsnamen.

**Wo er nicht angeboten wird:** Plugins mit eigener Verbindung (Modbus, HTTP, OCPP:
Fronius direkt, Deye über Modbus, Huawei, NRGkick lokal, OCPP, Victron Modbus) schreiben nicht
über Home Assistant; ihre Befehle ließen sich nicht zurückhalten. Für sie ist der
Probebetrieb gesperrt, das Panel nennt den Grund, und die API lehnt die Anforderung
ab. Bei einer Speichergruppe gilt er nur, wenn alle Speicher über Home Assistant
schreiben. Eine Ausnahme ist die **go-e Wallbox (lokale HTTP-API v2)**: Das Plugin fragt vor
jedem eigenen Schreibzugriff den Probebetrieb und hält ihn zurück. Es hält dann den
gewünschten Zustand als `goe.frc` (Freigabe: 1 aus, 2 an), `goe.amp` (Strom) und
`goe.psm` (Phasen) fest, sendet nichts, wartet auf keine Rückmeldung (die Wallbox
gehorcht der anderen Steuerung, ihre Rückmeldung weicht ab) und startet keine
Wiederherstellung (Pause erzwingen, Abstecken simulieren). Die Phasenumschaltung gilt als
gesendet. Gelesen wird wie immer; beim Wechsel auf Ein beginnt das Plugin mit dem echten
Zustand der Wallbox.

**Haushaltsgeräte** haben einen eigenen Probebetrieb je Gerät: das Feld **Probebetrieb: Start
nur protokollieren** (Panel und Einrichtung, neben „Selbst starten“). Ist der automatische
Start an, gilt er und das Gerät startet wirklich. Ist er aus und der Probebetrieb an, wird der
Lauf genau wie ein automatischer geplant und geprüft (EOS-Plan, Importgrenze, Freigabe und
Bereitschaft; fehlt etwas, erscheint derselbe Hinweis wie sonst), aber zum Startzeitpunkt wird
der Start nur festgehalten: Entität, Programm und Zeit. Es wird nichts gesendet, ein
Einschalter wird nicht geschaltet, EOS bekommt keinen Startzeitpunkt gemeldet, und im Protokoll
steht einmal `Appliance start recorded in shadow mode`. Der Lauf gilt danach als erledigt und
wird nicht wiederholt; ein tägliches Gerät geht mit seinem nächsten Zeitfenster weiter. Das
Panel zeigt auf der Gerätekarte den letzten festgehaltenen Start („Probebetrieb: Start 02:00
protokolliert“), die Diagnose die Liste unter `appliances` ohne Entitätsnamen. Die Liste liegt
nur im Arbeitsspeicher. Ist ein Gerät nur ausgeschaltet, zählt es im Probebetrieb als startbereit;
der echte Start würde es zuerst einschalten.

**Speicherung:** Der Probebetrieb steht getrennt in
`.storage/eos_energiezentrale/<config-entry-id>/control_shadow.json`. In
`control_scope.json` steht ein Bereich im Probebetrieb als `false`, in `control.json`
zählt er nicht als freigegeben; eine ältere Version übernimmt daher nach einem Downgrade
nie ein Gerät. Ein und Probebetrieb schließen sich aus; steht ein Bereich in beiden
Dateien, gilt Ein. Eine fehlende oder unlesbare Datei bedeutet Probebetrieb aus (bei
Beschädigung mit Warnung im Log).

**Umstieg:** Die andere Steuerung läuft während des Probebetriebs weiter und bleibt allein
zuständig. Passt der Vergleich, die andere Steuerung für diesen Bereich abschalten und
den Bereich bewusst auf **Ein** stellen (Panel oder Schalter); beide Steuerungen
gleichzeitig würden gegeneinander arbeiten. Zurück geht es jederzeit mit **Aus**.

## Steuerfreigabe über Neustarts erhalten

Im Panel steht der Steuerzustand auf jeder Seite im Statusband oben, zusammen
mit Ursache, Folge und der passenden Aktion **Steuerung übernehmen** oder
**Steuerung zurückgeben**. Beide Aktionen werden direkt im Band bestätigt; die
Bestätigung nennt, was mit Speicher und Wallbox geschieht. Offene Hinweise stehen
im Reiter **Check** (einige unten auf der Seite, alle unter **Alle Meldungen**) als eigene Karten,
nach Schwere sortiert, mit derselben
Kennung wie im Integrationslog (zum Beispiel `system/eos` oder `vehicle/2/goal`)
und dem Zeitpunkt seit dem der Hinweis besteht. In den letzten 24 Stunden behobene
Hinweise bleiben dort kurz sichtbar. Fehler, die nur im Browser auftreten (etwa
eine unterbrochene Verbindung), werden als „nur in diesem Browser“ markiert und
nicht an das Backend gemeldet.

Die Steuerfreigabe wird beim bewussten Ein- und Ausschalten dauerhaft in
`.storage/eos_energiezentrale/<config-entry-id>/control_scope.json` (getrennt je
Bereich) gespeichert. Zusätzlich bleibt `control.json` im bisherigen Format erhalten:
Sie ist nur eingeschaltet, wenn alle steuerbaren Bereiche freigegeben sind. Eine ältere
Version übernimmt nach einem Downgrade daher nie mehr Geräte als hier freigegeben;
eine dort später geänderte Freigabe gilt nach dem nächsten Update für alle Bereiche.
Bestehende Installationen übernehmen die bisherige Freigabe für alle steuerbaren Bereiche.
Beim normalen Herunterfahren oder Neuladen werden die Geräte freigegeben, ohne
diese gespeicherte Einstellung auf aus zu setzen.

Nach einem Neustart bleibt ein zuvor aktivierter Schalter eingeschaltet. Die
Anzeige **Aktiv · warte auf Messwerte und Plan** bedeutet, dass die Freigabe
gespeichert ist, die Integration aber noch auf gültige Eingangsdaten und einen
aktuellen EOS-Speicherplan wartet. Anschließend setzt sie die Regelung selbstständig fort.
Den EOS-Speicherplan braucht nur die Speichersteuerung; die Wallbox wird nur geprüft,
wenn die E-Auto-Ladesteuerung freigegeben ist.
Nach einem unsauberen Ende können Geräte noch die letzten Vorgaben halten. Sind
Speicher und Wallbox bereits lesbar, fehlen aber EOS-Plan oder Messwerte, werden
sie während des Wartens freigegeben und die Wallbox pausiert. Ist nur der Speicher
lesbar, wird er allein freigegeben und die Wallbox folgt, sobald sie lesbar ist.
Bei mehreren Fahrzeugen gibt ein noch wartendes Fahrzeug nur seine eigene Wallbox
frei. Fehlgeschlagene Freigaben bleiben sichtbar und werden erneut versucht. Ein
Ausschalten vor dem Wiederanlauf versucht die Freigabe sofort und wiederholt sie
in jedem Zyklus, bis die Geräte sie bestätigen.

Ein bewusst ausgeschalteter Schalter bleibt aus. Ein Regelfehler deaktiviert die
Steuerung ebenfalls dauerhaft; zur Wiederaufnahme muss sie ausdrücklich aktiviert
werden. Ausgenommen ist ein bloßer Verbindungsausfall: Ist ein Gerät nicht
erreichbar (Zeitüberschreitung, abgewiesene oder abgebrochene Verbindung, oder ein
Modbus-Gateway wie der Victron GX meldet sein Zielgerät als nicht erreichbar, oder ein
ausgelasteter Sungrow WiNet-S lehnt anhaltend alles ab oder antwortet nur mit Nullen), gibt die
Energiezentrale die Geräte so weit wie möglich frei und pausiert die Steuerung
(Hinweis `control_resume`). Jede Minute übernimmt sie die zuvor gesteuerten Bereiche
wieder, und wie nach einem manuellen Einschalten erst mit gültigen Messwerten und
EOS-Plan. Hält der Ausfall länger als 30 Minuten an, schaltet sie die Steuerung wie
bei jedem anderen Regelfehler dauerhaft aus. Antwortet ein Gerät dagegen mit einer
Ablehnung oder einer falschen Bestätigung, bleibt es beim sofortigen Ausschalten.
Bietet ein Victron GX keine ESS-Regelung an, etwa kurz nach seinem Neustart, pausiert die
Steuerung ebenso, mit eigenem Hinweistext.
Ein manuelles Ein- oder Ausschalten beendet die automatische Wiederaufnahme.

Meldet der Speicher (etwa ein Victron GX) den Netzstatus selbst, pausiert ein einzelner
fehlgeschlagener Abruf die Steuerung nicht mehr sofort als möglichen Notstrom: Der
zuletzt bestätigte Netzbetrieb gilt bis zu 60 Sekunden weiter. Meldet das Gerät
Notstrom oder einen anderen ausdrücklichen Status, oder ist es länger nicht lesbar,
pausiert die Steuerung wie bisher. Eine bereits laufende Pause endet weiterhin nur
mit einer frischen Meldung des Netzbetriebs. Fehler beim Speichern werden angezeigt. Schnellladen bleibt nach einem
Neustart aus, die übrigen alltäglichen Einstellungen bleiben erhalten.

Beim ersten Update auf diese Funktion die Steuerung einmal aktivieren, damit die
bisher nur im Arbeitsspeicher gehaltene Freigabe dauerhaft gespeichert wird.
