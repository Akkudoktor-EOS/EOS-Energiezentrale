# EOS Energiezentrale – logo

The Energiezentrale is an Akkudoktor EOS project and uses its logo with the consent of
Andreas Schmitz (Der Akku Doktor). The source is the EOS repository
[Akkudoktor-EOS/EOS](https://github.com/Akkudoktor-EOS/EOS):

- Wordmark “Der Akku Doktor – DIY Akkus & PV & EV”: `docs/_static/logo.png` and
  `logo_dark.png` (400 × 98 pixels), here as `docs/images/akkudoktor-logo.png` and
  `docs/images/akkudoktor-logo-dark.png`. Both READMEs show the light or the dark variant,
  depending on the color scheme.
- Mark (two arrows): `src/akkudoktoreos/server/dash/assets/favicon/android-chrome-512x512.png`.

The Apache 2.0 license of the EOS repository does not grant any trademark rights. The brand
is used in this repository on the basis of the trademark owner's consent, not of the license;
forks need their own consent to use the brand.

## Mark in the panel

- Master: `custom_components/eos_energiezentrale/panel/web/logo.svg`
- Dark green: `#2B8A3C`
- Light green: `#00E83C`

The SVG is a vectorized version of the official 512-pixel mark without embedded fonts, raster
images or external resources; shape and colors match the original. It stays readable on light
and dark surfaces and is reused in the panel through the symbol `logo.svg#mark`: as the browser
icon, in the header next to the translatable wordmark and in the center of the energy flow.
Clicking the center still opens the combined energy overview. The logo is one of the versioned
UI files, so logo updates do not leave a separate browser cache behind.

## Home Assistant: Devices & services

The integration also ships its mark in `custom_components/eos_energiezentrale/brand/`:

- `icon.png` and `icon@2x.png`: 256 × 256 and 512 × 512 pixels with a transparent background,
  rendered from the SVG master.

The two-color mark is readable on light and dark surfaces, so separate `dark_icon` variants are
not needed; Home Assistant then uses `icon.png`. Home Assistant has supported these local brand
files since version 2026.3 and also uses the icon as the logo if there is no separate wordmark.
No additional manifest entry and no download from an external image service is needed. For a
manual installation, copy the whole integration folder including `brand`, restart Home Assistant
and reload the page.

Requirements: https://contributors.home-assistant.io/core/integrations/brands/

## Sidebar icon

`panel/web/icons.js` registers `eos-energy:logo` through Home Assistant's custom icon interface.
The path is the single-color silhouette of the mark from the SVG master (outer contour and inner
area with opposite winding directions); Home Assistant colors it to match the sidebar theme.
The module is loaded globally and with the same build version as the panel, so the icon is
available even before the panel is opened for the first time. After the installation, restart
Home Assistant and reload the entire Home Assistant frontend. No additional Lovelace resource is
required.
