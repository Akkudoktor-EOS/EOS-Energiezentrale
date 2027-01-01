# Devices

Connecting batteries, inverters, wallboxes, vehicles and household appliances.

[Home](../../README.md) · [Installation and setup](setup.md) · Devices · [Control](control.md) · [Consumption and costs](costs.md) · [Panel](panel.md) · [Check measurements and fix problems](troubleshooting.md)

Reference pages directly under `docs/`, such as the plugin page, are still in German.

## Hardware: Fronius battery and NRGkick

The direct Fronius Modbus plugin supports up to eight inverters with their own IP addresses, ports and unit
IDs. Batteries can be connected to one or more of them; pure PV inverters are only read. PV and AC power are
summed over all devices, the common grid meter is read once. Several batteries appear as one common battery
with capacity-weighted SoC, while control respects the individual SoC limits. The total capacity and the
configured total power budgets are passed to the existing EOS battery resource. Setup and a JSON example are
under [several inverters and batteries](../PLUGINS.md#mehrere-wechselrichter-und-batteriespeicher).

For **NRGkick Gen2** there is the plugin **NRGkick Gen2 local JSON API** (`nrgkick_local`). It reads and
controls the NRGkick directly through its local API, so no additional HA wallbox sensors or control entities
are needed. Enable the JSON API in the NRGkick app and enter the local API address in the plugin. The existing
HA plugin `nrgkick` remains available. Setup, optional login and phase switching are described under
[NRGkick local](../PLUGINS.md#nrgkick-gen2-direkt-über-die-lokale-json-api).

A **mobile charger on a switchable socket** (such as a Juice Booster behind a switchable DIN rail module) is
controlled by the plugin for a switchable socket (on/off, fixed charging current, `switched_socket`). It only
needs a switch and a power sensor, plus the current set on the charger and the number of phases as fixed
values; control only switches it on when the full power is wanted and possible. Details under
[switchable socket](../PLUGINS.md#schaltbare-steckdose-einaus-fester-ladestrom).

**OCPP 1.6J wallboxes** can connect directly with the plugin **OCPP 1.6J – direct connection** (`ocpp`). The
plugin runs its own WebSocket port; no additional OCPP integration is needed. Setup, login, automatic
configuration of the wallbox and requirements are under [OCPP direct](../PLUGINS.md#ocpp-16j-direkt-anbinden).

Adapter, current and phase limits determine the maximum charging power sent to EOS. If the NRGkick cannot be
reached or no vehicle is connected, the car is greyed out and vehicle planning is disabled. The battery and
other vehicles can still be controlled. An unconfirmed charging stop stays visible as a notice; on reconnecting,
charging limits and the stored schedule are applied.

As an alternative to controlling Fronius through additional HA entities, you can choose the battery plugin
**Fronius GEN24 direct Modbus TCP** (`fronius_modbus`). It controls the GEN24 directly and also reads SoC and
charging/discharging power over Modbus. No additional battery sensors are needed. Setup, the definition of DC
power and the return to automatic operation are described in
[hardware plugins](../PLUGINS.md#fronius-gen24-direkt-über-modbus-tcp).

This plugin can also supply the grid connection power from the primary meter connected to the GEN24 (gateway
unit ID usually 200). Clear the grid sensor under **Configure → House measurements** for this. In general, a sensor
you choose explicitly has priority for measurements; without a sensor, a plugin that can measure the value steps
in. If both are missing, the panel names the missing configuration. A temporary failure of a configured source
is shown separately.

With the plugin `fronius_modbus`, **PV power**, **house consumption** and **grid power** can all stay empty. PV
comes from the PV channels; house consumption is calculated from the sum of the configured AC inverter powers
and the grid meter. Enter further Fronius inverters under `additional_inverters`. With other generators that are
not recorded, use your own house consumption sensor. This refers to current power in W; a cumulative PV energy
meter in kWh is not needed.

Under **Configure → Hardware drivers → Vehicle name** you can name the vehicle, for example `My ID.4`. The
default is **E-Auto** (German for electric car). The name appears in the power flow, on the vehicle page, in the
mode timeline and in the related sensor names. 1–60 visible characters are allowed; existing installations
without this option use E-Auto. The name changes neither the EOS resource ID `ev1` nor the configured source
sensors.

Choose **`fronius`** as the battery driver and **`nrgkick`** as the wallbox driver. The corresponding HA
integrations must already provide the sensors and controls. These two types are currently available in this setup
dialog.

The battery entities (JSON) and wallbox entities (JSON) fields expect a JSON object. If the default entities fit,
this is enough in each field:

```json
{}
```

You can give all assignments or only individual IDs that differ. Use double quotation marks and no comments or
trailing commas. YAML lines such as `soc: sensor.my_sensor` do not belong in these fields.

**Complete battery mapping for Fronius / BYD:**

```json
{
  "mode": "select.byd_battery_box_premium_hv_storage_control_mode",
  "soc": "sensor.byd_battery_box_premium_hv_ladezustand",
  "charge_power": "sensor.fronius_symo_gen24_storage_charging_power",
  "discharge_power": "sensor.fronius_symo_gen24_storage_discharging_power",
  "pv_limit": "number.byd_battery_box_premium_hv_pv_charge_limit",
  "discharge_limit": "number.byd_battery_box_premium_hv_discharge_limit",
  "grid_charge": "number.byd_battery_box_premium_hv_grid_charge_power",
  "grid_discharge": ""
}
```

| Key | Meaning |
|---|---|
| `mode` | Writable Fronius battery control mode as a `select` entity. |
| `soc` | Battery state of charge in percent. |
| `charge_power` | Measured charging power, positive in W or kW. |
| `discharge_power` | Measured discharging power, positive in W or kW. |
| `pv_limit` | Writable PV charging limit in W. |
| `discharge_limit` | Writable discharging limit in W. |
| `grid_charge` | Writable grid charging power in W. |
| `grid_discharge` | Optional writable grid discharging power in W; leave empty if it does not exist. |

The discharging power must supply a plausible value while the battery is actually discharging. The entity name
alone does not confirm the right assignment. The Fronius controls need, among others, the attributes `min`, `max`
and `step` and the unit `W`. Measured power and power limit are different quantities; a `number` limit does not
replace a power sensor.

Example of changing only one sensor; replace the ID with your actual discharging power sensor:

```json
{
  "discharge_power": "sensor.my_measured_battery_discharge"
}
```

**Complete wallbox mapping for NRGkick:**

```json
{
  "power": "sensor.nrgkick_id_4_gesamt_wirkleistung",
  "status": "sensor.nrgkick_id_4_status",
  "enable": "switch.nrgkick_id_4_laden_aktiviert",
  "current": "number.nrgkick_id_4_ladestromstarke",
  "phases": "number.nrgkick_id_4_phasenanzahl"
}
```

| Key | Meaning |
|---|---|
| `power` | Actual total wallbox power in W or kW. |
| `status` | Raw status; the driver treats `connected`, `charging` and `wakeup` as connected, regardless of upper or lower case. |
| `enable` | Charging permission as a writable `switch` entity. |
| `current` | Writable current setpoint in A, with the attributes `step` and `max`. |
| `phases` | Writable number of phases, value `1` or `3`. |

Control in steps of 0.1 A requires that the current setpoint supports this step and reports it as `step`. Device
confirmations are checked after changes.

## Adjusting the maps

Under **Settings → Maps** you find the maps EOS uses to calculate the devices, even without measurements of your
own:

- **Battery** and **vehicle**: charging and discharging efficiency over power (in W or kW; as a C-rate only if the
  capacity is unknown), maximum charging and discharging power over state of charge and temperature (shown in watts
  or as a C-rate). A vehicle uses a battery profile. Newer EOS versions supply the standard vehicle profile
  `generic-ev` for this (AC charging chain including the on-board charger, watt values of the efficiencies based on
  a fixed capacity of 50 kWh); the view then uses it as the standard. An EOS without this profile (0.4.1) applies
  the battery profile `generic-lfp` to vehicles; a note says so and mentions that `generic-ev` needs a newer EOS
  version.
- **Inverter**: efficiency DC→AC and AC→DC separately over power (in W or kW of the rated power) and, if the profile
  has it, the power limit over temperature (collapsed).
- **Heat pump**: COP over outdoor and flow temperature as a heatmap, either an EOS preset (only its name is visible)
  or a map of your own. If your own map has paired operating points (heat output and power input per outdoor
  temperature), EOS calculates with them and ignores the COP table. The view then shows the COP over the heat output,
  one line per outdoor temperature (blue cold, grey around 0 °C, orange warm), with the values on hover or focus and
  all points in a table below. The points can only be viewed, not changed.

To edit, choose a device. Each direction (charging, discharging, DC→AC, AC→DC) has **one chart**: the efficiency in
percent over the power of the device (in W or kW), the line "Your device" and, only if it differs, the standard as a
dashed grey line. The curve is not a line through arbitrary points but the loss model of the device: efficiency =
power / (power + loss), loss = idle + load-dependent losses × power + resistive losses × power². None of the three
parts is negative, so the efficiency stays below 100 %, has exactly one maximum and falls towards small loads. Five
handles at fixed loads (inverter and charger 5/10/25/50/100 % of rated power, battery 0.05/0.1/0.25/0.5/1.0 times the
highest C-rate) can be dragged up and down (or moved with the arrow keys, Shift for large steps), up to 99.9 %. While
you drag, the vertical scale stays still and only adjusts when you let go. The integration then recalculates the model
and the handles snap to the curve.

The axis of a battery ends at the higher of two values: the highest C-rate a device with this curve actually reaches
(maximum charging or discharging power divided by capacity), and the last stored C-rate as long as it is at most 3 C;
all stored points are then in the chart. If the last stored point is above that (the old flat profile ends at 1000 C),
only the real C-rate of the devices counts, or 3 C without device values. A curve without any loss (100 % at every
power) does not exist: an efficiency you enter may be at most 99.9 %, a fit without losses is rejected and the handles
do not go above 99.9 %. A direction stored that way (EOS 0.4.1 writes 1.0 in both directions for an inverter it takes
over) shows a quiet note ("EOS calculates with 100 % here. That is physically impossible. Adjust the curve?") with the
button **Adjust the curve**, but does not stop you from saving other changes.

Saving waits for a fit still in progress (the button shows "Saving …" meanwhile; after ten seconds you are told to save
again) and saves nothing if you have switched devices or discarded the changes in the meantime. A handle that loses
focus sends its movement immediately. If the curve cannot pass exactly through all handles, the largest deviation in
percentage points is shown below. Below that are the three values of the model (**Loss at idle** in W, load-dependent
losses in %, **Resistive losses at full load** in W) to type in, and figures derived from them: best efficiency and at
which power, efficiency at full load and at 5 % load.

A stored map is fitted when it is opened: the stored points appear as small grey points along with the largest
deviation; nothing is changed before you save. The point at power 0 is not used (the efficiency is not defined there),
and the view says so. The grey points are only called "Stored points" if they really are stored; with a known efficiency
that scales the curve they are called "Stored points, scaled to your value", and if the value replaces the curve with a
constant there are no points. Nothing can be fitted from fewer than three different powers; the view says so and offers
to define the curve yourself, starting from the stored efficiency (constant, so only a load-dependent loss of 1/η − 1).
The curve is stored as points with linear interpolation (`interpolation: linear`), a format EOS already knows. There are
only as many points as the straight lines need (10 to 47 for the standard curves): close together at the bottom where the
efficiency falls steeply, far apart in the flat part, and within 0.05 percentage points of the model everywhere. Fewer
points keep EOS fast.

The limit maps (maximum power over state of charge and temperature) and the COP heatmap of the heat pump remain tables.
The integration checks them against physical rules: power never negative, zero outside the cut-off limits, first rising
and then falling over temperature, charging power not rising with an almost full battery, discharging power not falling
with an almost empty battery; COP above 1 and at most the Carnot value `(T_flow + 273.15) / (T_flow − T_outdoor)`, rising
with the outdoor temperature and falling with the flow temperature. For a limit map a note appears and nothing is changed
silently; **Make consistent** lowers exactly the impossible values (never raises any). A COP above the Carnot value is
already limited to the Carnot value while you type, and the view says so.

The curves EOS supplies for a profile apply **before adaptation to the device**; the view, however, always shows what EOS
uses for this device, including a known efficiency. The base of the device is shown in one line ("Base: …" with a link to
change it); a change only takes effect with **Save**. File names and values that EOS combines from device and profile are
under **Advanced**.

If you know the efficiency of the device (for example 94 % for a vehicle with 11 kW), enter it in percent below the curve
concerned; EOS stores it as a fraction in `profile_adjustment` of the device. If the profile has the field
`scale_efficiency_curves`, EOS converts the profile curve so that it gives exactly this value at the highest power of the
direction (before temporary throttling); the view shows the converted curve as "Your device". Without the field the value
applies as one efficiency for every power. **Remove value** brings the profile curve back. For the inverter, 0 % for the
AC→DC efficiency turns off charging from the grid.

A **curve you draw yourself** applies exactly as drawn when you save: the known efficiency of the device for this
direction is removed, because EOS would otherwise scale the points with it or replace them with a constant; a sentence in
the save message says so. The profile (including `scale_efficiency_curves`) and the other direction stay unchanged, and a
0 for charging from the grid stays because it is a switch. If you later do enter a value for your own curve, the view warns
that it scales the curve again. The **own consumption at idle** of the inverter (`standby_power_w`, 13 W by default) is an
estimate for idling without PV; if it is already part of your house load, enter 0 W in an adjustment of your own.

Another **constant value** at the device that replaces a curve (such as `dc_to_ac_efficiency_curve`) is shown; if you change
the curve of the inverter, it is removed when saving, otherwise only at your explicit request.

**Save** never writes to a standard and never to a curve another device uses: a separate copy is then created
automatically (its name is under **Advanced**) and assigned to this device only. If other devices use the same curve, the
view names them ("This curve is also used by: … Change it for all?") and only changes it for all if you turn on the switch.
A copy used only by this device is overwritten in place. EOS checks the document; it is only assigned to the device after
its answer, and if it is rejected your input stays and the message from EOS is shown below the note. A file of your own that
replaces a standard of the same name can be removed under **Advanced** with **Remove own file** (`DELETE /v1/profile/…`)
after a confirmation that names all affected devices; the standard then applies again. **Reset to standard** assigns the
standard to the device again without writing a curve. **Discard** undoes the changes. Nothing is written when opening or
switching the view; unsaved changes are kept when you switch between settings areas, and switching devices asks first.

As with the [battery limits](control.md#passing-battery-limits-to-eos), saving also works in **read-only mode**: it changes
the configuration of EOS, not the control of the devices. Note that a map changes the calculation of EOS for all following
runs. (A constant `WRITE_NEEDS_CONTROL` in `bridge/profiles.py` can tie saving to the control permission; changes can then
only be tried out in read-only mode.) Functions missing in EOS are listed in
[EOS compatibility](../EOS_COMPATIBILITY.md).

## Hardware and data

Included drivers: **Fronius GEN24 / BYD through callifo/fronius_modbus** and **NRGkick**. Generic driver contracts and
registries make further devices possible. Entity assignments can be overridden for each device under **Reconfigure →
Measurements**. See [setup and operation](../DOCS.md) and [contributing](../../CONTRIBUTING.md).

InfluxDB 1.x is optional and only read. Home Assistant installs the runtime dependency `holidays==0.108` for determining
public holidays locally; the calculation needs no external calendar service.

## Optional consumers

New setups start without an electric car and heat pump. In the options of the integration, choosing a heat pump sensor
enables the heat pump; an empty field removes it. For the electric car choose the wallbox type `nrgkick` under hardware, or
`none` to disable it. Without these consumers, their nodes, lines and detail navigation disappear from the power flow. The
house consumption only takes configured consumers into account. A sensor that is configured but has failed, however, remains
a missing measurement. Existing setups keep their previous settings.

Without an electric car or wallbox (`none`) the EOS vehicle resource may stay empty. There is then no vehicle planning,
vehicle synchronisation or SoC publishing; PV, house consumption, battery and a configured heat pump continue
independently. Once a vehicle is configured, it needs a valid EOS resource of its own; vehicle and battery resource must
differ.

## Adding and scheduling household appliances

Under **Appliances** in the panel you add dishwasher, washing machine, dryer, hot water, pumps and other appliances with a
fixed program. EOS finds the cheapest time in the permitted time window for every run and takes it into account for battery
and vehicles. This needs EOS 0.4.0 or newer; nothing has to be set up in EOS itself.

| Setting | Meaning |
|---|---|
| Consumption per run, duration | Energy of one program and its duration in steps of 15 minutes, at most 23 hours |
| May run from / Finished by | Permitted time window, also over midnight; equal times mean all day |
| When to schedule? | **only on request**: one run per click on **Schedule** (or turning on **Schedule run**); **every day**: one run per time window |
| Switch, start button or program selection | Assigned entity: `switch`/`input_boolean` (e.g. socket), `button`/`input_button` or `select` (program selection, see [Appliances with program selection](#appliances-with-program-selection-home-connect)). Empty: EOS only plans, you start by hand |
| Power sensor | Optional: a socket is only switched off after the duration when the appliance has used less than 5 W for five minutes |
| Start automatically at the planned time | Explicit permission per appliance, off at first |

Eight appliances are possible. After a change, the time appears with the next EOS run.

Every household appliance is also a device in Home Assistant (see
[Devices in Home Assistant](panel.md#devices-in-home-assistant)) with these entities; they show and change the same stored
settings as the panel:

| Entity | Meaning |
|---|---|
| Schedule run (switch) | Schedules a run or takes it back. On as long as a run exists, also a failed one (turning it off deletes it). If the appliance is already running, turning it off is refused and nothing is switched; only a run without an assigned entity is ended by turning it off. Available only with **only on request** and not when EOS is planned from outside. |
| Allow automatic start (switch) | The permission **Start automatically at the planned time**. Only changes the permission; a scheduled run and its EOS time stay. Without an assigned switch or button, turning it on is refused. Turning it off takes back an automatic switch-on command the switch has not confirmed yet; a run started by hand or already running continues. |
| Status (sensor) | `off` not scheduled, `waiting` waits for the EOS plan, `planned`, `due` planned time reached, `starting`, `running`, `stopping`, `failed` start not confirmed, `missed` time window missed |
| Next planned start (timestamp) | Start of the run EOS plans, never before the beginning of the time window; the planned end is in the attribute `end`. Unknown without a planned run and as soon as it has started. |
| May run from, Finished by (time) | The time window. A change plans the run again like an edit in the panel and is refused while the appliance is running. |
| Program (selection, only with a program selection) | The program EOS starts: the options of the assigned selection with the names Home Assistant knows for them; the option is stored. See [Appliances with program selection](#appliances-with-program-selection-home-connect). |
| Consumption per run (kWh), duration (min) | As in the panel; the duration in steps of 15 minutes. A change plans the run again like an edit in the panel and is refused while the appliance is running. |

With these you can operate an appliance on your own dashboard, for example as a card (Home Assistant
shows the entity IDs on the device page):

```yaml
type: entities
title: Dishwasher
entities:
  - entity: switch.dishwasher_schedule_run
    name: Wash today
  - entity: time.dishwasher_finished_by
  - entity: select.dishwasher_program
  - entity: sensor.dishwasher_state
```

For an appliance at a fixed time, such as a sauna, set start and end once to match the duration (for two hours, for
example, **May run from** 18:00 and **Finished by** 20:00), with the two entities or in the panel. After that,
**Schedule run** ("sauna today") and **May run from** ("sauna at") are enough; the end moves along with the start.

- **Changing one time:** An entity changes only one time; the other one moves along if only that makes sense.
  If the window is all day (or at most 15 minutes shorter), the start stays open: from 00:00–00:00, "Finished by 07:00"
  makes 07:15–07:00, that is from now on and finished by 7 o'clock. If the window is all day and you change the start,
  the end lies eight hours later (for long runs: duration plus 15 minutes) and can be changed afterwards: from
  00:00–00:00, "May run from 22:00" makes 22:00–06:00. If the window is exactly as long as the duration
  (a fixed time, e.g. 18:00–18:30 for 30 minutes), a new start or a new duration takes the end along (start 20:00 gives
  20:00–20:30), a new end only widens the window. If the duration no longer fits, the other time moves along.
- **Equal times through entities:** Setting one time to the other does not turn the window into all day. Starting
  from 08:00–18:00 each time (two hours of duration), **May run from** 18:00 gives 18:00–20:00, and **Finished by**
  08:00 gives 22:00–08:00 (as long as before). Only the panel turns a limited window into all day: there you save
  both times together, and equal times still mean all day.
- **Fixed time without a switch:** If an appliance has no assigned entity and its window is exactly as long as the
  duration, the run counts as started at the set time and ends after the duration, so that EOS plans with it. Nothing
  is switched.
- **Permission:** Automatic start applies per appliance, regardless of whether battery and wallbox are controlled. If
  control is turned off as a whole, the automatic start of all appliances ends too and has to be turned on again for each
  one. A running appliance is not interrupted, but a start not yet confirmed is taken back. In backup power operation no
  appliance starts by itself.
- **Start:** Switching only happens according to an EOS plan at most one hour old for exactly this run, and only if the
  assigned entity is available. An appliance only counts as running when its switch reports "on"; until then the command is
  repeated for five minutes. A button counts as pressed if Home Assistant shows its new time of pressing within one minute
  (`unknown` does not count). It is never pressed a second time automatically; instead the panel asks you to check the
  appliance.
- **Grid import limit:** An automatic start waits until the average power of the appliance (energy divided by duration) still
  fits below `grid_limit_w`; battery and vehicles make room for it. If the appliance needs more than the whole limit, it only
  starts with PV surplus and holds nobody back until then. If there is no fresh grid measurement, it waits as well. If no
  grid meter is set up at all, there is no check. Starting by hand is always possible.
- **End:** After the duration the switch is turned off until it reports "off". With a power sensor the run may take up to
  twice the duration, even if the sensor fails or reports nothing for more than ten minutes. A sensor that only reports
  changes may thus extend the switching time; the appliance itself has long finished by then. Switching the appliance off by
  hand ends the run.
- **By hand:** **Start now** within the time window counts as the planned run, outside it as an additional one; the next daily
  run then stays.
- **Missed:** If the last suitable start time is more than five minutes in the past, nothing starts any more. A run started
  within this time ends correspondingly later than "Finished by".
- **Restart:** While Home Assistant is not running, nobody switches anything off. After the start a running appliance is
  monitored again. End running appliances before you disable or remove the integration.
- **Not selectable** are switches of the Energiezentrale itself and switches of a configured wallbox.
- **Socket:** The appliance must continue by itself after the power is switched on. It is best to start the program and then
  switch off the socket.

### Appliances with program selection (Home Connect)

Dishwashers, washing machines and dryers from Home Connect cannot be started with their power switch: it (`switch`, key
`power`) only turns the appliance on and does not start a program. Instead, EOS selects and starts the program through the
selection for the active program (`select`, key `active_program`). This is kept general: any program selection can be
assigned this way, and Home Connect is the first one the detection knows.

1. **Allow remote start on the appliance** (Home Connect: the remote start button on the appliance). Home Assistant shows the
   permission as a binary sensor; whether it expires after a run, when the door is opened or after some time is decided by
   Home Connect. EOS only starts while the sensor is "on".
2. **Add the appliance:** Under **Add household appliance** (or in the panel under **Appliances**) the setup recognises a Home
   Connect appliance by the keys of its entities, not by the names, so also in another language. The page **Household
   appliance: program** then asks for:

   | Setting | Meaning |
   |---|---|
   | Program | An option of the program selection, e.g. `dishcare_dishwasher_program_eco_50`. The program selected on the appliance is suggested; if none is selected, the field stays empty and is mandatory |
   | Remote start allowed (optional) | Binary sensor, switch or `input_boolean` that is "on" while remote start is allowed (Home Connect: remote start). Empty: EOS starts without this check |
   | Operating state (optional) | Sensor with the state of the appliance (Home Connect: operation state) |
   | Turn on the appliance (optional) | Switch with which EOS turns the appliance on before the start (Home Connect: power, `switch`, key `power`). The detection suggests it. Empty: EOS turns nothing on |
   | States for "ready" / "started" | Separated by commas, as the sensor reports them; for Home Connect `ready` and `run, delayedstart`. Only with an operating state |

3. **Allow automatic start** as for every household appliance; without this permission EOS starts nothing.

Behaviour:

- **Start:** EOS only starts when the appliance allows remote start **and** is ready. Selecting the program is the start: EOS sends
  `select.select_option` with the program. If remote start is not allowed, the panel shows "Allow remote start on the
  appliance"; EOS checks again in every cycle within the open time window and starts as soon as the appliance is ready. This
  is not an error and appears only once per change in the log (notice `appliance_waiting`, see [LOGGING.md](../LOGGING.md)).
  If the time window ends before the appliance was ready, the run counts as missed.
- **Program names:** The panel shows programs as Home Assistant names the options of the selection (for Home Connect e.g. "Eco
  50 °C" instead of `dishcare_dishwasher_program_eco_50`), in the language of the panel: on the appliance card, in the
  suggestion list and below the field **Program**. The option itself is always stored and sent to Home Assistant; if an option
  has no name, the panel shows it unchanged. The names come from the translations of the appliance's integration in Home
  Assistant (`component.<integration>.entity.select.<key>.state.<option>`); a selection without a translation key has no names.
- **Program entity:** It shows the same names in the language of Home Assistant (system language); an option without a name of
  its own or with a name that occurs more than once is shown itself. If the selection offers no programs at the moment
  (appliance not connected) or not the stored one, the stored one stays selected. It also appears when you assign the program
  selection later.
- **Turning on before the start (optional):** If a switch for turning on the appliance is entered, EOS turns on an appliance
  that is off before it starts the program. This only happens if remote start is allowed (without the permission EOS never
  turns anything on), the switch reports "off" and the appliance is not ready, and at most **once per start**. Afterwards EOS
  waits within the open time window in every cycle, without blocking, until the operating state shows "ready" (without an
  operating state: until the switch reports "on") and then starts the program. If "ready" does not come or Home Assistant
  refuses to turn it on, EOS does not repeat the command; the panel says that the appliance was turned on but does not report
  ready, and the log warns once (`appliances_waiting`, reason `power_on_unanswered`). This is not an error, and EOS still
  starts as soon as the appliance becomes ready. EOS turns nothing on before the planned start time. Without the switch
  everything stays as described above. The switch must not also be the start or the switch of another household appliance.
- **Program gone:** If the selection no longer offers the program (different options, appliance not connected), EOS does not
  start; the panel names the reason and the log warns once (`program_missing`). An unavailable selection, sensor or switch (for
  Home Connect an appliance without a connection) counts as the error `entity_unavailable`, as for switches.
- **Confirmation:** With an operating state, the run counts as started as soon as the state shows one of the values for
  "started"; without an operating state, as soon as Home Assistant has accepted the command. If the operating state shows none
  of these values within two minutes, the start is not confirmed: the run counts as failed and the panel asks you to check the
  appliance. As with a button, the command is never sent a second time automatically, because a second start would disturb a
  running appliance. If Home Assistant rejects the command (e.g. because the appliance does not allow remote start), the start
  counts as failed immediately.
- **End:** The run ends after the configured duration, as with a button. Nothing is switched off.
- **Existing appliances:** A household appliance already set up with the power switch of a Home Connect appliance is not
  rewritten. The panel notes on its card that the appliance can start its program itself; to change over, choose the program
  selection under **Edit**.
- **Not checked:** How the Home Connect cloud answers when remote start is not allowed or the appliance is off is not in the
  source code of Home Assistant and was not tested on any appliance. EOS therefore only turns on an appliance that is off if a
  power switch is entered and remote start is allowed, otherwise it waits for "ready" (operating state); without operating state
  and remote start sensor this check is missing. Also not checked: whether the remote start sensor is "on" when the appliance
  is off. If it then reports "off", EOS waits for the permission and does not turn the appliance on; you then have to turn it on
  by hand once or indicate the permission in another way.

The integration creates a separate device in EOS for every run (`<appliance>_<timestamp>`) and removes it afterwards. Household
appliances created by hand in EOS stay unchanged. If `devices/max_home_appliances` in EOS is not enough, the value is raised,
because EOS otherwise rejects the entire plan. EOS can also plan heat pumps with a heating curve; the Energiezentrale does not
create them yet.

## Several vehicles and wallboxes

Under **Integration → Configure → Vehicles and wallboxes** you can add, edit and remove charging points with forms. The previous
single configuration is taken over when you add the first one. Alternatively, there is a JSON list in the hardware settings for
several vehicles and wallboxes. A complete example is in [examples/vehicles.json](../../examples/vehicles.json). `[]` keeps using
the previous single configuration. A list that is not empty replaces the single assignment. Up to eight pairs of vehicle and
wallbox are possible; for each pair give a name, a stable `id`, its own EOS `resource` (e.g. `ev1`, `ev2`), an SoC sensor,
optionally a range sensor (`range_entity`), capacity and the five wallbox entities. The vehicles must also exist in EOS. The
configuration neither creates nor overwrites EOS device definitions.

The backend assigns SoC and charging power forecasts to the matching EOS `resource` by the `device_id` in the EOS optimisation
parameters (`parameters.ev`) or in the result (`ev_obj`). This also applies to a list with only one vehicle. From EOS 0.4.0rc4
(OHMRAKEL42) EOS supplies a curve for every planned vehicle. The GENETIC solution of older versions contains only one EV curve
per run; it only appears for its vehicle. Missing, contradictory or foreign IDs are not replaced by the position in the list or
the first car. For other vehicles, missing forecasts stay empty. Invalid SoC values remain gaps; charging power also needs a
valid capacity and charging efficiency. An SoC forecast does not overwrite current vehicle measurements.

### Which vehicle is at which wallbox?

A vehicle can also be added to the list **without its own wallbox** (plugin **No own wallbox (vehicle only)**). It has no EOS
resource and charges at the wallbox it is assigned to. At least one vehicle needs a wallbox. Every wallbox assigns a vehicle each
time one is plugged in:

1. **Chosen manually** in the vehicle view under **Vehicle at this wallbox**. The choice applies until unplugging; a choice made
   while unplugged applies to the next plugging in.
2. **Detected through the plug sensor**: each vehicle can optionally have a sensor for being plugged in (`connected_entity`, e.g. a
   `binary_sensor` of the vehicle integration). If exactly one vehicle reports being plugged in within the time window before or
   after the wallbox, it is assigned. The window is set under **Limits → Vehicle detection window** (default 300 s, 30–3600 s).
3. **The only vehicle**: if there is only one vehicle, it is always assigned.
4. **Exclusion**: if all other vehicles report not being plugged in or are at another wallbox, exactly one vehicle remains.
5. **Vehicle of the wallbox**: without such information, the vehicle the wallbox is entered with applies, as long as its sensor does
   not report that it is not plugged in.

If several vehicles report being plugged in within the window or no rule fits, the wallbox stays without a vehicle until you make a
choice; until then no vehicle SoC is shown. Until the window has passed, a later vehicle report can still change the result; after
that it stays for this plugging in. The assignment is stored in `assignment.json` and survives a restart. With several vehicles the
Energiezentrale gives EOS the capacity of the assigned vehicle together with the charging limits of the wallbox.

You can also choose **Guest vehicle**, even with only one vehicle. A guest vehicle uses no vehicle sensors, but the charging limits
(current, phases, efficiency, capacity) of the wallbox's vehicle. For a guest vehicle, an unassigned vehicle or a vehicle without an
SoC sensor, only **fast charging** and **PV surplus charging** are possible: both charge until the vehicle stops by itself, without a
target SoC. Charging goals and EOS charge planning are suspended; EOS then receives no charging goal. If the wallbox plugin supplies
a vehicle SoC, all charging modes apply again. The generic wallbox plugin can read an SoC sensor of the wallbox for this (`soc`, in
%); the value only counts while a vehicle is plugged in. An SoC sensor that is entered but currently missing still blocks charging
until a valid value is available again.

With a vehicle list, **Commissioning → EOS connection** shows a separate resource field for each car with its own wallbox, labelled
with its name and stable vehicle ID. Assign `ev1` to the ID.4 and `ev2` to a second vehicle there, for example. The resources must
already exist in EOS and be unique among each other and compared with the battery resource. Changes are stored in the same device list
that is edited under **Devices**. All vehicles use the common EOS API base URL; no additional EOS connections are needed. Without a
vehicle list the field for the previous single configuration stays visible. New vehicles are still added under **Devices**.

In the view of the vehicle (or under **Car** with a vehicle selection), PV surplus charging with a PV target SoC, fast charging with its
own target SoC and automatic phase selection take effect immediately. The list **Charging goals** supports up to 32 entries per
vehicle: a single or recurring departure with time, weekdays and additional public holidays, each with a target SoC and an on/off
switch. Entries can be added and, after confirmation, removed; only **Save** applies the changes. Inactive and expired single goals can
still be edited. The backend passes the next active goal in time to EOS. If two have the same time, the higher target SoC applies.
After it expires the next goal is selected; EOS first has to create a new plan after a change. All times use the configured time zone of
the system. Recurring times that fall into the gap of the clock change are moved to the next existing time; single times that do not
exist are rejected.

**Charge late** (per charging goal): The car is charged from the grid as late as possible so that it does not stand for hours at a high
state of charge. This is gentle on the vehicle battery and mainly useful without a dynamic electricity price, because EOS then has no
reason to charge late. The backend calculates the latest start of charging: energy still missing (target SoC minus current SoC,
capacity, charging efficiency) divided by the charging power, with 15 % reserve and a 30-minute buffer before departure. The charging
power is the confirmed vehicle profile, otherwise the maximum charging current on the phases the vehicle charges with (one phase if the
number is unknown, so that the start is rather too early). Before this time, control holds back grid charging planned by EOS; PV surplus
still charges at any time. From the latest start the car charges at full power up to the goal, even without a current EOS plan, and
continues until the goal is reached. The vehicle view shows "Late charging from …" or "Late charging · charging to the goal". Without a
vehicle SoC, without a known charging power or capacity, and with fast charging, nothing is held back.

**Substitute charging without an EOS plan:** If EOS supplies no usable plan for the vehicle for more than 15 minutes, for example because
a forecast provider such as the weather service has failed in EOS, the Energiezentrale charges for an active charging goal with a
departure itself. It chooses the cheapest times before departure (with a 30-minute buffer) from the EOS price forecast that cover the
missing charging time plus 15 % reserve, and then charges at full power. If prices are missing or the known price times are not enough, it
charges immediately. A notice names this state; with the next valid EOS plan the substitute charging ends. It does not apply with **Charge
late**, fast charging or without a vehicle SoC.

Under **Settings → Calendar** choose your German state and, if applicable, Augsburg as a local special rule. For affected municipalities in
Bavaria, Saxony and Thuringia, local Catholic holidays can be enabled. This choice depends on the location, not on personal denomination.
Without a state, the nationwide public holidays apply. The option in the charging goal adds to the weekdays; it does not exclude holidays on
weekdays already selected. Plans for holidays only are possible too.

Existing single schedules appear unchanged as one charging goal. After the new list is saved for the first time, it replaces the old single
schedule. The native entities for schedule and departure date/time are then unavailable; the list is edited in the vehicle panel. The native
default target SoC then only controls fast charging. Battery limits, PV charging start parameters, export reserve, control interval and
holiday region stay common to all vehicles. The power flow shows every configured vehicle with its own name, charging power, five SoC bars
and its own connection to the Energiezentrale, also with only one vehicle. Clicking the vehicle opens its measurements, SoC and EOS schedule.
Up to eight vehicles are stacked in the diagram, whose height adapts to the number of visible consumers. Vehicles that are not connected or
cannot be reached stay greyed out without a message in the node; the state is available in the tooltip and for screen readers. Unknown
measurements stay unknown. Planned mode changes and the expected time of reaching the charging goal appear for each vehicle with its name in
the list **What happens next**. Each vehicle gets its own native sensors for power, SoC and status. The vehicle ID determines their identity.

All controllers share the same grid connection. Increases in power not yet measured are already reserved; reductions only become free after
measurement. If the budget is tight, the order in the list has priority. When control is turned off, all charging points are paused and the
battery is released. The house power subtracts all measured vehicle powers exactly once.

The EOS solution contains an EV forecast. It is only shown if the stored `device_id` can be assigned clearly to the vehicle. A future curve
consisting only of 0 % has no priority over a known positive vehicle SoC. EOS supplies such zero curves when no vehicle is planned; the local
substitute curve is used instead. Foreign, missing or contradictory IDs adopt no EOS curve. For these vehicles the backend shows a clearly
marked local SoC estimate instead, provided a valid current SoC exists. Without PV charging that can be estimated, it stays constant. A PV
estimate needs a connected vehicle, PV charging enabled, known minimum/maximum power, capacity, charging efficiency and forecasts for PV and
house consumption. It takes export reserve, forecast battery charging and other forecast vehicle loads into account. With several PV vehicles
the remaining surplus is divided conservatively. Missing forecast intervals are not replaced by the current PV power. The estimate is no
promise of charging and is neither used for control nor passed to EOS as a measurement. PV forecast and resource-specific EOS mode plans stay
available. Vehicle history is kept locally from the setup onwards; older individual Influx histories are not loaded here yet.

## Dynamic hardware plugins

**Victron** systems can be connected through the official **Victron GX** integration or **Victron Venus MQTT / HACS**:
[set up the plugin](../VICTRON.md) (measurements and optional ESS mode 2 control). Alternatively, connect
[Victron GX directly over Modbus TCP](../VICTRON_MODBUS.md) without an additional Victron integration or HA sensors.

The plugin for the **go-e Charger over the local HTTP API v2** connects newer go-e Chargers directly through their local API. Charging power,
permission, current limits and optionally phase switching need no additional HA wallbox integration. The API version is in the plugin name.
[Setup and requirements](../PLUGINS.md#go-e-charger-direkt-über-die-lokale-http-api-v2).

For the **Deye SUN-12K-SG04LP3-EU** there is a local connection through a Modbus TCP↔RTU gateway. Measurements need no additional HA sensor
integration; compatible firmware can optionally be controlled through the remote mode with watchdog. The monitoring port must match the hardware
version. [Connection, setup and limits](../PLUGINS.md#deye-sun-12k-sg04lp3-eu-direkt-über-modbus). For a gateway based on ESPHome there is a
[guide with an example configuration](../deye-esphome-gateway.md).

For **Deye, Sunsynk and Sol-Ark with SolarAssistant** the Energiezentrale controls the battery through the entities SolarAssistant creates in Home
Assistant (charging, discharging and grid charging current, target of the six time windows): without its own connection to the inverter and with
[shadow mode](control.md#shadow-mode-calculate-without-writing). The detection names any required entity that is missing or disabled in Home
Assistant. Because the inverter stores every written value in flash memory, the plugin only writes a current from a minimum step (default 2 A or
5 %), does not repeat unconfirmed values endlessly, and the diagnostics count the writes per setting and day.
[Connection, settings and limits](../PLUGINS.md#solarassistant-deye-sunsynk-sol-ark-über-home-assistant).

For **Huawei SUN2000 with LUNA2000** there is a local connection through the SDongle over Modbus TCP. Measurements of inverter, battery and Huawei
grid meter need no additional HA integration; battery control is optional.
[Requirements, setup and limits](../PLUGINS.md#huawei-sun2000-mit-luna2000-über-modbus-tcp).

For **SMA** (hybrid, battery and PV inverters) there is a local connection over Modbus TCP. For the battery it can optionally limit charging and
discharging and, with separate permission, charge from the grid (checked briefly on a Sunny Tripower Smart Energy).
[Requirements, measurements and control](../PLUGINS.md#sma-über-modbus-tcp).

Batteries, inverters and wallboxes are connected through versioned interfaces and local plugins that are detected dynamically. Fronius and NRGkick
are plugins of their own; in addition there is **Generic Home Assistant** for both device types. Plugin name, capabilities (e.g. phase switching)
and configuration fields come from the plugin.

Under **Configure → Devices → Add device**, first choose the device type, then the plugin of this device, and configure its parameters. Every
battery, PV inverter and wallbox can use a different plugin. Existing devices appear there directly as a list with their names. Choose an entry to
edit it; the option to remove the device in its dialog deletes it after confirmation. New installations start with an empty list. Wallboxes are set
up together with their vehicle. Existing Fronius sub-devices are taken over into the general device list when you save for the first time. Up to
eight battery/PV devices are possible. EOS knows only one home battery: several batteries are passed as one battery with the sum of their capacities
and charging and discharging powers; control and display use the same sums. The common EOS planning of several batteries remains an approximation,
which is marked in the connection view. The typed fields appear as native HA selection fields; JSON for the entire hardware configuration is no
longer needed in the normal process.

All plugin measurements and write values pass a central check. Missing measurements stay missing; NaN, wrong units/scales and impossible values are
not accepted as valid control values. Without a declared ability to switch phases, control stays with the existing number of phases.

The complete interface, how to extend plugins and examples are described in [PLUGINS.md](../PLUGINS.md). Helpers for the generic connection are in
[generic_hardware_helpers.yaml](../../examples/generic_hardware_helpers.yaml).
