<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/akkudoktor-logo-dark.png">
  <img src="docs/images/akkudoktor-logo.png" width="320" alt="Der Akku Doktor – DIY batteries, PV and EV">
</picture></p>

# EOS Energiezentrale

**English** · [Deutsch](README.de.md)

**A Home Assistant integration that runs your home battery, EV charging and household appliances
according to the plan of [Akkudoktor EOS](https://github.com/Akkudoktor-EOS/EOS),** and shows where
your energy comes from, where it goes and what it costs. EOS plans from your PV forecast, consumption
and electricity price; the Energiezentrale carries the plan out on your devices.

**Your battery and wallbox are not controlled until you turn control on.** After the setup you only see
measurements and the plan. The one exception is household appliances: if you allow automatic start for an
appliance after the setup (off by default), it starts as planned
[regardless of battery and wallbox control](docs/en/devices.md#adding-and-scheduling-household-appliances).

![Overview with energy flow, EOS plan and today's figures](docs/screenshots/overview.jpg)

*Synthetic example data, shown in German. The panel is available in English, German and Spanish and
follows your Home Assistant language.*

## Install

You need:

- Home Assistant **2026.12.2 or newer** (the Marketplace is built in, HACS is not needed)
- a running **EOS server** that Home Assistant can reach ([EOS guides](https://eos.akkudoktor.net/anleitungen.html), in German)
- a GitHub account: Home Assistant asks for it when you add a repository that is not in the Marketplace catalog

**1. Download the integration.** Open the repository in your Marketplace, confirm that you want to add
it, and download it.

[![Open the repository in the Marketplace of your Home Assistant.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Akkudoktor-EOS&repository=EOS-Energiezentrale&category=integration)

The first time, Home Assistant shows a risk notice and then asks you to connect GitHub with a code.
**After connecting, click the button again.**

**2. Restart Home Assistant.**

**3. Add the integration.** This button works only after the restart.

[![Add the integration to your Home Assistant.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=eos_energiezentrale)

**4. Follow the setup.** It asks for the EOS address, your home, solar system, devices and electricity
price, shows a summary before it writes anything to EOS, and ends with a first plan. That plan can take
up to three minutes on a new EOS server.

If EOS is already supplied and planned independently, choose **EOS is fed and planned from outside**
on the connection page instead. The integration connects without changing EOS or starting a plan;
add devices for monitoring afterward.

<details>
<summary>The buttons do not work?</summary>

- In Home Assistant, open **Settings → Marketplace**, add
  `https://github.com/Akkudoktor-EOS/EOS-Energiezentrale` by link and download the integration.
- Restart, then add **EOS Energiezentrale** under **Settings → Devices & services → Add integration**.
- To install without the Marketplace, see [manual installation](docs/en/setup.md#installation).

</details>

## First steps

1. Open **EOS Energiezentrale** in the sidebar and check that the measurements are right.
2. Optional, if your device supports it: choose **Shadow mode** for the battery or EV charging under
   **Settings → System → Device control** in the panel. It calculates and records every command but sends
   none, so you can compare it with your current control. It is not available for devices connected
   directly, such as Fronius GEN24, Victron GX and NRGkick; the go-e Charger supports it.
   [More about shadow mode](docs/en/control.md#shadow-mode-calculate-without-writing)
3. Select **Take control** when you are satisfied. You can hand control back at any time.

## Supported devices

| Status | Devices |
|---|---|
| Confirmed on real hardware | Fronius GEN24 (Modbus TCP), Victron GX (Modbus TCP), Deye with SolarAssistant, NRGkick Gen2, go-e Charger |
| In field testing | Huawei SUN2000 with LUNA2000 |
| Short hardware test only | SMA Smart Energy (Modbus TCP), Sungrow hybrid inverters (Modbus TCP), SolarEdge through Home Assistant |
| Not yet confirmed on real hardware | Deye SUN-12K (Modbus gateway), Sunsynk and Sol-Ark with SolarAssistant, Victron through Home Assistant, OCPP 1.6J wallboxes, switchable sockets |

Other batteries, inverters and wallboxes can be connected through their Home Assistant entities.
[Details and test status of every plugin](docs/PLUGINS.md#teststand-der-plugins) (German)

## Documentation

| Topic | Page |
|---|---|
| Installation, guided setup, sensors | [Setup](docs/en/setup.md) |
| Configuring EOS from the panel | [EOS setup wizard](docs/en/eos-setup.md) |
| Batteries, inverters, wallboxes, vehicles, appliances | [Devices](docs/en/devices.md) |
| Control, shadow mode, limits | [Control](docs/en/control.md) |
| Consumption, costs, savings | [Costs](docs/en/costs.md) |
| The panel, the system check and the Home Assistant entities | [Panel](docs/en/panel.md) |
| Wrong or missing values, error messages | [Troubleshooting](docs/en/troubleshooting.md) |
| Supported EOS versions | [EOS compatibility](docs/EOS_COMPATIBILITY.md) (German) |

Most other reference pages in `docs/`, such as the plugin page, are still in German.

## Help and contributing

- Questions: [Akkudoktor forum](https://akkudoktor.net/c/akkudoktor-eos/fragen-und-hilfe/85)
- Bugs and feature requests: [issue tracker](https://github.com/Akkudoktor-EOS/EOS-Energiezentrale/issues)
- Security issues: [report them privately](SECURITY.md)
- Development: [contributing guide](CONTRIBUTING.md) · [changelog](CHANGELOG.md)

[Apache License 2.0](LICENSE), see also [NOTICE](NOTICE).
