# EOS Energiezentrale – Logo

Die Energiezentrale ist ein Projekt von Akkudoktor EOS und verwendet dessen Logo
mit Zustimmung von Andreas Schmitz (Der Akku Doktor). Die Quelle ist das
EOS-Repository [Akkudoktor-EOS/EOS](https://github.com/Akkudoktor-EOS/EOS):

- Wortmarke „Der Akku Doktor – DIY Akkus & PV & EV“: `docs/_static/logo.png` und
  `logo_dark.png` (400 × 98 Pixel), hier als `docs/images/akkudoktor-logo.png` und
  `docs/images/akkudoktor-logo-dark.png`. Beide READMEs zeigen je nach Farbschema die
  helle oder die dunkle Variante.
- Zeichen (zwei Pfeile): `src/akkudoktoreos/server/dash/assets/favicon/android-chrome-512x512.png`.

Die Apache-2.0-Lizenz des EOS-Repositorys gewährt keine Markenrechte. Die Nutzung
der Marke in diesem Repository beruht auf der Zustimmung des Markeninhabers, nicht
auf der Lizenz; Forks benötigen für die Marke eine eigene Zustimmung.

## Zeichen im Panel

- Master: `custom_components/eos_energiezentrale/panel/web/logo.svg`
- Dunkelgrün: `#2B8A3C`
- Hellgrün: `#00E83C`

Das SVG ist eine Vektorisierung des offiziellen 512-Pixel-Zeichens ohne eingebundene
Schriftarten, Rasterbilder oder externe Ressourcen; Form und Farben entsprechen dem
Original. Es bleibt auf hellen und dunklen Flächen lesbar und wird im Panel über das
Symbol `logo.svg#mark` wiederverwendet: als Browser-Symbol, im Kopfbereich neben der
übersetzbaren Wortmarke und in der Mitte des Energieflusses. Der Klick auf die Mitte
öffnet weiterhin die gemeinsame Energieübersicht. Das Logo ist Bestandteil der
versionierten UI-Dateien, damit Logo-Updates keinen separaten Browser-Cache
zurücklassen.

## Home Assistant: Geräte & Dienste

Die Integration liefert ihr Zeichen zusätzlich unter
`custom_components/eos_energiezentrale/brand/` aus:

- `icon.png` und `icon@2x.png`: 256 × 256 und 512 × 512 Pixel mit transparentem
  Hintergrund, gerendert aus dem SVG-Master.

Das zweifarbige Zeichen ist auf hellen und dunklen Oberflächen lesbar; eigene
`dark_icon`-Varianten sind daher nicht nötig, Home Assistant verwendet dann `icon.png`.
Home Assistant unterstützt diese lokalen Brand-Dateien seit Version 2026.3 und
verwendet das Icon auch als Logo, wenn keine separate Wortmarke vorhanden ist.
Es ist kein zusätzlicher Manifest-Eintrag und kein Download von einem externen
Bilddienst nötig. Bei manueller Installation den gesamten Integrationsordner
einschließlich `brand` kopieren, Home Assistant neu starten und die Seite neu laden.

Vorgaben: https://contributors.home-assistant.io/core/integrations/brands/


## Seitenleisten-Symbol

`panel/web/icons.js` registriert `eos-energy:logo` über Home Assistants
Custom-Icon-Schnittstelle. Der Pfad ist die einfarbige Silhouette des Zeichens aus
dem SVG-Master (Außenkontur und Innenfläche mit gegenläufiger Umlaufrichtung);
Home Assistant färbt sie entsprechend dem Seitenleisten-Theme ein.
Das Modul wird global und mit derselben Build-Version wie das Panel geladen,
damit das Symbol auch vor dem ersten Öffnen des Panels verfügbar ist.
Nach der Installation Home Assistant neu starten und das gesamte HA-Frontend
neu laden. Eine zusätzliche Lovelace-Ressource ist nicht erforderlich.
