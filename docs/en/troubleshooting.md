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
