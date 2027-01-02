# Installation and setup

Installation, guided first setup, source sensors and InfluxDB.

[Home](../../README.md) · Installation and setup · [Devices](devices.md) · [Control](control.md) · [Consumption and costs](costs.md) · [Panel](panel.md) · [Check measurements and fix problems](troubleshooting.md)

Reference pages directly under `docs/`, such as the plugin page, are still in German.

## Installation

For configuring EOS afterwards, **Settings → EOS setup wizard** in the panel guides you through location
(optionally from your smartphone), PV areas, device profiles, tariffs, consumption and planning. It shows
a preview and stores the confirmed changes permanently in EOS. Add new hardware in the Home Assistant
configuration of the integration first. [Guide and requirements](eos-setup.md).

You need Home Assistant **2026.12.2 or newer** and an EOS server it can reach. Older versions load the
JSON library `orjson` 3.13.0, which has known security vulnerabilities; from 2026.12.2 Home Assistant uses
`meteorjson` instead. The integration is installed through the Marketplace, which has been built into Home
Assistant since 2026.11; HACS is no longer needed.

1. Open **Settings → Marketplace**. On the first visit Home Assistant shows a risk notice: tick
   **I understand the risks and agree**, then select **Continue**. Choose **Add from link** at the top right.
2. Enter `https://github.com/Akkudoktor-EOS/EOS-Energiezentrale`, select **Add** and install EOS
   Energiezentrale. Adding a repository from a link needs a GitHub connection: Home Assistant shows a code
   that you enter on GitHub, so you need a GitHub account. Installing from the Marketplace catalog works
   without GitHub.
3. Restart Home Assistant.
4. Go to Settings → Devices & services → Add integration → **EOS Energiezentrale**.
5. The setup asks for the EOS address, home and annual consumption, solar system, devices (batteries,
   inverters, vehicles), electricity price and feed-in payment. A summary shows what will change in EOS
   before anything is written. EOS then plans once; the first plan of a freshly installed EOS takes up to
   three minutes because it loads price and weather data first. The measurements of the house (grid
   connection power, house consumption, PV power) follow later under **Configure → House measurements**;
   without them EOS uses the annual consumption.
6. Open the **EOS Energiezentrale** panel in the sidebar. Check the measurements in read-only mode first.
   Only then switch control on: **Take control** in the status bar for all controllable areas, or
   **Settings → System → Device control** for storage control or vehicle charging control alone.

Alternatively, copy `custom_components/eos_energiezentrale` from a release tag to
`/config/custom_components/eos_energiezentrale` and restart HA. Releases contain the built panel bundle
`panel/web/vue/eos-vue.js`. From a source branch, build the frontend first (Node.js 24):

```sh
cd frontend
npm ci
npm run build
```

The build writes the bundle to `custom_components/eos_energiezentrale/panel/web/vue/`; then copy the whole
folder `custom_components/eos_energiezentrale`. This does not require a listing in the Marketplace catalog.

For release candidates and development builds, enable **Include pre-releases** in the menu of the
integration's Marketplace page; the release title names the branch.

## Configuration

Set up the Energiezentrale under **Settings → Devices & services → Add integration → EOS
Energiezentrale**. The guided first setup ends with a plan from EOS. After that there are three places
for changes:

- **Devices** (batteries, PV inverters, vehicles, household appliances) on the page of the integration:
  **Add storage**, **Add PV inverter**, **Add vehicle**, **Add household appliance**. For each device,
  **Reconfigure** opens a menu "What do you want to change?" with the pages of the device (see
  [Devices page by page](#devices-page-by-page)); **Delete** removes it.
- **Options** (**Configure**): only settings of the whole system, one short step per topic: Connection,
  House measurements, Grid & limits, Control (expert), History (InfluxDB), Language & timeout (expert) and
  **Run the setup again**.
- Everyday settings in the panel.

### Guided first setup

The setup is made for people without prior knowledge: one topic per page, a sentence or two on what the
value is for and where to find it (electricity bill, data sheet, manufacturer's app), and only questions
that Home Assistant cannot answer itself. What can be derived is not asked; rarely changed values are
collapsed under **Advanced**. A flat without a solar system and with one socket for the dishwasher takes 8
pages; a house with a solar system, a detected battery and exchange prices takes 11.

EOS controls nothing after the setup: every battery and every wallbox is **shown only** at first ("EOS
plans but controls nothing yet"). They are only controlled
once control for them is turned on in the panel. A household appliance only starts by itself once you allow its
[automatic start](devices.md#adding-and-scheduling-household-appliances) after the setup.

| Page | Asks for | Notes |
|---|---|---|
| Connect to EOS | Address of EOS | The page says what EOS is. If Home Assistant has already found EOS on the network (see [Finding EOS automatically](#finding-eos-automatically)), its address is filled in. Otherwise the setup looks for EOS first as an add-on at its internal address (`http://ec9bffb2-eos:8503`, installed locally `http://local-eos:8503`), then at `http://eos:8503`, `http://homeassistant.local:8503` and `http://localhost:8503`, and only fills in an address where EOS answers; if it finds none, it points to the EOS installation guides. |
| House measurements | Solar power, grid power, house consumption | Only if the Energy dashboard names no power sensors and Home Assistant knows suitable measurements; otherwise the page is skipped. If the dashboard names several solar systems, the page asks for one sensor with their total power, even if one of them has no power sensor. Systems that consist only of imported statistics do not count. The other values of the dashboard are used without asking and named in the summary. Without measurements EOS uses the annual consumption. |
| Your home | Location, electricity consumption per year | Location prefilled from Home Assistant. |
| Your solar system | Size in kWp, direction, roof pitch, "another roof area" | No solar system: leave the field empty. There is then no PV forecast and no question about feed-in. "Yes" with 0 kWp does not exist. Areas that EOS already has keep all their details (losses, horizon, power limit); **Replace the areas entered so far** corrects an entry instead of adding another area. |
| Your devices | A list to tick | What Home Assistant already knows (see [Detected devices](#detected-devices)), with the name from Home Assistant and manufacturer and model in brackets, plus entries to **enter a battery, an electric car or a household appliance by hand**. If an electric car is already in the list (also as "electric car at the wallbox") or has been entered, the entry is called **Enter another electric car by hand**. Nothing ticked means no devices. |
| one page per ticked device | only what Home Assistant does not know | Battery: name, size, for a device with its own network address this address, "May EOS control the battery?" (default: show only). Electric car: name, battery size, state of charge, wallbox. Household appliance: type, name, switch. See [Devices page by page](#devices-page-by-page). |
| How do you pay for electricity? | Fixed price (with the price), exchange price, Tibber or fixed prices by time of day | See [Electricity price and feed-in](#electricity-price-and-feed-in). Price zone and VAT come from the country set in Home Assistant and are under **Advanced**. No price is prefilled. |
| A lower grid fee? | no / don't know, module 1, 2 or 3 | Only with a battery or an electric car (when run again also with a heat pump). See [§14a EnWG](#14a-enwg). |
| Feed-in | Fixed tariff, direct marketing, no payment | Only with a solar system. The fixed tariff is prefilled from the Energy dashboard if one is set there. |
| Measurements checked | – | Only if sensors for PV, grid or house consumption are set. The page comes last because the size of the system and the annual consumption are only known then. It says in one to three sentences what the check of the last days found, or that the check follows after 24 hours. It changes nothing and never blocks the setup. See [Checking the measurements](#checking-the-measurements). |
| Summary | – | Shows in full sentences what will be entered in EOS. |
| Result | – | The setup writes the settings to EOS through the [EOS setup wizard](eos-setup.md) and lets EOS plan once. For each device the page says whether it is in the plan or why not (for example "shown only" for an electric car without a wallbox), that the last button creates the entry, where to see the plan (sidebar, **EOS Energiezentrale**) and that nothing is switched yet. If EOS has no plan, it names the reason and offers **Try again**, **Change the answers** (home, solar system, add or remove devices, electricity price) and **Finish anyway**. |

**Run the setup again** (options) shows the same pages without the devices and says what currently applies.

The panel language (`auto`: language of Home Assistant) and the timeout for EOS (10 s) are only in the
options under **Language & timeout (expert)**.

#### Electricity price and feed-in

The setup writes the tariff to EOS through the [EOS setup wizard](eos-setup.md) (keys from `elecprice`,
`elecfee` and `feedintariff` of EOS):

| Choice | Asks for | In EOS |
|---|---|---|
| Fixed price | Price including all taxes and levies | `elecprice.provider: ElecPriceFixed`, one daily window; fees 0 |
| Dynamic price | Price zone, surcharge (grid fee, levies, margin), VAT | For DE-LU `ElecPriceResidualLoad` (price forecast for up to 5 days) if EOS knows it, otherwise `ElecPriceEnergyCharts`, each with `energycharts.bidding_zone`; an exchange price provider that EOS already has is kept. Surcharge and VAT in `elecfee.elecfeefixed.consumption_amt_kwh` / `consumption_percent_amt` |
| Tibber | Token (password field), home ID optional | `ElecPriceTibber` with `tibber.access_token`; fees 0 because Tibber's price includes taxes and grid fee. The token is only sent to EOS; Home Assistant does not store it and the log does not mention it. If EOS already has one, the field stays empty. |
| Time-of-use tariff, own time windows | Sections **Normal price**, **Cheap times** and **Expensive times**, each with a price and times as text, e.g. `0-6` or `10:00-14:00, 22-24` (an en dash also works, `24` is the end of the day, `22-6` runs over midnight; no overlaps, at most as many price changes as EOS accepts). An empty section is not used. Windows saved earlier appear as text when you open the page again; several cheap windows with different prices then show the price of the first | `ElecPriceFixed` with daily windows in `elecpricefixed.elecprice_marketprice_amt_kwh`; fees 0 |
| Time-of-use tariff, set up later | Example and normal price, cheap/expensive price optional | As above with example values: "cheap night (e.g. Go)" cheap from 0 to 5; "heat pump tariff with midday and night window (e.g. Heat)" cheap from 2 to 6 and 12 to 16, expensive from 17 to 21. Without your own prices: cheap is 10 ct/kWh below, expensive 10 ct/kWh above the normal price. The summary calls them example values; adjust them under **Options → Run the setup again**. They are not tariffs of a provider. |
| Fixed feed-in tariff | Payment in ct/kWh | `feedintariff.provider: FeedInTariffFixed`; `direct_marketing_enabled: false` |
| Direct marketing | Exchange price from Energy-Charts (with price zone) or SMARD, fee of the direct marketer | `FeedInTariffEnergyCharts` (`energycharts.bidding_zone`) or `FeedInTariffSMARD`, `direct_marketing_enabled: true`; the fee is deducted from the exchange price through `elecfee.elecfeefixed.feedin_amt_kwh`. EOS accepts no negative values, so a bonus cannot be entered. |
| No payment | – | `FeedInTariffFixed` with 0 |

With a fixed tariff and without payment, the setup sets the direct marketer's fee to 0 and turns direct
marketing off where EOS knows the switch. The entry remembers the answers about the tariff (without the
token) so that **Run the setup again** can show them; control does not read them and is not reloaded
because of them.

#### §14a EnWG

This is a German rule. It applies to a heat pump, wallbox or battery registered with the grid operator as
a controllable device under §14a EnWG:

| Choice | Effect in EOS |
|---|---|
| No / don't know | none |
| Module 1 (flat-rate credit) | none: the price per kWh stays the same. The system check then deducts the credit at every tariff. |
| Module 2 (own meter, reduced grid fee) | none. EOS currently knows one electricity price for the whole house and uses it for this device too; the choice is stored and the page says so. |
| Module 3 (time-dependent grid fee) | Standard, high and low tariff (ST, HT, NT, net from the grid operator's price sheet) in the sections **Standard tariff (ST)**, **Low tariff** and **High tariff**, NT and HT each with times as text as for the time-of-use tariff (e.g. high tariff `17-21`, low tariff `10-14`, otherwise standard). An empty section is not used; an error (format, overlap of NT and HT) is shown at the section with an example. The electricity price you entered already contains the ST grid fee; EOS only adds the difference (HT − ST or NT − ST). Fixed and time-of-use price: included in the price windows of `elecpricefixed` with 19 % VAT. Dynamic price: added to the surcharge as time windows in `elecfee.elecfeefixed.consumption_amt_kwh`, and EOS adds the VAT. Tibber: Tibber's price applies unchanged and the page says so. EOS accepts no values below 0; if a price would fall below, the page says so. **Set up later** changes nothing and reminds you in the summary. |

The EOS setup wizard accepts the time windows of the grid fees as the optional field `fee_zones`
(`{start, fee_ct}`); if EOS has such windows, the wizard returns them in the draft so that the panel leaves
them unchanged.

#### Detected devices

For the page **Your devices** the setup searches the device and entity registries of Home Assistant and
the Energy dashboard (battery, individual consumers) for what already exists (`flow/detect.py`, read only,
no network). Finds appear in the list to tick, with the name the device has in Home Assistant and
manufacturer and model in brackets; what was detected with certainty is preselected. Each ticked device
gets its own page, already filled in: plugin (the choice is skipped), name, measurements, and for an
electric car the wallbox it was found at, otherwise the only one found. Nothing ticked means none. On the
page of the integration, **Add storage**, **Add vehicle** and **Add household appliance** show the list for
choosing one device, with **Enter another one by hand**. A device whose entities are already used by a
device of this setup is no longer offered. The names that detection gives a device ("battery through Home
Assistant", "electric car at the wallbox", "battery packs (measurements only)") are in the user's language.

Detection goes by integration (table `INTEGRATIONS` in `flow/detect.py`), otherwise by name, model and
entities of a device. A battery in the Energy dashboard is not required; it only makes a battery through
Home Assistant certain.

- **Battery:** a battery state of charge in % with power sensors. If a battery integration shows one
  system as several devices (Victron: system, battery monitor, inverter), it is offered once.
- **Wallbox:** a device whose name or model says wallbox, EVSE, charging station or charge point, or one
  with a plug sensor, charging power and charging current in A. It is never a battery, even if it reports
  the state of charge of the car. If two integrations show the same wallbox (same address or serial number
  in the device identifier), it is offered once, with the device that fills more fields.
- **Electric car:** a state of charge with range or plug sensor. Without a vehicle integration, the car
  whose state of charge a wallbox reports is offered ("electric car at the wallbox") together with this
  wallbox; never preselected.
- **Household appliance:** a socket (Shelly, Tasmota, TP-Link, FRITZ!, ZHA; over MQTT, for example from
  Zigbee2MQTT, a device with its own switch) if its name states the type (washing machine, dishwasher …)
  or the Energy dashboard lists it as a consumer; a socket without such a name (a lamp, say) is not
  offered. What is switched is the switch of the socket, none of its settings (LED, button lock).
- **Energy manager** (one device with values for battery, wallbox or car and heating at once): at most as
  "battery through Home Assistant" with its state of charge, never preselected and without control fields.
- **Battery packs** (one BMS per pack): not at all next to a battery; alone as one entry "battery pack
  (measurements only)" with the state of charge of the first pack.
- Entities mirrored by another Home Assistant instance (`remote_homeassistant`) are not offered; the
  device itself is found there.

A field only gets an entity if type, device class and unit fit (power in W or kW, state of charge as a
battery in %, charging current in A), and its name mentions the field and nothing else (wallbox, car,
heating, household appliance). A limit, target or setpoint is not a measurement; a signed battery power is
neither the charging nor the discharging power of a battery through Home Assistant. If no entity fits or
two fit equally well, the field stays empty in the list of finds; the page of the device then only
suggests entities of the same device, by the same strict rules (better empty than wrong). An energy
manager used as a battery thus gets its state of charge and its signed battery power, never the target
power of the heating rod or the power of the wallbox. An energy manager or battery packs can be added as a
battery that is only measured: with a signed power sensor or with the state of charge alone. Disabled
entities and diagnostic values are not used.

Status of detection per integration: **HA core** means included in Home Assistant 2026.12 and tested with
recreated registries; **real registry** means devices, entities, units and identifiers were recreated from
the registry of a real installation and tested. Neither is a test on the device. **name only** means
detected by the name of the integration and untested.

| Type | Integration (domain) | Plugin | Status |
|---|---|---|---|
| Battery | `victron_gx`, `fronius`, `solaredge`, `sma`, `solarman`, `growatt_server`, `goodwe` | Victron GX, Fronius Modbus, SMA Modbus (not preselected), otherwise battery through Home Assistant | HA core |
| Battery | `solaredge_modbus` (also the HACS integration of the same name) | SolarEdge through Home Assistant, `solaredge_ha`: state of charge and battery power; the settings for control are chosen on the control page | HA core |
| Battery | any integration (usually `mqtt`) with entities whose `unique_id` ends in `_inverter_<number>_<setting>` (SolarAssistant: Deye, Sunsynk, Sol-Ark) | SolarAssistant through Home Assistant, `solarassistant`; names missing or disabled control entities. Detected by the identifier, not the name | Identifier from one Deye system, not publicly documented |
| Battery | `victron` (HACS, Victron over Modbus TCP) | Victron GX (Modbus), `victron_modbus`; only asks for the address of the GX. Never preselected | real registry |
| Battery | `huawei_solar`, `victron_mqtt`, `fronius_modbus`, `sungrow`, `sungrow_modbus`, `deye` | Huawei Modbus, Victron through HA, Fronius, Sungrow Modbus (preselected only if the battery is in the Energy dashboard), otherwise battery through Home Assistant | name only (HACS) |
| Battery pack | `bms_ble` | – (measurements only) | real registry (HACS) |
| Battery pack | `jk_bms`, `batmon`, `daly_bms` | – (measurements only) | name only |
| Electric car | `tesla_fleet`, `teslemetry`, `tessie`, `bmw_connected_drive`, `renault`, `nissan_leaf`, `volvo` | – | HA core |
| Electric car | other vehicle integrations of the suggestion list (e.g. `volkswagen_we_connect_id`, `volkswagencarnet`, `kia_uvo`, `myskoda`, `mbapi2020`, `polestar_api`, `ford`) | – | name only |
| Wallbox | `openevse` | Wallbox through Home Assistant: charging power, charging current, plug; enable and phases stay empty | HA core and real registry |
| Wallbox | `shelly` (Shelly EV Charger "Top AC Portable") | Wallbox through Home Assistant: charging power, status, enable, charging current; phases stay empty (three-phase), phase switching off, see [setup](../PLUGINS.md#shelly-ev-charger-top-ac-portable) | HA core, checked on the device |
| Wallbox | `nrgkick`, `wallbox`, `keba` | NRGkick, otherwise wallbox through Home Assistant | HA core |
| Wallbox | `goecharger_api2`, `goecharger`, `ocpp`, `easee`, `openwbmqtt` | go-e (HTTP v2), OCPP, otherwise wallbox through Home Assistant | name only |
| Household appliance | `home_connect`, `miele`, `lg_thinq`, `electrolux` | – | HA core |
| Household appliance | `electrolux_status` | – | name only |

The HACS integration `victron` reads the GX over Modbus TCP. Its select and number entities carry neither
the options nor the units that the plugins for Victron entities (`victron_gx`, `victron_ha`) need for
control. The setup therefore offers the plugin that reads and controls the same GX itself over Modbus TCP;
the service is already enabled on the GX. See [Victron GX directly over Modbus TCP](../VICTRON_MODBUS.md).

#### Devices page by page

A device is added in small pages, each with a sentence or two on its purpose. The first setup and the page
of the integration show the same pages. Suitable entities are suggested: from the Energy dashboard,
otherwise by device type, unit and name. Among the suitable ones, the one that best matches the entities
already chosen for this device wins: same device in Home Assistant (e.g. the battery in the dashboard),
then the integration of the chosen device, then the common beginning of the entity ID (such as `ez_akku_`
or `ez_wallbox_` next to `ez_auto_`), then common words. An entity already used by another device is not
suggested; a vehicle, its wallbox and a household appliance also get no entity of the house (house
measurements, sources in the Energy dashboard such as the home battery). One that is closer to another
device comes last. Optional measurements stay empty so that nothing is counted twice.

For a battery the rule is "better empty than wrong": a measurement is only suggested if device class or
unit fit and the name mentions it. The state of charge must mention a battery (battery, storage, SoC …);
the charge of a car, a phone or the battery of a wireless sensor (a diagnostic value) does not count. The
power of the solar system, a wallbox, a car or a heating system is never suggested as battery power, and a
limit, target, setpoint or rated power never as a measurement. For the PV and inverter power of a hybrid
device, the grid meter, the house consumption, the backup output, single phases and the DC power of the
battery do not count; if there is a sum ("Total"), it is suggested. What the name of the device itself says
("PV inverter") does not count for this.

The **Sign of the power** is preselected: for the sensor of the energy dashboard by the rule of the
dashboard, otherwise by whether the state of charge rose or fell with positive power in the last 7 days.
If that is not clear, "Positive = the storage is charging" is selected; please check it then.

In the first setup a device is on **one** page (see [Guided first setup](#guided-first-setup)); the table
shows the pages on the page of the integration and under **Reconfigure**.

| Device | Pages |
|---|---|
| Battery | **Who made your battery?** (every maker with a plugin of its own and **Another maker (through Home Assistant)**; preselected from the integration of the battery Home Assistant knows, not from a PV integration) → **How it is connected**, only if several plugins of the manufacturer fit and the installed integrations do not decide → **Address**, only for plugins that read size and power from the device (the device then fills in the key data; only SMA devices are searched on the network) → **One device or two?** (whether the battery is connected to the inverter of the solar modules; only if the device does not answer this itself: Huawei and Deye are hybrid, Victron separate; stored as `topology`, can be changed under **Key data**) → **Key data** (name, size, maximum charging/discharging power) → **Measurements** (state of charge; power as one signed sensor or one sensor each for charging and discharging; a device with its own network address asks for this address and checks on submit whether something answers there) → **May EOS control the battery?** (**Show only** first and without a further page, otherwise the control types of the plugin). |
| PV inverter | **Which inverter?** → **Key data** (name) → **Measurements**. It controls nothing. |
| Vehicle | **Key data** (name, battery size; no size is prefilled) → **Data source** (state of charge, range, plugged in; suggested from a car integration, never the home battery) → **Wallbox** (preselected from an existing integration; "No wallbox of its own / later – EOS then only shows the car" comes last) → **Wallbox** (fields of the wallbox, charging current, phases). The setup assigns the EOS resource itself; it only asks if EOS knows several vehicles. For a wallbox through Home Assistant, enable, charging current and phases are under **Advanced** and stay empty until EOS is to control it: without them the wallbox is only measured and shown. If the wallbox is already entered for another electric car, the page says which one; then change the fields, save this car without its own wallbox, or do not add it again if it is the same car. |
| Household appliance | **Appliance** (type; without a name it is called after the type) → **Consumption** (power sensor suggested by type, energy, duration) → **Time window** → **Switching** (suggests the switch of the same device as the power sensor, automatic start; for a Home Connect appliance the program selection instead, followed by the page **Program**, see [Appliances with program selection](devices.md#appliances-with-program-selection-home-connect)). |

Control types of the batteries, as the plugins need them:

| Device | Control types |
|---|---|
| Another battery through Home Assistant | **Show only** (no controls needed) or **by operating mode and charge/discharge limits** (mode selection and both limits). Then the modes are assigned; nothing is mandatory ("EOS does not use what you leave empty"), and discharging to the grid is only asked if it is enabled: which option of the select entity belongs to normal operation, limits from EOS, blocking discharge, charging from the grid and discharging to the grid, suggested from the names of the options. |
| Fronius GEN24 with BYD (through Home Assistant) | **By operating mode and charge/discharge limits**. |
| Victron GX (integration, Venus MQTT, Modbus) | **Show only** or **by the grid setpoint (ESS)**; the values used when control is handed back are prefilled with the current value of the limit. |
| Huawei, Deye (Modbus) | **Show only** or **Control the battery**. |
| SMA (Modbus) | **Show only** or **EOS may control** (charging and discharging limits; grid charging as a separate switch, off by default). |
| Other batteries over Modbus | **Show only**; if the plugin can control, also **EOS may control**. [Its section](../PLUGINS.md) says what it then may do. |
| Deye, Sunsynk, Sol-Ark through SolarAssistant | **Show only** or **Control the battery** (kind of target of the time windows, charging target, idle value, start of the six time windows; everything else collapsed under **Advanced**). |
| Fronius GEN24 (Modbus) | **Control the battery**. |

Rarely changed fields with a valid default (port, Modbus address, efficiencies, mappings …) are collapsed
under **Advanced**. A wrong value is explained at the field; if it is under **Advanced** or on another
page, the message names that place. **Reconfigure** opens the pages one by one: battery **Key data /
Measurements / Control** (a PV inverter has no control), vehicle **Key data / Data source / Wallbox /
Wallbox control**, household appliance **Appliance / Consumption / Time window / Switching** (with a
program selection also **Program**). Each page saves on its own; choosing another device leads through its
measurements and control. Saved devices keep their format, their IDs and entities.

#### Checking the measurements

Wrongly assigned sensors are the most common reason why EOS silently calculates wrong results. The check
reads hourly averages of the last seven days from the statistics of Home Assistant (the recorder is
optional; without it the local history is used) and looks for:

| Finding | How it is recognised |
|---|---|
| Sign of the grid power or of the battery reversed | With a lot of PV, import rises instead of falling; the balance only works out with the opposite sign. Hours by day in which the battery charges with more than the PV power, that is from the grid, do not count for the first sign. |
| Unit off by a factor of 1000 | The sensor is off by a factor of 1000 from the size of the system or the connection limit, and the balance works out with that factor. |
| PV power not zero at night | Average above 20 W in the night hours: probably a consumption or daily meter. |
| Grid and house consumption swapped | The balance only works out with the sensors swapped. |
| House consumption often negative, grid above the connection limit | A sign or the unit is wrong. |
| Balance does not work out, PV above or far below the system size, house consumption does not match the annual consumption | Quiet notes without a definite cause. PV power far below the system size is normal in winter. |

The check only names a cause if exactly one explanation makes the balance work out; otherwise it names the
finding without a proposal. With too little history (less than 24 hours) it only says that it will check
later. If the house consumption is missing, it uses the value calculated from PV, grid and battery.

- **Setup:** The page **Measurements checked** comes last before the summary. It gives the result in one to
  three sentences and changes nothing.
- **Configure → House measurements:** If you change one of the sensors for PV, grid or house consumption,
  you see the page before saving; saving is always possible.
- **Afterwards** the integration checks in the background two minutes after the start and then daily
  (hourly as long as there is no history yet). A finding appears in the panel as a quiet notice; details
  are in the settings under **Diagnostics · measurement sources**.
- **Turning on control:** With a clear finding (all rows of the table except the last) the panel names it
  prominently and asks for confirmation once. Control is never blocked, and the same findings are not asked
  again, but a different finding is. The switch in Home Assistant cannot ask: it reports that the
  confirmation is given in the panel. [Shadow mode](control.md#shadow-mode-calculate-without-writing)
  controls nothing and does not ask; when changing from there to **On**, the question comes as with every
  activation.

Only which findings were confirmed is stored (`measurement_check.json` in the configuration folder of the
integration), no measurements.

**Sign of the grid power.** The Energiezentrale treats import as positive and export as negative. If your
meter counts the other way round, do not change the sensor: use the option **Sign of the grid power** under
**Configure → House measurements** (default: import positive; existing setups do not change). With "Export
positive" the Energiezentrale turns the value around where it reads the sensor, so control, import limit,
PV support, display, accounting and the history from InfluxDB see the same as with a meter that counts
import as positive. If the check finds exactly one reversed sign, the page **Measurements checked** offers
the tick box **Apply the proposal**; the option is only set if you tick it and submit. The box is always
off at first. Local history already stored keeps the sign it was recorded with.

#### Finding EOS automatically

From the EOS version with mDNS announcement ([Akkudoktor-EOS/EOS#1737](https://github.com/Akkudoktor-EOS/EOS/pull/1737)),
EOS announces itself on the network as `_akkudoktor-eos._tcp`. Home Assistant then shows the card
**EOS (<host name>)** under **Settings → Devices & services** in the **Discovered** section.

- **Add** asks once for confirmation and names the EOS found, its version and its address. The guided setup
  then continues without the step **Connect EOS**, because the address has already been checked.
- The address is the IPv4 address reported by EOS (otherwise the IPv6 address in square brackets) with the
  port of the EOS server.
- If EOS does not answer at the reported address, sends no identifier (`id`) or something else runs there,
  no card appears. An EOS hidden with **Ignore** stays hidden.
- The integration controls one system and allows one entry: once it exists, the page of the integration no
  longer shows **Add hub** and Home Assistant offers no further EOS.
- The entry remembers the identifier of EOS. While it is running, the integration itself watches the
  announcement: if EOS gets a new IP address, the entry takes it over and reloads; if EOS does not answer
  there, the old one stays. An address with a name (such as `http://homeassistant.local:8503`) is left
  alone because it keeps working. If you enter a different address yourself (Configure → Connection), the
  entry no longer follows the previous EOS; it takes over the identifier of the new one as soon as that one
  announces itself at this address. This needs the Zeroconf integration of Home Assistant (part of the
  default configuration).
- An entry set up by hand with the same address receives the identifier on the first find; no second entry
  is created.

EOS is only found if the mDNS packets reach Home Assistant:

- EOS listens on the network (`server.host` `0.0.0.0`), not only on `localhost`.
- EOS in Docker needs the host network (`network_mode: host`, on Linux). In a Docker bridge network and
  with Docker Desktop on macOS or Windows the announcement does not reach the network; enter the address by
  hand in that case. The same applies to Home Assistant itself in Docker without the host network.
- EOS and Home Assistant are on the same network; mDNS does not cross routers or VLAN boundaries.

The integration can only be set up through the user interface. A block `eos_energiezentrale:` in
`configuration.yaml` is not supported. The YAML examples further down belong to the Home Assistant InfluxDB
integration and to optional template sensors.

### EOS connection and language

The connection also supports the new EOS battery profile structure, for example in the add-on build
`0.3.0.dev2611122196862169`.
[Compatibility, field mapping and notes on missing confirmation](../EOS_COMPATIBILITY.md).

[Separation of backend and frontend, warnings and diagnostic logs](../LOGGING.md).

| Field / internal key | Example or default | Meaning |
|---|---|---|
| EOS API base URL / `eos_url` | `http://homeassistant.local:8503` | Reachable address of the separately running EOS server, including the port. |
| EOS response timeout / `eos_timeout_s` | `10` | 3–60 seconds without data from EOS before a request counts as timed out. During optimisation EOS answers with a delay on a busy host; increase the value then. |
| Panel language / `language` | `auto` | Uses the language of the HA frontend. Alternatives: `de`, `en`, `es`; the fallback is English. |
| Planning in EOS / `eos_planning` | `own` | `own`: the Energiezentrale feeds EOS and starts the planning (default). `external`: another tool feeds EOS and plans, the Energiezentrale only reads the plan, see [EOS is planned from outside](control.md#eos-is-planned-from-outside). |
| Storage in EOS / `battery_resource` | `battery1` | Resource ID of the home battery in the EOS plan; chosen in the options from the list of batteries EOS knows. |

The EOS resource of a vehicle belongs to the vehicle: **Add vehicle** or **Reconfigure → Wallbox control**
offers a new ID or a vehicle that exists in EOS.

If EOS runs as an add-on, `http://ec9bffb2-eos:8503` is the best address. It only works inside Home Assistant and
needs no published port. If nothing else uses the EOS API over the network, you can close the port, because EOS has
no login:

1. Under **Configure → Connection**, enter `http://ec9bffb2-eos:8503` and save. Existing entries otherwise keep their
   previous address.
2. For the EOS add-on, under **Configuration → Network**, clear the field for `8503/tcp`, save and restart the add-on.

`ec9bffb2` stands for the repository `https://github.com/Akkudoktor-EOS/EOS`. For a fork or an address written
differently (for example with `.git`) it is different; the page of the add-on shows the host name.

The address only contains scheme, host and, if needed, port, for example `http://192.168.178.56:8503`. The
integration appends paths such as `/v1/config`. To check that EOS can be reached, open
`http://192.168.178.56:8503/v1/config` in the browser. The connection must also work from the HA Core
system; `localhost` means its own runtime environment, not automatically another app.

The resource IDs must match your EOS configuration and differ from each other. The integration uses the
time zone of Home Assistant; there is no separate field for it. The language of native HA dialogs and
entities follows the language settings of Home Assistant; `language` controls the integration's own panel.

### Source sensors

In the sensor dialog, choose the actual entity IDs of your installation. A new installation has no sensors
prefilled; empty fields are supplied by the configured plugins where possible. The entities in the table
are only examples. For the import price, without a sensor or plugin the current EOS price including the
surcharges configured there is used automatically. Leave the field empty for that; a sensor you entered
explicitly is not replaced by EOS when it is unavailable. EOS prices are read from the price forecasts
every minute, whether or not an optimisation plan exists. Only the current price interval and requests no
older than two minutes count; gaps, missing prices and expired intervals stay without a price:

| Field / key | Example entity | Expected value |
|---|---|---|
| PV power / `pv_entity` | `sensor.pv_power` | Positive power in W or kW. |
| Total house consumption / `house_entity` | `sensor.house_power` | Positive power in W or kW, including car and heat pump. |
| Grid power / `grid_entity` | `sensor.grid_power` | W or kW; positive = import, negative = export. If your meter counts the other way round, set **Sign of the grid power** (`grid_power_sign`, see [Checking the measurements](#checking-the-measurements)) to "Export positive". |
| Heat pump power / `heat_entity` | `sensor.heat_pump_power` | Positive power in W or kW, including standby consumption. |
| Import price / `price_entity` | `sensor.electricity_price` | Optional. `EUR/kWh`, `€/kWh`, `ct/kWh` or `c/kWh`. Without a sensor or plugin price automatically from EOS. |
| CO₂ intensity of grid electricity / `co2_entity` | `sensor.electricity_maps_co2_intensity` | Optional, only for the avoided CO₂, e.g. from the HA integration Electricity Maps. `gCO2eq/kWh`, `g/kWh` or `kg/kWh`; values older than two hours count as missing. Without a sensor or measurement the fixed CO₂ factor from the cost settings applies. |
| Vehicle SoC / `car_soc_entity` | `sensor.ev_soc` | Numeric state of charge, matching the following unit. |
| Vehicle SoC unit / `car_soc_scale` | `factor` (default) | `factor`: 0–1, for example `0.33`; `percent`: 0–100, for example `33`. |
| Vehicle range / `car_range_entity` | `sensor.ev_range` | Optional. Range in `km` or `mi` (converted to km). For display only. With a vehicle list the sensor at the vehicle (`range_entity`) applies; if none is entered there, this one is used when there is exactly one vehicle. |

With a range sensor the backend derives the kilometres per percent from range and measured SoC. The ratio
is only updated with a measured, not estimated, SoC of at least 10 % and is kept until the next suitable
report, per vehicle also across a restart (`range_factors.json` in the storage folder of the integration).
The slider therefore shows the range even if the car is below 10 % after a restart. The car view shows the
current range; if the vehicle currently reports none, it is estimated from the SoC (≈). Below the SoC
fields for the PV charging target, the fast charging target and the charging goals there is an SoC slider
with the chosen SoC and the range expected for it (e.g. "70 % · ≈ 294 km"). Slider and number field follow
each other, and the range updates while you move or type. PV and fast charging targets are saved when you
let go, charging goals with "Save". Without a sensor or a learned ratio the slider only shows the SoC.
Control and charge planning do not use the range. The measurement source diagnostics show the sensor value.

The displayed house consumption is calculated as follows:

```text
House without car and heat pump = total consumption − wallbox power − heat pump power
```

The battery SoC is configured through the hardware mapping and expects **percent from 0 to 100**. The
technical vehicle capacity is entered in **Wh**. **kW** is power, **kWh** an amount of energy.

### InfluxDB connection for historical data

InfluxDB **1.x / InfluxQL** is optional. Without a connection the local history remains usable. Enter in the
InfluxDB history dialog:

| Field / key | Example |
|---|---|
| Address / `influx_url` | `http://a0d7b954-influxdb:8086` |
| Database / `influx_database` | `homeassistant` |
| User / `influx_user` | Existing database user, for example `homeassistant`; preferably a separate read-only user. |
| Password / `influx_password` | Actual password of this database user. |
| Password environment variable / `influx_password_env` | Optional: name of an environment variable in the **Home Assistant Core process**. Only this name is stored in the integration instead of the password. |

The host name is an example for the corresponding HA app. Use the host of your installation; it must be
resolvable and reachable in the HA Core container. An empty address disables InfluxDB access. Paths such as
`/query` are appended automatically. InfluxDB 2.x with bucket/token is currently not supported.

The Energiezentrale only reads from InfluxDB. Writing your HA sensors remains the job of the normal HA
InfluxDB integration from the following YAML example. The Fronius and NRGkick source sensors must be
included there. The current reader expects the HA tags `domain` and `entity_id` and measurements named by
unit, for example `W`, `kW` and `%`; for values without a unit it also queries `state`. A different
measurement structure of your own requires adapting the reader.

## YAML examples

The following blocks refer to the Home Assistant files named. Extend existing `influxdb:` and `template:`
sections instead of creating the same top-level key several times. If your configuration is split up, put
the contents into the files already included.

### InfluxDB write connection in configuration.yaml

Example for the existing InfluxDB 1.x app. Adjust host and database user if needed. The filter includes
sensors and binary sensors; keep or merge other filters of your installation.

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

Store the actual value in `/config/secrets.yaml`:

```yaml
influx_homeassistant_password: "YOUR_ACTUAL_DB_PASSWORD"
```

In the integration dialog of the Energiezentrale you enter the **password itself**. The expression
`!secret influx_homeassistant_password` is not resolved there. The outer YAML quotation marks are not part
of the password. If you create a separate read-only user for the Energiezentrale, use its password in the
dialog; the YAML write connection keeps its write user.

Official reference: [Home Assistant InfluxDB](https://www.home-assistant.io/integrations/influxdb/).

### Sending measurements to EOS

For the optimisation EOS reads the initial state of charge of every battery and vehicle from its
measurement store (`<resource>-soc-factor`). If a current value is missing, EOS assumes 0 % and plans, for
example, a full charge from the grid.
The Energiezentrale does not follow such a plan if it knows the state of charge of the device itself (EOS
reports the missing value from version 0.4.0; with older versions everything stays as before). The battery
keeps following the last valid plan, at most until one hour after that plan was calculated; then the
[failsafe](control.md#holding-the-state-of-charge-and-failsafe) applies. A vehicle follows that last plan for
five more minutes and can then charge without a plan, as during an EOS failure. The panel names the cause. If there
is no plan with a state of charge yet after a restart, control starts anyway: the battery in failsafe, a
vehicle by its plan. If [EOS is planned from outside](control.md#eos-is-planned-from-outside), this only
applies to the battery: a vehicle there also follows a plan without a state of charge, because its goal is
in the other tool and there is no substitute charging.

The Energiezentrale therefore automatically sends what it has measured and checked itself:

| EOS measurement key | Source in the Energiezentrale |
|---|---|
| `<battery resource>-soc-factor` | Battery SoC (factor 0–1) |
| `<battery resource>-charge-power-w`, `-discharge-power-w` | Charging and discharging power of the battery in W |
| `<vehicle resource>-soc-factor` | Vehicle SoC as used by panel and control |
| `<vehicle resource>-charge-power-w` | Charging power of the wallbox in W |

Values are sent through `PUT /v1/measurement/dataframe`: all known values in one call, at least once a
minute, an SoC change of one percentage point or more immediately, separately from control: a slow EOS does
not hold control up. If EOS rejects the call or does not answer, this applies to all values; the
Energiezentrale tries again a minute later. Only keys that EOS offers under `GET /v1/measurement/keys` are
written (EOS silently ignores unknown keys in this call); the list is read again every 15 minutes. If a
measurement is missing or invalid, nothing is sent for it, never a zero. With several vehicles, each sends its own values; the shared battery is sent once. Older EOS
versions without the measurement API are left alone (note in the log). A separate EOS measurement input for
the same keys is therefore no longer needed; the values are the same.

The Energiezentrale also sends the **energy meters** itself, about once a minute and with the time the reading
belongs to. EOS needs no access to Home Assistant for this:

| EOS measurement key | EOS list under `measurement` | What EOS uses it for |
|---|---|---|
| `energiezentrale-pv-emr` | `pv_production_emr_keys` | Calibrating the PV forecast |
| `energiezentrale-load-emr` (consumption without the car) | `load_emr_keys` | Learning the load forecast |
| `energiezentrale-house-emr` (also without the heat pump) | `load_emr_keys` if EOS plans the heat pump itself | Learning the load forecast |
| `energiezentrale-grid-import-emr` | `grid_import_emr_keys` | Storage only |
| `energiezentrale-grid-export-emr` | `grid_export_emr_keys` | Storage only |

The readings come from the [time slices](troubleshooting.md#energy-on-time-slices-comparison-run): from the power
values, more exact with counters you entered or the device reports. The same readings exist as sensors
"… (computed)"; they are off and not needed for EOS.

The [EOS setup wizard](eos-setup.md) enters the keys in EOS, also through **Run the setup again**. The
Energiezentrale only sends what is listed there. The wizard in the panel offers to calibrate the PV forecast
(`pvforecast.akkudoktor.calibration_enabled`, with `PVForecastAkkudoktor`), and a new setup selects the learning
load forecast `LoadAkkudoktorAdjusted`. It uses the last seven days; without measurements it calculates like the plain
profile. The guided setup also switches to it when it runs again, unless the plain profile was chosen while the
Energiezentrale already sends the consumption.

**One meter per energy.** EOS adds up all meters of an energy. If the values already come from another
source (an automation, Node-RED, the EOS adapter `HomeAssistant`), the same consumption would count twice. The
Energiezentrale checks this in both wizards and every 15 minutes afterwards. If it finds several meters, a notice
appears in the **Settings** of the panel and under **Settings → System → Repairs**. The **System check** in the panel reports it too, and also
missing meters and ones EOS does not learn from yet. It changes nothing by itself;
you decide under **Energy meters in EOS**:

| Choice | Effect |
|---|---|
| The Energiezentrale sends | The other meters are removed from EOS, also from `adapter.homeassistant`. |
| Only the other meters | The key of the Energiezentrale is removed; it no longer sends the value. |
| Leave as it is | The meters stay side by side. If EOS still waits for a former key of the Energiezentrale, it is replaced by the current one (or removed if the Energiezentrale can no longer provide the value). Right if the other meter measures a second system the Energiezentrale does not know. The notice only returns when another meter is added or removed. |

If EOS lists only a meter from elsewhere for an energy, that is no error: it stays until you choose something else.
What an EOS adapter `HomeAssistant` that is off by now left in the lists is no meter: no values arrive for it any more,
and the setup enters the key of the Energiezentrale in its place.
The change also works while control is on. An automation that sends the other meter keeps running but no longer has
an effect; you can delete it.

Without a choice two meters stay side by side, also when the setup runs again, and the notice stays. The very
first setup does not remember **Leave as it is** yet, because the integration is not running then: the check asks
once more afterwards. A value the
Energiezentrale does not measure at the moment (for example in the first minutes after a restart, or while the
wallbox does not answer) cannot be sent in place of another meter: **Energiezentrale sends** is not offered then.

What cannot be recognised: whether a consumption meter from elsewhere contains the car or the heat pump, whether two
meters from elsewhere measure the same, and whether an automation sends under the key of the Energiezentrale.

**House consumption.** The meter must not contain what EOS plans itself, or it counts twice. The Energiezentrale
subtracts the car and, if EOS plans it, the heat pump; this needs a measured power of the heat pump (`heat_entity`). If
you have a counter of your own without both, enter it under **Configure → House measurements**
(`load_energy_entity`): its reading is then sent instead.

- If a power value is missing, nothing is sent for that energy. If the wallbox does not answer, the consumption is
  missing too, because the car could be in it; a mobile wallbox that is not connected and a socket that is switched off count as 0 W.
- A short gap is bridged: up to 10 minutes after a restart, about 3 minutes if a single source fails during
  operation. After a longer one the reading starts at zero: EOS leaves out that hour instead of learning too
  little consumption.
- The values follow the measurement by about one to three minutes, with counters by up to ten minutes.
- If the solar system measures its power on the DC side, the losses of the inverter are part of the house
  consumption.
- Battery, wallbox and heat pump have no meter list of their own in EOS.

**Changed sources.** If a total is made up differently, for example because of another PV inverter, battery or
wallbox, or another grid or heat pump measurement, it starts at zero under a new key with a number (`…-2`), so that
EOS does not mix old and new values. The same notice asks you to apply it in EOS; until then EOS receives no new
values for this energy. The sensor gets a number in its name as well; if you use it in the energy dashboard, select the
new one there. A new IP address, a password, an added energy counter or the entities a device is controlled with do
not count as another source.

**Access of EOS to Home Assistant** is only needed if EOS is to keep reading meters itself: as an add-on it has access
by itself, otherwise with an address and a long-lived access token. The wizard in the panel takes both in the step
**Planning** and passes them to EOS (`base_url`, `token` under `adapter.homeassistant`); the Energiezentrale checks the
token and does not store it. It refuses the token of a login session, which ends after half an hour. EOS only gets
the address and the token while it reads a meter with them.

### Optional battery SoC factor for an EOS input

If an EOS measurement input you set up expects the battery SoC as a factor of 0–1, a template can convert
the percentage. This helper belongs to supplying EOS with measurements; the battery entity JSON keeps the
percent sensor. If the helper already exists, adjust its definition and do not create a second one.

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

Example: `55.4` % becomes `0.554`. Check the entity ID actually created in HA; `unique_id` does not reserve
a fixed entity ID. You assign this helper to the measurement input separately in your EOS configuration.

### Optional vehicle SoC factor

If your existing sensor already supplies 0–1, select it directly and choose `car_soc_scale: factor` in the
dialog. For a percent sensor, `percent` is enough; the Energiezentrale needs no additional conversion.

An existing valid vehicle SoC may stay unchanged even if the sensor reports no update for a while. However,
a value whose last report (`last_reported`, otherwise `last_updated`) is more than 36 hours old counts as
stale and is used neither for charging decisions nor as the starting value of the SoC estimate. An SoC
warning only appears if there has been no valid value for more than five minutes without interruption. As
soon as a valid value is available again, the warning disappears and a later interruption gets the full
period again. With several vehicles this applies to each one separately. The age checks of other sources
stay in place.

If another consumer needs a factor, the following template is possible. `sensor.my_vehicle_soc_percent` is
a placeholder and must be replaced. This sensor must not refer back to itself.

```yaml
template:
  - sensor:
      - name: "ID4 SoC factor"
        unique_id: id4_soc_factor
        state_class: measurement
        availability: >-
          {{ is_number(states('sensor.my_vehicle_soc_percent')) }}
        state: >-
          {{ (states('sensor.my_vehicle_soc_percent') | float(0) / 100) | round(4) }}
```

The examples are two alternatives or additions within your existing `template:` block. The availability
prevents a missing source value from being output as a valid SoC of 0. Official reference:
[Home Assistant Template](https://www.home-assistant.io/integrations/template/).

After YAML changes, check the HA configuration and restart Home Assistant; template changes can also be
applied with the template reload function. Changes to the Python code of the integration require an HA
restart; pure JavaScript/CSS updates of the panel need a full browser refresh, for example Ctrl + F5.

## Moving from the previous Energiezentrale add-on

The EOS server remains a separate service. The integration does not evaluate the states of earlier control
packages.

The add-on options are not taken over automatically from the Supervisor. Enter them again in the setup. No
Supervisor token and no Home Assistant access token is needed. Create an HA backup first.

InfluxDB remains usable unchanged. The local short-term history starts afresh. Optionally, with the add-on
stopped and the integration unloaded, you can copy its files `daily.json` and `history.sqlite3` from a
backup to `/config/.storage/eos_energiezentrale/<config-entry-id>/`. The integration creates this folder
during the first setup. Then reload it. Fast charging is not restored. The control permission is stored
separately in `control.json`; if this file is missing at the first setup, control is off.

## Protecting the InfluxDB credentials

Without a password environment variable Home Assistant stores the password you entered in its config entry.
It is not shown again when you open the form later; an empty field that is not submitted keeps the
password, or the one entered last after an error in another field. The migration does not clean existing backups and log files.

Alternatively, the administrator provides the password through an environment variable before the **Home
Assistant Core process** starts and enters only its name. How to provide it depends on the installation; a
variable in a separate add-on is not enough. When you switch over, the stored password is removed from the
active entry. If the variable does not exist, the integration cannot start with this access. Access to the
process environment and to backups must still be protected. An external secret manager or TPM-backed
provisioning can be used for this, but the integration neither sets it up nor guarantees it.

Use TLS for the InfluxDB connection and a user account with read permissions as narrow as possible. A hash
with salt and pepper does not replace this password: the client needs the original secret to log in to
InfluxDB.
