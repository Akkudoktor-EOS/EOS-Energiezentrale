# Control

Control permission, shadow mode, limits and everyday charging settings.

[Home](../../README.md) · [Installation and setup](setup.md) · [Devices](devices.md) · Control · [Consumption and costs](costs.md) · [Panel](panel.md) · [Check measurements and fix problems](troubleshooting.md)

Reference pages directly under `docs/`, such as the plugin page, are still in German.

## Technical limits

These values are in the options under **Grid & limits** or **Control (expert)**; battery size, charging
efficiency, charging current and charging phases of a vehicle are at the vehicle (**Reconfigure**):

| Key | Default | Range / meaning |
|---|---|---|
| `capacity_wh` | `77000` | 1000–300000 Wh; usable vehicle battery capacity for the SoC estimate. |
| `charging_efficiency` | `0.9` | 0.1–1; assumed charging efficiency of the vehicle. |
| `grid_limit_w` | `17250` | 1380–100000 W; limits the total grid import power. It applies jointly to charging the vehicles, charging the battery from the grid and the automatic start of household appliances; EOS does not know it and keeps planning with full power. Without a fresh grid measurement the battery is not charged from the grid. For the sequence and hysteresis see [docs/DOCS.md](../DOCS.md#netzbezugsgrenze). |
| `battery_charge_w` | `4760` | 0–50000 W; charging base of the battery. With several batteries the sum of the devices' charging powers applies instead. |
| `battery_discharge_w` | `4760` | 0–50000 W; discharging base of the battery. With several batteries the sum of the devices' discharging powers applies instead. |
| `allow_battery_export` | `false` | Permission for forced battery discharge to the grid; needs a suitable `grid_discharge` entity. If it is off and EOS still plans export from the battery, the battery only covers the house consumption; PV does not charge it then. |
| `max_current_a` | `16` | 6–32 A; additional upper limit for the wallbox charging current. |
| `max_phases` | `3` | 1 or 3; charging phases of the vehicle. `1` for a car with a single-phase charger, also per vehicle in the vehicle list. |
| `phase_wait_s` | `60` | 10–600 s; how long conditions must be stable before PV phase switching. |
| `regulation_interval_s` | `20` | 5–120 s; initial value for the control interval, which can be set separately in everyday use. |
| `battery_soc_hold_h` | `12` | 0–48 h; how long the state of charge of a battery stays valid if its sensor only reports changes (`0`: off). See below. |

### Holding the state of charge and failsafe

If the state of charge sensor of a battery only reports changes, the last value stays valid for up to
`battery_soc_hold_h` hours; control bridges a short gap ("unavailable") for 30 seconds. This only applies to
batteries that read the state of charge from Home Assistant entities; plugins with their own connection
(Modbus and others) are unchanged. If there is no valid plan (EOS cannot be reached, plan expired) or the state
of charge is unknown, control no longer hands the battery back to the inverter but works in failsafe:
self-consumption between minimum and maximum state of charge, no grid charging, no export; if the state of
charge is unknown, the battery does not discharge. The panel shows the reason. Turning off storage control
still releases the battery completely. Details are in
[docs/DOCS.md](../DOCS.md#ladestand-halten-und-ausfallschutz-des-speichers).

The actual upper limits of the devices apply in addition. The total grid limit is not an individual monitoring
or protection of each phase. `NON_EXPORT` blocks discharging in battery control; it does not set up zero export
for the whole system.

## Everyday charging settings

In the sidebar panel under **Settings** and partly as native entities. The settings page is divided into the
areas **Battery**, **Car**, **Calendar**, **Costs** and **System**; without a wallbox, car and calendar are
left out. Control values that are rarely needed are collapsed as expert values. As soon as a value has been
changed, a bar appears at the bottom with the number of changes, **Discard** and **Save**; one click saves all
areas together. If the backend rejects a value, the reason is shown directly at the field concerned (for
example at minimum and maximum SoC if the minimum is not smaller). **Energy control** is switched in the status
bar at the top of every page.

| Setting | Meaning |
|---|---|
| Energy control | Explicit permission to control the devices of all controllable areas; survives restarts. Off at the first setup. On as long as at least one area is controlled. |
| Storage control | Permission for the battery only. Only available if the battery plugin can set charging and discharging limits (e.g. not with Victron without ESS control enabled). |
| Vehicle charging control | Permission for the wallbox(es) only. Only available if a wallbox is configured. |
| Battery minimum SoC | 0–99 %; smaller than the maximum SoC. Initial value 20 %. Passed to EOS and respected locally. |
| Battery maximum SoC | 1–100 %; larger than the minimum SoC. Initial value 100 %. Passed to EOS and respected locally. |
| Target SoC | 1–100 %; vehicle target for scheduling and fast charging. |
| PV target SoC | 1–100 %; separate target for PV surplus charging, also without a departure time. |
| PV surplus charging | Enables local PV control up to the PV target. |
| Fast charging | Charges up to the target SoC; not turned on again after a restart. |
| Export reserve | 0–500 W; at 0 W PV charging is controlled as close as possible to zero grid power. |
| Control interval | 5–120 s; minimum time between current adjustments; a new grid measurement is also required. |
| Automatic phases | Automatic change between single-phase and three-phase charging. For a vehicle with `max_phases` = 1 the wallbox stays single-phase. |
| Phases without automatic selection | Appears in the vehicle view if automatic phases are off and the wallbox can switch phases: **Keep the wallbox setting** (default, the Energiezentrale does not change the phases), **Fixed single phase** or **Fixed three phases**. The Energiezentrale then switches the wallbox to the chosen number of phases if needed and plans with EOS accordingly. A vehicle with `max_phases` = 1 always charges on a single phase, a wallbox connected to a single phase never on three. |
| Battery support | Can lift the EOS discharge block while the car is actually charging from PV, within the SoC limits. |
| Battery-supported PV charging start | Separate switch, off by default; allows starting with a small surplus below the minimum power of the vehicle. Also needs battery support and PV charging enabled. |
| Home battery minimum SoC for supported PV charging starts | Default 50 %, adjustable 0–98 %. The higher of this value and the general battery minimum SoC applies. Starts from two percentage points above, support ends at the limit. |
| Surplus waiting time | Default 60 s, adjustable 10–600 s. Interruptions, missing measurements or a low SoC restart the waiting time. |
| PV surplus and deficit threshold | Default 150 W, adjustable 1–5,000 W. At least this surplus is needed to start. After the start, a continuous PV deficit of at least this threshold for 60 s ends the support. |
| Single-phase vehicle | Set the charging phases of the vehicle to `1` under **Configure → Limits** or per vehicle in the vehicle list. A wallbox with phase switching is then controlled on a fixed single phase; for a wallbox without switching the Energiezentrale calculates power and current for the one phase used. If this wallbox itself reports three phases, the Energiezentrale still allows charging; the plugin still refuses an actual change of phases between measurement and charging command. The charging profile for EOS only contains single-phase powers, so EOS plans with the charging power that is actually possible. |
| Charging goals under Car | Up to 32 goals that can be switched on and off, each with its own SoC, a single departure or recurring with weekdays and additional public holidays, optionally with **Charge late**. |

Example: With 500 W of PV surplus and single-phase minimum charging of 1,380 W, the battery can supply the
missing 880 W. With a lower limit of 50 %, the waiting time begins from 52 % battery SoC. The support ends at
50 %; a new start again needs at least 52 %. The general lower battery limit and the configured discharging
power limit still apply.

Before charging is allowed, battery charging is blocked and discharging to cover self-consumption is confirmed.
No forced discharge to the grid is used; the battery only discharges when the vehicle actually draws power.
During this local PV support, covering the minimum power of the vehicle has priority over the EOS battery
instruction. With enough PV power, control changes to normal PV charging; a later drop activates the support
within the same charging session without a new waiting time. When the feature is turned off or requirements are
missing, the support ends; if the PV surplus alone is not enough, the vehicle is paused.

To start, the PV surplus after deducting the export reserve must reach at least the threshold (default 150 W)
during the entire waiting time. After the start, missing surplus alone is no reason to stop: charging only
pauses if the PV power is at least the threshold below the demand of all other consumers for 60 seconds without
interruption. The car currently charging, battery charging, battery discharging and the export reserve are
excluded from this deficit check. A recovery above the deficit threshold resets the waiting time for stopping.
For example, a deficit of 149 W is still bridged with the default threshold; at a deficit of 150 W the 60-second
timer starts. The lower SoC limit remains an immediate reason to stop where battery support is needed. A new
start after a stop again needs the full waiting time and the SoC buffer.

The vehicle only starts if the configured discharging power of the batteries is enough for the support. If the
battery refuses it, e.g. because it is too cold, the vehicle pauses and control keeps running; the next attempt
follows after 15 minutes.

The same applies when the vehicle may not charge for 60 s despite the support, e.g. because the grid import limit is
too small: the vehicle may draw from the grid until the battery follows, so limit and PV surplus together must be
100 W above its minimum power. The battery then charges again.

The goal is a grid power of 0 W. Delays in measuring and controlling can briefly cause grid import. More than
100 W of grid import or too little battery power for 30 seconds stops the support as a safety stop; late
measurements or a battery that follows slowly already cause shorter outliers. If the charging vehicle no longer fits
into the grid import limit, it stops at once when the measured grid import is above the limit, otherwise after
30 seconds. Missing measurements and unconfirmed device commands are not bridged.

To spare the contactor of the wallbox, the vehicle starts with battery support no earlier than 15 minutes after its
last start, whatever stopped it. With a load that switches on again and again, e.g. an oven, it therefore charges
less; meanwhile the PV surplus goes into the battery. This wait does not apply when the PV surplus alone is enough.

When the PV surplus alone is enough, it must last for `phase_wait_s` (default 60 s) before every start, also while the
wallbox still reports its release for a moment after the last stop. If the grid meter shows the charging vehicle earlier
than the wallbox does, it looks like another load and no longer seems to fit into the grid import limit. A stop or a
change to one phase then waits for up to 30 seconds while the measured grid import keeps the limit. Above the limit the
vehicle stops at once. If somebody else started the wallbox, e.g. in its app, control regulates the charge as soon as
the vehicle draws power.

A battery without
charging and discharging limits that can be confirmed cannot allow the supported start. The function also works
with several vehicles, with common battery limits and a conservative reservation of grid power.

The panel handles the complete selection of dates and weekdays. For a single schedule through native entities, a
valid departure time must be set before `once` is selected. In the panel, the details are saved together.

## Blocking export at negative prices

If the feed-in price is negative, the system does not export to the grid: the battery command then carries
`export_allowed=False`, and a battery plugin that can do so (currently SolarAssistant) blocks PV export. The price
comes from the feed-in tariff of EOS (not from the import price) and is read every 5 minutes; the block begins at
most 120 seconds before a negative period and ends at the first one that is not negative. With a fixed tariff it
only blocks if the tariff is negative after deducting the feed-in fee entered in EOS. The option **Unknown feed-in price: grid export** (Configure → grid limits,
default `allow`) determines whether export is also blocked without a known price (`block`). Details:
[docs/DOCS.md](../DOCS.md#einspeisesperre-bei-negativem-preis).

## Passing battery limits to EOS

1. Open **Settings → Battery** in the panel.
2. Set **Battery minimum SoC** and **Battery maximum SoC**, for example 30 % and 90 %.
3. Press **Save** in the bar at the bottom. The values also apply to local battery control.
4. Check the feedback below the fields: EOS confirms the battery limits 30–90 %.

The settings are also available as two `number` entities at the device of the battery (with several batteries at
EOS Energiezentrale). An additional binary sensor reports **EOS battery limits confirmed**. Look up the actual
entity IDs at the HA device. If you change them one by one through entities, minimum SoC < maximum SoC must hold
after every step. If the device list contains no battery, no battery limits are sent to EOS.

The configured battery resource is used, `battery1` by default. In the EOS answer to `GET /v1/config` the values
are found here (an extract for checking, not a complete configuration to replace yours):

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

The integration first reads the existing configuration, only changes the two limits of the selected battery through
`PUT /v1/config/devices/batteries` and reads the values again to confirm them. Capacities, efficiencies, other
batteries, vehicles and inverters are kept. The next EOS optimisation can then take these limits into account; the
confirmation does not mean that a new plan has already been created.

Saving in the panel or changing one of these number entities is an explicit change of the EOS configuration and also
works in **read-only mode**. Read-only mode still prevents control of the devices. Without such a transfer, existing
EOS limits are not overwritten automatically at the first setup.

After the first transfer the desired limits survive restarts. If there is an error, the transfer is tried again after
30 seconds, and the status shows the missing confirmation. Confirmed values are compared every 60 seconds; later
changes made directly in EOS are reset to the limits stored in the Energiezentrale. Therefore make changes through the
Energiezentrale. The stored control permission is restored after restarts.

Existing commissioning limits from older versions of the integration are used as initial values if no everyday battery
limits are stored yet. They are now maintained in the panel and through the number entities.

## Controlling battery and car separately

Under **Settings → System → Device control**, battery and vehicle charging can be taken over and released separately;
both actions are confirmed there directly. **Take control** in the status bar takes over all controllable areas,
**Release control** hands back all controlled areas. If only one area is controlled, the status bar says which. An area
is only offered if a suitable controllable device is configured:

- **Battery:** The battery plugin (or all batteries of a group) must be able to set charging and discharging limits. A
  read-only plugin, e.g. Victron without ESS control enabled, still supplies measurements but offers no storage control.
- **Vehicle charging:** A wallbox must be configured; with several vehicles the permission applies to all wallboxes.

An area that is not controlled receives no commands from the Energiezentrale, not even release or pause commands; it stays
in its own automatic operation. Without storage control, battery support for PV charging and for starting are not
available, and PV surplus charging only uses the measured surplus. Without vehicle charging control no vehicle goals are
sent to EOS. When an area is handed back, only that one is released (battery to automatic operation, wallbox paused); the
other area is still controlled. An unconfirmed release stays visible and is repeated in every cycle.

The switch **Energy control** switches all controllable areas together; the switches **Storage control** and **Vehicle
charging control** each switch one area and are only created if there is a suitable device.

If EOS from 0.4.0rc4 (OHMRAKEL42) plans only part of the discharging power for self-consumption, the battery discharges at
most with this part. Details are in [EOS compatibility](../EOS_COMPATIBILITY.md).

## Keeping the configuration of EOS

If EOS is already set up, the first setup asks how the Energiezentrale treats its configuration. With
**Keep the configuration** (`eos_planning`: `keep`) it changes neither battery nor tariffs, solar system or household
appliances, sends no battery measurements and starts no planning. EOS therefore has to plan regularly by itself and get the
state of charge of the battery from another source. Battery and household appliances behave as described under
[EOS is planned from outside](#eos-is-planned-from-outside). The mode can be changed later under **Configure → Connection →
Planning in EOS**.

**Electric car charging plan.** It is off until you switch it on in the first setup or under **Configure → Electric car
charging plan** (`eos_vehicle_goals`). Then, for each assigned vehicle with a wallbox:

| Value | Behaviour |
|---|---|
| Target charge and departure | are sent to EOS; a charging goal set there is replaced, and cleared without a goal |
| Highest state of charge | stays; only a higher goal raises it, and the former value returns afterwards |
| State of charge and charging power | are sent to EOS as measurements |
| Battery size, highest charging power, charging steps | are read from EOS every minute and taken over, never changed |

If EOS lacks one of the last three values or the whole vehicle, the setup asks whether the Energiezentrale should add it.
Battery size and charging power can be adjusted first; the charging steps follow from current and phases of the wallbox.
Only after **Yes, add them** is anything written, only what is missing and only after the summary; EOS then saves its
configuration permanently. Charging steps of only 0 count as missing: the default mode leaves them like that while the car is
unplugged. If you decline or the values go missing later, the charging plan pauses with a note in the panel; **Fast** and
**PV** keep working.

Without the charging plan the wallbox does not follow the plan of EOS, even if the car is in it; **Fast** and **PV** remain.
When it is switched off or the mode changes, the Energiezentrale removes the charging goal it sent from EOS
(remembered in `vehicle_goals.json`). Coming from the default mode, it also sets the highest state of charge to 100 %, so that
EOS can plan the car again. If EOS does not answer at that moment, the goal and a raised highest state of charge stay there
and the log says so. If you remove a car or assign another EOS vehicle to it, the Energiezentrale cleans up the former one in
the same way and tries every minute until EOS answers.
**Run the setup again** is not offered in this mode, because it would write the configuration.

If the wallbox delivers less than EOS assumes, the Energiezentrale charges with the possible power and names both values in a
note: EOS then plans too short a time, so adjust the charging power in EOS. If several vehicles share wallboxes, the
battery size of EOS only applies to the wallbox's own vehicle; another one keeps the size entered for it. If another tool regularly resets the EOS configuration, the charging
goal is lost; "read the plan only" is meant for that.

## EOS is planned from outside

Some systems let another tool (such as Node-RED) feed EOS and start the planning every few minutes; this tool also resets
the EOS configuration. For this there is the option **Planning in EOS** (`eos_planning`) under **Configure → Connection**.
With **EOS is fed and planned from outside (read the plan only)** the Energiezentrale only reads the plan and switches the
devices accordingly. It then writes nothing to EOS and starts no planning: no measurements (SoC, power), no battery limits,
no charging limits and no goal of the vehicle, no runs of household appliances. It still fetches plan, solution, prices,
feed-in tariff, configuration and state from EOS. The setup (Configure → Run the setup again) writes the EOS configuration and
starts a planning run; it is not offered in this mode. The profile editor is an
explicit action with its own save and stays unchanged. The panel shows a note, the diagnostics name the mode (`eos_planning`)
and the log mentions it once at the start.

**Assignment plan → device.** Device identifiers are those of the other tool; the Energiezentrale creates nothing in EOS and
changes nothing about existing devices.

- **Battery:** Choose an existing battery in the options under **Storage in EOS**, such as `pv_akku`. Control follows the plan as
  before; the battery limits do not count as managed in EOS (`battery_limits_status`: `unmanaged`), which is never a problem. The other
  tool must send the state of charge to EOS: the battery does not follow a plan that EOS calculated without it, see
  [Sending measurements to EOS](setup.md#sending-measurements-to-eos).
- **Vehicle:** When adding it or under **Wallbox control**, choose an existing EOS vehicle, such as `e-auto`; no new identifier is
  offered in this mode. What counts is the instruction of the plan for this resource. Target SoC, departure and everyday decisions
  such as running the dishwasher today stay in the other tool: a valid plan is enough, even if EOS calculated it without the state of charge of the
  vehicle. No goal of its own or vehicle SoC is needed, and nothing is confirmed (no message about sending the goal, no 120-second rule). `FORCED_CHARGE` and `GRID_SUPPORT_IMPORT` charge
  with the planned share of the plan power, `NON_EXPORT` with PV surplus, each without a target limit. Late charging and the plan
  substitute are off because they need departure and goal of the Energiezentrale; the local modes for fast and PV charging work as
  before.
- **Household appliances:** Each appliance has the field **Plan ID in the external tool** (`plan_resource`, optional, letters, digits,
  `_`, `.`, `-`, up to 64 characters; a value set in the integration dialog is kept when saving in the panel; you set it in Home
  Assistant at the household appliance of the integration → **Reconfigure → Switching**). A run exists as long as the current plan has
  a `RUN` instruction for this ID that is running now or begins in the future: the earliest start is the planned start, the end is the
  planned start plus the configured duration. A newer plan moves the run as long as it has not begun; if the ID is missing in the plan
  before the start, the run is taken back (log "withdrawn", not "missed"). After the start the run is monitored as before. A new run
  needs a `RUN` instruction from a plan created after the end of the last run, so the same planned time never starts twice. Automatic
  start still needs the permission; permission, program and state of the appliance are checked as usual. Scheduling, time windows and
  "every day" have no effect in this mode (scheduling is refused with the note that EOS is planned from outside); without an ID an
  appliance gets no automatic runs, and the panel points this out.

## Shadow mode: calculate without writing

Shadow mode is a third state per area (battery, vehicle charging) besides Off and On. It is meant for moving from another control system,
such as Node-RED: the Energiezentrale calculates control completely with the real measurements and the EOS plan but writes nothing to the
devices. The commands it would have sent are recorded, so that you can compare for a few days whether it would have done the same as the
running control system. After that you switch over deliberately.

The state is chosen under **Settings → System → Device control** per area with **Off**, **Shadow mode** and **On**; every change is
confirmed. If a controlled area changes to shadow mode, the Energiezentrale first releases it (battery to automatic operation, wallbox
paused); shadow mode only begins after the release is confirmed. The switch **Storage control** or **Vehicle charging control** in Home
Assistant only shows real control; an area in shadow mode is off there, and turning it on takes over the devices. The status bar also
stays in read-only mode as long as no area is really controlled. The Energiezentrale never changes from shadow mode to On by itself.

**What does not happen in shadow mode:** Nothing is written, on any path: neither control commands nor release, pause and stop commands,
grid import limit, backup power pause, fallback to the battery limits or to the plan. No confirmation is awaited either, and retries, error
counters and lockout times of real control stay quiet. Reading works as always.

**What this means for control:** The devices do not follow the commands, the real control system still determines their state, and the
Energiezentrale calculates with what is measured. As in real operation, a command only appears if the measured state differs from the desired
one; if the other control system changes a device, the wish of the Energiezentrale follows the new measurement. Sequences over several cycles
with feedback do not progress: the phase switching of the wallbox, for example, stops at the first step and appears after a waiting time as a
note in the command list. Short sequences of commands therefore only resemble real operation as long as the state of the devices does not change
decisively. The power that shadow mode of one area would request does not limit the control of another, controlled area.

**Display and comparison:**

- For each area in shadow mode there is a diagnostic sensor **Shadow mode: last command**. Its state names the desired command in short form
  (operating mode, entity=value), the attributes are `mode`, `since` and `writes` (entity → value, at most 12). State and attributes only change
  when the desired command changes, not with every cycle, so the recorder of Home Assistant only stores changes. Outside shadow mode the sensor
  is unavailable.
- To compare, put the history of the sensor next to the history of the entities the other control system really sets (such as target power and
  operating mode of the battery). If the wish changes constantly, for example a target power in every cycle, the sensor changes just as often.
- The panel lists the last commands below the area, newest first; up to 100 per area are kept in memory and are empty after a restart. If a
  command repeats, the list counts it with the time of the last repetition. The panel action `shadow` supplies the same list; the diagnostics
  contain it without entity names.

**Where it is not offered:** Plugins with their own connection (Modbus, HTTP, OCPP: Fronius direct, Deye over Modbus, Huawei, NRGkick local,
OCPP, Victron Modbus) do not write through Home Assistant; their commands could not be held back. Shadow mode is blocked for them, the panel names
the reason and the API refuses the request. For a battery group it only applies if all batteries write through Home Assistant. An exception is the
**go-e wallbox (local HTTP API v2)**: the plugin checks for shadow mode before each of its own writes and holds them back. It then records the
desired state as `goe.frc` (permission: 1 off, 2 on), `goe.amp` (current) and `goe.psm` (phases), sends nothing, waits for no feedback (the wallbox
obeys the other control system, so its feedback differs) and starts no recovery (forcing a pause, simulating unplugging). Phase switching counts as
sent. Reading works as always; when changing to On, the plugin begins with the real state of the wallbox.

**Household appliances** have their own shadow mode per appliance: the field **Trial run: only record the start** (panel and setup, next to "Start by
itself"). If automatic start is on, it applies and the appliance really starts. If it is off and the trial run is on, the run is planned and checked
exactly like an automatic one (EOS plan, import limit, permission and readiness; if something is missing, the same note appears as usual), but at the
start time the start is only recorded: entity, program and time. Nothing is sent, a power switch is not switched, EOS is told no start time, and the
log says `Appliance start recorded in shadow mode` once. The run then counts as done and is not repeated; a daily appliance continues with its next
time window. The panel shows the last recorded start on the appliance card ("Trial run: start 02:00 recorded"), the diagnostics show the list under
`appliances` without entity names. The list is only kept in memory. If an appliance is only switched off, it counts as ready to start in the trial
run; the real start would turn it on first.

**Storage:** Shadow mode is stored separately in `.storage/eos_energiezentrale/<config-entry-id>/control_shadow.json`. In `control_scope.json` an area in
shadow mode is `false`, and in `control.json` it does not count as enabled; an older version therefore never takes over a device after a downgrade. On and
shadow mode exclude each other; if an area is in both files, On applies. A missing or unreadable file means shadow mode off (with a warning in the log if
it is damaged).

**Switching over:** The other control system keeps running during shadow mode and stays solely responsible. If the comparison fits, turn off the other
control system for this area and deliberately set the area to **On** (panel or switch); both control systems at the same time would work against each other.
You can go back at any time with **Off**.

## Keeping the control permission across restarts

In the panel, the control state is in the status bar at the top of every page, together with cause, consequence and the matching action **Take control** or
**Release control**. Both actions are confirmed directly in the bar; the confirmation says what happens to battery and wallbox. Open notices are shown in the
**Check** tab (some at the bottom of the page, all under **All notices**) as separate cards, sorted by severity, with the same identifier as in the integration log (for example `system/eos` or `vehicle/2/goal`) and
the time since the notice exists. Notices resolved in the last 24 hours stay visible there briefly. Errors that only occur in the browser (such as an
interrupted connection) are marked "this browser only" and are not reported to the backend.

When you deliberately turn it on or off, the control permission is stored permanently in
`.storage/eos_energiezentrale/<config-entry-id>/control_scope.json` (separately per area). In addition, `control.json` is kept in the previous format: it is only
on if control is enabled for all controllable areas. An older version therefore never takes over more devices after a downgrade than enabled here; a permission
changed there later applies to all areas after the next update. Existing installations take over the previous permission for all controllable areas. On a normal
shutdown or reload the devices are released without setting this stored setting to off.

After a restart, a switch that was on stays on. The display **Enabled · waiting for readings and plan** means that the permission is stored but the integration is
still waiting for valid input data and a current EOS battery plan. It then continues control by itself. Only storage control needs the EOS battery plan; the wallbox is
only checked if vehicle charging control is enabled.

After an unclean end, devices may still hold the last setpoints. If battery and wallbox can already be read but EOS plan or measurements are missing, they are released
while waiting and the wallbox is paused. If only the battery can be read, it is released alone and the wallbox follows as soon as it can be read. With several vehicles, a
vehicle still waiting only releases its own wallbox. Failed releases stay visible and are tried again. Turning control off before it resumes tries the release immediately and
repeats it in every cycle until the devices confirm it.

A switch turned off deliberately stays off. A control error also disables control permanently; it must be enabled explicitly to resume. A mere loss of connection is an exception:
if a device cannot be reached (timeout, refused or aborted connection, or a Modbus gateway such as the Victron GX reports its target device as unreachable, or a busy Sungrow WiNet-S keeps refusing everything or answers only with zeros), the Energiezentrale
releases the devices as far as possible and pauses control (notice `control_resume`). Every minute it takes over the previously controlled areas again, and, as after turning control
on by hand, only with valid measurements and EOS plan. If the failure lasts longer than 30 minutes, it turns control off permanently as with every other control error. If, however, a
device answers with a rejection or a wrong confirmation, control is turned off immediately as before. If a Victron GX offers no ESS control, for example shortly after it
restarts, control pauses in the same way, with its own notice. Turning control on or off by hand ends the automatic resumption.

If the battery (such as a Victron GX) reports the grid state itself, a single failed request no longer pauses control immediately as possible backup power: the last confirmed grid
operation applies for up to another 60 seconds. If the device reports backup power or another explicit state, or cannot be read for longer, control pauses as before. A pause already
running still only ends with a fresh report of grid operation. Errors while saving are displayed. Fast charging stays off after a restart; the other everyday settings are kept.

When you first update to this function, turn control on once so that the permission, previously held only in memory, is stored permanently.
