<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/akkudoktor-logo-dark.png">
  <img src="docs/images/akkudoktor-logo.png" width="320" alt="Der Akku Doktor – DIY Akkus &amp; PV &amp; EV">
</picture></p>

# EOS Energiezentrale

[English](README.md) · **Deutsch**

**Eine Home-Assistant-Integration, die Hausspeicher, E-Auto-Laden und Haushaltsgeräte nach dem Plan von
[Akkudoktor EOS](https://github.com/Akkudoktor-EOS/EOS) steuert** und zeigt, woher dein Strom kommt,
wohin er fließt und was er kostet. EOS plant nach PV-Prognose, Verbrauch und Strompreis; die
Energiezentrale setzt den Plan an deinen Geräten um.

**Speicher und Wallbox werden erst gesteuert, wenn du die Steuerung einschaltest.** Nach der Einrichtung
siehst du nur Messwerte und den Plan. Einzige Ausnahme sind Haushaltsgeräte: Erlaubst du einem Gerät nach
der Einrichtung den automatischen Start (anfangs aus), startet es nach Plan,
[unabhängig von der Steuerung von Speicher und Wallbox](docs/de/devices.md#haushaltsgeräte-anlegen-und-einplanen).

![Übersicht mit Energiefluss, EOS-Plan und Tageswerten](docs/screenshots/overview.jpg)

*Synthetische Beispieldaten. Das Panel gibt es auf Deutsch, Englisch und Spanisch; es folgt der Sprache
von Home Assistant.*

## Installation

Du brauchst:

- Home Assistant **2026.12.2 oder neuer** (der Marketplace ist eingebaut, HACS ist nicht nötig)
- einen laufenden **EOS-Server**, den Home Assistant erreicht ([EOS-Anleitungen](https://eos.akkudoktor.net/anleitungen.html))
- ein GitHub-Konto: Home Assistant fragt danach, wenn du ein Repository hinzufügst, das nicht im Katalog des Marketplace steht

**1. Integration herunterladen.** Öffne das Repository in deinem Marketplace, bestätige das Hinzufügen
und lade die Integration herunter.

[![Repository im Marketplace deines Home Assistant öffnen.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Akkudoktor-EOS&repository=EOS-Energiezentrale&category=integration)

Beim ersten Mal zeigt Home Assistant einen Risikohinweis und bittet dich dann, GitHub über einen Code zu
verbinden. **Klicke danach noch einmal auf den Knopf.**

**2. Home Assistant neu starten.**

**3. Integration hinzufügen.** Dieser Knopf funktioniert erst nach dem Neustart.

[![Integration zu deinem Home Assistant hinzufügen.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=eos_energiezentrale)

**4. Der Einrichtung folgen.** Sie fragt nach der EOS-Adresse, deinem Zuhause, Solaranlage, Geräten und
Strompreis, zeigt eine Zusammenfassung, bevor sie etwas in EOS einträgt, und endet mit einem ersten Plan.
Auf einem neuen EOS-Server kann er bis zu drei Minuten dauern.

Wird EOS bereits unabhängig versorgt und geplant, wähle auf der Verbindungsseite stattdessen
**EOS wird von außen versorgt und geplant**. Die Integration verbindet sich, ohne EOS zu ändern
oder eine Planung zu starten; Geräte für die Anzeige kannst du danach hinzufügen.

<details>
<summary>Die Knöpfe funktionieren nicht?</summary>

- In Home Assistant **Einstellungen → Marketplace** öffnen,
  `https://github.com/Akkudoktor-EOS/EOS-Energiezentrale` über den Link hinzufügen und die Integration
  herunterladen.
- Neu starten, dann **EOS Energiezentrale** unter **Einstellungen → Geräte & Dienste → Integration
  hinzufügen** auswählen.
- Ohne Marketplace: siehe [Installation von Hand](docs/de/setup.md#installation).

</details>

## Erste Schritte

1. **EOS Energiezentrale** in der Seitenleiste öffnen und prüfen, ob die Messwerte stimmen.
2. Optional, wenn dein Gerät ihn unterstützt: im Panel unter **Einstellungen → System → Gerätesteuerung**
   für Speicher oder E-Auto-Laden den **Probebetrieb** wählen. Er berechnet und protokolliert jeden
   Befehl, sendet aber keinen. So kannst du ihn mit deiner bisherigen Steuerung vergleichen. Für direkt
   angebundene Geräte wie Fronius GEN24, Victron GX und NRGkick gibt es ihn nicht; der go-e Charger
   unterstützt ihn. [Mehr zum Probebetrieb](docs/de/control.md#probebetrieb-mitrechnen-ohne-zu-schreiben)
3. **Steuerung übernehmen** wählen, wenn alles passt. Du kannst die Steuerung jederzeit zurückgeben.

## Unterstützte Geräte

| Stand | Geräte |
|---|---|
| An echter Hardware bestätigt | Fronius GEN24 (Modbus TCP), Victron GX (Modbus TCP), Deye mit SolarAssistant, NRGkick Gen2, go-e Charger |
| Im Praxistest | Huawei SUN2000 mit LUNA2000 |
| Nur kurzer Hardwaretest | SMA Smart Energy (Modbus TCP), Sungrow-Hybridwechselrichter (Modbus TCP), SolarEdge über Home Assistant |
| Noch nicht an echter Hardware bestätigt | Deye SUN-12K (Modbus-Gateway), Sunsynk und Sol-Ark mit SolarAssistant, Victron über Home Assistant, Wallboxen mit OCPP 1.6J, schaltbare Steckdosen |

Andere Speicher, Wechselrichter und Wallboxen lassen sich über ihre Home-Assistant-Entitäten anbinden.
[Details und Teststand aller Plugins](docs/PLUGINS.md#teststand-der-plugins)

## Dokumentation

| Thema | Seite |
|---|---|
| Installation, geführte Einrichtung, Sensoren | [Installation und Einrichtung](docs/de/setup.md) |
| EOS vom Panel aus konfigurieren | [EOS-Einrichtungsassistent](docs/de/eos-setup.md) |
| Speicher, Wechselrichter, Wallboxen, Fahrzeuge, Haushaltsgeräte | [Geräte](docs/de/devices.md) |
| Steuerung, Probebetrieb, Grenzen | [Steuerung](docs/de/control.md) |
| Verbrauch, Kosten, Ersparnis | [Verbrauch und Kosten](docs/de/costs.md) |
| Das Panel, der Anlagen-Check und die Entitäten in Home Assistant | [Oberfläche](docs/de/panel.md) |
| Falsche oder fehlende Werte, Fehlermeldungen | [Fehler beheben](docs/de/troubleshooting.md) |
| Unterstützte EOS-Versionen | [EOS-Versionen](docs/EOS_COMPATIBILITY.md) |

## Hilfe und Mitarbeit

- Fragen: [Akkudoktor-Forum](https://akkudoktor.net/c/akkudoktor-eos/fragen-und-hilfe/85)
- Fehler und Wünsche: [Issues](https://github.com/Akkudoktor-EOS/EOS-Energiezentrale/issues)
- Sicherheitslücken: [vertraulich melden](SECURITY.md)
- Entwicklung: [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)

[Apache License 2.0](LICENSE), siehe auch [NOTICE](NOTICE).
