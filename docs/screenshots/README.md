# UI-Screenshots

Browseraufnahmen des integrierten Panels im dunklen Farbschema mit deutschem
Sprachpaket, ohne Browser- oder Home-Assistant-Seitenleiste. Die Desktop-Ansichten
sind 1210 Pixel breit, `mobile.jpg` 390 × 844 und `wizard-mobile.jpg` 375 Pixel breit.
Es werden keine echten Messwerte, Serveradressen, Standortkoordinaten oder
Zugangsdaten gezeigt.

Alle Aufnahmen zeigen **synthetische, aber realistische Daten** eines Modellhaushalts.
Berechnet, bewertet und dargestellt werden sie vom echten Backend der Integration:
Die Werte sind nicht nachbearbeitet.

- `overview.jpg`: Desktop-Übersicht mit Statusband, Kennzahlen, Energiefluss, EOS-Plan,
  nächsten Ereignissen und Heute-Kacheln.
- `mobile.jpg`: oberer Bereich der Übersicht einschließlich der unteren Navigationsleiste.
- `battery.jpg`: Hausspeicher mit EOS-Modi, Lade-/Entladeleistung, SoC und Strompreis.
- `vehicle.jpg`: Auto-Ansicht mit Ladezustand, Ladeschaltern, EOS-Ladeplan, Ladeziel
  sowie Lademodi, Wallbox-Leistung, SoC und Strompreis.
- `pv.jpg`: PV & Wetter mit stündlicher Prognose, Tageskarten und Planfolgen.
- `usage.jpg`: Monatsauswertung Hausverbrauch mit Durchschnittspreis und Speicherherkunft.
- `costs.jpg`: Gesamtbilanz des Monats mit Grundgebühr, Kosten nach Herkunft und Ersparnis.
- `settings.jpg`: Tarifliste mit Monats- und Tagesgebühr sowie festem Arbeitspreis.
- `wizard.jpg`, `wizard-mobile.jpg`: EOS-Einrichtungsassistent, Standortschritt.

## Entstehung

`tools/screenshots/` erzeugt alle Aufnahmen reproduzierbar:

- `model.py`: deterministischer Modellhaushalt (siehe unten).
- `fake_eos.py`: lokaler Ersatz der EOS-REST-API auf `127.0.0.1`. Er liefert Plan,
  Optimierungsergebnis (Format von EOS 0.4), Preis- und Einspeisereihen aus dem Modell
  und übernimmt Konfigurationsänderungen wie Ladeziele im Speicher.
- `harness.py`: startet einen Home-Assistant-Kern mit dem echten Koordinator und
  Controller der Integration. Speicher- und Wallbox-Entitäten folgen den Befehlen des
  Controllers; ein Wetter-Entity liefert die stündliche Prognose. Die Uhr steht auf dem
  Aufnahmezeitpunkt (freezegun). Die Buchhaltung ab 1. März wird aus dem Modell gebucht,
  die letzten 24 Stunden laufen in Zweiminutenzyklen durch die echte Regelung.
  Danach stellt ein lokaler Webserver das Panel mit seiner `panel.js`-Brücke bereit;
  Anfragen laufen durch den echten Websocket-Handler mit Administratorprüfung.
- `capture.mjs`: nimmt die Ansichten mit Headless-Chrome über das DevTools-Protokoll
  auf; Browseruhr, Zeitzone Europe/Berlin und Sprache de-DE folgen dem Harness.

```sh
python -m pip install freezegun==1.5.5   # nur für die Aufnahmen, nicht in den Requirements
cd frontend && npm ci && npm run build && cd ..
python tools/screenshots/harness.py --port 8765   # bis "READY" (einige Minuten)
node tools/screenshots/capture.mjs --chrome "<Pfad zu chrome>"
```

Der Assistent gibt für seine Aufnahmen die Steuerung zurück; `wizard` und
`wizard-mobile` daher zuletzt aufnehmen. Einzelne Ansichten mit `--only name,…`.

Bei Änderungen am Layout oder an sichtbaren Funktionen die betroffenen Aufnahmen
neu erzeugen. Dunkles Farbschema, deutsche Sprache und die Aufnahme ohne Browser-
oder Home-Assistant-Seitenleiste beibehalten. Keine echten Anlagendaten verwenden.

## Modellhaushalt und Plausibilität

Einfamilienhaus in Mitteldeutschland im Frühjahr, Aufnahmezeitpunkt Donnerstag,
23. April 2026, 12:40 Uhr Europe/Berlin (Homeoffice-Tag, sonnig):

- PV 9,9 kWp, Wechselrichter 10 kW; Erzeugung aus Sonnenstand, Bewölkung des Tages
  und durchziehenden Wolken. Die Prognose enthält keine Wolkenschwankung.
- Hausspeicher 10,24 kWh, 5 kW, 95 % Lade- und Entladewirkungsgrad, 10–100 % SoC.
- Luft-Wasser-Wärmepumpe: modulierende Heizung abhängig von der Außentemperatur mit
  Nachtabsenkung und Takten bei Teillast, Warmwasser um 13 Uhr.
- Haushalt mit Grundlast, Kühlschrank, Kochen, Abendlicht sowie Wasch- und
  Spülmaschine an zufälligen, aber festen Tagen.
- E-Auto 64 kWh, 90 % Ladewirkungsgrad, 11-kW-Wallbox mit Phasenumschaltung; an
  Arbeitstagen tagsüber unterwegs, Fahrverbrauch 7–15 kWh pro Tag. Ladeziel Mo–Fr
  07:15 Uhr auf 50 % (Netzladen nachts bei Bedarf), PV-Überschussladen bis 80 %.
- Dynamischer Tarif: stündlicher Börsenpreis mit Morgen- und Abendspitze und
  Mittagssenke, brutto mit Umlagen, Netzentgelten und 19 % MwSt. (etwa 19–44 ct/kWh);
  Einspeisevergütung 7,94 ct/kWh. Grundgebühr 13,90 € pro Monat, ab April 0,49 € pro
  Tag; der Festpreistarif ab Juni liegt nach dem Aufnahmezeitpunkt.

Wetter, Tagesabläufe und Fahrten entstehen je Kalendertag aus einem festen Startwert;
jeder Lauf erzeugt dieselben Werte. In jedem Zweiminutenschritt gilt die AC-Bilanz

```text
PV + Netzbezug + Akkuentladung
  = Haus + Wärmepumpe + Auto + Akkuladung + Einspeisung
```

Der SoC folgt der gespeicherten Energie einschließlich Lade- und Entladeverlusten.
In den letzten 24 Stunden entscheidet die echte Regelung über Speichermodus,
Ladestrom und Phasen; das Modell setzt diese Befehle physikalisch um. Kosten,
Ersparnis, Herkunft des Speicherstroms und Prognosen berechnet das Backend.

`tests/tooling/test_screenshot_model.py` prüft Leistungsbilanz, SoC-Grenzen und
-Verlauf, Gerätegrenzen, Reproduzierbarkeit, das Antwortformat des EOS-Ersatzes und
das Erreichen des Ladeziels vor der Abfahrt:

```sh
python -m pytest -q --no-cov tests/tooling/test_screenshot_model.py
```
