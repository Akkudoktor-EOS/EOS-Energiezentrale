# Panel

The panel, its views and the entities in Home Assistant.

[Home](../../README.md) · [Installation and setup](setup.md) · [Devices](devices.md) · [Control](control.md) · [Consumption and costs](costs.md) · Panel · [Check measurements and fix problems](troubleshooting.md)

Reference pages directly under `docs/`, such as the plugin page, are still in German.

## A look at the panel

The screenshots show the panel in the dark colour scheme and in German with **synthetic but realistic data** of a model
household (spring, 9.9 kWp PV, home battery, heat pump, electric car, dynamic tariff). They are calculated and drawn by the
real backend of the integration; they are not data of a real system. Which devices and forecasts you see depends on your
configuration and the available data. [Details on the screenshots](../screenshots/README.md).

### Overview: energy flow, weather and daily balance

The overview combines current powers and states of charge with the animated energy flow. Name and value are below each symbol.
If a device has an open notice, its symbol carries a warning sign; the backend decides which notice belongs to which device. A
click on PV opens the report **PV generation**, on the weather symbol **PV & weather**, on the battery its detail view, on the
grid the report Grid & feed-in, on house and heat pump the consumption report, on the car the vehicle page and on the EOS symbol
in the middle the total report. The link **Power history** below the diagram opens all power curves.

Below, across the full width, is **What happens when?**: a band for every device (battery, each vehicle, each
[household appliance](devices.md#adding-and-scheduling-household-appliances)) on a common time axis, from three hours before to 24
hours after "Now" (12 hours if the plan reaches no further); times without a measurement or plan are outlined as "No data". Grey
means normal operation or off, hatched means the battery holds its charge, colours mean charging, exporting and running appliances.
A name only appears where it fits completely; tapping a section names device, period and EOS mode. Above the bands is a band with the
grid price per hour (pale cheap, strong expensive, estimated hours hatched), so you can see why EOS charges when it does. A planned
heat pump gets its own band (planned power as blocks, measured power of the past as narrow bars). A switch at the top right selects 12
or 24 hours and, if the plan reaches further than 24 hours, **Whole plan** (to the end of the plan, at most 3 days). Your choice stays
until the page is reloaded; anything more than 24 hours ahead is drawn paler as a rough preview. Price and heat pump band only appear if
EOS has data for them, and come from the same EOS request as the page **Forecasts**; battery and car are there immediately, the other
bands follow as soon as EOS answers.

Next comes the collapsible list **What happens next** (with the number of entries; the browser remembers whether it is open): planned mode
changes of battery and vehicles, the expected time of a full battery and of reaching the charging goal, each with the grid price at that
time. Mode changes that apply for less than 30 minutes do not appear in the list. For battery changes it says what the battery does in the
first hour according to the EOS forecast (charges with PV surplus, charges from the grid, covers the house, holds its charge); the EOS mode
is below in small type. If two changes with the same effect follow each other, only the first appears. Below are today's consumption and
costs by consumer.

![Desktop overview with status bar, energy flow, EOS plan, next events and tiles for today](../screenshots/overview.jpg)

#### Arranging the overview

You arrange the start page directly in the overview: the pencil symbol at the top right (**Edit overview**, as with Home Assistant dashboards) or
**Settings → Overview → Arrange the overview** opens the arranging mode (`#overview/edit`). Tiles and areas stay visible with their real values.
Move tiles with ←/→ and areas with ↑/↓, both also by dragging with the mouse, and remove them with ✕. The field **+ Add** opens the selection of new
elements; a new tile shows its value even before saving, calculated by the backend for the unsaved layout. **Save layout** applies the change,
**Cancel** discards it, **Restore default** resets the previous start page. The layout applies to the whole installation and is stored in the
integration's folder (`overview.json`); like all settings, only administrators may change it.

- **Full-width areas:** energy flow, EOS plan and the card **System check**, each at most once. The card shows how many things stand out and which, and the savings per year; a click opens the **Check** tab. In the
  default layout it comes before the energy flow. A layout saved before the card existed gets it once before the first area; once removed, it does not come back.
- **Tiles with current values:** PV today, grid connection, battery, electricity price now, consumption now (house including car and heat pump) and heat
  pump now.
- **Tiles from forecast and plan:**
  - **Cheapest grid window**: the cheapest hour of the next 24 hours according to the price forecast, with the current price for comparison.
  - **PV forecast tomorrow** with today's value.
  - **Next EOS event**: the first entry from "What happens next".
  - **Battery full/empty at**: when the battery next reaches its upper or lower limit according to the plan.
- **EV: state of charge and range** (with several vehicles per vehicle): state of charge and range (≈ if the range is estimated), below that connection,
  charging power and when the charging goal is reached according to the plan.
- **Tiles for a period** (today, this month, this year):
  - **Consumer energy**, **Consumer cost** and **Savings**, each for the whole house or one consumer (household, heat pump, electric car; with several
    vehicles also per vehicle).
  - **Grid energy** (grid import including charging the battery from the grid, export below), **Grid import cost** and **Electricity price per period**
    (average import price with the import costs).
  - **Energy from battery** and **Battery discharge cost**: energy the home battery delivered to house, car and heat pump, valued at the price of the
    stored energy.
  - **Avoided CO₂** (see the [accounting settings](costs.md#accounting-settings)).
  - **PV generation**, **Self-sufficiency** (share of consumption from your own PV and battery) and **Self-consumption rate** (share of PV generation you use
    yourself).
  - **Feed-in credit** (euros, below kWh and average payment) and **Net electricity cost** (import costs and base fee minus feed-in credit).
  - **Savings EV / rest**: the savings split into vehicle charging and other consumers.
  - **Cost compared with previous period**: the costs so far next to the costs of the whole previous day, month or year. There is no percentage comparison
    because the current period is not finished.
  - **Cost forecast** (month and year only): the costs so far extrapolated to the whole period, marked as an estimate (≈); at the earliest after about one day
    (month) or twelve days (year).

Tiles have a fixed size: four per row, two on narrow screens. Consecutive tiles form a grid, an area in between starts a new row. The backend calculates the values
from the same reports as the consumption pages. Values for today come with every update; the overview loads monthly and yearly values when it is opened and then every
five minutes, and the backend keeps these reports for the same time. If a value is missing, the tile shows "—" instead of an estimate. At most 24 elements are possible,
each tile only once. If the stored layout cannot be read, the default layout appears and the backend logs the error until a new layout is saved.

### Home battery: history and EOS plan

The coloured timeline shows past and planned operating modes; the colours and the legend stand for the EOS mode. Planned sections are named after what the battery does
according to the forecast (PV charging, grid charging, covers the house, holds its charge), divided by the hour if this changes; tapping a section also names the EOS mode.
`NON_EXPORT` (only "do not export"), for example, appears at night without PV as "Holds charge" instead of PV charging. The same applies to the timeline of the overview. Below
are charging/discharging power, PV production, state of charge and electricity price. Solid lines show measurements, dashed lines the forecast.

![Home battery with EOS mode timeline and curves for power, SoC and price](../screenshots/battery.jpg)

<details>
<summary><strong>Electric car: charging power, charging goal and forecast</strong></summary>

The vehicle view first answers whether the car will be full in time: a ring shows state of charge and goal, next to it are the departure, the energy still missing and what EOS
plans (e.g. "5.4 kWh from PV until 16:00 and 27.5 kWh grid charging from 02:00"). The switches PV surplus charging, fast charging and automatic phases and the collapsed charging
limits take effect immediately and report "Saved".

The EOS charging plan until departure (24 hours without a departure) shows the state of charge curve with the target time, a timeline you can tap with the sections PV surplus, home
battery, pause, grid charging and goal reached, and a list with power, phases, energy, price and costs per section. Below, it compares the costs of the plan with charging immediately
at full power (≈, with the PV share from the forecast). Grid electricity is valued at the price of the respective interval, PV and home battery energy at the feed-in tariff. The
backend derives the sections from the EOS forecast; an interval counts as grid charging if more than half of it comes from the grid. The rest is covered by the forecast PV surplus
above the house consumption, and anything beyond that comes from the home battery. The interval is named after the larger of these two sources. If EOS plans to charge the car from the
home battery in the evening without PV, for example, the section appears as home battery and not as PV surplus. Consecutive grid charging intervals only form one section if their power
is about the same (difference of at most 200 W or 5 %). If EOS changes the charging level, a new section begins. Power and phases in the list thus correspond to what the wallbox does in
this section.

If fast charging is on, the plan is "overridden". Fast charging ends at its own target SoC, not at the goal of the charging plan; once it is reached, "Fast charging target reached" is
shown and only the grid charging from the EOS plan still applies. If the wallbox reports an error, the plan is "suspended"; in read-only mode it is for display only. Without an EOS curve
for the vehicle there are no sections and no cost comparison.

The **Charging goals** appear as compact rows with target SoC, time and next departure; the goal that determines the plan is highlighted. **Edit** opens the details, new goals start
opened, **Save** applies all goals. Below follow EOS charging modes, wallbox power, PV production, SoC and import prices.

An existing EOS SoC forecast is shown even if only one vehicle is managed, including its own SoC chart in the common car overview. Without a matching EOS curve the current valid SoC is
continued for the next 24 hours. If PV charging is enabled, the backend can estimate a rise up to the PV target from available PV and house load forecasts, and for fast charging a rise at
maximum charging power up to the charging goal. The estimated charging power then also appears in the power chart: 0 kW as long as no charging is expected (vehicle not connected, goal
reached or too little PV surplus), otherwise the expected power; with several vehicles the total charging power sums the vehicles if there is a value for all of them. Without a PV forecast
for an interval the power stays empty. Estimates are only made if vehicle charging control is enabled, because otherwise nobody controls the wallbox by these modes. The display distinguishes
EOS forecast and local estimate; current measurements and control do not depend on it. An EOS curve that is permanently 0 % is treated as an implausible placeholder if the vehicle SoC is
known to be positive. The substitute curve then begins at the current SoC and takes available PV surplus forecasts into account.

![Electric car view with state of charge, charging switches, charging plan, charging goals, charging modes, wallbox power, SoC and electricity price](../screenshots/vehicle.jpg)

</details>

<details>
<summary><strong>PV & weather: forecast and what EOS does with it</strong></summary>

Current PV power and weather, an hourly bar with the weather above the expected PV yield, day cards for three days and the consequences for battery, export and car. The previous power history is
available through **History & charts**.

![PV & weather with hourly forecast, day cards and the section on what EOS does with it](../screenshots/pv.jpg)

</details>

<details>
<summary><strong>Forecasts: what EOS expects and how accurate it was</strong></summary>

The page **Forecasts** (menu item next to the overview) shows forecast, measurement and plan side by side: PV generation with the learned corrections, consumption with its usual variation, the
electricity price (as a chart and as an hourly grid with the cheapest hour of each day; later hours marked as estimated are hatched), the battery with plan and grid charging windows, the weather and
the heating plan. The look back can be set to one, three or seven days; tables show for each past day how far off the forecast was. The heating tab shows the current and the next absence entered in EOS
("Away until Fri 18:00") and, if the last planning run planned no heat, the reason.

The overview consists of one card per area (electricity price, PV generation, consumption, battery and plan, weather, heating), each with a sentence on the most important statement where there is
something to say (for example the cheapest hours or the best day) and the current value next to the title. The axes carry units (1, 2, 3 kW; 0, 50, 100 %), with hour marks and weekdays below; the highest
and lowest value are shown with the time directly at the point, never at every point. The electricity price is shown as hour bars in three levels: cheap (lower third of the hours shown), medium and expensive
(upper third). The two boundaries are drawn as dashed lines with their value; they apply to the hours shown, including past and estimated ones, and therefore shift with the look back. If the price does not
change, there are no levels. Below each day, PV and consumption show the daily total in kWh (past days measured, coming days as a forecast; a day the forecast does not fully cover has none) and the weather the
lowest and highest temperature. With many days, such as a look back of seven days on a phone, only the weekday and the total without a unit are shown; the legend then names the unit. For the battery, coloured
sections show when it is charged from the grid and when with PV, and the sentence names the next block in which the plan charges from the grid. A card only appears if EOS has data for it; the charts of the tabs
stay unchanged.

With a battery in EOS (optimiser OHMRAKEL42, from EOS 0.4.1), the overview and the battery tab also show the card **Value of the battery charge left**: at the end of the plan there is energy left in the battery,
and it is not worthless because it later replaces grid import. The card shows how much the charge saves afterwards compared with an empty battery (in euros), plotted over the charge in kWh, with a marker at the
charge the plan leaves at the end, and the average in ct/kWh. A sentence says that every further kWh is worth a little less, but only if the curve becomes clearly flatter. The savings are shown next to it as the
figure "Value of the charge left at the end of the plan". The credit EOS calculates with is deliberately not shown as a value here: it also contains the electricity costs after the end of the plan and can be
negative. Without a battery, or with an EOS without this information, there is neither card nor figure.

In the overview, a collapsed list **How does this add up?** is below "What happens when?": it shows in simple words what EOS calculates the value of the plan from, without the parts that are zero: electricity
costs until the end of the plan, with a battery the electricity in the outlook after the end of the plan and the value of the battery charge at the end of the outlook (with a minus), and surcharges (such as for a
missed charging goal of the car). With a fixed price for the remaining charge it appears as one line "Value of the charge left in the battery". Everything after the end of the plan and credits and surcharges are
calculation values that steer the plan, not money that changes hands. Parts this version cannot name yet are collected as "Other parts" so that the lines match the total.

The page only shows what your own EOS supplies and needs nothing special: a system with only a PV forecast sees the overview and the PV tab. Areas EOS does not have stay as greyed-out tabs; a click names the
reason in one line, such as "EOS has no battery set up." or "EOS has no PV meters set up, so the comparison with the measured generation is missing." Only the price range with uncertainty band, the heating plan
and the learned PV corrections require certain EOS providers (see [EOS compatibility](../EOS_COMPATIBILITY.md)).

The data comes from the EOS endpoint `GET /v1/prediction/overview`. The integration reads it in the backend and keeps the answer for five minutes; the browser never talks to EOS itself. An EOS without this
endpoint leads to a note on the page; everything else works as before. What the page states from it is also decided by the backend: the boundaries of the three price levels and the level of every hour, the
cheapest window, the price by days and hours with the cheapest hour of each day, the savings of the remaining charge and the lines of the cost split with their total, and the lowest and highest hour still to come.
The panel only words, formats and draws them. On the day of the clock change in autumn, the hourly grid has one cell with the average for the double hour (2 am), which the tooltip points out; in spring the cell of
the missing hour is left out. If the backend cannot read the price data from EOS, only the price levels and the grid are missing and the forecasts stay (identifier `price_facts`, see
[LOGGING.md](../LOGGING.md)).

</details>

<details>
<summary><strong>Reports: consumption, origin and costs</strong></summary>

Every report has day/month/year, a key statement, four figures, the history by origin, Prices & costs, "Where did the power come from?" and "Worth noting". The price above the cost breakdown is the
energy-weighted average of PV, battery and grid for the chosen period. The sources keep their respective prices. The month view shown contains the values recorded since 9 November.

![Monthly report of the house consumption with average price of all sources and breakdown of the battery origin](../screenshots/usage.jpg)

</details>

<details>
<summary><strong>Grid monitor (Alpha)</strong></summary>

Tap **Grid** on the overview and expand **Grid monitor** in the **Grid & feed-in**
report. You can also open it under **Grid & tariff**. The monitor is read-only and
does not affect EOS optimisation or device control.

**Voltage sensors.** Check the automatic selection or choose one to three sensors at
the grid connection (one per phase, measured to neutral in V). Select **Show history**
to save the selection in this browser. The timeline uses five-minute statistics from
the Home Assistant Recorder for the seven days up to the last completed quarter-hour.
If you see gaps, check that the sensors are enabled and provide statistics.

**Grid status.** The voltage index compares each quarter-hour mean with the first six days.
−2 and −1 indicate unusually low voltage, +1 and +2 unusually high voltage.
At 0, the voltage is within the usual range at your connection. The thresholds
are the 1st, 5th, 95th and 99th percentiles. The index requires at least 461 of 576
reference values and a difference of at least 0.2 V between the 5th and 95th percentiles.
Otherwise it stays blank. Grid frequency in Hz does not affect the index.
The displayed limits refer to 230 V and 50 Hz. The EN 50160 lines are for guidance only.

- With three phases and grid power (W or kW), the monitor uses large changes in load
  to estimate how much your own imports or exports affect voltage. If later readings
  confirm the adjustment, the dashed line shows measured voltage and the solid line
  adjusted voltage. Otherwise the index uses measured voltage. Open **Calculation**
  to inspect the method and thresholds.
- Open **Events** to compare consecutive five-minute readings. This requires all
  three phases and grid power. By default the voltages must change in the same
  direction by at least 1 V each and
  2 V on average, with a change in total grid power of at most 200 W. Voltage can
  step even when the index is 0. A match proves neither a transformer tap change
  nor an overload. Averaging can hide brief changes.
  Open **Index & KIT · Home Assistant · 5 min** to compare index levels before,
  during and after the matches. The timestamp identifies the second interval.
  One step may produce several matches. Under **Before**, each following quarter
  with at least one match counts once. Only following quarters with three valid
  transitions are included. This also shows how often an unusual index level is
  followed by no detected step.
- **Scientific analysis** compares readings from the same quarter-hours and shows
  recurring patterns (Fourier) and shared changes across phases (PCA). The index row
  uses adjusted values only. PV output and import prices come from the sensors
  configured for them. The price is the last recorded state before the interval ends,
  at most one hour old. Missing readings stay blank. Correlation does not establish cause.

**Tap changes? · 1 min** reads minute data from a Shelly Pro 3EM on demand. The grid
power sensor must measure this meter's total active power. Enable phase voltage sensors
A, B and C in Home Assistant. All four sensors must provide readings. The monitor
uses the Shelly integration's registry entries regardless of language or entity names.
This requires local HTTP read access on port 80 at a private IPv4 address without
authentication. The five-minute timeline remains available without this access.
The first weekly download may take a few minutes.

The separate example under **Index & KIT** uses data from
[Marvin Dorn et al., KIT, 2026](https://doi.org/10.5281/zenodo.22826984), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The chart shows one minute of selected channels, averaging 100 ms samples over each
second and expressing changes relative to the median of the first ten seconds of
each channel. The 400 V trace uses the three-phase mean.

</details>

<details>
<summary><strong>Total report: average price and base fee</strong></summary>

The total report breaks down grid import, direct PV consumption and battery energy by origin. Base fee and feed-in credit are separate items; they are not part of the average price of the energy consumed. A daily
base fee is shown with up to six decimal places. The calculation uses the amount entered without this rounding.

![Total report with costs, daily base fee, costs by origin and savings](../screenshots/costs.jpg)

</details>

<details>
<summary><strong>Tariff settings: monthly or daily fee and fixed price per kWh</strong></summary>

Under **Settings → Costs → Grid tariff and base fee** every change of tariff gets an entry with **Base fee from**. The amount can be a monthly or daily fee, also with more than five decimal places. For each entry
you choose between a time-dependent price (sensor, plugin or EOS) and a fixed gross energy price in ct/kWh. The list can contain past and future changes.

Retroactive fixed prices also revalue existing and already discharged grid shares of the battery by their charging days and including battery losses. Charging shares reconstructed from older hourly bookings stay
marked as an estimate. Without a known charging day no tariff beginning later is assumed; an entry without a start also covers these shares. The tariff for EOS planning is still set separately in EOS.

The screenshot shows the change from a monthly to a daily fee and a future fixed price as an example. The amounts are synthetic.

![Tariff list with validity date, monthly and daily fee and fixed energy price](../screenshots/settings.jpg)

</details>

<details>
<summary><strong>Overview on a phone</strong></summary>

The panel adapts to narrow screens. This is the upper part of the overview; the daily balance and more information follow below when you scroll.

<img src="../screenshots/mobile.jpg" width="390" alt="Upper part of the mobile overview with figures, energy flow and navigation bar">

</details>

### Write commands to devices

Many inverters store every changed setting permanently, and this memory only tolerates a limited number of changes. The page **Write commands** (linked from the battery page, from **Appliances** and from the
settings) shows how often the Energiezentrale switches battery, wallbox and household appliances: per hour, day or month, per setting and extrapolated to a year. It only counts and changes nothing about control.
[What exactly is counted](../DOCS.md#schreibbefehle-zählen).

### System check

The **Check** tab (also reachable through the card on the overview and from the settings) opens the **System check**. It looks at the values Home Assistant already stores and shows at the top what the system saves, and below that
four areas:

- **All working?** What stands out (mostly with a picture per finding), what is in order, what cannot be checked yet, and the open notices. It also shows when the solar system was curtailed according to the estimate and what of it
  was presumably not intended, and whether EOS gets its energy meters, each only once; the link of the finding leads to the settings for that.
- **Base load:** what is always running, and what less consumption, feeding in or balcony solar would bring.
- **What if?** What more solar or more battery would have brought, even if it were a loss, with the years until it is paid for, and how much more or less the battery would work.
- **My tariff:** the electricity costs of the house with other tariffs, including what selling at the exchange brings compared with the feed-in payment. The integration loads exchange prices for this only after a click.

The number on the tab counts the warnings of the check and the open notices from the level warning upwards. The check changes nothing on the system. So that it can compare single solar systems, each one belongs in the Energy
Dashboard with its own yield sensor and should carry the same name in EOS.
[What is checked and calculated](../DOCS.md#anlagen-check) (German).

## Panel and native entities

- Animated power flow with PV, grid, house, battery, car and heat pump.
- Detail pages with historical measurements, EOS forecasts, electricity price and mode timelines.
- Native power sensors in **kW**, SoC in **%**, additional car SoC factor **0–1**.
- Native switches for control permission (in total and separately for battery and electric car), PV surplus charging, fast charging and automatic phases.
- Target SoC, PV target, export reserve and control interval as `number` entities.
- Single and recurring departure planning with weekday selection in the panel.
- Estimated car SoC during charging if the vehicle reports no new values.
- Every value a tile of the overview can show, as a native sensor (see below).

### Devices in Home Assistant

Under **Settings → Devices & services → EOS Energiezentrale**, besides the device **EOS Energiezentrale**, every battery, vehicle and household appliance appears as a device of its own, each connected through EOS
Energiezentrale. A battery is named as in the device list, a vehicle as in the vehicle list; the model is the plugin of the battery or of the vehicle's wallbox. A battery set up before the device list existed is
named after its plugin. Inverters without a battery get no device of their own. A new device takes over the area of the device EOS Energiezentrale when it is created. On the page of the integration each of these devices
is in the card of its entry (home battery as a battery, car as a vehicle, dishwasher as a household appliance); only EOS Energiezentrale remains among the devices that do not belong to a sub-entry. If a battery or
vehicle is removed from the configuration, its device disappears with the entities attached to it (such as the sensors of a vehicle in the vehicle list). Battery values and charging settings move to the new device or
to EOS Energiezentrale when reloading and get their previous entity ID back, for example when changing from one wallbox to the vehicle list. Household appliances appear and disappear with their entities immediately when
they are added or removed in the panel; if the stored appliance list cannot be read, their devices and entities stay. A running household appliance cannot be deleted: its entry comes back with device and entities.

The entities belong to the device they describe. Their unique ID and entity ID stay the same; history, statistics and automations are kept.

| Entities (key of the unique ID) | Device |
|---|---|
| Battery charging / discharging (`battery`), battery charging power (`battery_charge`), battery discharging power (`battery_discharge`), battery SoC (`battery_soc`), EOS battery mode (`battery_mode`), EOS battery limits confirmed (`battery_limits_confirmed`), storage control (`control_battery`), battery minimum/maximum SoC (`battery_min_soc`, `battery_max_soc`), battery support for PV charging (`battery_pv_support`), battery-supported PV charging start (`battery_pv_start`), lower battery limit, surplus waiting time and threshold for the PV charging start (`battery_pv_min_soc`, `battery_pv_wait_s`, `battery_pv_surplus_w`) | the battery; with several batteries EOS Energiezentrale, because the values describe the whole battery group |
| Charging power (`car`), SoC (`car_soc`), SoC factor (`car_soc_factor`), EOS mode (`car_mode`), charging status (`car_status`), vehicle charging control (`control_vehicle`) | the vehicle of the only wallbox; with a vehicle list EOS Energiezentrale, because they then combine all vehicles |
| Default/fast charging target SoC (`target_soc`), PV target SoC (`pv_target_soc`), PV surplus charging (`pv`), fast charging (`fast`), automatic phases (`phase_auto`), departure planning (`schedule`), single and recurring departure (`departure`, `departure_time`) | the vehicle of the only wallbox; with a vehicle list the first vehicle with a wallbox, whose settings they change |
| Per vehicle of the vehicle list: charging power, SoC, SoC factor, EOS mode, charging status (`vehicle_<id>_<key>`) | this vehicle |
| Tile sensors range and charging goal (`tile_vehicle:…_range_km`, `…_reached_at`) | their vehicle; with several vehicles, without a vehicle of their own EOS Energiezentrale |
| Per battery of a battery group: state of charge, charging power, discharging power (`<device>_battery_soc`, `…_battery_charge`, `…_battery_discharge`), as its plugin reads them | this battery |
| Tile sensors energy and costs from the battery, "Battery full or empty at" (`tile_…`) | the battery; with several batteries EOS Energiezentrale |
| Tile sensors consumption, costs and savings of a vehicle and the general electric car values (`tile_…`) | this vehicle; the general values with a single vehicle, otherwise EOS Energiezentrale |
| Per household appliance: allow automatic start, status, next planned start, consumption per run, duration (`appliance_<id>_<key>`) | this household appliance |
| Device counters (`counter_<name>`, per vehicle of the vehicle list `vehicle_<id>_counter_car`), see below | charged energy of the wallbox at the vehicle, energy of the battery at the battery, grid and PV at EOS Energiezentrale |
| Solar power, house without car and heat pump, heat pump power, grid import / export, house total, import price, energy control (`control`), PV export reserve (`reserve_w`), control interval (`regulation_interval_s`), EOS plan current, controller fault, device release pending, backup power, all other tile sensors | EOS Energiezentrale |

Without a wallbox the vehicle entities stay at EOS Energiezentrale, without a battery in the device list the battery entities. A vehicle without its own wallbox gets no device of its own.

Entities at the device of a battery or vehicle do not repeat its type: the device page shows, for example, "Charge level", "Charge / discharge", "Control", "Minimum state of charge", "Maximum state of charge" or "Full or
empty at" at the battery and "Charging power", "SoC", "Charging control" or "Cost today" at the car. Home Assistant combines device and entity name into the display name. At EOS Energiezentrale (battery group, totals of the
vehicle list) the names keep battery or vehicle, such as "Battery SoC". Existing entity IDs do not change; only newly created entities get the shorter ID.

On the device page, rarely changed settings are under **Configuration**: battery minimum and maximum SoC, battery support for PV charging, battery-supported PV charging start with lower limit, waiting time and threshold, PV
export reserve, control interval and automatic phases, and for household appliances consumption per run and duration. Technical states are under **Diagnostic**: EOS battery limits confirmed, device release pending, EOS plan
current and the SoC factor for an EOS input. Energy control, storage and vehicle charging control, target SoC, PV target SoC, PV surplus charging, fast charging and the departure remain controls, as does **Allow automatic
start** of a household appliance, which is reset when energy control is turned off; controller fault remains a sensor. Home Assistant does not show entities under Configuration and Diagnostic in the automatically generated
dashboard; they can still be used in your own dashboards and automations.

### Device counters as sensors

If a device plugin reads energy counters (the table under [Energy on time slices (comparison run)](troubleshooting.md#energy-on-time-slices-comparison-run) shows which), there is a sensor in kWh (`total_increasing`) for each, suitable for the energy dashboard. These
sensors are created **disabled**, because many sites already have the same counter from another integration; enable them under **Settings → Devices & services → Entities**. They always show the counter of the device, even if
another sensor is entered for the evaluation. Every battery and every wallbox has its own sensors at its device, a PV inverter one with its name. If the device cannot be reached, the last reading stays, also across a restart; a
device without a counter stays "unknown".

### Tile values as sensors

All values of the overview tiles are also available as sensors at the device **EOS Energiezentrale**, whatever layout you chose (range and charging goal at the device of the vehicle), per period (today, this month, this
year) and per consumer or vehicle, e.g. the heat pump costs this month, self-sufficiency this year, the cheapest grid window or the range of a vehicle. In addition, the total for the house is available as current power including
car and heat pump.

- **Enabled** are savings (today, month, year), costs, net electricity cost, self-sufficiency and feed-in credit of the current month, avoided CO₂ (month, year), PV today, PV forecast tomorrow, cheapest grid window, battery
  full/empty at, and range and charging goal per vehicle. All others are created disabled and can be enabled individually under **Settings → Devices & services → Entities**.
- Amounts of energy and money for a period are sums that are reset at the beginning of the day, month or year (`state_class: total`, `last_reset`); they are suitable for statistics. Rates and average prices are measurements;
  points in time (grid window, battery full/empty, next EOS event, charging goal) are timestamps.
- Secondary values are attributes, such as the export with the grid import, the current price with the grid window, or the savings of the car with the savings without the car.
- The costs for yesterday, the previous month and the previous year show the whole previous period; the cost forecast is an extrapolation (at the earliest after about one day or twelve days).
- **Full or empty at** at the battery shows the minute and only changes if the forecast shifts by at least 5 minutes or changes between full, empty and unchanged; if the time has already been reached, it stays instead of
  following the clock. This avoids an entry in the logbook of the battery with every update.
- Values for today and current values follow every update. The backend only calculates monthly, yearly and comparison values for enabled sensors, in the background every 15 minutes and outside device control; a newly enabled
  sensor gets its value with the next update.

The entities are registered by their unique ID. You find the entity IDs actually assigned at the respective device (see [Devices in Home Assistant](#devices-in-home-assistant)). Existing helpers are not overwritten. If needed,
change an existing EOS SoC input to the new native car SoC factor.

General settings for costs/accounting, home battery, PV charging start and control interval are in the panel under **Settings**. Vehicle charging options and charging goals are in the detail view **Car**. Native entities
complement them for individual parameters. You find the commissioning settings under Devices & services → EOS Energiezentrale: devices on the page of the integration, everything else under **Configure**. After a change the
integration is reloaded; household appliances change without reloading. The stored control permission is kept and becomes active again after the input data has been checked.

The panel is reserved for administrators and uses the existing HA login. It uses the existing HA web server and no embedded token. Only the optional OCPP plugin opens a port of its own for the connection of the wallbox. By default
the language follows Home Assistant; English is the fallback.

## Interactive energy charts

A click on **Energy** in the middle of the power flow diagram opens all available energy flows. Battery and vehicle charts also contain the PV measurements and the PV forecast. Moving the mouse or tapping shows values and measuring
times; the same selection works with Tab and the arrow keys. History is solid, forecast dashed. Missing data stays a gap. The total house forecast contains car and heat pump and is labelled accordingly.

## Power rings in the power flow

The outer rings for PV, battery and electric car show the current power as a linear share of the reference power: they start at 12 o'clock and fill clockwise, and 25 % is a quarter circle. The rest of the ring is dark. Battery and car
SoC stay visible separately inside the symbols.

The car is shown from the side. As with the battery, the SoC shows five vertical bars in steps of 20 %; the percentage can also be read. At 0 % all five bars are empty, and if the SoC is unknown they are hidden. The same display applies to
every car separately in the vehicle cards.

- **PV:** Set the reference power under **Configure → Limits → PV reference power for the ring (W)** (`pv_peak_w`, default 10000 W). This changes no control limit.
- **Battery:** Relative to the maximum charging or discharging power of the integration, depending on the current direction of flow. The ring shows power, not the state of charge.
- **Electric car:** Maximum possible charging power from the configured maximum current, at most 11 kW. A fixed number of phases is taken into account, for a single-phase vehicle (`max_phases` = 1) one phase; with several vehicles their
  reference powers are added.
- **Heat pump:** Optionally choose an entity for the load (`heat_load_entity`) and the scale (`heat_load_scale`: `percent` for 0–100, `factor` for 0–1) under **Configure → House measurements**. Without an entity the previous ring stays unchanged.
  Invalid values are not interpreted as 0; if data is missing, the power ring stays dark. This is display only, so the longer display buffer applies, not the shorter control limit.

### Weather in the energy flow diagram

Under **Settings → Devices & services → EOS Energiezentrale → Configure → House measurements** you can choose an optional `weather.*` entity. The diagram shows its current weather and temperature (°C, °F or K). Without a choice, the first
available weather entity in alphabetical order is used; without a weather entity the display stays hidden. Values that are unavailable or were not reported for more than an hour appear as unknown, not as 0 °C. The weather display has no
influence on energy control or the EOS forecast.

A click on the weather symbol or the PV node opens the view **PV & weather**. At the top are the current PV power, today's yield, the expected rest and the forecast for tomorrow. Below follow the current weather with cloud cover and a
comparison of the current PV power with the forecast, an hourly bar until the end of the next day with weather, temperature and cloud cover above the expected PV yield per hour, and day cards for today, tomorrow and the day after. The
backend combines hours without PV yield into a night block with the lowest temperature; hours without a PV forecast stay visible and do not count as night. Tapping an hour shows weather, precipitation, probability of rain and PV yield. The
day cards show one expected value, not a range. If the hourly weather forecast only begins with the next full hour, "Now" shows the current weather. The bar reloads when the PV forecast changes, at the latest every 15 minutes; until the
new forecast is there, the previous display stays.

**What EOS does with it** summarises the next 24 hours: considerably less or more sun tomorrow (below 50 % or above 150 % of today), battery is filled by PV, battery charges from the grid (period, energy, average price), export of PV surplus,
and vehicles charging from the grid or with PV. The backend derives these statements from the EOS forecast and the charging plan; every line leads to the matching view. Links lead to **History & charts** (the previous PV detail view) and to
**Grid & feed-in**.

The weather source must support the **hourly** Home Assistant action
[`weather.get_forecasts`](https://www.home-assistant.io/integrations/weather/#action-weatherget_forecasts). Daily forecasts are not converted to hours. The request reaches 72 hours ahead, only happens when the view is opened or after a new PV
forecast, and is cached for five minutes. The selected weather entity is not replaced by another source. Temperatures use the HA unit; precipitation is shown in mm. Unknown values stay gaps; in particular, missing precipitation does not
mean 0 mm. The PV bar also works if the weather fails; the reason is then shown above the bar.

After updates the view loads a missing module on demand with the version of the running panel, even if the browser still uses an older start script. If loading fails, the panel stays usable, a browser note appears and opening the view again
retries. If UI files are still incomplete, update the integration completely and reload the panel.
