# Check measurements and fix problems

Check the measurement sources and narrow down common problems.

[Home](../../README.md) · [Installation and setup](setup.md) · [Devices](devices.md) · [Control](control.md) · [Consumption and costs](costs.md) · [Panel](panel.md) · Check measurements and fix problems

## Check measurements and understand the display

Under **Developer tools → States**, check entity ID, state, unit and time of the last report. A numeric
value with the wrong unit or the state `unavailable` is not a valid power. A missing entity is not
automatically treated as a device that is switched off.

For control, values must be no older than 45 seconds for PV and grid, 120 seconds for house, heat pump,
wallbox and battery power, and 3600 seconds for the price. The battery SoC is also checked with 120
seconds, the vehicle SoC with 36 hours. What counts is the last report, even if the number stays the same.
For PV power from **0 up to and including 2 W** there is an exception of **12 hours**, because some sensors
report small residual values at night and then send no new reports. Values in kW are converted to watts
first. This also applies to PV values from generic HA plugins. Missing values, wrong units and timestamps
in the future are still rejected; PV power above 2 W keeps the short limit.

The PV source warning only appears after five minutes without a valid current value. After a valid value of
0–2 W it waits up to 12 hours from that measurement. This also covers temporary Modbus N/A values; repeated
failures do not extend the period. The last small value stays visible with its age. A missing current PV
value remains invalid for control and history; the display buffer does not replace a measurement. Wrong
units, timestamps in the future and missing configuration are still shown immediately as a source problem.
Device and connection errors can still be diagnosed.

A last valid heat pump value can stay visible in the overview with its age. The house consumption
calculated from it carries `≈` and a note about the older heat pump report. This display is not passed on
to control or the local history as a fresh measurement.

The timeline and the list **What happens next** show the **plan**. In read-only mode the integration
controls no devices, so the real battery operation can differ. For the actual power flow, the configured
power sensors count.

### Diagnostics of the measurement sources

Under **Settings → Diagnostics · measurement sources** the panel lists all configured sources with numbers:
quantity, source (HA sensor with entity ID or plugin), current value in W, % or ct/kWh, age of the last
report and status. Invalid or stale values appear without a number and with the reason. Missing mandatory
sources stay visible; optional sources that are not configured are left out.

Below are the derived values, measured and calculated house consumption, and the values currently estimated,
with the reason (see [House consumption from the energy balance](#house-consumption-from-the-energy-balance)).

### House consumption from the energy balance

The total consumption follows from the sources: **PV + grid (import positive, export negative) + battery
discharge − battery charge**. The balance therefore always works out, even if sensors report at different
times or a meter records the consumption wrongly. The measured house consumption serves as a fallback and
as a check: if it differs by more than 10 % or 300 W for longer than 15 minutes, the backend logs
`house_total_deviation` once (Settings → Devices & services → EOS Energiezentrale → Logs). Usually a source
is then missing, such as balcony PV that is not recorded, or the meter measures wrongly. In backup power
operation the measured inverter power still applies.

Vehicle and heat pump are fitted into this total consumption. If they still report the old value after a
switching operation, the backend estimates for at most 120 seconds:

- If this integration changed the charging power, the commanded power applies, also at the start before the
  wallbox reports the increase.
- If the power drops by about the last value of the heat pump or the car, that device counts as switched
  off. The house consumption keeps its last value.
- Otherwise vehicle and heat pump are adjusted proportionally to the available power.
- If a measurement is missing briefly, the last value is held; if it is missing for longer, its share stays
  in the house consumption so that the total remains assigned.
- If a single source is missing, it follows from the measured house consumption and the other sources.

The reports book these values as estimated (`≈`). Overview and local history only show values from fresh
measurements; estimated house consumption does not appear there. "Unknown" only remains if several sources
are missing for more than 120 seconds and no balance is possible. Control still uses measured values only.

Exception: if the switch of a [switchable socket](../PLUGINS.md#schaltbare-steckdose-einaus-fester-ladestrom)
reports "off" and its current power reading is missing, the socket counts as 0 W. This is not an estimate:
overview and history show this value and the house consumption calculated from it without `≈`. Control does
not use the 0 W and does not switch the socket on without a current reading.

For groups of devices the individual values of each device follow (e.g. PV, grid, house consumption, battery
SoC, charging and discharging power), and with several vehicles charging power and SoC per vehicle. The
display is updated with every snapshot and contains no credentials.

**Copy measurements** puts the same values as aligned text on the clipboard, e.g. to paste into a GitHub
issue. **Export measurements** saves them as a text file `eos-messwerte-<time>.txt` for analysis. If the
browser blocks the clipboard, the panel says so; the export still works. The text contains entity IDs and
measurements but no credentials. Before sharing, please check whether you want to publish this information.

## Showing the last sensor values

Under **Configure → Limits → Hold last readings for** you set how long values stay visible, in seconds
(default 900 = 15 minutes, range 60–86400). Measurements that are briefly missing or no longer fresh stay
visible with their age. Derived powers are marked as an estimate. Control and historical series still only
use values that are valid by the normal rules. The display buffer is rebuilt when the integration restarts.

## Different update times of the meters

The power flow diagram uses current values without generally calculating them back to older report times.
Only after a requested increase of the car's charging power is a matching rise in house load or source power
held back briefly while the actual car power is still missing. Until then the previous set of values stays
visible. As soon as the wallbox power catches up, the display is released; at the latest 30 seconds after
the detected jump the current values appear again. New charging commands do not extend a waiting period
already running. The target current is never output as measured power. This delay affects the display only
and can be set under **Configure → Limits**; 0 turns it off. The earlier general time alignment of the
display no longer exists.

After a charging command the controller still waits for the control interval and for new reports of the grid
meter and the wallbox power. If no reports arrive, it pauses after 60 seconds by default. Exceeding the grid
limit, missing required measurements, unplugging and a regular stop are handled immediately. This control
logic does not depend on the 30-second display delay.

## Energy on time slices (comparison run)

Grid meter, inverter, battery, wallbox and heat pump report at different rates, so their latest values belong
to different points in time. Besides the existing balance, the Energiezentrale also calculates the energy of
each source on common time slices of one minute. This comparison run changes neither the cost report nor the
display nor the control; its result is in the diagnostics of the integration under `energy_slices`. The energy
meters the Energiezentrale sends to EOS also come from the time slices (see
[Sending measurements to EOS](setup.md#sending-measurements-to-eos)).

- **A time axis for each source.** PV, grid, charging and discharging of the battery, wallbox, heat pump and the
  measured house consumption are integrated between their own reports. If two reports are at most 120 seconds
  apart, a straight line applies between them; after a longer silence the earlier value applies until the new
  report. Import and export are counted separately.
- **Closed only when all have reported.** A time slice is closed as soon as every expected source has reported
  beyond its end, at the latest 3 minutes afterwards.
- **One balance per time slice.** Consumption = PV + import − export + discharging − charging; the house is what
  remains after wallbox and heat pump. If a source is missing, the time slice stays incomplete; a missing value
  never becomes zero.
- **Gaps.** A gap is bridged with a straight line and counted as estimated: up to 10 minutes after a restart; if
  a single source fails during operation, as far as the time slices are not closed yet (about 3 minutes).
  Anything missing for longer stays open.
- **Restart.** The open time slices are in `energy_slices.json` in the data folder of the integration. The file
  is written every 15 seconds and on shutdown; after a restart the minute already begun continues. A damaged
  file is not continued but set aside as `energy_slices.rejected.json` and named in the log.

**Energy counters (optional).** Counters make more accurate evaluations possible, because a counter also covers
the energy between two power values. For now the comparison run uses them, and so do the energy meters for EOS,
which become more accurate with them; the cost report and the display still calculate as before. Each counter is entered where the matching power is. It only ever rises
(Wh, kWh or MWh):

| Counter | Where |
|---|---|
| Battery: charged and discharged energy | at the battery under **Reconfigure**, page of the measurements |
| PV energy of a device | at the PV inverter on the page of the measurements; at the battery there in the section of the battery inverter |
| Charged energy of the wallbox | at the vehicle on the page of the wallbox, next to the charging power |
| PV energy, grid import, grid export, heat pump of the house | **Configure → House measurements**, next to the respective power |
| House consumption without car and heat pump (only for EOS, not in the comparison run) | **Configure → House measurements** |

Every counter is optional; without counters the energy follows from the power values alone. Every battery, PV
inverter and wallbox has its own. With several devices their sum applies, but only if each has a counter and is
reporting. PV counters of the devices only count if the PV power also comes from the devices and not from the
house measurements. A counter of the house takes precedence over that of a device; for grid import and grid
export there is only one each.

Some device plugins read counters themselves, then the field stays empty. The table shows what they read; a value
a device does not provide is left out and nothing else changes.

| Plugin | Grid import, grid export | PV energy | Battery charged, discharged | Car |
| --- | --- | --- | --- | --- |
| Fronius over Modbus TCP | yes | yes | yes | – |
| Huawei over Modbus TCP | yes | yes, from the PV inputs | yes | – |
| Deye over Modbus TCP | yes | yes | yes | – |
| SMA over Modbus TCP | yes, with an SMA energy meter | PV-only inverters (AC yield) | yes | – |
| Victron GX over Modbus TCP | yes, if the unit ID of the grid meter is entered | – | – | – |
| NRGkick local, go-e local | – | – | – | total charged energy |
| OCPP | – | – | – | if the wallbox reports `Energy.Active.Import.Register` |

The yield counter of an SMA hybrid inverter also contains energy from the battery, so it is not used as a PV
counter. If the OCPP counter of a wallbox starts again with every charging session, it is not used. Fronius and
NRGkick have been checked on real devices so far; the others follow the register lists and API descriptions of the
manufacturers and public implementations.

A sensor you enter takes precedence,
even while it fails. If the source of a counter changes, the comparison starts again. Sensors that Home Assistant
calculates from a power (integral helper) are not real counters: they do not check the power value and therefore
add nothing.

- Between two changes of a counter at least 5 minutes apart, the energy of the time slices is brought to the
  counter. The power value provides the distribution over time, the counter the total.
- If the counter kept counting during a gap, this energy is spread evenly over the gap: up to 6 hours across a
  restart, about 5 minutes if a source fails during operation. The time slices do not wait longer for a counter
  that does not answer; the energy of a longer gap is then missing in the time slices.
- A closed time slice waits up to 10 minutes for a counter that is changing; it does not wait for one that
  stands still.
- If a counter does not fit the power value (less than half or more than double), it corrects nothing; the
  diagnostics name `counter_mismatch`, after a reset counter `counter_reset`. The same sensor cannot stand for
  two energies.

For each full hour of the last 24 hours, the diagnostics give the number of time slices, of complete and of
estimated ones, the share of energy that did not fit the balance (`fitted_share`), the share and the correction
by counters, and, compared with the existing balance, the ratio of total consumption, house, car and heat pump
and their shares "without a known source" and "estimated". Amounts of energy are not included.

## EOS temporarily unavailable

If fetching the plan fails or the plan is incomplete for a vehicle, EOS-dependent charging continues with
the last valid plan for up to five minutes. The period starts with the first failed request and is not
extended by further errors. New valid stop instructions, known planned stops and explicit ends of validity
apply immediately. Without a previous valid plan, no charging is made up. After the five minutes
EOS-dependent charging is paused; the control permission stays set so that it can continue automatically
after recovery. Only if EOS last reported a running calculation is that awaited for up to 15 minutes. Local
safety limits and the freshness of the HA measurements are still checked. Each vehicle has its own buffered
plan.

If EOS does not answer, the battery follows the last plan as long as it is valid: up to one hour after it
was calculated, never beyond `valid_until`. Only then does the failsafe begin. If EOS answers but without an
instruction for the battery, the failsafe begins after just five minutes and lasts until EOS supplies one
again, even if EOS fails in between. The diagnostics show the active buffer and its remaining time for each
device.

Before the plan is fetched, `/v1/health` is read. The text of the status bar and the setup show **EOS
calculating** with the elapsed seconds if EOS reports a running phase or the start of the run is later than
the last completion. Older EOS versions only supply rounded start and completion times. If no run can be
identified from them but EOS can be reached and a new plan is not yet available, the panel shows **Waiting
for a current EOS plan**. Both states get a limited window of five minutes without temporary plan and
forecast warnings or synchronisation warnings caused by the transport. Repeated status requests do not
extend the window. A stale or failed health request cannot open or extend a window. If EOS does not answer
during a calculation it has already reported, because it is busy, the window from the reported start
remains until its end. Device faults and configuration errors stay visible; the validity of existing control
plans is not extended. State changes are logged in the integration log at INFO level. If control uses the
last valid plan meanwhile, the status bar stays at **Control active**; the note about the substitute plan is
only information in the text. While EOS reports that it is **calculating**, the integration does not read
the EOS forecast again; charts and plan displays keep the last finished forecast. After the calculation ends
the new one is fetched immediately. If EOS reports a running calculation for more than 15 minutes, the
forecast is fetched every minute as usual.

The panel warning about the EOS forecast (identifier `system/forecast`) only appears if fetching the EOS
forecast fails for five minutes without interruption. The period starts with the first failed attempt and is
not extended by further errors. A successful forecast answer removes the warning immediately and resets the
period. Faulty forecast data is already removed from the display during this waiting time; the live
measurements stay available.

## Errors when opening the panel

The UI files of each installed version are loaded together with one version number. After an update, transfer
the **complete** integration and restart Home Assistant so that the new panel version is registered. The
button **Retry** loads the panel with a fresh cache identifier; this does not turn device control on or off.

The message names the affected area: language pack, HA connection, missing file or display. If file versions
are mixed, update the complete integration; if a language pack is missing, make sure `energy/i18n` is
transferred too. If administrator permission is missing, log in as an administrator. The technical details
name the kind of error and, if applicable, the affected UI file. Unexpected backend errors are also in the
HA log and are no longer reported as invalid settings. The earlier generic message
`EOS Energiezentrale · /api/language` has been removed.
